"""The prompt JSON and the pydantic models are two copies of one contract; this keeps them equal."""

import json
from pathlib import Path
from typing import Any

import pytest

from voice_booking.schemas import (
    BookAppointmentRequest,
    CancelAppointmentRequest,
    CheckAvailabilityRequest,
    RescheduleAppointmentRequest,
    TakeMessageRequest,
)

PROMPTS = Path(__file__).resolve().parents[2] / "prompts" / "tools"

TOOLS: dict[str, tuple[str, type]] = {
    "check_availability": ("/tools/check-availability", CheckAvailabilityRequest),
    "book_appointment": ("/tools/book-appointment", BookAppointmentRequest),
    "reschedule_appointment": ("/tools/reschedule-appointment", RescheduleAppointmentRequest),
    "cancel_appointment": ("/tools/cancel-appointment", CancelAppointmentRequest),
    "take_message": ("/tools/take-message", TakeMessageRequest),
}
CONSTRAINTS = ("type", "enum", "minLength", "maxLength", "pattern")


def _prompt(name: str) -> dict[str, Any]:
    return json.loads((PROMPTS / f"{name}.json").read_text(encoding="utf-8"))


def _resolved(prop: dict[str, Any]) -> dict[str, Any]:
    if "anyOf" in prop:
        return next(entry for entry in prop["anyOf"] if entry.get("type") != "null")
    return prop


def _constraints(prop: dict[str, Any]) -> dict[str, Any]:
    resolved = _resolved(prop)
    return {key: resolved[key] for key in CONSTRAINTS if key in resolved}


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_prompt_parameters_match_the_request_model(name: str):
    spec = _prompt(name)
    parameters = spec["function"]["parameters"]
    model = TOOLS[name][1]
    schema = model.model_json_schema()
    required = {
        field for field, definition in model.model_fields.items() if definition.is_required()
    }

    assert spec["function"]["name"] == name
    assert parameters["type"] == "object"
    assert set(parameters["properties"]) == set(schema["properties"])
    assert set(parameters["required"]) == required
    assert parameters["additionalProperties"] is False
    assert schema.get("additionalProperties") is False

    for field, prop in parameters["properties"].items():
        assert _constraints(prop) == _constraints(schema["properties"][field]), field


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_prompt_server_block_is_fixed(name: str):
    server = _prompt(name)["server"]

    assert server["url"] == "{{APP_PUBLIC_BASE_URL}}" + TOOLS[name][0]
    assert server["timeoutSeconds"] == 5
    assert server["credentialId"] == "{{VAPI_SERVER_CREDENTIAL_ID}}"


def test_transfer_to_human_is_not_a_function_route():
    spec = _prompt("transfer_to_human")

    assert spec["type"] == "transferCall"
    assert "server" not in spec
    assert "transfer_to_human" not in TOOLS