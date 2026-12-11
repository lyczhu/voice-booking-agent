"""Vapi webhook authentication.

Only the Custom Credential HMAC path exists: sha256 over "{timestamp}.{raw_body}", hex digest,
constant-time comparison and a 300 s replay window. No shared-secret header is consulted.
"""

import hashlib
import hmac
import time
from collections.abc import Mapping

SIGNATURE_HEADER = "x-signature"
TIMESTAMP_HEADER = "x-timestamp"
REPLAY_WINDOW_SECONDS = 300


class WebhookSignatureError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def compute_signature(secret: str, timestamp: str, raw_body: bytes) -> str:
    signed = f"{timestamp}.".encode() + raw_body
    return hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()


def verify_signature(
    raw_body: bytes,
    headers: Mapping[str, str],
    secret: str,
    now_ms: int | None = None,
) -> None:
    signature = headers.get(SIGNATURE_HEADER)
    timestamp = headers.get(TIMESTAMP_HEADER)
    if not signature or not timestamp:
        raise WebhookSignatureError("missing_signature_headers")

    try:
        timestamp_ms = int(timestamp)
    except ValueError as error:
        raise WebhookSignatureError("invalid_timestamp") from error

    now = int(time.time() * 1000) if now_ms is None else now_ms
    if abs(now - timestamp_ms) > REPLAY_WINDOW_SECONDS * 1000:
        raise WebhookSignatureError("timestamp_out_of_window")

    if not hmac.compare_digest(compute_signature(secret, timestamp, raw_body), signature.strip().lower()):
        raise WebhookSignatureError("invalid_signature")