"""Webhook route: authenticate, dedupe by payload hash, merge by call id, enqueue once."""

import asyncio
import json
import math
import time
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from voice_booking.bootstrap import bootstrap_tenant
from voice_booking.config import Settings, get_settings
from voice_booking.main import create_app
from voice_booking.models import Call, PostCallJob, Tenant, WebhookEvent
from voice_booking.observability import request_latency_samples
from voice_booking.security import SIGNATURE_HEADER, TIMESTAMP_HEADER, compute_signature

SECRET = "webhook-secret"
TENANT = {
    "app_profile": "local",
    "tenant_name": "hvac",
    "tenant_timezone": "America/New_York",
    "tenant_phone_number": "+12025550100",
    "tenant_transfer_number": "+12025550150",
    "tenant_booking_window_days": 14,
    "tenant_slot_minutes": 30,
    "vapi_phone_number_id": "pn-1",
    "google_calendar_id": "calendar@example.com",
}
CALL = {
    "id": "vapi-call-1",
    "customer": {"number": "+12025550101"},
    "phoneNumber": {"id": "pn-1", "number": "+12025550100"},
    "startedAt": "2026-03-10T18:00:00.000Z",
}
TRUNCATE = text(
    "TRUNCATE eval_case_result, eval_run, transfer_attempt, notification_delivery, post_call_job, "
    "webhook_event, alert, callback_task, tool_invocation, appointment, call, tenant CASCADE"
)


def _engine(url: str) -> AsyncEngine:
    return create_async_engine(url, poolclass=NullPool)


async def _execute(url: str, statement) -> None:
    engine = _engine(url)
    async with engine.begin() as connection:
        await connection.execute(statement)
    await engine.dispose()


async def _fetch(url: str, sql: str) -> list[dict[str, Any]]:
    engine = _engine(url)
    async with engine.connect() as connection:
        rows = (await connection.execute(text(sql))).mappings().all()
    await engine.dispose()
    return [dict(row) for row in rows]


def _rows(url: str, sql: str) -> list[dict[str, Any]]:
    return asyncio.run(_fetch(url, sql))


async def _count_rows(url: str, table) -> int:
    engine = _engine(url)
    async with engine.connect() as connection:
        count = await connection.scalar(select(func.count()).select_from(table))
    await engine.dispose()
    return count or 0


def _seed_tenant(url: str) -> None:
    settings = Settings(**TENANT)

    async def seed() -> None:
        engine = _engine(url)
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync_connection: bootstrap_tenant(sync_connection, settings)
            )
        await engine.dispose()

    asyncio.run(seed())


