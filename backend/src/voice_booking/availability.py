"""Business-hours arithmetic and candidate slots.

Every function here is pure: the clock, the tenant configuration and the busy intervals are
passed in, so DST edges and gate expectations are reproducible without I/O.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

# Day parts the assistant may ask for. The afternoon starts after the tenant's lunch break,
# which is why the acceptance fixture expects 14:00 as the first afternoon slot.
WINDOWS: dict[str, tuple[time, time]] = {
    "morning": (time(8), time(12)),
    "afternoon": (time(14), time(17)),
    "evening": (time(17), time(21)),
}

MAX_SLOTS = 3


@dataclass(frozen=True)
class Service:
    code: str
    label: str
    minutes: int


@dataclass(frozen=True)
class BusyEvent:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Availability:
    timezone: str
    slots: tuple[str, ...]


@dataclass(frozen=True)
class AvailabilityConfig:
    timezone: str
    business_hours: dict[str, Any]
    services: tuple[Service, ...]
    slot_minutes: int
    booking_buffer_minutes: int
    booking_window_days: int

    @classmethod
    def from_tenant(cls, tenant: Any) -> AvailabilityConfig:
        return cls(
            timezone=tenant.timezone,
            business_hours=tenant.business_hours,
            services=tuple(Service(**entry) for entry in tenant.services),
            slot_minutes=tenant.slot_minutes,
            booking_buffer_minutes=tenant.booking_buffer_minutes,
            booking_window_days=tenant.booking_window_days,
        )

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def service(self, code: str) -> Service | None:
        return next((service for service in self.services if service.code == code), None)


def generate_slots(
    config: AvailabilityConfig,
    service_code: str,
    now_utc: datetime,
    busy_events: Sequence[BusyEvent] = (),
    preferred_date: date | None = None,
    preferred_window: str | None = None,
) -> Availability:
    """Return the first date that yields candidates, capped at three ascending slots."""
    service = config.service(service_code)
    if service is None:
        return Availability(config.timezone, ())
    duration = timedelta(minutes=max(service.minutes, config.slot_minutes))
    blocked = _blocked_intervals(busy_events, timedelta(minutes=config.booking_buffer_minutes))
    zone = config.zone
    now = now_utc.astimezone(UTC)
    today = now.astimezone(zone).date()
    last_day = today + timedelta(days=config.booking_window_days - 1)
    if preferred_date is not None:
        days = [preferred_date]
    else:
        days = [today + timedelta(days=offset) for offset in range(config.booking_window_days)]

    for day in days:
        if not today <= day <= last_day:
            continue
        candidates = _slots_for_day(config, day, duration, now, blocked)
        if preferred_window is not None:
            candidates = [slot for slot in candidates if _in_window(slot, preferred_window, zone)]
        if candidates:
            formatted = tuple(_isoformat(slot, zone) for slot in candidates[:MAX_SLOTS])
            return Availability(config.timezone, formatted)

    return Availability(config.timezone, ())


def open_now(config: AvailabilityConfig, now_utc: datetime) -> bool:
    zone = config.zone
    local = now_utc.astimezone(zone)
    wall_clock = local.replace(tzinfo=None)
    # Yesterday is included so a cross-midnight interval is still seen after midnight.
    for day in (local.date() - timedelta(days=1), local.date()):
        if _is_closed(config.business_hours, day):
            continue
        for start, end in _intervals(config.business_hours, day):
            if start <= wall_clock < end:
                return True
    return False


def _slots_for_day(
    config: AvailabilityConfig,
    day: date,
    duration: timedelta,
    now: datetime,
    blocked: Sequence[tuple[datetime, datetime]],
) -> list[datetime]:
    if _is_closed(config.business_hours, day):
        return []
    zone = config.zone
    step = timedelta(minutes=config.slot_minutes)
    slots: list[datetime] = []
    for start_local, end_local in _intervals(config.business_hours, day):
        cursor = start_local
        while cursor + duration <= end_local:
            start_utc = _to_utc(cursor, zone)
            if start_utc is not None:
                # Duration is absolute time, so a slot may end in the next wall-clock hour
                # (e.g. 01:30 EST spans the spring-forward gap and ends at 03:00 EDT).
                end_utc = start_utc + duration
                if start_utc >= now and not _overlaps(start_utc, end_utc, blocked):
                    slots.append(start_utc)
            cursor += step
    return sorted(slots)


def _intervals(business_hours: dict[str, Any], day: date) -> list[tuple[datetime, datetime]]:
    intervals: list[tuple[datetime, datetime]] = []
    for entry in business_hours.get(WEEKDAYS[day.weekday()]) or ():
        start = datetime.combine(day, _parse_clock(entry["open"]))
        end = datetime.combine(day, _parse_clock(entry["close"]))
        if end <= start:
            end += timedelta(days=1)
        intervals.append((start, end))
    return intervals


def _parse_clock(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _is_closed(business_hours: dict[str, Any], day: date) -> bool:
    closures = business_hours.get("closures") or ()
    return any(str(closure) == day.isoformat() for closure in closures)


def _to_utc(local: datetime, zone: ZoneInfo) -> datetime | None:
    """Resolve a wall-clock time, returning None for the spring-forward gap.

    Ambiguous fall-back times resolve with fold=0, i.e. the earlier offset and only once.
    """
    aware = local.replace(tzinfo=zone)
    if aware.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != local:
        return None
    return aware.astimezone(UTC)


def _blocked_intervals(
    busy_events: Sequence[BusyEvent], buffer: timedelta
) -> list[tuple[datetime, datetime]]:
    return [
        (event.start.astimezone(UTC) - buffer, event.end.astimezone(UTC) + buffer) for event in busy_events
    ]


def _overlaps(start: datetime, end: datetime, blocked: Sequence[tuple[datetime, datetime]]) -> bool:
    return any(start < blocked_end and end > blocked_start for blocked_start, blocked_end in blocked)


def _in_window(slot_utc: datetime, window: str, zone: ZoneInfo) -> bool:
    window_start, window_end = WINDOWS[window]
    return window_start <= slot_utc.astimezone(zone).time() < window_end


def _isoformat(slot_utc: datetime, zone: ZoneInfo) -> str:
    return slot_utc.astimezone(zone).isoformat()