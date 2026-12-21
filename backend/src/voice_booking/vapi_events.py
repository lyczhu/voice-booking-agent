"""Normalises Vapi server messages into internal commands.

Raw Vapi payload and response names exist only in this module, so routes and services never see
them.
"""

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

END_REPORT_GRACE_SECONDS = 60
END_REPORT_MISSING_ALERT = "end_report_missing"
CLOSED_OUTCOME = "closed"

LATENCY_SOURCE_PATH = "artifact.performanceMetrics[0].metrics.timeToFirstAudioFrame"

LIFECYCLE_STATUSES = frozenset({"queued", "ringing", "in-progress"})

TRANSFER_STATUSES = {
    "connected": "connected",
    "completed": "connected",
    "busy": "busy",
    "no-answer": "no_answer",
    "no_answer": "no_answer",
    "noanswer": "no_answer",
    "failed": "failed",
    "request-failed": "failed",
}


@dataclass(frozen=True)
class CallRef:
    vapi_call_id: str
    from_number: str | None
    to_number: str | None
    vapi_phone_number_id: str | None
    # Chat and web calls carry no phone number, so they name the tenant through assistant metadata.
    tenant_slug: str | None = None


@dataclass(frozen=True)
class CallStarted:
    call: CallRef
    started_at: datetime | None
    event_type: str = "status-update"


@dataclass(frozen=True)
class StatusUpdate:
    call: CallRef
    status: str
    ended_reason: str | None
    started_at: datetime | None
    ended_at: datetime | None
    occurred_at: datetime | None
    event_type: str = "status-update"


@dataclass(frozen=True)
class TransferEvidence:
    destination: str | None
    status: str
    provider_ref: str | None
    raw: dict[str, Any]


@dataclass(frozen=True)
class EndOfCallReport:
    call: CallRef
    ended_reason: str | None
    started_at: datetime | None
    ended_at: datetime | None
    duration_sec: int | None
    transcript: Any | None
    recording_url: str | None
    cost_cents: int | None
    cost_components: dict[str, Any] | None
    first_audio_latency_ms: int | None
    latency_source: str | None
    transfers: tuple[TransferEvidence, ...]
    raw: dict[str, Any]
    occurred_at: datetime | None = None
    event_type: str = "end-of-call-report"


@dataclass(frozen=True)
class UnknownEvent:
    event_type: str | None


@dataclass(frozen=True)
class ToolCallCommand:
    tool_call_id: str
    name: str
    arguments: Any


@dataclass(frozen=True)
class ToolCallsEnvelope:
    calls: tuple[ToolCallCommand, ...]
    call: CallRef


@dataclass(frozen=True)
class ToolCallOutcome:
    tool_call_id: str
    result: dict[str, Any] | None = None
    error: str | None = None


@dataclass(frozen=True)
class MissingEndReport:
    outcome: str
    alert_type: str = END_REPORT_MISSING_ALERT


class VapiEventAdapter:
    def normalize(
        self, payload: dict[str, Any]
    ) -> CallStarted | StatusUpdate | EndOfCallReport | UnknownEvent:
        message = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(message, dict):
            return UnknownEvent(None)

        event_type = message.get("type")
        raw_call = message.get("call")
        call = _with_slug(_call_ref(raw_call), message)

        if event_type == "status-update":
            if call is None:
                return UnknownEvent(event_type)
            status = str(message.get("status") or "")
            started_at = _parse_timestamp(_field(raw_call, "startedAt"))
            if status in LIFECYCLE_STATUSES:
                return CallStarted(call=call, started_at=started_at)
            return StatusUpdate(
                call=call,
                status=status,
                ended_reason=message.get("endedReason") or _field(raw_call, "endedReason"),
                started_at=started_at,
                ended_at=_parse_timestamp(_field(raw_call, "endedAt")),
                occurred_at=_parse_epoch_ms(message.get("timestamp")),
            )

        if event_type == "end-of-call-report":
            if call is None:
                return UnknownEvent(event_type)
            artifact = message.get("artifact") if isinstance(message.get("artifact"), dict) else {}
            latency, latency_source = _first_audio_latency(artifact)
            return EndOfCallReport(
                call=call,
                ended_reason=message.get("endedReason") or _field(raw_call, "endedReason"),
                started_at=_parse_timestamp(_field(raw_call, "startedAt")),
                ended_at=_parse_timestamp(_field(raw_call, "endedAt")),
                duration_sec=message.get("durationSeconds"),
                transcript=artifact.get("transcript"),
                recording_url=artifact.get("recordingUrl"),
                cost_cents=_cost_cents(message.get("cost")),
                cost_components=_cost_components(message),
                first_audio_latency_ms=latency,
                latency_source=latency_source,
                transfers=_transfers(artifact.get("transfers")),
                raw=payload,
                occurred_at=_parse_epoch_ms(message.get("timestamp")),
            )

        return UnknownEvent(event_type)

    def normalize_tool_calls(self, payload: dict[str, Any]) -> ToolCallsEnvelope | None:
        message = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(message, dict):
            return None
        raw_calls = message.get("toolCallList")
        if not isinstance(raw_calls, list) or not raw_calls:
            return None

        calls: list[ToolCallCommand] = []
        for item in raw_calls:
            if not isinstance(item, dict) or not item.get("id"):
                return None
            function = item.get("function")
            if not isinstance(function, dict) or not function.get("name"):
                return None
            calls.append(
                ToolCallCommand(
                    tool_call_id=str(item["id"]),
                    name=str(function["name"]),
                    arguments=function.get("arguments", {}),
                )
            )

        call = _with_slug(_call_ref(message.get("call")), message)
        if call is None:
            return None
        return ToolCallsEnvelope(calls=tuple(calls), call=call)


