"""Deterministic Stage 2B diagnostics and Route B admission over offline fixtures."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from decimal import Decimal, localcontext
from unittest.mock import patch

from market_service.market_calculation import (
    InvalidRequest, TapeRow, TapeSlice, TickEvidence, evaluate, evaluate_ofi_exceedance,
    freeze_frame, parse_request,
)
from market_service.market_calculation.fit_history import (
    MAX_FIT_HISTORY_ROWS, QUALITY_EVIDENCE_TYPE, FitEvidenceRow, FitHistory, FitHistoryError,
    FitQualityProof, fit_evidence_row_from_ledger, fit_history_from_document, fit_history_to_document,
)
from market_service.market_calculation.frame import ARITHMETIC
from market_service.market_calculation.impact import impact_components
from market_service.market_calculation.inputs import FrozenInputs, inputs_from_bytes, inputs_to_bytes
from market_service.market_calculation.ofi_exceedance import _rolling_ofi, _sensitivity
from market_service.market_calculation.operation import RunContext
from market_service.microstructure.contracts import BestQuoteState, OFIInterval, OrderBookEvent
from market_service.microstructure.fitting_common import replay_intervals
from market_service.microstructure.fitting_composer import evaluate_scenario
from market_service.microstructure.fitting_route_a import fit_price_impact
from market_service.microstructure.fitting_route_b import fit_depth_scaling
from market_service.microstructure.ofi import DEPTH_ESTIMATOR, event_contribution
from market_service.runtime.scope import Scope

D = Decimal
SCOPE = Scope("SOLUSDT", "futures")
TICK = D("0.01")
BASE = 1_700_000_010_000  # Epoch aligned to 10/15/30s.
BUCKET = 10_000
BLOCK = 30 * BUCKET


def _request(operation: str, **fields):
    return parse_request(json.dumps({
        "schema_version": 1, "operation": operation, **SCOPE.to_state(), **fields,
    }).encode())


def _run(operation: str, frame, **fields):
    return evaluate(_request(operation, **fields), frame)


def _tape(updates, *, initial_qty=(1, 1)):
    def quote(index, offset, bid, bid_qty, ask_qty):
        ts = BASE + offset
        return BestQuoteState(SCOPE.symbol, SCOPE.venue, index, ts, ts + 25,
                              D(bid), D(bid_qty), D(bid) + TICK, D(ask_qty))

    previous = quote(0, -1, "100.00", *initial_qty)
    rows = []
    for index, update in enumerate(updates, 1):
        current = quote(index, *update)
        rows.append(TapeRow(OrderBookEvent(previous, current, event_contribution(previous, current)),
                            current.received_ts_ms))
        previous = current
    read = previous.exchange_ts_ms + 500
    return freeze_frame(
        scope=SCOPE, start_ms=BASE - 1, read_at_ms=read, offline_fixture=True,
        tick=TickEvidence(SCOPE, TICK, "USDT", "fixture", "fixture-tick-v1", BASE - 1_000),
        slices=(TapeSlice("fixture", read, "test:impact-v1", tuple(rows)),),
    )


def _alternating(count=120):
    return _tape((index * BUCKET, "100.01" if index % 2 == 0 else "100", 1, 1)
                 for index in range(count + 1))


def _negative_slope_tape():
    # 120 old queue-only buckets with no price displacement, then 36 buckets
    # whose OFI and displacement have opposite signs. In the recent fit block
    # (OFI, delta_ticks) alternates (-7,+1), (+9,-1), so beta=-1/8, alpha=1/8.
    updates = [(index * BUCKET, "100", 11 if index % 2 == 0 else 10, 2 if index % 2 == 0 else 1)
               for index in range(120)]
    for index in range(37):
        ts = (120 + index) * BUCKET
        up = index % 2 == 0
        updates.append((ts, "100" if up else "100.01", 1, 1))
        if index < 36:
            updates.append((ts + 1_000, "100.01" if up else "100", 1 if up else 10, 12 if up else 1))
    return _tape(updates, initial_qty=(10, 1))


def _ledger(
    name, *, start=BASE - 6 * BLOCK, depth=2, scope=SCOPE, interval_seconds=10,
    tick=TICK, slope_sign=1,
) -> FitEvidenceRow:
    grid = interval_seconds * 1_000
    intervals = [OFIInterval(
        scope.symbol, scope.venue, start + index * grid, start + (index + 1) * grid,
        1, D(depth * (2 if index % 2 else -2)), D(depth), index, index, "exact_feed",
        D(100), D(100) + tick * (slope_sign if index % 2 else -slope_sign), DEPTH_ESTIMATOR,
    ) for index in range(30)]
    with localcontext(ARITHMETIC):
        fit, _ = fit_price_impact(intervals, **scope.to_state(), tick_size=tick, interval_seconds=interval_seconds)
    return FitEvidenceRow(
        scope, name, fit.window_end_ms + 50, fit.window_end_ms, fit.schema_version,
        interval_seconds, fit.window_start_ms, fit.window_end_ms, tick, DEPTH_ESTIMATOR,
        fit.input_hash, fit.model_version, fit.status, fit,
    )


def _priors(depths=(2, 4, 8)):
    return tuple(_ledger(f"prior-{index}", start=BASE - (6 - index) * BLOCK, depth=depth)
                 for index, depth in enumerate(depths))


def _proof(row):
    return FitQualityProof(f"proof-{row.evidence_id}-{row.row_digest[:12]}", QUALITY_EVIDENCE_TYPE,
                           row.evidence_id, row.price_impact_fit.fit_id, row.input_hash, row.row_digest)


def _history(frame, rows, *, proofs=None, capped=False):
    proofs = tuple(set(_proof(row) for row in rows)) if proofs is None else proofs
    return FitHistory(SCOPE, frame.read_at_ms, "fixture:ledger-v1", tuple(rows), capped=capped, proofs=proofs)


def _scenario(frame, **fields):
    return _run("ofi_exceedance", frame, **{"target_price": "101.005", "horizon": "15m", **fields})


class DiagnosticsTests(unittest.TestCase):
    def test_request_validation_and_typed_round_trip(self):
        for name, fields in (
            ("ofi_intervals", {"interval_seconds": True}),
            ("average_depth", {"lookback_minutes": 361}),
            ("observations", {"observation_window_minutes": 121}),
            ("observations", {"limit": 25}),
            ("price_impact_fit", {"window_minutes": 30}),
            ("depth_scaling_fit", {"prior_block_fits": []}),
            ("fit_evidence", {}), ("fit_evidence", {"evidence_id": " "}),
            ("impact_diagnostic", {"ofi_shock": 0}),
            ("impact_diagnostic", {"ofi_shock": "NaN"}),
            ("impact_diagnostic", {"ofi_shock": "1e1"}),
            ("impact_diagnostic", {"ofi_shock": "-1", "quality_proof": "model-assertion"}),
        ):
            with self.subTest(operation=name, fields=fields), self.assertRaises(InvalidRequest):
                _request(name, **fields)
        observed = _request("impact_diagnostic")
        self.assertEqual(observed, parse_request(json.dumps(observed.to_dict()).encode()))
        self.assertEqual(_request("impact_diagnostic", ofi_shock="-2.50").to_dict()["ofi_shock"], "-2.5")

    def test_event_weighted_depth_and_actual_zero_ignore_the_open_bucket(self):
        frame = _tape([
            (0, "100", 0, 0), (10_000, "100", 4, 4), (11_000, "100", 6, 6),
            (12_000, "100", 8, 8), (20_000, "100", 999, 999),
        ])
        depth = _run("average_depth", frame).result
        self.assertEqual((depth["average_depth"], depth["eligible_events"], depth["eligible_intervals"]),
                         ("4.5", 4, 2))
        intervals = _run("ofi_intervals", frame).result["intervals"]
        self.assertEqual([(row["ofi"], row["average_depth"]) for row in intervals], [("0", "0"), ("0", "6")])
        observations = _run("observations", frame).result
        self.assertEqual([row["delta_ticks"] for row in observations["observations"]], ["0", "0"])
        thin = _run("average_depth", _tape([(0, "100", 0, 0)]))
        self.assertEqual((thin.status, thin.reason.code, thin.result),
                         ("insufficient", "no_eligible_observations", None))

    def test_empty_grid_bucket_withholds_numeric_values_and_keeps_bounds(self):
        frame = _tape([(0, "100", 2, 2), (9_000, "100", 0, 0), (20_000, "100", 2, 2),
                       (30_000, "100", 1, 1)])
        result = _run("ofi_intervals", frame, limit=2).result
        self.assertEqual(result["details"], {"total": 3, "returned": 2,
                                            "selection": "latest_closed_chronological", "capped": True})
        empty, observed = result["intervals"]
        self.assertEqual((empty["start_ts_ms"], empty["end_ts_ms"], empty["event_count"], empty["ofi"],
                          empty["average_depth"], empty["quality"]),
                         (BASE + BUCKET, BASE + 2 * BUCKET, 0, None, None, "insufficient"))
        self.assertEqual(observed["ofi"], "0")
        self.assertEqual(_run("observations", frame).result["excluded_observations"], 1)

    def test_price_fit_parity_and_bounded_observation_details(self):
        frame = _alternating()
        with localcontext(ARITHMETIC):
            intervals = replay_intervals(list(frame.events), interval_ms=BUCKET)[:-1]
            pure, _ = fit_price_impact(intervals, **SCOPE.to_state(), tick_size=TICK, interval_seconds=10)
        fit = _run("price_impact_fit", frame).result["fit"]
        self.assertEqual((fit["fit_id"], fit["input_hash"], D(fit["beta"]), D(fit["stderr_beta"])),
                         (pure.fit_id, pure.input_hash, pure.beta, pure.stderr_beta))
        self.assertEqual((fit["status"], fit["n_observations"]), ("validated", 120))
        returned = _run("observations", frame, limit=24)
        self.assertEqual(returned.result["details"]["total"], 120)
        self.assertEqual(returned.result["details"]["returned"], 24)
        self.assertLessEqual(len(returned.to_bytes()), 16 * 1024)

    def test_components_use_closed_observation_and_label_hypothetical_zero(self):
        frame = _alternating()
        observed = _run("impact_diagnostic", frame).result
        self.assertEqual(observed["ofi_input"], {
            "kind": "observed_closed_interval", "value": "-2", "unit": "base_quantity",
            "interval_start_ms": BASE + 119 * BUCKET, "interval_end_ms": BASE + 120 * BUCKET,
        })
        self.assertEqual(observed["route_a"]["result"]["delta_ticks"], "-1")
        self.assertIsNone(observed["agreement"]["absolute_difference_ticks"])
        bundle = FrozenInputs(frame, _history(frame, _priors()))
        zero = _run("impact_diagnostic", bundle, ofi_shock="0").result
        self.assertEqual(zero["ofi_input"]["kind"], "hypothetical")
        self.assertIsNone(zero["ofi_input"]["interval_end_ms"])
        self.assertEqual(zero["route_a"]["result"]["delta_ticks"], "0")
        self.assertEqual(zero["route_b"]["result"]["delta_ticks"], "0")
        self.assertEqual(zero["agreement"]["absolute_difference_ticks"], "0")
        small = _alternating(2)
        optional = impact_components(RunContext(FrozenInputs(small), small.anchor, {}))
        self.assertEqual((optional["status"], optional["reason"], optional["ofi_input"]["value"]),
                         ("unavailable", "fit_unusable", "-2"))
        self.assertIsNone(optional["route_a"]["result"])
        open_bucket = _alternating(0)
        unavailable = impact_components(RunContext(FrozenInputs(open_bucket), open_bucket.anchor, {}))
        self.assertEqual(unavailable["reason"], "observed_ofi_unavailable")
        self.assertIsNone(unavailable["ofi_input"]["value"])

    def test_composite_agreement_uses_pinned_decimal_context(self):
        frame = _negative_slope_tape()
        ctx = RunContext(FrozenInputs(frame, _history(frame, _priors())), frame.anchor, {})
        shock = Decimal("1.234567890123456789")
        with localcontext(ARITHMETIC):
            expected = impact_components(ctx, ofi_shock=shock)["agreement"]["absolute_difference_ticks"]
        with localcontext() as low:
            low.prec = 7
            actual = impact_components(ctx, ofi_shock=shock)["agreement"]["absolute_difference_ticks"]
        self.assertEqual(expected, "0.3424217170121336389004202448382970948291613374749")
        self.assertEqual(actual, expected)


class LedgerTests(unittest.TestCase):
    def test_exact_evidence_id_never_substitutes_even_if_a_newer_row_is_available(self):
        frame = _alternating()
        first, latest, *rest = _priors()
        late = replace(rest[0], inserted_at_ms=frame.read_at_ms + 1)
        bundle = FrozenInputs(frame, _history(frame, (first, latest, late), proofs=()))
        evidence = _run("fit_evidence", bundle, evidence_id=first.evidence_id)
        self.assertEqual(evidence.status, "ok")
        self.assertEqual(evidence.result["evidence_id"], first.evidence_id)
        self.assertEqual(evidence.result["source"]["inserted_at_ms"], first.inserted_at_ms)
        self.assertEqual(evidence.result["quality_status"], "unproved")
        self.assertIsNone(evidence.result["quality_receipt"])
        for identifier in ("absent", late.evidence_id):
            missing = _run("fit_evidence", bundle, evidence_id=identifier)
            self.assertEqual((missing.status, missing.reason.code, missing.result),
                             ("insufficient", "evidence_not_found", None))
        conflicting = replace(first, inserted_at_ms=first.inserted_at_ms + 1)
        conflict = _run("fit_evidence", FrozenInputs(frame, _history(frame, (first, conflicting))),
                        evidence_id=first.evidence_id)
        self.assertEqual((conflict.status, conflict.reason.code), ("error", "conflicting_evidence_id"))

    def test_capped_history_withholds_an_exact_lookup(self):
        frame = _alternating()
        row = _priors()[0]
        bundle = FrozenInputs(frame, _history(frame, (row,), proofs=(_proof(row),), capped=True))
        evidence = _run("fit_evidence", bundle, evidence_id=row.evidence_id)
        self.assertEqual((evidence.status, evidence.reason.code, evidence.result),
                         ("insufficient", "fit_history_capped", None))

    def test_frozen_source_round_trip_bounds_and_row_identity(self):
        frame = _alternating()
        rows = _priors()
        history = _history(frame, rows)
        self.assertEqual(history.history_id, _history(frame, tuple(reversed(rows))).history_id)
        self.assertEqual(fit_history_from_document(fit_history_to_document(history)), history)
        bundle = FrozenInputs(frame, history)
        restored = inputs_from_bytes(inputs_to_bytes(bundle))
        self.assertEqual(bundle.snapshot_id, restored.snapshot_id)
        self.assertNotEqual(bundle.snapshot_id, frame.snapshot_id)
        self.assertEqual(_scenario(bundle).to_bytes(), _scenario(restored).to_bytes())
        self.assertEqual(_scenario(bundle).sources[-1], history.source_ref())
        self.assertNotIn("rows", history.source_ref())
        with self.assertRaisesRegex(FitHistoryError, "fit_history_budget_exceeded"):
            _history(frame, [rows[0]] * (MAX_FIT_HISTORY_ROWS + 1))
        document = fit_history_to_document(history)
        column = document["rows"][0]
        column["tick_size"] = "0.1"
        document_row = fit_evidence_row_from_ledger({**column, "coverage": {"route_b_eligible": True}})
        self.assertEqual(document_row.tick_size, D("0.1"))
        self.assertEqual(document_row.price_impact_fit.tick_size, TICK)
        self.assertEqual(history.rows[0].tick_size, TICK)
        with self.assertRaisesRegex(FitHistoryError, "fit_history_id_mismatch"):
            fit_history_from_document(document)
        evidence = _run("fit_evidence", FrozenInputs(frame, _history(frame, (document_row,))),
                        evidence_id=document_row.evidence_id)
        self.assertEqual((evidence.status, evidence.reason.code), ("refused", "tick_mismatch"))

    def test_warmup_requires_three_distinct_fits_and_two_depths(self):
        frame = _alternating()
        for rows, code in ((_priors()[:2], "insufficient_prior_blocks"),
                           (_priors((2, 2, 2)), "insufficient_distinct_depths")):
            with self.subTest(code=code):
                bundle = FrozenInputs(frame, _history(frame, rows))
                scenario = _scenario(bundle)
                self.assertEqual((scenario.status, scenario.result["exceedance"]), ("ok", "0"))
                route_b = scenario.result["route_b"]
                self.assertEqual((route_b["status"], route_b["reason"], route_b["result"]),
                                 ("unavailable", code, None))
                depth = _run("depth_scaling_fit", bundle)
                self.assertEqual((depth.status, depth.reason.code, depth.result), ("insufficient", code, None))

    def test_route_b_success_with_quality_proof_and_strict_exclusions(self):
        frame = _alternating()
        good = _priors()
        late = replace(_ledger("late", start=BASE - 10 * BLOCK), inserted_at_ms=frame.read_at_ms + 1)
        wrong_tick = _ledger("wrong-tick", start=BASE - 11 * BLOCK, tick=D("0.1"))
        wrong_method = replace(_ledger("wrong-method", start=BASE - 12 * BLOCK), model_version="other-v2")
        wrong_estimator = replace(_ledger("wrong-estimator", start=BASE - 13 * BLOCK), depth_estimator="clock")
        wrong_interval = _ledger("wrong-interval", start=BASE - 14 * BLOCK, interval_seconds=15)
        wrong_scope = _ledger("wrong-scope", scope=Scope("SOLUSDT", "spot"), start=BASE - 15 * BLOCK)
        no_proof = _ledger("unproved", start=BASE - 16 * BLOCK)
        negative = _ledger("negative", start=BASE - 17 * BLOCK, slope_sign=-1)
        mismatched = _ledger("mismatched-context", start=BASE - 18 * BLOCK)
        mismatched = replace(mismatched, price_impact_fit=replace(mismatched.price_impact_fit, price_unit="USDT"))
        boundary = _ledger("ends-at-current-start", start=BASE - BLOCK)
        overlap = _ledger("overlap", start=good[0].window_start_ms + 12 * BUCKET)
        duplicate = replace(good[0], evidence_id="relabeled-fit", inserted_at_ms=good[0].inserted_at_ms + 1)
        rows = (*good, late, wrong_tick, wrong_method, wrong_estimator, wrong_interval, wrong_scope,
                no_proof, negative, mismatched, boundary, overlap, duplicate)
        receipts = tuple(_proof(row) for row in rows if row != no_proof)
        # A structurally typed receipt with somebody else's digest proves nothing.
        receipts += (replace(_proof(no_proof), row_digest=good[0].row_digest),)
        bundle = FrozenInputs(frame, _history(frame, rows, proofs=receipts))
        depth = _run("depth_scaling_fit", bundle)
        self.assertEqual(depth.status, "ok")
        self.assertEqual(depth.coverage["fit_history"]["exclusions"], {
            "duplicate_fit_id": 1, "incompatible_fit_context": 1, "incompatible_method": 2,
            "ineligible_fit": 1, "interval_mismatch": 1, "late_insert": 1, "not_strictly_prior": 1,
            "overlapping_prior_block": 1, "quality_unproved": 1, "scope_mismatch": 1, "tick_mismatch": 1,
        })
        fit = depth.result["fit"]
        pure = fit_depth_scaling([row.price_impact_fit for row in good], **SCOPE.to_state())
        self.assertEqual((fit["fit_id"], D(fit["c"]), D(fit["lambda"])), (pure.fit_id, pure.c, pure.lambda_))
        self.assertEqual(fit["fit_ids"], [row.price_impact_fit.fit_id for row in good])
        self.assertEqual([row["evidence_id"] for row in fit["prior_evidence"]], [row.evidence_id for row in good])
        self.assertEqual((fit["prior_fit_depth_min"], fit["prior_fit_depth_max"]), ("2", "8"))
        self.assertEqual((depth.coverage["fit_history"]["prior_fit_depth_min"],
                          depth.coverage["fit_history"]["prior_fit_depth_max"]), ("2", "8"))
        scenario = _scenario(bundle)
        cross_check = scenario.result["route_b"]["result"]
        self.assertEqual((cross_check["exceedance"], cross_check["hits"], cross_check["usable_windows"]),
                         ("0", 0, scenario.result["usable_windows"]))
        self.assertEqual(cross_check["fit_id"], fit["fit_id"])
        self.assertEqual(cross_check["current_depth"], "1")
        self.assertEqual((cross_check["prior_fit_depth_min"], cross_check["prior_fit_depth_max"]), ("2", "8"))
        self.assertFalse(cross_check["current_depth_within_prior_fit_support"])
        self.assertTrue(cross_check["depth_extrapolation"])
        self.assertEqual(cross_check["depth_support_comparison"],
                         "current_interval_mean_vs_prior_block_means")
        self.assertIsNone(cross_check["exceedance_range"])
        self.assertEqual(cross_check["uncertainty_status"], "not_propagated")

        supported = _scenario(FrozenInputs(frame, _history(frame, _priors((1, 4, 8)))))
        self.assertEqual(supported.status, "ok")
        support = supported.result["route_b"]["result"]
        self.assertTrue(support["current_depth_within_prior_fit_support"])
        self.assertFalse(support["depth_extrapolation"])

    def test_capped_or_unstable_history_does_not_mask_route_a(self):
        frame = _alternating()
        plain = _scenario(frame).result
        capped = _scenario(FrozenInputs(frame, _history(frame, _priors(), capped=True)))
        self.assertEqual(capped.result["route_b"]["reason"], "fit_history_capped")
        with patch("market_service.market_calculation.impact.fit_depth_scaling", side_effect=ArithmeticError):
            unstable = _scenario(FrozenInputs(frame, _history(frame, _priors())))
        self.assertEqual(unstable.status, "ok")
        self.assertEqual(unstable.result["route_b"]["reason"], "depth_fit_unstable")
        for field in ("fit_id", "required_ofi", "exceedance", "hits", "usable_windows"):
            self.assertEqual((capped.result[field], unstable.result[field]), (plain[field], plain[field]))

        zero_depth = _tape((k * BUCKET, "100.01" if k % 2 == 0 else "100", int(k != 119), int(k != 119))
                           for k in range(121))
        scenario = _scenario(FrozenInputs(zero_depth, _history(zero_depth, _priors())))
        self.assertEqual(scenario.status, "ok")
        self.assertEqual(scenario.result["route_b"]["reason"], "current_depth_nonpositive")
        self.assertIsNone(scenario.result["route_b"]["result"])

    def test_route_b_estimates_its_own_hits_on_the_same_signed_windows(self):
        frame = _negative_slope_tape()
        rows = _priors()
        bundle = FrozenInputs(frame, _history(frame, rows))
        result = _scenario(bundle, fit_window_minutes=6, target_price="100.145").result
        route_b = result["route_b"]["result"]
        with localcontext(ARITHMETIC):
            intervals = replay_intervals(list(frame.events), interval_ms=BUCKET)[:-1]
            fit, _ = fit_price_impact(intervals[-36:], **SCOPE.to_state(), tick_size=TICK, interval_seconds=10)
            depth = fit_depth_scaling([row.price_impact_fit for row in rows], **SCOPE.to_state())
        pure = evaluate_scenario(D("100.145"), D("100.005"), TICK, fit, intervals, interval_seconds=10,
                                 horizon="15m", depth_fit=depth, average_depth=intervals[-1].average_depth)
        self.assertEqual(result["exceedance"], "0")
        self.assertGreater(route_b["hits"], 0)
        self.assertEqual(route_b["usable_windows"], result["usable_windows"])
        self.assertEqual(D(route_b["exceedance"]), D(pure["route_b"]["exceedance"]))
        self.assertEqual(D(route_b["required_ofi"]), D(pure["route_b"]["required_ofi"]))


class ExceedanceTests(unittest.TestCase):
    def test_negative_beta_scores_the_signed_move_and_matches_existing_math(self):
        frame = _negative_slope_tape()
        intervals = replay_intervals(list(frame.events), interval_ms=BUCKET)[:-1]
        fit, _ = fit_price_impact(intervals[-36:], **SCOPE.to_state(), tick_size=TICK, interval_seconds=10)
        self.assertEqual((fit.alpha, fit.beta), (D("0.125"), D("-0.125")))
        for direction, target in (("up", "100.015"), ("down", "99.995")):
            with self.subTest(direction=direction):
                scenario = _scenario(frame, target_price=target, fit_window_minutes=6)
                pure = evaluate_scenario(D(target), D("100.005"), TICK, fit, intervals,
                                         interval_seconds=10, horizon="15m")
                result = scenario.result
                self.assertEqual((result["direction"], result["hits"], D(result["required_ofi"])),
                                 (direction, pure["exceedance_hits"], D(pure["required_ofi"])))
                self.assertEqual(D(result["exceedance"]), D(pure["exceedance"]))
                self.assertEqual(list(map(D, result["required_ofi_range"])), list(map(D, pure["required_ofi_range"])))
                self.assertEqual(result["hits"] > 0, direction == "up")

    def test_long_horizons_use_the_distribution_window_not_the_fit_window(self):
        frame = _alternating(1469)
        request = _request("ofi_exceedance", target_price="101.005", horizon="4h",
                           distribution_lookback_minutes=360)
        four_hours = evaluate_ofi_exceedance(request, frame)
        self.assertEqual((four_hours.status, four_hours.result["horizon_intervals"],
                          four_hours.result["usable_windows"], four_hours.result["fit_observations"]),
                         ("ok", 1440, 30, 180))
        self.assertEqual(four_hours.result["expires_at_ms"], frame.anchor.current.exchange_ts_ms + 14_400_000)
        hour = _scenario(frame, horizon="1h", distribution_lookback_minutes=65)
        self.assertEqual((hour.status, hour.result["usable_windows"]), ("ok", 31))
        thin = _scenario(frame, horizon="4h")
        self.assertEqual((thin.status, thin.reason.code, thin.result), ("insufficient", "insufficient_windows", None))

    def test_rolling_windows_reset_on_grid_break_and_beta_bands_are_qualified(self):
        intervals = replay_intervals(list(_alternating(4).events), interval_ms=BUCKET)[:-1]
        sums, degraded = _rolling_ofi([intervals[0], *intervals[2:]], horizon_intervals=2, interval_ms=BUCKET)
        self.assertEqual((sums, degraded), ([D(0)], 1))
        self.assertEqual(_sensitivity([D(2)], D(1), D(0), D("0.1"), D("0.2")),
                         (None, None, "beta_band_crosses_zero"))
        self.assertEqual(_sensitivity([D(2)], D(1), D(0), D("0.1"), None),
                         (None, None, "standard_error_unavailable"))
        require_band, rate_band, reason = _sensitivity([D(-4), D(-1), D(0), D(1), D(4)],
                                                       D(-2), D(0), D("0.5"), D("0.1"))
        self.assertIsNone(reason)
        self.assertLess(require_band[0], D(-4))
        self.assertGreater(require_band[1], D(-4))
        self.assertEqual(rate_band, [D(0), D("0.2")])
        no_move = _tape((index * BUCKET, "100", 1 + index % 2, 1) for index in range(121))
        degenerate = _scenario(no_move)
        self.assertEqual((degenerate.status, degenerate.reason.code, degenerate.reason.details["detail"],
                          degenerate.result), ("insufficient", "fit_unusable", "beta_zero", None))


if __name__ == "__main__":
    unittest.main()
