"""The five Function tools: one HTTP 200 envelope, business failures inside `result`.

Vapi ignores non-200 Function responses, so anything the caller can be told about (invalid
arguments, a taken slot, a down calendar) travels as a business result; only an unauthenticated
or unparseable request fails the HTTP exchange.
"""

import asyncio
import json
import logging
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.availability import AvailabilityConfig, generate_slots, open_now
from voice_booking.booking import (
    AppointmentResult,
    book_appointment,
    cancel_appointment,
    reschedule_appointment,
)
from voice_booking.calendar_adapter import CalendarAdapter, CalendarDep, CalendarError
from voice_booking.callbacks import record_callback
from voice_booking.config import TOOL_DEADLINE_MS, Settings
from voice_booking.db import Database, DatabaseDep, SettingsDep
from voice_booking.models import Call, Tenant, ToolInvocation
from voice_booking.observability import mask_phone
from voice_booking.schemas import (
    BookAppointmentRequest,
    BookAppointmentResponse,
    CancelAppointmentRequest,
    CancelAppointmentResponse,
    CheckAvailabilityRequest,
    CheckAvailabilityResponse,
    RescheduleAppointmentRequest,
    RescheduleAppointmentResponse,
    TakeMessageRequest,
    TakeMessageResponse,
    business_reason,
    failed,
)
from voice_booking.security import TOOL_MAX_BODY_BYTES, authenticate, read_bounded_body
from voice_booking.tenancy import resolve_tenant
from voice_booking.vapi_events import (
    CallRef,
    ToolCallCommand,
    ToolCallOutcome,
    VapiEventAdapter,
    render_tool_results,
)

router = APIRouter()
logger = logging.getLogger("voice_booking.tools")
ADAPTER = VapiEventAdapter()

TOOL_TIMEOUT_SECONDS = TOOL_DEADLINE_MS / 1000
TOOL_RATE_LIMIT = 60
TOOL_RATE_WINDOW_SECONDS = 10.0
INVALID_APPOINTMENT_ID = object()

ToolResult = tuple[dict[str, Any], bool, str | None]


@router.post("/tools/check-availability")
async def check_availability(
    request: Request, settings: SettingsDep, database: DatabaseDep, calendar: CalendarDep
) -> Response:
    return await _handle(request, "check_availability", settings, database, calendar)


@router.post("/tools/book-appointment")
async def book(
    request: Request, settings: SettingsDep, database: DatabaseDep, calendar: CalendarDep
) -> Response:
    return await _handle(request, "book_appointment", settings, database, calendar)


@router.post("/tools/reschedule-appointment")
async def reschedule(
    request: Request, settings: SettingsDep, database: DatabaseDep, calendar: CalendarDep
) -> Response:
    return await _handle(request, "reschedule_appointment", settings, database, calendar)


@router.post("/tools/cancel-appointment")
async def cancel(
    request: Request, settings: SettingsDep, database: DatabaseDep, calendar: CalendarDep
) -> Response:
    return await _handle(request, "cancel_appointment", settings, database, calendar)


@router.post("/tools/take-message")
async def take_message(
    request: Request, settings: SettingsDep, database: DatabaseDep, calendar: CalendarDep
) -> Response:
    return await _handle(request, "take_message", settings, database, calendar)


async def _handle(
    request: Request,
    expected_tool: str,
    settings: Settings,
    database: Database | None,
    calendar: CalendarAdapter,
) -> Response:
    raw_body = await read_bounded_body(request, TOOL_MAX_BODY_BYTES)
    if raw_body is None:
        logger.warning("tool_rejected tool=%s reason=request_too_large", expected_tool)
        return JSONResponse({"error": "request_too_large"}, status_code=413)

    rejected = authenticate(raw_body, request.headers, settings)
    if rejected is not None:
        logger.warning("tool_rejected tool=%s reason=%s", expected_tool, rejected)
        return JSONResponse({"error": rejected}, status_code=401)

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid_json"}, status_code=400)

    parsed = ADAPTER.normalize_tool_calls(payload)
    if parsed is None:
        return JSONResponse({"error": "invalid_request_envelope"}, status_code=400)
    tool_calls, call_ref = parsed.calls, parsed.call

    if database is None:
        return JSONResponse({"error": "database_unavailable"}, status_code=503)

    async with database.session() as session:
        tenant = await resolve_tenant(session, call_ref)
        if tenant is None:
            logger.warning(
                "unknown_tenant phone_id=%s number=%s",
                call_ref.vapi_phone_number_id,
                mask_phone(call_ref.to_number or ""),
            )
            return JSONResponse(render_tool_results(_unknown_tenant(tool_calls)))

        if not _allow(request, tenant.id, expected_tool):
            return JSONResponse({"error": "rate_limited"}, status_code=429)

        call_row = await _ensure_call(session, tenant, call_ref)
        if call_row is None:
            logger.warning(
                "call_tenant_mismatch call_id=%s phone_id=%s",
                call_ref.vapi_call_id,
                call_ref.vapi_phone_number_id,
            )
            return JSONResponse(render_tool_results(_unknown_tenant(tool_calls)))
        now = _now(settings)
        results = [
            await _run_one(session, calendar, tenant, call_row, expected_tool, tool_call, now)
            for tool_call in tool_calls
        ]

    return JSONResponse(render_tool_results(results))


