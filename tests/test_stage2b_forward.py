"""Known-answer offline tests for the Stage 2B Route C family."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from decimal import Decimal, localcontext
from unittest.mock import patch

from market_service.market_calculation import (
    OPERATIONS, Exclusion, FrozenInputs, InvalidRequest, TapeRow, TapeSlice, TickEvidence,
    evaluate, frame_from_bytes, frame_to_bytes, freeze_frame, parse_request,
)
from market_service.market_calculation.contracts import MAX_RESULT_BYTES, decimal_text
from market_service.market_calculation.forward import (
    MAX_THRESHOLDS, _CalibrationReceipt, _ReliabilityDesign, _prediction, _probability,
    _reliability_design, _score_reliability, _tail, build_forward_population,
)
from market_service.market_calculation.forward_population import LABEL_VERSION, OBSERVATION_DELAY_MS
from market_service.market_calculation.frame import ARITHMETIC
from market_service.market_calculation.operation import RunContext, failed, insufficient
from market_service.microstructure.contracts import BestQuoteState, ForwardFit, OrderBookEvent
from market_service.microstructure.fitting_route_c import verified_oos_pairs
from market_service.microstructure.microprice import mid
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.scope import Scope

SCOPE = Scope("SOLUSDT", "futures")
BASE = 1_700_000_000_000
TICK = Decimal("0.01")
NATIVE_DELAYS = ((1_000, 250), (5_000, 500), (30_000, 1_000), (60_000, 2_000))


def _quote(uid, offset, bid_ticks):
    return BestQuoteState(
        SCOPE.symbol, SCOPE.venue, uid, BASE + offset, BASE + offset + 5,
        TICK * bid_ticks, Decimal(4 + uid % 5),
        TICK * (bid_ticks + 2 + uid % 3), Decimal(2 + (uid * 3) % 7),
    )


def _events(points, nonexact=()):
    previous = _quote(0, -1, 10_000)
    events = []
    for uid, (offset, bid_ticks) in enumerate(points, start=1):
        current = _quote(uid, offset, bid_ticks)
        events.append(OrderBookEvent(previous, current, event_contribution(previous, current),
                                     "sequence_gap" if uid in nonexact else "exact_feed"))
        previous = current
    return events


def _frame(events, *, exclusions=(), read_offset=None, avail_overrides=None, reverse=False, offline=True):
    read_at = BASE + read_offset if read_offset is not None else events[-1].current.received_ts_ms + 500
    avail_overrides = avail_overrides or {}
    rows = tuple(TapeRow(event, avail_overrides.get(event.current.update_id, event.current.received_ts_ms))
                 for event in (reversed(events) if reverse else events))
    return freeze_frame(
        scope=SCOPE, read_at_ms=read_at, start_ms=BASE - 1_000,
        tick=TickEvidence(SCOPE, TICK, "USDT", "fixture", "fixture-tick-v1", BASE - 10_000),
        slices=(TapeSlice("fixture", read_at, "forward-known-answers-v1", rows),),
        exclusions=exclusions, offline_fixture=offline,
    )


def _varied_frame(n=130, step=1_000):
    increments = (0, 3, 1, 5, -1, 4, 2, 6, 1, 3, 2)
    return _frame(_events([(i * step, 10_000 + increments[i % len(increments)]) for i in range(n)]))


def _population(frame):
    return build_forward_population(RunContext(FrozenInputs(frame), frame.anchor, {}), 30)


def _request(operation, **fields):
    return parse_request(json.dumps({"schema_version": 1, "operation": operation,
                                     **SCOPE.to_state(), **fields}).encode())


class ForwardContractsTests(unittest.TestCase):
    def test_registry_types_horizons_and_bounded_request_echo(self):
        for name in ("forward_features", "forward_pairs", "forward_fit", "forward_distribution",
                     "forward_forecast", "terminal_threshold"):
            self.assertEqual(OPERATIONS[name].name, name)
            self.assertEqual(OPERATIONS[name].max_rows, 20_000)
        clean = _request("terminal_threshold", horizon="60s", thresholds=[
            {"price": "0100.0200", "comparison": "gte"}, {"price": "100.02", "comparison": "lte"},
        ])
        self.assertEqual(clean.to_dict(), {
            "schema_version": 1, "operation": "terminal_threshold", **SCOPE.to_state(),
            "horizon": "60s", "lookback_minutes": 30, "thresholds": [
                {"price": "100.02", "comparison": "gte"}, {"price": "100.02", "comparison": "lte"},
            ],
        })
        item = {"price": "100", "comparison": "gte"}
        cases = (
            ("forward_features", {"horizon": "1s"}, "unknown_field"),
            ("forward_pairs", {"horizon": "15m"}, "unsupported_horizon"),
            ("forward_fit", {"horizon": "1h"}, "unsupported_horizon"),
            ("forward_distribution", {}, "missing_field"),
            ("forward_forecast", {"horizon": "5s", "interval_seconds": 10.0}, "invalid_interval"),
            ("forward_pairs", {"horizon": "1s", "lookback_minutes": True}, "out_of_range"),
            ("terminal_threshold", {"horizon": "60s", "thresholds": [item] * 9}, "invalid_threshold_count"),
            ("terminal_threshold", {"horizon": "60s", "thresholds": [{**item, "price": 100}]}, "invalid_price"),
            ("terminal_threshold", {"horizon": "60s", "thresholds": [{**item, "comparison": "gt"}]}, "invalid_choice"),
            ("terminal_threshold", {"horizon": "60s", "thresholds": [{**item, "kind": "price"}]}, "invalid_threshold"),
        )
        for name, fields, code in cases:
            with self.subTest(name=name, fields=fields):
                with self.assertRaises(InvalidRequest) as exc:
                    _request(name, **fields)
                self.assertEqual(exc.exception.code, code)

    def test_offline_only_and_thin_populations(self):
        events = _events([(0, 10_000)])
        frame = _frame(events)
        self.assertEqual(evaluate(_request("forward_features"), _frame(events, offline=False)).status, "refused")
        self.assertEqual(evaluate(_request("forward_features"), frame).status, "ok")
        self.assertEqual(_population(frame).fit(1_000).status, "insufficient")
        for name in ("forward_pairs", "forward_fit", "forward_distribution", "forward_forecast", "terminal_threshold"):
            with self.subTest(name=name):
                thresholds = {"thresholds": [{"price": "101", "comparison": "gte"}]} if name == "terminal_threshold" else {}
                out = evaluate(_request(name, horizon="1s", **thresholds), frame)
                self.assertEqual(out.status, "insufficient")
                self.assertEqual(out.reason.code, "insufficient_windows" if name == "forward_pairs" else "fit_unusable")
                self.assertIsNone(out.result)


class ForwardLabelsTests(unittest.TestCase):
    def test_stable_ties_join_same_feature_and_mid_and_first_endpoint(self):
        events = _events([(0, 10000), (0, 10002), (1000, 10004), (1000, 10007), (2000, 10008), (2000, 10012)])
        frame = _frame(events, reverse=True)
        population = _population(frame)
        out = evaluate(_request("forward_pairs", horizon="1s"), frame)
        self.assertEqual(out.status, "ok", out.reason)
        details = out.result["pairs"]
        self.assertEqual(details["returned"], 4)
        first, second, third, fourth = details["rows"]
        self.assertEqual([row["anchor_update_id"] for row in details["rows"]], [1, 2, 3, 4])
        self.assertEqual([row["endpoint_update_id"] for row in details["rows"]], [3, 3, 5, 5])
        self.assertEqual([row["y_ticks"] for row in details["rows"]], ["3.5", "1", "5", "1.5"])
        for result, event, pair in zip((first, second, third, fourth), events, population.pairs):
            self.assertEqual(result["anchor_mid"], decimal_text(mid(event.current)))
            self.assertEqual(result["feature_input_hash"], pair.x.input_hash)
        self.assertEqual(population.pairs[0].x.fields["ofi_10s"], str(events[0].contribution))
        self.assertEqual(Decimal(population.pairs[1].x.fields["ofi_10s"]), events[0].contribution + events[1].contribution)
        features = evaluate(_request("forward_features"), frame).result
        self.assertEqual(features["anchor_update_id"], 6)
        self.assertEqual(features["reference_mid"], decimal_text(mid(events[-1].current)))
        self.assertEqual(features["feature"]["input_hash"], population.x.input_hash)
        self.assertEqual(features["feature"]["missing_fields"], ["cvd_slope_60s"])

    def test_future_and_unavailable_quotes_cannot_change_as_of_vectors_or_fit_labels(self):
        events = _events([(0, 10000), (500, 10002), (1000, 10004), (1750, 10008)])
        early = _population(_frame(events, read_offset=1_100, avail_overrides={3: BASE + 1_200}))
        late = _population(_frame(events, read_offset=1_200))
        self.assertEqual(early.as_of_ms, BASE + 500)
        self.assertEqual(late.as_of_ms, BASE + 1_000)
        self.assertEqual(late.pairs[0].resolved_target_ts_ms[1_000], late.as_of_ms)
        self.assertEqual(early.pairs[0].excluded[1_000], "endpoint_missing_at_cutoff")
        self.assertNotIn(1_000, early.pairs[0].resolved_target_ts_ms)
        self.assertEqual([pair.x for pair in early.pairs], [pair.x for pair in late.pairs[:2]])
        self.assertIsNone(late.pairs[-1].y_ticks[1_000])

    def test_delay_is_inclusive_and_bounded_at_every_native_horizon(self):
        self.assertEqual(dict(NATIVE_DELAYS), OBSERVATION_DELAY_MS)
        for horizon, max_delay in NATIVE_DELAYS:
            for delay in (max_delay, max_delay + 1):
                with self.subTest(horizon=horizon, delay=delay):
                    offsets = [*range(0, horizon, 10_000), horizon + delay]
                    pop = _population(_frame(_events([(ms, 10_000 + i) for i, ms in enumerate(offsets)])))
                    first = pop.pairs[0]
                    if delay == max_delay:
                        self.assertEqual(first.resolved_target_ts_ms[horizon], BASE + horizon + delay)
                        self.assertIsNotNone(first.y_ticks[horizon])
                    else:
                        self.assertEqual(first.excluded[horizon], "observation_delay_exceeded")
                        self.assertIsNone(first.y_ticks[horizon])
                        self.assertNotIn(horizon, first.resolved_target_ts_ms)

    def test_do_not_stitch_across_span_after_nominal_time_or_skip_bad_endpoint_tie(self):
        events = _events([(0, 10000), (1100, 10001), (2000, 10002)])
        pop = _population(_frame(events, exclusions=(Exclusion(BASE + 1_050, BASE + 1_100, "fixture_gap"),)))
        self.assertEqual(pop.pairs[0].excluded[1_000], "label_path_gap")
        self.assertEqual(Decimal(pop.pairs[1].x.fields["ofi_10s"]), events[1].contribution)

        tied = _events([(0, 10000), (1000, 10001), (1000, 10002), (2000, 10003)], nonexact=(2,))
        pop = _population(_frame(tied))
        self.assertEqual(pop.pairs[0].excluded[1_000], "label_path_gap")
        self.assertEqual(pop.pairs[1].excluded[1_000], "anchor_not_exact_feed")
        self.assertEqual(Decimal(pop.pairs[2].x.fields["ofi_10s"]), tied[2].contribution)
        self.assertEqual(pop.label_summary(1_000)["usable"], 1)

    def test_true_delayed_endpoints_are_purged_before_first_holdout_anchor(self):
        frame = _varied_frame(step=1_200)
        pop = _population(frame)
        fit = pop.fit(1_000)
        self.assertEqual(fit.numerical_diagnostics["label_version"], LABEL_VERSION)
        pre_holdout = pop.pairs[fit.oos_cut - 1]
        self.assertLess(pre_holdout.x.ts_ms + 1_000, fit.oos_cutoff_ts_ms)
        self.assertEqual(pre_holdout.resolved_target_ts_ms[1_000], fit.oos_cutoff_ts_ms)
        self.assertEqual(fit.n_train_purged, 1)
        self.assertEqual(fit.n_train, fit.oos_cut - 1)
        held_out = verified_oos_pairs(fit, pop.pairs)
        self.assertEqual(len(held_out), fit.n_oos)
        self.assertEqual(held_out[0].x.ts_ms, fit.oos_cutoff_ts_ms)
        out = evaluate(_request("forward_fit", horizon="1s"), frame)
        self.assertEqual(out.status, "ok", out.reason)
        summary = out.result["fit"]
        self.assertEqual(summary["fit_id"], fit.fit_id)
        self.assertEqual(summary["split"]["n_train_purged"], 1)
        self.assertEqual(summary["split"]["cutoff_ts_ms"], fit.oos_cutoff_ts_ms)
        self.assertIsNotNone(summary["comparators_on_same_split"]["ofi_only"]["oos_mae_ticks"])

    def test_pair_details_count_the_full_population_and_show_only_latest_eight(self):
        frame = _varied_frame()
        out = evaluate(_request("forward_pairs", horizon="1s"), frame)
        self.assertEqual(out.status, "ok", out.reason)
        detail = out.result["pairs"]
        self.assertEqual(detail["total"], out.result["labels"]["usable"])
        self.assertEqual(detail["total"], 129)
        self.assertEqual(detail["returned"], 8)
        self.assertEqual([row["anchor_update_id"] for row in detail["rows"]], list(range(122, 130)))
        self.assertEqual([row["endpoint_update_id"] for row in detail["rows"]], list(range(123, 131)))


class ForwardProbabilityTests(unittest.TestCase):
    def test_thresholds_at_max_count_are_gated_by_the_calibration_receipt_and_replay_byte_stable(self):
        # Contract change: with the enforced independent-label minimum the fit
        # can validate, so a withheld probability is now gated by the
        # calibration receipt rather than by the fit's validation status.
        frame = _varied_frame(n=600)
        reference = mid(frame.anchor.current)
        thresholds = [{"price": decimal_text(reference + TICK * (i // 2)),
                       "comparison": "lte" if i % 2 else "gte"} for i in range(MAX_THRESHOLDS)]
        req = _request("terminal_threshold", horizon="5s", thresholds=thresholds)
        out = evaluate(req, frame)
        self.assertEqual(out.status, "ok", out.reason)
        self.assertIn(out.result["fit_status"], ("validated", "provisional"))
        self.assertEqual(out.request["thresholds"], thresholds)
        self.assertEqual(out.result["reference_mid"], thresholds[0]["price"])
        self.assertEqual(out.result["expires_at_ms"], frame.anchor.current.exchange_ts_ms + 5_000)
        for i, item in enumerate(out.result["thresholds"]):
            self.assertEqual(item["calibration"]["comparison"], thresholds[i]["comparison"])
            self.assertEqual(item["calibration"]["delta_ticks"], str(i // 2))
            if item["probability"] is None:
                self.assertEqual(item["probability_status"], "withheld")
                self.assertIsInstance(item["probability_reason"], str)
                self.assertNotEqual(item["calibration"]["status"], "passed")
            else:
                self.assertEqual(item["calibration"]["status"], "passed")
        encoded = out.to_bytes()
        self.assertLess(len(encoded), MAX_RESULT_BYTES)
        self.assertEqual(encoded, evaluate(req, frame_from_bytes(frame_to_bytes(frame))).to_bytes())

    def test_known_answer_inclusive_reliability_and_nontransferable_receipt(self):
        fit = ForwardFit("fixture-fit", SCOPE.symbol, SCOPE.venue, 1000, {}, {}, None, "1", False, 200, 0, None,
                         {}, "fixture-input", "fixture-model", "validated", n_oos=50,
                         split_method="purged-chronological", oos_cutoff_ts_ms=BASE,
                         numerical_diagnostics={"label_population_id": "known-answers"})
        # OOS means give Gaussian upper-tail predictions near .10/.30/.50/.70/.90.
        # Exactly 1/3/5/7/9 of ten outcomes in the respective bins are equal
        # to theta, the rest are below; equality is the only source of gte hits.
        means = map(Decimal, ("-1.28155", "-0.52440", "0", "0.52440", "1.28155"))
        rows = [(mean, Decimal(0 if j < equal else -1))
                for mean, equal in zip(means, (1, 3, 5, 7, 9)) for j in range(10)]
        design = _ReliabilityDesign(fit, "verified-test-population", Decimal(1), rows)
        zero = Decimal(0)
        gte, gt, lte = [design.key(comparison, zero, zero) for comparison in ("gte", "gt", "lte")]
        receipt = _score_reliability(design, gte)
        self.assertEqual((receipt.status, receipt.n_hits, receipt.n_equal), ("passed", 25, 25))
        self.assertEqual(receipt.to_dict()["n_oos_nonoverlapping"], 50)
        self.assertEqual(receipt.to_dict()["oos_population_role"],
                         "shared_with_model_validation_and_requested_thresholds")
        strict = _score_reliability(design, gt)
        self.assertEqual((strict.status, strict.n_hits, strict.n_equal), ("failed", 0, 25))
        inclusive_lower = _score_reliability(design, lte)
        self.assertEqual((inclusive_lower.status, inclusive_lower.n_hits), ("failed", 50))
        self.assertEqual(_probability(gte, receipt, mean=zero, sigma=Decimal(1)), ("0.5", None))
        self.assertEqual(_probability(gte, receipt, mean=zero, sigma=Decimal(2)),
                         (None, "calibration_scope_mismatch"))
        for mismatch in (gt, lte, replace(gte, delta_ticks="1"), replace(gte, fit_id="other"),
                         replace(gte, oos_population_id="other"), replace(gte, label_version="other"),
                         replace(gte, oos_cutoff_ts_ms=BASE + 1), replace(gte, horizon_ms=5_000)):
            self.assertEqual(_probability(mismatch, receipt, mean=zero, sigma=Decimal(1)),
                             (None, "calibration_scope_mismatch"))
        self.assertEqual(_probability(gte, _CalibrationReceipt(gt, "passed", None), mean=zero, sigma=Decimal(1)),
                         (None, "calibration_scope_mismatch"))

    def test_emitted_probability_uses_the_calibrated_oos_model_and_scale(self):
        frame = _varied_frame()
        ctx = RunContext(FrozenInputs(frame), frame.anchor, {})
        source = build_forward_population(ctx, 30).fit(5_000)
        fit = replace(source, validation_status="validated",
                      oos_betas={"intercept": "0"}, oos_resid_std="2", resid_std="5")
        design = _ReliabilityDesign(fit, "verified-test-population", Decimal("2"), [])
        request = _request("terminal_threshold", horizon="5s",
                           thresholds=[{"price": "101", "comparison": "gte"}])
        with patch("market_service.market_calculation.forward._estimable_fit", return_value=fit), \
                patch("market_service.market_calculation.forward._reliability_design", return_value=design), \
                patch("market_service.market_calculation.forward._score_reliability",
                      side_effect=lambda _design, key: _CalibrationReceipt(key, "passed", None)):
            prediction = _prediction(request, ctx)
            probability = prediction.probability("gte", Decimal("0.02"), Decimal("2"))["probability"]
        with localcontext(ARITHMETIC):
            expected = decimal_text(_tail(Decimal(0), Decimal(2), Decimal("2"), "gte"))
        self.assertEqual(probability, expected)

    def test_reliability_uses_only_the_disjoint_verified_holdout(self):
        population = _population(_varied_frame())
        base = population.fit(5_000)
        holdout = verified_oos_pairs(base, population.pairs)
        self.assertIsNotNone(holdout)
        expected = []
        end = -1
        for pair in holdout:
            if pair.x.ts_ms >= end:
                expected.append(pair)
                end = pair.resolved_target_ts_ms[5_000]
        fit = replace(base, validation_status="validated")
        with patch("market_service.market_calculation.forward.verified_oos_pairs", return_value=holdout):
            design = _reliability_design(population, fit)
        self.assertEqual(design.n_oos_nonoverlapping, len(expected))
        self.assertLess(len(expected), len(holdout))
        self.assertEqual(design.reason, "insufficient_oos_probability_observations")
        self.assertIsNone(design.rows)

    def test_quote_comparison_requires_verified_label_population(self):
        pop = _population(_varied_frame())
        fit = replace(pop.fit(1_000), validation_status="validated")
        self.assertIsNotNone(_reliability_design(pop, fit).oos_population_id)
        index = fit.oos_cut
        pair = pop.pairs[index]
        pop.pairs[index] = replace(pair, y_quote={**pair.y_quote, 1_000: "999"})
        # Legacy OLS verifies tick labels, not quote displacements. The
        # inclusive scorer must also verify the versioned quote population.
        self.assertIsNotNone(verified_oos_pairs(fit, pop.pairs))
        design = _reliability_design(pop, fit)
        self.assertIsNone(design.oos_population_id)
        self.assertEqual(design.reason, "purged_oos_population_unverified")

    def test_bridge_is_from_60s_and_never_unlocks_probability_or_interval(self):
        # Contract change: a forward fit is admitted only with at least 30
        # independent out-of-sample labels, so this fixture spans 120 minutes
        # and declares the full lookback.
        frame = _varied_frame(n=7_200)
        native = evaluate(_request("forward_distribution", horizon="60s",
                                   lookback_minutes=120), frame)
        self.assertEqual(native.status, "ok", native.reason)
        bridge = evaluate(_request("terminal_threshold", horizon="1h", lookback_minutes=120,
                                   thresholds=[{"price": "100.05", "comparison": "lte"}]), frame)
        self.assertEqual(bridge.status, "ok", bridge.reason)
        body = bridge.result
        self.assertEqual(body["horizon_ms"], 3_600_000)
        self.assertEqual(body["forecast_type"], "long_horizon_bridge")
        self.assertEqual(body["bridge"]["source_horizon_ms"], 60_000)
        self.assertEqual(body["bridge"]["source_oos"]["fit_id"], native.result["fit_id"])
        self.assertEqual(body["expected_ticks"], native.result["expected_ticks"])
        self.assertEqual(body["expected_value_source_horizon_ms"], 60_000)
        self.assertEqual(body["expected_value_semantics"],
                         "source_horizon_mean_carried_without_drift_scaling")
        self.assertEqual(native.result["expected_value_source_horizon_ms"], 60_000)
        self.assertEqual(native.result["expected_value_semantics"], "native_horizon_mean")
        with localcontext(ARITHMETIC):
            ratio = Decimal(body["resid_std_ticks"]) / Decimal(native.result["resid_std_ticks"])
            self.assertLess(abs(ratio - Decimal(60).sqrt()), Decimal("1e-26"))
        self.assertEqual(body["labels"]["horizon_ms"], 60_000)
        self.assertIsNone(body["prediction_interval_ticks"])
        self.assertIsNone(body["thresholds"][0]["probability"])
        self.assertEqual(body["thresholds"][0]["probability_reason"], "long_horizon_calibration_not_tested")
        self.assertIsNone(body["thresholds"][0]["calibration"]["oos_population_id"])

    def test_forecast_keeps_same_snapshot_ab_and_different_estimands(self):
        # 600 s of tape yields >= 30 independent 5s labels after the enforced minimum.
        frame = _varied_frame(n=600)
        out = evaluate(_request("forward_forecast", horizon="5s"), frame)
        self.assertEqual(out.status, "ok", out.reason)
        impact = evaluate(_request("impact_diagnostic"), frame)
        self.assertEqual(impact.status, "ok", impact.reason)
        self.assertEqual(out.snapshot["id"], impact.snapshot["id"])
        forecast = out.result
        self.assertEqual(forecast["route_a"], impact.result["route_a"])
        self.assertEqual(forecast["route_b"], impact.result["route_b"])
        self.assertEqual(forecast["impact_ofi_input"], impact.result["ofi_input"])
        self.assertEqual(forecast["impact_ofi_input"]["kind"], "observed_closed_interval")
        self.assertLessEqual(forecast["impact_ofi_input"]["interval_end_ms"], out.snapshot["as_of_ms"])
        self.assertEqual(forecast["agreement"]["route_a_vs_route_b"], impact.result["agreement"])
        for route in ("route_a", "route_b"):
            self.assertEqual(forecast["agreement"][f"{route}_vs_route_c"]["status"], "not_comparable")
        self.assertNotEqual(forecast["impact_estimand"], forecast["route_c"]["estimand"])

    def test_optional_impact_hides_thin_evidence_but_not_operational_faults(self):
        frame = _varied_frame(n=600)
        request = _request("forward_forecast", horizon="5s")
        with patch("market_service.market_calculation.impact._current_fit_intervals",
                   side_effect=insufficient("fit_unusable")):
            thin = evaluate(request, frame)
        self.assertEqual(thin.status, "ok", thin.reason)
        self.assertEqual((thin.result["route_a"]["status"], thin.result["route_a"]["reason"]),
                         ("unavailable", "fit_unusable"))
        with patch("market_service.market_calculation.impact._current_fit_intervals",
                   side_effect=failed("replay_failed")):
            fault = evaluate(request, frame)
        self.assertEqual((fault.status, fault.reason.code), ("error", "replay_failed"))
        self.assertIsNone(fault.result)


if __name__ == "__main__":
    unittest.main()
