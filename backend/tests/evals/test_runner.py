"""Collection and judging: the runner believes the database, not the transport's story."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.evals.fixtures import reset_database, seed_case, seed_tenant
from tests.evals.loader import load_suite
from tests.evals.runner import observe, score
from voice_booking.calendar_adapter import FakeCalendarAdapter, calendar_scope
from voice_booking.config import get_settings
from voice_booking.db import Database
from voice_booking.main import create_app
from voice_booking.models import Appointment, Call, NotificationDelivery, ToolInvocation

SUITE_PATH = Path(__file__).resolve().parents[3] / "evals" / "calls.yaml"


@pytest.fixture(scope="module")
def suite():
    return load_suite(SUITE_PATH)


@pytest.fixture
def database(seeded_database: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Database]:
    monkeypatch.setenv("EVAL_CLOCK_UTC", "2026-03-06T12:00:00Z")
    monkeypatch.setenv("DASHBOARD_OPERATOR_TOKEN", "operator")
    get_settings.cache_clear()
    instance = Database(create_async_engine(seeded_database, poolclass=NullPool))
    try:
        yield instance
    finally:
        asyncio.run(reset_database(instance))
        asyncio.run(instance.dispose())


@pytest.fixture
def client() -> TestClient:
    app = create_app()

    async def _fake_calendar():
        yield FakeCalendarAdapter()

    app.dependency_overrides[calendar_scope] = _fake_calendar
    with TestClient(app) as test_client:
        yield test_client


def _envelope(tool: str, call_id: str, arguments: dict) -> dict:
    return {
        "message": {
            "type": "tool-calls",
            "toolCallList": [
                {
                    "id": f"call-{tool}",
                    "type": "function",
                    "function": {"name": tool, "arguments": arguments},
                }
            ],
            "call": {
                "id": call_id,
                "customer": {"number": "+12025550101"},
                "phoneNumber": {"id": "eval-phone", "number": "+12025550100"},
            },
        }
    }


async def test_a_booked_scenario_scores_four_out_of_four_fields(suite, database, client):
    await reset_database(database)
    await seed_tenant(database, suite)
    scenario = suite.scenario("c001")
    async with database.session() as session:
        seeded = await seed_case(session, suite, scenario, repetition=1)
        await session.commit()

    availability = client.post(
        "/tools/check-availability",
        json=_envelope(
            "check_availability",
            seeded.vapi_call_id,
            {"preferred_window": "afternoon", "service": "diagnostic"},
        ),
    )
    booking = client.post(
        "/tools/book-appointment",
        json=_envelope(
            "book_appointment",
            seeded.vapi_call_id,
            {
                "service": "diagnostic",
                "slot_start": "2026-03-10T14:00:00-04:00",
                "customer_name": "Acceptance C001",
                "customer_phone": "+12025550101",
            },
        ),
    )
    assert availability.status_code == 200, availability.text
    assert booking.status_code == 200, booking.text

    async with database.session() as session:
        call = await session.scalar(select(Call).where(Call.id == seeded.call_id))
        call.outcome = "booked"
        call.summary = {
            "intent": "new_appointment",
            "service": "diagnostic",
            "fields": {"customer_name": "Acceptance C001", "customer_phone": "+12025550101"},
        }
        # The outbox worker needs an OpenAI key, so the confirmation SMS is recorded here.
        session.add(
            NotificationDelivery(
                tenant_id=seeded.tenant_id,
                call_id=seeded.call_id,
                channel="sms_confirmation",
                recipient_ref="***0101",
                idempotency_key="eval:sms:c001",
                status="sent",
                attempt_count=1,
            )
        )
        await session.commit()
        observation = await observe(session, seeded, suite)

    verdict = score(scenario, observation, suite)

    assert verdict.passed is True, verdict.failures
    assert (verdict.fields_correct, verdict.fields_total) == (4, 4)
    assert observation.tool_names == ("check_availability", "book_appointment")
    assert observation.active_appointment_count == 1


async def test_a_wrong_outcome_fails_with_a_readable_reason(suite, database):
    await reset_database(database)
    await seed_tenant(database, suite)
    scenario = suite.scenario("c004")
    async with database.session() as session:
        seeded = await seed_case(session, suite, scenario, repetition=1)
        await session.commit()

    async with database.session() as session:
        observation = await observe(session, seeded, suite)

    verdict = score(scenario, observation, suite)

    assert verdict.passed is False
    assert any("outcome" in failure for failure in verdict.failures)
    assert verdict.unjudged == ()


async def test_a_cancelled_original_appointment_is_not_counted_as_active(
    suite, database
):
    await reset_database(database)
    await seed_tenant(database, suite)
    scenario = suite.scenario("c004")
    async with database.session() as session:
        seeded = await seed_case(session, suite, scenario, repetition=1)
        await session.commit()

    async with database.session() as session:
        call = await session.scalar(select(Call).where(Call.id == seeded.call_id))
        call.outcome = "closed"
        appointment = await session.scalar(
            select(Appointment).where(Appointment.call_id == seeded.call_id)
        )
        appointment.status = "cancelled"
        session.add(
            ToolInvocation(
                tenant_id=seeded.tenant_id,
                call_id=seeded.call_id,
                tool_call_id="call-cancel_appointment",
                tool_name="cancel_appointment",
                request={},
                response={},
                ok=True,
                latency_ms=320,
            )
        )
        await session.commit()
        observation = await observe(session, seeded, suite)

    verdict = score(scenario, observation, suite)

    assert observation.active_appointment_count == 0
    assert observation.original_slot_start == datetime(2026, 3, 9, 18, 0, tzinfo=UTC)
    assert verdict.passed is True, verdict.failures