"""The acceptance run: ``pytest -m eval``.

A missing credential or a missing chat transport is a configuration error, so it fails loudly
instead of skipping: a silent skip would look like a green acceptance run.
"""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.evals.cleanup import cleanup_scenario, empty_cleanup, merge_cleanup
from tests.evals.fixtures import reset_database, seed_case, seed_tenant
from tests.evals.loader import Suite, load_suite
from tests.evals.report import CaseResult, evaluate_gates, write_report
from tests.evals.runner import ChatTransport, observe, score
from tests.evals.transport import VapiChatTransport
from voice_booking.calendar_adapter import build_calendar_adapter
from voice_booking.config import Settings, get_settings
from voice_booking.db import Database
from voice_booking.metrics import config_hash

pytestmark = pytest.mark.eval

REPO_ROOT = Path(__file__).resolve().parents[3]
SUITE_PATH = REPO_ROOT / "evals" / "calls.yaml"
OUTPUT_ROOT = Path(os.environ.get("EVAL_OUTPUT_DIR") or REPO_ROOT / "evals" / "output")
REQUIRED_ENV = (
    "VAPI_API_KEY",
    "VAPI_ASSISTANT_ID",
    "APP_PUBLIC_BASE_URL",
    "DATABASE_URL",
    "GOOGLE_SERVICE_ACCOUNT_FILE",
    "GOOGLE_CALENDAR_ID",
)


def _transport(suite: Suite, database: Database) -> ChatTransport:
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        pytest.fail(f"config error: missing {', '.join(missing)}")
    return VapiChatTransport(
        database,
        api_key=os.environ["VAPI_API_KEY"],
        assistant_id=os.environ["VAPI_ASSISTANT_ID"],
        tenant_slug=suite.tenant,
    )


@pytest.fixture(scope="module")
def suite():
    return load_suite(SUITE_PATH)


@pytest.fixture(scope="module")
def database():
    settings = get_settings()
    if not settings.database_url:
        pytest.fail("config error: DATABASE_URL is not set")
    return Database.from_url(settings.database_url)


def test_the_acceptance_suite_meets_every_gate(suite, database):
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        pytest.fail(f"config error: missing {', '.join(missing)}")

    transport = _transport(suite, database)
    settings = Settings(
        app_profile=os.environ.get("APP_PROFILE", "acceptance"),
        database_url=settings_db_url(),
    )
    calendar = build_calendar_adapter(settings)
    generated_at = datetime.now(UTC).isoformat()
    results: list[CaseResult] = []
    cleanup = empty_cleanup()

    import asyncio

    async def run_all() -> None:
        nonlocal cleanup
        try:
            for scenario in suite.scenarios:
                for repetition in range(1, suite.repetitions + 1):
                    # One scenario per database: a slot booked by another scenario would otherwise
                    # collide on the tenant-wide active-slot index.
                    await reset_database(database)
                    await seed_tenant(database, suite)
                    async with database.session() as session:
                        seeded = await seed_case(session, suite, scenario, repetition=repetition)
                        await session.commit()
                    await transport.run(scenario, vapi_call_id=seeded.vapi_call_id)
                    async with database.session() as session:
                        observation = await observe(session, seeded, suite)
                        latencies = await _tool_latencies(session, seeded)
                        cost = await _cost(session, seeded)
                    verdict = score(scenario, observation, suite)
                    results.append(
                        CaseResult(
                            case_id=scenario.id,
                            repetition=repetition,
                            critical=scenario.critical,
                            informational=scenario.informational,
                            passed=verdict.passed,
                            outcome=observation.outcome,
                            fields_correct=verdict.fields_correct,
                            fields_total=verdict.fields_total,
                            metrics={
                                "tool_latency_ms": _mean_latency(latencies),
                                "tool_latency_samples": latencies,
                                "first_audio_latency_ms": None,
                                "cost_cents": cost,
                                "duplicates": observation.duplicate_events,
                            },
                            failures=verdict.failures,
                            details={"unjudged": list(verdict.unjudged)},
                        )
                    )
                    cleanup = merge_cleanup(cleanup, await cleanup_scenario(database, calendar))
        finally:
            close = getattr(calendar, "aclose", None)
            if close is not None:
                await close()

    asyncio.run(run_all())
    gates = evaluate_gates(
        results,
        tool_latency_budget_ms=settings.tool_latency_budget_ms or 3000,
        first_audio_budget_ms=settings.voice_latency_p95_budget_ms,
    )
    report_path = write_report(
        OUTPUT_ROOT / generated_at.replace(":", "").replace("+", "z"),
        run_id=generated_at,
        config={
            "tenant": suite.tenant,
            "timezone": suite.timezone,
            "prompt_version": suite.prompt_version,
            "assistant_version": suite.assistant_version,
            "repetitions": suite.repetitions,
            "config_hash": config_hash(settings),
        },
        results=results,
        gates=gates,
        cleanup=cleanup,
        generated_at=generated_at,
    )

    assert gates.passed, f"gates failed: {gates.failures}; report: {report_path}"


def settings_db_url() -> str:
    value = os.environ.get("DATABASE_URL")
    if not value:
        pytest.fail("config error: DATABASE_URL is not set")
    return value


async def _tool_latencies(session, seeded) -> list[int]:
    from sqlalchemy import select

    from voice_booking.models import ToolInvocation

    return list(
        await session.scalars(
            select(ToolInvocation.latency_ms)
            .where(ToolInvocation.call_id == seeded.call_id)
            .order_by(ToolInvocation.created_at)
        )
    )


def _mean_latency(values: list[int]) -> int | None:
    return round(sum(values) / len(values)) if values else None


async def _cost(session, seeded) -> int | None:
    from voice_booking.models import Call

    call = await session.get(Call, seeded.call_id)
    return call.cost_cents if call else None