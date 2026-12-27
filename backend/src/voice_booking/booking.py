"""The booking saga: reserved row, calendar event, then booked with the event id written back.

A slot is only sold once the row is ``booked``, the event exists and its id is stored. Every
failure leaves the database in one of three states: the slot released, a callback task for the
office, or a row parked in ``needs_reconciliation`` for the sweeper.
"""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.alerts import raise_alert
from voice_booking.availability import AvailabilityConfig, BusyEvent, generate_slots
from voice_booking.calendar_adapter import CalendarAdapter, CalendarError, CalendarEvent
from voice_booking.idempotency import appointment_key, booking_fallback_key, reschedule_key
from voice_booking.models import Appointment, Call, CallbackTask, Tenant
from voice_booking.outbox import enqueue_sms_confirmation

CALENDAR_UNAVAILABLE = "calendar_unavailable"
NEEDS_RECONCILIATION = "needs_reconciliation"
SLOT_TAKEN = "slot_taken"
INVALID_SERVICE = "invalid_service"
INVALID_NAME = "invalid_name"
INVALID_PHONE = "invalid_phone"

ACTIVE_STATUSES = ("reserved", "calendar_creating", "booked", "needs_reconciliation")
PHONE_PATTERN = re.compile(r"\+[1-9]\d{7,14}")
NAME_BOUNDS = (2, 80)


@dataclass(frozen=True)
class AppointmentResult:
    status: str
    appointment_id: uuid.UUID | None = None
    original_appointment_id: uuid.UUID | None = None
    calendar_event_id: str | None = None
    calendar_event_key: str | None = None
    alternatives: tuple[str, ...] = ()
    reason: str | None = None


async def book_appointment(
    session: AsyncSession,
    calendar: CalendarAdapter,
    *,
    tenant: Tenant,
    call_id: uuid.UUID,
    service: str,
    starts_at: datetime,
    customer_name: str,
    customer_phone: str,
    now_utc: datetime,
) -> AppointmentResult:
    config = AvailabilityConfig.from_tenant(tenant)
    invalid = _invalid_arguments(config, service, customer_name, customer_phone)
    if invalid is not None:
        return AppointmentResult("failed", reason=invalid)

    # Read everything off the ORM row up front: a rollback expires it, and a refresh would
    # need to await inside a sync attribute access.
    tenant_id = tenant.id
    display_name = tenant.display_name
    name = customer_name.strip()
    phone = customer_phone.strip()
    start = _utc(starts_at)
    end = start + _duration(config, service)
    key = appointment_key(tenant_id, call_id, start)

    appointment_id = await _reserve(
        session,
        tenant_id=tenant_id,
        call_id=call_id,
        key=key,
        service=service,
        starts_at=start,
        ends_at=end,
        name=name,
        phone=phone,
    )
    if appointment_id is None:
        replay = await _find_by_key(session, key)
        if replay is not None:
            return _replay(replay)
        return await _slot_taken(session, calendar, config, tenant_id, service, start, now_utc)

    await _set_status(session, appointment_id, "calendar_creating")
    event = await _ensure_event(
        calendar,
        key=key,
        service=service,
        display_name=display_name,
        zone=config.timezone,
        starts_at=start,
        ends_at=end,
    )
    if event is None:
        await _fail_with_callback(session, tenant_id, call_id, appointment_id, name, phone)
        return AppointmentResult("failed", appointment_id, reason=CALENDAR_UNAVAILABLE)

    try:
        await _confirm(
            session,
            [(appointment_id, {"status": "booked", "calendar_event_id": event.event_id})],
        )
    except IntegrityError:
        await session.rollback()
        return await _discard_event(
            session,
            calendar,
            config,
            tenant_id,
            call_id,
            service,
            key,
            start,
            now_utc,
            appointment_id,
            event,
        )
    except Exception:
        await session.rollback()
        await _park(session, tenant_id, call_id, appointment_id)
        return AppointmentResult(
            "failed",
            appointment_id,
            calendar_event_id=event.event_id,
            calendar_event_key=key,
            reason=NEEDS_RECONCILIATION,
        )

    await _set_call_outcome(session, call_id, "booked")
    await enqueue_sms_confirmation(
        session, tenant_id=tenant_id, call_id=call_id, appointment_id=appointment_id
    )
    await _commit(session)

    return AppointmentResult(
        "booked", appointment_id, calendar_event_id=event.event_id, calendar_event_key=key
    )


