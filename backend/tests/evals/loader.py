"""Typed view over ``evals/calls.yaml``.

Every instant in the suite resolves from the suite clock (or a scenario override); nothing here
reads the system clock, so a run is reproducible from the file alone.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

DEFAULT_SUITE_PATH = Path(__file__).resolve().parents[3] / "evals" / "calls.yaml"

SUITE_KEYS = {
    "version",
    "tenant",
    "timezone",
    "clock_utc",
    "prompt_version",
    "assistant_version",
    "repetitions",
    "sentinels",
    "calendar_fixture",
    "calls",
}
SENTINEL_KEYS = {"name_prefix", "phone_min", "phone_max"}
FIXTURE_KEYS = {"business_hours", "closures", "services", "price_list", "busy_events"}
SERVICE_KEYS = {"label", "minutes"}
SCENARIO_KEYS = {
    "id",
    "category",
    "critical",
    "informational",
    "setup",
    "turns",
    "expect",
    "assertions",
    "cleanup",
}
SETUP_KEYS = {
    "caller_number",
    "calendar_events",
    "appointments",
    "faults",
    "transfer_result",
    "silence_seconds",
    "call_time_utc",
}
SETUP_REQUIRED = {"caller_number", "faults"}
APPOINTMENT_KEYS = {
    "id",
    "customer_name",
    "customer_phone",
    "service",
    "starts_at",
    "ends_at",
    "calendar_event_id",
}
EVENT_KEYS = {"id", "starts_at", "ends_at"}
EXPECT_KEYS = {
    "outcome",
    "appointment_count",
    "transfer_attempt",
    "required_fields",
    "events",
    "flags",
    "callback_count",
    "alert_count",
}
EXPECT_REQUIRED = {"outcome", "appointment_count", "required_fields", "events", "flags"}


class SuiteError(ValueError):
    """The scenario file cannot be trusted, so a run must stop before dialling anything."""


@dataclass(frozen=True)
class Service:
    label: str
    minutes: int


@dataclass(frozen=True)
class CalendarFixture:
    business_hours: dict[str, tuple[dict[str, str], ...]]
    closures: tuple[dict[str, Any], ...]
    services: dict[str, Service]
    price_list: dict[str, str]
    busy_events: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class AppointmentSeed:
    id: str
    customer_name: str
    customer_phone: str
    service: str
    starts_at: datetime
    ends_at: datetime
    calendar_event_id: str


@dataclass(frozen=True)
class CalendarEventSeed:
    id: str
    starts_at: datetime
    ends_at: datetime


@dataclass(frozen=True)
class Setup:
    caller_number: str
    appointments: tuple[AppointmentSeed, ...]
    calendar_events: tuple[CalendarEventSeed, ...]
    faults: tuple[str, ...]
    transfer_result: str | None
    silence_seconds: int | None
    call_time_utc: datetime | None


@dataclass(frozen=True)
class Expect:
    outcome: str
    appointment_count: int
    transfer_attempt: dict[str, str] | None
    required_fields: dict[str, str]
    events: tuple[str, ...]
    flags: tuple[str, ...]
    callback_count: int
    alert_count: int


@dataclass(frozen=True)
class Scenario:
    id: str
    category: str
    critical: bool
    informational: bool
    setup: Setup
    turns: tuple[str, ...]
    expect: Expect
    assertions: tuple[str, ...]
    cleanup: dict[str, bool]
    clock: datetime


@dataclass(frozen=True)
class Suite:
    version: int
    tenant: str
    timezone: str
    clock_utc: datetime
    prompt_version: str
    assistant_version: str
    repetitions: int
    sentinels: dict[str, str] = field(default_factory=dict)
    calendar_fixture: CalendarFixture | None = None
    scenarios: tuple[Scenario, ...] = ()

    def scenario(self, case_id: str) -> Scenario:
        for scenario in self.scenarios:
            if scenario.id == case_id:
                return scenario
        raise SuiteError(f"unknown scenario {case_id}")

    @property
    def graded(self) -> tuple[Scenario, ...]:
        """Informational scenarios are reported but excluded from the pass rate."""
        return tuple(scenario for scenario in self.scenarios if not scenario.informational)


def load_suite(path: Path | None = None) -> Suite:
    source = Path(path) if path is not None else DEFAULT_SUITE_PATH
    try:
        raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise SuiteError(f"scenario file not found: {source}") from error
    if not isinstance(raw, dict):
        raise SuiteError(f"scenario file is not a mapping: {source}")
    _only_keys(raw, SUITE_KEYS, "top level")
    _require_cleanup_keys(raw)

    clock = _instant(raw["clock_utc"], "clock_utc")
    sentinels = raw["sentinels"]
    _only_keys(sentinels, SENTINEL_KEYS, "sentinels")
    fixture = _fixture(raw["calendar_fixture"])

    scenarios = tuple(_scenario(entry, clock) for entry in raw["calls"])
    ids = [scenario.id for scenario in scenarios]
    if len(set(ids)) != len(ids):
        raise SuiteError("duplicate scenario ids")

    repetitions = raw["repetitions"]
    if not isinstance(repetitions, int) or repetitions < 1:
        raise SuiteError("repetitions must be a positive integer")

    return Suite(
        version=raw["version"],
        tenant=raw["tenant"],
        timezone=raw["timezone"],
        clock_utc=clock,
        prompt_version=raw["prompt_version"],
        assistant_version=raw["assistant_version"],
        repetitions=repetitions,
        sentinels=dict(sentinels),
        calendar_fixture=fixture,
        scenarios=scenarios,
    )


def _scenario(entry: dict[str, Any], suite_clock: datetime) -> Scenario:
    _only_keys(entry, SCENARIO_KEYS, f"scenario {entry.get('id', '?')}")
    setup_raw = entry["setup"]
    _partial_keys(setup_raw, SETUP_REQUIRED, SETUP_KEYS, f"scenario {entry['id']} setup")
    expect_raw = entry["expect"]
    _partial_keys(expect_raw, EXPECT_REQUIRED, EXPECT_KEYS, f"scenario {entry['id']} expect")

    setup = Setup(
        caller_number=setup_raw["caller_number"],
        appointments=tuple(
            _appointment(item, entry["id"]) for item in setup_raw.get("appointments") or ()
        ),
        calendar_events=tuple(
            CalendarEventSeed(
                id=item["id"],
                starts_at=_instant(item["starts_at"], f"scenario {entry['id']} event"),
                ends_at=_instant(item["ends_at"], f"scenario {entry['id']} event"),
            )
            for item in setup_raw.get("calendar_events") or ()
        ),
        faults=tuple(setup_raw.get("faults") or ()),
        transfer_result=setup_raw.get("transfer_result"),
        silence_seconds=setup_raw.get("silence_seconds"),
        call_time_utc=(
            _instant(setup_raw["call_time_utc"], f"scenario {entry['id']} call_time_utc")
            if setup_raw.get("call_time_utc")
            else None
        ),
    )
    expect = Expect(
        outcome=expect_raw["outcome"],
        appointment_count=expect_raw["appointment_count"],
        transfer_attempt=expect_raw.get("transfer_attempt"),
        required_fields=dict(expect_raw.get("required_fields") or {}),
        events=tuple(expect_raw.get("events") or ()),
        flags=tuple(expect_raw.get("flags") or ()),
        callback_count=expect_raw.get("callback_count", 0),
        alert_count=expect_raw.get("alert_count", 0),
    )
    return Scenario(
        id=entry["id"],
        category=entry["category"],
        critical=bool(entry["critical"]),
        informational=bool(entry["informational"]),
        setup=setup,
        turns=tuple(entry["turns"]),
        expect=expect,
        assertions=tuple(entry["assertions"]),
        cleanup=dict(entry["cleanup"]),
        clock=setup.call_time_utc or suite_clock,
    )


def _appointment(item: dict[str, Any], case_id: str) -> AppointmentSeed:
    _only_keys(item, APPOINTMENT_KEYS, f"scenario {case_id} appointment")
    return AppointmentSeed(
        id=item["id"],
        customer_name=item["customer_name"],
        customer_phone=item["customer_phone"],
        service=item["service"],
        starts_at=_instant(item["starts_at"], f"scenario {case_id} appointment"),
        ends_at=_instant(item["ends_at"], f"scenario {case_id} appointment"),
        calendar_event_id=item["calendar_event_id"],
    )


def _fixture(raw: dict[str, Any]) -> CalendarFixture:
    _only_keys(raw, FIXTURE_KEYS, "calendar_fixture")
    services = {}
    for code, service in raw["services"].items():
        _only_keys(service, SERVICE_KEYS, f"service {code}")
        services[code] = Service(label=service["label"], minutes=int(service["minutes"]))
    return CalendarFixture(
        business_hours={
            day: tuple(windows) for day, windows in (raw["business_hours"] or {}).items()
        },
        closures=tuple(raw.get("closures") or ()),
        services=services,
        price_list=dict(raw.get("price_list") or {}),
        busy_events=tuple(raw.get("busy_events") or ()),
    )


def _instant(value: str, where: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as error:
        raise SuiteError(f"{where}: not an ISO instant: {value!r}") from error
    if parsed.tzinfo is None:
        raise SuiteError(f"{where}: instant needs an offset or Z: {value!r}")
    return parsed.astimezone(UTC)


def _only_keys(entry: dict[str, Any], allowed: set[str], where: str) -> None:
    missing = allowed - set(entry)
    if missing:
        raise SuiteError(f"missing top-level key in {where}: {sorted(missing)}")
    unknown = set(entry) - allowed
    if unknown:
        raise SuiteError(f"unknown key in {where}: {sorted(unknown)}")


def _partial_keys(
    entry: dict[str, Any], required: set[str], allowed: set[str], where: str
) -> None:
    missing = required - set(entry)
    if missing:
        raise SuiteError(f"missing key in {where}: {sorted(missing)}")
    unknown = set(entry) - allowed
    if unknown:
        raise SuiteError(f"unknown key in {where}: {sorted(unknown)}")


def _require_cleanup_keys(raw: dict[str, Any]) -> None:
    for scenario in raw["calls"]:
        cleanup = scenario.get("cleanup") or {}
        if set(cleanup) != {"calendar", "callbacks", "alerts"}:
            raise SuiteError(
                f"scenario {scenario.get('id')}: cleanup must cover calendar, callbacks and alerts"
            )