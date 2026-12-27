"""Recovery for whatever the request path could not finish.

The sweeper owns placeholders that never reached ``booked``; reconciliation only reports drift
between the database and the calendar, because silently rewriting a booked appointment would
hide a real calendar problem from the office. A calendar that cannot be reached is not
evidence of drift, so both passes wait for the next round instead of guessing.
"""

from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.alerts import raise_alert
from voice_booking.calendar_adapter import CalendarAdapter, CalendarError, CalendarEvent
from voice_booking.models import Appointment, Call
from voice_booking.vapi_events import END_REPORT_GRACE_SECONDS, converge_without_end_report

RESERVATION_TTL_SECONDS = 15
MOVE_TOLERANCE_SECONDS = 60

CALENDAR_EVENT_MISSING = "calendar_event_missing"
CALENDAR_EVENT_MOVED = "calendar_event_moved"
CALENDAR_EVENT_DUPLICATE = "calendar_event_duplicate"
PLACEHOLDER_STATUSES = ("reserved", "calendar_creating")


async def sweep_expired_reservations(
    session: AsyncSession,
    calendar: CalendarAdapter,
    *,
    now_utc: datetime,
    ttl_seconds: int = RESERVATION_TTL_SECONDS,
) -> int:
    """Release expired placeholders, or recover them when the calendar already has the event."""
    cutoff = now_utc - timedelta(seconds=ttl_seconds)
    rows = (
        await session.execute(
            select(Appointment.id, Appointment.calendar_event_key).where(
                Appointment.status.in_(PLACEHOLDER_STATUSES),
                Appointment.created_at < cutoff,
            )
        )
    ).all()

    handled = 0
    for appointment_id, key in rows:
        events = await _events_for_key(calendar, key)
        if events is None:
            # Releasing the slot while the calendar is unreachable could duplicate the event
            # that was created before the request died.
            continue
        handled += 1
        if not events:
            await session.execute(
                update(Appointment)
                .where(Appointment.id == appointment_id)
                .values(status="failed", failure_code="reservation_expired")
            )
        else:
            await session.execute(
                update(Appointment)
                .where(Appointment.id == appointment_id)
                .values(status="booked", calendar_event_id=events[0].event_id)
            )
    await session.commit()
    return handled


async def reconcile_active_appointments(
    session: AsyncSession,
    calendar: CalendarAdapter,
    *,
    now_utc: datetime,
    horizon_days: int = 30,
) -> list[str]:
    rows = (
        await session.execute(
            select(
                Appointment.id,
                Appointment.tenant_id,
                Appointment.call_id,
                Appointment.calendar_event_key,
                Appointment.starts_at,
            ).where(
                Appointment.status == "booked",
                Appointment.starts_at >= now_utc - timedelta(days=1),
                Appointment.starts_at < now_utc + timedelta(days=horizon_days),
            )
        )
    ).all()

    raised: list[str] = []
    for appointment_id, tenant_id, call_id, key, starts_at in rows:
        events = await _events_for_key(calendar, key)
        if events is None:
            continue
        kind = _drift(events, starts_at)
        if kind is None:
            continue
        raised.append(kind)
        await raise_alert(
            session,
            tenant_id=tenant_id,
            call_id=call_id,
            alert_type=kind,
            severity="warning",
            message=f"appointment {appointment_id} drifted from the calendar: {kind}",
            dedup_key=f"reconciliation:{appointment_id}:{kind}",
        )
    await session.commit()
    return raised


def _drift(events: tuple[CalendarEvent, ...], starts_at: datetime) -> str | None:
    if not events:
        return CALENDAR_EVENT_MISSING
    if len(events) > 1:
        return CALENDAR_EVENT_DUPLICATE
    if abs((events[0].starts_at - starts_at).total_seconds()) > MOVE_TOLERANCE_SECONDS:
        return CALENDAR_EVENT_MOVED
    return None


async def _events_for_key(calendar: CalendarAdapter, key: str) -> tuple[CalendarEvent, ...] | None:
    """None means the calendar could not be read; an empty tuple means there is no event."""
    try:
        return tuple(await calendar.find_by_key(key))
    except CalendarError:
        return None


async def converge_missing_end_reports(
    session: AsyncSession,
    *,
    now_utc: datetime,
    grace_seconds: int = END_REPORT_GRACE_SECONDS,
) -> int:
    """Converge calls whose ended status arrived but the end-of-call report never did.

    The call stays non-final so a late report can still replace the transcript and costs.
    """
    cutoff = now_utc - timedelta(seconds=grace_seconds)
    calls = (
        await session.scalars(
            select(Call).where(
                Call.finalization_status != "final",
                Call.ended_at.is_not(None),
                Call.ended_at <= cutoff,
            )
        )
    ).all()
    for call in calls:
        report = converge_without_end_report(
            call.finalization_status, call.outcome, call.ended_at, now_utc, grace_seconds
        )
        if report is None:
            continue
        call.outcome = report.outcome
        await raise_alert(
            session,
            tenant_id=call.tenant_id,
            call_id=call.id,
            alert_type=report.alert_type,
            severity="warning",
            message=f"call {call.vapi_call_id} ended without an end-of-call report",
            dedup_key=f"{report.alert_type}:{call.id}",
        )
    await session.commit()
    return len(calls)