async def _run_one(
    session: AsyncSession,
    calendar: CalendarAdapter,
    tenant: Tenant,
    call_row: Call,
    expected_tool: str,
    tool_call: ToolCallCommand,
    now: datetime,
) -> ToolCallOutcome:
    if tool_call.name != expected_tool:
        return ToolCallOutcome(tool_call_id=tool_call.tool_call_id, error="unknown tool")

    arguments = _arguments(tool_call.arguments)
    if arguments is None:
        return ToolCallOutcome(tool_call_id=tool_call.tool_call_id, error="invalid arguments")

    # A rollback below expires every ORM instance in the session, so identity has to be
    # read once up front instead of after the except blocks.
    tenant_id = tenant.id
    call_id = call_row.id
    vapi_call_id = call_row.vapi_call_id

    replay = await _replay(session, tenant_id, tool_call.tool_call_id, expected_tool)
    if replay is not None:
        return ToolCallOutcome(tool_call_id=tool_call.tool_call_id, result=replay)

    started = time.perf_counter()
    try:
        async with asyncio.timeout(TOOL_TIMEOUT_SECONDS):
            payload, ok, error_code = await _run_tool(
                expected_tool, session, calendar, tenant, call_row, arguments, now
            )
    except TimeoutError:
        await session.rollback()
        payload, ok, error_code = failed("timeout"), False, "timeout"
    except Exception:
        await session.rollback()
        logger.exception(
            "tool_crashed tool=%s tool_call_id=%s call_id=%s",
            expected_tool,
            tool_call.tool_call_id,
            vapi_call_id,
        )
        payload, ok, error_code = failed("internal_error"), False, "internal_error"

    latency_ms = round((time.perf_counter() - started) * 1000)
    stored = await _record(
        session,
        tenant_id,
        call_id,
        expected_tool,
        tool_call.tool_call_id,
        arguments,
        payload,
        ok,
        error_code,
        latency_ms,
    )
    logger.info(
        "tool_call tool=%s call_id=%s tool_call_id=%s ok=%s reason=%s latency_ms=%s",
        expected_tool,
        vapi_call_id,
        tool_call.tool_call_id,
        ok,
        error_code,
        latency_ms,
    )
    return ToolCallOutcome(tool_call_id=tool_call.tool_call_id, result=stored)


async def _run_tool(
    tool: str,
    session: AsyncSession,
    calendar: CalendarAdapter,
    tenant: Tenant,
    call_row: Call,
    arguments: dict[str, Any],
    now: datetime,
) -> ToolResult:
    match tool:
        case "check_availability":
            return await _check_availability(calendar, tenant, arguments, now)
        case "book_appointment":
            return await _book(session, calendar, tenant, call_row, arguments, now)
        case "reschedule_appointment":
            return await _reschedule(session, calendar, tenant, call_row, arguments, now)
        case "cancel_appointment":
            return await _cancel(session, calendar, tenant, call_row, arguments)
        case _:
            return await _take_message(session, tenant, call_row, arguments)