async def reschedule_appointment(
    session: AsyncSession,
    calendar: CalendarAdapter,
    *,
    tenant: Tenant,
    call_id: uuid.UUID,
    original_appointment_id: uuid.UUID | None,
    original_slot_start: datetime,
    new_starts_at: datetime,
    customer_name: str,
    customer_phone: str,
    now_utc: datetime,
) -> AppointmentResult:
    config = AvailabilityConfig.from_tenant(tenant)
    invalid = _invalid_name_and_phone(customer_name, customer_phone)
    if invalid is not None:
        return AppointmentResult("failed", reason=invalid)

    tenant_id = tenant.id
    original = await _locate(session, tenant_id, original_appointment_id, original_slot_start)
    if original is None or original.status not in ("booked", "needs_reconciliation"):
        return AppointmentResult("not_found")
    if not _matches(original, customer_name, customer_phone):
        return AppointmentResult("verification_failed")

    # Rollback expires ORM instances; the ids read after it must already be plain locals.
    original_id = original.id
    event_id = original.calendar_event_id
    start = _utc(new_starts_at)
    duration = _duration(config, original.service)
    key = reschedule_key(tenant_id, call_id, original_id, start)

    new_id = await _reserve(
        session,
        tenant_id=tenant_id,
        call_id=call_id,
        key=key,
        service=original.service,
        starts_at=start,
        ends_at=start + duration,
        name=original.customer_name,
        phone=original.customer_phone,
        rescheduled_from_id=original_id,
    )
    if new_id is None:
        replay = await _find_by_key(session, key)
        if replay is not None:
            return _replay_reschedule(replay, original_id)
        taken = await _slot_taken(session, calendar, config, tenant_id, original.service, start, now_utc)
        return replace(taken, original_appointment_id=original_id)

    await _set_status(session, new_id, "calendar_creating")
    if not event_id:
        await _park(session, tenant_id, call_id, new_id)
        return AppointmentResult(
            "failed", new_id, original_id, calendar_event_key=key, reason=NEEDS_RECONCILIATION
        )

    try:
        await calendar.move(
            event_id,
            key=key,
            starts_at=start,
            ends_at=start + duration,
            timezone=config.timezone,
        )
    except CalendarError:
        await _set_status(session, new_id, "failed", failure_code=CALENDAR_UNAVAILABLE)
        await _calendar_alert(session, tenant_id, call_id, new_id, "move")
        await _commit(session)
        return AppointmentResult(
            "failed",
            new_id,
            original_id,
            calendar_event_id=event_id,
            reason=CALENDAR_UNAVAILABLE,
        )

    try:
        await _confirm(
            session,
            [
                (new_id, {"status": "booked", "calendar_event_id": event_id}),
                (original_id, {"status": "cancelled"}),
            ],
        )
    except Exception:
        await session.rollback()
        await _park(session, tenant_id, call_id, new_id)
        return AppointmentResult(
            "failed",
            new_id,
            original_id,
            calendar_event_id=event_id,
            calendar_event_key=key,
            reason=NEEDS_RECONCILIATION,
        )

    await _set_call_outcome(session, call_id, "rescheduled")
    await enqueue_sms_confirmation(
        session, tenant_id=tenant_id, call_id=call_id, appointment_id=new_id
    )
    await _commit(session)

    return AppointmentResult(
        "rescheduled",
        new_id,
        original_id,
        calendar_event_id=event_id,
        calendar_event_key=key,
    )


async def cancel_appointment(
    session: AsyncSession,
    calendar: CalendarAdapter,
    *,
    tenant: Tenant,
    call_id: uuid.UUID,
    original_appointment_id: uuid.UUID | None,
    original_slot_start: datetime,
    customer_name: str,
    customer_phone: str,
) -> AppointmentResult:
    invalid = _invalid_name_and_phone(customer_name, customer_phone)
    if invalid is not None:
        return AppointmentResult("failed", reason=invalid)

    tenant_id = tenant.id
    original = await _locate(session, tenant_id, original_appointment_id, original_slot_start)
    if original is None or original.status not in (*ACTIVE_STATUSES, "cancelled"):
        return AppointmentResult("not_found")
    if not _matches(original, customer_name, customer_phone):
        return AppointmentResult("verification_failed")

    # Rollback expires ORM instances; the ids read after it must already be plain locals.
    appointment_id = original.id
    event_id = original.calendar_event_id
    event_key = original.calendar_event_key
    if original.status == "cancelled":
        return AppointmentResult(
            "cancelled",
            appointment_id,
            calendar_event_id=event_id,
            calendar_event_key=event_key,
        )

    if event_id:
        try:
            await calendar.cancel(event_id)
        except CalendarError:
            await _calendar_alert(session, tenant_id, call_id, appointment_id, "cancel")
            await _commit(session)
            return AppointmentResult("failed", appointment_id, reason=CALENDAR_UNAVAILABLE)

    try:
        await _confirm(session, [(appointment_id, {"status": "cancelled"})])
    except Exception:
        await session.rollback()
        await _park(session, tenant_id, call_id, appointment_id)
        return AppointmentResult("failed", appointment_id, reason=NEEDS_RECONCILIATION)

    await _set_call_outcome(session, call_id, "closed")
    await _commit(session)

    return AppointmentResult(
        "cancelled",
        appointment_id,
        calendar_event_id=event_id,
        calendar_event_key=event_key,
    )


