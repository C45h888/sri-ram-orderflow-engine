"""Known-answer regressions for time-aligned completed OFI statistics."""

import math

import pytest

from market_service.calculations.substrates.ofi_windows import ofi_windows


def _row(i, flow, move, **extra):
    return dict({"start_ts_ms": i * 15_000, "end_ts_ms": (i + 1) * 15_000,
                 "quality": "exact_feed", "event_count": 1, "ofi": flow,
                 "average_depth": 10, "mid_start": "100", "mid_end": 100 + move}, **extra)


def test_correlation_uses_only_same_interval_pairs():
    rows = [_row(i, i, i) for i in range(1, 4)] + [_row(4, None, -50)]
    out = ofi_windows(reversed(rows))
    assert out["corr"] == pytest.approx(1)
    assert out["windows"] == []  # No current OFI, so no rolling sum ending now.
    assert out["last"] == []
    assert out["span_s"] == 60
    assert out["interval_s"] == 15
    assert ofi_windows(rows[1:])["corr"] is None


def test_missing_mid_does_not_turn_into_a_price_move_or_hide_measured_zero():
    rows = [_row(0, 0, 0), _row(1, 1, 1), _row(2, 2, 2),
            _row(3, -11, 0, average_depth=30, mid_end=None)]
    out = ofi_windows(rows)
    assert out["corr"] == pytest.approx(1)
    assert out["spikes"][0]["mid_move"] is None
    assert out["flips"] == 1
    assert out["last"] == [0, 1, 2, -11]
    assert [w["buckets"] for w in out["windows"]] == [1, 3]
    assert out["windows"][-1]["sum"] == -8


@pytest.mark.parametrize("extra", [
    {"quality": "partial"}, {"quality": "insufficient"}, {"quality": "sequence_gap"},
    {"quality": None}, {"quality": "unknown"}, {"event_count": 0}, {"event_count": True},
])
def test_no_stale_latest_window_or_cross_gap_join(extra):
    rows = [_row(0, 2, -1), _row(1, 999, 4, **extra)]
    assert ofi_windows(rows) is None
    result = ofi_windows(rows + [_row(2, -3, 0)])
    assert result == ofi_windows([_row(2, -3, 0)])
    assert result["interval_s"] == result["span_s"] == 15
    assert result["flips"] == 0


def test_time_grid_and_identity_cannot_be_invented():
    first, last = _row(1, 2, 3), _row(3, -2, 4)
    assert ofi_windows([first, last]) == ofi_windows([last])
    assert ofi_windows([first, first]) is None
    assert ofi_windows([first, last], interval_seconds=10) is None
    assert ofi_windows([first, last | {"end_ts_ms": True}]) is None
    assert ofi_windows([first, last | {"symbol": "BTCUSDT"}]) is None
    assert ofi_windows([first | {"quality": None, "schema_version": 1}]) is None
    del first["quality"]
    assert ofi_windows([first | {"schema_version": 1}]) is None


@pytest.mark.parametrize("missing", [math.nan, "Infinity", "-inf", False, None])
def test_nonfinite_values_break_flow_windows_without_erasing_independent_depth(missing):
    rows = [_row(1, 3, 1), _row(2, missing, 2), _row(3, -5, 3)]
    result = ofi_windows(rows)
    assert result["last"] == [-5]
    assert result["windows"] == [
        {"buckets": 1, "seconds": 15, "sum": -5, "mean": -5, "median": -5,
         "negative": 1, "positive": 0}]
    assert result["corr"] is None
    assert result["depth_mean"] == 10
    assert result["flips"] == 0


def test_decimal_depth_spike_includes_boundary_and_retains_null_mids():
    rows = [_row(1, 1, 1, average_depth="0.1"), _row(2, -1, 1, average_depth="0.1")]
    edge = _row(3, 0, 0, average_depth="0.15")
    assert ofi_windows(rows + [edge])["spikes"][0]["ratio"] == 1.5
    assert ofi_windows(rows + [edge | {"average_depth": "0.14999999999999999"}])["spikes"] == []
    assert ofi_windows(rows + [edge | {"average_depth": None, "ofi": None}]) is None
