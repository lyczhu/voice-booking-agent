"""The dashboard is read-only and masked; the operator token is the only way in."""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from voice_booking.config import get_settings
from voice_booking.main import create_app
from voice_booking.models import (
    Alert,
    Call,
    CallbackTask,
    EvalCaseResult,
    EvalRun,
    Tenant,
    ToolInvocation,
)

TOKEN = "operator-token"
HEADERS = {"authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 3, 9, 15, 0, tzinfo=UTC)
OUTCOMES = ("booked", "rescheduled", "message_taken", "transferred", "closed", "fallback_message")


def _app(monkeypatch: pytest.MonkeyPatch, token: str | None = TOKEN) -> TestClient:
    if token is None:
        monkeypatch.delenv("DASHBOARD_OPERATOR_TOKEN", raising=False)
    else:
        monkeypatch.setenv("DASHBOARD_OPERATOR_TOKEN", token)
    get_settings.cache_clear()
    return TestClient(create_app())


@pytest.fixture
def client(seeded_database: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    with _app(monkeypatch) as test_client:
        yield test_client


def _seed_calls(run_sql) -> None:
    tenant_id = run_sql(select(Tenant.id))[0]["id"]
    rows = [
        {
            "tenant_id": tenant_id,
            "vapi_call_id": "vapi-1",
            "from_number": "+12025550101",
            "to_number": "+12025550100",
            "outcome": "booked",
            "finalization_status": "final",
            "transferred_to_human": False,
            "cost_cents": 90,
            "cost_source": "vapi_report",
            "first_audio_latency_ms": 1200,
            "latency_source": "vapi_report",
            "transcript": [{"role": "user", "message": "My boiler leaks"}],
            "summary": {"intent": "new_appointment", "fields": {"customer_name": "Acceptance C001"}},
        },
        {
            "tenant_id": tenant_id,
            "vapi_call_id": "vapi-2",
            "from_number": "+12025550102",
            "to_number": "+12025550100",
            "outcome": "fallback_message",
            "finalization_status": "final",
            "transferred_to_human": True,
            "cost_cents": 150,
            "cost_source": "vapi_report",
            "first_audio_latency_ms": None,
            "latency_source": None,
            "transcript": None,
            "summary": None,
        },
        {
            "tenant_id": tenant_id,
            "vapi_call_id": "vapi-3",
            "from_number": "+12025550103",
            "to_number": "+12025550100",
            "outcome": "closed",
            "finalization_status": "final",
            "transferred_to_human": False,
            "cost_cents": None,
            "cost_source": None,
            "first_audio_latency_ms": 800,
            "latency_source": "vapi_report",
            "transcript": None,
            "summary": None,
        },
    ]
    for index, row in enumerate(rows):
        run_sql(insert(Call.__table__).values(**row))
        run_sql(
            insert(ToolInvocation.__table__).values(
                tenant_id=tenant_id,
                call_id=select(Call.id)
                .where(Call.vapi_call_id == row["vapi_call_id"])
                .scalar_subquery(),
                tool_call_id=f"call-{index}",
                tool_name="check_availability",
                request={},
                response={},
                ok=True,
                latency_ms=[100, 200, 400][index],
            )
        )
    run_sql(
        insert(Call.__table__).values(
            tenant_id=tenant_id,
            vapi_call_id="vapi-4",
            from_number="+12025550104",
            to_number="+12025550100",
            outcome=None,
            finalization_status="open",
            transferred_to_human=False,
            first_audio_latency_ms=900,
            latency_source="vapi_report",
            transcript=None,
            summary=None,
        )
    )


def test_every_dashboard_endpoint_needs_the_operator_token(client: TestClient):
    for path in ("/api/dashboard/summary", "/api/dashboard/calls", "/api/dashboard/callbacks"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"authorization": "Bearer wrong"}).status_code == 401
        assert client.get(path, headers=HEADERS).status_code == 200
    assert client.get("/api/dashboard/alerts").status_code == 401


def test_an_unconfigured_dashboard_serves_nothing(seeded_database: str, monkeypatch):
    with _app(monkeypatch, token=None) as test_client:
        response = test_client.get("/api/dashboard/summary", headers=HEADERS)

    assert response.status_code == 503


def test_summary_reports_outcomes_rates_and_samples(client, run_sql):
    _seed_calls(run_sql)

    body = client.get("/api/dashboard/summary", headers=HEADERS).json()

    assert set(body["outcomes"]) == set(OUTCOMES)
    assert body["outcomes"]["booked"] == 1
    assert body["outcomes"]["fallback_message"] == 1
    assert body["completion_rate"] == pytest.approx(1 / 3)
    assert body["transfer_rate"] == pytest.approx(1 / 3)
    assert body["fallback_rate"] == pytest.approx(1 / 3)
    assert body["samples"]["calls"] == 4
    assert body["samples"]["calls_with_outcome"] == 3
    assert body["tool_latency_ms"] == {"p50": 200, "p95": 400, "samples": 3, "missing": 0}
    assert body["first_audio_latency_ms"] == {"p50": 900, "p95": 1200, "samples": 3, "missing": 1}
    assert body["cost_cents"]["median"] == 120
    assert body["cost_cents"]["samples"] == 2
    assert body["cost_cents"]["missing"] == 2
    assert len(body["config_hash"]) == 64
    assert body["generated_at"]
    assert body["field_accuracy"] is None
    assert "field_accuracy" in body["missing"]


def test_an_empty_dashboard_marks_every_metric_missing(client):
    body = client.get("/api/dashboard/summary", headers=HEADERS).json()

    assert body["outcomes"]["booked"] == 0
    assert body["completion_rate"] is None
    assert body["tool_latency_ms"]["p50"] is None
    assert body["cost_cents"]["median"] is None
    assert {"completion_rate", "tool_latency_ms", "first_audio_latency_ms", "cost_cents"} <= set(
        body["missing"]
    )


def test_field_accuracy_comes_from_the_latest_finished_eval_run(client, run_sql):
    run_sql(
        insert(EvalRun.__table__).values(
            status="finished",
            started_at=NOW,
            finished_at=NOW,
            config={},
            config_hash="a" * 64,
            metrics_json={"field_accuracy": 0.87},
        )
    )
    run_id = run_sql(select(EvalRun.id))[0]["id"]
    run_sql(
        insert(EvalCaseResult.__table__).values(
            eval_run_id=run_id,
            case_id="c001",
            repetition=1,
            critical=True,
            passed=True,
            outcome="booked",
            metrics={},
            details={},
        )
    )
    run_sql(select(EvalRun.id))

    body = client.get("/api/dashboard/summary", headers=HEADERS).json()

    assert body["field_accuracy"] == pytest.approx(0.87)
    assert "field_accuracy" not in body["missing"]
    assert body["eval"]["cases"] == 1
    assert body["eval"]["passed"] == 1


def test_calls_are_paginated_and_never_leak_transcript_or_recording(client, run_sql):
    _seed_calls(run_sql)

    page = client.get("/api/dashboard/calls?limit=2", headers=HEADERS).json()
    body = client.get("/api/dashboard/calls?limit=4", headers=HEADERS).json()

    assert page["total"] == 4
    assert len(page["items"]) == 2
    assert body["total"] == 4
    item = next(entry for entry in body["items"] if entry["vapi_call_id"] == "vapi-1")
    assert item["caller_phone"] == "***0101"
    assert item["caller_name"] == "A***"
    assert item["intent"] == "new_appointment"
    text = str(body)
    assert "+12025550101" not in text
    assert "transcript" not in text
    assert "recording" not in text
    assert "My boiler leaks" not in text


def test_callbacks_and_alerts_are_masked_and_carry_their_dedup_key(client, run_sql):
    tenant_id = run_sql(select(Tenant.id))[0]["id"]
    call_id = run_sql(
        insert(Call.__table__)
        .values(
            tenant_id=tenant_id,
            vapi_call_id="vapi-1",
            from_number="+12025550101",
            to_number="+12025550100",
            finalization_status="final",
            transferred_to_human=False,
            transcript=None,
        )
        .returning(Call.id)
    )[0]["id"]
    run_sql(
        insert(CallbackTask.__table__).values(
            tenant_id=tenant_id,
            call_id=call_id,
            customer_name="Acceptance C009",
            customer_phone="+12025550109",
            reason="after_hours",
            best_time="tomorrow morning",
            idempotency_key="cb-1",
        )
    )
    run_sql(
        insert(Alert.__table__).values(
            tenant_id=tenant_id,
            call_id=call_id,
            type="calendar_failure",
            severity="critical",
            message="Calendar move failed",
            dedup_key="alert-1",
        )
    )

    callbacks = client.get("/api/dashboard/callbacks", headers=HEADERS).json()
    alerts = client.get("/api/dashboard/alerts", headers=HEADERS).json()

    callback = callbacks["items"][0]
    assert callback["caller_name"] == "A***"
    assert callback["caller_phone"] == "***0109"
    assert callback["best_time"] == "tomorrow morning"
    assert "+12025550109" not in str(callbacks)
    alert = alerts["items"][0]
    assert alert["dedup_key"] == "alert-1"
    assert alert["type"] == "calendar_failure"
    assert "payload" not in alert


def _walk(routes) -> list:
    found = []
    for route in routes:
        found.append(route)
        found.extend(_walk(getattr(route, "routes", []) or []))
        # Included routers stay wrapped until they are first matched.
        inner = getattr(route, "original_router", None)
        if inner is not None:
            found.extend(_walk(inner.routes))
    return found


def test_the_dashboard_exposes_no_write_route(client: TestClient):
    dashboard_paths = {
        route.path: route.methods
        for route in _walk(client.app.routes)
        if getattr(route, "path", "") == "/dashboard"
        or getattr(route, "path", "").startswith("/api/dashboard")
    }

    assert set(dashboard_paths) >= {
        "/dashboard",
        "/api/dashboard/summary",
        "/api/dashboard/calls",
        "/api/dashboard/callbacks",
        "/api/dashboard/alerts",
    }
    for methods in dashboard_paths.values():
        assert methods <= {"GET", "HEAD"}


def test_the_static_page_is_served_by_the_service(client: TestClient):
    page = client.get("/dashboard")
    script = client.get("/static/dashboard.js")

    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "尚无有效评测" in page.text
    assert "/static/dashboard.js" in page.text
    assert TOKEN not in page.text
    assert script.status_code == 200
    assert "fetch(" in script.text