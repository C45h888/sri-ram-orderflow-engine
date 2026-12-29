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


def test_keystone_derived_limit_retains_exact_last_zone():
    zone = find_keystone([(100.05, 5)], 100.10)["wide"]
    assert zone == {"lo": 99.95, "hi": 100.15}
    grid = zone_ratio_grid({"asks": [(100.15, 10)]}, zone["lo"], zone["hi"])
    assert len(grid) == 5 and grid[-1]["ask_qty"] == 10
    # A measured value just below the edge remains below it.
    earlier = zone_ratio_grid({}, 99.95, math.nextafter(100.15, -math.inf))
    assert len(earlier) == 4


def test_ws_delta_requires_as_of_and_filters_late_receipts():
    def row(ts, receive, bid, ask):
        return dict(exchange_ts_ms=ts, received_ts_ms=receive, bids=[(99.9, bid)], asks=[(100.1, ask)])

    ws = [row(998, 999, 1, 1), row(998, 1000, 3, 1), row(999, 1001, 1, 10)]
    for series in (ws, ws[::-1]):
        result = multi_timeframe_delta({}, None, 100, ws_deltas=series, now_ms=1000)
        assert result["deltas"][5]["deltas_in_window"] == 2
        assert result["deltas"][5]["wall_imbalance"] == .5
    with pytest.raises(ValueError, match="now_ms"):
        multi_timeframe_delta({}, None, 100, ws_deltas=ws)
    assert multi_timeframe_delta({}, None, 100)["now_ms"] is None


def test_balanced_book_qty_across_separate_price_bands_and_exact_cluster_gap():
    from market_service.calculations.substrates.density import cluster_price_levels

    book = {"bids": [(99.8, .1), (99.9, .2)], "asks": [(100.1, .3)]}
    assert delta_variable(book, None, 100)["wall_imbalance"] == 0
    assert cluster_price_levels([99.07, 99.12])["clusters"] == [[99.07, 99.12]]
    assert cluster_price_levels([99.07, math.nextafter(99.12, math.inf)])["count"] == 2


def test_usd_tier_exact_cutoff_uses_the_same_product_in_every_view():
    from market_service.calculations.substrates.tiers import (
        TierConfig, bid_tier_balance, compute_bid_tiers_usd, mega_at_keystone,
    )

    # 99 times 10.02 is exactly 991.98, a cent-denominated threshold.
    cfg = TierConfig(mega_usd=991.98, large_usd=900, medium_usd=500)
    at = [(99, 10.02)]
    below = [(99, math.nextafter(10.02, 0))]
    for rows, expected in [(at, 1), (below, 0)]:
        tier = compute_bid_tiers_usd(rows, cfg)["mega"]
        center = mega_at_keystone(rows, 99.10, tier_config=cfg)
        balance = bid_tier_balance(rows, [], tier_config=cfg)
        assert tier["count"] == center["count"] == expected
        assert tier["qty"] == center["qty"] == balance["mega_bids"]
        assert tier["notional"] == center["notional"] == expected * 991.98


def test_exact_twenty_percent_bias_is_balanced_from_either_direction():
    from market_service.calculations.substrates.tiers import TierConfig, bid_tier_balance

    cfg = TierConfig(mega_usd=1, large_usd=.5, medium_usd=.1)
    larger = [(99, .1), (98, .2)]
    smaller = [(101, .25)]
    for bids, asks in ((larger, smaller), (smaller, larger)):
        assert bid_tier_balance(bids, asks, tier_config=cfg)["verdict"] == "BALANCED"
