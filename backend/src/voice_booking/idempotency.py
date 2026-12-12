"""Every retryable side effect gets one deterministic key, so a replay returns the first result.

Keys are hashed over UTC-normalised instants: a slot sent with an offset and the same slot sent
as UTC must collide, otherwise a platform retry books the appointment twice.
"""

import hashlib
import uuid
from datetime import UTC, datetime


def appointment_key(tenant_id: uuid.UUID, call_id: uuid.UUID, starts_at: datetime) -> str:
    return _sha(tenant_id, call_id, _instant(starts_at))


def reschedule_key(
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    original_appointment_id: uuid.UUID,
    new_starts_at: datetime,
) -> str:
    return _sha(tenant_id, call_id, original_appointment_id, _instant(new_starts_at))


def cancel_key(tenant_id: uuid.UUID, call_id: uuid.UUID, original_appointment_id: uuid.UUID) -> str:
    return _sha(tenant_id, call_id, original_appointment_id)


def take_message_key(tenant_id: uuid.UUID, call_id: uuid.UUID) -> str:
    return _sha(tenant_id, call_id)


def booking_fallback_key(tenant_id: uuid.UUID, call_id: uuid.UUID) -> str:
    """Distinct from the message key: a booking failure callback is not the caller's message."""
    return _sha(tenant_id, call_id, "booking_fallback")


def job_key(call_id: uuid.UUID, job_type: str) -> str:
    return _sha(call_id, job_type)


def sms_confirmation_key(call_id: uuid.UUID, appointment_id: uuid.UUID | None) -> str:
    return _sha(call_id, "sms_confirmation", appointment_id or "unbooked")


def _instant(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _sha(*parts: object) -> str:
    return hashlib.sha256("|".join(str(part) for part in parts).encode()).hexdigest()