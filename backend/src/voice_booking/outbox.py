"""Durable post-call queue: the webhook only enqueues, the worker executes.

Keys are deterministic per call and job type, so a duplicate or out-of-order report cannot
create a second summary or a second CRM note.
"""

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends
from sqlalchemy import exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.alerts import raise_alert
from voice_booking.calendar_adapter import CalendarAdapter, CalendarDep
from voice_booking.config import Settings
from voice_booking.db import Database, DatabaseDep, SettingsDep
from voice_booking.idempotency import job_key, sms_confirmation_key
from voice_booking.models import (
    Appointment,
    Call,
    CallbackTask,
    NotificationDelivery,
    PostCallJob,
    Tenant,
)
from voice_booking.notifications import HttpNotifier, Notifier, compose_note, compose_sms
from voice_booking.observability import mask_phone
from voice_booking.reconciliation import (
    converge_missing_end_reports,
    reconcile_active_appointments,
    sweep_expired_reservations,
)
from voice_booking.summaries import (
    OpenAISummaryGenerator,
    SummaryGenerator,
    generate_summary,
    write_fallback_summary,
)

logger = logging.getLogger("voice_booking.outbox")

CALL_SCOPED_JOB_TYPES = ("summary", "hubspot_note")
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 30
CLAIM_BATCH = 20
POLL_INTERVAL_SECONDS = 2.0
MAINTENANCE_INTERVAL_SECONDS = 15.0
PHONE_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")

# A later node never overtakes an earlier one that is still queued or running.
PREDECESSORS = {"hubspot_note": ("summary",), "sms_confirmation": ("summary", "hubspot_note")}


def job_idempotency_key(call_id: uuid.UUID, job_type: str) -> str:
    return job_key(call_id, job_type)


