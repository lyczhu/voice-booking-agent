"""Fixtures are built from the suite file; a fault exists only when a scenario asks for one."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select

from tests.evals.fixtures import (
    build_calendar,
    reset_database,
    seed_case,
    seed_tenant,
    tenant_values,
)
from tests.evals.loader import load_suite
from voice_booking.calendar_adapter import CalendarUnavailable
from voice_booking.db import Database
from voice_booking.models import Appointment, Call, Tenant

SUITE_PATH = Path(__file__).resolve().parents[3] / "evals" / "calls.yaml"


@pytest.fixture(scope="module")
def suite():
    return load_suite(SUITE_PATH)


def test_the_tenant_mirrors_the_calendar_fixture(suite):
    values = tenant_values(suite)

    assert values["business_hours"]["monday"] == [{"open": "09:00", "close": "17:00"}]
    assert values["business_hours"]["closures"] == []
    assert values["services"] == [
        {"code": "diagnostic", "label": "Diagnostic visit", "minutes": 30},
        {"code": "no_heat", "label": "No-heat repair", "minutes": 60},
        {"code": "leak", "label": "Leak repair", "minutes": 60},
    ]
    assert values["timezone"] == "America/New_York"


async def test_reset_and_seed_leave_one_fresh_tenant(suite, migrated_database):
    database = Database.from_url(migrated_database)
    try:
        await reset_database(database)
        await seed_tenant(database, suite)
        await seed_tenant(database, suite)

        async with database.session() as session:
            count = await session.scalar(select(func.count()).select_from(Tenant))
            tenant = await session.scalar(select(Tenant))
        assert count == 1
        assert tenant.slug == "hvac"
        assert tenant.business_hours["monday"] == [{"open": "09:00", "close": "17:00"}]
    finally:
        await reset_database(database)
        await database.dispose()


async def test_a_case_seed_creates_its_call_and_booked_appointments(suite, migrated_database):
    database = Database.from_url(migrated_database)
    try:
        await reset_database(database)
        await seed_tenant(database, suite)

        async with database.session() as session:
            seeded = await seed_case(session, suite, suite.scenario("c003"), repetition=1)
            await session.commit()

        async with database.session() as session:
            call = await session.scalar(select(Call).where(Call.id == seeded.call_id))
            appointments = (
                await session.scalars(select(Appointment).where(Appointment.call_id == call.id))
            ).all()
        assert call.vapi_call_id == "eval-c003-r1"
        assert call.from_number == "+12025550103"
        assert len(appointments) == 1
        assert appointments[0].calendar_event_key == "eval:APPT-C003"
        assert appointments[0].status == "booked"
    finally:
        await reset_database(database)
        await database.dispose()


async def test_an_unavailable_calendar_fails_every_operation(suite):
    calendar = build_calendar(None, suite, suite.scenario("c017"))

    with pytest.raises(CalendarUnavailable):
        await calendar.list_busy(
            datetime(2026, 3, 9, 14, 0, tzinfo=UTC), datetime(2026, 3, 10, 14, 0, tzinfo=UTC)
        )


async def test_the_slot_conflict_fault_is_planted_only_when_create_runs(
    suite, migrated_database
):
    database = Database.from_url(migrated_database)
    try:
        await reset_database(database)
        await seed_tenant(database, suite)
        calendar = build_calendar(database, suite, suite.scenario("c018"))

        async with database.session() as session:
            seeded = await seed_case(session, suite, suite.scenario("c018"), repetition=1)
            await session.commit()

        async with database.session() as session:
            before = await session.scalar(select(func.count()).select_from(Appointment))
        await calendar.create(
            key="eval:new",
            summary="Acceptance C018 diagnostic",
            starts_at=datetime(2026, 3, 10, 18, 0, tzinfo=UTC),
            ends_at=datetime(2026, 3, 10, 18, 30, tzinfo=UTC),
            timezone=suite.timezone,
        )
        async with database.session() as session:
            after = await session.scalar(select(func.count()).select_from(Appointment))
            rival = await session.scalar(
                select(Appointment).where(Appointment.calendar_event_key == "eval:rival-c018")
            )
        assert after == before + 1
        assert rival is not None
        assert rival.starts_at == datetime(2026, 3, 10, 18, 0, tzinfo=UTC)
        del seeded
    finally:
        await reset_database(database)
        await database.dispose()