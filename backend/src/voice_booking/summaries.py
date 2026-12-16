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

JSON_OBJECT_INSTRUCTION = "Reply with one JSON object and nothing else, matching this schema: "


class SummaryGenerator(Protocol):
    async def generate(self, transcript: str) -> dict[str, Any]: ...


class OpenAISummaryGenerator:
    def __init__(
        self,
        client: Any,
        model: str,
        *,
        json_mode: str = "json_schema",
        enable_thinking: bool | None = None,
        thinking_budget: int | None = None,
    ) -> None:
        self._client = client
        self._model = model
        self._json_mode = json_mode
        self._enable_thinking = enable_thinking
        self._thinking_budget = thinking_budget

    @classmethod
    def from_settings(cls, settings: Any) -> OpenAISummaryGenerator:
        from openai import AsyncOpenAI

        options: dict[str, Any] = {"api_key": settings.llm_api_key}
        if settings.llm_base_url:
            options["base_url"] = settings.llm_base_url
        return cls(
            AsyncOpenAI(**options),
            settings.summary_model or "",
            json_mode=settings.summary_json_mode,
            enable_thinking=settings.summary_enable_thinking,
            thinking_budget=settings.summary_thinking_budget,
        )

    def _response_format(self) -> dict[str, Any]:
        if self._json_mode == "json_object":
            return {"type": "json_object"}
        return {
            "type": "json_schema",
            "json_schema": {"name": "call_summary", "strict": True, "schema": SUMMARY_SCHEMA},
        }

    def _system_prompt(self) -> str:
        # Without server-side enforcement the schema has to reach the model in the prompt.
        if self._json_mode == "json_object":
            return f"{SYSTEM_PROMPT} {JSON_OBJECT_INSTRUCTION}{json.dumps(SUMMARY_SCHEMA)}"
        return SYSTEM_PROMPT

    async def generate(self, transcript: str) -> dict[str, Any]:
        options: dict[str, Any] = {}
        if self._thinking_budget is not None:
            options["extra_body"] = {
                "enable_thinking": True,
                "thinking_budget": self._thinking_budget,
            }
        elif self._enable_thinking is not None:
            # Bailian reads this non-standard flag from the body, not from a model parameter.
            options["extra_body"] = {"enable_thinking": self._enable_thinking}
        completion = await self._client.chat.completions.create(
            model=self._model,
            temperature=0,
            response_format=self._response_format(),
            messages=[
                {"role": "system", "content": self._system_prompt()},
                {"role": "user", "content": transcript},
            ],
            **options,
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