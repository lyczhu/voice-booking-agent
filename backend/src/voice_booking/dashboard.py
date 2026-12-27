"""Read-only aggregates for the operator dashboard.

Every number carries its sample count, and a metric without samples is ``null`` with its name
listed in ``missing``: the page must never be able to present an estimate as a measurement.
"""

import hmac
from datetime import datetime
from typing import Annotated, Any

from fastapi import Header, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.config import Settings
from voice_booking.db import SettingsDep
from voice_booking.metrics import config_hash, rate
from voice_booking.models import Alert, Call, CallbackTask, EvalCaseResult, EvalRun, ToolInvocation
from voice_booking.observability import mask_name, mask_phone

OUTCOMES = ("booked", "rescheduled", "message_taken", "transferred", "closed", "fallback_message")
COMPLETED_OUTCOMES = ("booked", "rescheduled", "message_taken", "transferred")
DEFAULT_PAGE = 50
MAX_PAGE = 200

PageLimit = Annotated[int, Query(ge=1, le=MAX_PAGE)]
PageOffset = Annotated[int, Query(ge=0)]


async def require_operator(
    settings: SettingsDep,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = settings.dashboard_operator_token
    if not expected:
        raise HTTPException(status_code=503, detail="dashboard token is not configured")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="operator token required")


async def build_summary(
    session: AsyncSession, settings: Settings, *, now_utc: datetime
) -> dict[str, Any]:
    # Percentiles and counts are aggregated in SQL: the summary must not load every call row
    # into application memory as the call history grows.
    totals = (
        await session.execute(
            select(
                func.count().label("calls"),
                func.count(Call.outcome).label("with_outcome"),
                func.count().filter(Call.transferred_to_human.is_(True)).label("transferred"),
                func.count(Call.cost_cents).label("cost_samples"),
                func.percentile_cont(0.5).within_group(Call.cost_cents).label("cost_median"),
                func.percentile_disc(0.5)
                .within_group(Call.first_audio_latency_ms)
                .label("audio_p50"),
                func.percentile_disc(0.95)
                .within_group(Call.first_audio_latency_ms)
                .label("audio_p95"),
                func.count(Call.first_audio_latency_ms).label("audio_samples"),
            )
        )
    ).one()
    outcome_rows = (
        await session.execute(select(Call.outcome, func.count()).group_by(Call.outcome))
    ).all()
    tool = (
        await session.execute(
            select(
                func.percentile_disc(0.5).within_group(ToolInvocation.latency_ms).label("p50"),
                func.percentile_disc(0.95).within_group(ToolInvocation.latency_ms).label("p95"),
                func.count(ToolInvocation.latency_ms).label("samples"),
            )
        )
    ).one()

    outcomes = {name: 0 for name in OUTCOMES}
    for outcome, count in outcome_rows:
        if outcome in outcomes:
            outcomes[outcome] = count

    with_outcome = totals.with_outcome
    completion_rate = rate(sum(outcomes[name] for name in COMPLETED_OUTCOMES), with_outcome)
    transfer_rate = rate(totals.transferred, with_outcome)
    fallback_rate = rate(outcomes["fallback_message"], with_outcome)
    tool_latency = {"p50": tool.p50, "p95": tool.p95, "samples": tool.samples, "missing": 0}
    first_audio = {
        "p50": totals.audio_p50,
        "p95": totals.audio_p95,
        "samples": totals.audio_samples,
        "missing": totals.calls - totals.audio_samples,
    }
    cost_median: int | float | None = None
    if totals.cost_median is not None:
        value = float(totals.cost_median)
        cost_median = int(value) if value.is_integer() else value
    cost_samples = totals.cost_samples
    cost_missing = totals.calls - cost_samples
    field_accuracy, evaluation = await _latest_eval(session)

    missing = [
        name
        for name, value in (
            ("completion_rate", completion_rate),
            ("transfer_rate", transfer_rate),
            ("fallback_rate", fallback_rate),
            ("field_accuracy", field_accuracy),
        )
        if value is None
    ]
    if tool_latency["p50"] is None:
        missing.append("tool_latency_ms")
    if first_audio["p50"] is None:
        missing.append("first_audio_latency_ms")
    if cost_median is None:
        missing.append("cost_cents")

    return {
        "generated_at": now_utc.isoformat(),
        "config_hash": config_hash(settings),
        "outcomes": outcomes,
        "completion_rate": completion_rate,
        "transfer_rate": transfer_rate,
        "fallback_rate": fallback_rate,
        "field_accuracy": field_accuracy,
        "tool_latency_ms": tool_latency,
        "first_audio_latency_ms": first_audio,
        "cost_cents": {
            "median": cost_median,
            "samples": cost_samples,
            "missing": cost_missing,
            "source": "vapi_report" if cost_samples else "missing",
        },
        "samples": {
            "calls": totals.calls,
            "calls_with_outcome": with_outcome,
            "tool_invocations": tool.samples,
        },
        "eval": evaluation,
        "missing": missing,
    }


