"""A summary is decoration: the call row already exists and its outcome is authoritative."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from voice_booking.models import Call
from voice_booking.summaries import FALLBACK_NEXT_ACTION, generate_summary

NOW = datetime(2026, 3, 9, 15, 0, tzinfo=UTC)
TRANSCRIPT = [
    {"role": "assistant", "message": "Thanks for calling HVAC."},
    {"role": "user", "message": "My boiler is leaking."},
]
VALID = {
    "intent": "new_appointment",
    "outcome": "booked",
    "service": "diagnostic",
    "fields": {
        "customer_name": "Acceptance C001",
        "customer_phone": "+12025550101",
        "slot_start": "2026-03-09T10:00:00-04:00",
        "appointment_id": "6f1d1b3a-0000-0000-0000-000000000000",
    },
    "flags": ["after_hours"],
    "next_action": "Send confirmation",
    "fallback": False,
}


class StubGenerator:
    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.transcripts: list[str] = []

    async def generate(self, transcript: str) -> dict:
        self.transcripts.append(transcript)
        if self.error is not None:
            raise self.error
        return dict(self.result or {})


async def _summary_of(session, call) -> dict:
    await session.refresh(call)
    return dict(await session.scalar(select(Call.summary).where(Call.id == call.id)))


async def test_a_valid_summary_is_stored_with_the_database_outcome(db_session, tenant_and_call):
    tenant, call = tenant_and_call
    call.transcript = TRANSCRIPT
    call.outcome = "booked"
    await db_session.flush()
    generator = StubGenerator({**VALID, "outcome": "closed"})

    summary = await generate_summary(db_session, call, generator, NOW)

    assert summary["fallback"] is False
    assert summary["outcome"] == "booked"
    assert await _summary_of(db_session, call) == summary
    await db_session.refresh(call)
    assert call.summary_generated_at == NOW
    assert call.outcome == "booked"
    assert generator.transcripts == ["assistant: Thanks for calling HVAC.\nuser: My boiler is leaking."]


async def test_a_schema_violation_falls_back_without_touching_the_outcome(db_session, tenant_and_call):
    tenant, call = tenant_and_call
    call.outcome = "booked"
    await db_session.flush()
    generator = StubGenerator({**VALID, "intent": "booking"})

    summary = await generate_summary(db_session, call, generator, NOW)

    assert summary["fallback"] is True
    assert summary["intent"] == "other"
    assert summary["outcome"] == "booked"
    assert summary["service"] is None
    assert summary["fields"] == {}
    assert summary["flags"] == []
    assert summary["next_action"] == FALLBACK_NEXT_ACTION
    await db_session.refresh(call)
    assert call.outcome == "booked"


async def test_a_generator_error_propagates_for_the_outbox_to_retry(db_session, tenant_and_call):
    tenant, call = tenant_and_call
    generator = StubGenerator(error=RuntimeError("openai is down"))

    with pytest.raises(RuntimeError):
        await generate_summary(db_session, call, generator, NOW)

    await db_session.refresh(call)
    assert call.summary is None


async def test_a_missing_transcript_still_produces_a_summary(db_session, tenant_and_call):
    tenant, call = tenant_and_call
    generator = StubGenerator(VALID)

    await generate_summary(db_session, call, generator, NOW)

    assert generator.transcripts == [""]