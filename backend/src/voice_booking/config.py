"""Runtime configuration. Only defaults that are safe for every deployment live here;
everything else is mandatory from the environment, so a wrong profile fails at startup rather
than at the first webhook.
"""

from functools import lru_cache
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Profile = Literal["local", "acceptance"]

# Unsigned webhooks would be trusted, the read-only dashboard open to anyone with the URL and a
# missing database would only surface as 503s, so these are optional only for the local profile.
REQUIRED_OUTSIDE_LOCAL = (
    "database_url",
    "vapi_hmac_secret",
    "vapi_server_credential_id",
    "dashboard_operator_token",
)

# Vapi waits 8 s for a Function tool. The route stops 0.5 s earlier so a failed call still has
# time to serialise a result envelope; calendar operations must fit inside the same deadline.
TOOL_DEADLINE_MS = 7500


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    app_profile: Profile = "local"
    app_port: int = 8000
    app_public_base_url: str = ""
    database_url: str = ""

    vapi_api_key: str | None = None
    vapi_deploy_api_key: str | None = None
    vapi_assistant_id: str | None = None
    vapi_phone_number_id: str | None = None
    vapi_server_credential_id: str | None = None
    vapi_hmac_secret: str | None = None
    # None means the profile decides, so a local stack can still exercise signed deliveries.
    vapi_verify_signature: bool | None = None

    google_service_account_file: str | None = None
    google_calendar_id: str | None = None
    calendar_total_timeout_ms: int = 3000
    calendar_max_attempts: int = 3

    tenant_name: str = "hvac"
    tenant_timezone: str = "America/New_York"
    tenant_phone_number: str | None = None
    tenant_transfer_number: str | None = None
    tenant_emergency_transfer_number: str | None = None
    # SIP destination used instead of phone numbers when no outbound-capable PSTN number exists.
    tenant_transfer_sip_uri: str | None = None
    tenant_booking_window_days: int | None = None
    tenant_slot_minutes: int | None = None

    llm_api_key: str | None = None
    # Empty means the official endpoint; set it for an OpenAI-compatible provider.
    llm_base_url: str = ""
    summary_model: str | None = None
    # Compatible providers usually implement json_object but not OpenAI's strict json_schema;
    # json_object relies on the local schema check instead.
    summary_json_mode: Literal["json_schema", "json_object"] = "json_schema"
    # Hybrid Qwen models think by default; None leaves the provider default untouched.
    summary_enable_thinking: bool | None = None
    # A small budget keeps the accuracy of thinking without the long tail (measured 8/8 at 3.1 s).
    summary_thinking_budget: int | None = None
    hubspot_token: str | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_from_number: str | None = None

    dashboard_operator_token: str | None = None

    voice_latency_p50_budget_ms: int | None = None
    voice_latency_p95_budget_ms: int | None = None
    tool_latency_budget_ms: int | None = None

    eval_clock_utc: str | None = None
    eval_repetitions: int = 3
    eval_output_dir: str = "evals/output"

    @property
    def verify_vapi_signature(self) -> bool:
        if self.vapi_verify_signature is not None:
            return self.vapi_verify_signature
        return self.app_profile != "local"

    @field_validator("summary_enable_thinking", "summary_thinking_budget", mode="before")
    @classmethod
    def _blank_provider_flag_means_default(cls, value: object) -> object:
        return None if value == "" else value

    @model_validator(mode="after")
    def _calendar_budget_fits_the_tool_deadline(self) -> Settings:
        if self.calendar_total_timeout_ms >= TOOL_DEADLINE_MS:
            raise ValueError(
                f"CALENDAR_TOTAL_TIMEOUT_MS={self.calendar_total_timeout_ms} must stay below "
                f"the tool deadline ({TOOL_DEADLINE_MS} ms); a calendar retry that outlives the "
                "tool response can never be used"
            )
        return self

    @model_validator(mode="after")
    def _require_credentials_outside_local(self) -> Settings:
        if self.app_profile == "local":
            return self
        if self.vapi_verify_signature is False:
            raise ValueError(
                f"APP_PROFILE={self.app_profile} cannot set VAPI_VERIFY_SIGNATURE=false; "
                "unsigned webhooks are only accepted locally"
            )
        missing = [name.upper() for name in REQUIRED_OUTSIDE_LOCAL if not getattr(self, name)]
        if missing:
            raise ValueError(
                f"APP_PROFILE={self.app_profile} requires {', '.join(missing)}; "
                "set them in the environment (see deploy/.env.example)"
            )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()