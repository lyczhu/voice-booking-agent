"""Availability is pure arithmetic: the clock is injected and DST edges must be reproducible."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from voice_booking.availability import (
    WEEKDAYS,
    AvailabilityConfig,
    BusyEvent,
    Service,
    generate_slots,
    open_now,
)


def _hours(**days: list[dict[str, str]]) -> dict[str, Any]:
    return {
        **{day: days.get(day, [{"open": "09:00", "close": "17:00"}]) for day in WEEKDAYS},
        "closures": [],
    }


def _config(**overrides: Any) -> AvailabilityConfig:
    values: dict[str, Any] = {
        "timezone": "America/New_York",
        "business_hours": _hours(),
        "services": (Service("diagnostic", "Diagnostic visit", 30),),
        "slot_minutes": 30,
        "booking_buffer_minutes": 0,
        "booking_window_days": 14,
    }
    values.update(overrides)
    return AvailabilityConfig(**values)


def _at(iso: str) -> datetime:
    return datetime.fromisoformat(iso).astimezone(UTC)


def _slots(config: AvailabilityConfig, now: str, **kwargs: Any) -> list[str]:
    return list(generate_slots(config, "diagnostic", _at(now), **kwargs).slots)


def test_spring_forward_local_times_are_never_offered():
    config = _config(business_hours=_hours(sunday=[{"open": "01:00", "close": "04:00"}], **{
        day: [] for day in WEEKDAYS if day != "sunday"
    }))

    slots = _slots(config, "2026-03-06T12:00:00Z", preferred_date=date(2026, 3, 8))

    assert slots == [
        "2026-03-08T01:00:00-05:00",
        "2026-03-08T01:30:00-05:00",
        "2026-03-08T03:00:00-04:00",
    ]


def test_fall_back_overlap_is_offered_once_with_the_earlier_offset():
    config = _config(business_hours=_hours(sunday=[{"open": "01:00", "close": "03:00"}], **{
        day: [] for day in WEEKDAYS if day != "sunday"
    }))

    slots = _slots(config, "2026-10-30T12:00:00Z", preferred_date=date(2026, 11, 1))

    assert slots == [
        "2026-11-01T01:00:00-04:00",
        "2026-11-01T01:30:00-04:00",
        "2026-11-01T02:00:00-05:00",
    ]


def test_afternoon_window_starts_at_the_configured_boundary():
    slots = _slots(
        _config(),
        "2026-03-06T12:00:00Z",
        preferred_date=date(2026, 3, 10),
        preferred_window="afternoon",
    )

    assert slots == [
        "2026-03-10T14:00:00-04:00",
        "2026-03-10T14:30:00-04:00",
        "2026-03-10T15:00:00-04:00",
    ]


def test_window_applies_to_the_first_day_that_has_matching_slots():
    slots = _slots(_config(), "2026-03-06T12:00:00Z", preferred_window="afternoon")

    assert slots[0] == "2026-03-06T14:00:00-05:00"


def test_slots_never_start_before_now():
    slots = _slots(_config(), "2026-03-10T15:00:00Z", preferred_date=date(2026, 3, 10))

    assert slots[0] == "2026-03-10T11:00:00-04:00"
    assert all(_at(slot) >= _at("2026-03-10T15:00:00Z") for slot in slots)


def test_slot_length_is_the_longer_of_service_and_slot_minutes():
    config = _config(slot_minutes=60)

    slots = _slots(config, "2026-03-06T12:00:00Z", preferred_date=date(2026, 3, 10))

    assert slots == [
        "2026-03-10T09:00:00-04:00",
        "2026-03-10T10:00:00-04:00",
        "2026-03-10T11:00:00-04:00",
    ]


def test_slots_must_finish_inside_business_hours():
    config = _config(services=(Service("diagnostic", "Diagnostic visit", 60),), slot_minutes=30)

    slots = _slots(config, "2026-03-06T20:00:00Z", preferred_date=date(2026, 3, 6))

    assert slots == [
        "2026-03-06T15:00:00-05:00",
        "2026-03-06T15:30:00-05:00",
        "2026-03-06T16:00:00-05:00",
    ]


def test_busy_events_are_expanded_by_the_booking_buffer():
    config = _config(booking_buffer_minutes=30)
    busy = [BusyEvent(_at("2026-03-10T14:00:00Z"), _at("2026-03-10T15:00:00Z"))]

    early = _slots(config, "2026-03-10T12:00:00Z", preferred_date=date(2026, 3, 10), busy_events=busy)
    late = _slots(config, "2026-03-10T14:30:00Z", preferred_date=date(2026, 3, 10), busy_events=busy)

    assert early == [
        "2026-03-10T09:00:00-04:00",
        "2026-03-10T11:30:00-04:00",
        "2026-03-10T12:00:00-04:00",
    ]
    assert late == [
        "2026-03-10T11:30:00-04:00",
        "2026-03-10T12:00:00-04:00",
        "2026-03-10T12:30:00-04:00",
    ]


def test_booking_window_bounds_the_search():
    config = _config(booking_window_days=3)

    assert _slots(config, "2026-03-06T12:00:00Z", preferred_date=date(2026, 3, 9)) == []
    assert _slots(config, "2026-03-06T12:00:00Z", preferred_date=date(2026, 3, 8)) != []


def test_closures_disable_the_whole_date():
    config = _config(business_hours={**_hours(), "closures": ["2026-03-10"]})

    assert _slots(config, "2026-03-06T12:00:00Z", preferred_date=date(2026, 3, 10)) == []


def test_cross_midnight_intervals_reach_into_the_next_day():
    config = _config(business_hours=_hours(friday=[{"open": "22:00", "close": "02:00"}], **{
        day: [] for day in WEEKDAYS if day != "friday"
    }))

    slots = _slots(config, "2026-03-13T12:00:00Z", preferred_date=date(2026, 3, 13))
    after_midnight = _slots(config, "2026-03-14T03:30:00Z", preferred_date=date(2026, 3, 13))

    assert slots == [
        "2026-03-13T22:00:00-04:00",
        "2026-03-13T22:30:00-04:00",
        "2026-03-13T23:00:00-04:00",
    ]
    assert after_midnight == [
        "2026-03-13T23:30:00-04:00",
        "2026-03-14T00:00:00-04:00",
        "2026-03-14T00:30:00-04:00",
    ]


def test_unknown_service_yields_no_slots():
    result = generate_slots(_config(), "install", _at("2026-03-06T12:00:00Z"))

    assert result.slots == ()
    assert result.timezone == "America/New_York"


def test_config_is_built_from_a_tenant_row():
    tenant = SimpleNamespace(
        timezone="America/Chicago",
        business_hours=_hours(),
        services=[{"code": "diagnostic", "label": "Diagnostic visit", "minutes": 30}],
        slot_minutes=30,
        booking_buffer_minutes=15,
        booking_window_days=7,
    )

    config = AvailabilityConfig.from_tenant(tenant)

    assert config.zone.key == "America/Chicago"
    assert config.service("diagnostic") == Service("diagnostic", "Diagnostic visit", 30)
    assert config.booking_buffer_minutes == 15


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        ("2026-03-10T18:00:00Z", True),
        ("2026-03-10T02:00:00Z", False),
        ("2026-03-10T22:00:00Z", False),
    ],
)
def test_open_now_follows_business_hours(now: str, expected: bool):
    assert open_now(_config(), _at(now)) is expected


def test_open_now_respects_closures():
    config = _config(business_hours={**_hours(), "closures": ["2026-03-10"]})

    assert open_now(config, _at("2026-03-10T18:00:00Z")) is False


def test_open_now_covers_cross_midnight_intervals():
    config = _config(business_hours=_hours(friday=[{"open": "22:00", "close": "02:00"}], **{
        day: [] for day in WEEKDAYS if day != "friday"
    }))

    assert open_now(config, _at("2026-03-14T05:00:00Z")) is True


def test_open_now_and_generated_slots_share_one_interval_rule():
    config = _config()
    now = _at("2026-03-10T14:00:00Z")

    assert open_now(config, now) is True
    assert _slots(config, "2026-03-10T14:00:00Z", preferred_date=date(2026, 3, 10))[0] == (
        "2026-03-10T10:00:00-04:00"
    )


def test_results_carry_the_tenant_timezone_and_ascending_offsets():
    result = generate_slots(_config(), "diagnostic", _at("2026-03-10T12:00:00Z"),
                            preferred_date=date(2026, 3, 10))

    assert result.timezone == "America/New_York"
    assert [slot[-6:] for slot in result.slots] == ["-04:00", "-04:00", "-04:00"]
    assert list(result.slots) == sorted(result.slots)
    assert len(result.slots) == 3