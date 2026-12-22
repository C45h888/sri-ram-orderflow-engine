"""Offline Stage 2B: coverage-qualified BBO event and native response diagnostics."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from decimal import Decimal

from market_service.market_calculation import (
    Exclusion, InvalidRequest, TapeRow, TapeSlice, TickEvidence, evaluate,
    frame_from_bytes, frame_to_bytes, freeze_frame, parse_request,
)
from market_service.market_calculation.events import ABSORPTION_MAX_ROWS, MAX_EVENT_DETAILS
from market_service.microstructure.contracts import BestQuoteState, BookL2State, OrderBookEvent
from market_service.microstructure.flow_comparison import compare_flow_responses
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.scope import Scope


SCOPE = Scope("SOLUSDT", "futures")
BASE = 1_700_000_000_000
TICK = Decimal("0.01")


def _point(ms, bid_qty, ask_qty, bid="100", ask="100.02"):
    return ms, Decimal(bid_qty), Decimal(ask_qty), Decimal(bid), Decimal(ask)


def _events(points):
    quotes = [
        BestQuoteState(SCOPE.symbol, SCOPE.venue, i, BASE + ms, BASE + ms + 5,
                       bid, bid_qty, ask, ask_qty)
        for i, (ms, bid_qty, ask_qty, bid, ask) in enumerate(points, 1)
    ]
    return [OrderBookEvent(pre, post, event_contribution(pre, post))
            for pre, post in zip(quotes, quotes[1:])]


def _frame(events, *, tick=TICK, exclusions=(), offline=True, capped=False, read_delay_ms=100):
    read_at_ms = max(event.current.received_ts_ms for event in events) + read_delay_ms
    return freeze_frame(
        scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1_000,
        tick=TickEvidence(SCOPE, tick, "USDT", "test-fixture", "fixture-tick-v1", BASE - 1_000),
        slices=(TapeSlice("fixture", read_at_ms, "fixture:events-v1",
                          tuple(TapeRow(event, event.current.received_ts_ms) for event in events), capped),),
        exclusions=exclusions, offline_fixture=offline,
    )


def _request(operation, **overrides):
    return parse_request(json.dumps({
        "schema_version": 1, "symbol": "solusdt", "venue": "perps", "operation": operation,
        **overrides,
    }).encode("ascii"))


def _quiet(end_ms=35_000, step_ms=5_000):
    return _events([_point(-100, 10, 10), *(
        _point(ms, 11 + i % 2, 11 + i % 2) for i, ms in enumerate(range(0, end_ms + 1, step_ms))
    )])


def _absorption(*, tied=False):
    start = (_point(-100, 10, 100), _point(0, 10, 10)) if tied else (_point(-100, 10, 10),)
    return _events([*start, _point(0, 10, 19), _point(5_000, 12, 20), _point(10_000, 13, 21),
                    *(_point(ms, 13, 19 + ms // 5_000) for ms in range(15_000, 36_000, 5_000))])


def _flow(patterns, *, step="0.03", spread="0.02"):
    bid, increment, spread = Decimal(100), Decimal(step), Decimal(spread)

    def point(ms, bid_qty, ask_qty):
        return _point(ms, bid_qty, ask_qty, bid, bid + spread)

    points = [point(-100, 10, 10)]
    for i, pattern in enumerate(patterns):
        t = i * 7_000
        positive = not pattern.endswith("-")
        mode = pattern.rstrip("-")
        points.append(point(t, 10, 2) if positive else point(t, 2, 10))
        if mode == "absorption":
            points.append(point(t + 1_000, 10, 5) if positive else point(t + 1_000, 5, 10))
            points.append(point(t + 5_000, 10, 10))
        elif mode == "mixed":
            points.append(point(t + 5_000, 10, 10))
        else:
            bid += increment if positive else -increment
            response, witness = {
                "continuation": (1_000, 5_000), "late": (4_500, 6_001),
                "stale": (3_000, 5_200), "open": (1_000, None),
                "timely_bracket": (4_500, 5_300),
            }[mode]
            points.append(point(t + response, 11, 11))
            if witness is not None:
                points.append(point(t + witness, 10, 10))
    return _events(points)


def _exclude(start, end):
    return Exclusion(BASE + start, BASE + end, "fixture_sequence_gap")


class Stage2BEventTests(unittest.TestCase):
    def test_typed_request_rejects_non_native_horizon_and_over_budget_fields(self):
        request = _request("absorption_events")
        self.assertEqual(request.to_dict(), {
            "schema_version": 1, "operation": "absorption_events", "symbol": "SOLUSDT",
            "venue": "futures", "lookback_seconds": 300,
        })
        cases = (
            ("wall_events", {"lookback_seconds": True}, "out_of_range"),
            ("absorption_events", {"lookback_seconds": 3_601}, "out_of_range"),
            ("wall_events", {"Q_min": "1"}, "unknown_field"),
            ("flow_response_comparison", {}, "missing_field"),
            ("flow_response_comparison", {"horizon": "15m"}, "unsupported_horizon"),
        )
        for operation, fields, error in cases:
            with self.subTest(operation=operation, fields=fields), self.assertRaises(InvalidRequest) as caught:
                _request(operation, **fields)
            self.assertEqual(caught.exception.code, error)

    def test_absorption_uses_the_precise_update_in_a_timestamp_tie(self):
        frame = _frame(_absorption(tied=True))
        request = _request("absorption_events")
        envelope = evaluate(request, frame)
        self.assertEqual(envelope.status, "ok", envelope.reason)
        self.assertEqual(envelope.method_version, "absorption-closed-bbo-v2")
        self.assertEqual(envelope.request["lookback_seconds"], 300)
        result = envelope.result
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["eligible_anchors"], 3)
        self.assertEqual(result["detector_version"], "absorption-v1")
        self.assertEqual(result["parameters"], {
            "window_ms": 30_000, "min_bid_size_increases": 2, "max_adverse_ticks": "5",
            "required_signed_bbo_ofi": "negative", "dedup_spacing_ms_within_segment": 60_000,
        })
        self.assertEqual(result["events"], [{
            "event_id": f"absorption-closed-bbo-v2:SOLUSDT:futures:{BASE}:3",
            "start_ts_ms": BASE, "start_update_id": 3,
            "observed_end_ts_ms": BASE + 30_000, "observed_end_update_id": 9,
            "coverage_witness_ts_ms": BASE + 30_000, "coverage_witness_update_id": 9,
            "window_end_ts_ms": BASE + 30_000, "side": "bid", "price": "100",
            "signed_bbo_ofi_quantity": "-12", "bid_size_increase_count": 2,
            "pre_anchor_mid_change_ticks": "0",
        }])
        self.assertEqual(envelope.to_bytes(), evaluate(request, _frame(_absorption(tied=True)[::-1])).to_bytes())
        self.assertEqual(envelope.to_bytes(), evaluate(request, frame_from_bytes(frame_to_bytes(frame))).to_bytes())

    def test_absorption_zero_requires_a_closed_exact_window(self):
        request = _request("absorption_events")
        zero = evaluate(request, _frame(_quiet()))
        self.assertEqual(zero.status, "ok", zero.reason)
        self.assertEqual((zero.result["event_count"], zero.result["events"]), (0, []))
        self.assertEqual(zero.result["eligible_anchors"], 2)
        for frame in (_frame(_absorption()[:-2]),
                      _frame(_absorption(), exclusions=(_exclude(4_000, 4_100),))):
            with self.subTest(exclusions=frame.exclusions):
                outcome = evaluate(request, frame)
                self.assertEqual((outcome.status, outcome.reason.code),
                                 ("insufficient", "insufficient_exact_event_windows"))
                self.assertIsNone(outcome.result)
        split = evaluate(request, _frame(_quiet(70_000), exclusions=(_exclude(4_000, 4_100),)))
        self.assertEqual(split.status, "ok", split.reason)
        self.assertEqual(split.result["event_count"], 0)
        self.assertEqual(split.coverage["event_window"]["exact_segment_count"], 2)
        self.assertEqual(split.coverage["event_window"]["excluded_input_rows"], 1)

    def test_absorption_censors_unobserved_predecessors_and_transitions_after_degradation(self):
        events = _absorption()
        no_predecessor = evaluate(_request("absorption_events", lookback_seconds=30), _frame(events[:-1]))
        self.assertEqual(no_predecessor.status, "insufficient", no_predecessor.reason)
        self.assertEqual(no_predecessor.coverage["event_window"]["excluded_input_rows_by_reason"]["left_boundary"], 1)
        self.assertIsNone(no_predecessor.result)

        events[2] = replace(events[2], source_quality="resync")
        degraded = evaluate(_request("absorption_events"), _frame(events))
        self.assertEqual(degraded.status, "insufficient", degraded.reason)
        self.assertEqual(degraded.coverage["event_window"]["exact_segment_count"], 2)
        self.assertEqual(degraded.coverage["event_window"]["excluded_input_rows_by_reason"], {
            "non_exact": 1, "left_boundary": 0, "transition_discontinuity": 1,
        })
        self.assertIsNone(degraded.result)

    def test_absorption_row_budget_prevents_the_quadratic_detector(self):
        frame = _frame(_quiet(ABSORPTION_MAX_ROWS, 1))
        outcome = evaluate(_request("absorption_events"), frame)
        self.assertEqual((outcome.status, outcome.reason.code), ("insufficient", "operation_row_budget"))
        self.assertEqual(outcome.reason.details["max_rows"], ABSORPTION_MAX_ROWS)
        self.assertIsNone(outcome.result)

    def test_wall_evidence_measures_the_same_qualifying_best_bid_only(self):
        events = _events([
            _point(-100, 5, 10), _point(0, 55, 10), _point(5_000, 60, 11), _point(10_000, 52, 12),
            _point(15_000, 52, 11), _point(20_000, 51, 10, ask="100.04"), _point(25_000, 10, 11),
        ])
        request = _request("wall_events")
        frame = _frame(events)
        envelope = evaluate(request, frame)
        self.assertEqual(envelope.status, "ok", envelope.reason)
        self.assertEqual(envelope.method_version, "wall-observed-bbo-v2")
        result = envelope.result
        self.assertEqual(result["semantics"], "persistent_displayed_best_bid_not_l2_or_wall_analysis")
        self.assertEqual(result["parameters"], {
            "min_displayed_quantity": "50", "max_distance_bps": "10", "min_persistence_ms": 20_000,
            "evidence_cap_ms": 60_000,
        })
        self.assertEqual(result["event_count"], 1)
        wall, = result["events"]
        self.assertEqual((wall["side"], wall["price"], wall["initial_displayed_quantity"],
                          wall["minimum_displayed_quantity"], wall["observed_persistence_ms"],
                          wall["signed_bbo_ofi_quantity"], wall["mid_change_ticks"]),
                         ("bid", "100", "55", "51", 20_000, "56", "1"))
        self.assertEqual((wall["start_ts_ms"], wall["observed_end_ts_ms"], wall["end_reason"]),
                         (BASE, BASE + 20_000, "next_quote_breaks_run"))
        self.assertFalse(set(wall) & {"executions", "cancels", "institutional", "participant_id"})

        def put_l2(event):
            q = event.current
            return replace(event, l2=BookL2State(q.symbol, q.venue, q.update_id, q.exchange_ts_ms,
                                               q.received_ts_ms,
                                               ((q.bid_price, q.bid_qty), (Decimal(99), Decimal(1000))),
                                               ((q.ask_price, q.ask_qty),)))

        self.assertEqual(envelope.to_bytes(), evaluate(request, _frame([put_l2(e) for e in events])).to_bytes())
        self.assertEqual(envelope.to_bytes(), evaluate(request, frame_from_bytes(frame_to_bytes(frame))).to_bytes())

    def test_wall_run_cannot_join_across_best_bid_loss_small_size_or_wide_spread(self):
        events = _events([
            _point(-100, 10, 10), _point(0, 55, 10), _point(5_000, 55, 10, "100.01", "100.03"),
            _point(10_000, 55, 10), _point(15_000, 49, 10), _point(20_000, 55, 10, ask="100.40"),
            _point(25_000, 55, 10), _point(30_000, 56, 10),
        ])
        envelope = evaluate(_request("wall_events"), _frame(events))
        self.assertEqual(envelope.status, "ok", envelope.reason)
        self.assertGreater(envelope.result["eligible_anchors"], 0)
        self.assertEqual(envelope.result["event_count"], 0)
        short = evaluate(_request("wall_events"), _frame(events[:4]))
        self.assertEqual((short.status, short.reason.code), ("insufficient", "insufficient_exact_event_windows"))
        self.assertIsNone(short.result)

    def test_wall_cannot_certify_persistence_across_a_derived_quote_hole(self):
        events = _events([_point(ms, 55 + i % 2, 10)
                          for i, ms in enumerate((-100, 0, 5_000, 20_000, 25_000, 30_000))])
        frame = _frame(events)
        self.assertIn("observation_hole", {span.reason for span in frame.exclusions})
        outcome = evaluate(_request("wall_events"), frame)
        self.assertEqual((outcome.status, outcome.reason.code),
                         ("insufficient", "insufficient_exact_event_windows"))
        self.assertEqual(outcome.coverage["event_window"]["excluded_unclosed_anchors_by_reason"], {
            "discontinuity": 2, "open_right_boundary": 2,
        })
        self.assertIsNone(outcome.result)

    def test_wall_cap_counts_all_runs_before_selecting_earliest_details(self):
        points = [_point(-100, 10, 10)]
        for i in range(MAX_EVENT_DETAILS + 2):
            t = i * 30_000
            points.extend(_point(t + n * 5_000, 55 + n % 2, 10) for n in range(5))
            points.append(_point(t + 25_000, 10, 10))
        envelope = evaluate(_request("wall_events", lookback_seconds=900), _frame(_events(points)))
        self.assertEqual(envelope.status, "ok", envelope.reason)
        self.assertEqual(envelope.result["event_count"], MAX_EVENT_DETAILS + 2)
        self.assertEqual(envelope.result["details"], {
            "total": MAX_EVENT_DETAILS + 2, "returned": MAX_EVENT_DETAILS,
            "limit": MAX_EVENT_DETAILS, "capped": True, "selection": "earliest_start_ts_ms_then_update_id",
        })
        self.assertEqual([event["start_ts_ms"] - BASE for event in envelope.result["events"]],
                         [30_000 * i for i in range(MAX_EVENT_DETAILS)])
        self.assertLessEqual(len(envelope.to_bytes()), 16 * 1024)

    def test_flow_has_an_explicit_observed_denominator_on_both_sides(self):
        events = _flow(["continuation", "absorption-", "continuation-", "absorption", "mixed"])
        frame = _frame(events)
        request = _request("flow_response_comparison", horizon="5s")
        envelope = evaluate(request, frame)
        self.assertEqual(envelope.status, "ok", envelope.reason)
        self.assertEqual(envelope.method_version, "signed-quote-response-covered-v2")
        result = envelope.result
        self.assertEqual(result["detector_version"], "signed-quote-response-v2")
        self.assertEqual((result["horizon_ms"], result["max_endpoint_delay_ms"]), (5_000, 1_000))
        self.assertEqual((result["impulse_candidates"], result["eligible_impulses"],
                          result["response_denominator"], result["excluded_impulses"]), (5, 5, 5, 0))
        self.assertEqual((result["continuation_like"], result["absorption_like"], result["mixed_or_neither"]),
                         (2, 2, 1))
        self.assertGreater(envelope.coverage["event_window"]["skipped_overlapping_impulses"], 0)
        self.assertEqual(envelope.to_bytes(), evaluate(request, _frame(events[::-1])).to_bytes())
        self.assertEqual(envelope.to_bytes(), evaluate(request, frame_from_bytes(frame_to_bytes(frame))).to_bytes())

    def test_flow_uses_frozen_tick_and_can_measure_a_zero_class_count(self):
        frame = _frame(_flow(["continuation"] * 5, step="0.10", spread="0.20"), tick=Decimal("0.10"))
        envelope = evaluate(_request("flow_response_comparison", horizon="5s"), frame)
        self.assertEqual(envelope.status, "ok", envelope.reason)
        self.assertEqual((envelope.result["eligible_impulses"], envelope.result["response_denominator"],
                          envelope.result["continuation_like"], envelope.result["absorption_like"],
                          envelope.result["mixed_or_neither"]), (5, 5, 0, 0, 5))

    def test_legacy_flow_comparison_rejects_malformed_degraded_spans(self):
        events = _flow(["continuation"] * 5)
        invalid = (
            {"start_ts_ms": "0", "end_ts_ms": 5_000},
            {"start_ts_ms": 0.5, "end_ts_ms": 5_000},
            {"start_ts_ms": -1, "end_ts_ms": 5_000},
            {"start_ts_ms": 5_000, "end_ts_ms": 4_999},
            {"start_ts_ms": True, "end_ts_ms": 5_000},
            {"start_ts_ms": 0, "end_ts_ms": 5_000, "quality": 7},
            {"start_ts_ms": 0},
            ["not", "a", "span"],
        )
        for spans in (*invalid, {"start_ts_ms": 0, "end_ts_ms": 5_000}):
            with self.subTest(spans=spans):
                result = compare_flow_responses(events, horizon_ms=5_000, degraded_spans=spans,
                                                tick_size=TICK)
                self.assertEqual((result["status"], result["reason"]),
                                 ("not_tested", "invalid_degraded_spans"))
                self.assertNotIn("eligible_impulses", result)

    def test_flow_excludes_gap_late_stale_and_unclosed_endpoints(self):
        request = _request("flow_response_comparison", horizon="5s")
        prefix = ["continuation", "absorption-", "continuation-", "absorption", "mixed"]
        scenarios = (
            ("continuation", (_exclude(36_500, 36_600),), "discontinuity"),
            ("late", (), "late_coverage_quote"),
            ("stale", (), "stale_response_quote"),
            ("open", (), "open_horizon"),
        )
        for mode, spans, excluded_reason in scenarios:
            with self.subTest(mode=mode):
                envelope = evaluate(request, _frame(_flow([*prefix, mode]), exclusions=spans,
                                                    read_delay_ms=10_000))
                self.assertEqual(envelope.status, "ok", envelope.reason)
                self.assertEqual((envelope.result["response_denominator"], envelope.result["excluded_impulses"]),
                                 (5, 1))
                self.assertEqual(envelope.coverage["event_window"]["excluded_impulses_by_reason"][excluded_reason], 1)
        timely = evaluate(request, _frame(_flow([*prefix, "timely_bracket"])))
        self.assertEqual(timely.status, "ok", timely.reason)
        self.assertEqual((timely.result["response_denominator"], timely.result["continuation_like"]), (6, 3))

        for fixture in (_frame(_quiet()), _frame(_flow(prefix[:4]))):
            insufficient = evaluate(request, fixture)
            self.assertEqual((insufficient.status, insufficient.reason.code),
                             ("insufficient", "insufficient_eligible_impulses"))
            self.assertIsNone(insufficient.result)

    def test_quality_and_acquisition_refusals_are_not_observed_zeroes(self):
        events = _quiet()
        request = _request("wall_events")
        for frame, status in (
            (_frame(events, offline=False), "refused"),
            (_frame(events, capped=True), "insufficient"),
            (_frame(events, exclusions=(_exclude(35_000, 35_050),)), "refused"),
            (_frame([*events[:-1], replace(events[-1], source_quality="degraded")]), "refused"),
        ):
            with self.subTest(status=status, frame=frame.snapshot_id):
                outcome = evaluate(request, frame)
                self.assertEqual(outcome.status, status, outcome.reason)
                self.assertIsNone(outcome.result)


if __name__ == "__main__":
    unittest.main()
