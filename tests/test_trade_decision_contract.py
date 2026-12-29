"""Contract drift tests: selectors, published vocabularies and spec ownership."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from tests import _trade_decision_fixtures as fx


class SelectorDriftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugin = fx.load_plugin()
        cls.payloads = cls._real_published_payloads()

    @classmethod
    def _real_published_payloads(cls) -> dict[str, dict]:
        from market_service.analysis_worker.demand_worker import DemandWorker
        from market_service.analysis_worker.floor_ledger_worker import FloorLedgerWorker
        from market_service.analysis_worker.liquidation_worker import LiquidationWorker
        from market_service.analysis_worker.regime_worker import RegimeWorker
        from market_service.analysis_worker.stage_worker import StageWorker
        from market_service.analysis_worker.wall_migration_worker import WallMigrationWorker
        from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
        from market_service.runtime.horizons import fold_state_summary, fold_trades, new_fold_state
        from market_service.substrate_worker.absorption_worker import AbsorptionWorker
        from market_service.substrate_worker.anchors_worker import AnchorsWorker
        from market_service.substrate_worker.contracts import SubstrateStatePayload, TriggerDecision
        from market_service.substrate_worker.density_worker import DensityWorker
        from market_service.substrate_worker.ofi_windows_worker import OfiWindowsWorker
        from market_service.substrate_worker.oi_worker import OiWorker
        from market_service.substrate_worker.signals_worker import SignalsWorker
        from market_service.substrate_worker.tape_worker import TapeWorker
        from market_service.substrate_worker.technicals_worker import TechnicalsWorker
        from market_service.substrate_worker.volume_profile_worker import VolumeProfileWorker
        class _Store:
            redis = None

            def substrate_supervisor_key(self, substrate, symbol):
                return f"fake:substrate:{substrate}:{symbol}:supervisor"

            def analysis_supervisor_key(self, analysis, symbol):
                return f"fake:analysis:{analysis}:{symbol}:supervisor"

            def substrate_stream(self, substrate, symbol):
                return f"fake:stream:substrate:{substrate}:{symbol}"

            def raw_stream(self, symbol):
                return f"fake:stream:raw:{symbol}"

            def __getattr__(self, name):
                raise AssertionError(f"worker touched the store during {name}")

        _NoStore = _Store

        ts = fx.BASE_TS
        symbol = "SOLUSDT"

        def state(name, output, *, horizons=None):
            payload = SubstrateStatePayload.create(
                substrate=name, symbol=symbol, output=output,
                trigger=TriggerDecision(fired=True, source="probe"),
                observed_at_ms=ts - 1000, computed_at_ms=ts, horizons=horizons,
            )
            return payload.to_dict()

        trades = [
            {
                "id": i, "ts": ts - (45 - i) * 300_000,
                "price": 148.0 + (i % 7) * 0.03,
                "qty": 2.0 + (i % 3), "is_buyer_maker": (i % 2 == 1),
            }
            for i in range(45)
        ]
        klines = [
            [ts - (45 - i) * 300_000, 148.0 + i * 0.02, 148.2 + i * 0.02,
             147.9 + i * 0.02, 148.1 + i * 0.02, 100.0 + i]
            for i in range(45)
        ]
        book = {
            "bids": [[148.20, 12000.0], [148.15, 9000.0], [148.10, 7000.0]],
            "asks": [[148.32, 11000.0], [148.40, 8000.0], [148.55, 6000.0]],
        }
        tape_flow = {
            "last_price": 149.20, "vwap": 148.80, "cvd": 5.0, "obi": 0.30,
            "buy_sell_ratio": 1.20, "large_trades": [], "buy_share": 0.60,
            "spread_bps": 1.0, "trade_count": 45,
            "buy_notional_usd": 120000.0, "sell_notional_usd": 80000.0,
            "book_bid_notional": 600000.0, "book_ask_notional": 600000.0,
            "book_levels": 20,
        }
        futures_evidence = {
            "observed_at_ms": ts - 1000,
            "order_book": book,
            "trades_normalized": trades,
            "klines": klines,
            "open_interest": {"open_interest": 1000000.0},
            "oi_history": [
                {"sum_open_interest": 990000.0 + i * 1000.0,
                 "sum_open_interest_value": 148000000.0 + i * 148000.0,
                 "timestamp": ts - (14 - i) * 300_000}
                for i in range(14)
            ],
            "funding": {"lastFundingRate": "0.0001"},
            "top_ls": [{"longAccount": 0.45, "longShortRatio": 0.8}],
            "global_ls": [{"long_account": 0.48, "longShortRatio": 0.9}],
            "taker_buy_sell": [{"buy_sell_ratio": 1.1}],
        }
        dependencies = {
            "tape": {"available": True, "output": {
                "spot_flow": {**tape_flow, "buy_share": 0.55},
                "futures_flow": tape_flow,
            }},
            "oi": {"available": True, "output": {
                "raw_open_interest": 1000000.0,
                "weighted_contracts": {"top_long_contracts": 500000.0},
                "inflow_outflow": {"5m": {"change_pct": 0.5}, "1h": {"change_pct": 1.0}},
            }},
            "density": {"available": True, "output": {
                "fut_top_density_bids": [{"price": 148.15, "window_qty": 12000.0}],
                "fut_keystone": {"keystone": 148.15},
            }},
            "migration": {"available": True, "output": {
                "hourly_keystone_migration": {"hourly": [{"migration": "UP"}]},
            }},
            "delta": {"available": True, "output": {"tbr_last_pct": 0.55}},
        }
        evidence = {
            "observed_at_ms": ts - 1000,
            "fetch_window_ms": 900_000,
            "futures": futures_evidence,
            "spot": {"order_book": book, "trades_normalized": trades},
            "substrate_dependencies": dependencies,
            "own_last_output": {},
            "horizons": {"4h": {"futures": {"trades_normalized": trades}}},
        }
        payloads: dict[str, dict] = {}
        payloads["analysis.regime"] = state("regime", RegimeWorker(_NoStore(), symbol=symbol).compute(evidence, 20))
        payloads["analysis.stage"] = state("stage", StageWorker(_NoStore(), symbol=symbol).compute(evidence, 20))
        payloads["analysis.demand"] = state("demand", DemandWorker(_NoStore(), symbol=symbol).compute(evidence, 20))
        payloads["analysis.liquidation"] = state(
            "liquidation", LiquidationWorker(_NoStore(), symbol=symbol).compute(evidence, 20))
        payloads["analysis.floor_ledger"] = state(
            "floor_ledger", FloorLedgerWorker(_NoStore(), symbol=symbol).compute(evidence, 20))
        payloads["analysis.wall_migration"] = state(
            "wall_migration", WallMigrationWorker(_NoStore(), symbol=symbol).compute(evidence, 20))
        tape_worker = TapeWorker(_NoStore(), symbol=symbol)
        tape_out = tape_worker.compute(evidence, 20)
        payloads["substrate.tape"] = state(
            "tape", tape_out,
            horizons={"1h": {"output": {}, "fold": {}}, "4h": {"output": {}, "fold": {}}},
        )
        payloads["substrate.volume_profile"] = state(
            "volume_profile", VolumeProfileWorker(_NoStore(), symbol=symbol).compute(evidence, 20))
        density_worker = DensityWorker(_NoStore(), symbol=symbol)
        density_out = density_worker.compute(evidence, 20)
        density_hz = density_out.pop("horizons", {})
        payloads["substrate.density"] = state(
            "density", density_out,
            horizons={"4h": {"output": density_hz.get("4h") or {}, "fold": {}}},
        )
        technicals_worker = TechnicalsWorker(_NoStore(), symbol=symbol)
        for hz in technicals_worker.horizons:
            state_fold = new_fold_state(hz)
            fold_trades(state_fold, trades, "futures")
            technicals_worker._horizon_folds[hz] = state_fold
        technicals_out = technicals_worker.compute(evidence, 20)
        technicals_hz = technicals_out.pop("horizons", {})
        payloads["substrate.technicals"] = state(
            "technicals", technicals_out,
            horizons={
                hz: {"output": technicals_hz.get(hz) or {},
                     "fold": fold_state_summary(technicals_worker._horizon_folds[hz])}
                for hz in technicals_worker.horizons
            },
        )
        previous = BestQuoteState(
            symbol=symbol, venue="futures", update_id=0,
            exchange_ts_ms=ts - 2000, received_ts_ms=ts - 2000,
            bid_price=148.2, bid_qty=100.0, ask_price=148.3, ask_qty=100.0,
        )
        current = BestQuoteState(
            symbol=symbol, venue="futures", update_id=1,
            exchange_ts_ms=ts - 1000, received_ts_ms=ts - 1000,
            bid_price=148.21, bid_qty=102.0, ask_price=148.31, ask_qty=100.0,
        )
        event = OrderBookEvent(previous=previous, current=current, contribution=0.1).to_dict()
        payloads["substrate.absorption"] = state(
            "absorption",
            AbsorptionWorker(_NoStore(), symbol=symbol, ws_venue="futures").compute(
                {"event_payloads": [event, event]}, 20),
        )
        ofi_rows = [
            {"symbol": symbol, "venue": "futures", "depth_estimator": "ofi-depth-v1",
             "schema_version": 1, "start_ts_ms": ts - 2000, "end_ts_ms": ts - 1000,
             "ofi": 0.5, "average_depth": 100.0, "mid_start": 148.2, "mid_end": 148.25,
             "quality": "exact_feed", "event_count": 1},
            {"symbol": symbol, "venue": "futures", "depth_estimator": "ofi-depth-v1",
             "schema_version": 1, "start_ts_ms": ts - 1000, "end_ts_ms": ts,
             "ofi": -0.2, "average_depth": 110.0, "mid_start": 148.25, "mid_end": 148.22,
             "quality": "exact_feed", "event_count": 1},
        ]
        payloads["substrate.ofi_windows"] = state(
            "ofi_windows",
            OfiWindowsWorker(_NoStore(), symbol=symbol).compute(
                {"ofi_rows": ofi_rows, "micro_status": {"ofi_interval_seconds": 1.0}}, 20),
        )
        payloads["substrate.signals"] = state(
            "signals",
            SignalsWorker(_NoStore(), symbol=symbol).compute(
                {"futures": futures_evidence, "substrate_dependencies": dependencies}, 20),
        )
        payloads["substrate.oi"] = state(
            "oi", OiWorker(_NoStore(), symbol=symbol).compute(evidence, 20))
        payloads["substrate.anchors"] = state(
            "anchors", AnchorsWorker(_NoStore(), symbol=symbol).compute(evidence, 20))
        payloads["micro.status"] = {
            "symbol": symbol, "venue": "futures", "state": "running",
            "updated_at_ms": ts - 1000, "sequence_gaps": 0, "reconnects": 0,
            "last_update_id": 12345, "error": None,
            "ofi_interval_seconds": 1.0, "schema_version": 1,
        }
        payloads["capture_segments"] = {
            "symbol": symbol, "venue": "futures", "segment_id": "seg-1",
            "segment_seq": 1, "state": "open",
            "committed_update_id": 12345,
            "committed_exchange_ts_ms": ts - 1000,
            "committed_received_ts_ms": ts - 1000,
            "committed_observer_ms": ts - 1000,
            "committed_at_ms": ts - 1000,
        }
        return payloads

    def test_every_selector_resolves_on_real_published_payloads(self):
        from market_service.runtime import probe
        for horizon in ("15m", "1h", "4h"):
            request = {"symbol": "SOLUSDT", "venue": "futures", "horizon": horizon}
            plan = self.plugin.evidence.build_read_plan(request)
            self.assertEqual(len(plan), 17)
            for source, params in plan:
                with self.subTest(horizon=horizon, source=source):
                    payload = self.payloads[source]
                    if source == "capture_segments":
                        missing = [k for k in self.plugin.evidence.CAPTURE_REQUIRED_KEYS
                                   if k not in payload]
                        self.assertEqual(missing, [])
                        continue
                    fields = params["fields"]
                    self.assertLessEqual(len(fields), 20)
                    selected, omitted, withheld, truncated = probe._select_fields(
                        payload, fields)
                    self.assertEqual(omitted, [])
                    self.assertEqual(withheld, [])
                    self.assertEqual(truncated, [])
                    self.assertEqual(set(selected), set(fields))
                    for field in fields:
                        self.assertIn(field, selected)

    def test_required_capture_columns_are_published_durable_fields(self):
        schema = Path("db/init/001_schema.sql").read_text(encoding="utf-8")
        history = Path("market_service/runtime/history.py").read_text(encoding="utf-8")
        for key in self.plugin.evidence.CAPTURE_REQUIRED_KEYS:
            alternate = key[:-3] if key.endswith("_ms") else key
            self.assertTrue(
                key in schema or key in history or alternate in schema,
                f"{key} is not a published capture_segments field",
            )

    def test_real_payloads_resolve_every_actor_field(self):
        # The selected flat payload maps must contain every field the evaluator
        # reads; the fixture payloads used by other tests mirror these keys.
        for horizon in ("15m", "1h", "4h"):
            fixture = fx.payloads(fx.BASE_TS, horizon)
            request = {"symbol": "SOLUSDT", "venue": "futures", "horizon": horizon}
            for source, params in self.plugin.evidence.build_read_plan(request):
                if source == "capture_segments":
                    continue
                fields = params["fields"]
                for field in fields:
                    with self.subTest(horizon=horizon, source=source, field=field):
                        self.assertIn(field, fixture[source])


class VocabularyDriftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugin = fx.load_plugin()
        cls.s = cls.plugin.strategy_v1

    def _regime(self, **overrides):
        from market_service.analysis.regime import regime_verdict
        flow = {
            "last_price": 100.0, "vwap": 100.0, "cvd": 0.0, "obi": 0.0,
            "buy_sell_ratio": 1.0, "large_trades": [],
        }
        flow.update(overrides.pop("flow", {}))
        futures = {
            "flow": flow,
            "open_interest": {},
            "funding": {},
            "mark_price": {},
            "long_short_ratio": None,
            "top_long_short_accounts": None,
        }
        futures.update(overrides)
        return regime_verdict({"futures": futures})[0]

    def test_every_reachable_regime_verdict_maps_to_a_closed_class(self):
        cases = [
            {"flow": {"last_price": 101.0, "cvd": 5.0}},
            {"flow": {"last_price": 99.0, "cvd": -5.0}},
            {"flow": {"last_price": 99.0, "cvd": 0.0},
             "funding": {"lastFundingRate": 0.0001},
             "long_short_ratio": {"long_short_ratio": 2.0, "long_account": 0.67},
             "top_long_short_accounts": {"long_short_ratio": 1.0}},
            {"flow": {"last_price": 101.0, "cvd": -1.0},
             "long_short_ratio": {"long_short_ratio": 0.5, "long_account": 0.33},
             "top_long_short_accounts": {"long_short_ratio": 1.0}},
            {"flow": {"last_price": 101.0, "cvd": -1.0},
             "funding": {"lastFundingRate": 0.001}},
            {"flow": {"last_price": 99.0, "cvd": 1.0},
             "funding": {"lastFundingRate": -0.001}},
            {"flow": {"last_price": 100.0, "obi": 0.3}},
            {"flow": {"last_price": 100.0}},
            {"flow": {"last_price": 101.0}},
            {"flow": {"last_price": 99.0}},
        ]
        seen = set()
        for case in cases:
            verdict = self._regime(**case)
            seen.add(verdict)
            cls, err = self.s.map_regime(verdict)
            self.assertIsNone(err, verdict)
            self.assertIn(cls, self.plugin.contracts.REGIME_CLASSES)
        self.assertGreaterEqual(len(seen), 10)
        # Every mapping target is a closed contract class and every source
        # string in the mapping is explicitly represented or refused.
        for value, cls in self.s.REGIME_VERDICT_MAP.items():
            self.assertIn(cls, self.plugin.contracts.REGIME_CLASSES, value)
        cls, err = self.s.map_regime("NOT-A-PUBLISHED-VERDICT")
        self.assertIsNone(cls)
        self.assertEqual(err, "REGIME_UNMAPPED")

    def test_all_published_vocabulary_maps_are_closed(self):
        from market_service.analysis.demand import demand_verdict
        from market_service.analysis.stage import infer_stage

        for cls in self.s.STAGE_VERDICT_MAP.values():
            self.assertIn(cls, self.plugin.contracts.STAGE_CLASSES)
        for cls in self.s.DEMAND_VERDICT_MAP.values():
            self.assertIn(cls, self.plugin.contracts.DEMAND_CLASSES)
        for cls in self.s.LIQUIDATION_SIGNAL_MAP.values():
            self.assertIn(cls, self.plugin.contracts.LIQUIDATION_CLASSES)
        for cls in self.s.ABSORPTION_DETECTOR_MAP.values():
            self.assertIn(cls, self.plugin.contracts.ABSORPTION_CLASSES)
        for cls in self.s.WALL_MIGRATION_EVENT_MAP.values():
            self.assertIn(cls, self.plugin.contracts.WALL_MIGRATION_CLASSES)

        # Outputs of the real pure functions map or refuse explicitly.
        base_stage = infer_stage(0.0, 0.0, 55.0, 0, 0)["stage"]
        for kwargs in (
            {"px_chg_4h": 0.0, "oi_chg_4h": 0.0, "up_pct_4h": 55.0,
             "up_steps": 0, "down_steps": 0},
            {"px_chg_4h": 2.0, "oi_chg_4h": 1.0, "up_pct_4h": 60.0,
             "up_steps": 2, "down_steps": 0},
            {"px_chg_4h": -0.8, "oi_chg_4h": 1.0, "up_pct_4h": 40.0,
             "up_steps": 0, "down_steps": 2},
            {"px_chg_4h": -2.0, "oi_chg_4h": 1.0, "up_pct_4h": 40.0,
             "up_steps": 0, "down_steps": 2},
            {"px_chg_4h": 0.0, "oi_chg_4h": 0.0, "up_pct_4h": 55.0,
             "up_steps": 0, "down_steps": 0, "distribution_clusters": 5.0,
             "absorption_clusters": 1.0},
        ):
            stage = infer_stage(**kwargs)["stage"]
            mapped, err = self.s.map_stage(stage)
            self.assertIsNone(err, stage)
            self.assertIn(mapped, self.plugin.contracts.STAGE_CLASSES)
        mapped, err = self.s.map_stage(base_stage)
        self.assertIsNone(err)
        self.assertEqual(self.s.map_stage("NEW-STAGE"), (None, "STAGE_UNMAPPED"))

        dx = {
            "spot": {"cvd": 1.0, "buy_share": 0.7},
            "futures": {"cvd": 1.0, "buy_share": 0.7, "mark_price": None},
            "derivs": {
                "oi": 1000.0, "oi_change_pct": 1.0, "oi_trend": "rising",
                "funding": 0.0001, "long_pct": 0.45, "top_long_pct": 0.45,
                "taker_buy_ratio": 1.1,
            },
        }
        verdict, _ = demand_verdict(dx)
        mapped, err = self.s.map_demand(verdict)
        self.assertIsNone(err, verdict)
        self.assertIn(mapped, self.plugin.contracts.DEMAND_CLASSES)
        self.assertEqual(self.s.map_demand("NEW-DEMAND"), (None, "DEMAND_UNMAPPED"))
        self.assertEqual(self.s.map_liquidation("NEW-LIQ"), (None, "LIQUIDATION_UNMAPPED"))
        self.assertEqual(
            self.s.map_absorption([{"detector_version": "absorption-v1", "side": "bid"}]),
            (["ABSORPTION_BID"], None),
        )
        self.assertEqual(
            self.s.map_absorption([{"detector_version": "x", "side": "bid"}]),
            (None, "ABSORPTION_UNMAPPED"),
        )
        self.assertEqual(
            self.s.map_wall_migration_events([{"event": "wall_formed"}]),
            (["WALL_FORMED"], None),
        )
        self.assertEqual(
            self.s.map_wall_migration_events([{"event": "x"}]),
            (None, "WALL_MIGRATION_UNMAPPED"),
        )


class SpecOwnershipTests(unittest.TestCase):
    def test_spec_names_the_parameter_owner_and_restates_no_threshold(self):
        path = Path("docs/TRADE_DECISION_SPEC.md")
        self.assertTrue(path.is_file())
        text = path.read_text(encoding="utf-8")
        self.assertIn("CURRENT", text)
        self.assertIn("hermes/plugins/trade_decision/strategy_v1.py", text)
        self.assertIn("shadow", text.lower())
        self.assertIn("capture_segments", text)
        self.assertIn("limitation", text.lower())
        for numeric_threshold in (r"\b1\.5\b", r"\b85\b", r"\b75\b",
                                  r"\b1800000\b", r"1_800_000", r"MAX_SPREAD_BPS"):
            self.assertIsNone(re.search(numeric_threshold, text),
                              f"spec duplicates threshold {numeric_threshold}")


if __name__ == "__main__":
    unittest.main()
