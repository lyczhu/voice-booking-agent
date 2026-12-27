"""Recovery: expired placeholders, crash leftovers and drift between calendar and database.

Reconciliation never rewrites a healthy row on its own; it either repairs a placeholder (which
never reached ``booked``) or raises an alert and leaves the decision to a human.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from voice_booking.availability import WEEKDAYS
from voice_booking.booking import book_appointment
from voice_booking.calendar_adapter import (
    CalendarEvent,
    CalendarUnavailable,
    FakeCalendarAdapter,
)
from voice_booking.models import Alert, Appointment, Call, Tenant
from voice_booking.reconciliation import (
    converge_missing_end_reports,
    reconcile_active_appointments,
    sweep_expired_reservations,
)

BUSINESS_HOURS = {
    **{day: [{"open": "09:00", "close": "17:00"}] for day in WEEKDAYS},
    "closures": [],
}
TENANT_ROW = {
    "slug": "hvac",
    "display_name": "HVAC",
    "timezone": "America/New_York",
    "business_hours": BUSINESS_HOURS,
    "services": [{"code": "diagnostic", "label": "Diagnostic visit", "minutes": 30}],
    "transfer_number": "+12025550150",
    "calendar_id": "calendar-1",
    "phone_number_e164": "+12025550100",
    "vapi_phone_number_id": "pn-1",
    "booking_window_days": 14,
    "slot_minutes": 30,
    "booking_buffer_minutes": 0,
}
NOW = datetime(2026, 3, 9, 12, 0, tzinfo=UTC)
SLOT = datetime(2026, 3, 9, 14, 0, tzinfo=UTC)
NAME = "Acceptance C001"
PHONE = "+12025550101"


async def _tenant_and_call(session) -> tuple[Tenant, Call]:
    tenant = Tenant(**TENANT_ROW)
    session.add(tenant)
    await session.flush()
    call = Call(
        tenant_id=tenant.id,
        vapi_call_id="vapi-call-1",
        from_number=PHONE,
        to_number="+12025550100",
        finalization_status="open",
        transferred_to_human=False,
    )
    session.add(call)
    await session.flush()
    return tenant, call


async def _booked(session, calendar, tenant, call):
    result = await book_appointment(
        session,
        calendar,
        tenant=tenant,
        call_id=call.id,
        service="diagnostic",
        starts_at=SLOT,
        customer_name=NAME,
        customer_phone=PHONE,
        now_utc=NOW,
    )
    assert result.status == "booked"
    return result


async def _placeholder(session, tenant, call, *, age_seconds: int) -> Appointment:
    row = Appointment(
        tenant_id=tenant.id,
        call_id=call.id,
        calendar_event_key="stale-key",
        customer_name=NAME,
        customer_phone=PHONE,
        service="diagnostic",
        starts_at=SLOT,
        ends_at=SLOT + timedelta(minutes=30),
        status="reserved",
        idempotency_key="stale-key",
        created_at=NOW - timedelta(seconds=age_seconds),
    )
    session.add(row)
    await session.commit()
    return row


async def _status(session, appointment_id) -> str:
    return await session.scalar(select(Appointment.status).where(Appointment.id == appointment_id))


async def _alert_types(session) -> list[str]:
    return list(await session.scalars(select(Alert.type).order_by(Alert.type)))


class _UnavailableCalendar:
    async def find_by_key(self, key: str):
        raise CalendarUnavailable("calendar is down")

    async def list_busy(self, time_min, time_max):
        raise CalendarUnavailable("calendar is down")


async def test_sweeper_releases_an_expired_placeholder(db_session):
    tenant, call = await _tenant_and_call(db_session)
    row = await _placeholder(db_session, tenant, call, age_seconds=20)
    calendar = FakeCalendarAdapter()

    handled = await sweep_expired_reservations(db_session, calendar, now_utc=NOW)

    assert handled == 1
    assert await _status(db_session, row.id) == "failed"
    failure = await db_session.scalar(
        select(Appointment.failure_code).where(Appointment.id == row.id)
    )
    assert failure == "reservation_expired"


async def test_sweeper_leaves_a_fresh_placeholder_alone(db_session):
    tenant, call = await _tenant_and_call(db_session)
    row = await _placeholder(db_session, tenant, call, age_seconds=5)

    handled = await sweep_expired_reservations(db_session, FakeCalendarAdapter(), now_utc=NOW)

    assert handled == 0
    assert await _status(db_session, row.id) == "reserved"


async def test_sweeper_recovers_a_placeholder_whose_event_exists(db_session):
    tenant, call = await _tenant_and_call(db_session)
    row = await _placeholder(db_session, tenant, call, age_seconds=20)
    calendar = FakeCalendarAdapter(
        events=[CalendarEvent("evt-1", "stale-key", SLOT, SLOT + timedelta(minutes=30))]
    )

    await sweep_expired_reservations(db_session, calendar, now_utc=NOW)

    assert await _status(db_session, row.id) == "booked"
    event_id = await db_session.scalar(
        select(Appointment.calendar_event_id).where(Appointment.id == row.id)
    )
    assert event_id == "evt-1"


async def test_reconciliation_alerts_on_a_missing_event(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    booked = await _booked(db_session, calendar, tenant, call)
    calendar.events.clear()

    handled = await reconcile_active_appointments(db_session, calendar, now_utc=NOW)

    assert handled == ["calendar_event_missing"]
    assert await _alert_types(db_session) == ["calendar_event_missing"]
    assert await _status(db_session, booked.appointment_id) == "booked"


async def test_reconciliation_alerts_on_a_moved_event(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    await _booked(db_session, calendar, tenant, call)
    moved = calendar.events[0]
    calendar.events[0] = CalendarEvent(
        moved.event_id, moved.key, SLOT + timedelta(hours=2), moved.ends_at + timedelta(hours=2)
    )

    handled = await reconcile_active_appointments(db_session, calendar, now_utc=NOW)

    assert handled == ["calendar_event_moved"]
    assert await _status(db_session, (await db_session.scalar(select(Appointment.id)))) == "booked"


async def test_reconciliation_alerts_on_duplicate_events(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    await _booked(db_session, calendar, tenant, call)
    original = calendar.events[0]
    calendar.events.append(
        CalendarEvent("evt-duplicate", original.key, original.starts_at, original.ends_at)
    )

    handled = await reconcile_active_appointments(db_session, calendar, now_utc=NOW)

    assert handled == ["calendar_event_duplicate"]


async def test_reconciliation_is_quiet_about_a_healthy_appointment(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    await _booked(db_session, calendar, tenant, call)

    handled = await reconcile_active_appointments(db_session, calendar, now_utc=NOW)

    assert handled == []
    assert await _alert_types(db_session) == []


async def test_reconciliation_alerts_only_once_per_problem(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    await _booked(db_session, calendar, tenant, call)
    calendar.events.clear()

    await reconcile_active_appointments(db_session, calendar, now_utc=NOW)
    await reconcile_active_appointments(db_session, calendar, now_utc=NOW + timedelta(minutes=5))

    assert await _alert_types(db_session) == ["calendar_event_missing"]


async def test_sweeper_waits_while_the_calendar_is_unreachable(db_session):
    tenant, call = await _tenant_and_call(db_session)
    row = await _placeholder(db_session, tenant, call, age_seconds=20)

    handled = await sweep_expired_reservations(
        db_session, _UnavailableCalendar(), now_utc=NOW
    )

    assert handled == 0
    assert await _status(db_session, row.id) == "reserved"


async def test_reconciliation_is_quiet_while_the_calendar_is_unreachable(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    await _booked(db_session, calendar, tenant, call)

    handled = await reconcile_active_appointments(
        db_session, _UnavailableCalendar(), now_utc=NOW
    )

    assert handled == []
    assert await _alert_types(db_session) == []


async def test_a_reportless_call_converges_to_its_last_trusted_outcome(db_session):
    tenant, call = await _tenant_and_call(db_session)
    call.outcome = "message_taken"
    call.ended_at = NOW - timedelta(seconds=61)
    await db_session.commit()

    converged = await converge_missing_end_reports(db_session, now_utc=NOW)

    assert converged == 1
    await db_session.refresh(call)
    assert call.outcome == "message_taken"
    assert call.finalization_status == "open"
    assert await _alert_types(db_session) == ["end_report_missing"]


async def test_a_reportless_call_without_an_outcome_converges_to_closed(db_session):
    tenant, call = await _tenant_and_call(db_session)
    call.ended_at = NOW - timedelta(seconds=61)
    await db_session.commit()

    await converge_missing_end_reports(db_session, now_utc=NOW)

    await db_session.refresh(call)
    assert call.outcome == "closed"
    assert await _alert_types(db_session) == ["end_report_missing"]


async def test_a_reportless_call_waits_for_the_grace_period_and_alerts_once(db_session):
    tenant, call = await _tenant_and_call(db_session)
    call.ended_at = NOW - timedelta(seconds=30)
    await db_session.commit()

    assert await converge_missing_end_reports(db_session, now_utc=NOW) == 0
    assert await _alert_types(db_session) == []

    later = NOW + timedelta(seconds=31)
    assert await converge_missing_end_reports(db_session, now_utc=later) == 1
    await converge_missing_end_reports(db_session, now_utc=later + timedelta(minutes=1))
    assert await _alert_types(db_session) == ["end_report_missing"]


async def test_a_final_call_is_not_converged(db_session):
    tenant, call = await _tenant_and_call(db_session)
    call.finalization_status = "final"
    call.ended_at = NOW - timedelta(seconds=600)
    await db_session.commit()

    assert await converge_missing_end_reports(db_session, now_utc=NOW) == 0
    assert await _alert_types(db_session) == []