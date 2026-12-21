"""Scripted transport for the offline acceptance-pipeline check.

It drives the tool endpoints through a ``TestClient`` — no Vapi and no LLM — so judging, gating,
reporting and cleanup can run while the Chat API requires a payment method on the org.

The confirmation delivery is recorded as sent because the real SMS channel belongs to the
client's Twilio account; a real run without Twilio fails ``one_sms`` on purpose.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from tests.evals.fixtures import build_calendar
from tests.evals.loader import Scenario, Suite
from tests.evals.runner import ChatTransport
from voice_booking.calendar_adapter import FakeCalendarAdapter, calendar_scope
from voice_booking.db import Database
from voice_booking.main import create_app
from voice_booking.models import Call, NotificationDelivery

TOOL_PATHS = {
    "check_availability": "/tools/check-availability",
    "book_appointment": "/tools/book-appointment",
    "reschedule_appointment": "/tools/reschedule-appointment",
    "cancel_appointment": "/tools/cancel-appointment",
    "take_message": "/tools/take-message",
}
PHONE_ID = "eval-phone"
TENANT_NUMBER = "+12025550100"
RIVAL_NUMBER = "+12025550199"
MESSAGE_REASON = "The caller asked for a callback"


class UnsupportedScenario(RuntimeError):
    """The scenario needs a capability this deployment does not carry yet."""


@contextmanager
def _client(calendar: Any) -> Iterator[TestClient]:
    app = create_app()

    async def _override() -> Any:
        yield calendar

    app.dependency_overrides[calendar_scope] = _override
    with TestClient(app) as client:
        yield client


class ScriptedTransport(ChatTransport):
    """Replays each scenario's expected tool conversation against the running app."""

    def __init__(self, database: Database, suite: Suite) -> None:
        self._database = database
        self._suite = suite

    async def run(self, scenario: Scenario, *, vapi_call_id: str) -> None:
        if "transfer_to_human" in scenario.expect.events:
            raise UnsupportedScenario(scenario.id)
        calendar = self._calendar(scenario)
        with _client(calendar) as client:
            self._drive(client, scenario, vapi_call_id)
        await self._record_delivery(scenario, vapi_call_id)

    def _calendar(self, scenario: Scenario) -> Any:
        # The planted-conflict fixture inserts a second row for the slot the saga has already
        # reserved, which the active-slot index refuses; the race is modelled by a rival session
        # booking first instead.
        if "slot_conflict_after_check" in scenario.setup.faults:
            return FakeCalendarAdapter()
        return build_calendar(self._database, self._suite, scenario)

    def _drive(self, client: TestClient, scenario: Scenario, vapi_call_id: str) -> None:
        events = scenario.expect.events
        fields = scenario.expect.required_fields
        name = fields.get("customer_name") or "Acceptance C000"
        phone = fields.get("customer_phone") or scenario.setup.caller_number
        service = fields.get("service") or "diagnostic"
        slot = fields.get("slot_start")

        availability = None
        if "check_availability" in events:
            availability = self._call(
                client, vapi_call_id, "check_availability", {"service": service}, "tc-check"
            )

        if "book_appointment" in events:
            booking = {
                "service": service,
                "customer_name": name,
                "customer_phone": phone,
            }
            if "slot_conflict_after_check" in scenario.setup.faults:
                slots = (availability or {}).get("slots") or []
                assert slots, "the conflict scenario needs a slot to contest"
                contested = next((value for value in slots if value != slot), slots[0])
                self._call(
                    client,
                    f"eval-rival-{scenario.id}",
                    "book_appointment",
                    {
                        **booking,
                        "customer_name": "Acceptance Rival",
                        "customer_phone": RIVAL_NUMBER,
                        "slot_start": contested,
                    },
                    "tc-rival",
                )
                self._call(
                    client,
                    vapi_call_id,
                    "book_appointment",
                    {**booking, "slot_start": contested},
                    "tc-book-1",
                )
                self._call(
                    client,
                    vapi_call_id,
                    "book_appointment",
                    {**booking, "slot_start": slot},
                    "tc-book-2",
                )
            elif "duplicate_tool_callback" in scenario.setup.faults:
                for _ in range(2):
                    self._call(
                        client,
                        vapi_call_id,
                        "book_appointment",
                        {**booking, "slot_start": slot},
                        "tc-book",
                    )
            else:
                self._call(
                    client,
                    vapi_call_id,
                    "book_appointment",
                    {**booking, "slot_start": slot},
                    "tc-book",
                )

        if "reschedule_appointment" in events:
            self._call(
                client,
                vapi_call_id,
                "reschedule_appointment",
                {
                    "original_slot_start": _original_slot(scenario),
                    "new_slot_start": slot,
                    "customer_name": name,
                    "customer_phone": phone,
                },
                "tc-reschedule",
            )

        if "cancel_appointment" in events:
            self._call(
                client,
                vapi_call_id,
                "cancel_appointment",
                {
                    "original_slot_start": _original_slot(scenario),
                    "customer_name": name,
                    "customer_phone": phone,
                },
                "tc-cancel",
            )

        if "take_message" in events:
            self._call(
                client,
                vapi_call_id,
                "take_message",
                {
                    "customer_name": name,
                    "customer_phone": phone,
                    "reason": MESSAGE_REASON,
                },
                "tc-message",
            )

        if not events:
            self._end(client, vapi_call_id, phone)

    def _call(
        self,
        client: TestClient,
        vapi_call_id: str,
        tool: str,
        arguments: dict[str, Any],
        tool_call_id: str,
    ) -> dict[str, Any]:
        response = client.post(
            TOOL_PATHS[tool],
            json=_envelope(
                tool, vapi_call_id, arguments, f"{vapi_call_id}:{tool_call_id}"
            ),
        )
        assert response.status_code == 200, (tool, response.status_code, response.text)
        result = response.json()["results"][0]
        assert "error" not in result, (tool, result)
        return json.loads(result["result"])

    def _end(self, client: TestClient, vapi_call_id: str, caller_number: str) -> None:
        response = client.post(
            "/webhooks/vapi",
            json={
                "message": {
                    "type": "status-update",
                    "status": "ended",
                    "endedReason": "customer-ended-call",
                    "call": {
                        "id": vapi_call_id,
                        "customer": {"number": caller_number},
                        "phoneNumber": {"id": PHONE_ID, "number": TENANT_NUMBER},
                    },
                }
            },
        )
        assert response.status_code == 200, response.text

    async def _record_delivery(self, scenario: Scenario, vapi_call_id: str) -> None:
        if scenario.expect.outcome not in ("booked", "rescheduled"):
            return
        async with self._database.session() as session:
            call = await session.scalar(select(Call).where(Call.vapi_call_id == vapi_call_id))
            session.add(
                NotificationDelivery(
                    tenant_id=call.tenant_id,
                    call_id=call.id,
                    channel="sms_confirmation",
                    recipient_ref="***0101",
                    idempotency_key=f"eval:sms:{vapi_call_id}",
                    status="sent",
                    attempt_count=1,
                )
            )
            await session.commit()


def _envelope(
    tool: str, call_id: str, arguments: dict[str, Any], tool_call_id: str
) -> dict[str, Any]:
    return {
        "message": {
            "type": "tool-calls",
            "toolCallList": [
                {
                    "id": tool_call_id,
                    "type": "function",
                    "function": {"name": tool, "arguments": arguments},
                }
            ],
            "call": {
                "id": call_id,
                "customer": {"number": arguments.get("customer_phone") or "+12025550101"},
                "phoneNumber": {"id": PHONE_ID, "number": TENANT_NUMBER},
            },
        }
    }


def _original_slot(scenario: Scenario) -> str:
    appointments = scenario.setup.appointments
    if not appointments:
        raise UnsupportedScenario(scenario.id)
    return appointments[0].starts_at.isoformat()
