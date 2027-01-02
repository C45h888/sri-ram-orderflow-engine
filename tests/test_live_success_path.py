"""Live success path: the coverage update must not depend on removed state.

`evaluate_live` used to derive the proven window end from a frame/quote identity
tuple that the anchor-window correction removed. The refusal paths returned
before that block, so only a completed evaluation exposed the stale reference.
This test drives the success path with fake stores and pins the reported window.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from decimal import Decimal
from unittest.mock import patch

from market_service.market_calculation.contracts import (
    CalculationEnvelope, parse_request,
)
from market_service.market_calculation.frame import TapeRow, TapeSlice, TickEvidence, freeze_frame
from market_service.market_calculation.live_tools import PILOT_SCOPE
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.ofi import event_contribution
from market_service.runtime import scenario_inputs as si


BASE = 1_700_000_000_000
TICK = Decimal("0.01")


def _events(count: int = 8) -> list[OrderBookEvent]:
    quotes = []
    for index in range(count + 1):
        exchange = BASE - 1 if index == 0 else BASE + (index - 1) * 10_000
        bid = Decimal("100.00") + Decimal(index % 5) * TICK
        quotes.append(BestQuoteState(
            symbol=PILOT_SCOPE.symbol, venue=PILOT_SCOPE.venue, update_id=index,
            exchange_ts_ms=exchange, received_ts_ms=exchange + 25,
            bid_price=bid, bid_qty=Decimal(1), ask_price=bid + TICK, ask_qty=Decimal(1),
        ))
    return [
        OrderBookEvent(previous, current, event_contribution(previous, current), "exact_feed")
        for previous, current in zip(quotes, quotes[1:])
    ]


def _frame(events: list[OrderBookEvent]):
    read_at_ms = events[-1].current.exchange_ts_ms + 500
    source = TapeSlice(
        kind="fixture", cutoff_ms=read_at_ms, watermark="fixture:live-success-v1",
        rows=tuple(TapeRow(event, event.current.received_ts_ms) for event in events),
    )
    return freeze_frame(
        scope=PILOT_SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1,
        tick=TickEvidence(scope=PILOT_SCOPE, size=TICK, price_unit="USDT",
                          source="synthetic fixture", version="fixture-ticks-v1",
                          observed_at_ms=BASE - 1_000),
        slices=(source,), offline_fixture=True,
    )


class LiveSuccessPathTests(unittest.TestCase):
    def test_completed_evaluation_reports_the_proven_window(self):
        events = _events()
        frame = _frame(events)
        anchor = frame.anchor
        proven_through_ms = anchor.current.exchange_ts_ms
        read_at_ms = frame.read_at_ms
        start_ms = proven_through_ms - si.PILOT_LOOKBACK_MS

        pg_rows = [{
            "payload": event.to_dict(),
            "update_id": event.current.update_id,
            "exchange_ts_ms": event.current.exchange_ts_ms,
            "received_ts_ms": event.current.received_ts_ms,
            "source_quality": event.source_quality,
            "captured_at_ms": event.current.received_ts_ms,
        } for event in events]
        evidence = {
            "window": {"start_ms": start_ms, "end_ms": read_at_ms, "proof_end_ms": proven_through_ms},
        }
        proof = {
            "status": "proven", "live_eligible": True,
            "proven_through_ms": proven_through_ms,
            "watermark": {"committed_update_id": anchor.current.update_id},
            "policy_version": "capture-continuity-v2", "findings": [],
        }
        computed = CalculationEnvelope(
            "ofi_exceedance", "ofi-exceedance-v2", "offline-fixture-v2",
            {"operation": "ofi_exceedance"}, "ok", None,
            {"id": "snapshot-x", "as_of_ms": proven_through_ms,
             "anchor_update_id": anchor.current.update_id, "read_at_ms": read_at_ms},
            {"live_eligible": True, "continuity": "proven"}, [], {"exceedance": "0"},
        )

        async def read_postgres(self, *, lookback_ms=si.PROOF_LOOKBACK_MS):
            return read_at_ms, evidence, pg_rows, False

        async def read_redis(self, *, start_ms, end_ms):
            return [TapeRow(event, event.current.received_ts_ms) for event in events], False, {}

        def fake_evaluate(request, inputs, *, live_attestation=None):
            return computed

        evaluator = si.LiveScenarioEvaluator(redis=object(), postgres=object(), scope=PILOT_SCOPE)

        async def go():
            with patch.object(si.LiveScenarioEvaluator, "_read_postgres", read_postgres), \
                 patch.object(si.LiveScenarioEvaluator, "_read_redis", read_redis), \
                 patch.object(si, "verify_continuity", return_value=proof), \
                 patch.object(si, "freeze_frame", return_value=frame), \
                 patch.object(si, "evaluate", fake_evaluate):
                request = parse_request(json.dumps({
                    "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
                    "venue": "futures", "target_price": "101.005", "horizon": "15m",
                    "interval_seconds": 10, "fit_window_minutes": 20,
                    "distribution_lookback_minutes": 20,
                }).encode("utf-8"))
                return await evaluator.evaluate_live(request)

        envelope = asyncio.run(go())
        self.assertEqual(envelope.status, "ok")
        window = envelope.coverage["postgres_window"]
        self.assertEqual(window["proven_through_ms"], proven_through_ms)
        self.assertEqual(window["proven_from_ms"], start_ms)
        self.assertEqual(envelope.coverage["live_read_at_ms"], read_at_ms)


if __name__ == "__main__":
    unittest.main()
