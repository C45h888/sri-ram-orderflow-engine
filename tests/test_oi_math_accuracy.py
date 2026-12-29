"""Known answers for row-aligned OI history and long-contract attribution."""

import json
import unittest

from market_service.calculations.substrates import positioning


def _history():
    return [
        {"timestamp": 1_700_000_000_000, "sumOpenInterest": "10", "sumOpenInterestValue": "100"},
        {"timestamp": "1700000300000", "sum_open_interest": 20},
        {"timestamp": 1_700_000_600_000, "sum_open_interest_value": "900"},
        {"timestamp": 1_700_000_900_000, "sum_open_interest": 25, "sum_open_interest_value": 500},
    ]


class OiMathTests(unittest.TestCase):
    def test_one_slot_per_source_bar_even_with_different_missing_fields(self):
        result = positioning.oi_metrics(None, _history(), None, None)
        self.assertEqual(result["bars_available"], 3)
        implied = result["implied_value"]
        self.assertEqual(
            [(r["bucket"], r["oi"], r["oi_value"], r["implied_per_contract"])
             for r in implied["bars"]],
            [(1_700_000_000_000, 10, 100, 10), (1_700_000_300_000, 20, None, None),
             (1_700_000_600_000, None, 900, None), (1_700_000_900_000, 25, 500, 20)],
        )
        self.assertEqual(implied["implied_per_contract_change_pct"], 100.0)

    def test_missing_final_observation_is_not_replaced_by_a_prior_value(self):
        rows = [{"bucket": 1, "oi": 2, "oi_value": 8},
                {"bucket": 2, "oi": 3, "oi_value": None}]
        result = positioning.oi_implied_value(rows)
        self.assertIsNone(result["bars"][-1]["implied_per_contract"])
        self.assertIsNone(result["implied_per_contract_change_pct"])

    def test_zero_and_unavailable_are_distinct(self):
        rows = [
            {"timestamp": 0, "sumOpenInterest": 1, "sumOpenInterestValue": 4},
            {"sumOpenInterest": 0, "sumOpenInterestValue": 0},
            {"timestamp": True, "sumOpenInterest": 4, "sumOpenInterestValue": 0},
        ]
        result = positioning.oi_metrics({"open_interest": "0"}, rows, None, None)
        self.assertEqual(result["raw_open_interest"], 0)
        implied = result["implied_value"]
        first, zero, last = implied["bars"]
        self.assertEqual(first["bucket"], 0)
        self.assertIsNone(zero["bucket"])
        self.assertEqual((zero["oi"], zero["oi_value"]), (0, 0))
        self.assertIsNone(zero["implied_per_contract"])
        self.assertIsNone(last["bucket"])
        self.assertEqual(last["implied_per_contract"], 0)
        self.assertEqual(implied["implied_per_contract_change_pct"], -100)

    def test_no_nonfinite_or_boolean_observations(self):
        for invalid in (True, "NaN", float("inf"), "bad"):
            with self.subTest(invalid=invalid):
                rows = [{"sum_open_interest": invalid, "sum_open_interest_value": invalid}]
                result = positioning.oi_metrics({"open_interest": invalid}, rows, None, None)
                self.assertIsNone(result["raw_open_interest"])
                self.assertEqual(result["bars_available"], 0)
                bar = result["implied_value"]["bars"][0]
                self.assertIsNone(bar["oi"])
                self.assertIsNone(bar["oi_value"])
                json.dumps(result, allow_nan=False)

    def test_one_hour_requires_a_contiguous_trailing_hour_of_counts(self):
        rows = [{"timestamp": 1_700_000_000_000 + i * 300_000,
                 "sum_open_interest": i} for i in range(14)]
        result = positioning.oi_metrics(None, rows, None, None)
        self.assertEqual(result["inflow_outflow"]["1h"], {"change": 12, "change_pct": 1200})
        self.assertEqual(len(result["implied_value"]["bars"]), 8)
        for modified in ({"timestamp": rows[4]["timestamp"]}, {"sum_open_interest": None}, {}):
            broken = rows.copy()
            if modified:
                broken[5] = {**rows[5], **modified}
            else:
                del broken[5]
            self.assertNotIn("1h", positioning.oi_metrics(None, broken, None, None)["inflow_outflow"])

    def test_level_plus_share_effect_equals_long_change(self):
        prior = positioning.oi_weighted_contracts(100, 0.5, None)
        for oi, share, expected in ((100, 0.6, (0, 10)), (120, 0.5, (10, 0)),
                                    (120, 0.6, (12, 10)), (80, 0.4, (-8, -10))):
            with self.subTest(oi=oi, share=share):
                current = positioning.oi_weighted_contracts(oi, share, None)
                out = positioning.oi_long_short_decomposition(current, prior)
                self.assertEqual((out["level_effect"], out["ratio_effect"]), expected)
                self.assertEqual(out["level_effect"] + out["ratio_effect"], out["d_long"])


class OiAdapterParityTests(unittest.TestCase):
    def test_resident_and_composition_receive_identical_string_number_metrics(self):
        from market_service.calculations.composition import _adapt_oi
        from market_service.substrate_worker.oi_worker import OiWorker

        evidence = {"futures": {
            "open_interest": {"open_interest": "120.0"}, "oi_history": _history(),
            "top_ls": [{"long_account": "0.6"}], "global_ls": [{"longAccount": "0.5"}],
        }}
        adapter = _adapt_oi(evidence, depth=20)
        worker = OiWorker.__new__(OiWorker).compute(evidence, depth=20)
        self.assertIsNone(worker.pop("oi_decomposition"))
        self.assertEqual(adapter, worker)
        self.assertEqual(adapter["weighted_contracts"]["top_long_contracts"], 72)
        self.assertEqual(adapter["weighted_contracts"]["global_short_contracts"], 60)
        self.assertIsNone(adapter["implied_value"]["bars"][1]["implied_per_contract"])