def render_tool_results(outcomes: list[ToolCallOutcome]) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for outcome in outcomes:
        entry: dict[str, Any] = {"toolCallId": outcome.tool_call_id}
        if outcome.error is not None:
            entry["error"] = outcome.error
        else:
            entry["result"] = json.dumps(outcome.result or {}, separators=(",", ":"))
        results.append(entry)
    return {"results": results}


def converge_without_end_report(
    finalization_status: str,
    outcome: str | None,
    ended_at: datetime | None,
    now_utc: datetime,
    grace_seconds: int = END_REPORT_GRACE_SECONDS,
) -> MissingEndReport | None:
    """Outcome when the end report never arrives: the last trusted action, else closed."""
    if finalization_status == "final" or ended_at is None:
        return None
    if now_utc - ended_at < timedelta(seconds=grace_seconds):
        return None
    return MissingEndReport(outcome=outcome or CLOSED_OUTCOME)


def _call_ref(raw_call: Any) -> CallRef | None:
    if not isinstance(raw_call, dict) or not raw_call.get("id"):
        return None
    phone_number = raw_call.get("phoneNumber")
    customer = raw_call.get("customer")
    metadata = raw_call.get("metadata") if isinstance(raw_call.get("metadata"), dict) else {}
    return CallRef(
        vapi_call_id=str(raw_call["id"]),
        from_number=_field(customer, "number"),
        to_number=_field(phone_number, "number"),
        # SIP calls carry no phoneNumber object; the id appears only at the top level.
        vapi_phone_number_id=_field(phone_number, "id") or _field(raw_call, "phoneNumberId"),
        tenant_slug=_metadata_slug(metadata),
    )


def _with_slug(call: CallRef | None, message: dict[str, Any]) -> CallRef | None:
    """Fall back to the assistant overrides when the call object carries no tenant."""
    if call is None or call.tenant_slug:
        return call
    overrides = message.get("assistantOverrides")
    metadata = overrides.get("metadata") if isinstance(overrides, dict) else None
    slug = _metadata_slug(metadata if isinstance(metadata, dict) else {})
    return replace(call, tenant_slug=slug) if slug else call


def _metadata_slug(metadata: dict[str, Any]) -> str | None:
    slug = metadata.get("tenant_slug")
    return str(slug) if slug else None


def _field(container: Any, name: str) -> Any:
    return container.get(name) if isinstance(container, dict) else None


def _cost_cents(cost: Any) -> int | None:
    if isinstance(cost, bool) or not isinstance(cost, int | float):
        return None
    return round(float(cost) * 100)


def _cost_components(message: dict[str, Any]) -> dict[str, Any] | None:
    components = message.get("costBreakdown")
    return components if isinstance(components, dict) else None


def _first_audio_latency(artifact: dict[str, Any]) -> tuple[int | None, str | None]:
    performance_metrics = artifact.get("performanceMetrics")
    if not isinstance(performance_metrics, list) or not performance_metrics:
        return None, None
    first_turn = performance_metrics[0]
    metrics = first_turn.get("metrics") if isinstance(first_turn, dict) else None
    value = _field(metrics, "timeToFirstAudioFrame")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None, None
    return round(float(value)), LATENCY_SOURCE_PATH


def _transfers(raw_transfers: Any) -> tuple[TransferEvidence, ...]:
    if not isinstance(raw_transfers, list):
        return ()
    evidences: list[TransferEvidence] = []
    for item in raw_transfers:
        if not isinstance(item, dict):
            continue
        raw_status = str(item.get("status") or "").lower()
        evidences.append(
            TransferEvidence(
                destination=item.get("destination"),
                status=TRANSFER_STATUSES.get(raw_status, "unconfirmed"),
                provider_ref=item.get("callId") or item.get("providerCallId"),
                raw=item,
            )
        )
    return tuple(evidences)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_epoch_ms(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC)