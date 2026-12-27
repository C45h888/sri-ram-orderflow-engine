"""First-passage labels require an advancing quote transition through resolution."""

from dataclasses import replace
from decimal import Decimal

import pytest

from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.ofi import event_contribution
from market_service.microstructure.target_hypothesis import build_target_hypothesis
from market_service.microstructure.target_replay import score_target_history

_ANCHOR = 2_000_000
_MARKET = {"symbol": "SOLUSDT", "venue": "futures"}
_QUESTION = {
    **_MARKET, "hypothesis_id": "test", "as_of_ms": _ANCHOR,
    "horizon": "15m", "expires_at_ms": _ANCHOR + 900_000,
    "direction": "up", "reference_price": "100", "target_price": "101",
    "invalidation_price": "99", "prediction": "touch", "ofi": "1",
}


def _quote(i: int, price: int) -> BestQuoteState:
    ts = _ANCHOR + i * 10_000
    half = Decimal("0.5")
    return BestQuoteState(
        **_MARKET, update_id=100 + i, exchange_ts_ms=ts, received_ts_ms=ts + 10,
        bid_price=price - half, ask_price=price + half,
        bid_qty=Decimal(2 + i % 2), ask_qty=Decimal(1),
    )


def _tape(quotes):
    return [OrderBookEvent(a, b, event_contribution(a, b)) for a, b in zip(quotes, quotes[1:])]


@pytest.mark.parametrize("fault", [
    {"update_id": 99}, {"update_id": 100}, {"received_ts_ms": _ANCHOR + 9},
])
@pytest.mark.parametrize("price", [101, 99, 100])
def test_bad_first_transition_cannot_supply_a_barrier_or_clean_no_touch(fault, price):
    quotes = [_quote(i, price if i == 1 else 100) for i in range(91)]
    quotes[1] = replace(quotes[1], **fault)
    report = score_target_history([_QUESTION], _tape(quotes))
    row, group = report["scores"][0], report["groups"][0]
    assert (row["outcome"], row["reason"]) == ("gap", "incompatible_transition_order")
    assert row["comparison"] == "censored"
    assert row["actual"] is row["correct"] is row["resolved_at_ms"] is None
    assert group["n_matched"] == 0 and group["accuracy"] is None


def test_check_uses_the_event_predecessor_even_after_unpublished_unchanged_quotes():
    events = _tape([_quote(i, 101 if i == 2 else 100) for i in range(91)])
    # A skipped update can advance the predecessor beyond the last published
    # quote, but the new transition still has to advance beyond that predecessor.
    event = events[1]
    events[1] = replace(event, previous=replace(event.previous, update_id=event.current.update_id))
    row = score_target_history([_QUESTION], events)["scores"][0]
    assert (row["outcome"], row["reason"]) == ("gap", "incompatible_transition_order")


@pytest.mark.parametrize(("price", "outcome"), [(101, "reached"), (99, "invalidated")])
def test_later_broken_transition_cannot_erase_a_resolved_barrier(price, outcome):
    quotes = [_quote(i, price if i == 1 else 100) for i in range(91)]
    quotes[2] = replace(quotes[2], update_id=quotes[1].update_id)
    row = score_target_history([_QUESTION], _tape(quotes))["scores"][0]
    assert row["outcome"] == outcome and row["comparison"] == "matched"
    assert row["resolved_at_ms"] == quotes[1].exchange_ts_ms


def test_equal_receive_clocks_are_legal_when_update_id_advances():
    quotes = [_quote(i, 101 if i == 1 else 100) for i in range(91)]
    quotes[0] = replace(quotes[0], received_ts_ms=quotes[1].received_ts_ms)
    row = score_target_history([_QUESTION], _tape(quotes))["scores"][0]
    assert row["outcome"] == "reached"


def test_corrupt_historical_hit_cannot_satisfy_four_path_minimum():
    # Four disjoint paths with hits at the first observation, then a positive
    # final minute that aligns flow, price response and queue imbalance.
    def price(i):
        if 354 <= i < 360:
            return 99
        return 101 if i % 90 == 1 else 100

    quotes = [_quote(i, price(i)) for i in range(-1, 361)]
    args = {**_MARKET, "target_price": "101", "horizon": "15m"}
    clean = build_target_hypothesis(_tape(quotes), **args)
    assert clean["prediction"] == "touch"
    assert clean["prior_paths"] == {"touch": 4, "no_touch": 0, "excluded": 0}
    quotes[2] = replace(quotes[2], update_id=quotes[1].update_id)
    broken = build_target_hypothesis(_tape(quotes), **args)
    assert broken["prior_paths"] == {"touch": 3, "no_touch": 0, "excluded": 1}
    assert broken["prediction"] == "abstain"
    assert broken["reason"] == "insufficient completed comparable paths"
