"""Percentiles are nearest-rank and every aggregate carries its own sample counts."""

import pytest

from voice_booking.config import Settings
from voice_booking.metrics import config_hash, nearest_rank, percentile_summary, rate


def test_an_empty_sample_has_no_percentile():
    assert nearest_rank([], 50) is None
    assert nearest_rank([], 95) is None


def test_a_single_sample_is_both_p50_and_p95():
    assert nearest_rank([7], 50) == 7
    assert nearest_rank([7], 95) == 7


def test_nearest_rank_uses_ceil_of_p_times_n_minus_one():
    values = list(range(1, 21))

    assert nearest_rank(values, 50) == 10
    assert nearest_rank(values, 95) == 19


def test_nearest_rank_sorts_before_indexing():
    assert nearest_rank([300, 100, 200], 50) == 200


def test_percentile_summary_reports_samples_and_emptiness():
    summary = percentile_summary([10, 20, 30, 40])

    assert summary == {"p50": 20, "p95": 40, "samples": 4, "missing": 0}
    assert percentile_summary([])["p50"] is None


def test_a_rate_without_a_denominator_is_unknown():
    assert rate(1, 0) is None
    assert rate(1, 4) == 0.25


def test_the_config_hash_changes_with_the_runtime_configuration():
    first = Settings(app_profile="local", summary_model="gpt-test", calendar_max_attempts=3)
    same = Settings(app_profile="local", summary_model="gpt-test", calendar_max_attempts=3)
    other = Settings(app_profile="local", summary_model="gpt-other", calendar_max_attempts=3)

    assert config_hash(first) == config_hash(same)
    assert config_hash(first) != config_hash(other)
    assert len(config_hash(first)) == 64


@pytest.mark.parametrize("percentile", [0, -1, 101])
def test_percentiles_outside_the_open_range_are_rejected(percentile: int):
    with pytest.raises(ValueError):
        nearest_rank([1, 2], percentile)