"""Dependency smoke gate: every external client must import and construct on this interpreter.

None of these touch the network; they prove the SDKs are loadable under the pinned Python
version and that the keyword arguments the service relies on still exist.
"""

import inspect
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_openai_supports_structured_output_kwargs():
    import openai

    client = openai.OpenAI(api_key="sk-smoke", base_url="http://127.0.0.1:9/v1")
    params = inspect.signature(client.chat.completions.create).parameters
    assert "response_format" in params
    assert "temperature" in params


def test_google_auth_calendar_client_loads():
    from google.auth.credentials import AnonymousCredentials
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    assert AnonymousCredentials().token is None
    assert Request is not None
    assert service_account.Credentials is not None


def test_pydantic_forbids_extra_keys():
    from pydantic import BaseModel, ConfigDict

    class Summary(BaseModel):
        model_config = ConfigDict(extra="forbid")
        intent: str

    assert Summary.model_json_schema()["additionalProperties"] is False


def test_zoneinfo_resolves_with_tzdata():
    # Windows hosts carry no system tz database; tzdata is what makes ZoneInfo work
    # inside python:*-slim images and on this host.
    assert str(ZoneInfo("America/New_York")) == "America/New_York"


def test_eval_calls_yaml_loads():
    import yaml

    with (REPO_ROOT / "evals" / "calls.yaml").open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    assert isinstance(data, dict)
    assert data["repetitions"] == 3


def test_sqlalchemy_asyncpg_dialect_loads():
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine("postgresql+asyncpg://u:p@127.0.0.1:5432/db")
    assert engine.dialect.driver == "asyncpg"


def test_app_imports_and_exposes_health():
    from voice_booking.main import app

    assert "/health" in {getattr(route, "path", "") for route in app.routes}