"""Correlation ids and the one masking rule every log site and dashboard payload must share:
identifiers and error codes only, never a full name, phone number or transcript.
"""

import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from uuid import uuid4

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

CORRELATION_ID_HEADER = "x-correlation-id"

logger = logging.getLogger("voice_booking.request")

_correlation_id: ContextVar[str | None] = ContextVar("correlation_id", default=None)

# Ring buffer, not a counter: the webhook budget has to stay recomputable (p95) after the
# fact, in tests and in the dashboard, without shipping a metrics backend.
_request_latencies_ms: deque[float] = deque(maxlen=1000)


def record_request_latency(duration_ms: float) -> None:
    _request_latencies_ms.append(duration_ms)


def request_latency_samples() -> list[float]:
    return list(_request_latencies_ms)


def current_correlation_id() -> str | None:
    return _correlation_id.get()


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        correlation_id = request.headers.get(CORRELATION_ID_HEADER) or str(uuid4())
        token = _correlation_id.set(correlation_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            _correlation_id.reset(token)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        response.headers[CORRELATION_ID_HEADER] = correlation_id
        logger.info(
            "request method=%s path=%s status=%s latency_ms=%s correlation_id=%s",
            request.method,
            request.url.path,
            response.status_code,
            latency_ms,
            correlation_id,
        )
        return response


def mask_phone(value: str | None) -> str:
    """Keep the last four digits so an operator can still confirm the right caller."""
    digits = "".join(char for char in value or "" if char.isdigit())
    if len(digits) < 4:
        return "***"
    return f"***{digits[-4:]}"


def mask_name(value: str | None) -> str:
    """Enough to spot a fixture by, useless as personal data."""
    trimmed = (value or "").strip()
    if not trimmed:
        return "***"
    return f"{trimmed[0]}***"