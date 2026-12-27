"""Vapi server-message webhook.

The handler authenticates, dedupes by payload hash, writes the call/transfer state and enqueues
post-call work. Nothing external is called here, which is what keeps its p95 inside 300 ms.
"""

import hashlib
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.config import Settings, get_settings
from voice_booking.db import Database, DatabaseDep
from voice_booking.models import Call, Tenant, TransferAttempt, WebhookEvent
from voice_booking.observability import record_request_latency
from voice_booking.outbox import enqueue_call_jobs
from voice_booking.security import WEBHOOK_MAX_BODY_BYTES, authenticate, read_bounded_body
from voice_booking.tenancy import resolve_tenant
from voice_booking.vapi_events import (
    CLOSED_OUTCOME,
    CallStarted,
    EndOfCallReport,
    StatusUpdate,
    TransferEvidence,
    UnknownEvent,
    VapiEventAdapter,
)

router = APIRouter()
logger = logging.getLogger("voice_booking.webhooks")
ADAPTER = VapiEventAdapter()

SettingsDep = Annotated[Settings, Depends(get_settings, scope="lifespan")]


@router.post("/webhooks/vapi")
async def receive(request: Request, settings: SettingsDep, database: DatabaseDep) -> Response:
    started = time.perf_counter()
    try:
        return await _handle(request, settings, database)
    finally:
        record_request_latency((time.perf_counter() - started) * 1000)


async def _handle(request: Request, settings: Settings, database: Database | None) -> Response:
    raw_body = await read_bounded_body(request, WEBHOOK_MAX_BODY_BYTES)
    if raw_body is None:
        return JSONResponse({"error": "request_too_large"}, status_code=413)

    rejected = authenticate(raw_body, request.headers, settings)
    if rejected is not None:
        logger.warning("webhook_rejected reason=%s", rejected)
        return JSONResponse({"error": rejected}, status_code=401)

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)

    event = ADAPTER.normalize(payload)
    if isinstance(event, UnknownEvent):
        logger.debug("webhook_ignored type=%s", event.event_type)
        return JSONResponse({"status": "ignored"})

    if database is None:
        logger.error("webhook_database_unavailable")
        return JSONResponse({"error": "database_unavailable"}, status_code=503)

    async with database.session() as session:
        accepted = await _persist(session, raw_body, payload, event)
        await session.commit()

    return JSONResponse({"status": "received" if accepted else "duplicate"})


async def _persist(
    session: AsyncSession,
    raw_body: bytes,
    payload: dict[str, Any],
    event: CallStarted | StatusUpdate | EndOfCallReport,
) -> bool:
    payload_hash = hashlib.sha256(raw_body).hexdigest()
    tenant = await resolve_tenant(session, event.call)
    insert_event = (
        insert(WebhookEvent.__table__)
        .values(
            tenant_id=tenant.id if tenant else None,
            vapi_call_id=event.call.vapi_call_id,
            event_type=event.event_type,
            payload_hash=payload_hash,
            payload=payload,
            status="received",
        )
        .on_conflict_do_nothing(index_elements=["payload_hash"])
        .returning(WebhookEvent.__table__.c.id)
    )
    event_id = (await session.execute(insert_event)).scalar_one_or_none()
    if event_id is None:
        return False

    if tenant is None:
        await _mark_event(session, event_id, status="failed", error_code="unknown_tenant")
        logger.warning("webhook_unknown_tenant phone=%s", event.call.vapi_phone_number_id)
        return True

    call = await _upsert_call(session, tenant, event)
    if call is None:
        await _mark_event(session, event_id, status="failed", error_code="tenant_mismatch")
        logger.warning(
            "webhook_call_tenant_mismatch call_id=%s tenant_id=%s",
            event.call.vapi_call_id,
            tenant.id,
        )
        return True
    if isinstance(event, StatusUpdate):
        await _apply_status(session, call, event)
    elif isinstance(event, EndOfCallReport):
        await _apply_report(session, call, event, event_id)

    await _mark_event(session, event_id, status="processed")
    return True


async def _mark_event(
    session: AsyncSession, event_id: Any, *, status: str, error_code: str | None = None
) -> None:
    values: dict[str, Any] = {"status": status, "error_code": error_code}
    if status == "processed":
        values["processed_at"] = func.now()
    await session.execute(
        update(WebhookEvent.__table__).where(WebhookEvent.__table__.c.id == event_id).values(**values)
    )


