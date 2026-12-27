"""Function tools: one HTTP 200 envelope, business failures in `result`, protocol ones in `error`."""

import asyncio
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select

from voice_booking.calendar_adapter import FakeCalendarAdapter, calendar_scope
from voice_booking.config import get_settings
from voice_booking.main import create_app
from voice_booking.models import Alert, Appointment, Call, CallbackTask, Tenant, ToolInvocation
from voice_booking.security import SIGNATURE_HEADER, TIMESTAMP_HEADER, compute_signature

SECRET = "tools-secret"
PATHS = {
    "check_availability": "/tools/check-availability",
    "book_appointment": "/tools/book-appointment",
    "reschedule_appointment": "/tools/reschedule-appointment",
    "cancel_appointment": "/tools/cancel-appointment",
    "take_message": "/tools/take-message",
}
NAME = "Acceptance C001"
PHONE = "+12025550101"
SLOT = "2026-03-09T10:00:00-04:00"
OTHER_SLOT = "2026-03-09T11:00:00-04:00"


@pytest.fixture
def calendar() -> FakeCalendarAdapter:
    return FakeCalendarAdapter()


def _client(calendar: FakeCalendarAdapter) -> Iterator[TestClient]:
    app = create_app()

    async def _fake_calendar():
        yield calendar

    app.dependency_overrides[calendar_scope] = _fake_calendar
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def client(seeded_database: str, calendar: FakeCalendarAdapter) -> Iterator[TestClient]:
    yield from _client(calendar)


@pytest.fixture
def signed_client(seeded_database: str, calendar: FakeCalendarAdapter) -> Iterator[TestClient]:
    patch = pytest.MonkeyPatch()
    patch.setenv("APP_PROFILE", "acceptance")
    patch.setenv("VAPI_HMAC_SECRET", SECRET)
    patch.setenv("VAPI_SERVER_CREDENTIAL_ID", "credential")
    patch.setenv("DASHBOARD_OPERATOR_TOKEN", "operator")
    get_settings.cache_clear()
    try:
        yield from _client(calendar)
    finally:
        patch.undo()
        get_settings.cache_clear()


def _envelope(
    name: str,
    arguments: dict[str, Any] | str,
    *,
    tool_call_id: str = "tc_1",
    call_id: str = "vapi-call-1",
    phone_id: str = "pn-1",
    number: str = "+12025550100",
) -> dict[str, Any]:
    return {
        "message": {
            "type": "tool-calls",
            "toolCallList": [
                {
                    "id": tool_call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }
            ],
            "call": {
                "id": call_id,
                "customer": {"number": PHONE},
                "phoneNumber": {"id": phone_id, "number": number},
            },
        }
    }


def _post(
    client: TestClient,
    name: str,
    arguments: dict[str, Any] | str,
    *,
    headers: dict[str, str] | None = None,
    **kwargs: Any,
):
    body = json.dumps(_envelope(name, arguments, **kwargs)).encode()
    return client.post(
        PATHS[name],
        content=body,
        headers={"content-type": "application/json", **(headers or {})},
    )


def _result(response) -> dict[str, Any]:
    return response.json()["results"][0]


def _payload(response) -> dict[str, Any]:
    return json.loads(_result(response)["result"])


def _count(run_sql, model) -> int:
    statement = select(func.count().label("count")).select_from(model.__table__)
    return run_sql(statement)[0]["count"]


def test_check_availability_returns_three_slots(client: TestClient, run_sql):
    response = _post(client, "check_availability", {"service": "diagnostic"})

    assert response.status_code == 200
    assert _result(response)["toolCallId"] == "tc_1"
    assert "error" not in _result(response)
    payload = _payload(response)
    assert payload["status"] == "ok"
    assert payload["open_now"] is True
    assert payload["timezone"] == "America/New_York"
    assert payload["slots"] == [
        "2026-03-09T09:00:00-04:00",
        "2026-03-09T09:30:00-04:00",
        "2026-03-09T10:00:00-04:00",
    ]


def test_afternoon_window_is_applied(client: TestClient):
    response = _post(
        client, "check_availability", {"service": "diagnostic", "preferred_window": "afternoon"}
    )

    assert _payload(response)["slots"][0] == "2026-03-09T14:00:00-04:00"


def test_a_bad_window_is_a_business_failure(client: TestClient):
    response = _post(
        client, "check_availability", {"service": "diagnostic", "preferred_window": "noon"}
    )

    assert response.status_code == 200
    assert _payload(response) == {"status": "failed", "reason": "invalid_window"}


