"""Offline acceptance pipeline: scripted driving, judging, gates, report and cleanup.

The scripted transport replays each scenario's expected tool conversation, so this test proves
the pipeline itself works end to end. It cannot prove agent quality: the summary fields stay
missing and the gates must catch that.
"""

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from tests.evals.cleanup import cleanup_scenario, empty_cleanup, merge_cleanup
from tests.evals.fake_transport import ScriptedTransport, UnsupportedScenario
from tests.evals.fixtures import reset_database, seed_case, seed_tenant
from tests.evals.loader import Scenario, Suite, load_suite
from tests.evals.report import CaseResult, evaluate_gates, write_report
from tests.evals.runner import Observation, Verdict, observe, score
from voice_booking.calendar_adapter import FakeCalendarAdapter
from voice_booking.config import get_settings
from voice_booking.db import Database
from voice_booking.models import Alert, Appointment, Call, CallbackTask, ToolInvocation

SUITE_PATH = Path(__file__).resolve().parents[3] / "evals" / "calls.yaml"
TRANSFER_ONLY = ("c012", "c013")
KNOWN_EXPECTATION_GAP = {
    "c017": "the calendar-unavailable path records message_taken; the suite expects fallback_message"
}


@pytest.fixture(scope="module")
def suite() -> Suite:
    return load_suite(SUITE_PATH)


@pytest.fixture
def database(seeded_database: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Database]:
    monkeypatch.setenv("EVAL_CLOCK_UTC", "2026-03-06T12:00:00Z")
    monkeypatch.setenv("DASHBOARD_OPERATOR_TOKEN", "operator")
    get_settings.cache_clear()
    instance = Database(create_async_engine(seeded_database, poolclass=NullPool))
    try:
        yield instance
    finally:
        asyncio.run(reset_database(instance))
        asyncio.run(instance.dispose())


def test_the_scripted_pipeline_scores_reports_and_cleans_up(
    suite: Suite, database: Database, tmp_path: Path
) -> None:
    cases, verdicts, observations, skipped, cleanup = asyncio.run(_run(suite, database))

    assert skipped == list(TRANSFER_ONLY)
    failing = {
        case_id: verdict.failures
        for case_id, verdict in verdicts.items()
        if not verdict.passed
    }
    assert set(failing) == set(KNOWN_EXPECTATION_GAP), failing
    assert observations["c017"].outcome == "message_taken"
    assert cleanup["calendar_events_removed"] > 0

    gates = evaluate_gates(cases, tool_latency_budget_ms=3000)
    assert gates.passed is False
    assert any("field accuracy" in failure for failure in gates.failures)

    report = write_report(
        tmp_path / "offline-run",
        run_id="offline-scripted",
        config={"suite": SUITE_PATH.name, "repetitions": 1, "transport": "scripted"},
        results=cases,
        gates=gates,
        cleanup=cleanup,
        generated_at=datetime.now(UTC).isoformat(),
    )
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["passed"] is False
    assert len(payload["results"]) == len(suite.scenarios) - len(TRANSFER_ONLY)
    assert payload["metrics"]["completion_rate"] == pytest.approx(16 / 17)
    assert payload["cleanup"] == cleanup

    asyncio.run(reset_database(database))
    assert asyncio.run(_counts(database)) == (0, 0, 0)


async def _run(
    suite: Suite, database: Database
) -> tuple[list[CaseResult], dict[str, Verdict], dict[str, Observation], list[str], dict[str, int]]:
    transport = ScriptedTransport(database, suite)
    calendar = FakeCalendarAdapter()
    cases: list[CaseResult] = []
    verdicts: dict[str, Verdict] = {}
    observations: dict[str, Observation] = {}
    skipped: list[str] = []
    cleanup = empty_cleanup()

    for scenario in suite.scenarios:
        # Each scenario runs on a clean database: an active slot booked by another scenario would
        # otherwise collide on the tenant-wide active-slot index.
        await reset_database(database)
        await seed_tenant(database, suite)
        async with database.session() as session:
            seeded = await seed_case(session, suite, scenario, repetition=1)
            await session.commit()
        try:
            await transport.run(scenario, vapi_call_id=seeded.vapi_call_id)
        except UnsupportedScenario:
            skipped.append(scenario.id)
            continue
        async with database.session() as session:
            observation = await observe(session, seeded, suite)
            latencies = await _tool_latencies(session, seeded.call_id)
            call = await session.get(Call, seeded.call_id)
        verdict = score(scenario, observation, suite)
        verdicts[scenario.id] = verdict
        observations[scenario.id] = observation
        cases.append(_case_result(scenario, verdict, observation, latencies, call))
        cleanup = merge_cleanup(cleanup, await cleanup_scenario(database, calendar))
    return cases, verdicts, observations, skipped, cleanup


def _case_result(
    scenario: Scenario,
    verdict: Verdict,
    observation: Observation,
    latencies: list[int],
    call: Call | None,
) -> CaseResult:
    return CaseResult(
        case_id=scenario.id,
        repetition=1,
        critical=scenario.critical,
        informational=scenario.informational,
        passed=verdict.passed,
        outcome=observation.outcome,
        fields_correct=verdict.fields_correct,
        fields_total=verdict.fields_total,
        metrics={
            "tool_latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
            "tool_latency_samples": latencies,
            "first_audio_latency_ms": None,
            "cost_cents": call.cost_cents if call else None,
            "duplicates": observation.duplicate_events,
        },
        failures=verdict.failures,
        details={"unjudged": list(verdict.unjudged)},
    )


async def _tool_latencies(session: AsyncSession, call_id: Any) -> list[int]:
    return list(
        await session.scalars(
            select(ToolInvocation.latency_ms)
            .where(ToolInvocation.call_id == call_id)
            .order_by(ToolInvocation.created_at)
        )
    )


async def _counts(database: Database) -> tuple[int, int, int]:
    async with database.session() as session:
        appointments = await session.scalar(
            select(func.count()).select_from(Appointment)
        )
        callbacks = await session.scalar(select(func.count()).select_from(CallbackTask))
        alerts = await session.scalar(select(func.count()).select_from(Alert))
    return appointments, callbacks, alerts
