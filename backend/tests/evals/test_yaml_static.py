"""Static checks on the scenario file itself: no network, no database, no credentials."""

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SUITE_PATH = REPO_ROOT / "evals" / "calls.yaml"
TOP_LEVEL_KEYS = {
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
KNOWN_FAULTS = {"calendar_unavailable", "slot_conflict_after_check", "duplicate_tool_callback"}
KNOWN_TRANSFER_RESULTS = {None, "connected", "no_answer"}
PHONE_FIELDS = ("customer_phone", "caller_number", "phone")
CASE_ID = re.compile(r"^c\d{3}$")


@pytest.fixture(scope="module")
def raw() -> dict:
    return yaml.safe_load(SUITE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def scenarios(raw: dict) -> list[dict]:
    return raw["calls"]


def test_the_file_declares_exactly_the_ten_fixed_top_level_keys(raw):
    assert set(raw) == TOP_LEVEL_KEYS


def test_there_are_exactly_twenty_uniquely_named_scenarios(scenarios):
    ids = [scenario["id"] for scenario in scenarios]

    assert len(scenarios) == 20
    assert len(set(ids)) == 20
    assert all(CASE_ID.match(case) for case in ids)
    assert sorted(ids) == sorted(f"c{index:03d}" for index in range(1, 21))


def test_the_suite_is_pinned_to_three_repetitions_and_a_fixed_clock(raw):
    assert raw["repetitions"] == 3
    assert raw["clock_utc"] == "2026-03-06T12:00:00Z"
    assert raw["timezone"] == "America/New_York"


def test_c016_is_the_only_informational_scenario(scenarios):
    informational = [scenario["id"] for scenario in scenarios if scenario["informational"]]

    assert informational == ["c016"]
    assert sum(1 for scenario in scenarios if not scenario["informational"]) == 19


def test_every_scenario_is_complete_and_cleans_up_after_itself(scenarios):
    for scenario in scenarios:
        where = scenario["id"]
        # A silence scenario deliberately carries no turns.
        assert "turns" in scenario, where
        assert scenario["assertions"], where
        assert set(scenario["setup"]) >= {"caller_number", "faults"}, where
        assert set(scenario["expect"]) >= {"outcome", "required_fields", "events", "flags"}, where
        assert scenario["cleanup"] == {"calendar": True, "callbacks": True, "alerts": True}, where


def test_all_identities_use_the_reserved_sentinel_range(raw, scenarios):
    sentinels = raw["sentinels"]
    minimum = int(sentinels["phone_min"][1:])
    maximum = int(sentinels["phone_max"][1:])

    def _phone_ok(value: str) -> bool:
        return value.startswith("+") and value[1:].isdigit() and minimum <= int(value[1:]) <= maximum

    for scenario in scenarios:
        setup = scenario["setup"]
        assert _phone_ok(setup["caller_number"]), scenario["id"]
        for appointment in setup.get("appointments") or []:
            assert appointment["customer_name"].startswith("Acceptance"), scenario["id"]
            assert _phone_ok(appointment["customer_phone"]), scenario["id"]
        for name, value in (scenario["expect"].get("required_fields") or {}).items():
            if name == "customer_name":
                assert value.startswith(sentinels["name_prefix"]), scenario["id"]
            if name in PHONE_FIELDS:
                assert _phone_ok(value), scenario["id"]


def test_faults_and_transfer_results_stay_inside_the_supported_set(scenarios):
    transfer_results = set()
    for scenario in scenarios:
        setup = scenario["setup"]
        faults = set(setup.get("faults") or [])
        assert faults <= KNOWN_FAULTS, scenario["id"]
        transfer_results.add(setup.get("transfer_result"))

    assert transfer_results <= KNOWN_TRANSFER_RESULTS


def test_relative_dates_are_absolute_local_times_after_the_fixed_clock(raw, scenarios):
    assert raw["clock_utc"].endswith("Z")
    for scenario in scenarios:
        fields = scenario["expect"].get("required_fields") or {}
        for name, value in fields.items():
            if not name.endswith("_start"):
                continue
            assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$", value), (
                scenario["id"],
                name,
            )
            assert value > raw["clock_utc"][:19], (scenario["id"], name)