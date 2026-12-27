"""Publish the Function tools and the assistant to Vapi from the repository copies.

Tools are created or updated by name, the system prompt is rendered from ``prompts/`` and the
assistant is patched with the ids plus the server settings the contract fixes. The deploy-only key
is required; the runtime key is never used for writes.

The assistant must already exist: creating one needs a voice selection that belongs to the
console. ``transfer_to_human`` is skipped unless ``--with-transfer`` is passed, because the demo
deployment keeps the warm transfer off until an outbound-capable number is available.
"""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from voice_booking.bootstrap import (
    DEFAULT_BUSINESS_HOURS,
    DEFAULT_PRICE_LIST,
    DEFAULT_SERVICES,
)
from voice_booking.config import Settings

API_ROOT = "https://api.vapi.ai"
PROMPTS_DIR = Path(__file__).resolve().parents[3] / "prompts"
TOOLS_DIR = PROMPTS_DIR / "tools"
PROMPT_FILE = PROMPTS_DIR / "receptionist.system.md"

TRANSFER_TOOL = "transfer_to_human"
EMERGENCY_NUMBER_PLACEHOLDER = "{{TENANT_EMERGENCY_TRANSFER_NUMBER}}"
PLACEHOLDERS = (
    "{{APP_PUBLIC_BASE_URL}}",
    "{{VAPI_SERVER_CREDENTIAL_ID}}",
    "{{TENANT_TRANSFER_NUMBER}}",
    EMERGENCY_NUMBER_PLACEHOLDER,
    "{{TENANT_TRANSFER_SIP_URI}}",
)

SERVER_MESSAGES = ("status-update", "end-of-call-report")
BACKOFF_PLAN = {
    "type": "exponential",
    "maxRetries": 3,
    "baseDelaySeconds": 1,
    "excludedStatusCodes": [400, 401, 403, 404],
}
SERVER_TIMEOUT_SECONDS = 20
SILENCE_TIMEOUT_SECONDS = 20
MAX_DURATION_SECONDS = 600
LIST_LIMIT = 200

WEEKDAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WEEKDAY_KEYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def load_settings(env_file: str | None) -> Settings:
    if env_file:
        for name, value in _read_env(Path(env_file)).items():
            os.environ.setdefault(name, value)
    return Settings()


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, value = stripped.split("=", 1)
        values[name.strip()] = value.strip().strip('"').strip("'")
    return values


def render_prompt(settings: Settings) -> str:
    prompt = _strip_notes(PROMPT_FILE.read_text(encoding="utf-8"))
    replacements = {
        "{{business_name}}": settings.tenant_name,
        "{{services}}": _services_text(),
        "{{business_hours}}": _hours_text(DEFAULT_BUSINESS_HOURS),
        "{{timezone}}": settings.tenant_timezone,
        "{{price_list}}": _price_text(),
        "<IANA zone>": settings.tenant_timezone,
    }
    for old, new in replacements.items():
        prompt = prompt.replace(old, new)
    leftovers = [old for old in replacements if old in prompt]
    if leftovers:
        raise ValueError(f"prompt placeholders were not rendered: {leftovers}")
    return prompt


def _services_text() -> str:
    return ", ".join(f"{entry['code']} ({entry['label']})" for entry in DEFAULT_SERVICES)


