import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from voice_booking.config import get_settings
from voice_booking.main import app, create_app


def test_health_returns_ok() -> None:
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_echoes_correlation_id() -> None:
    with TestClient(app) as client:
        response = client.get("/health", headers={"x-correlation-id": "probe-1"})

    assert response.headers["x-correlation-id"] == "probe-1"


def test_startup_builds_settings(monkeypatch) -> None:
    get_settings.cache_clear()
    monkeypatch.setenv("APP_PROFILE", "local")

    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200

    assert get_settings.cache_info().misses == 1
    get_settings.cache_clear()


def test_startup_fails_fast_without_acceptance_credentials(monkeypatch) -> None:
    get_settings.cache_clear()
    monkeypatch.setenv("APP_PROFILE", "acceptance")
    for name in ("VAPI_HMAC_SECRET", "VAPI_SERVER_CREDENTIAL_ID", "DASHBOARD_OPERATOR_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(ValidationError, match="VAPI_HMAC_SECRET"):
        with TestClient(create_app()):
            pass

    get_settings.cache_clear()