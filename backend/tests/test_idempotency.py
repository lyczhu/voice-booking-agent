"""Keys are the only thing between a platform retry and a duplicate appointment or SMS."""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from voice_booking.idempotency import (
    appointment_key,
    booking_fallback_key,
    cancel_key,
    job_key,
    reschedule_key,
    take_message_key,
)

TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
CALL = uuid.UUID("22222222-2222-2222-2222-222222222222")
SLOT = datetime(2026, 3, 10, 18, 0, tzinfo=UTC)


def _sha(*parts: object) -> str:
    return hashlib.sha256("|".join(str(part) for part in parts).encode()).hexdigest()


def test_appointment_key_uses_tenant_call_and_utc_slot():
    assert appointment_key(TENANT, CALL, SLOT) == _sha(TENANT, CALL, "2026-03-10T18:00:00+00:00")


def test_appointment_key_normalises_any_offset_to_utc():
    local = SLOT.astimezone(ZoneInfo("America/New_York"))

    assert appointment_key(TENANT, CALL, local) == appointment_key(TENANT, CALL, SLOT)


def test_appointment_key_changes_with_every_component():
    key = appointment_key(TENANT, CALL, SLOT)

    assert key != appointment_key(uuid.uuid4(), CALL, SLOT)
    assert key != appointment_key(TENANT, uuid.uuid4(), SLOT)
    assert key != appointment_key(TENANT, CALL, SLOT + timedelta(minutes=30))


def test_reschedule_key_includes_the_original_appointment():
    original = uuid.uuid4()

    assert reschedule_key(TENANT, CALL, original, SLOT) == _sha(
        TENANT, CALL, original, "2026-03-10T18:00:00+00:00"
    )


def test_cancel_key_is_stable_per_original_appointment():
    original = uuid.uuid4()

    assert cancel_key(TENANT, CALL, original) == _sha(TENANT, CALL, original)
    assert cancel_key(TENANT, CALL, original) != cancel_key(TENANT, CALL, uuid.uuid4())


def test_message_and_booking_fallback_keys_do_not_collide():
    assert take_message_key(TENANT, CALL) == _sha(TENANT, CALL)
    assert take_message_key(TENANT, CALL) != booking_fallback_key(TENANT, CALL)


def test_job_keys_follow_the_post_call_scheme():
    assert job_key(CALL, "summary") == _sha(CALL, "summary")
    assert job_key(CALL, "hubspot_note") == _sha(CALL, "hubspot_note")
    assert job_key(CALL, "sms_confirmation") == _sha(CALL, "sms_confirmation")