def test_a_bad_slot_is_a_business_failure(client: TestClient):
    response = _post(
        client,
        "book_appointment",
        {
            "service": "diagnostic",
            "slot_start": "tomorrow",
            "customer_name": NAME,
            "customer_phone": PHONE,
        },
    )

    assert response.status_code == 200
    assert _payload(response) == {"status": "failed", "reason": "invalid_slot"}


def test_a_missing_phone_is_a_business_failure(client: TestClient):
    response = _post(
        client,
        "book_appointment",
        {"service": "diagnostic", "slot_start": SLOT, "customer_name": NAME},
    )

    assert response.status_code == 200
    assert _payload(response) == {"status": "failed", "reason": "invalid_phone"}


def test_booking_records_the_appointment_and_the_invocation(client: TestClient, run_sql):
    response = _post(
        client,
        "book_appointment",
        {
            "service": "diagnostic",
            "slot_start": SLOT,
            "customer_name": NAME,
            "customer_phone": PHONE,
        },
    )

    payload = _payload(response)
    assert payload["status"] == "booked"
    assert payload["calendar_event_id"]
    appointments = run_sql("select status, starts_at, customer_phone from appointment")
    assert appointments == [
        {
            "status": "booked",
            "starts_at": datetime(2026, 3, 9, 14, 0, tzinfo=UTC),
            "customer_phone": PHONE,
        }
    ]
    invocations = run_sql("select tool_name, tool_call_id, ok, error_code, latency_ms from tool_invocation")
    assert invocations[0]["tool_name"] == "book_appointment"
    assert invocations[0]["tool_call_id"] == "tc_1"
    assert invocations[0]["ok"] is True
    assert invocations[0]["error_code"] is None
    assert invocations[0]["latency_ms"] >= 0
    assert _count(run_sql, Call) == 1


def test_reschedule_then_cancel_walks_the_same_calendar_event(
    client: TestClient, calendar: FakeCalendarAdapter, run_sql
):
    booked = _payload(
        _post(
            client,
            "book_appointment",
            {
                "service": "diagnostic",
                "slot_start": SLOT,
                "customer_name": NAME,
                "customer_phone": PHONE,
            },
        )
    )
    rescheduled = _payload(
        _post(
            client,
            "reschedule_appointment",
            {
                "original_appointment_id": booked["appointment_id"],
                "original_slot_start": SLOT,
                "new_slot_start": OTHER_SLOT,
                "customer_name": NAME,
                "customer_phone": PHONE,
            },
            tool_call_id="tc_2",
        )
    )
    cancelled = _payload(
        _post(
            client,
            "cancel_appointment",
            {
                "original_appointment_id": rescheduled["appointment_id"],
                "original_slot_start": OTHER_SLOT,
                "customer_name": NAME,
                "customer_phone": PHONE,
            },
            tool_call_id="tc_3",
        )
    )

    assert rescheduled["status"] == "rescheduled"
    assert rescheduled["calendar_event_id"] == booked["calendar_event_id"]
    assert cancelled["status"] == "cancelled"
    assert len(calendar.events) == 0
    statuses = run_sql("select status from appointment order by starts_at")
    assert [row["status"] for row in statuses] == ["cancelled", "cancelled"]


def test_cancel_with_a_different_name_is_verification_failed(client: TestClient):
    booked = _payload(
        _post(
            client,
            "book_appointment",
            {
                "service": "diagnostic",
                "slot_start": SLOT,
                "customer_name": NAME,
                "customer_phone": PHONE,
            },
        )
    )

    response = _post(
        client,
        "cancel_appointment",
        {
            "original_appointment_id": booked["appointment_id"],
            "original_slot_start": SLOT,
            "customer_name": "Someone Else",
            "customer_phone": PHONE,
        },
        tool_call_id="tc_2",
    )

    assert _payload(response)["status"] == "verification_failed"


def test_take_message_returns_the_same_callback_on_replay(client: TestClient, run_sql):
    arguments = {
        "customer_name": NAME,
        "customer_phone": PHONE,
        "reason": "Water is leaking under the boiler",
    }

    first = _payload(_post(client, "take_message", arguments, tool_call_id="tc_1"))
    second = _payload(_post(client, "take_message", arguments, tool_call_id="tc_2"))

    assert first["status"] == "recorded"
    assert second["callback_id"] == first["callback_id"]
    assert _count(run_sql, CallbackTask) == 1
    assert run_sql("select outcome from call")[0]["outcome"] == "message_taken"


