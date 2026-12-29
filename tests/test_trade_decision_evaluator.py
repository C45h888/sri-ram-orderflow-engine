"""Golden evaluator tests for the hard-trade-v1 shadow decision pipeline."""

from __future__ import annotations

import json
import unittest

from tests import _trade_decision_fixtures as fx


class EvaluatorGoldenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugin = fx.load_plugin()
        cls.request = {"symbol": "SOLUSDT", "venue": "futures", "horizon": "15m"}

    def _eval(self, payloads, *, request=None, history=None, read_at_ms=fx.BASE_TS):
        request = request or self.request
        snapshot = fx.make_snapshot(
            self.plugin, payloads, read_at_ms=read_at_ms, request=request,
        )
        env = self.plugin.evaluate.evaluate(snapshot, request, history or [])
        return env

    def _snapshot_eval(self, payloads, *, request=None, history=None, read_at_ms=fx.BASE_TS):
        request = request or self.request
        snapshot = fx.make_snapshot(
            self.plugin, payloads, read_at_ms=read_at_ms, request=request,
        )
        return self.plugin.evaluate.evaluate(snapshot, request, history or []), snapshot

    def _assert_stopped(self, env, gate, reason):
        self.assertEqual(env["decision"], "NO_TRADE")
        self.assertIn(reason, env["reason_codes"])
        gate_map = {g["gate"]: g for g in env["gate_results"]}
        self.assertEqual(gate_map[gate]["reason_code"], reason)

    def test_pullback_trade_golden(self):
        env = self._eval(fx.payloads())
        self.assertEqual(env["decision"], "TRADE")
        self.assertEqual(env["regime"], "TREND_UP")
        self.assertEqual(env["location"], "VALUE_MIDPOINT")
        self.assertEqual(env["setup"], "PULLBACK")
        self.assertEqual(env["direction"], "LONG")
        self.assertEqual(env["entry_reference"], 149.8)
        self.assertEqual(env["invalidation_price"], 149.39)
        self.assertEqual(env["target_price"], 151.0)
        self.assertAlmostEqual(env["reward_to_risk"], 2.9268, places=4)
        self.assertEqual(env["score"], 94)
        self.assertEqual(env["vetoes"], [])
        self.assertEqual(env["signal_expiry_ms"], fx.BASE_TS + 300_000)
        self.assertTrue(all(g["status"] == "PASS" for g in env["gate_results"]))
        self.assertEqual(env["mode"], "shadow")
        self.assertEqual(env["tool"], "trade_decision_evaluate")
        self.assertEqual(env["tick_version"], "anchors-grid-v1")

    def test_frozen_snapshot_is_byte_identical_on_repeat(self):
        payloads = fx.payloads()
        env1, snapshot = self._snapshot_eval(payloads)
        env2 = self.plugin.evaluate.evaluate(snapshot, self.request, [])
        self.assertEqual(
            json.dumps(env1, sort_keys=True, separators=(",", ":")),
            json.dumps(env2, sort_keys=True, separators=(",", ":")),
        )
        self.assertEqual(env1["decision_id"], env2["decision_id"])
        self.assertEqual(len(env1["decision_id"]), 16)

    def test_admission_refuses_stale_source(self):
        payloads = fx.payloads()
        payloads["analysis.regime"]["computed_at_ms"] = fx.BASE_TS - 999_999
        env = self._eval(payloads)
        self._assert_stopped(env, "DATA_ADMISSION", "SOURCE_STALE")
        self.assertIn("analysis.regime", [g["source"] for g in env["evidence_gaps"]])

    def test_admission_refuses_degraded_source(self):
        payloads = fx.payloads()
        payloads["substrate.tape"]["status"] = "degraded"
        env = self._eval(payloads)
        self._assert_stopped(env, "DATA_ADMISSION", "EVIDENCE_DEGRADED")

    def test_admission_refuses_continuity_proxy_absence(self):
        payloads = fx.payloads()
        payloads["capture_segments"]["committed_received_ts_ms"] = None
        env = self._eval(payloads)
        self._assert_stopped(env, "DATA_ADMISSION", "CONTINUITY_NOT_ATTESTED")

    def test_admission_refuses_liquidity_limit(self):
        payloads = fx.payloads()
        payloads["substrate.tape"]["output.futures_flow.spread_bps"] = 50.0
        env = self._eval(payloads)
        self._assert_stopped(env, "DATA_ADMISSION", "LIQUIDITY_NOT_ADMITTED")

    def test_admission_refuses_tick_unavailable(self):
        payloads = fx.payloads()
        payloads["substrate.anchors"]["output.tick_size"] = 0
        env = self._eval(payloads)
        self._assert_stopped(env, "DATA_ADMISSION", "TICK_UNAVAILABLE")

    def test_regime_no_trade_mapping_refuses(self):
        payloads = fx.payloads()
        payloads["analysis.regime"]["output.verdict"] = "TRAP-LONG (smart money fading retail longs)"
        env = self._eval(payloads)
        self._assert_stopped(env, "REGIME", "REGIME_NO_TRADE")
        self.assertEqual(env["regime"], "NO_TRADE")

    def test_location_no_mans_land_refuses(self):
        payloads = fx.payloads()
        payloads["substrate.tape"]["output.futures_flow.last_price"] = 150.00
        env = self._eval(payloads)
        self._assert_stopped(env, "LOCATION", "LOCATION_NO_MANS_LAND")
        self.assertEqual(env["location"], "NO_MANS_LAND")

    def test_setup_none_refuses(self):
        payloads = fx.payloads()
        payloads["analysis.regime"]["output.verdict"] = "MIXED"
        payloads["substrate.tape"]["output.futures_flow.last_price"] = 150.00
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.poc"] = 150.00
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.val"] = 149.00
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.vah"] = 151.00
        payloads["substrate.density"]["output.fut_keystone.keystone"] = 149.50
        payloads["substrate.density"]["output.fut_top_density_bids[0].price"] = 149.50
        payloads["analysis.wall_migration"]["output.walls"] = {"149.50": 50000.0}
        payloads["analysis.floor_ledger"]["output.entry.top1"] = 149.50
        env = self._eval(payloads)
        self.assertEqual(env["decision"], "NO_TRADE")
        self.assertEqual(env["location"], "VALUE_MIDPOINT")
        self.assertEqual(env["reason_codes"][0], "SETUP_NONE")

    def test_chase_limit_expired_refuses(self):
        payloads = fx.payloads()
        payloads["substrate.tape"]["output.futures_flow.last_price"] = 155.00
        env = self._eval(payloads)
        self._assert_stopped(env, "SETUP_SELECTION", "CHASE_LIMIT_EXCEEDED")

    def test_pullback_wait_path(self):
        payloads = fx.payloads()
        payloads["substrate.tape"]["output.futures_flow.buy_share"] = 0.40
        payloads["substrate.tape"]["output.futures_flow.cvd"] = -1.0
        payloads["substrate.ofi_windows"]["output.last"] = [-0.2, -0.5]
        env = self._eval(payloads)
        self.assertEqual(env["decision"], "WAIT")
        self.assertEqual(env["setup"], "PULLBACK")
        self.assertEqual(env["direction"], "LONG")
        self.assertIsNone(env["score"])
        self.assertEqual(env["reason_codes"], ["TRIGGER_ABSENT"])
        self.assertEqual(env["signal_expiry_ms"], fx.BASE_TS + 300_000)
        gate_map = {g["gate"]: g for g in env["gate_results"]}
        self.assertEqual(gate_map["TRIGGER"]["status"], "WAIT")
        self.assertEqual(gate_map["RISK_APPROVAL"]["status"], "SKIP")

    def _breakout_payloads(self):
        payloads = fx.payloads()
        payloads["substrate.tape"]["output.futures_flow.last_price"] = 150.50
        payloads["substrate.tape"]["output.futures_flow.vwap"] = 149.80
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.poc"] = 149.90
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.vah"] = 150.20
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.val"] = 149.60
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.high"] = 151.50
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.low"] = 149.50
        return payloads

    def test_breakout_trade_path(self):
        payloads = self._breakout_payloads()
        env = self._eval(payloads)
        self.assertEqual(env["decision"], "TRADE")
        self.assertEqual(env["setup"], "BREAKOUT")
        self.assertEqual(env["direction"], "LONG")
        self.assertEqual(env["location"], "PREMIUM")
        self.assertEqual(env["target_price"], 151.50)

    def test_breakout_wait_path(self):
        payloads = self._breakout_payloads()
        payloads["substrate.tape"]["output.futures_flow.buy_share"] = 0.50
        payloads["substrate.tape"]["output.futures_flow.cvd"] = 0.0
        env = self._eval(payloads)
        self.assertEqual(env["decision"], "WAIT")
        self.assertEqual(env["setup"], "BREAKOUT")
        self.assertEqual(env["reason_codes"], ["TRIGGER_ABSENT"])

    def _fade_payloads(self):
        payloads = fx.payloads()
        payloads["analysis.regime"]["output.verdict"] = "CHOP / RANGE"
        payloads["analysis.stage"]["output.stage"] = "TRANSITION / UNCLEAR"
        payloads["analysis.demand"]["output.verdict"] = "MIXED-ABSORPTION (no clear direction)"
        payloads["substrate.tape"]["output.futures_flow.last_price"] = 151.00
        payloads["substrate.tape"]["output.futures_flow.vwap"] = 149.00
        payloads["substrate.tape"]["output.futures_flow.buy_share"] = 0.48
        payloads["substrate.tape"]["output.futures_flow.cvd"] = -1.0
        payloads["substrate.ofi_windows"]["output.last"] = [0.2, 0.5]
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.poc"] = 149.00
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.val"] = 146.00
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.vah"] = 151.00
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.high"] = 151.80
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.low"] = 146.00
        return payloads

    def test_fade_trade_boundary_score_75(self):
        env = self._eval(self._fade_payloads())
        self.assertEqual(env["decision"], "TRADE")
        self.assertEqual(env["setup"], "FADE")
        self.assertEqual(env["direction"], "SHORT")
        self.assertEqual(env["location"], "VALUE_EDGE")
        self.assertEqual(env["score"], 75)
        self.assertEqual(env["vetoes"], [])
        self.assertEqual(env["target_price"], 149.00)

    def test_fade_wait_path(self):
        payloads = self._fade_payloads()
        payloads["substrate.tape"]["output.futures_flow.buy_share"] = 0.55
        payloads["substrate.tape"]["output.futures_flow.cvd"] = 1.0
        env = self._eval(payloads)
        self.assertEqual(env["decision"], "WAIT")
        self.assertEqual(env["setup"], "FADE")
        self.assertEqual(env["direction"], "SHORT")
        self.assertEqual(env["reason_codes"], ["TRIGGER_ABSENT"])

    def test_score_below_threshold_refuses(self):
        payloads = self._fade_payloads()
        # Remove flow confirmation while keeping the absorption trigger.
        payloads["substrate.tape"]["output.futures_flow.buy_share"] = 0.48
        payloads["substrate.tape"]["output.futures_flow.cvd"] = -1.0
        payloads["substrate.absorption"]["output.absorption"] = [{
            "detector_version": "absorption-v1", "side": "ask",
        }]
        payloads["analysis.regime"]["output.verdict"] = "CHOP / RANGE"
        # A lower score path: fade at VALUE_MIDPOINT is rejected by setup choice;
        # use pullback in a trend with weak flow/trigger quality instead.
        payloads = fx.payloads()
        payloads["analysis.demand"]["output.verdict"] = "MIXED-ABSORPTION (no clear direction)"
        payloads["substrate.tape"]["output.futures_flow.buy_share"] = 0.40
        payloads["substrate.tape"]["output.futures_flow.cvd"] = -1.0
        payloads["substrate.ofi_windows"]["output.last"] = [-0.5]
        payloads["substrate.absorption"]["output.absorption"] = [{
            "detector_version": "absorption-v1", "side": "bid",
        }]
        env = self._eval(payloads)
        self.assertEqual(env["decision"], "NO_TRADE")
        self.assertEqual(env["reason_codes"], ["SCORE_BELOW_THRESHOLD"])

    def _rr_payloads(self, vah: float):
        payloads = fx.payloads()
        payloads["substrate.technicals"]["output.atr_pct"] = 0.26666666666666666
        payloads["substrate.tape"]["output.futures_flow.last_price"] = 150.00
        payloads["substrate.tape"]["output.futures_flow.vwap"] = 149.60
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.poc"] = 149.80
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.val"] = 149.25
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.vah"] = vah
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.high"] = 151.50
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.low"] = 149.00
        payloads["substrate.density"]["output.fut_keystone.keystone"] = 149.60
        payloads["substrate.density"]["output.fut_top_density_bids[0].price"] = 149.60
        payloads["analysis.wall_migration"]["output.walls"] = {"149.60": 50000.0}
        payloads["analysis.floor_ledger"]["output.entry.top1"] = 149.60
        return payloads

    def test_reward_to_risk_exactly_minimum_passes(self):
        env = self._eval(self._rr_payloads(150.75))
        self.assertEqual(env["decision"], "TRADE")
        self.assertEqual(env["reward_to_risk"], 1.5)
        self.assertEqual(env["invalidation_price"], 149.50)

    def test_reward_to_risk_below_minimum_refuses(self):
        env = self._eval(self._rr_payloads(150.74))
        self._assert_stopped(env, "RISK_APPROVAL", "REWARD_TO_RISK_BELOW_MIN")
        self.assertLess(env["reward_to_risk"], 1.5)

    def test_target_unavailable_refuses(self):
        payloads = fx.payloads()
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.vah"] = 149.80
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.poc"] = 149.70
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.high"] = 149.80
        payloads["substrate.volume_profile"]["output.fut_volume_profile.summary.val"] = 149.00
        payloads["substrate.density"]["output.fut_keystone.keystone"] = 149.50
        payloads["substrate.density"]["output.fut_top_density_bids[0].price"] = 149.50
        payloads["analysis.wall_migration"]["output.walls"] = {"149.50": 50000.0}
        payloads["analysis.floor_ledger"]["output.entry.top1"] = 149.50
        payloads["substrate.tape"]["output.futures_flow.vwap"] = 149.50
        env = self._eval(payloads)
        self._assert_stopped(env, "RISK_APPROVAL", "TARGET_UNAVAILABLE")

    def test_expiry_per_horizon(self):
        for horizon, expected in (("15m", 300_000), ("1h", 1_200_000), ("4h", 3_600_000)):
            with self.subTest(horizon=horizon):
                request = {"symbol": "SOLUSDT", "venue": "futures", "horizon": horizon}
                env = self._eval(fx.payloads(fx.BASE_TS, horizon), request=request)
                self.assertEqual(env["decision"], "TRADE")
                self.assertEqual(env["signal_expiry_ms"], fx.BASE_TS + expected)

    def test_unknown_vocabulary_refuses_with_unmapped(self):
        cases = (
            ("analysis.regime", "output.verdict", "FUTURE-REGIME", "REGIME_UNMAPPED"),
            ("analysis.stage", "output.stage", "UNKNOWN-STAGE", "STAGE_UNMAPPED"),
            ("analysis.demand", "output.verdict", "UNKNOWN-DEMAND", "DEMAND_UNMAPPED"),
            ("analysis.liquidation", "output.signal", "UNKNOWN-LIQ", "LIQUIDATION_UNMAPPED"),
            ("analysis.wall_migration", "output.events", [{"event": "unknown_event"}], "WALL_MIGRATION_UNMAPPED"),
        )
        for source, field, value, reason in cases:
            with self.subTest(source=source):
                payloads = fx.payloads()
                payloads[source][field] = value
                env = self._eval(payloads)
                self.assertEqual(env["decision"], "NO_TRADE")
                self.assertEqual(env["reason_codes"][0], reason)

    def test_unknown_absorption_vocabulary_refuses(self):
        payloads = fx.payloads()
        payloads["substrate.absorption"]["output.absorption"] = [{
            "detector_version": "absorption-v9", "side": "bid",
        }]
        env = self._eval(payloads)
        self._assert_stopped(env, "REGIME", "ABSORPTION_UNMAPPED")

    def test_reentry_cooldown_veto_from_history(self):
        payloads = fx.payloads()
        history = [{
            "decision_id": "feedfacefeedface",
            "timestamp": fx.BASE_TS - 60_000,
            "symbol": "SOLUSDT", "venue": "futures",
            "snapshot_id": "other-snapshot",
            "setup": "PULLBACK", "direction": "LONG",
            "gate_results": [
                {"gate": name, "status": "PASS", "reason_code": None}
                for name in self.plugin.contracts.GATE_NAMES
            ],
            "vetoes": [],
        }]
        env = self._eval(payloads, history=history)
        self.assertEqual(env["decision"], "NO_TRADE")
        self.assertEqual(env["vetoes"], ["REENTRY_COOLDOWN"])
        self.assertEqual(env["reason_codes"], ["VETOED"])

    def test_funding_crowding_veto(self):
        payloads = fx.payloads()
        payloads["analysis.regime"]["output.funding_rate"] = 0.001
        env = self._eval(payloads)
        self.assertEqual(env["decision"], "NO_TRADE")
        self.assertEqual(env["vetoes"], ["FUNDING_CROWDING"])

    def test_venue_spot_is_refused_at_admission_scope(self):
        request = {"symbol": "SOLUSDT", "venue": "spot", "horizon": "15m"}
        payloads = fx.payloads()
        snapshot = fx.make_snapshot(self.plugin, payloads, request=request)
        for record in snapshot["sources"]:
            record["status"] = "error"
            record["payload"] = None
            record["computed_at_ms"] = None
            record["age_ms"] = None
            if record["source"] in ("micro.status", "capture_segments"):
                record["reason"] = "EVIDENCE_EMPTY"
            else:
                record["reason"] = "SCOPE_MISMATCH"
        env = self.plugin.evaluate.evaluate(snapshot, request, [])
        self.assertEqual(env["decision"], "NO_TRADE")
        self.assertIn("SCOPE_MISMATCH", env["reason_codes"])


if __name__ == "__main__":
    unittest.main()
