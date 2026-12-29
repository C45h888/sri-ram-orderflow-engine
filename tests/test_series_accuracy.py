"""Indicator windows must use complete trailing observations with finite inputs."""

import math
import pytest

from market_service.calculations.substrates.technicals import (
    atr_pct_from_klines, ema, trend_drift, trend_slope,
)
from market_service.calculations.substrates.tape import microprice_skew_bps


def _bars():
    return [[i, 100, 101, 99, 100] for i in range(5)]


@pytest.mark.parametrize("bad_bar", [
    None, [], [0, 0, 0], [2, 100, 101, 99, "bad"], [2, 100, 99, 101, 100],
    [2, 100, math.inf, 99, 100], [2, 100, 101, 99, math.nan],
])
def test_atr_needs_the_full_trailing_window_including_a_predecessor(bad_bar):
    bars = _bars()
    bars[-3] = bad_bar
    assert atr_pct_from_klines(bars, period=2) is None
    assert atr_pct_from_klines([bad_bar] + _bars(), period=2) == 2


def test_atr_gap_and_intrabar_range_are_in_price_units_before_normalization():
    bars = [[0, 99, 101, 98, 100], [1, 105, 106, 104, 105], [2, 105, 108, 102, 106]]
    assert atr_pct_from_klines(bars, period=2) == pytest.approx(6 / 106 * 100)


@pytest.mark.parametrize("missing", [None, "bad", True, math.inf, math.nan])
def test_trend_does_not_skip_over_unobserved_bars(missing):
    assert trend_drift([2, 4, missing, 8]) is None
    assert trend_slope([2, 4, missing, 8]) is None
    assert trend_slope([missing, 4, 6, 8]) == 2
    assert trend_drift([missing, 4, 6, 8]) == 4
    assert ema([2, 4, missing, 8], 3) is None


def test_high_price_small_move_preserves_slope_and_drift():
    values = [65000.01, 65000.02, 65000.03]
    assert trend_slope(values) == .01
    assert trend_drift(values) == .02


def test_microprice_skew_preserves_the_sign_of_small_queue_differences():
    # (ask - bid) / (ask + bid) * (q_bid - q_ask) / (q_bid + q_ask).
    expected = 10000 * .10 / 130000.1 / 20000000001
    got = microprice_skew_bps([(65000., 10000000001)], [(65000.1, 10000000000)])
    assert math.isclose(got, expected, rel_tol=1e-13)
    assert microprice_skew_bps([(100, 1)], [(102, 1)]) == 0.
    assert microprice_skew_bps([(100, 1)], [(99, 3)]) is None
    assert microprice_skew_bps([(100, -1)], [(102, 3)]) is None
