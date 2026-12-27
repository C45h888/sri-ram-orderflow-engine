"""Exact grid ties and half-open range accounting, independent of the ambient context."""

from decimal import ROUND_UP, localcontext
import math

import pytest

from market_service.calculations.substrates.anchors import derive_round_anchors
from market_service.calculations.substrates.delta import (
    delta_variable, multi_timeframe_delta, range_imbalance,
)
from market_service.calculations.substrates.density import find_keystone, zone_buy_sell, zone_ratio_grid
from market_service.calculations.substrates.migration import (
    hourly_keystone_migration, keystone_cycle_migration,
)
from market_service.calculations.substrates.tape import price_bucketed_flow
from market_service.calculations.substrates.volume_profile import build_volume_profile


@pytest.mark.parametrize("price, expected", [(1.025, 1.0), (1.075, 1.1), (1.07499999, 1.05)])
def test_price_bucket_agreement(price, expected):
    trades = [dict(price=price, ts=1, qty=3, is_buyer_maker=False)]
    with localcontext() as ctx:
        ctx.prec = 3
        ctx.rounding = ROUND_UP
        assert price_bucketed_flow(trades)[0]["price"] == expected
        assert next(iter(build_volume_profile(trades).values()))["price"] == expected
        assert hourly_keystone_migration(trades)["hourly"][0]["keystone"] == expected
        assert zone_buy_sell(trades, 0, 2)[0]["price"] == expected
        assert derive_round_anchors(price, step=.05, depth_below=0, depth_above=0)[0]["level"] == expected


def test_keystone_step_threshold_is_strict_on_both_sides():
    prices = [100, 100.20, 100, 100.25, 100]
    cycles = [{"cycle_ts": str(i), "keystone_price": p} for i, p in enumerate(prices)]
    prints = [{"ts": i * 3_600_000, "qty": 1, "price": p} for i, p in enumerate(prices)]
    for rows in (keystone_cycle_migration(cycles)["cycles"], hourly_keystone_migration(prints)["hourly"]):
        assert [r["migration"] for r in rows] == [None, "FLAT", "FLAT", "UP", "DOWN"]


def test_keystone_retains_the_first_level_of_a_stream():
    bids = [(99.95, 5), (99.90, 3), (99.75, 2)]
    assert find_keystone(iter(bids), 100)["window_qty"] == 10
    assert find_keystone(iter(bids), 100) == find_keystone(bids, 100)


def test_zone_edges_never_assign_the_lower_boundary_to_the_previous_zone():
    rows = zone_ratio_grid({"bids": [(1.1, 5)], "asks": [(1.1, 2)]}, 1, 1.15)
    assert [r["bid_qty"] for r in rows] == [0, 0, 5, 0]
    assert [r["hi"] for r in rows] == [1.05, 1.1, 1.15, 1.2]
    assert zone_ratio_grid({"bids": [(1, 1)]}, 1, 1)[0]["ratio"] is None


def test_delta_grid_and_totals_use_the_same_half_open_interval():
    book = {"bids": [(99.2, 3), (99.3, 4), (100, 2)],
            "asks": [(100.1, 3), (100.8, 50), (100.85, 100)]}
    out = delta_variable(book, None, 100.)
    assert out["n_bands"] == 16
    assert out["range"] == {"lo": 99.2, "hi": 100.8, "half": .75, "step": .1}
    bands = out["bands"]
    assert bands[-1]["hi"] == out["range"]["hi"]
    assert bands[0]["bid_qty"] == 3
    assert bands[1]["bid_qty"] == 4
    assert bands[9]["ask_qty"] == 3
    assert out["range_totals"] == {"bid_qty": 9, "ask_qty": 3}
    for side, total in out["range_totals"].items():
        assert sum(b[side] for b in bands) == total
    assert out["wall_imbalance"] == .5
    streamed = delta_variable({side: iter(levels) for side, levels in book.items()}, None, 100.)
    assert streamed == out


def test_latest_eligible_delta_obeys_as_of_clock_and_same_grid():
    def row(t, b, a):
        return dict(exchange_ts_ms=t, bids=[(99.2, b)], asks=[(100.1, a), (100.8, 9)])
    ws = [row(400001, 0, 2), row(100000, 2, 2), row(399999, 9, 3), row(99999, 5, 4)]
    result = multi_timeframe_delta({}, None, 100, ws_deltas=ws, now_ms=400000)
    assert result["deltas"][5]["wall_imbalance"] == .5
    assert result["deltas"][5]["deltas_in_window"] == 2
    assert result["deltas"][15]["deltas_in_window"] == 3


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, True])
def test_invalid_grid_inputs_are_rejected(bad):
    with pytest.raises(ValueError):
        range_imbalance({}, bad)
