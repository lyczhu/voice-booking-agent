"""Booking is a saga: reserved row, calendar event, then booked with the event id written back.

Every failure path here ends in exactly one of three states - the slot is released, the caller
gets a callback task, or the row is parked in needs_reconciliation for the sweeper.
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text, update

from voice_booking import booking
from voice_booking.availability import WEEKDAYS
from voice_booking.booking import book_appointment, cancel_appointment, reschedule_appointment
from voice_booking.calendar_adapter import CalendarEvent, FakeCalendarAdapter
from voice_booking.idempotency import appointment_key
from voice_booking.models import Alert, Appointment, Call, CallbackTask, Tenant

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
OTHER_SLOT = datetime(2026, 3, 9, 16, 0, tzinfo=UTC)
NAME = "Acceptance C001"
PHONE = "+12025550101"


async def _tenant_and_call(session, vapi_call_id: str = "vapi-call-1") -> tuple[Tenant, Call]:
    tenant = Tenant(**TENANT_ROW)
    session.add(tenant)
    await session.flush()
    call = Call(
        tenant_id=tenant.id,
        vapi_call_id=vapi_call_id,
        from_number=PHONE,
        to_number="+12025550100",
        finalization_status="open",
        transferred_to_human=False,
    )
    session.add(call)
    await session.flush()
    return tenant, call


async def _book(
    session,
    calendar,
    tenant,
    call,
    *,
    starts_at: datetime = SLOT,
    service: str = "diagnostic",
    name: str = NAME,
    phone: str = PHONE,
):
    return await book_appointment(
        session,
        calendar,
        tenant=tenant,
        call_id=call.id,
        service=service,
        starts_at=starts_at,
        customer_name=name,
        customer_phone=phone,
        now_utc=NOW,
    )


async def _reschedule(
    session, calendar, tenant, call, original_id, *, new_starts_at=OTHER_SLOT, name=NAME
):
    return await reschedule_appointment(
        session,
        calendar,
        tenant=tenant,
        call_id=call.id,
        original_appointment_id=original_id,
        original_slot_start=SLOT,
        new_starts_at=new_starts_at,
        customer_name=name,
        customer_phone=PHONE,
        now_utc=NOW,
    )


async def _cancel(session, calendar, tenant, call, original_id):
    return await cancel_appointment(
        session,
        calendar,
        tenant=tenant,
        call_id=call.id,
        original_appointment_id=original_id,
        original_slot_start=SLOT,
        customer_name=NAME,
        customer_phone=PHONE,
    )


async def _count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model)) or 0


async def _appointment(session, appointment_id) -> dict:
    row = (
        await session.execute(
            select(
                Appointment.status,
                Appointment.calendar_event_id,
                Appointment.calendar_event_key,
                Appointment.rescheduled_from_id,
                Appointment.starts_at,
                Appointment.ends_at,
                Appointment.failure_code,
            ).where(Appointment.id == appointment_id)
        )
    ).one()
    return row._asdict()


async def test_booking_reserves_then_books_with_the_event_id_written_back(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()

    result = await _book(db_session, calendar, tenant, call)

    assert result.status == "booked"
    assert result.reason is None
    row = await _appointment(db_session, result.appointment_id)
    assert row["status"] == "booked"
    assert row["calendar_event_id"] == result.calendar_event_id
    assert row["starts_at"] == SLOT
    assert row["ends_at"] == SLOT + timedelta(minutes=30)
    assert [event.key for event in calendar.events] == [row["calendar_event_key"]]


async def test_booking_records_the_call_outcome_as_booked(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()

    result = await _book(db_session, calendar, tenant, call)

    assert result.status == "booked"
    assert await db_session.scalar(text("select outcome from call")) == "booked"


async def test_calendar_is_called_while_the_row_is_calendar_creating(db_session):
    tenant, call = await _tenant_and_call(db_session)
    observed: list[str] = []

    async def read_status() -> None:
        observed.append(await db_session.scalar(text("select status from appointment")))

    calendar = FakeCalendarAdapter(on_create=read_status)

    await _book(db_session, calendar, tenant, call)

    assert observed == ["calendar_creating"]


async def test_second_booking_on_the_same_slot_returns_two_alternatives(db_session):
    tenant, call = await _tenant_and_call(db_session)
    other_call = Call(
        tenant_id=tenant.id,
        vapi_call_id="vapi-call-2",
        from_number="+12025550102",
        to_number="+12025550100",
        finalization_status="open",
        transferred_to_human=False,
    )
    db_session.add(other_call)
    await db_session.flush()
    calendar = FakeCalendarAdapter()
    await _book(db_session, calendar, tenant, call)

    second = await _book(db_session, calendar, tenant, other_call)

    assert second.status == "slot_taken"
    assert 0 < len(second.alternatives) <= 2
    assert len(calendar.events) == 1
    assert await _count(db_session, Appointment) == 1


async def test_calendar_failure_releases_the_slot_and_leaves_a_callback(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter(fail={"create"})

    result = await _book(db_session, calendar, tenant, call)

    assert result.status == "failed"
    assert result.reason == "calendar_unavailable"
    assert (await _appointment(db_session, result.appointment_id))["status"] == "failed"
    assert await _count(db_session, CallbackTask) == 1
    assert await _count(db_session, Alert) == 1


async def test_an_existing_event_for_the_key_is_adopted_not_duplicated(db_session):
    tenant, call = await _tenant_and_call(db_session)
    key = appointment_key(tenant.id, call.id, SLOT)
    seeded = FakeCalendarAdapter(
        events=[CalendarEvent("evt-from-crash", key, SLOT, SLOT + timedelta(minutes=30))]
    )

    result = await _book(db_session, seeded, tenant, call)

    assert result.status == "booked"
    assert result.calendar_event_id == "evt-from-crash"
    assert seeded.create_calls == 0
    assert len(seeded.events) == 1


async def test_conflict_after_the_calendar_write_deletes_the_extra_event(db_session):
    tenant, call = await _tenant_and_call(db_session)

    async def another_agent_takes_the_slot() -> None:
        await db_session.execute(update(Appointment).values(status="failed"))
        db_session.add(
            Appointment(
                tenant_id=tenant.id,
                call_id=call.id,
                calendar_event_key="competitor",
                customer_name="Other",
                customer_phone="+12025550102",
                service="diagnostic",
                starts_at=SLOT,
                ends_at=SLOT + timedelta(minutes=30),
                status="booked",
                idempotency_key="competitor",
            )
        )
        await db_session.flush()

    calendar = FakeCalendarAdapter(on_create=another_agent_takes_the_slot)

    result = await _book(db_session, calendar, tenant, call)

    assert result.status == "slot_taken"
    assert calendar.events == []
    assert (await _appointment(db_session, result.appointment_id))["failure_code"] == "slot_taken"


async def test_failed_compensation_parks_the_row_for_reconciliation(db_session):
    tenant, call = await _tenant_and_call(db_session)
    expected_call_id = call.id

    async def another_agent_takes_the_slot() -> None:
        await db_session.execute(update(Appointment).values(status="failed"))
        db_session.add(
            Appointment(
                tenant_id=tenant.id,
                call_id=expected_call_id,
                calendar_event_key="competitor",
                customer_name="Other",
                customer_phone="+12025550102",
                service="diagnostic",
                starts_at=SLOT,
                ends_at=SLOT + timedelta(minutes=30),
                status="booked",
                idempotency_key="competitor",
            )
        )
        await db_session.flush()

    calendar = FakeCalendarAdapter(fail={"cancel"}, on_create=another_agent_takes_the_slot)

    result = await _book(db_session, calendar, tenant, call)

    assert result.status == "failed"
    assert result.reason == "needs_reconciliation"
    assert (await _appointment(db_session, result.appointment_id))["status"] == "needs_reconciliation"
    assert await _count(db_session, Alert) == 1
    assert await db_session.scalar(select(Alert.call_id)) == expected_call_id
    assert len(calendar.events) == 1


async def test_replay_returns_the_first_result_without_a_second_event(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()

    first = await _book(db_session, calendar, tenant, call)
    second = await _book(db_session, calendar, tenant, call)

    assert second.status == "booked"
    assert second.appointment_id == first.appointment_id
    assert second.calendar_event_id == first.calendar_event_id
    assert calendar.create_calls == 1
    assert await _count(db_session, Appointment) == 1


async def test_unknown_service_is_rejected_before_any_write(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()

    result = await _book(db_session, calendar, tenant, call, service="installation")

    assert result.status == "failed"
    assert result.reason == "invalid_service"
    assert await _count(db_session, Appointment) == 0
    assert calendar.create_calls == 0


async def test_reschedule_moves_the_same_event_and_cancels_the_original(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)

    moved = await _reschedule(db_session, calendar, tenant, call, first.appointment_id)

    assert moved.status == "rescheduled"
    assert moved.original_appointment_id == first.appointment_id
    assert moved.calendar_event_id == first.calendar_event_id
    assert len(calendar.events) == 1
    assert calendar.events[0].starts_at == OTHER_SLOT
    assert (await _appointment(db_session, first.appointment_id))["status"] == "cancelled"
    new_row = await _appointment(db_session, moved.appointment_id)
    assert new_row["status"] == "booked"
    assert new_row["rescheduled_from_id"] == first.appointment_id
    assert new_row["calendar_event_id"] == first.calendar_event_id


async def test_reschedule_records_the_call_outcome_as_rescheduled(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)

    moved = await _reschedule(db_session, calendar, tenant, call, first.appointment_id)

    assert moved.status == "rescheduled"
    assert await db_session.scalar(text("select outcome from call")) == "rescheduled"


async def test_reschedule_name_mismatch_returns_verification_failed(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)

    moved = await _reschedule(
        db_session, calendar, tenant, call, first.appointment_id, name="Someone Else"
    )

    assert moved.status == "verification_failed"
    assert await _count(db_session, Appointment) == 1
    assert calendar.move_calls == 0
    assert (await _appointment(db_session, first.appointment_id))["status"] == "booked"


async def test_reschedule_into_a_taken_slot_keeps_the_original_booked(db_session):
    tenant, call = await _tenant_and_call(db_session)
    other_call = Call(
        tenant_id=tenant.id,
        vapi_call_id="vapi-call-2",
        from_number="+12025550102",
        to_number="+12025550100",
        finalization_status="open",
        transferred_to_human=False,
    )
    db_session.add(other_call)
    await db_session.flush()
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)
    await _book(db_session, calendar, tenant, other_call, starts_at=OTHER_SLOT)

    moved = await _reschedule(db_session, calendar, tenant, call, first.appointment_id)

    assert moved.status == "slot_taken"
    assert len(moved.alternatives) <= 2
    assert (await _appointment(db_session, first.appointment_id))["status"] == "booked"
    assert calendar.move_calls == 0
    assert len(calendar.events) == 2


async def test_reschedule_calendar_failure_keeps_the_original_booked(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)
    calendar.fail.add("move")

    moved = await _reschedule(db_session, calendar, tenant, call, first.appointment_id)

    assert moved.status == "failed"
    assert moved.reason == "calendar_unavailable"
    assert (await _appointment(db_session, first.appointment_id))["status"] == "booked"
    assert (await _appointment(db_session, moved.appointment_id))["status"] == "failed"
    assert await _count(db_session, Alert) == 1


async def test_reschedule_confirmation_failure_parks_the_new_row(db_session, monkeypatch):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)

    async def database_goes_away(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(booking, "_confirm", database_goes_away)

    moved = await _reschedule(db_session, calendar, tenant, call, first.appointment_id)

    assert moved.status == "failed"
    assert moved.reason == "needs_reconciliation"
    assert (await _appointment(db_session, moved.appointment_id))["status"] == "needs_reconciliation"
    assert (await _appointment(db_session, first.appointment_id))["status"] == "booked"
    assert calendar.events[0].starts_at == OTHER_SLOT
    assert await _count(db_session, Alert) == 1


async def test_cancel_requires_both_sides_and_returns_cancelled(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)

    result = await _cancel(db_session, calendar, tenant, call, first.appointment_id)

    assert result.status == "cancelled"
    assert (await _appointment(db_session, first.appointment_id))["status"] == "cancelled"
    assert calendar.events == []


async def test_cancel_records_the_call_outcome_as_closed(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)

    result = await _cancel(db_session, calendar, tenant, call, first.appointment_id)

    assert result.status == "cancelled"
    assert await db_session.scalar(text("select outcome from call")) == "closed"


async def test_cancel_calendar_failure_keeps_the_appointment_booked(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)
    calendar.fail.add("cancel")

    result = await _cancel(db_session, calendar, tenant, call, first.appointment_id)

    assert result.status == "failed"
    assert result.reason == "calendar_unavailable"
    assert (await _appointment(db_session, first.appointment_id))["status"] == "booked"
    assert await _count(db_session, Alert) == 1


async def test_cancel_confirmation_failure_parks_the_row(db_session, monkeypatch):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()
    first = await _book(db_session, calendar, tenant, call)

    async def database_goes_away(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(booking, "_confirm", database_goes_away)

    result = await _cancel(db_session, calendar, tenant, call, first.appointment_id)

    assert result.status == "failed"
    assert result.reason == "needs_reconciliation"
    assert (await _appointment(db_session, first.appointment_id))["status"] == "needs_reconciliation"
    assert calendar.events == []
    assert await _count(db_session, Alert) == 1


async def test_cancel_of_an_unknown_appointment_returns_not_found(db_session):
    tenant, call = await _tenant_and_call(db_session)
    calendar = FakeCalendarAdapter()

    result = await _cancel(db_session, calendar, tenant, call, uuid.uuid4())

    assert result.status == "not_found"
    assert calendar.cancel_calls == 0