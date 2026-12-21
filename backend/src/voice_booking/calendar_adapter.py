"""Calendar access with a total deadline, bounded retries and a stable per-appointment key.

The key lives in the event's private extended properties so a crash between the calendar write
and the database commit can be repaired by looking the event up instead of creating a second one.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Protocol

import httpx
from fastapi import Depends
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

from voice_booking.availability import BusyEvent
from voice_booking.config import Settings, get_settings

CALENDAR_API_URL = "https://www.googleapis.com/calendar/v3"
logger = logging.getLogger("voice_booking.calendar")
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
CALENDAR_EVENT_KEY_PROPERTY = "calendar_event_key"
BACKOFF_MS = 150


class CalendarError(Exception):
    """Permanent failure: retrying the same request cannot help."""


class TransientCalendarError(CalendarError):
    """Retryable failure: timeout, connection error or 5xx."""


class CalendarUnavailable(CalendarError):
    """The deadline or the attempt budget ran out."""


class CalendarEventMissing(CalendarError):
    """The event is already gone, which makes cancellation idempotent."""


@dataclass(frozen=True)
class CalendarEvent:
    event_id: str
    key: str
    starts_at: datetime
    ends_at: datetime


class CalendarAdapter(Protocol):
    async def list_busy(self, time_min: datetime, time_max: datetime) -> Sequence[BusyEvent]: ...

    async def find_by_key(self, key: str) -> Sequence[CalendarEvent]: ...

    async def create(
        self,
        *,
        key: str,
        summary: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone: str,
        description: str = "",
    ) -> CalendarEvent: ...

    async def move(
        self,
        event_id: str,
        *,
        key: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone: str,
    ) -> CalendarEvent: ...

    async def cancel(self, event_id: str) -> None: ...


async def run_with_deadline[T](
    operation: Callable[[], Awaitable[T]],
    *,
    deadline_ms: int,
    attempts: int,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    backoff_ms: int = BACKOFF_MS,
) -> T:
    started = now()
    last_error: Exception | None = None
    for attempt in range(attempts):
        remaining = deadline_ms / 1000 - (now() - started)
        if remaining <= 0:
            break
        try:
            return await asyncio.wait_for(operation(), timeout=remaining)
        except (TimeoutError, TransientCalendarError) as error:
            last_error = error
            if attempt + 1 == attempts:
                break
            pause = min(backoff_ms / 1000, deadline_ms / 1000 - (now() - started))
            if pause > 0:
                await sleep(pause)
    raise CalendarUnavailable(str(last_error) if last_error else "deadline exceeded")


class GoogleCalendarAdapter:
    def __init__(
        self,
        calendar_id: str,
        *,
        credentials: Any,
        client: httpx.AsyncClient | None = None,
        deadline_ms: int = 3000,
        attempts: int = 3,
    ) -> None:
        self._calendar_id = calendar_id
        self._credentials = credentials
        self._client = client
        self._deadline_ms = deadline_ms
        self._attempts = attempts

    @classmethod
    def from_service_account(
        cls,
        calendar_id: str,
        service_account_file: str,
        *,
        deadline_ms: int = 3000,
        attempts: int = 3,
    ) -> GoogleCalendarAdapter:
        credentials = service_account.Credentials.from_service_account_file(
            service_account_file, scopes=[CALENDAR_SCOPE]
        )
        return cls(
            calendar_id, credentials=credentials, deadline_ms=deadline_ms, attempts=attempts
        )

    async def warm_up(self) -> None:
        """Prime the OAuth token, DNS and TLS before the first caller needs them."""

        async def prime() -> None:
            headers = await self._headers()
            now = datetime.now(UTC)
            await self._http.get(
                self._events_url,
                headers=headers,
                params={
                    "timeMin": _rfc3339(now),
                    "timeMax": _rfc3339(now + timedelta(days=1)),
                    "maxResults": 1,
                    "singleEvents": True,
                },
                timeout=15.0,
            )

        try:
            await asyncio.wait_for(prime(), timeout=15)
        except Exception:
            logger.warning("calendar_warmup_failed", exc_info=True)

    async def list_busy(self, time_min: datetime, time_max: datetime) -> Sequence[BusyEvent]:
        payload = await self._request(
            "GET",
            self._events_url,
            params={
                "timeMin": _rfc3339(time_min),
                "timeMax": _rfc3339(time_max),
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": 2500,
            },
        )
        return tuple(
            BusyEvent(start=event.starts_at, end=event.ends_at)
            for event in self._parse_items(payload)
            if event is not None
        )

    async def find_by_key(self, key: str) -> Sequence[CalendarEvent]:
        payload = await self._request(
            "GET",
            self._events_url,
            params={
                "privateExtendedProperty": f"{CALENDAR_EVENT_KEY_PROPERTY}={key}",
                "singleEvents": "true",
                "maxResults": 10,
            },
        )
        return tuple(event for event in self._parse_items(payload) if event is not None)

    async def create(
        self,
        *,
        key: str,
        summary: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone: str,
        description: str = "",
    ) -> CalendarEvent:
        payload = await self._request(
            "POST",
            self._events_url,
            json=self._body(key, summary, description, starts_at, ends_at, timezone),
        )
        return parse_event(payload)

    async def move(
        self,
        event_id: str,
        *,
        key: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone: str,
    ) -> CalendarEvent:
        payload = await self._request(
            "PATCH",
            self._event_url(event_id),
            json=self._body(key, None, None, starts_at, ends_at, timezone),
        )
        return parse_event(payload)

    async def cancel(self, event_id: str) -> None:
        try:
            await self._request("DELETE", self._event_url(event_id))
        except CalendarEventMissing:
            return

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def _events_url(self) -> str:
        return f"{CALENDAR_API_URL}/calendars/{self._calendar_id}/events"

    def _event_url(self, event_id: str) -> str:
        return f"{self._events_url}/{event_id}"

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            # The read timeout equals the whole budget: per-attempt bounds come from wait_for.
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(self._deadline_ms / 1000))
        return self._client

    async def _request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            response = await self._http.request(method, url, headers=await self._headers(), **kwargs)
            if response.status_code == 404 and method == "DELETE":
                raise CalendarEventMissing(url)
            if response.status_code >= 500:
                raise TransientCalendarError(f"{response.status_code} from calendar")
            if response.status_code >= 400:
                raise CalendarError(f"{response.status_code} from calendar: {response.text[:200]}")
            return response.json() if response.content else {}

        return await run_with_deadline(
            call, deadline_ms=self._deadline_ms, attempts=self._attempts
        )

    async def _headers(self) -> dict[str, str]:
        if not getattr(self._credentials, "valid", False):
            await asyncio.to_thread(self._credentials.refresh, GoogleAuthRequest())
        return {"authorization": f"Bearer {self._credentials.token}"}

    @staticmethod
    def _body(
        key: str,
        summary: str | None,
        description: str | None,
        starts_at: datetime,
        ends_at: datetime,
        timezone: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "start": {"dateTime": _rfc3339(starts_at), "timeZone": timezone},
            "end": {"dateTime": _rfc3339(ends_at), "timeZone": timezone},
            "extendedProperties": {"private": {CALENDAR_EVENT_KEY_PROPERTY: key}},
        }
        if summary is not None:
            body["summary"] = summary
        if description is not None:
            body["description"] = description
        return body

    def _parse_items(self, payload: dict[str, Any]) -> list[CalendarEvent | None]:
        items = payload.get("items")
        if not isinstance(items, list):
            return []
        return [parse_event(item) for item in items if self._is_busy(item)]

    @staticmethod
    def _is_busy(item: dict[str, Any]) -> bool:
        return item.get("status") != "cancelled" and item.get("transparency") != "transparent"


class FakeCalendarAdapter:
    """In-memory calendar for tests and offline evals, with per-operation failure injection."""

    def __init__(
        self,
        *,
        busy: Sequence[BusyEvent] = (),
        events: Sequence[CalendarEvent] = (),
        fail: Sequence[str] = (),
        on_create: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.events = list(events)
        self.fail = set(fail)
        self.on_create = on_create
        self.create_calls = 0
        self.move_calls = 0
        self.cancel_calls = 0
        self._busy = list(busy)
        self._next_id = 1

    async def list_busy(self, time_min: datetime, time_max: datetime) -> Sequence[BusyEvent]:
        return [
            *self._busy,
            *(BusyEvent(event.starts_at, event.ends_at) for event in self.events),
        ]

    async def find_by_key(self, key: str) -> Sequence[CalendarEvent]:
        return tuple(event for event in self.events if event.key == key)

    async def create(
        self,
        *,
        key: str,
        summary: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone: str,
        description: str = "",
    ) -> CalendarEvent:
        self.create_calls += 1
        if "create" in self.fail:
            raise CalendarUnavailable("fake create failure")
        if self.on_create is not None:
            await self.on_create()
        event = CalendarEvent(f"fake-{self._next_id}", key, starts_at, ends_at)
        self._next_id += 1
        self.events.append(event)
        return event

    async def move(
        self,
        event_id: str,
        *,
        key: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone: str,
    ) -> CalendarEvent:
        self.move_calls += 1
        if "move" in self.fail:
            raise CalendarUnavailable("fake move failure")
        index = next(
            (position for position, event in enumerate(self.events) if event.event_id == event_id),
            None,
        )
        if index is None:
            raise CalendarEventMissing(event_id)
        moved = CalendarEvent(event_id, key, starts_at, ends_at)
        self.events[index] = moved
        return moved

    async def cancel(self, event_id: str) -> None:
        self.cancel_calls += 1
        if "cancel" in self.fail:
            raise CalendarUnavailable("fake cancel failure")
        self.events = [event for event in self.events if event.event_id != event_id]


def parse_event(item: dict[str, Any]) -> CalendarEvent:
    private = (item.get("extendedProperties") or {}).get("private") or {}
    return CalendarEvent(
        event_id=str(item["id"]),
        key=str(private.get(CALENDAR_EVENT_KEY_PROPERTY, "")),
        starts_at=_parse_datetime(item["start"]),
        ends_at=_parse_datetime(item["end"]),
    )


def _parse_datetime(node: dict[str, Any]) -> datetime:
    value = node.get("dateTime") or node.get("date")
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class UnconfiguredCalendarAdapter:
    """No credentials: every call fails, so booking degrades to a callback instead of a lie."""

    async def list_busy(self, time_min: datetime, time_max: datetime) -> Sequence[BusyEvent]:
        raise CalendarUnavailable("calendar is not configured")

    async def find_by_key(self, key: str) -> Sequence[CalendarEvent]:
        raise CalendarUnavailable("calendar is not configured")

    async def create(
        self,
        *,
        key: str,
        summary: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone: str,
        description: str = "",
    ) -> CalendarEvent:
        raise CalendarUnavailable("calendar is not configured")

    async def move(
        self,
        event_id: str,
        *,
        key: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone: str,
    ) -> CalendarEvent:
        raise CalendarUnavailable("calendar is not configured")

    async def cancel(self, event_id: str) -> None:
        raise CalendarUnavailable("calendar is not configured")


SettingsDep = Annotated[Settings, Depends(get_settings, scope="lifespan")]


def build_calendar_adapter(settings: Settings) -> CalendarAdapter:
    if settings.google_service_account_file and settings.google_calendar_id:
        return GoogleCalendarAdapter.from_service_account(
            settings.google_calendar_id,
            settings.google_service_account_file,
            deadline_ms=settings.calendar_total_timeout_ms,
            attempts=settings.calendar_max_attempts,
        )
    return UnconfiguredCalendarAdapter()


async def calendar_scope(settings: SettingsDep) -> AsyncIterator[CalendarAdapter]:
    adapter = build_calendar_adapter(settings)
    warm_up = getattr(adapter, "warm_up", None)
    if warm_up is not None:
        await warm_up()
    try:
        yield adapter
    finally:
        close = getattr(adapter, "aclose", None)
        if close is not None:
            await close()


CalendarDep = Annotated[CalendarAdapter, Depends(calendar_scope, scope="lifespan")]