async def _set_call_outcome(session: AsyncSession, call_id: uuid.UUID, outcome: str) -> None:
    await session.execute(update(Call).where(Call.id == call_id).values(outcome=outcome))


async def _confirm(
    session: AsyncSession, updates: Sequence[tuple[uuid.UUID, dict[str, Any]]]
) -> None:
    for appointment_id, values in updates:
        await session.execute(
            update(Appointment).where(Appointment.id == appointment_id).values(**values)
        )
    await _commit(session)


async def _commit(session: AsyncSession) -> None:
    await session.commit()


async def _reserve(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    key: str,
    service: str,
    starts_at: datetime,
    ends_at: datetime,
    name: str,
    phone: str,
    rescheduled_from_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    # DO NOTHING without a target covers both the idempotency key and the active-slot index,
    # so a replay and a lost race are distinguishable afterwards instead of raising.
    statement = (
        insert(Appointment.__table__)
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            call_id=call_id,
            rescheduled_from_id=rescheduled_from_id,
            calendar_event_key=key,
            customer_name=name,
            customer_phone=phone,
            service=service,
            starts_at=starts_at,
            ends_at=ends_at,
            status="reserved",
            idempotency_key=key,
        )
        .on_conflict_do_nothing()
        .returning(Appointment.__table__.c.id)
    )
    inserted = (await session.execute(statement)).scalar_one_or_none()
    await _commit(session)
    return inserted


async def _set_status(
    session: AsyncSession, appointment_id: uuid.UUID, status: str, **values: Any
) -> None:
    await session.execute(
        update(Appointment)
        .where(Appointment.id == appointment_id)
        .values(status=status, **values)
    )
    await _commit(session)


async def _find_by_key(session: AsyncSession, key: str) -> Appointment | None:
    return await session.scalar(
        select(Appointment).where(Appointment.idempotency_key == key)
    )


async def _locate(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    appointment_id: uuid.UUID | None,
    slot_start: datetime,
) -> Appointment | None:
    if appointment_id is not None:
        row = await session.get(Appointment, appointment_id)
        return row if row is not None and row.tenant_id == tenant_id else None
    return await session.scalar(
        select(Appointment).where(
            Appointment.tenant_id == tenant_id,
            Appointment.starts_at == _utc(slot_start),
        )
    )


async def _ensure_event(
    calendar: CalendarAdapter,
    *,
    key: str,
    service: str,
    display_name: str,
    zone: str,
    starts_at: datetime,
    ends_at: datetime,
) -> CalendarEvent | None:
    try:
        existing = await calendar.find_by_key(key)
        if existing:
            return existing[0]
        return await calendar.create(
            key=key,
            summary=f"{display_name}: {service}",
            starts_at=starts_at,
            ends_at=ends_at,
            timezone=zone,
            description=f"Booked by the voice assistant (key {key})",
        )
    except CalendarError:
        return None


async def _discard_event(
    session: AsyncSession,
    calendar: CalendarAdapter,
    config: AvailabilityConfig,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    service: str,
    key: str,
    starts_at: datetime,
    now_utc: datetime,
    appointment_id: uuid.UUID,
    event: CalendarEvent,
) -> AppointmentResult:
    try:
        await calendar.cancel(event.event_id)
    except CalendarError:
        await _park(session, tenant_id, call_id, appointment_id)
        return AppointmentResult(
            "failed",
            appointment_id,
            calendar_event_id=event.event_id,
            calendar_event_key=key,
            reason=NEEDS_RECONCILIATION,
        )
    await _set_status(session, appointment_id, "failed", failure_code=SLOT_TAKEN)
    taken = await _slot_taken(session, calendar, config, tenant_id, service, starts_at, now_utc)
    return replace(taken, appointment_id=appointment_id)


async def _slot_taken(
    session: AsyncSession,
    calendar: CalendarAdapter,
    config: AvailabilityConfig,
    tenant_id: uuid.UUID,
    service: str,
    starts_at: datetime,
    now_utc: datetime,
) -> AppointmentResult:
    alternatives = await _alternatives(
        session, calendar, config, tenant_id, service, starts_at, now_utc
    )
    return AppointmentResult(SLOT_TAKEN, alternatives=alternatives)