def _strip_notes(text: str) -> str:
    """Drop the engineering notes block: only the prompt itself belongs in the assistant."""
    kept = [line for line in text.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(kept).strip() + "\n"


def _price_text() -> str:
    labels = {entry["code"]: entry["label"] for entry in DEFAULT_SERVICES}
    return ", ".join(f"{labels.get(code, code)} {price}" for code, price in DEFAULT_PRICE_LIST.items())


def _hours_text(hours: dict[str, Any]) -> str:
    windows = [
        ", ".join(f"{window['open']}-{window['close']}" for window in hours.get(key) or ())
        for key in WEEKDAY_KEYS
    ]
    parts: list[str] = []
    start = 0
    while start < len(windows):
        end = start
        while end + 1 < len(windows) and windows[end + 1] == windows[start]:
            end += 1
        label = (
            WEEKDAY_LABELS[start]
            if start == end
            else f"{WEEKDAY_LABELS[start]}-{WEEKDAY_LABELS[end]}"
        )
        parts.append(f"{label} {windows[start]}" if windows[start] else f"{label} closed")
        start = end + 1
    return ", ".join(parts)


def render_tools(settings: Settings, *, include_transfer: bool) -> dict[str, dict[str, Any]]:
    values = {
        "{{APP_PUBLIC_BASE_URL}}": settings.app_public_base_url.rstrip("/"),
        "{{VAPI_SERVER_CREDENTIAL_ID}}": settings.vapi_server_credential_id or "",
        "{{TENANT_TRANSFER_NUMBER}}": settings.tenant_transfer_number or "",
        EMERGENCY_NUMBER_PLACEHOLDER: settings.tenant_emergency_transfer_number
        or settings.tenant_transfer_number
        or "",
        "{{TENANT_TRANSFER_SIP_URI}}": settings.tenant_transfer_sip_uri or "",
    }
    tools: dict[str, dict[str, Any]] = {}
    for path in sorted(TOOLS_DIR.glob("*.json")):
        text = path.read_text(encoding="utf-8")
        for old, new in values.items():
            text = text.replace(old, new)
        leftovers = [old for old in PLACEHOLDERS if old in text]
        if leftovers:
            raise ValueError(f"{path.name} still contains {leftovers}")
        payload = json.loads(text)
        name = tool_name(payload)
        if name == TRANSFER_TOOL and not include_transfer:
            continue
        if name == TRANSFER_TOOL and settings.tenant_transfer_sip_uri:
            _use_sip_destinations(payload, settings.tenant_transfer_sip_uri)
        tools[name] = payload
    return tools


def _use_sip_destinations(payload: dict[str, Any], sip_uri: str) -> None:
    """Without an outbound-capable number, both destinations dial the SIP URI instead."""
    for destination in payload.get("destinations") or []:
        if isinstance(destination, dict):
            destination["type"] = "sip"
            destination.pop("number", None)
            destination["sipUri"] = sip_uri


def tool_name(payload: dict[str, Any]) -> str:
    function = payload.get("function")
    if isinstance(function, dict) and function.get("name"):
        return str(function["name"])
    return str(payload.get("name"))


class VapiPublisher:
    def __init__(
        self,
        settings: Settings,
        *,
        include_transfer: bool = False,
        client: httpx.Client | None = None,
    ) -> None:
        self._settings = settings
        self._include_transfer = include_transfer
        self._client = client or httpx.Client(timeout=60)

    def publish(self) -> dict[str, Any]:
        tools = render_tools(self._settings, include_transfer=self._include_transfer)
        published = self._publish_tools(tools)
        assistant = self._publish_assistant(published)
        return {"tools": published, "assistant": assistant}

    def _publish_tools(self, tools: dict[str, dict[str, Any]]) -> dict[str, str]:
        existing = self._existing_tools()
        published: dict[str, str] = {}
        for name, payload in tools.items():
            tool_id = existing.get(name)
            if tool_id:
                result = self._request("PATCH", f"/tool/{tool_id}", payload)
            else:
                result = self._request("POST", "/tool", payload)
            published[name] = str(result["id"])
        return published

    def _existing_tools(self) -> dict[str, str]:
        response = self._request("GET", f"/tool?limit={LIST_LIMIT}")
        items = response if isinstance(response, list) else response.get("results") or []
        names: dict[str, str] = {}
        for item in items:
            if isinstance(item, dict) and item.get("id"):
                names[tool_name(item)] = str(item["id"])
        return names

    def _publish_assistant(self, tool_ids: dict[str, str]) -> dict[str, Any]:
        assistant_id = self._settings.vapi_assistant_id
        current = self._request("GET", f"/assistant/{assistant_id}")
        existing_model = dict(current.get("model") or {})
        prompt = render_prompt(self._settings)
        body = {
            # PATCH replaces the model object, so every existing model-level setting is kept.
            "model": {
                **existing_model,
                "provider": existing_model.get("provider"),
                "model": existing_model.get("model"),
                "messages": [{"role": "system", "content": prompt}],
                "toolIds": list(tool_ids.values()),
            },
            "server": {
                "url": f"{self._settings.app_public_base_url.rstrip('/')}/webhooks/vapi",
                "credentialId": self._settings.vapi_server_credential_id,
                "timeoutSeconds": SERVER_TIMEOUT_SECONDS,
                "backoffPlan": BACKOFF_PLAN,
            },
            "serverMessages": list(SERVER_MESSAGES),
            "silenceTimeoutSeconds": SILENCE_TIMEOUT_SECONDS,
            "maxDurationSeconds": MAX_DURATION_SECONDS,
        }
        self._request("PATCH", f"/assistant/{assistant_id}", body)
        after = self._request("GET", f"/assistant/{assistant_id}")
        _verify_assistant(after, body)
        return {
            "id": after.get("id"),
            "name": after.get("name"),
            "server_url": after["server"]["url"],
            "tool_ids": after["model"].get("toolIds"),
        }

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        key = self._settings.vapi_deploy_api_key
        if not key:
            raise RuntimeError("VAPI_DEPLOY_API_KEY is required to publish to Vapi")
        response = self._client.request(
            method,
            API_ROOT + path,
            json=body,
            headers={"Authorization": f"Bearer {key}"},
        )
        if response.status_code >= 400:
            raise RuntimeError(f"{method} {path} failed: {response.status_code} {response.text}")
        return response.json()


def _verify_assistant(after: dict[str, Any], sent: dict[str, Any]) -> None:
    problems: list[str] = []
    if set(after.get("serverMessages") or []) != set(sent["serverMessages"]):
        problems.append(f"serverMessages={after.get('serverMessages')}")
    if (after.get("server") or {}).get("url") != sent["server"]["url"]:
        problems.append(f"server.url={(after.get('server') or {}).get('url')}")
    missing = set(sent["model"]["toolIds"]) - set((after.get("model") or {}).get("toolIds") or [])
    if missing:
        problems.append(f"missing tool ids={sorted(missing)}")
    if after.get("maxDurationSeconds") != sent["maxDurationSeconds"]:
        problems.append(f"maxDurationSeconds={after.get('maxDurationSeconds')}")
    if after.get("silenceTimeoutSeconds") != sent["silenceTimeoutSeconds"]:
        problems.append(f"silenceTimeoutSeconds={after.get('silenceTimeoutSeconds')}")
    if problems:
        raise RuntimeError("assistant did not keep the published settings: " + "; ".join(problems))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", help="read KEY=VALUE pairs, e.g. deploy/.env")
    parser.add_argument(
        "--with-transfer",
        action="store_true",
        help="publish and mount transfer_to_human (requires an outbound-capable number)",
    )
    parser.add_argument("--dry-run", action="store_true", help="render and print without writing")
    args = parser.parse_args(argv)

    settings = load_settings(args.env_file)
    missing = [
        name
        for name in ("app_public_base_url", "vapi_assistant_id", "vapi_server_credential_id")
        if not getattr(settings, name)
    ]
    if missing:
        print(f"config error: missing {', '.join(name.upper() for name in missing)}", file=sys.stderr)
        return 2
    if not settings.app_public_base_url.startswith("https://"):
        print("config error: APP_PUBLIC_BASE_URL must be a public https URL", file=sys.stderr)
        return 2

    tools = render_tools(settings, include_transfer=args.with_transfer)
    if args.dry_run:
        preview = {
            "tools": {name: {"type": payload["type"]} for name, payload in tools.items()},
            "assistant": {
                "id": settings.vapi_assistant_id,
                "server_url": settings.app_public_base_url.rstrip("/") + "/webhooks/vapi",
                "tool_names": list(tools),
            },
            "prompt_chars": len(render_prompt(settings)),
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    try:
        result = VapiPublisher(settings, include_transfer=args.with_transfer).publish()
    except (RuntimeError, httpx.HTTPError) as error:
        print(f"publish failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
