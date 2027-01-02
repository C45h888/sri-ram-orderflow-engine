"""Live anchor window: proven bound, quote anchor, no frame/quote identity.

The proof's watermark is a *frame* watermark (final_update_id and the frame
exchange time). Tape rows carry *quote* keys, so requiring the watermark pair to
be a durable quote refused every window whose newest committed frame produced no
best-quote transition. These tests pin the corrected invariants:

* the frozen window never contains quotes beyond the proven exchange time;
* the calculation window ends at the newest durable quote inside that range;
* the requested lookback must stay inside the proven range.
"""

from __future__ import annotations

import unittest
from decimal import Decimal

from market_service.market_calculation.frame import TapeRow
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.scenario_inputs import (
    FRAME_CONTEXT_MS, PILOT_LOOKBACK_MS, PROOF_LOOKBACK_MS, _anchor_window,
    _proven_rows,
)
from market_service.runtime.scope import Scope


SCOPE = Scope("SOLUSDT", "futures")
BASE = 1_700_000_000_000
TICK = Decimal("0.01")


def _event(update_id: int, exchange_ts_ms: int) -> OrderBookEvent:
    previous = BestQuoteState(
        symbol=SCOPE.symbol, venue=SCOPE.venue, update_id=update_id - 1,
        exchange_ts_ms=exchange_ts_ms - 500, received_ts_ms=exchange_ts_ms - 475,
        bid_price=Decimal("100.00"), bid_qty=Decimal(1),
        ask_price=Decimal("100.01"), ask_qty=Decimal(1),
    )
    current = BestQuoteState(
        symbol=SCOPE.symbol, venue=SCOPE.venue, update_id=update_id,
        exchange_ts_ms=exchange_ts_ms, received_ts_ms=exchange_ts_ms + 25,
        bid_price=Decimal("100.01"), bid_qty=Decimal(1),
        ask_price=Decimal("100.02"), ask_qty=Decimal(1),
    )
    return OrderBookEvent(previous, current, event_contribution(previous, current), "exact_feed")


def _row(update_id: int, exchange_ts_ms: int) -> TapeRow:
    event = _event(update_id, exchange_ts_ms)
    return TapeRow(event, event.current.received_ts_ms)


class ProvenRangeTests(unittest.TestCase):
    def test_proof_covers_one_context_window_more_than_the_request(self):
        self.assertEqual(PROOF_LOOKBACK_MS, PILOT_LOOKBACK_MS + FRAME_CONTEXT_MS)

    def test_quotes_beyond_the_proven_time_are_dropped(self):
        rows = [_row(1, BASE), _row(2, BASE + 1_000), _row(3, BASE + 2_000)]
        kept = _proven_rows(rows, BASE + 1_000)
        self.assertEqual([row.event.current.update_id for row in kept], [1, 2])

    def test_quote_exactly_at_the_proven_time_is_kept(self):
        rows = [_row(1, BASE), _row(2, BASE + 1_000)]
        self.assertEqual(len(_proven_rows(rows, BASE + 1_000)), 2)


class AnchorWindowTests(unittest.TestCase):
    def test_window_ends_at_the_anchor(self):
        anchor_ms = BASE + 30_000
        proven_start_ms = anchor_ms - PILOT_LOOKBACK_MS - 10_000
        self.assertEqual(
            _anchor_window(anchor_ms, proven_start_ms, PILOT_LOOKBACK_MS),
            (anchor_ms - PILOT_LOOKBACK_MS, anchor_ms),
        )

    def test_anchor_lag_inside_the_proven_margin_is_admitted(self):
        # Anchor lags the frame watermark by 30s; the proven range carries 60s
        # of margin, so the full requested lookback is still proven.
        watermark_ms = BASE + 600_000
        anchor_ms = watermark_ms - 30_000
        proven_start_ms = watermark_ms - PROOF_LOOKBACK_MS
        self.assertIsNotNone(_anchor_window(anchor_ms, proven_start_ms, PILOT_LOOKBACK_MS))

    def test_anchor_lag_beyond_the_proven_margin_is_refused(self):
        watermark_ms = BASE + 600_000
        anchor_ms = watermark_ms - (FRAME_CONTEXT_MS + 1)
        proven_start_ms = watermark_ms - PROOF_LOOKBACK_MS
        self.assertIsNone(_anchor_window(anchor_ms, proven_start_ms, PILOT_LOOKBACK_MS))

    def test_window_start_equal_to_proven_start_is_admitted(self):
        anchor_ms = BASE + PILOT_LOOKBACK_MS
        self.assertEqual(
            _anchor_window(anchor_ms, BASE, PILOT_LOOKBACK_MS),
            (BASE, anchor_ms),
        )

    def test_frame_watermark_pair_need_not_be_a_quote_key(self):
        """The regression: a newest committed frame with no quote transition.

        The old adapter required (proven_through_ms, frame final_update_id) to be
        a durable quote key. A frame that produced no best-quote transition has
        no such row, so the window was refused even though continuity was proven.
        """
        watermark_ms = BASE + 600_000
        frame_final_update_id = 9_999_999
        rows = [_row(1, watermark_ms - 20_000), _row(2, watermark_ms - 5_000)]
        proven = _proven_rows(rows, watermark_ms)
        keys = {(row.event.current.exchange_ts_ms, row.event.current.update_id) for row in proven}
        self.assertNotIn((watermark_ms, frame_final_update_id), keys)
        anchor_ms = max(key[0] for key in keys)
        self.assertIsNotNone(
            _anchor_window(anchor_ms, watermark_ms - PROOF_LOOKBACK_MS, PILOT_LOOKBACK_MS)
        )


if __name__ == "__main__":
    unittest.main()
