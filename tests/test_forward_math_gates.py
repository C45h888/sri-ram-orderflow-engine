"""Forward math gates: independent labels, degenerate fits, same-call probability.

Contract changes pinned here:

* a forward fit is admitted only with at least MIN_OOS_OBSERVATIONS disjoint
  out-of-sample labels — overlapping anchors no longer count as evidence;
* a numerically degenerate fit is refused instead of publishing a zero-width
  band;
* probabilities are returned in the same call, gated by the calibration
  receipt, and are never both present and withheld.
"""

from __future__ import annotations

import importlib.util
import json
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from market_service.market_calculation import (
    FrozenInputs, TapeRow, TapeSlice, TickEvidence, evaluate, freeze_frame,
    frame_from_bytes, frame_to_bytes, parse_request,
)
from market_service.market_calculation.contracts import MAX_RESULT_BYTES, decimal_text
from market_service.market_calculation.forward import (
    MAX_THRESHOLDS, MIN_RESIDUAL_STD_TICKS, build_forward_population,
)
from market_service.market_calculation.operation import RunContext
from market_service.market_calculation.live_tools import (
    FORWARD_ARGUMENTS, FORWARD_HORIZON, FORWARD_MIN_INDEPENDENT_LABELS, FORWARD_WINDOW_MINUTES,
)
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.fitting_route_c import MIN_OOS_OBSERVATIONS
from market_service.microstructure.microprice import mid
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.scenario_inputs import FRAME_CONTEXT_MS, PILOT_LOOKBACK_MS, _proof_lookback_ms
from market_service.runtime.scope import Scope


SCOPE = Scope("SOLUSDT", "futures")
BASE = 1_700_000_000_000
TICK = Decimal("0.01")
STEP_MS = 1_000


def _tape(points: int, *, periodic: bool) -> list[OrderBookEvent]:
    increments = (0, 3, 1, 5, -1, 4, 2, 6, 1, 3, 2)
    previous = BestQuoteState(
        SCOPE.symbol, SCOPE.venue, 0, BASE - 1, BASE + 4,
        TICK * 10_000, Decimal(4), TICK * 10_002, Decimal(2),
    )
    events = []
    for uid in range(1, points + 1):
        offset = uid * STEP_MS
        bid_ticks = 10_000 + (uid % 7 if periodic else increments[uid % len(increments)])
        current = BestQuoteState(
            SCOPE.symbol, SCOPE.venue, uid, BASE + offset, BASE + offset + 5,
            TICK * bid_ticks, Decimal(4 + uid % 5),
            TICK * (bid_ticks + 2 + uid % 3), Decimal(2 + (uid * 3) % 7),
        )
        events.append(OrderBookEvent(previous, current, event_contribution(previous, current),
                                     "exact_feed"))
        previous = current
    return events


def _frame(events: list[OrderBookEvent]):
    read_at = events[-1].current.received_ts_ms + 500
    rows = tuple(TapeRow(event, event.current.received_ts_ms) for event in events)
    return freeze_frame(
        scope=SCOPE, read_at_ms=read_at, start_ms=BASE - 1_000,
        tick=TickEvidence(SCOPE, TICK, "USDT", "fixture", "fixture-tick-v1", BASE - 10_000),
        slices=(TapeSlice("fixture", read_at, "forward-gates-v1", rows),),
        offline_fixture=True,
    )


def _request(operation: str, **fields):
    return parse_request(json.dumps({
        "schema_version": 1, "operation": operation, **SCOPE.to_state(), **fields,
    }).encode("utf-8"))


class IndependentLabelGateTests(unittest.TestCase):
    def test_minimum_has_one_owner(self):
        self.assertEqual(FORWARD_MIN_INDEPENDENT_LABELS, MIN_OOS_OBSERVATIONS)
        self.assertEqual(MIN_OOS_OBSERVATIONS, 30)

    def test_thin_tape_is_refused_for_every_fit_bearing_operation(self):
        frame = _frame(_tape(130, periodic=False))
        for operation, fields in (
            ("forward_fit", {"horizon": "5s"}),
            ("forward_distribution", {"horizon": "5s"}),
            ("forward_forecast", {"horizon": "5s"}),
            ("terminal_threshold", {"horizon": "5s",
                                    "thresholds": [{"price": "100.02", "comparison": "gte"}]}),
        ):
            with self.subTest(operation=operation):
                out = evaluate(_request(operation, **fields), frame)
                self.assertEqual(out.status, "insufficient")
                self.assertEqual(out.reason.code, "insufficient_independent_labels")
                self.assertEqual(out.reason.details["required"], 30)
                self.assertLess(out.reason.details["available"], 30)

    def test_adequate_tape_is_admitted(self):
        frame = _frame(_tape(600, periodic=False))
        out = evaluate(_request("forward_fit", horizon="5s"), frame)
        self.assertEqual(out.status, "ok", out.reason)
        self.assertGreaterEqual(out.result["fit"]["split"]["n_oos_nonoverlapping"], 30)

    def test_pinned_live_window_can_satisfy_the_minimum(self):
        self.assertEqual(FORWARD_HORIZON, "30s")
        self.assertEqual(FORWARD_WINDOW_MINUTES, 60)
        for operation in ("forward_fit", "forward_distribution", "forward_forecast",
                          "terminal_threshold"):
            with self.subTest(operation=operation):
                self.assertEqual(FORWARD_ARGUMENTS[operation]["horizon"], "30s")
                self.assertEqual(FORWARD_ARGUMENTS[operation]["lookback_minutes"], 60)

    def test_proof_lookback_covers_the_declared_window(self):
        pilot = _request("ofi_exceedance", target_price="101.005", horizon="15m",
                         interval_seconds=10, fit_window_minutes=20,
                         distribution_lookback_minutes=20)
        forward = _request("forward_fit", horizon="30s", lookback_minutes=60)
        self.assertEqual(_proof_lookback_ms(pilot), PILOT_LOOKBACK_MS + FRAME_CONTEXT_MS)
        self.assertEqual(_proof_lookback_ms(forward), 60 * 60_000 + FRAME_CONTEXT_MS)


