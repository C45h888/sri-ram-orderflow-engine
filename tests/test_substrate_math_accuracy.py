"""Numerical counterexamples for deterministic tape and book calculations."""

from __future__ import annotations

import math
import unittest
from decimal import ROUND_UP, localcontext

from market_service.calculations.substrates.ladders import absorption_ladder, ask_wall_ladder
from market_service.calculations.substrates.large_print import (
    multi_window_aggression,
    seller_aggression_classify,
    tiered_large_flow,
)
from market_service.calculations.substrates.tape import price_bucketed_flow, summarize
from market_service.calculations.substrates.volume_profile import (
    build_volume_profile,
    volume_profile_summary,
)


def _trade(ts, price=100.0, qty=100.0, sell=False):
    return {"ts": ts, "price": price, "qty": qty, "is_buyer_maker": sell}


class TapeMathTests(unittest.TestCase):
    def test_constant_price_has_no_dispersion(self):
        trades = [_trade(i, 65_000.01, 0.1) for i in range(10_000)]
        result = summarize(trades)
        self.assertEqual(result["vwap"], 65_000.01)
        self.assertEqual(result["vwap_stddev"], 0.0)

    def test_weighted_population_dispersion_at_large_price_offset(self):
        # 3/4 of the volume at one cent above the first print.
        trades = [_trade(1, 65_000, 1), _trade(2, 65_000.01, 3, sell=True)]
        for order in (trades, list(reversed(trades))):
            result = summarize(order)
            self.assertAlmostEqual(result["vwap"], 65_000.0075, places=10)
            self.assertAlmostEqual(result["vwap_stddev"], math.sqrt(3) * 0.01 / 4, places=10)

    def test_explicit_as_of_includes_boundary_and_excludes_future_even_at_zero(self):
        trades = [_trade(ts) for ts in (0, 1, 1_001, 1_002)]
        self.assertEqual(price_bucketed_flow(trades, window_s=1, now_ts=1_001)[0]["trades"], 2)
        self.assertEqual(price_bucketed_flow(trades, now_ts=0)[0]["trades"], 1)
        self.assertEqual(price_bucketed_flow(trades)[0]["trades"], 4)


class PrintWindowTests(unittest.TestCase):
    def test_tier_and_aggression_use_same_millisecond_boundaries(self):
        trades = [
            _trade(699_999, sell=True), _trade(700_000), _trade(700_001),
            _trade(1_000_000, sell=True), _trade(1_000_001, sell=True),
        ]
        flow = tiered_large_flow(trades, now_ms=1_000_000)["flow_5min"]
        aggression = seller_aggression_classify(trades, now_ms=1_000_000)
        self.assertEqual((flow["large_buy_n"], flow["large_sell_n"]), (2, 1))
        self.assertEqual((aggression["big_buys"], aggression["big_sells"]), (2, 1))
        self.assertEqual(flow["sell_to_buy_ratio"], 0.5)

    def test_round_one_window_total_across_minutes(self):
        trades = [_trade(ts, price=1.004, qty=100) for ts in (60_000, 120_000)]
        self.assertEqual(tiered_large_flow(trades)["flow_5min"]["large_buy_usd"], 201.0)

    def test_notional_rounding_is_independent_of_decimal_context(self):
        trades = [_trade(1, price=100.004, qty=100), _trade(2, price=1, qty=100, sell=True)]
        with localcontext(prec=3, rounding=ROUND_UP):
            flow = tiered_large_flow(trades)["flow_5min"]
        self.assertEqual(flow["large_buy_usd"], 10_000.0)
        self.assertEqual(flow["sell_to_buy_ratio"], 0.01)

    def test_undefined_and_sub_dollar_buy_denominators(self):
        sells = [_trade(1, price=1, qty=10, sell=True)]
        self.assertIsNone(tiered_large_flow(sells)["flow_5min"]["sell_to_buy_ratio"])
        flow = tiered_large_flow([*sells, _trade(2, price=1, qty=0.25)])["flow_5min"]
        self.assertEqual(flow["sell_to_buy_ratio"], 40.0)

    def test_single_pass_iterators_can_be_replayed_across_horizons(self):
        trades = [_trade(1, sell=True), _trade(600_000)]
        for fn in (tiered_large_flow, seller_aggression_classify, multi_window_aggression):
            for now in (None, 600_000):
                with self.subTest(fn=fn.__name__, now=now):
                    self.assertEqual(fn(iter(trades), now_ms=now), fn(trades, now_ms=now))


class BookAndProfileTests(unittest.TestCase):
    def test_nearest_bids_first_before_capping(self):
        bids = [(94, 90), (99, 10), (100, 20), (98, 30), (101, 50)]
        result = absorption_ladder(iter(bids), 100, count=2)
        self.assertEqual([(row["price"], row["cum_qty"]) for row in result], [(99, 10), (98, 40)])

    def test_ask_edges_are_half_open_with_inclusive_final_start(self):
        asks = [(10, 1), (10.05, 2), (10.10, 3), (10.15, 4)]
        result = ask_wall_ladder(asks, 10.0, hi_limit=10.1, step=0.05)
        self.assertEqual([zone["qty"] for zone in result["zones"]], [1, 2, 3])
        self.assertEqual(result["total_qty"], 6)
        self.assertEqual(result["zones"][-1]["hi"], 10.15)
        self.assertEqual(len(ask_wall_ladder([], 65_000.0)["zones"]), 61)

    def test_ask_boundaries_are_independent_of_decimal_context(self):
        with localcontext(prec=3, rounding=ROUND_UP):
            result = ask_wall_ladder([(65_000.05, 1)], 65_000.0)
        self.assertEqual(len(result["zones"]), 61)
        self.assertEqual(result["zones"][1]["qty"], 1)

    def test_high_volume_nodes_are_the_top_decile_including_boundary_ties(self):
        examples = [
            ([1], [100]),
            ([1, 3, 2], [101]),
            (list(range(1, 11)), [109]),
            (list(range(1, 20)), [118]),
            (list(range(1, 18)) + [18, 18, 20], [117, 118, 119]),
        ]
        for quantities, expected in examples:
            with self.subTest(quantities=quantities):
                trades = [_trade(i, price=100 + i, qty=q) for i, q in enumerate(quantities)]
                result = volume_profile_summary(build_volume_profile(trades))
                self.assertEqual(result["hvn"], expected)
