"""The calendar adapter owns the deadline, the retries and the stable event key."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from voice_booking.calendar_adapter import (
    CALENDAR_API_URL,
    CalendarError,
    CalendarUnavailable,
    GoogleCalendarAdapter,
    TransientCalendarError,
    parse_event,
    run_with_deadline,
)

EVENTS_URL = f"{CALENDAR_API_URL}/calendars/calendar-1/events"

START = datetime(2026, 3, 10, 18, 0, tzinfo=UTC)
END = START + timedelta(minutes=30)
EVENT_JSON = {
    "id": "evt-1",
    "start": {"dateTime": "2026-03-10T18:00:00Z"},
    "end": {"dateTime": "2026-03-10T18:30:00Z"},
    "extendedProperties": {"private": {"calendar_event_key": "key-1"}},
}


class _Clock:
    def __init__(self) -> None:
        self.value = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.value

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.value += seconds


def _adapter(client: httpx.AsyncClient | None = None) -> GoogleCalendarAdapter:
    credentials = SimpleNamespace(valid=True, token="token-1")
    return GoogleCalendarAdapter("calendar-1", credentials=credentials, client=client)


async def test_create_sends_the_stable_key_as_a_private_property():
    with respx.mock(base_url=EVENTS_URL) as router:
        route = router.post("").mock(return_value=httpx.Response(200, json=EVENT_JSON))

        event = await _adapter().create(
            key="key-1",
            summary="Diagnostic visit",
            starts_at=START,
            ends_at=END,
            timezone="America/New_York",
        )

    body = json.loads(route.calls[0].request.content)
    assert body["extendedProperties"]["private"]["calendar_event_key"] == "key-1"
    assert body["start"] == {"dateTime": "2026-03-10T18:00:00Z", "timeZone": "America/New_York"}
    assert route.calls[0].request.headers["authorization"] == "Bearer token-1"
    assert event.event_id == "evt-1"
    assert event.key == "key-1"
    assert event.starts_at == START


async def test_find_by_key_filters_on_the_private_property():
    with respx.mock(base_url=EVENTS_URL) as router:
        route = router.get("").mock(return_value=httpx.Response(200, json={"items": [EVENT_JSON]}))

        events = await _adapter().find_by_key("key-1")

    assert route.calls[0].request.url.params["privateExtendedProperty"] == "calendar_event_key=key-1"
    assert [event.event_id for event in events] == ["evt-1"]


async def test_find_by_key_returns_no_match_for_an_empty_listing():
    with respx.mock(base_url=EVENTS_URL) as router:
        router.get("").mock(return_value=httpx.Response(200, json={"items": []}))

        assert await _adapter().find_by_key("key-1") == ()


async def test_list_busy_skips_cancelled_and_transparent_events():
    items = [
        EVENT_JSON,
        {**EVENT_JSON, "id": "evt-2", "status": "cancelled"},
        {**EVENT_JSON, "id": "evt-3", "transparency": "transparent"},
        {**EVENT_JSON, "id": "evt-4", "start": {"dateTime": "2026-03-10T19:00:00-04:00"}},
    ]
    with respx.mock(base_url=EVENTS_URL) as router:
        route = router.get("").mock(return_value=httpx.Response(200, json={"items": items}))

        busy = await _adapter().list_busy(START - timedelta(days=1), START + timedelta(days=1))

    assert route.calls[0].request.url.params["singleEvents"] == "true"
    assert [event.start for event in busy] == [START, datetime(2026, 3, 10, 23, 0, tzinfo=UTC)]


async def test_server_errors_are_retried_then_succeed():
    with respx.mock(base_url=EVENTS_URL) as router:
        router.post("").mock(
            side_effect=[httpx.Response(503), httpx.Response(200, json=EVENT_JSON)]
        )

        event = await _adapter().create(
            key="key-1", summary="Visit", starts_at=START, ends_at=END, timezone="America/New_York"
        )

    assert event.event_id == "evt-1"


async def test_exhausted_retries_raise_calendar_unavailable():
    with respx.mock(base_url=EVENTS_URL) as router:
        router.post("").mock(return_value=httpx.Response(503))

        with pytest.raises(CalendarUnavailable):
            await _adapter().create(
                key="key-1", summary="Visit", starts_at=START, ends_at=END, timezone="UTC"
            )


async def test_client_errors_are_not_retried():
    with respx.mock(base_url=EVENTS_URL) as router:
        route = router.post("").mock(return_value=httpx.Response(400))

        with pytest.raises(CalendarError):
            await _adapter().create(
                key="key-1", summary="Visit", starts_at=START, ends_at=END, timezone="UTC"
            )

    assert route.call_count == 1


async def test_cancelling_a_missing_event_is_successful():
    with respx.mock(base_url=EVENTS_URL) as router:
        router.delete("/evt-1").mock(return_value=httpx.Response(404))

        await _adapter().cancel("evt-1")


async def test_move_rewrites_times_and_key_on_the_same_event():
    moved = {
        **EVENT_JSON,
        "start": {"dateTime": "2026-03-11T18:00:00Z"},
        "extendedProperties": {"private": {"calendar_event_key": "key-2"}},
    }
    with respx.mock(base_url=EVENTS_URL) as router:
        route = router.patch("/evt-1").mock(return_value=httpx.Response(200, json=moved))

        event = await _adapter().move(
            "evt-1",
            key="key-2",
            starts_at=START + timedelta(days=1),
            ends_at=END + timedelta(days=1),
            timezone="America/New_York",
        )

    body = json.loads(route.calls[0].request.content)
    assert route.calls[0].request.method == "PATCH"
    assert body["extendedProperties"]["private"]["calendar_event_key"] == "key-2"
    assert event.event_id == "evt-1"
    assert event.key == "key-2"


async def test_run_with_deadline_retries_three_times_and_bounds_the_backoff():
    clock = _Clock()
    attempts = []

    async def operation() -> None:
        attempts.append(clock())
        raise TransientCalendarError("503")

    with pytest.raises(CalendarUnavailable):
        await run_with_deadline(
            operation, deadline_ms=3000, attempts=3, now=clock, sleep=clock.sleep
        )

    assert len(attempts) == 3
    assert sum(clock.sleeps) <= 0.3


async def test_run_with_deadline_stops_when_the_budget_is_gone():
    clock = _Clock()
    attempts = []

    async def operation() -> None:
        attempts.append(clock())
        clock.value += 3.0
        raise TransientCalendarError("timeout")

    with pytest.raises(CalendarUnavailable):
        await run_with_deadline(
            operation, deadline_ms=3000, attempts=3, now=clock, sleep=clock.sleep
        )

    assert len(attempts) == 1


async def test_run_with_deadline_lets_permanent_errors_through():
    async def operation() -> None:
        raise CalendarError("400")

    with pytest.raises(CalendarError):
        await run_with_deadline(operation, deadline_ms=3000, attempts=3)


def test_events_keep_the_offset_they_were_given_in():
    event = parse_event(
        {
            "id": "evt-9",
            "start": {"dateTime": "2026-03-10T14:00:00-04:00"},
            "end": {"dateTime": "2026-03-10T14:30:00-04:00"},
            "extendedProperties": {"private": {"calendar_event_key": "key-9"}},
        }
    )

    assert event.starts_at == datetime(2026, 3, 10, 14, 0, tzinfo=ZoneInfo("America/New_York"))