class _StubPopulation:
    """Minimal population so the guard is exercised on a chosen fit."""

    def __init__(self, fit) -> None:
        self._fit = fit

    def fit(self, horizon_ms: int):
        return self._fit

    def label_summary(self, horizon_ms: int) -> dict:
        return {"horizon_ms": horizon_ms, "usable": 1}


class DegenerateFitTests(unittest.TestCase):
    @staticmethod
    def _fit():
        frame = _frame(_tape(600, periodic=False))
        ctx = RunContext(FrozenInputs(frame), frame.anchor, {})
        return frame, build_forward_population(ctx, 30).fit(5_000)

    def _evaluate_with(self, fit):
        frame, _ = self._fit()
        with patch("market_service.market_calculation.forward.build_forward_population",
                   return_value=_StubPopulation(fit)):
            return evaluate(_request("forward_fit", horizon="5s"), frame)

    def test_residual_below_the_floor_is_refused(self):
        _, fit = self._fit()
        out = self._evaluate_with(replace(fit, resid_std="0.0000001"))
        self.assertEqual(out.status, "insufficient")
        self.assertEqual(out.reason.code, "degenerate_fit")
        self.assertEqual(out.reason.details["floor_ticks"], decimal_text(MIN_RESIDUAL_STD_TICKS))

    def test_missing_or_unparsable_residual_is_refused(self):
        _, fit = self._fit()
        for residual in (None, "not-a-number"):
            with self.subTest(residual=residual):
                out = self._evaluate_with(replace(fit, resid_std=residual))
                self.assertEqual(out.reason.code, "degenerate_fit")

    def test_rank_deficient_fit_is_refused(self):
        _, fit = self._fit()
        diagnostics = {**fit.numerical_diagnostics, "rank": 0}
        out = self._evaluate_with(replace(fit, numerical_diagnostics=diagnostics))
        self.assertEqual(out.reason.code, "degenerate_fit")

    def test_healthy_fit_passes_the_guard(self):
        _, fit = self._fit()
        out = self._evaluate_with(fit)
        self.assertEqual(out.status, "ok", out.reason)


class SameCallProbabilityTests(unittest.TestCase):
    def test_threshold_probabilities_are_never_both_present_and_withheld(self):
        frame = _frame(_tape(600, periodic=False))
        reference = mid(frame.anchor.current)
        thresholds = [{"price": decimal_text(reference + TICK * (i // 2)),
                       "comparison": "lte" if i % 2 else "gte"} for i in range(MAX_THRESHOLDS)]
        request = _request("terminal_threshold", horizon="5s", thresholds=thresholds)
        out = evaluate(request, frame)
        self.assertEqual(out.status, "ok", out.reason)
        self.assertEqual(out.request["thresholds"], thresholds)
        for index, item in enumerate(out.result["thresholds"]):
            with self.subTest(index=index):
                self.assertEqual(item["calibration"]["comparison"], thresholds[index]["comparison"])
                if item["probability"] is None:
                    self.assertEqual(item["probability_status"], "withheld")
                    self.assertIsInstance(item["probability_reason"], str)
                else:
                    self.assertEqual(item["probability_status"], "model_implied")
                    self.assertEqual(item["calibration"]["status"], "passed")
                    self.assertIsNone(item["probability_reason"])
        encoded = out.to_bytes()
        self.assertLess(len(encoded), MAX_RESULT_BYTES)
        self.assertEqual(
            encoded, evaluate(request, frame_from_bytes(frame_to_bytes(frame))).to_bytes(),
        )


class PluginThresholdArgumentTests(unittest.TestCase):
    @staticmethod
    def _plugin():
        path = Path("hermes/plugins/market/__init__.py")
        spec = importlib.util.spec_from_file_location("market_plugin_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_thresholds_are_accepted_only_for_terminal_threshold(self):
        plugin = self._plugin()
        schema = json.loads(Path("hermes/plugins/market/scenario_schemas.json").read_text())
        spec = next(tool for tool in schema["tools"] if tool["exposed"] == "market_forward")
        base = {"operation": "terminal_threshold", "symbol": "SOLUSDT", "venue": "futures",
                "thresholds": [{"price": "100.02", "comparison": "gte"}]}
        request, error = plugin._normalize_typed_args(spec, base)
        self.assertIsNone(error)
        self.assertEqual(request["thresholds"], [{"price": "100.02", "comparison": "gte"}])
        self.assertEqual(request["horizon"], "30s")
        self.assertEqual(request["lookback_minutes"], 60)

        other = {"operation": "forward_fit", "symbol": "SOLUSDT", "venue": "futures",
                 "thresholds": [{"price": "100.02", "comparison": "gte"}]}
        self.assertEqual(plugin._normalize_typed_args(spec, other)[1], "unknown_scenario_argument")

        malformed = {"operation": "terminal_threshold", "symbol": "SOLUSDT", "venue": "futures",
                     "thresholds": [{"price": "100.02", "comparison": "gt"}]}
        self.assertEqual(plugin._normalize_typed_args(spec, malformed)[1], "invalid_thresholds")

        missing = {"operation": "terminal_threshold", "symbol": "SOLUSDT", "venue": "futures"}
        self.assertEqual(plugin._normalize_typed_args(spec, missing)[1], "invalid_thresholds")


if __name__ == "__main__":
    unittest.main()
