"""A run is only green when every hard gate clears; soft gates are reported, never silent."""

import json
import math

from tests.evals.report import (
    CaseResult,
    evaluate_gates,
    summarize,
    write_report,
)


def _case(
    case_id: str,
    *,
    passed: bool = True,
    critical: bool = False,
    informational: bool = False,
    repetition: int = 1,
    fields: tuple[int, int] = (4, 4),
    tool_ms: int | None = 900,
    voice_ms: int | None = None,
    cost: int | None = 90,
    outcome: str = "booked",
    duplicates: int = 0,
) -> CaseResult:
    return CaseResult(
        case_id=case_id,
        repetition=repetition,
        critical=critical,
        informational=informational,
        passed=passed,
        outcome=outcome,
        fields_correct=fields[0],
        fields_total=fields[1],
        metrics={
            "tool_latency_ms": tool_ms,
            "first_audio_latency_ms": voice_ms,
            "cost_cents": cost,
            "duplicates": duplicates,
        },
        failures=() if passed else ("expected booked, got closed",),
        details={},
    )


def _suite(count: int = 19, *, critical: tuple[str, ...] = ("c001",)) -> list[CaseResult]:
    results = []
    for index in range(count):
        case_id = f"c{index + 1:03d}"
        results.append(_case(case_id, critical=case_id in critical))
    results.append(_case("c016", informational=True, outcome="message_taken"))
    return results


def test_a_clean_run_passes_with_full_rates():
    gates = evaluate_gates(_suite(), tool_latency_budget_ms=3000)

    assert gates.passed is True
    assert gates.failures == ()
    assert gates.metrics["completion_rate"] == 1.0
    assert gates.metrics["field_accuracy"] == 1.0


def test_one_failure_still_meets_eighteen_of_nineteen():
    results = _suite()
    results[0] = _case("c001", passed=False, critical=False)
    results[1] = _case("c002", passed=True)
    # c001 is critical in the default suite, so drop the critical flag for this comparison.
    gates = evaluate_gates(results, tool_latency_budget_ms=3000)

    assert math.isclose(gates.metrics["completion_rate"], 18 / 19)
    assert gates.passed is True


def test_a_failed_critical_scenario_blocks_the_run():
    results = _suite()
    results[0] = _case("c001", passed=False, critical=True)

    gates = evaluate_gates(results, tool_latency_budget_ms=3000)

    assert gates.passed is False
    assert any("critical" in failure for failure in gates.failures)


def test_field_accuracy_below_ninety_five_percent_blocks_the_run():
    results = _suite()
    results[0] = _case("c001", critical=False, fields=(0, 100))

    gates = evaluate_gates(results, tool_latency_budget_ms=3000)

    assert gates.passed is False
    assert any("field accuracy" in failure for failure in gates.failures)


def test_the_tool_p95_is_a_hard_gate_and_voice_latency_is_soft():
    slow = _suite()
    for index in range(3):
        slow[index] = _case(f"c{index + 1:03d}", critical=False, tool_ms=5000)

    gates = evaluate_gates(slow, tool_latency_budget_ms=3000, first_audio_budget_ms=50)

    assert gates.passed is False
    assert any("tool" in failure for failure in gates.failures)
    assert gates.metrics["first_audio_latency_ms"]["samples"] == 0
    assert "first_audio_latency_ms" in gates.metrics["missing"]


def test_duplicate_side_effects_block_the_run():
    results = _suite()
    results[0] = _case("c001", critical=False, duplicates=1)

    gates = evaluate_gates(results, tool_latency_budget_ms=3000)

    assert gates.passed is False
    assert any("duplicate" in failure for failure in gates.failures)


def test_cost_coverage_below_ninety_percent_is_reported_not_guessed():
    results = _suite()
    for index in range(5):
        results[index] = _case(f"c{index + 1:03d}", cost=None)

    summary = summarize(results)
    gates = evaluate_gates(results, tool_latency_budget_ms=3000)

    assert summary["cost_cents"]["coverage"] < 0.9
    assert summary["cost_cents"]["conclusive"] is False
    assert gates.passed is True


def test_the_report_is_written_with_metrics_gates_and_cleanup(tmp_path):
    results = _suite()
    gates = evaluate_gates(results, tool_latency_budget_ms=3000)

    path = write_report(
        tmp_path,
        run_id="run-1",
        config={
            "tenant": "hvac",
            "prompt_version": "v1",
            "assistant_version": "eval-2026-03",
            "repetitions": 3,
            "config_hash": "a" * 64,
        },
        results=results,
        gates=gates,
        cleanup={"calendar_events_removed": 1, "callbacks_removed": 0, "alerts_removed": 0},
        generated_at="2026-03-09T15:00:00+00:00",
    )

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert path.name == "report.json"
    assert payload["run_id"] == "run-1"
    assert payload["passed"] is True
    assert payload["cleanup"]["calendar_events_removed"] == 1
    assert len(payload["results"]) == len(results)
    assert payload["metrics"]["completion_rate"] == 1.0