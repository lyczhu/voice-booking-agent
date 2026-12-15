"""HubSpot and Twilio are plain REST here; the delivery record is written by the worker."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
import respx

from voice_booking.notifications import (
    HUBSPOT_API_URL,
    TWILIO_API_URL,
    HttpNotifier,
    compose_note,
    compose_sms,
)

START = datetime(2026, 3, 9, 14, 0, tzinfo=UTC)


def _notifier() -> HttpNotifier:
    return HttpNotifier(
        hubspot_token="hubspot-token",
        twilio_account_sid="AC1",
        twilio_auth_token="auth-token",
        twilio_from_number="+12025550199",
    )


async def test_note_creates_a_contact_when_the_phone_is_unknown():
    with respx.mock(base_url=HUBSPOT_API_URL) as router:
        router.post("/crm/v3/objects/contacts/search").mock(
            return_value=httpx.Response(200, json={"results": []})
        )
        router.post("/crm/v3/objects/contacts").mock(
            return_value=httpx.Response(201, json={"id": "contact-1"})
        )
        note = router.post("/crm/v3/objects/notes").mock(
            return_value=httpx.Response(201, json={"id": "note-1"})
        )
        link = router.put(
            "/crm/v4/objects/notes/note-1/associations/default/contacts/contact-1"
        ).mock(return_value=httpx.Response(200, json={}))

        reference = await _notifier().note(phone="+12025550101", body="Called about a leak")

    assert reference == "note-1"
    body = json.loads(note.calls[0].request.content)
    assert body["properties"]["hs_note_body"] == "Called about a leak"
    # HubSpot rejects a note without a timestamp: "Some required properties were not set".
    assert body["properties"]["hs_timestamp"].endswith("Z")
    assert link.call_count == 1


async def test_note_reuses_an_existing_contact():
    with respx.mock(base_url=HUBSPOT_API_URL, assert_all_called=False) as router:
        router.post("/crm/v3/objects/contacts/search").mock(
            return_value=httpx.Response(200, json={"results": [{"id": "contact-9"}]})
        )
        create = router.post("/crm/v3/objects/contacts")
        router.post("/crm/v3/objects/notes").mock(
            return_value=httpx.Response(201, json={"id": "note-2"})
        )
        router.put("/crm/v4/objects/notes/note-2/associations/default/contacts/contact-9").mock(
            return_value=httpx.Response(200, json={})
        )

        await _notifier().note(phone="+12025550101", body="Called about a leak")

    assert create.call_count == 0


async def test_sms_posts_form_data_and_returns_the_provider_sid():
    with respx.mock(base_url=TWILIO_API_URL) as router:
        route = router.post("/2010-04-01/Accounts/AC1/Messages.json").mock(
            return_value=httpx.Response(201, json={"sid": "SM1"})
        )

        reference = await _notifier().sms(to="+12025550101", body="Confirmed for Monday")

    assert reference == "SM1"
    request = route.calls[0].request
    assert request.headers["authorization"].startswith("Basic ")
    assert "To=%2B12025550101" in request.content.decode()


async def test_a_provider_error_raises_so_the_job_can_retry():
    with respx.mock(base_url=HUBSPOT_API_URL) as router:
        router.post("/crm/v3/objects/contacts/search").mock(return_value=httpx.Response(503))

        with pytest.raises(RuntimeError):
            await _notifier().note(phone="+12025550101", body="Called about a leak")


def test_the_note_carries_the_outcome_and_the_summary_fields():
    appointment = SimpleNamespace(customer_name="Acceptance C001", starts_at=START)
    summary = {
        "intent": "new_appointment",
        "service": "diagnostic",
        "next_action": "Send confirmation",
        "flags": ["after_hours"],
    }

    body = compose_note(call_outcome="booked", summary=summary, appointment=appointment)

    assert "booked" in body
    assert "new_appointment" in body
    assert "diagnostic" in body
    assert "after_hours" in body


def test_the_sms_uses_the_tenant_clock():
    text = compose_sms(tenant_name="HVAC", starts_at=START, timezone="America/New_York")

    assert "HVAC" in text
    assert "Monday" in text
    assert "10:00" in text