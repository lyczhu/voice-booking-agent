"""HubSpot notes and Twilio SMS: two plain REST calls, no SDK, no retries of their own."""

import logging
from datetime import UTC, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger("voice_booking.notifications")

HUBSPOT_API_URL = "https://api.hubapi.com"
TWILIO_API_URL = "https://api.twilio.com"
TWILIO_MESSAGES_PATH = "/2010-04-01/Accounts/{sid}/Messages.json"
REQUEST_TIMEOUT_SECONDS = 10.0


class Notifier(Protocol):
    async def note(self, *, phone: str, body: str) -> str: ...

    async def sms(self, *, to: str, body: str) -> str: ...


class HttpNotifier:
    def __init__(
        self,
        *,
        hubspot_token: str,
        twilio_account_sid: str,
        twilio_auth_token: str,
        twilio_from_number: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._hubspot_token = hubspot_token
        self._twilio_sid = twilio_account_sid
        self._twilio_token = twilio_auth_token
        self._twilio_from = twilio_from_number
        self._client = client

    @classmethod
    def from_settings(cls, settings: Any) -> HttpNotifier:
        return cls(
            hubspot_token=settings.hubspot_token or "",
            twilio_account_sid=settings.twilio_account_sid or "",
            twilio_auth_token=settings.twilio_auth_token or "",
            twilio_from_number=settings.twilio_from_number or "",
        )

    async def note(self, *, phone: str, body: str) -> str:
        headers = {"authorization": f"Bearer {self._hubspot_token}"}
        contact_id = await self._contact_id(phone, headers)
        note = await self._json(
            "POST",
            f"{HUBSPOT_API_URL}/crm/v3/objects/notes",
            headers=headers,
            json={
                "properties": {
                    "hs_note_body": body,
                    # HubSpot rejects the note without it: "Some required properties were not set".
                    "hs_timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                }
            },
        )
        note_id = str(note["id"])
        await self._json(
            "PUT",
            f"{HUBSPOT_API_URL}/crm/v4/objects/notes/{note_id}/associations/default/contacts/{contact_id}",
            headers=headers,
            json={},
        )
        return note_id

    async def sms(self, *, to: str, body: str) -> str:
        response = await self._http.post(
            f"{TWILIO_API_URL}{TWILIO_MESSAGES_PATH.format(sid=self._twilio_sid)}",
            auth=(self._twilio_sid, self._twilio_token),
            data={"To": to, "From": self._twilio_from, "Body": body},
        )
        if response.status_code >= 400:
            raise RuntimeError(f"twilio {response.status_code}: {response.text[:200]}")
        return str(response.json()["sid"])

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS)
        return self._client

    async def _contact_id(self, phone: str, headers: dict[str, str]) -> str:
        found = await self._json(
            "POST",
            f"{HUBSPOT_API_URL}/crm/v3/objects/contacts/search",
            headers=headers,
            json={
                "filterGroups": [
                    {"filters": [{"propertyName": "phone", "operator": "EQ", "value": phone}]}
                ],
                "properties": ["phone"],
                "limit": 1,
            },
        )
        results = found.get("results") or []
        if results:
            return str(results[0]["id"])
        created = await self._json(
            "POST",
            f"{HUBSPOT_API_URL}/crm/v3/objects/contacts",
            headers=headers,
            json={"properties": {"phone": phone}},
        )
        return str(created["id"])

    async def _json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        response = await self._http.request(method, url, **kwargs)
        if response.status_code >= 400:
            raise RuntimeError(f"hubspot {response.status_code}: {response.text[:200]}")
        return response.json() if response.content else {}


def compose_note(*, call_outcome: str | None, summary: dict[str, Any], appointment: Any) -> str:
    fields = summary.get("fields") or {}
    name = getattr(appointment, "customer_name", None) or fields.get("customer_name") or "unknown"
    slot = getattr(appointment, "starts_at", None)
    lines = [
        f"Call outcome: {call_outcome or 'unknown'}",
        f"Summary intent: {summary.get('intent', 'other')}",
        f"Service: {summary.get('service') or 'n/a'}",
        f"Customer name: {name}",
        f"Next action: {summary.get('next_action') or 'Review call'}",
        f"Flags: {', '.join(summary.get('flags') or []) or 'none'}",
        f"Appointment: {slot.isoformat() if isinstance(slot, datetime) else 'none'}",
    ]
    return "\n".join(lines)


def compose_sms(*, tenant_name: str, starts_at: datetime, timezone: str) -> str:
    local = starts_at.astimezone(ZoneInfo(timezone))
    clock = local.strftime("%I:%M %p").lstrip("0")
    return (
        f"Your {tenant_name} appointment is confirmed for {local:%A}, {local:%B} {local.day} "
        f"at {clock}. Reply to this number to change it."
    )