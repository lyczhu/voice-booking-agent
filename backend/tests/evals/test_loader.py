"""The scenario file is the single source of truth and never reads the system clock."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.evals.loader import SuiteError, load_suite

REPO_ROOT = Path(__file__).resolve().parents[3]
SUITE_PATH = REPO_ROOT / "evals" / "calls.yaml"


@pytest.fixture(scope="module")
def suite():
    return load_suite(SUITE_PATH)


def test_the_suite_pins_platform_versions_and_a_fixed_clock(suite):
    assert suite.version == 1
    assert suite.tenant == "hvac"
    assert suite.timezone == "America/New_York"
    assert suite.clock_utc == datetime(2026, 3, 6, 12, 0, tzinfo=UTC)
    assert suite.prompt_version == "v1"
    assert suite.assistant_version == "eval-2026-03"
    assert suite.repetitions == 3


def test_every_scenario_has_a_fixture_a_clock_and_a_judgement(suite):
    scenario = suite.scenario("c001")

    assert scenario.clock == suite.clock_utc
    assert scenario.category == "happy_path"
    assert scenario.critical is True
    assert scenario.informational is False
    assert scenario.setup.caller_number == "+12025550101"
    assert len(scenario.turns) == 3
    assert scenario.expect.outcome == "booked"
    assert scenario.expect.required_fields["slot_start"] == "2026-03-10T14:00:00-04:00"
    assert scenario.assertions[0] == "one_calendar_event"
    assert scenario.cleanup["calendar"] is True


def test_a_scenario_clock_can_override_the_suite_clock(tmp_path):
    path = tmp_path / "calls.yaml"
    path.write_text(
        SUITE_PATH.read_text(encoding="utf-8").replace(
            '      caller_number: "+12025550105"',
            '      caller_number: "+12025550105"\n      call_time_utc: "2026-03-07T02:00:00Z"',
        ),
        encoding="utf-8",
    )

    suite = load_suite(path)

    assert suite.scenario("c005").clock == datetime(2026, 3, 7, 2, 0, tzinfo=UTC)


def test_the_fixture_carries_business_hours_services_and_prices(suite):
    fixture = suite.calendar_fixture

    assert fixture.business_hours["monday"] == ({"open": "09:00", "close": "17:00"},)
    assert fixture.services["no_heat"].minutes == 60
    assert fixture.price_list == {"diagnostic": "$95"}
    assert fixture.busy_events == ()


def test_a_malformed_suite_fails_loudly(tmp_path):
    broken = tmp_path / "calls.yaml"
    broken.write_text("version: 1\ncalls: []\n", encoding="utf-8")

    with pytest.raises(SuiteError, match="missing top-level key"):
        load_suite(broken)