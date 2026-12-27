"""Publishing turns the local tool and prompt copies into Vapi writes and verifies them."""

import json
from typing import Any

import httpx
import pytest

from voice_booking.config import Settings
from voice_booking.vapi_publish import VapiPublisher, render_prompt, render_tools

ASSISTANT_ID = "assistant-1"


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_profile": "local",
        "app_public_base_url": "https://example.test",
        "vapi_assistant_id": ASSISTANT_ID,
        "vapi_server_credential_id": "cred-1",
        "vapi_deploy_api_key": "deploy-key",
        "tenant_name": "Riverside Heating & Air",
        "tenant_timezone": "America/New_York",
        "tenant_transfer_number": "+12025550150",
        "tenant_emergency_transfer_number": "+12025550160",
    }
    values.update(overrides)
    return Settings(**values)


def _handler(state: dict[str, Any], requests: list[dict[str, Any]], assistant: dict[str, Any]):
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        requests.append({"method": request.method, "path": path, "body": body})
        if path == "/tool" and request.method == "GET":
            return httpx.Response(
                200,
                json=[{"id": "tool-book", "function": {"name": "book_appointment"}}],
            )
        if path == "/tool" and request.method == "POST":
            return httpx.Response(200, json={"id": f"new-{body['function']['name']}"})
        if path.startswith("/tool/") and request.method == "PATCH":
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[-1]})
        if path == f"/assistant/{ASSISTANT_ID}" and request.method == "GET":
            return httpx.Response(200, json=state["assistant"])
        if path == f"/assistant/{ASSISTANT_ID}" and request.method == "PATCH":
            updated = dict(state["assistant"])
            updated.update(
                {
                    "server": body["server"],
                    "serverMessages": body["serverMessages"],
                    "maxDurationSeconds": body["maxDurationSeconds"],
                    "silenceTimeoutSeconds": body["silenceTimeoutSeconds"],
                    "model": {**updated["model"], **body["model"]},
                }
            )
            state["assistant"] = updated
            return httpx.Response(200, json=updated)
        return httpx.Response(404, json={"message": "not found"})

    return handle


def _assistant_state() -> dict[str, Any]:
    return {
        "id": ASSISTANT_ID,
        "name": "Voice Booking Assistant",
        "model": {
            "provider": "openai",
            "model": "gpt-x",
            "temperature": 0.4,
            "toolIds": [],
        },
        "server": {"url": "https://old.example/webhooks/vapi"},
        "serverMessages": [],
    }


def _client(state: dict[str, Any], requests: list[dict[str, Any]]) -> httpx.Client:
    assistant = _assistant_state()
    state["assistant"] = assistant
    return httpx.Client(transport=httpx.MockTransport(_handler(state, requests, assistant)))


def test_rendered_prompt_has_no_placeholders_and_carries_the_tenant_values():
    prompt = render_prompt(_settings())

    assert "Riverside Heating & Air" in prompt
    assert "Mon-Fri 09:00-17:00, Sat 09:00-15:00, Sun 09:00-17:00" in prompt
    assert "diagnostic (Diagnostic visit)" in prompt
    assert "Diagnostic visit $95" in prompt
    assert "America/New_York" in prompt
    assert "{{business_name}}" not in prompt
    assert "<IANA zone>" not in prompt
    assert "Runtime values are injected" not in prompt


def test_tools_are_rendered_and_the_transfer_needs_the_switch():
    settings = _settings()

    default = render_tools(settings, include_transfer=False)
    with_transfer = render_tools(settings, include_transfer=True)

    assert "transfer_to_human" not in default
    assert len(default) == 5
    assert len(with_transfer) == 6
    check = default["check_availability"]
    assert check["server"]["url"] == "https://example.test/tools/check-availability"
    assert check["server"]["credentialId"] == "cred-1"
    assert check["server"]["timeoutSeconds"] == 8
    assert "{{" not in json.dumps(check)
    destinations = with_transfer["transfer_to_human"]["destinations"]
    assert [entry["number"] for entry in destinations] == ["+12025550160", "+12025550150"]


def test_an_empty_emergency_number_falls_back_to_the_office_line():
    settings = _settings(tenant_emergency_transfer_number=None)

    tools = render_tools(settings, include_transfer=True)

    destinations = tools["transfer_to_human"]["destinations"]
    assert destinations[0]["number"] == "+12025550150"


def test_a_sip_uri_replaces_both_transfer_destinations():
    settings = _settings(tenant_transfer_sip_uri="sip:desk@sip.example.test")

    tools = render_tools(settings, include_transfer=True)

    destinations = tools["transfer_to_human"]["destinations"]
    assert [entry["type"] for entry in destinations] == ["sip", "sip"]
    assert [entry["sipUri"] for entry in destinations] == ["sip:desk@sip.example.test"] * 2
    assert all("number" not in entry for entry in destinations)
    assert "{{" not in json.dumps(tools["transfer_to_human"])


def test_publishing_creates_missing_tools_and_patches_the_assistant():
    state: dict[str, Any] = {}
    requests: list[dict[str, Any]] = []
    client = _client(state, requests)

    result = VapiPublisher(_settings(), client=client).publish()

    tool_calls = [entry for entry in requests if entry["path"].startswith("/tool")]
    assert len(tool_calls) == 6
    patched = [entry for entry in tool_calls if entry["method"] == "PATCH"]
    assert [entry["path"] for entry in patched] == ["/tool/tool-book"]
    created = {
        entry["body"]["function"]["name"]
        for entry in tool_calls
        if entry["method"] == "POST" and "function" in (entry["body"] or {})
    }
    assert created == {
        "cancel_appointment",
        "check_availability",
        "reschedule_appointment",
        "take_message",
    }

    assistant_patch = next(
        entry for entry in requests if entry["method"] == "PATCH" and entry["path"].startswith("/assistant/")
    )
    body = assistant_patch["body"]
    assert body["server"]["url"] == "https://example.test/webhooks/vapi"
    assert body["server"]["credentialId"] == "cred-1"
    assert body["server"]["timeoutSeconds"] == 20
    assert body["server"]["backoffPlan"]["maxRetries"] == 3
    assert body["server"]["backoffPlan"]["excludedStatusCodes"] == [400, 401, 403, 404]
    assert body["serverMessages"] == ["status-update", "end-of-call-report"]
    assert body["maxDurationSeconds"] == 600
    assert body["silenceTimeoutSeconds"] == 20
    assert len(body["model"]["toolIds"]) == 5
    assert body["model"]["provider"] == "openai"
    assert body["model"]["temperature"] == 0.4

    assert result["assistant"]["server_url"] == "https://example.test/webhooks/vapi"
    assert len(result["assistant"]["tool_ids"]) == 5


def test_a_cleared_server_message_fails_the_readback():
    state: dict[str, Any] = {"assistant": _assistant_state()}
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH" and request.url.path.startswith("/assistant/"):
            return httpx.Response(200, json={})
        response = _handler(state, requests, state["assistant"])(request)
        if request.method == "GET" and request.url.path.startswith("/assistant/"):
            payload = json.loads(response.content)
            payload["serverMessages"] = []
            return httpx.Response(200, json=payload)
        return response

    broken = httpx.Client(transport=httpx.MockTransport(handler))

    with pytest.raises(RuntimeError, match="serverMessages"):
        VapiPublisher(_settings(), client=broken).publish()