async def _upsert_call(
    session: AsyncSession,
    tenant: Tenant,
    event: CallStarted | StatusUpdate | EndOfCallReport,
) -> Call | None:
    call = await session.scalar(
        select(Call).where(
            Call.vapi_call_id == event.call.vapi_call_id, Call.tenant_id == tenant.id
        )
    )
    if call is not None:
        return call
    owner = await session.scalar(
        select(Call.tenant_id).where(Call.vapi_call_id == event.call.vapi_call_id)
    )
    if owner is not None:
        return None
    call = Call(
        tenant_id=tenant.id,
        vapi_call_id=event.call.vapi_call_id,
        from_number=event.call.from_number or "",
        to_number=event.call.to_number or tenant.phone_number_e164,
        started_at=getattr(event, "started_at", None),
        finalization_status="open",
        transferred_to_human=False,
    )
    session.add(call)
    await session.flush()
    return call


async def _apply_status(session: AsyncSession, call: Call, event: StatusUpdate) -> None:
    if event.started_at is not None and call.started_at is None:
        call.started_at = event.started_at

    if event.status == "forwarding":
        # A forwarding status only proves the transfer started, never that someone answered.
        session.add(
            TransferAttempt(
                tenant_id=call.tenant_id,
                call_id=call.id,
                reason="unknown",
                destination="",
                status="initiated",
                started_at=event.occurred_at or datetime.now(UTC),
            )
        )
        return

    if event.status != "ended" or call.finalization_status == "final":
        return

    call.ended_at = event.ended_at or call.ended_at
    call.ended_reason = event.ended_reason or call.ended_reason
    call.outcome = call.outcome or CLOSED_OUTCOME


async def _apply_report(
    session: AsyncSession, call: Call, event: EndOfCallReport, event_id: Any
) -> None:
    if call.finalization_status == "final":
        return

    call.raw_report_event_id = event_id
    call.started_at = event.started_at or call.started_at
    call.ended_at = event.ended_at or call.ended_at or event.occurred_at
    call.ended_reason = event.ended_reason or call.ended_reason
    call.duration_sec = event.duration_sec
    call.transcript = event.transcript
    call.recording_url = event.recording_url
    call.cost_cents = event.cost_cents
    call.cost_components = event.cost_components
    call.cost_source = "vapi_report" if event.cost_cents is not None else "missing"
    call.first_audio_latency_ms = event.first_audio_latency_ms
    call.latency_source = event.latency_source

    if call.started_at is None and call.ended_at is not None and call.duration_sec:
        call.started_at = call.ended_at - timedelta(seconds=call.duration_sec)

    await _apply_transfers(session, call, event)

    call.finalization_status = "final"
    call.outcome = call.outcome or CLOSED_OUTCOME
    await enqueue_call_jobs(session, call)


async def _apply_transfers(
    session: AsyncSession, call: Call, event: EndOfCallReport
) -> None:
    attempts = list(
        await session.scalars(
            select(TransferAttempt)
            .where(TransferAttempt.call_id == call.id)
            .order_by(TransferAttempt.started_at)
        )
    )
    pending = [attempt for attempt in attempts if attempt.status == "initiated"]

    for evidence in event.transfers:
        if pending:
            attempt = pending.pop(0)
        else:
            attempt = TransferAttempt(
                tenant_id=call.tenant_id,
                call_id=call.id,
                reason="unknown",
                destination="",
                status="unconfirmed",
                started_at=event.ended_at or datetime.now(UTC),
            )
            session.add(attempt)
        _apply_evidence(attempt, evidence, event)
        if evidence.status == "connected":
            call.transferred_to_human = True
            if call.outcome in (None, CLOSED_OUTCOME):
                call.outcome = "transferred"

    for leftover in pending:
        # Initiated but never confirmed: Vapi keeps it unconfirmed until a provider record says
        # otherwise, so the call is not marked as transferred.
        leftover.status = "unconfirmed"
        leftover.ended_at = event.ended_at


def _apply_evidence(
    attempt: TransferAttempt, evidence: TransferEvidence, event: EndOfCallReport
) -> None:
    attempt.destination = evidence.destination or attempt.destination
    attempt.status = evidence.status
    attempt.provider_ref = evidence.provider_ref
    attempt.raw_result = evidence.raw
    attempt.ended_at = event.ended_at