"""Aggregation primitives: nearest-rank percentiles, plain rates and a configuration fingerprint."""

import hashlib
import json
import math
import statistics
from collections.abc import Iterable, Sequence
from typing import Any

from voice_booking.config import Settings

# Anything that looks like a credential stays out of the fingerprint.
SECRET_MARKERS = ("key", "token", "secret", "password")


def nearest_rank(values: Sequence[float] | Iterable[float], percentile: float) -> float | None:
    """Percentile by nearest-rank: sort, then take index ``ceil(p * n) - 1``."""
    if not 0 < percentile < 100:
        raise ValueError("percentile must be between 0 and 100 (exclusive)")
    sample = sorted(values)
    if not sample:
        return None
    return sample[math.ceil(percentile / 100 * len(sample)) - 1]


def percentile_summary(values: Iterable[int | None]) -> dict[str, Any]:
    """``None`` entries are missing samples, not zeros."""
    present = [value for value in values if value is not None]
    return {
        "p50": nearest_rank(present, 50),
        "p95": nearest_rank(present, 95),
        "samples": len(present),
        "missing": sum(1 for value in values if value is None),
    }


def rate(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return numerator / denominator


def median_of(values: Iterable[int]) -> int | float | None:
    present = list(values)
    return statistics.median(present) if present else None


def config_hash(settings: Settings) -> str:
    payload = {
        name: value
        for name, value in settings.model_dump(mode="json").items()
        if not any(marker in name for marker in SECRET_MARKERS)
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()