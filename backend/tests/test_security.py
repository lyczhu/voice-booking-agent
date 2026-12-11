"""Webhook authentication: HMAC-SHA256 over "{timestamp}.{raw_body}" and nothing else."""

import json
from datetime import UTC, datetime

import pytest

from voice_booking.security import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WebhookSignatureError,
    compute_signature,
    verify_signature,
)

SECRET = "test-hmac-secret"
BODY = json.dumps({"message": {"type": "status-update"}}).encode()
NOW_MS = int(datetime(2026, 3, 10, 16, 0, tzinfo=UTC).timestamp() * 1000)


def _headers(timestamp_ms: int = NOW_MS, signature: str | None = None) -> dict[str, str]:
    timestamp = str(timestamp_ms)
    return {
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: signature or compute_signature(SECRET, timestamp, BODY),
    }


def test_accepts_a_correctly_signed_body():
    verify_signature(BODY, _headers(), SECRET, now_ms=NOW_MS)


def test_rejects_a_body_changed_after_signing():
    with pytest.raises(WebhookSignatureError, match="signature"):
        verify_signature(BODY + b" ", _headers(), SECRET, now_ms=NOW_MS)


def test_rejects_an_unknown_secret():
    forged = compute_signature("other-secret", str(NOW_MS), BODY)

    with pytest.raises(WebhookSignatureError, match="signature"):
        verify_signature(BODY, _headers(signature=forged), SECRET, now_ms=NOW_MS)


@pytest.mark.parametrize("offset_ms", [-301_000, 301_000])
def test_rejects_timestamps_outside_the_replay_window(offset_ms: int):
    with pytest.raises(WebhookSignatureError, match="timestamp"):
        verify_signature(BODY, _headers(timestamp_ms=NOW_MS + offset_ms), SECRET, now_ms=NOW_MS)


def test_accepts_timestamps_inside_the_replay_window():
    verify_signature(BODY, _headers(timestamp_ms=NOW_MS - 299_000), SECRET, now_ms=NOW_MS)


@pytest.mark.parametrize("missing", [SIGNATURE_HEADER, TIMESTAMP_HEADER])
def test_rejects_missing_headers(missing: str):
    headers = _headers()
    headers.pop(missing)

    with pytest.raises(WebhookSignatureError):
        verify_signature(BODY, headers, SECRET, now_ms=NOW_MS)


def test_rejects_non_numeric_timestamp():
    headers = _headers()
    headers[TIMESTAMP_HEADER] = "not-a-number"

    with pytest.raises(WebhookSignatureError, match="timestamp"):
        verify_signature(BODY, headers, SECRET, now_ms=NOW_MS)


def test_accepts_uppercase_hex_digest():
    signature = compute_signature(SECRET, str(NOW_MS), BODY).upper()

    verify_signature(BODY, _headers(signature=signature), SECRET, now_ms=NOW_MS)


def test_digest_is_stable_sha256_hex():
    digest = compute_signature(SECRET, str(NOW_MS), BODY)

    assert digest == compute_signature(SECRET, str(NOW_MS), BODY)
    assert len(digest) == 64
    assert digest == digest.lower()