async def enqueue_call_jobs(session: AsyncSession, call: Call) -> None:
    """SMS is not enqueued here: its key includes the appointment id, known only after booking."""
    rows = [
        {
            "tenant_id": call.tenant_id,
            "call_id": call.id,
            "job_type": job_type,
            "status": "pending",
            "idempotency_key": job_idempotency_key(call.id, job_type),
        }
        for job_type in CALL_SCOPED_JOB_TYPES
    ]
    statement = (
        insert(PostCallJob.__table__)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    await session.execute(statement)


async def enqueue_sms_confirmation(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    appointment_id: uuid.UUID | None = None,
) -> None:
    """Keyed by appointment, so a replay of the same booking cannot send a second SMS."""
    statement = (
        insert(PostCallJob.__table__)
        .values(
            tenant_id=tenant_id,
            call_id=call_id,
            job_type="sms_confirmation",
            status="pending",
            idempotency_key=sms_confirmation_key(call_id, appointment_id),
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    await session.execute(statement)


async def claim(session: AsyncSession, *, now_utc: datetime) -> PostCallJob | None:
    """Atomically take one due job; a locked row is skipped instead of waited on."""
    due = (
        select(PostCallJob)
        .where(
            PostCallJob.status == "pending",
            or_(PostCallJob.next_attempt_at.is_(None), PostCallJob.next_attempt_at <= now_utc),
        )
        .order_by(PostCallJob.created_at)
        .limit(CLAIM_BATCH)
        .with_for_update(skip_locked=True)
    )
    for job in (await session.scalars(due)).all():
        if await _predecessor_open(session, job):
            continue
        job.status = "running"
        job.attempt_count += 1
        await session.flush()
        return job
    return None


async def _predecessor_open(session: AsyncSession, job: PostCallJob) -> bool:
    predecessors = PREDECESSORS.get(job.job_type)
    if not predecessors:
        return False
    statement = select(
        exists().where(
            PostCallJob.call_id == job.call_id,
            PostCallJob.job_type.in_(predecessors),
            PostCallJob.status.in_(("pending", "running")),
        )
    )
    return bool(await session.scalar(statement))


class OutboxWorker:
    """The only place post-call work runs; the webhook never waits for it."""

    def __init__(
        self,
        database: Database,
        settings: Settings,
        *,
        generator: SummaryGenerator | None,
        notifier: Notifier,
        calendar: CalendarAdapter,
        interval_seconds: float = POLL_INTERVAL_SECONDS,
        maintenance_interval_seconds: float = MAINTENANCE_INTERVAL_SECONDS,
    ) -> None:
        self._database = database
        self._settings = settings
        self._generator = generator
        self._notifier = notifier
        self._calendar = calendar
        self._interval = interval_seconds
        self._maintenance_interval = maintenance_interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._partial_twilio_warned = False
        self._hubspot_unconfigured_warned = False
        self._last_maintenance: float | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="post-call-outbox")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        close = getattr(self._notifier, "aclose", None)
        if close is not None:
            await close()

    async def run_once(self, *, now_utc: datetime | None = None) -> int:
        now = now_utc or datetime.now(UTC)
        handled = 0
        async with self._database.session() as session:
            while True:
                job = await claim(session, now_utc=now)
                if job is None:
                    return handled
                await session.commit()
                await self._execute(session, job, now)
                await session.commit()
                handled += 1

    async def run_maintenance(self, *, now_utc: datetime | None = None) -> None:
        """Recover what the request path could not finish: placeholders, drift, silent calls."""
        now = now_utc or datetime.now(UTC)
        async with self._database.session() as session:
            await converge_missing_end_reports(session, now_utc=now)
            await sweep_expired_reservations(session, self._calendar, now_utc=now)
            await reconcile_active_appointments(session, self._calendar, now_utc=now)

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                logger.exception("outbox_round_failed")
            await self._maintain_periodically()
            await asyncio.sleep(self._interval)

    async def _maintain_periodically(self) -> None:
        moment = time.monotonic()
        if (
            self._last_maintenance is not None
            and moment - self._last_maintenance < self._maintenance_interval
        ):
            return
        self._last_maintenance = moment
        try:
            await self.run_maintenance()
        except Exception:
            logger.exception("outbox_maintenance_failed")

    async def _execute(self, session: AsyncSession, job: PostCallJob, now_utc: datetime) -> None:
        # Rollback expires the row; the id read in the retry path must already be a plain local.
        job_id = job.id
        try:
            status = await self._run(session, job, now_utc)
        except Exception as error:
            await session.rollback()
            await self._schedule_retry(session, job_id=job_id, error=error, now_utc=now_utc)
            return
        job.status = status
        job.last_error = None
        await session.flush()

    async def _run(self, session: AsyncSession, job: PostCallJob, now_utc: datetime) -> str:
        call = await session.get(Call, job.call_id)
        if call is None:
            return "skipped"
        match job.job_type:
            case "summary":
                if self._generator is None:
                    logger.info(
                        "summary_skipped call_id=%s reason=llm_not_configured",
                        call.vapi_call_id,
                    )
                    return "skipped"
                await generate_summary(session, call, self._generator, now_utc)
                return "succeeded"
            case "hubspot_note":
                return await self._note(session, call, job)
            case "sms_confirmation":
                return await self._sms(session, call, job)
            case _:
                logger.warning("outbox_unknown_job job_type=%s", job.job_type)
                return "failed"

    async def _note(self, session: AsyncSession, call: Call, job: PostCallJob) -> str:
        if not self._settings.hubspot_token:
            self._warn_unconfigured_hubspot()
            return "skipped"
        appointment = await _latest_booked_appointment(session, call.id)
        summary = dict(call.summary or {})
        phone = (
            (appointment.customer_phone if appointment else None)
            or (summary.get("fields") or {}).get("customer_phone")
            or await _latest_callback_phone(session, call.id)
        )
        if not phone:
            logger.warning("hubspot_note_skipped call_id=%s reason=no_phone", call.vapi_call_id)
            return "skipped"
        body = compose_note(call_outcome=call.outcome, summary=summary, appointment=appointment)
        reference = await self._notifier.note(phone=phone, body=body)
        await _record_delivery(
            session,
            call=call,
            appointment=appointment,
            channel="hubspot_note",
            recipient=phone,
            provider_message_id=reference,
            attempt_count=job.attempt_count,
            idempotency_key=job.idempotency_key,
        )
        return "succeeded"

    async def _sms(self, session: AsyncSession, call: Call, job: PostCallJob) -> str:
        if not self._twilio_configured():
            self._warn_partial_twilio()
            return "skipped"
        appointment = await _latest_booked_appointment(session, call.id)
        phone = appointment.customer_phone if appointment else None
        if appointment is None or not isinstance(phone, str) or not PHONE_PATTERN.match(phone):
            logger.info("sms_skipped call_id=%s reason=no_confirmed_slot", call.vapi_call_id)
            return "skipped"
        tenant = await session.get(Tenant, call.tenant_id)
        body = compose_sms(
            tenant_name=tenant.display_name,
            starts_at=appointment.starts_at,
            timezone=tenant.timezone,
        )
        reference = await self._notifier.sms(to=phone, body=body)
        await _record_delivery(
            session,
            call=call,
            appointment=appointment,
            channel="sms_confirmation",
            recipient=phone,
            provider_message_id=reference,
            attempt_count=job.attempt_count,
            idempotency_key=job.idempotency_key,
        )
        return "succeeded"

    def _twilio_configured(self) -> bool:
        values = (
            self._settings.twilio_account_sid,
            self._settings.twilio_auth_token,
            self._settings.twilio_from_number,
        )
        return all(values)

    def _warn_partial_twilio(self) -> None:
        values = (
            self._settings.twilio_account_sid,
            self._settings.twilio_auth_token,
            self._settings.twilio_from_number,
        )
        if any(values) and not self._partial_twilio_warned:
            self._partial_twilio_warned = True
            logger.warning("twilio_partially_configured sms_treated_as_unset")

    def _warn_unconfigured_hubspot(self) -> None:
        if not self._hubspot_unconfigured_warned:
            self._hubspot_unconfigured_warned = True
            logger.info("hubspot_unconfigured hubspot_note_treated_as_unset")

    async def _schedule_retry(
        self,
        session: AsyncSession,
        *,
        job_id: uuid.UUID,
        error: Exception,
        now_utc: datetime,
    ) -> None:
        job = await session.get(PostCallJob, job_id)
        if job is None:
            return
        job.last_error = str(error)[:500]
        if job.attempt_count >= MAX_ATTEMPTS:
            job.status = "failed"
            await self._terminal_summary_fallback(session, job, now_utc)
            await raise_alert(
                session,
                tenant_id=job.tenant_id,
                call_id=job.call_id,
                alert_type="outbox_failure",
                severity="warning",
                message=f"Post-call job {job.job_type} failed after {job.attempt_count} attempts",
                dedup_key=f"outbox_failure:{job.id}",
            )
        else:
            job.status = "pending"
            job.next_attempt_at = now_utc + timedelta(
                seconds=RETRY_DELAY_SECONDS * job.attempt_count
            )
        await session.commit()

    @staticmethod
    async def _terminal_summary_fallback(
        session: AsyncSession, job: PostCallJob, now_utc: datetime
    ) -> None:
        """An exhausted summary still leaves a reviewable record behind."""
        if job.job_type != "summary":
            return
        call = await session.get(Call, job.call_id)
        if call is not None and call.summary is None:
            await write_fallback_summary(session, call, now_utc)


async def _latest_booked_appointment(
    session: AsyncSession, call_id: uuid.UUID
) -> Appointment | None:
    statement = (
        select(Appointment)
        .where(Appointment.call_id == call_id, Appointment.status == "booked")
        .order_by(Appointment.starts_at.desc())
        .limit(1)
    )
    return await session.scalar(statement)


async def _latest_callback_phone(session: AsyncSession, call_id: uuid.UUID) -> str | None:
    """SIP calls carry no caller id, so a message left on the call is the only phone source."""
    statement = (
        select(CallbackTask.customer_phone)
        .where(CallbackTask.call_id == call_id)
        .order_by(CallbackTask.created_at.desc())
        .limit(1)
    )
    return await session.scalar(statement)


async def _record_delivery(
    session: AsyncSession,
    *,
    call: Call,
    appointment: Appointment | None,
    channel: str,
    recipient: str,
    provider_message_id: str,
    attempt_count: int,
    idempotency_key: str,
) -> None:
    statement = insert(NotificationDelivery.__table__).values(
        tenant_id=call.tenant_id,
        call_id=call.id,
        appointment_id=appointment.id if appointment else None,
        channel=channel,
        recipient_ref=mask_phone(recipient),
        idempotency_key=idempotency_key,
        provider_message_id=provider_message_id,
        status="sent",
        attempt_count=attempt_count,
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["idempotency_key"],
            set_={
                "provider_message_id": statement.excluded.provider_message_id,
                "status": statement.excluded.status,
                "attempt_count": statement.excluded.attempt_count,
                "updated_at": datetime.now(UTC),
            },
        )
    )


async def outbox_scope(
    settings: SettingsDep, database: DatabaseDep, calendar: CalendarDep
) -> AsyncIterator[OutboxWorker | None]:
    """The worker starts with the database; a node whose integration is unset skips itself."""
    if database is None:
        yield None
        return
    generator = (
        OpenAISummaryGenerator.from_settings(settings) if settings.llm_api_key else None
    )
    worker = OutboxWorker(
        database,
        settings,
        generator=generator,
        notifier=HttpNotifier.from_settings(settings),
        calendar=calendar,
    )
    await worker.start()
    try:
        yield worker
    finally:
        await worker.stop()


OutboxDep = Annotated[OutboxWorker | None, Depends(outbox_scope, scope="lifespan")]