async def _check_availability(
    calendar: CalendarAdapter,
    tenant: Tenant,
    arguments: dict[str, Any],
    now: datetime,
) -> ToolResult:
    try:
        request = CheckAvailabilityRequest(**arguments)
    except ValidationError as error:
        return _failure(business_reason(error))

    config = AvailabilityConfig.from_tenant(tenant)
    if config.service(request.service) is None:
        return _failure("invalid_service")

    horizon = now + timedelta(days=config.booking_window_days)
    try:
        busy = await calendar.list_busy(now, horizon)
    except CalendarError:
        return _failure("calendar_unavailable")

    availability = generate_slots(
        config,
        request.service,
        now,
        busy,
        date.fromisoformat(request.preferred_date) if request.preferred_date else None,
        request.preferred_window,
    )
    response = CheckAvailabilityResponse(
        status="ok",
        open_now=open_now(config, now),
        timezone=availability.timezone,
        slots=list(availability.slots),
    )
    return response.model_dump(exclude_none=True), True, None


async def _book(
    session: AsyncSession,
    calendar: CalendarAdapter,
    tenant: Tenant,
    call_row: Call,
    arguments: dict[str, Any],
    now: datetime,
) -> ToolResult:
    try:
        request = BookAppointmentRequest(**arguments)
    except ValidationError as error:
        return _failure(business_reason(error))
    start = _slot(request.slot_start)
    if start is None:
        return _failure("invalid_slot")

    result = await book_appointment(
        session,
        calendar,
        tenant=tenant,
        call_id=call_row.id,
        service=request.service,
        starts_at=start,
        customer_name=request.customer_name,
        customer_phone=request.customer_phone,
        now_utc=now,
    )
    response = BookAppointmentResponse(
        status=result.status,
        appointment_id=_uuid_text(result.appointment_id),
        calendar_event_id=result.calendar_event_id,
        calendar_event_key=result.calendar_event_key,
        alternatives=list(result.alternatives),
        reason=result.reason,
    )
    return _to_result(response.model_dump(exclude_none=True), result)


async def _reschedule(
    session: AsyncSession,
    calendar: CalendarAdapter,
    tenant: Tenant,
    call_row: Call,
    arguments: dict[str, Any],
    now: datetime,
) -> ToolResult:
    try:
        request = RescheduleAppointmentRequest(**arguments)
    except ValidationError as error:
        return _failure(business_reason(error))
    original_id = _appointment_id(request.original_appointment_id)
    if original_id is INVALID_APPOINTMENT_ID:
        return _failure("invalid_appointment_id")
    original_start = _slot(request.original_slot_start)
    new_start = _slot(request.new_slot_start)
    if original_start is None or new_start is None:
        return _failure("invalid_slot")

    result = await reschedule_appointment(
        session,
        calendar,
        tenant=tenant,
        call_id=call_row.id,
        original_appointment_id=original_id,
        original_slot_start=original_start,
        new_starts_at=new_start,
        customer_name=request.customer_name,
        customer_phone=request.customer_phone,
        now_utc=now,
    )
    response = RescheduleAppointmentResponse(
        status=result.status,
        appointment_id=_uuid_text(result.appointment_id),
        original_appointment_id=_uuid_text(result.original_appointment_id),
        calendar_event_id=result.calendar_event_id,
        alternatives=list(result.alternatives),
        reason=result.reason,
    )
    return _to_result(response.model_dump(exclude_none=True), result)


async def _cancel(
    session: AsyncSession,
    calendar: CalendarAdapter,
    tenant: Tenant,
    call_row: Call,
    arguments: dict[str, Any],
) -> ToolResult:
    try:
        request = CancelAppointmentRequest(**arguments)
    except ValidationError as error:
        return _failure(business_reason(error))
    original_id = _appointment_id(request.original_appointment_id)
    if original_id is INVALID_APPOINTMENT_ID:
        return _failure("invalid_appointment_id")
    original_start = _slot(request.original_slot_start)
    if original_start is None:
        return _failure("invalid_slot")

    result = await cancel_appointment(
        session,
        calendar,
        tenant=tenant,
        call_id=call_row.id,
        original_appointment_id=original_id,
        original_slot_start=original_start,
        customer_name=request.customer_name,
        customer_phone=request.customer_phone,
    )
    response = CancelAppointmentResponse(
        status=result.status,
        appointment_id=_uuid_text(result.appointment_id),
        calendar_event_id=result.calendar_event_id,
        reason=result.reason,
    )
    return _to_result(response.model_dump(exclude_none=True), result)


