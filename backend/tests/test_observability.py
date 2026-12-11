"""Correlation ids and masking: log-safe identifiers only, never names or phone numbers."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from voice_booking.observability import (
    CorrelationIdMiddleware,
    current_correlation_id,
    mask_name,
    mask_phone,
)


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(CorrelationIdMiddleware)

    @app.get("/ping")
    def ping() -> dict[str, str | None]:
        return {"correlation_id": current_correlation_id()}

    return TestClient(app)


def test_generates_correlation_id_when_header_is_absent():
    response = _client().get("/ping")

    correlation_id = response.json()["correlation_id"]
    assert correlation_id
    assert response.headers["x-correlation-id"] == correlation_id


def test_preserves_incoming_correlation_id():
    response = _client().get("/ping", headers={"x-correlation-id": "probe-1"})

    assert response.json()["correlation_id"] == "probe-1"
    assert response.headers["x-correlation-id"] == "probe-1"


def test_correlation_id_is_cleared_after_the_request():
    _client().get("/ping")

    assert current_correlation_id() is None


def test_mask_phone_keeps_only_the_last_four_digits():
    assert mask_phone("+1 (202) 555-0143") == "***0143"
    assert mask_phone("+12025550100") == "***0100"


def test_mask_phone_degrades_safely_on_empty_input():
    assert mask_phone("") == "***"
    assert mask_phone(None) == "***"
    assert mask_phone("12") == "***"


def test_mask_name_keeps_the_first_letter_only():
    assert mask_name("Acceptance C001") == "A***"
    assert mask_name("  jane doe ") == "j***"


def test_mask_name_degrades_safely_on_empty_input():
    assert mask_name("") == "***"
    assert mask_name(None) == "***"