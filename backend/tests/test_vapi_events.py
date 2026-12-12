"""The adapter is the only reader of raw Vapi payload names; everything else speaks snake_case."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from voice_booking.vapi_events import (
    CallStarted,
    EndOfCallReport,
    MissingEndReport,
    StatusUpdate,
    ToolCallCommand,
    ToolCallOutcome,
    UnknownEvent,
    VapiEventAdapter,
    converge_without_end_report,
    render_tool_results,
)

RAW_FIELD_NAMES = ("toolCallList", "toolCallId", "fallbackPlan", "phoneNumber.id", "costBreakdown")

STARTED_AT = "2026-03-10T18:00:00.000Z"
ENDED_AT = "2026-03-10T18:01:35.000Z"
CALL = {
    "id": "vapi-call-1",
    "customer": {"number": "+12025550101"},
    "phoneNumber": {"id": "pn-1", "number": "+12025550100"},
    "startedAt": STARTED_AT,
}


def _status(status: str, **call_overrides) -> dict:
    return {
        "message": {
            "type": "status-update",
            "status": status,
            "timestamp": 1_773_165_600_000,
            "call": {**CALL, **call_overrides},
        }
    }


def _report(**overrides) -> dict:
    message = {
        "type": "end-of-call-report",
        "endedReason": "assistant-ended-call",
        "durationSeconds": 95,
        "cost": 0.12,
        "costBreakdown": {"llm": 0.04, "voice": 0.08},
        "call": {**CALL, "endedAt": ENDED_AT},
        "artifact": {
            "recordingUrl": "https://example.test/rec.mp3",
            "transcript": "caller: hello",
            "transfers": [],
        },
    }
    message.update(overrides)
    return {"message": message}


@pytest.fixture
def adapter() -> VapiEventAdapter:
    return VapiEventAdapter()


def test_call_lifecycle_status_is_a_call_started(adapter: VapiEventAdapter):
    event = adapter.normalize(_status("in-progress"))

    assert isinstance(event, CallStarted)
    assert event.call.vapi_call_id == "vapi-call-1"
    assert event.call.vapi_phone_number_id == "pn-1"
    assert event.call.to_number == "+12025550100"
    assert event.started_at == datetime(2026, 3, 10, 18, 0, tzinfo=UTC)


def test_forwarding_status_carries_no_connection_evidence(adapter: VapiEventAdapter):
    event = adapter.normalize(_status("forwarding"))

    assert isinstance(event, StatusUpdate)
    assert event.status == "forwarding"
    assert event.ended_at is None


def test_ended_status_normalises_reason_and_end_time(adapter: VapiEventAdapter):
    event = adapter.normalize(_status("ended", endedAt=ENDED_AT, endedReason="assistant-ended-call"))

    assert isinstance(event, StatusUpdate)
    assert event.status == "ended"
    assert event.ended_reason == "assistant-ended-call"
    assert event.ended_at == datetime(2026, 3, 10, 18, 1, 35, tzinfo=UTC)


def test_end_report_normalises_cost_transcript_and_latency(adapter: VapiEventAdapter):
    payload = _report(
        artifact={
            "recordingUrl": "https://example.test/rec.mp3",
            "transcript": "caller: hello",
            "transfers": [],
            "performanceMetrics": [{"metrics": {"timeToFirstAudioFrame": 780.4}}],
        }
    )

    event = adapter.normalize(payload)

    assert isinstance(event, EndOfCallReport)
    assert event.call.vapi_call_id == "vapi-call-1"
    assert event.ended_reason == "assistant-ended-call"
    assert event.duration_sec == 95
    assert event.cost_cents == 12
    assert event.cost_components == {"llm": 0.04, "voice": 0.08}
    assert event.transcript == "caller: hello"
    assert event.recording_url == "https://example.test/rec.mp3"
    assert event.first_audio_latency_ms == 780
    assert event.latency_source == "artifact.performanceMetrics[0].metrics.timeToFirstAudioFrame"


def test_end_report_without_performance_metrics_keeps_latency_null(adapter: VapiEventAdapter):
    event = adapter.normalize(_report())

    assert isinstance(event, EndOfCallReport)
    assert event.first_audio_latency_ms is None
    assert event.latency_source is None


@pytest.mark.parametrize(
    ("raw_status", "expected"),
    [
        ("connected", "connected"),
        ("completed", "connected"),
        ("busy", "busy"),
        ("no-answer", "no_answer"),
        ("failed", "failed"),
        ("something-new", "unconfirmed"),
        (None, "unconfirmed"),
    ],
)
def test_transfer_evidence_status_is_normalised(adapter: VapiEventAdapter, raw_status, expected):
    payload = _report(
        artifact={
            "transfers": [
                {"destination": "+12025550150", "status": raw_status, "callId": "provider-1"}
            ]
        }
    )

    event = adapter.normalize(payload)

    assert isinstance(event, EndOfCallReport)
    assert len(event.transfers) == 1
    assert event.transfers[0].status == expected
    assert event.transfers[0].destination == "+12025550150"
    assert event.transfers[0].provider_ref == "provider-1"


def test_end_report_without_transfers_has_no_evidence(adapter: VapiEventAdapter):
    event = adapter.normalize(_report())

    assert isinstance(event, EndOfCallReport)
    assert event.transfers == ()


def test_forwarded_call_message_is_not_transfer_evidence(adapter: VapiEventAdapter):
    payload = {"message": {"type": "assistant-forwarded-call", "call": CALL}}

    event = adapter.normalize(payload)

    assert isinstance(event, UnknownEvent)
    assert event.event_type == "assistant-forwarded-call"


@pytest.mark.parametrize("payload", [{}, {"message": {}}, {"message": {"type": "speech-update"}}])
def test_unknown_or_malformed_payloads_are_unknown_events(adapter: VapiEventAdapter, payload):
    assert isinstance(adapter.normalize(payload), UnknownEvent)


def test_raw_vapi_field_names_stay_inside_the_adapter():
    source_root = Path(__file__).resolve().parents[1] / "src"
    offenders = sorted(
        path.name
        for path in source_root.rglob("*.py")
        if path.name != "vapi_events.py"
        and any(name in path.read_text(encoding="utf-8") for name in RAW_FIELD_NAMES)
    )

    assert offenders == []


def test_tool_call_envelope_is_normalised_into_commands(adapter: VapiEventAdapter):
    envelope = adapter.normalize_tool_calls(
        {
            "message": {
                "toolCallList": [
                    {
                        "id": "tc_1",
                        "function": {
                            "name": "check_availability",
                            "arguments": {"service": "diagnostic"},
                        },
                    }
                ],
                "call": CALL,
            }
        }
    )

    assert envelope is not None
    assert envelope.call.vapi_call_id == "vapi-call-1"
    assert envelope.calls == (
        ToolCallCommand("tc_1", "check_availability", {"service": "diagnostic"}),
    )


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"message": {}},
        {"message": {"toolCallList": []}},
        {"message": {"toolCallList": [{"function": {"name": "take_message"}}]}},
        {"message": {"toolCallList": [{"id": "tc_1", "function": {}}]}},
        {"message": {"toolCallList": [{"id": "tc_1", "function": {"name": "take_message"}}]}},
    ],
)
def test_malformed_tool_call_envelopes_are_rejected(
    adapter: VapiEventAdapter, payload: dict
):
    assert adapter.normalize_tool_calls(payload) is None


def test_tool_results_carry_result_or_error_but_never_both():
    rendered = render_tool_results(
        [
            ToolCallOutcome(tool_call_id="tc_1", result={"status": "ok"}),
            ToolCallOutcome(tool_call_id="tc_2", error="unknown tool"),
        ]
    )

    assert rendered == {
        "results": [
            {"toolCallId": "tc_1", "result": '{"status":"ok"}'},
            {"toolCallId": "tc_2", "error": "unknown tool"},
        ]
    }


def test_call_without_end_report_converges_after_the_grace_window():
    ended_at = datetime(2026, 3, 10, 18, 1, tzinfo=UTC)

    decision = converge_without_end_report(
        finalization_status="open",
        outcome=None,
        ended_at=ended_at,
        now_utc=ended_at + timedelta(seconds=61),
    )

    assert decision == MissingEndReport(outcome="closed")


def test_convergence_keeps_the_last_trusted_outcome():
    ended_at = datetime(2026, 3, 10, 18, 1, tzinfo=UTC)

    decision = converge_without_end_report(
        finalization_status="open",
        outcome="booked",
        ended_at=ended_at,
        now_utc=ended_at + timedelta(seconds=61),
    )

    assert decision == MissingEndReport(outcome="booked")


def test_convergence_waits_inside_the_grace_window():
    ended_at = datetime(2026, 3, 10, 18, 1, tzinfo=UTC)

    assert (
        converge_without_end_report(
            finalization_status="open",
            outcome=None,
            ended_at=ended_at,
            now_utc=ended_at + timedelta(seconds=30),
        )
        is None
    )


@pytest.mark.parametrize(
    ("status", "ended_at"),
    [("final", datetime(2026, 3, 10, 18, 1, tzinfo=UTC)), ("open", None)],
)
def test_convergence_skips_final_or_unfinished_calls(status, ended_at):
    assert (
        converge_without_end_report(
            finalization_status=status,
            outcome=None,
            ended_at=ended_at,
            now_utc=datetime(2026, 3, 10, 19, 0, tzinfo=UTC),
        )
        is None
    )