async def _take_message(
    session: AsyncSession,
    tenant: Tenant,
    call_row: Call,
    arguments: dict[str, Any],
) -> ToolResult:
    try:
        request = TakeMessageRequest(**arguments)
    except ValidationError as error:
        return _failure(business_reason(error))

    callback_id = await record_callback(
        session,
        tenant_id=tenant.id,
        call_id=call_row.id,
        customer_name=request.customer_name,
        customer_phone=request.customer_phone,
        reason=request.reason,
        best_time=request.best_time,
    )
    response = TakeMessageResponse(status="recorded", callback_id=str(callback_id))
    return response.model_dump(exclude_none=True), True, None


async def _record(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    tool_name: str,
    tool_call_id: str,
    request_payload: dict[str, Any],
    response_payload: dict[str, Any],
    ok: bool,
    error_code: str | None,
    latency_ms: int,
) -> dict[str, Any]:
    statement = (
        insert(ToolInvocation.__table__)
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            call_id=call_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            request=request_payload,
            response=response_payload,
            ok=ok,
            error_code=error_code,
            latency_ms=latency_ms,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "tool_call_id", "tool_name"])
        .returning(ToolInvocation.__table__.c.response)
    )
    stored = (await session.execute(statement)).scalar_one_or_none()
    await session.commit()
    if stored is not None:
        return stored
    return await session.scalar(
        select(ToolInvocation.response).where(
            ToolInvocation.tenant_id == tenant_id,
            ToolInvocation.tool_call_id == tool_call_id,
            ToolInvocation.tool_name == tool_name,
        )
    ) or response_payload


async def _replay(
    session: AsyncSession, tenant_id: uuid.UUID, tool_call_id: str, tool_name: str
) -> dict[str, Any] | None:
    return await session.scalar(
        select(ToolInvocation.response).where(
            ToolInvocation.tenant_id == tenant_id,
            ToolInvocation.tool_call_id == tool_call_id,
            ToolInvocation.tool_name == tool_name,
        )
    )


async def _ensure_call(session: AsyncSession, tenant: Tenant, call_ref: CallRef) -> Call | None:
    existing = await session.scalar(
        select(Call).where(Call.vapi_call_id == call_ref.vapi_call_id, Call.tenant_id == tenant.id)
    )
    if existing is not None:
        return existing
    owner = await session.scalar(
        select(Call.tenant_id).where(Call.vapi_call_id == call_ref.vapi_call_id)
    )
    if owner is not None:
        return None

    # Tools can arrive before the status webhook, so the call row is created here if missing.
    statement = (
        insert(Call.__table__)
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant.id,
            vapi_call_id=call_ref.vapi_call_id,
            from_number=call_ref.from_number or "",
            to_number=call_ref.to_number or tenant.phone_number_e164,
            finalization_status="open",
            transferred_to_human=False,
        )
        .on_conflict_do_nothing(index_elements=["vapi_call_id"])
        .returning(Call.__table__.c.id)
    )
    inserted = (await session.execute(statement)).scalar_one_or_none()
    await session.commit()
    if inserted is not None:
        return await session.get(Call, inserted)
    return await session.scalar(
        select(Call).where(Call.vapi_call_id == call_ref.vapi_call_id, Call.tenant_id == tenant.id)
    )


def _unknown_tenant(tool_calls: list[ToolCallCommand]) -> list[ToolCallOutcome]:
    return [
        ToolCallOutcome(tool_call_id=tool_call.tool_call_id, result=failed("unknown_tenant"))
        for tool_call in tool_calls
    ]


def _arguments(value: Any) -> dict[str, Any] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    return value if isinstance(value, dict) else None


def _allow(request: Request, tenant_id: uuid.UUID, tool: str) -> bool:
    limiter = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        return True
    return limiter.allow(f"{tenant_id}:{tool}")


def _now(settings: Settings) -> datetime:
    if settings.eval_clock_utc:
        parsed = datetime.fromisoformat(settings.eval_clock_utc.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return datetime.now(UTC)


def _slot(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _appointment_id(value: str | None) -> uuid.UUID | None | object:
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return INVALID_APPOINTMENT_ID


def _uuid_text(value: uuid.UUID | None) -> str | None:
    return str(value) if value is not None else None


def _to_result(payload: dict[str, Any], result: AppointmentResult) -> ToolResult:
    return payload, result.status not in ("failed", "not_found", "verification_failed"), result.reason


def _failure(reason: str) -> ToolResult:
    return failed(reason), False, reason

