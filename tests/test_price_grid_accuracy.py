"""Exact grid ties and half-open range accounting, independent of the ambient context."""

from decimal import Decimal, Inexact, ROUND_UP, localcontext
import math
from random import Random

import pytest

from market_service.calculations.substrates.anchors import derive_round_anchors
from market_service.calculations.substrates.delta import (
    delta_variable, multi_timeframe_delta, range_imbalance,
)
from market_service.calculations.substrates.density import (
    find_keystone, rolling_density, zone_buy_sell, zone_depth, zone_ratio_grid,
)
from market_service.calculations.substrates.ladders import (
    absorption_ladder, ask_wall_ladder, keystone_bid_stack,
)
from market_service.calculations.substrates.migration import (
    hourly_keystone_migration, keystone_cycle_migration,
)
from market_service.calculations.substrates.tape import price_bucketed_flow
from market_service.calculations.substrates.volume_profile import build_volume_profile
from market_service.microstructure.book_depth import BookDepth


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
    prints = [{"ts": i * 3_600_000, "qty": 1, "price": p, "is_buyer_maker": False}
              for i, p in enumerate(prices)]
    for rows in (keystone_cycle_migration(cycles)["cycles"], hourly_keystone_migration(prints)["hourly"]):
        assert [r["migration"] for r in rows] == [None, "FLAT", "FLAT", "UP", "DOWN"]


def test_keystone_retains_the_first_level_of_a_stream():
    bids = [(99.95, 5), (99.90, 3), (99.75, 2)]
    assert find_keystone(iter(bids), 100)["window_qty"] == 10
    assert find_keystone(iter(bids), 100) == find_keystone(bids, 100)


def test_equal_windows_retain_first_quote_and_first_hourly_buy_level():
    bids = [(99.95, .3), (99.8, .1), (99.79, .2)]
    assert find_keystone(iter(bids), 100, width=.05)["keystone"] == 99.95
    assert [row["price"] for row in rolling_density(bids, .05, "bid")] == [99.95, 99.8, 99.79]
    prints = [dict(ts=1, price=p, qty=q, is_buyer_maker=False)
              for p, q in [(100, .3), (101, .1), (101, .2)]]
    hour = hourly_keystone_migration(prints)["hourly"][0]
    assert (hour["keystone"], hour["buy_vol"]) == (100, .6)
    with pytest.raises(ValueError):
        hourly_keystone_migration([dict(ts=1, price=100, qty=1)])


def test_equal_decimal_depth_and_exact_notionals_across_views():
    levels = [(1.03, .1), (1.01, .2)]
    book = {"bids": levels, "asks": [(1.04, .3)]}
    with localcontext(prec=3, rounding=ROUND_UP):
        zone = zone_ratio_grid(book, 1, 1)[0]
        assert (zone["bid_qty"], zone["ratio"], zone["net"]) == (.3, 1, 0)
        depth = zone_depth(book, 1, 1.05)
        assert (depth["net_qty"], depth["bid_notional"], depth["net_notional"]) == (0, .305, -.007)
        assert absorption_ladder(levels, 2)[-1]["cum_qty"] == .3
        ladder = ask_wall_ladder(levels, 1, hi_limit=1)
        assert (ladder["total_qty"], ladder["total_notional"]) == (.3, .305)
        delta = range_imbalance(book, 1, half_range=.01, band_step=.05)
        assert delta["bands"][-1]["imbalance"] == 0


def test_keystone_below_at_above_are_disjoint_including_sub_cent_prices():
    levels = [(1.00001, .1), (1, .2), (.99999, .3)]
    stack = keystone_bid_stack(levels, 1)
    assert [[row["price"] for row in stack[key]] for key in ("below", "at", "above")] == [
        [.99999], [1], [1.00001],
    ]
    assert stack["tight"]["total_qty"] == .6
    assert stack["tight"]["total_notional"] == .599998


def test_zone_edges_never_assign_the_lower_boundary_to_the_previous_zone():
    rows = zone_ratio_grid({"bids": [(1.1, 5)], "asks": [(1.1, 2)]}, 1, 1.15)
    assert [r["bid_qty"] for r in rows] == [0, 0, 5, 0]
    assert [r["hi"] for r in rows] == [1.05, 1.1, 1.15, 1.2]
    assert zone_ratio_grid({"bids": [(1, 1)]}, 1, 1)[0]["ratio"] is None


def test_three_to_one_is_not_strictly_heavy_on_either_side():
    for bid, ask in ((.9, .3), (.3, .9)):
        book = {"bids": [(1, bid)], "asks": [(1.01, ask)]}
        assert zone_ratio_grid(book, 1, 1)[0]["flag"] == ""


def test_decimal_print_on_either_side_of_a_binary_indistinguishable_tie():
    for price, expected in (("1.0249999999999999999", 1.), ("1.0250000000000000001", 1.05)):
        trades = [dict(price=price, ts=1, qty=3, is_buyer_maker=False)]
        assert price_bucketed_flow(trades)[0]["price"] == expected
        assert hourly_keystone_migration(trades)["hourly"][0]["keystone"] == expected


def test_depth_index_matches_integer_sums_with_unsorted_and_repeated_prices():
    rng = Random(29122026)
    for _ in range(100):
        rows = [(rng.randint(95, 125), rng.randint(0, 10000)) for _ in range(rng.randrange(90))]
        depth = BookDepth((p / 100, q / 1000) for p, q in rows)
        edges = [1., 1.05, 1.10, 1.15, 1.20]
        for i, total in enumerate(depth.bands(edges)):
            start = 100 + i * 5
            closed = depth.closed(Decimal(start) / 100, Decimal(start + 5) / 100)
            for actual, last in ((total, start + 4), (closed, start + 5)):
                selected = [(p, q) for p, q in rows if start <= p <= last]
                assert actual.count == len(selected)
                assert actual.qty * 1000 == sum(q for p, q in selected)
                assert actual.notional * 100000 == sum(p * q for p, q in selected)


def test_depth_index_refuses_invalid_levels_collapsed_edges_and_inexact_prefixes():
    for bad in (float("nan"), float("inf"), -1, True):
        with pytest.raises(ValueError):
            BookDepth([(1, bad)])
    with pytest.raises(ValueError):
        list(BookDepth([]).bands([1., 1.]))
    with pytest.raises(Inexact):
        BookDepth([(1, 1e32), (2, 1e-32)])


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
