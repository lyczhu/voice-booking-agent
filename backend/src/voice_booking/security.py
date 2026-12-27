"""Inbound request trust: Vapi HMAC, a body cap and an in-process rate limiter.

Only the Custom Credential HMAC path exists: sha256 over "{timestamp}.{raw_body}", hex digest,
constant-time comparison and a 300 s replay window. No shared-secret header is consulted.
"""

import hashlib
import hmac
import time
from collections import deque
from collections.abc import Mapping

from starlette.requests import Request

from voice_booking.config import Settings

SIGNATURE_HEADER = "x-signature"
TIMESTAMP_HEADER = "x-timestamp"
REPLAY_WINDOW_SECONDS = 300
# A tool call arrives inside the same call object as an end-of-call report and carries the
# transcript so far, so a long conversation overflows a single-request-sized cap.
TOOL_MAX_BODY_BYTES = 2 * 1024 * 1024
WEBHOOK_MAX_BODY_BYTES = 2 * 1024 * 1024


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


def authenticate(
    raw_body: bytes, headers: Mapping[str, str], settings: Settings
) -> str | None:
    """Return the rejection code, or None when the request may proceed."""
    if not settings.verify_vapi_signature:
        return None
    if not settings.vapi_hmac_secret:
        return "hmac_secret_missing"
    try:
        verify_signature(raw_body, headers, settings.vapi_hmac_secret)
    except WebhookSignatureError as error:
        return error.reason
    return None


async def read_bounded_body(request: Request, limit: int) -> bytes | None:
    """Read the body up to ``limit`` bytes; None when the request is larger than that."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                return None
        except ValueError:
            pass
    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > limit:
            return None
        chunks.extend(chunk)
    return bytes(chunks)


class RateLimiter:
    """Per-key sliding window; in-process because there is one instance per deployment."""

    def __init__(self, limit: int, window_seconds: float = 10.0) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str, *, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        hits = self._hits.setdefault(key, deque())
        while hits and moment - hits[0] >= self.window_seconds:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(moment)
        return True