@pytest.fixture
def database(migrated_database: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", migrated_database)
    monkeypatch.setenv("APP_PROFILE", "local")
    monkeypatch.delenv("VAPI_HMAC_SECRET", raising=False)
    get_settings.cache_clear()
    asyncio.run(_execute(migrated_database, TRUNCATE))
    _seed_tenant(migrated_database)
    yield migrated_database
    asyncio.run(_execute(migrated_database, TRUNCATE))
    get_settings.cache_clear()


@pytest.fixture
def client(database: str):
    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def signed_client(database: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_PROFILE", "acceptance")
    monkeypatch.setenv("VAPI_HMAC_SECRET", SECRET)
    monkeypatch.setenv("VAPI_SERVER_CREDENTIAL_ID", "credential")
    monkeypatch.setenv("DASHBOARD_OPERATOR_TOKEN", "operator")
    get_settings.cache_clear()
    with TestClient(create_app()) as test_client:
        yield test_client


def _status(status: str, **call_overrides: Any) -> dict[str, Any]:
    return {
        "message": {
            "type": "status-update",
            "status": status,
            "timestamp": 1_773_165_600_000,
            "call": {**CALL, **call_overrides},
        }
    }


def _report(**overrides: Any) -> dict[str, Any]:
    message = {
        "type": "end-of-call-report",
        "endedReason": "assistant-ended-call",
        "durationSeconds": 95,
        "cost": 0.12,
        "costBreakdown": {"llm": 0.04, "voice": 0.08},
        "call": {**CALL, "endedAt": "2026-03-10T18:01:35.000Z"},
        "artifact": {"transcript": "caller: hello", "transfers": []},
    }
    message.update(overrides)
    return {"message": message}


def _post(client: TestClient, payload: dict[str, Any], headers: dict[str, str] | None = None):
    body = json.dumps(payload).encode()
    return client.post(
        "/webhooks/vapi",
        content=body,
        headers={"content-type": "application/json", **(headers or {})},
    )


def _signed_headers(body: bytes, timestamp_ms: int | None = None) -> dict[str, str]:
    timestamp = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
    return {
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: compute_signature(SECRET, timestamp, body),
    }


def _post_signed(client: TestClient, payload: dict[str, Any], timestamp_ms: int | None = None):
    body = json.dumps(payload).encode()
    return client.post(
        "/webhooks/vapi",
        content=body,
        headers={"content-type": "application/json", **_signed_headers(body, timestamp_ms)},
    )


COUNTED_TABLES = {
    "call": Call.__table__,
    "post_call_job": PostCallJob.__table__,
    "webhook_event": WebhookEvent.__table__,
}


def _count(database: str, table: str) -> int:
    return asyncio.run(_count_rows(database, COUNTED_TABLES[table]))


def test_unknown_event_is_acknowledged_without_side_effects(client: TestClient, database: str):
    response = _post(client, {"message": {"type": "speech-update"}})

    assert response.status_code == 200
    assert _count(database, "webhook_event") == 0
    assert _count(database, "call") == 0


def test_malformed_json_returns_400(client: TestClient):
    response = client.post(
        "/webhooks/vapi", content=b"{not json", headers={"content-type": "application/json"}
    )

    assert response.status_code == 400


def test_status_update_creates_the_call_for_the_resolved_tenant(
    client: TestClient, database: str
):
    response = _post(client, _status("in-progress"))

    assert response.status_code == 200
    calls = _rows(
        database,
        "select vapi_call_id, tenant_id, finalization_status, transferred_to_human, "
        "outcome from call",
    )
    assert len(calls) == 1
    assert calls[0]["vapi_call_id"] == "vapi-call-1"
    assert calls[0]["finalization_status"] == "open"
    assert calls[0]["transferred_to_human"] is False
    assert calls[0]["outcome"] is None
    tenants = _rows(database, "select id from tenant")
    assert calls[0]["tenant_id"] == tenants[0]["id"]


def test_duplicate_delivery_is_recorded_once(client: TestClient, database: str):
    payload = _status("in-progress")

    assert _post(client, payload).status_code == 200
    assert _post(client, payload).status_code == 200

    assert _count(database, "webhook_event") == 1
    assert _count(database, "call") == 1


def test_end_report_finalises_the_call_and_enqueues_one_job_set(client: TestClient, database: str):
    assert _post(client, _report()).status_code == 200
    assert _post(client, _report(durationSeconds=96)).status_code == 200

    calls = _rows(database, "select finalization_status, outcome, cost_cents, recording_url from call")
    assert len(calls) == 1
    assert calls[0]["finalization_status"] == "final"
    assert calls[0]["outcome"] == "closed"
    assert calls[0]["cost_cents"] == 12
    jobs = _rows(
        database,
        "select job_type, count(*) as count from post_call_job "
        "group by job_type order by job_type",
    )
    assert jobs == [{"job_type": "hubspot_note", "count": 1}, {"job_type": "summary", "count": 1}]


def test_end_report_records_the_call_start_time(client: TestClient, database: str):
    """SIP calls may never send a status-update, so the report is the only start time."""
    assert _post(client, _report()).status_code == 200

    calls = _rows(database, "select started_at from call")
    assert calls[0]["started_at"] is not None


def test_end_report_derives_start_time_when_vapi_omits_it(client: TestClient, database: str):
    payload = _report(
        call={**CALL, "startedAt": None, "endedAt": "2026-03-10T18:01:35.000Z"},
        durationSeconds=95,
    )

    assert _post(client, payload).status_code == 200

    calls = _rows(database, "select started_at, ended_at, duration_sec from call")
    assert calls[0]["started_at"] == calls[0]["ended_at"] - timedelta(seconds=95)


def test_end_report_uses_the_report_time_when_both_timestamps_are_missing(
    client: TestClient, database: str
):
    payload = _report(
        call={**CALL, "startedAt": None, "endedAt": None},
        durationSeconds=95,
        timestamp=1797521578663,
    )

    assert _post(client, payload).status_code == 200

    calls = _rows(database, "select started_at, ended_at, duration_sec from call")
    assert calls[0]["ended_at"] is not None
    assert calls[0]["started_at"] == calls[0]["ended_at"] - timedelta(seconds=95)


def test_a_large_end_report_is_accepted(client: TestClient, database: str):
    """A real report carries the transcript and artifact, far larger than a tool request."""
    transcript = "caller: hello\n" * 8000

    response = _post(client, _report(artifact={"transcript": transcript, "transfers": []}))

    assert response.status_code == 200
    calls = _rows(database, "select finalization_status from call")
    assert calls[0]["finalization_status"] == "final"
    assert _count(database, "post_call_job") == 2


@pytest.mark.parametrize("order", ["ended_first", "report_first"])
def test_ended_status_and_report_merge_in_either_order(client: TestClient, database: str, order: str):
    if order == "ended_first":
        ended = _status(
            "ended", endedAt="2026-03-10T18:01:35.000Z", endedReason="customer-ended-call"
        )
        assert _post(client, ended).status_code == 200
        assert _post(client, _report()).status_code == 200
    else:
        assert _post(client, _report()).status_code == 200
        assert _post(client, _status("ended", endedAt="2026-03-10T18:01:35.000Z")).status_code == 200

    assert _count(database, "call") == 1
    assert _count(database, "post_call_job") == 2
    assert _rows(database, "select finalization_status from call")[0]["finalization_status"] == "final"


def test_forwarding_without_transfer_evidence_stays_unconfirmed(client: TestClient, database: str):
    assert _post(client, _status("forwarding")).status_code == 200
    assert _post(client, _report()).status_code == 200

    transfers = _rows(database, "select status from transfer_attempt")
    assert transfers == [{"status": "unconfirmed"}]
    call = _rows(database, "select transferred_to_human, outcome from call")[0]
    assert call["transferred_to_human"] is False
    assert call["outcome"] == "closed"


def test_connected_transfer_evidence_marks_the_call_transferred(client: TestClient, database: str):
    assert _post(client, _status("forwarding")).status_code == 200
    assert (
        _post(
            client,
            _report(
                artifact={
                    "transfers": [
                        {
                            "destination": "+12025550150",
                            "status": "connected",
                            "callId": "provider-1",
                        }
                    ]
                }
            ),
        ).status_code
        == 200
    )

    transfers = _rows(database, "select status, destination, provider_ref from transfer_attempt")
    assert transfers[0]["status"] == "connected"
    assert transfers[0]["provider_ref"] == "provider-1"
    call = _rows(database, "select transferred_to_human, outcome from call")[0]
    assert call["transferred_to_human"] is True
    assert call["outcome"] == "transferred"


def test_wrong_signature_is_rejected_before_side_effects(signed_client: TestClient, database: str):
    body = json.dumps(_status("in-progress")).encode()
    response = signed_client.post(
        "/webhooks/vapi",
        content=body,
        headers={
            "content-type": "application/json",
            TIMESTAMP_HEADER: str(int(time.time() * 1000)),
            SIGNATURE_HEADER: "0" * 64,
        },
    )

    assert response.status_code == 401
    assert _count(database, "webhook_event") == 0
    assert _count(database, "call") == 0


def test_stale_timestamp_is_rejected(signed_client: TestClient, database: str):
    stale_ms = int(time.time() * 1000) - 301_000
    response = _post_signed(signed_client, _status("in-progress"), timestamp_ms=stale_ms)

    assert response.status_code == 401
    assert _count(database, "call") == 0


def test_valid_signature_is_accepted(signed_client: TestClient, database: str):
    response = _post_signed(signed_client, _status("in-progress"))

    assert response.status_code == 200
    assert _count(database, "call") == 1


def test_local_profile_can_opt_into_signature_verification(
    database: str, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("APP_PROFILE", "local")
    monkeypatch.setenv("VAPI_VERIFY_SIGNATURE", "true")
    monkeypatch.setenv("VAPI_HMAC_SECRET", SECRET)
    get_settings.cache_clear()

    with TestClient(create_app()) as local_client:
        assert _post(local_client, _status("in-progress")).status_code == 401
        assert _count(database, "call") == 0
        assert _post_signed(local_client, _status("in-progress")).status_code == 200
        assert _count(database, "call") == 1


def test_verification_without_a_secret_fails_closed(
    database: str, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("APP_PROFILE", "local")
    monkeypatch.setenv("VAPI_VERIFY_SIGNATURE", "true")
    monkeypatch.delenv("VAPI_HMAC_SECRET", raising=False)
    get_settings.cache_clear()
    body = json.dumps(_status("in-progress")).encode()

    with TestClient(create_app()) as local_client:
        response = local_client.post(
            "/webhooks/vapi",
            content=body,
            headers={
                "content-type": "application/json",
                TIMESTAMP_HEADER: str(int(time.time() * 1000)),
                SIGNATURE_HEADER: compute_signature("", "", body),
            },
        )

    assert response.status_code == 401
    assert _count(database, "call") == 0


def test_an_oversized_body_is_rejected(client: TestClient, database: str):
    body = b"x" * (2 * 1024 * 1024 + 1)

    response = client.post(
        "/webhooks/vapi", content=body, headers={"content-type": "application/json"}
    )

    assert response.status_code == 413
    assert _count(database, "webhook_event") == 0


def test_webhook_p95_stays_inside_the_budget(client: TestClient, database: str):
    durations = []
    for index in range(20):
        payload = _status("in-progress")
        payload["message"]["timestamp"] = 1_773_165_600_000 + index
        body = json.dumps(payload).encode()
        started = time.perf_counter()
        response = client.post(
            "/webhooks/vapi", content=body, headers={"content-type": "application/json"}
        )
        durations.append((time.perf_counter() - started) * 1000)
        assert response.status_code == 200

    samples = sorted(request_latency_samples() or durations)
    p95 = samples[math.ceil(0.95 * len(samples)) - 1]
    assert p95 <= 300


async def _seed_foreign_call(url: str) -> None:
    engine = _engine(url)
    async with engine.begin() as connection:
        tenant_id = await connection.scalar(
            insert(Tenant.__table__)
            .values(
                slug="other",
                display_name="Other HVAC",
                timezone="America/New_York",
                business_hours={"closures": []},
                services=[{"code": "diagnostic", "label": "Diagnostic visit", "minutes": 30}],
                transfer_number="+12025550160",
                calendar_id="calendar-2",
                phone_number_e164="+12025550190",
                vapi_phone_number_id="pn-other",
                booking_window_days=14,
                slot_minutes=30,
                booking_buffer_minutes=0,
            )
            .returning(Tenant.id)
        )
        await connection.execute(
            insert(Call.__table__).values(
                tenant_id=tenant_id,
                vapi_call_id="vapi-call-1",
                from_number="+12025550101",
                to_number="+12025550190",
                finalization_status="open",
                transferred_to_human=False,
            )
        )
    await engine.dispose()


def test_a_call_owned_by_another_tenant_is_recorded_as_failed(client: TestClient, database: str):
    asyncio.run(_seed_foreign_call(database))

    response = _post(client, _report())

    assert response.status_code == 200
    events = _rows(database, "select status, error_code from webhook_event")
    assert events == [{"status": "failed", "error_code": "tenant_mismatch"}]
    assert _count(database, "call") == 1
    assert _count(database, "post_call_job") == 0
    assert _rows(database, "select finalization_status from call") == [
        {"finalization_status": "open"}
    ]