def test_take_message_after_a_calendar_failure_reports_fallback(client: TestClient, calendar, run_sql):
    calendar.fail.add("create")
    failed = _payload(
        _post(
            client,
            "book_appointment",
            {
                "service": "diagnostic",
                "slot_start": SLOT,
                "customer_name": NAME,
                "customer_phone": PHONE,
            },
        )
    )
    message = _payload(
        _post(
            client,
            "take_message",
            {"customer_name": NAME, "customer_phone": PHONE, "reason": "No heat since last night"},
            tool_call_id="tc_2",
        )
    )

    assert failed["status"] == "failed"
    assert failed["reason"] == "calendar_unavailable"
    assert message["status"] == "recorded"
    assert run_sql("select outcome from call")[0]["outcome"] == "fallback_message"


def test_the_same_tool_call_id_is_not_executed_twice(client: TestClient, run_sql):
    arguments = {
        "service": "diagnostic",
        "slot_start": SLOT,
        "customer_name": NAME,
        "customer_phone": PHONE,
    }

    first = _payload(_post(client, "book_appointment", arguments))
    second = _payload(_post(client, "book_appointment", arguments))

    assert second == first
    assert _count(run_sql, Appointment) == 1
    assert _count(run_sql, ToolInvocation) == 1


def test_arguments_may_arrive_as_a_json_string(client: TestClient):
    response = _post(
        client,
        "check_availability",
        json.dumps({"service": "diagnostic"}),
    )

    assert _payload(response)["status"] == "ok"


def test_an_unknown_tool_name_returns_a_protocol_error(client: TestClient, run_sql):
    body = json.dumps(_envelope("transfer_to_human", {})).encode()
    response = client.post(
        PATHS["book_appointment"], content=body, headers={"content-type": "application/json"}
    )

    assert response.status_code == 200
    assert _result(response)["toolCallId"] == "tc_1"
    assert _result(response)["error"] == "unknown tool"
    assert "result" not in _result(response)
    assert _count(run_sql, ToolInvocation) == 0