async def list_calls(session: AsyncSession, *, limit: int, offset: int) -> dict[str, Any]:
    total = await session.scalar(select(func.count()).select_from(Call)) or 0
    calls = (
        await session.scalars(
            select(Call)
            .order_by(Call.created_at.desc(), Call.vapi_call_id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return _page([_call_item(call) for call in calls], total=total, limit=limit, offset=offset)


async def list_callbacks(session: AsyncSession, *, limit: int, offset: int) -> dict[str, Any]:
    total = await session.scalar(select(func.count()).select_from(CallbackTask)) or 0
    tasks = (
        await session.scalars(
            select(CallbackTask)
            .order_by(CallbackTask.created_at.desc(), CallbackTask.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    items = [
        {
            "id": str(task.id),
            "call_id": str(task.call_id),
            "caller_name": mask_name(task.customer_name),
            "caller_phone": mask_phone(task.customer_phone),
            "reason": task.reason,
            "best_time": task.best_time,
            "status": task.status,
            "created_at": _iso(task.created_at),
            "completed_at": _iso(task.completed_at),
        }
        for task in tasks
    ]
    return _page(items, total=total, limit=limit, offset=offset)


async def list_alerts(session: AsyncSession, *, limit: int, offset: int) -> dict[str, Any]:
    total = await session.scalar(select(func.count()).select_from(Alert)) or 0
    alerts = (
        await session.scalars(
            select(Alert).order_by(Alert.created_at.desc(), Alert.id).limit(limit).offset(offset)
        )
    ).all()
    items = [
        {
            "id": str(alert.id),
            "call_id": str(alert.call_id) if alert.call_id else None,
            "type": alert.type,
            "severity": alert.severity,
            "status": alert.status,
            "dedup_key": alert.dedup_key,
            "message": alert.message,
            "created_at": _iso(alert.created_at),
        }
        for alert in alerts
    ]
    return _page(items, total=total, limit=limit, offset=offset)


def _call_item(call: Call) -> dict[str, Any]:
    summary = call.summary or {}
    fields = summary.get("fields") or {}
    return {
        "id": str(call.id),
        "vapi_call_id": call.vapi_call_id,
        "caller_phone": mask_phone(call.from_number),
        "caller_name": mask_name(fields.get("customer_name")),
        "outcome": call.outcome,
        "finalization_status": call.finalization_status,
        "started_at": _iso(call.started_at),
        "duration_sec": call.duration_sec,
        "transferred": call.transferred_to_human,
        "intent": summary.get("intent"),
        "flags": summary.get("flags") or [],
        "summary_fallback": summary.get("fallback"),
    }


async def _latest_eval(session: AsyncSession) -> tuple[float | None, dict[str, Any]]:
    run = await session.scalar(
        select(EvalRun)
        .where(EvalRun.status == "finished")
        .order_by(EvalRun.finished_at.desc(), EvalRun.id)
        .limit(1)
    )
    if run is None:
        return None, {"run_id": None, "status": None, "field_accuracy": None, "cases": 0, "passed": 0}
    metrics = run.metrics_json or {}
    field_accuracy = metrics.get("field_accuracy")
    cases = (
        await session.scalar(
            select(func.count()).select_from(EvalCaseResult).where(EvalCaseResult.eval_run_id == run.id)
        )
        or 0
    )
    passed = (
        await session.scalar(
            select(func.count())
            .select_from(EvalCaseResult)
            .where(EvalCaseResult.eval_run_id == run.id, EvalCaseResult.passed.is_(True))
        )
        or 0
    )
    return field_accuracy, {
        "run_id": str(run.id),
        "status": run.status,
        "field_accuracy": field_accuracy,
        "cases": cases,
        "passed": passed,
        "config_hash": run.config_hash,
        "finished_at": _iso(run.finished_at),
    }


def _page(items: list[dict[str, Any]], *, total: int, limit: int, offset: int) -> dict[str, Any]:
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None