"""A deployment that starts without the HMAC key or the operator token would trust forged
traffic, so the acceptance profile must refuse to construct.
"""

import pytest
from pydantic import ValidationError

from voice_booking.config import Settings, get_settings


@pytest.fixture(autouse=True)
def _clean_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_local_profile_starts_without_credentials():
    settings = Settings()

    assert settings.app_profile == "local"
    assert settings.vapi_hmac_secret is None


def test_local_profile_skips_signature_verification():
    assert Settings(app_profile="local").verify_vapi_signature is False


def test_acceptance_profile_requires_credentials():
    with pytest.raises(ValidationError):
        Settings(app_profile="acceptance")


def test_acceptance_profile_names_only_the_missing_credentials():
    with pytest.raises(ValidationError) as error:
        Settings(app_profile="acceptance", database_url="", vapi_hmac_secret="hmac")

    message = str(error.value)
    assert "DATABASE_URL" in message
    assert "VAPI_SERVER_CREDENTIAL_ID" in message
    assert "DASHBOARD_OPERATOR_TOKEN" in message
    assert "VAPI_HMAC_SECRET" not in message


def test_acceptance_profile_accepts_complete_credentials():
    settings = Settings(
        app_profile="acceptance",
        database_url="postgresql+asyncpg://u:p@localhost/db",
        vapi_hmac_secret="hmac",
        vapi_server_credential_id="credential",
        dashboard_operator_token="operator",
    )

    assert settings.verify_vapi_signature is True


def test_local_profile_can_force_signature_verification():
    settings = Settings(app_profile="local", vapi_verify_signature=True)

    assert settings.verify_vapi_signature is True


def test_non_local_profile_cannot_switch_verification_off():
    with pytest.raises(ValidationError):
        Settings(
            app_profile="acceptance",
            vapi_hmac_secret="hmac",
            vapi_server_credential_id="credential",
            dashboard_operator_token="operator",
            vapi_verify_signature=False,
        )


def test_unknown_profile_is_rejected():
    with pytest.raises(ValidationError):
        Settings(app_profile="staging")


def test_runtime_gates_have_no_built_in_values():
    settings = Settings()

    # Hard-coding them here would let a deployment pass gates it never configured.
    assert settings.tenant_booking_window_days is None
    assert settings.tenant_slot_minutes is None
    assert settings.tool_latency_budget_ms is None
    assert settings.voice_latency_p50_budget_ms is None
    assert settings.voice_latency_p95_budget_ms is None


def test_calendar_limits_follow_contract_defaults():
    settings = Settings()

    assert settings.calendar_total_timeout_ms == 3000
    assert settings.calendar_max_attempts == 3


def test_blank_thinking_flag_keeps_the_provider_default():
    assert Settings(summary_enable_thinking="").summary_enable_thinking is None
    assert Settings(summary_thinking_budget="").summary_thinking_budget is None


def test_calendar_budget_must_fit_inside_the_tool_deadline():
    with pytest.raises(ValidationError):
        Settings(calendar_total_timeout_ms=7500)


def test_settings_are_read_from_process_environment(monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "acceptance")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db")
    monkeypatch.setenv("VAPI_HMAC_SECRET", "from-env")
    monkeypatch.setenv("VAPI_SERVER_CREDENTIAL_ID", "from-env")
    monkeypatch.setenv("DASHBOARD_OPERATOR_TOKEN", "from-env")
    monkeypatch.setenv("TENANT_TIMEZONE", "America/Chicago")

    settings = get_settings()

    assert settings.app_profile == "acceptance"
    assert settings.tenant_timezone == "America/Chicago"
    assert settings.vapi_hmac_secret == "from-env"