def test_malformed_json_returns_400(client: TestClient):
    response = client.post(
        PATHS["check_availability"],
        content=b"{not json",
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400


def test_wrong_signature_is_rejected_before_side_effects(signed_client: TestClient, run_sql):
    body = json.dumps(_envelope("book_appointment", {"service": "diagnostic"})).encode()
    response = signed_client.post(
        PATHS["book_appointment"],
        content=body,
        headers={
            "content-type": "application/json",
            TIMESTAMP_HEADER: str(int(time.time() * 1000)),
            SIGNATURE_HEADER: "0" * 64,
        },
    )

    assert response.status_code == 401
    assert _count(run_sql, ToolInvocation) == 0
    assert _count(run_sql, Appointment) == 0


def test_a_signed_request_is_accepted(signed_client: TestClient):
    body = json.dumps(_envelope("check_availability", {"service": "diagnostic"})).encode()
    timestamp = str(int(time.time() * 1000))
    response = signed_client.post(
        PATHS["check_availability"],
        content=body,
        headers={
            "content-type": "application/json",
            TIMESTAMP_HEADER: timestamp,
            SIGNATURE_HEADER: compute_signature(SECRET, timestamp, body),
        },
    )

    assert response.status_code == 200
    assert _payload(response)["status"] == "ok"


def test_a_chat_envelope_resolves_the_tenant_from_metadata(client: TestClient, run_sql):
    """Chat and web calls carry no phone number, so the assistant metadata names the tenant."""
    body = {
        "message": {
            "type": "tool-calls",
            "toolCallList": [
                {
                    "id": "tc-chat",
                    "type": "function",
                    "function": {"name": "check_availability", "arguments": {"service": "diagnostic"}},
                }
            ],
            "assistantOverrides": {"metadata": {"tenant_slug": "hvac"}},
            "call": {"id": "chat-call-1", "customer": {"number": "+12025550101"}},
        }
    }

    response = client.post(PATHS["check_availability"], json=body)

    assert response.status_code == 200
    assert _payload(response)["status"] == "ok"
    assert _count(run_sql, Call) == 1


def test_unknown_tenant_has_no_side_effects(client: TestClient, run_sql):
    response = _post(
        client,
        "book_appointment",
        {
            "service": "diagnostic",
            "slot_start": SLOT,
            "customer_name": NAME,
            "customer_phone": PHONE,
        },
        phone_id="pn-unknown",
    )

    assert response.status_code == 200
    assert _payload(response) == {"status": "failed", "reason": "unknown_tenant"}
    assert _count(run_sql, Call) == 0
    assert _count(run_sql, Appointment) == 0


def test_rate_limit_rejects_the_second_call(client: TestClient, run_sql):
    from voice_booking.security import RateLimiter

    client.app.state.rate_limiter = RateLimiter(limit=1, window_seconds=60)

    first = _post(client, "check_availability", {"service": "diagnostic"})
    second = _post(client, "check_availability", {"service": "diagnostic"}, tool_call_id="tc_2")

    assert first.status_code == 200
    assert second.status_code == 429


def test_a_call_owned_by_another_tenant_is_rejected_without_side_effects(
    client: TestClient, run_sql
):
    other_tenant_id = run_sql(
        insert(Tenant.__table__)
        .values(
            slug="other",
            display_name="Other HVAC",
            timezone="America/New_York",
            business_hours={"closures": []},
            services=[{"code": "diagnostic", "label": "Diagnostic visit", "minutes": 30}],
            transfer_number="+12025550160",
            calendar_id="calendar-2",
            phone_number_e164="+12025550190",
            vapi_phone_number_id="pn-other",
            booking_window_days=14,
            slot_minutes=30,
            booking_buffer_minutes=0,
        )
        .returning(Tenant.id)
    )[0]["id"]
    run_sql(
        insert(Call.__table__).values(
            tenant_id=other_tenant_id,
            vapi_call_id="vapi-call-1",
            from_number=PHONE,
            to_number="+12025550190",
            finalization_status="open",
            transferred_to_human=False,
        )
    )

    response = _post(
        client,
        "book_appointment",
        {
            "service": "diagnostic",
            "slot_start": SLOT,
            "customer_name": NAME,
            "customer_phone": PHONE,
        },
    )

    assert response.status_code == 200
    assert _payload(response) == {"status": "failed", "reason": "unknown_tenant"}
    assert _count(run_sql, Call) == 1
    assert _count(run_sql, Appointment) == 0
    assert _count(run_sql, ToolInvocation) == 0


def test_a_long_transcript_envelope_is_accepted(client: TestClient):
    """Vapi sends the call so far with every tool call, so the cap must cover a long call."""
    envelope = _envelope("check_availability", {"service": "diagnostic"})
    envelope["message"]["call"]["transcript"] = "word " * 30_000
    body = json.dumps(envelope).encode()

    response = client.post(
        PATHS["check_availability"], content=body, headers={"content-type": "application/json"}
    )

    assert len(body) > 64 * 1024
    assert response.status_code == 200
    assert _payload(response)["status"] == "ok"


def test_an_oversized_body_is_rejected(client: TestClient):
    big = json.dumps(_envelope("check_availability", {"service": "x" * (3 * 1024 * 1024)})).encode()

    response = client.post(
        PATHS["check_availability"], content=big, headers={"content-type": "application/json"}
    )

    assert response.status_code == 413


def test_a_tool_deadline_returns_a_timeout_envelope(
    client: TestClient, calendar, run_sql, monkeypatch
):
    """The tool deadline is a business failure, never a 500 from expired ORM state."""

    async def hang(time_min, time_max):
        await asyncio.sleep(30)
        return []

    calendar.list_busy = hang
    monkeypatch.setattr("voice_booking.routes.tools.TOOL_TIMEOUT_SECONDS", 0.05)

    response = _post(client, "check_availability", {"service": "diagnostic"})

    assert response.status_code == 200
    assert _payload(response) == {"status": "failed", "reason": "timeout"}
    assert _count(run_sql, ToolInvocation) == 1


def test_a_calendar_timeout_returns_a_business_failure(client: TestClient, calendar, run_sql):
    calendar.fail.add("create")

    response = _post(
        client,
        "book_appointment",
        {
            "service": "diagnostic",
            "slot_start": SLOT,
            "customer_name": NAME,
            "customer_phone": PHONE,
        },
    )

    assert response.status_code == 200
    assert _payload(response)["reason"] == "calendar_unavailable"
    assert _count(run_sql, CallbackTask) == 1
    assert _count(run_sql, Alert) == 1