async def _alternatives(
    session: AsyncSession,
    calendar: CalendarAdapter,
    config: AvailabilityConfig,
    tenant_id: uuid.UUID,
    service: str,
    starts_at: datetime,
    now_utc: datetime,
) -> tuple[str, ...]:
    zone = config.zone
    horizon = now_utc + timedelta(days=config.booking_window_days)
    busy = list(await _calendar_busy(calendar, now_utc, horizon))
    rows = await session.execute(
        select(Appointment.starts_at, Appointment.ends_at).where(
            Appointment.tenant_id == tenant_id,
            Appointment.status.in_(ACTIVE_STATUSES),
            Appointment.starts_at >= now_utc,
            Appointment.starts_at < horizon,
        )
    )
    busy.extend(BusyEvent(start, end) for start, end in rows)
    requested = starts_at.astimezone(zone).isoformat()
    availability = generate_slots(
        config,
        service,
        now_utc,
        busy,
        preferred_date=starts_at.astimezone(zone).date(),
    )
    return tuple(slot for slot in availability.slots if slot != requested)[:2]


async def _calendar_busy(
    calendar: CalendarAdapter, time_min: datetime, time_max: datetime
) -> Sequence[BusyEvent]:
    try:
        return await calendar.list_busy(time_min, time_max)
    except CalendarError:
        return ()


async def _fail_with_callback(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    appointment_id: uuid.UUID,
    name: str,
    phone: str,
) -> None:
    await _set_status(session, appointment_id, "failed", failure_code=CALENDAR_UNAVAILABLE)
    await session.execute(
        insert(CallbackTask.__table__)
        .values(
            tenant_id=tenant_id,
            call_id=call_id,
            customer_name=name,
            customer_phone=phone,
            reason="Booking failed: the calendar was unavailable; the caller expects a callback",
            status="open",
            idempotency_key=booking_fallback_key(tenant_id, call_id),
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    await _calendar_alert(session, tenant_id, call_id, appointment_id, "create")
    await _commit(session)


async def _park(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID | None,
    appointment_id: uuid.UUID,
) -> None:
    await _set_status(session, appointment_id, NEEDS_RECONCILIATION)
    await raise_alert(
        session,
        tenant_id=tenant_id,
        call_id=call_id,
        alert_type=NEEDS_RECONCILIATION,
        severity="critical",
        message=f"appointment {appointment_id} needs reconciliation",
        dedup_key=f"{NEEDS_RECONCILIATION}:{appointment_id}",
    )
    await _commit(session)


async def _calendar_alert(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    appointment_id: uuid.UUID,
    action: str,
) -> None:
    await raise_alert(
        session,
        tenant_id=tenant_id,
        call_id=call_id,
        alert_type="calendar_failure",
        severity="critical",
        message=f"calendar {action} failed for appointment {appointment_id}",
        dedup_key=f"calendar_failure:{appointment_id}:{action}",
    )


def _replay(row: Appointment) -> AppointmentResult:
    if row.status == "booked":
        return AppointmentResult(
            "booked",
            row.id,
            calendar_event_id=row.calendar_event_id,
            calendar_event_key=row.calendar_event_key,
        )
    if row.status == "cancelled":
        return AppointmentResult("failed", row.id, reason="cancelled")
    return AppointmentResult(
        "failed",
        row.id,
        calendar_event_id=row.calendar_event_id,
        calendar_event_key=row.calendar_event_key,
        reason=row.failure_code or row.status,
    )


def _replay_reschedule(row: Appointment, original_id: uuid.UUID) -> AppointmentResult:
    if row.status == "booked":
        return AppointmentResult(
            "rescheduled",
            row.id,
            original_id,
            calendar_event_id=row.calendar_event_id,
            calendar_event_key=row.calendar_event_key,
        )
    return replace(_replay(row), original_appointment_id=original_id)


def _invalid_arguments(
    config: AvailabilityConfig, service: str, name: str, phone: str
) -> str | None:
    if config.service(service) is None:
        return INVALID_SERVICE
    return _invalid_name_and_phone(name, phone)


def _invalid_name_and_phone(name: str, phone: str) -> str | None:
    stripped = (name or "").strip()
    low, high = NAME_BOUNDS
    if not low <= len(stripped) <= high:
        return INVALID_NAME
    if not PHONE_PATTERN.fullmatch((phone or "").strip()):
        return INVALID_PHONE
    return None


def _matches(original: Appointment, name: str, phone: str) -> bool:
    return (
        original.customer_phone == phone.strip()
        and original.customer_name.strip().lower() == name.strip().lower()
    )


def _duration(config: AvailabilityConfig, service: str) -> timedelta:
    configured = config.service(service)
    minutes = configured.minutes if configured else config.slot_minutes
    return timedelta(minutes=max(minutes, config.slot_minutes))


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)