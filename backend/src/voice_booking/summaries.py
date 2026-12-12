"""Structured post-call summary.

The summary never blocks the call and never owns the outcome: on any generator or schema
failure the caller gets rule-based defaults with ``fallback=true`` and the database outcome wins.
"""

import json
import logging
from typing import Any, Protocol

import jsonschema

logger = logging.getLogger("voice_booking.summaries")

INTENTS = ("new_appointment", "reschedule", "cancel", "question", "emergency", "other")
OUTCOMES = ("booked", "rescheduled", "message_taken", "transferred", "closed", "fallback_message")
FLAGS = (
    "emergency",
    "price_asked",
    "after_hours",
    "calendar_failure",
    "repair_advice_requested",
    "transfer_failure",
    "dst_boundary",
)
FALLBACK_NEXT_ACTION = "Review call"
FIELD_NAMES = ("customer_name", "customer_phone", "slot_start", "appointment_id")

SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["intent", "outcome", "service", "fields", "flags", "next_action", "fallback"],
    "properties": {
        "intent": {"type": "string", "enum": list(INTENTS)},
        "outcome": {"type": ["string", "null"], "enum": [*OUTCOMES, None]},
        "service": {"type": ["string", "null"]},
        "fields": {
            "type": "object",
            "additionalProperties": False,
            "required": list(FIELD_NAMES),
            "properties": {name: {"type": ["string", "null"]} for name in FIELD_NAMES},
        },
        "flags": {"type": "array", "items": {"type": "string", "enum": list(FLAGS)}},
        "next_action": {"type": "string"},
        "fallback": {"type": "boolean"},
    },
}

SYSTEM_PROMPT = (
    "Summarise a finished phone call for a home-services office. Use only what the transcript "
    "supports, keep the caller's own words for the next action, and never invent a service code."
)


class SummaryGenerator(Protocol):
    async def generate(self, transcript: str) -> dict[str, Any]: ...


class OpenAISummaryGenerator:
    def __init__(self, client: Any, model: str) -> None:
        self._client = client
        self._model = model

    @classmethod
    def from_settings(cls, settings: Any) -> OpenAISummaryGenerator:
        from openai import AsyncOpenAI

        return cls(AsyncOpenAI(api_key=settings.openai_api_key), settings.summary_model or "")

    async def generate(self, transcript: str) -> dict[str, Any]:
        completion = await self._client.chat.completions.create(
            model=self._model,
            temperature=0,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "call_summary", "strict": True, "schema": SUMMARY_SCHEMA},
            },
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": transcript},
            ],
        )
        return json.loads(completion.choices[0].message.content)


def transcript_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    lines = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        speaker = entry.get("role") or "caller"
        said = entry.get("message") or entry.get("content") or ""
        lines.append(f"{speaker}: {said}")
    return "\n".join(lines)


def fallback_summary(outcome: str | None) -> dict[str, Any]:
    return {
        "intent": "other",
        "outcome": outcome,
        "service": None,
        "fields": {},
        "flags": [],
        "next_action": FALLBACK_NEXT_ACTION,
        "fallback": True,
    }


async def write_fallback_summary(session: Any, call: Any, now_utc: Any) -> dict[str, Any]:
    summary = fallback_summary(call.outcome)
    call.summary = summary
    call.summary_generated_at = now_utc
    await session.flush()
    return summary


async def generate_summary(
    session: Any, call: Any, generator: SummaryGenerator, now_utc: Any
) -> dict[str, Any]:
    """A generator error propagates so the outbox can retry; a schema violation does not."""
    candidate = await generator.generate(transcript_text(call.transcript))
    try:
        jsonschema.validate(candidate, SUMMARY_SCHEMA)
    except jsonschema.ValidationError:
        logger.warning("summary_fallback call_id=%s", call.vapi_call_id)
        return await write_fallback_summary(session, call, now_utc)

    summary = {**candidate, "fallback": False}
    if call.outcome:
        summary["outcome"] = call.outcome

    call.summary = summary
    call.summary_generated_at = now_utc
    await session.flush()
    return summary