"""Frame clock policy: skew tolerance, exact causality guards, version tag.

These are contract tests for the D1 correction, not implementation mirrors.
They pin three distinct rules that must not collapse into one:

* exchange-vs-receive skew is bounded by the capture-continuity policy owner;
* intra-writer ordering (previous -> current) stays exact;
* availability (published before received) stays exact.
"""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from decimal import Decimal

from market_service.market_calculation import parse_request
from market_service.market_calculation.frame import (
    CLOCK_SKEW_MS, FRAME_VERSION, FrameError, TapeRow, TapeSlice, TickEvidence,
    frame_from_document, frame_to_document, freeze_frame,
)
from market_service.microstructure.continuity import DEFAULT_POLICY
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.scope import Scope


SCOPE = Scope("SOLUSDT", "futures")
BASE = 1_700_000_000_000
TICK = Decimal("0.01")


def _quote(index: int, bid: Decimal, *, lag_ms: int = 25) -> BestQuoteState:
    exchange = BASE - 1 if index == 0 else BASE + (index - 1) * 10_000
    return BestQuoteState(
        symbol=SCOPE.symbol, venue=SCOPE.venue, update_id=index,
        exchange_ts_ms=exchange, received_ts_ms=exchange + lag_ms,
        bid_price=bid, bid_qty=Decimal(1), ask_price=bid + TICK, ask_qty=Decimal(1),
    )


def _event(previous: BestQuoteState, current: BestQuoteState) -> OrderBookEvent:
    return OrderBookEvent(
        previous, current, event_contribution(previous, current), "exact_feed",
    )


def _tick() -> TickEvidence:
    return TickEvidence(
        scope=SCOPE, size=TICK, price_unit="USDT", source="synthetic fixture",
        version="fixture-ticks-v1", observed_at_ms=BASE - 1_000,
    )


def _slice(events: list[OrderBookEvent]) -> TapeSlice:
    cutoff = events[-1].current.exchange_ts_ms + 500
    return TapeSlice(
        kind="fixture", cutoff_ms=cutoff, watermark="fixture:clock-policy-v1",
        rows=tuple(TapeRow(event, event.current.received_ts_ms) for event in events),
    )


def _freeze(events: list[OrderBookEvent]) -> object:
    return freeze_frame(
        scope=SCOPE, read_at_ms=events[-1].current.exchange_ts_ms + 500,
        start_ms=BASE - 1, tick=_tick(), slices=(_slice(events),), offline_fixture=True,
    )


def _pair(*, lag_ms: int = 25, previous_lag: int | None = None) -> list[OrderBookEvent]:
    """One event whose two quotes share a receive lag unless overridden.

    Live receive-clock skew is a property of the writer, so both quotes of an
    event carry it; intra-writer ordering must therefore stay intact.
    """
    previous = _quote(0, Decimal("100.00"), lag_ms=lag_ms if previous_lag is None else previous_lag)
    current = _quote(1, Decimal("100.01"), lag_ms=lag_ms)
    return [_event(previous, current)]


class QuoteClockSkewTests(unittest.TestCase):
    def test_bound_has_one_owner(self):
        self.assertEqual(CLOCK_SKEW_MS, DEFAULT_POLICY.max_clock_skew_ms)
        self.assertGreater(CLOCK_SKEW_MS, 0)

    def test_frame_version_is_v2(self):
        self.assertEqual(FRAME_VERSION, "best-quote-frame-v2")

    def test_sub_second_receive_jitter_is_admitted(self):
        # The observed live failure: local receive a few ms behind exchange.
        frame = _freeze(_pair(lag_ms=-62))
        self.assertEqual(len(frame.events), 1)

    def test_skew_at_the_bound_is_admitted(self):
        frame = _freeze(_pair(lag_ms=-CLOCK_SKEW_MS))
        self.assertEqual(len(frame.events), 1)

    def test_skew_beyond_the_bound_is_refused(self):
        with self.assertRaisesRegex(FrameError, "incompatible_source_clocks"):
            _freeze(_pair(lag_ms=-(CLOCK_SKEW_MS + 1)))

    def test_positive_lag_is_unaffected(self):
        frame = _freeze(_pair(lag_ms=25))
        self.assertEqual(len(frame.events), 1)


class ExactCausalityGuardTests(unittest.TestCase):
    def test_intra_writer_receive_order_stays_exact(self):
        with self.assertRaisesRegex(FrameError, "incompatible_source_clocks"):
            _freeze(_pair(lag_ms=25, previous_lag=40))

    def test_availability_stays_exact_one_millisecond(self):
        events = _pair()
        row = TapeRow(events[0], events[0].current.received_ts_ms - 1)
        source = replace(_slice(events), rows=(row,), cutoff_ms=row.available_at_ms)
        with self.assertRaisesRegex(FrameError, "incompatible_source_clocks"):
            freeze_frame(
                scope=SCOPE, read_at_ms=events[-1].current.exchange_ts_ms + 500,
                start_ms=BASE - 1, tick=_tick(), slices=(source,), offline_fixture=True,
            )


class FrameVersionBoundaryTests(unittest.TestCase):
    def test_v1_document_is_not_loadable_under_v2(self):
        document = frame_to_document(_freeze(_pair()))
        self.assertEqual(document["frame_version"], "best-quote-frame-v2")
        document["frame_version"] = "best-quote-frame-v1"
        with self.assertRaisesRegex(FrameError, "invalid_frame_document"):
            frame_from_document(document)

    def test_v2_document_round_trips(self):
        frame = _freeze(_pair())
        restored = frame_from_document(frame_to_document(frame))
        self.assertEqual(restored.snapshot_id, frame.snapshot_id)
        self.assertEqual(restored.events, frame.events)


class IntegrityClassificationTests(unittest.TestCase):
    """A frozen-frame failure is a domain gate, not an operational fault."""

    @staticmethod
    def _request():
        return parse_request(json.dumps({
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.005", "horizon": "15m",
        }).encode("utf-8"))

    def test_evidence_failures_are_refusals(self):
        from market_service.runtime.scenario_inputs import _integrity_problem

        for code in (
            "incompatible_source_clocks", "invalid_quote_order", "invalid_quote_quality",
            "conflicting_tape_rows", "tick_grid_mismatch", "scope_mismatch",
        ):
            with self.subTest(code=code):
                envelope = _integrity_problem(self._request(), FrameError(code))
                self.assertEqual(envelope.status, "refused")
                self.assertEqual(envelope.reason.code, "tape_integrity_failed")
                self.assertEqual(envelope.reason.details["detail"], code)

    def test_budget_and_bound_failures_stay_errors(self):
        from market_service.runtime.scenario_inputs import _integrity_problem

        for code in (
            "source_budget_exceeded", "exclusion_budget_exceeded", "invalid_read_bounds",
            "tick_metadata_unavailable", "invalid_source_cutoff",
        ):
            with self.subTest(code=code):
                envelope = _integrity_problem(self._request(), FrameError(code))
                self.assertEqual(envelope.status, "error")
                self.assertEqual(envelope.reason.code, "tape_integrity_failed")


if __name__ == "__main__":
    unittest.main()
