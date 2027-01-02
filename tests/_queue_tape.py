"""Two deterministic tapes with equal aggregate flow and distinct queue-only slopes."""

from dataclasses import replace
from decimal import Decimal

from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.ofi import event_contribution

_TICK = Decimal("0.01")


def queue_tape(scale: int, *, symbol: str, venue: str, base: int = 0) -> list[OrderBookEvent]:
    """Every bucket has full OFI 20, queue-only OFI scale*k and k ticks of movement."""
    price = Decimal(100)
    prev = BestQuoteState(symbol=symbol, venue=venue, update_id=0, exchange_ts_ms=base + 9_999, received_ts_ms=base + 9_999,
                          bid_price=price, ask_price=price + _TICK,
                          bid_qty=Decimal(10), ask_qty=Decimal(10))
    events = []
    for i in range(1, 62):  # 60 closed intervals plus one partial tail
        k = i % 3 + 1
        step = scale * k
        # Offsetting ask sizes keep total sampled depth fixed. The price change
        # contributes the difference between full and queue-only OFI.
        for offset, (bid_qty, ask_qty) in enumerate(((8, 10 + step), (10, 10 - step), (10, 10))):
            if offset == 2:
                price += k * _TICK
            ts = base + i * 10_000 + offset
            curr = replace(prev, update_id=prev.update_id + 1, exchange_ts_ms=ts,
                           received_ts_ms=ts, bid_price=price, ask_price=price + _TICK,
                           bid_qty=Decimal(bid_qty), ask_qty=Decimal(ask_qty))
            events.append(OrderBookEvent(prev, curr, event_contribution(prev, curr)))
            prev = curr
    return events
