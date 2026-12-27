"""Run report and gates.

Hard gates block the run: critical scenarios, completion rate, field accuracy, tool p95 and
duplicate side effects. First-audio latency is a soft gate — a small sample is reported as
``missing`` and never fails the run on its own.
"""

import json
import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from voice_booking.metrics import median_of, percentile_summary, rate

COMPLETION_MIN = 18 / 19
FIELD_ACCURACY_MIN = 0.95
COST_COVERAGE_MIN = 0.9


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    repetition: int
    critical: bool
    informational: bool
    passed: bool
    outcome: str | None
    fields_correct: int
    fields_total: int
    metrics: dict[str, Any] = field(default_factory=dict)
    failures: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GateReport:
    passed: bool
    failures: tuple[str, ...]
    warnings: tuple[str, ...]
    metrics: dict[str, Any]


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    graded = [result for result in results if not result.informational]
    fields_total = sum(result.fields_total for result in graded)
    fields_correct = sum(result.fields_correct for result in graded)
    costs = [result.metrics.get("cost_cents") for result in graded]
    present_costs = [cost for cost in costs if cost is not None]
    coverage = rate(len(present_costs), len(results))
    latency_samples: list[int | None] = []
    for result in results:
        samples = result.metrics.get("tool_latency_samples")
        if isinstance(samples, list) and samples:
            latency_samples.extend(samples)
        else:
            latency_samples.append(result.metrics.get("tool_latency_ms"))
    return {
        "cases": len(results),
        "graded_cases": len(graded),
        "passed_cases": sum(1 for result in graded if result.passed),
        "completion_rate": rate(sum(1 for result in graded if result.passed), len(graded)),
        "field_accuracy": rate(fields_correct, fields_total),
        "fields_correct": fields_correct,
        "fields_total": fields_total,
        "transfer_rate": rate(
            sum(1 for result in graded if result.outcome == "transferred"), len(graded)
        ),
        "fallback_rate": rate(
            sum(1 for result in graded if result.outcome == "fallback_message"), len(graded)
        ),
        "tool_latency_ms": percentile_summary(latency_samples),
        "first_audio_latency_ms": percentile_summary(
            result.metrics.get("first_audio_latency_ms") for result in results
        ),
        "cost_cents": {
            "median": median_of(present_costs),
            "samples": len(present_costs),
            "total": len(results),
            "coverage": coverage,
            "conclusive": coverage is not None and coverage >= COST_COVERAGE_MIN,
        },
        "duplicates": sum(int(result.metrics.get("duplicates") or 0) for result in results),
    }


def evaluate_gates(
    results: list[CaseResult],
    *,
    tool_latency_budget_ms: int,
    first_audio_budget_ms: int | None = None,
) -> GateReport:
    metrics = summarize(results)
    failures: list[str] = []
    warnings: list[str] = []

    failed_critical = sorted(
        {result.case_id for result in results if result.critical and not result.passed}
    )
    if failed_critical:
        failures.append(f"critical scenarios failed: {', '.join(failed_critical)}")

    completion = metrics["completion_rate"]
    if completion is not None and completion < COMPLETION_MIN:
        failures.append(f"completion rate {completion:.3f} below {COMPLETION_MIN:.3f}")

    accuracy = metrics["field_accuracy"]
    if accuracy is not None and accuracy < FIELD_ACCURACY_MIN:
        failures.append(f"field accuracy {accuracy:.3f} below {FIELD_ACCURACY_MIN:.3f}")

    tool = metrics["tool_latency_ms"]
    if tool["p95"] is None:
        failures.append("tool latency has no samples")
    elif tool["p95"] > tool_latency_budget_ms:
        failures.append(
            f"tool p95 {tool['p95']} ms above budget {tool_latency_budget_ms} ms"
        )

    if metrics["duplicates"]:
        failures.append(f"duplicate side effects: {metrics['duplicates']}")

    voice = metrics["first_audio_latency_ms"]
    if voice["p50"] is None:
        metrics.setdefault("missing", [])
    if voice["p95"] is not None and first_audio_budget_ms is not None:
        if voice["p95"] > first_audio_budget_ms:
            warnings.append(
                f"first-audio p95 {voice['p95']} ms above soft budget {first_audio_budget_ms} ms"
            )
    if voice["p50"] is None:
        warnings.append("first-audio latency has no samples (chat-driven run)")

    metrics["missing"] = [
        name for name in ("first_audio_latency_ms",) if metrics[name]["p50"] is None
    ]
    if not metrics["cost_cents"]["conclusive"]:
        warnings.append("cost coverage below 90%: no cost conclusion may be claimed")

    passed = not failures
    return GateReport(
        passed=passed, failures=tuple(failures), warnings=tuple(warnings), metrics=metrics
    )


def write_report(
    directory: Path,
    *,
    run_id: str,
    config: dict[str, Any],
    results: list[CaseResult],
    gates: GateReport,
    cleanup: dict[str, Any],
    generated_at: str | None = None,
) -> Path:
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    payload = {
        "run_id": run_id,
        "generated_at": generated_at or datetime.now().astimezone().isoformat(),
        "passed": gates.passed,
        "config": config,
        "metrics": gates.metrics,
        "gates": {
            "passed": gates.passed,
            "failures": list(gates.failures),
            "warnings": list(gates.warnings),
        },
        "cleanup": cleanup,
        "results": [_result_payload(result) for result in results],
    }
    path = target / "report.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _result_payload(result: CaseResult) -> dict[str, Any]:
    return {
        "case_id": result.case_id,
        "repetition": result.repetition,
        "critical": result.critical,
        "informational": result.informational,
        "passed": result.passed,
        "outcome": result.outcome,
        "fields_correct": result.fields_correct,
        "fields_total": result.fields_total,
        "metrics": result.metrics,
        "failures": list(result.failures),
        "details": result.details,
    }


def completion_is_close(left: float | None, right: float) -> bool:
    return left is not None and math.isclose(left, right)