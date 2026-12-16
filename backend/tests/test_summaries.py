"""A summary is decoration: the call row already exists and its outcome is authoritative."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from voice_booking.models import Call
from voice_booking.summaries import FALLBACK_NEXT_ACTION, OpenAISummaryGenerator, generate_summary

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


class _StubCompletions:
    def __init__(self, content: str) -> None:
        self.content = content
        self.kwargs: dict = {}

    async def create(self, **kwargs):
        self.kwargs = kwargs
        message = SimpleNamespace(content=self.content)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _client(content: str) -> tuple[SimpleNamespace, _StubCompletions]:
    completions = _StubCompletions(content)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions)), completions


async def test_json_schema_mode_asks_for_strict_structured_output():
    client, completions = _client(json.dumps(VALID))
    generator = OpenAISummaryGenerator(client, "gpt-test")

    assert await generator.generate("user: hi") == VALID
    response_format = completions.kwargs["response_format"]
    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["strict"] is True
    assert completions.kwargs["messages"][0]["content"] == (
        "Summarise a finished phone call for a home-services office. Use only what the transcript "
        "supports, keep the caller's own words for the next action, and never invent a service code."
    )


async def test_json_object_mode_sends_the_schema_through_the_prompt():
    client, completions = _client(json.dumps(VALID))
    generator = OpenAISummaryGenerator(client, "compatible-model", json_mode="json_object")

    assert await generator.generate("user: hi") == VALID
    assert completions.kwargs["response_format"] == {"type": "json_object"}
    system_prompt = completions.kwargs["messages"][0]["content"]
    assert "matching this schema" in system_prompt
    assert '"intent"' in system_prompt


async def test_thinking_is_disabled_only_when_configured():
    client, completions = _client(json.dumps(VALID))
    generator = OpenAISummaryGenerator(client, "qwen4-max", enable_thinking=False)

    await generator.generate("user: hi")

    assert completions.kwargs["extra_body"] == {"enable_thinking": False}


async def test_thinking_flag_is_omitted_by_default():
    client, completions = _client(json.dumps(VALID))
    generator = OpenAISummaryGenerator(client, "gpt-test")

    await generator.generate("user: hi")

    assert "extra_body" not in completions.kwargs


async def test_a_thinking_budget_caps_reasoning_without_disabling_it():
    client, completions = _client(json.dumps(VALID))
    generator = OpenAISummaryGenerator(client, "qwen4-max", thinking_budget=64)

    await generator.generate("user: hi")

    assert completions.kwargs["extra_body"] == {"enable_thinking": True, "thinking_budget": 64}