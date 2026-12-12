"""Wire models for the five Function tools.

Field names, bounds and patterns must stay identical to ``prompts/tools/*.json``: the prompt is
what the platform sends, so a drift here silently changes the tool contract.
"""

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

CustomerName = Annotated[str, Field(min_length=2, max_length=80)]
PhoneNumber = Annotated[str, Field(pattern=r"^\+[1-9][0-9]{7,14}$")]
Reason = Annotated[str, Field(max_length=500)]

AvailabilityStatus = Literal["ok", "failed"]
BookingStatus = Literal["booked", "slot_taken", "failed"]
RescheduleStatus = Literal["rescheduled", "slot_taken", "not_found", "verification_failed", "failed"]
CancelStatus = Literal["cancelled", "not_found", "verification_failed", "failed"]
MessageStatus = Literal["recorded", "failed"]

FIELD_REASONS = {
    "service": "invalid_service",
    "customer_name": "invalid_name",
    "customer_phone": "invalid_phone",
    "reason": "invalid_reason",
    "best_time": "invalid_best_time",
    "preferred_date": "invalid_date",
    "preferred_window": "invalid_window",
}
SLOT_FIELDS = frozenset({"slot_start", "original_slot_start", "new_slot_start"})


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Response(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CheckAvailabilityRequest(_Request):
    service: str
    preferred_date: str | None = None
    preferred_window: Literal["morning", "afternoon", "evening"] | None = None

    @field_validator("preferred_date")
    @classmethod
    def _iso_date(cls, value: str | None) -> str | None:
        if value is not None:
            date.fromisoformat(value)
        return value


class CheckAvailabilityResponse(_Response):
    status: AvailabilityStatus
    open_now: bool | None = None
    timezone: str | None = None
    slots: list[str] = Field(default_factory=list)
    reason: str | None = None


class BookAppointmentRequest(_Request):
    service: str
    slot_start: str
    customer_name: CustomerName
    customer_phone: PhoneNumber


class BookAppointmentResponse(_Response):
    status: BookingStatus
    appointment_id: str | None = None
    calendar_event_id: str | None = None
    calendar_event_key: str | None = None
    alternatives: list[str] = Field(default_factory=list)
    reason: str | None = None


class RescheduleAppointmentRequest(_Request):
    original_appointment_id: str | None = None
    original_slot_start: str
    new_slot_start: str
    customer_name: CustomerName
    customer_phone: PhoneNumber


class RescheduleAppointmentResponse(_Response):
    status: RescheduleStatus
    appointment_id: str | None = None
    original_appointment_id: str | None = None
    calendar_event_id: str | None = None
    alternatives: list[str] = Field(default_factory=list)
    reason: str | None = None


class CancelAppointmentRequest(_Request):
    original_appointment_id: str | None = None
    original_slot_start: str
    customer_name: CustomerName
    customer_phone: PhoneNumber


class CancelAppointmentResponse(_Response):
    status: CancelStatus
    appointment_id: str | None = None
    calendar_event_id: str | None = None
    reason: str | None = None


class TakeMessageRequest(_Request):
    customer_name: CustomerName
    customer_phone: PhoneNumber
    reason: Reason
    best_time: str | None = None


class TakeMessageResponse(_Response):
    status: MessageStatus
    callback_id: str | None = None
    reason: str | None = None


def business_reason(error: ValidationError) -> str:
    """Translate the first schema violation into a stable tool-facing reason code."""
    errors = error.errors()
    if not errors:
        return "invalid_request"
    location = errors[0].get("loc") or ()
    field = str(location[0]) if location else ""
    if field in SLOT_FIELDS:
        return "invalid_slot"
    return FIELD_REASONS.get(field, "invalid_request")


def failed(reason: str) -> dict[str, Any]:
    return {"status": "failed", "reason": reason}