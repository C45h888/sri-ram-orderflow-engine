"""Route C must build point-in-time features from the actual replay tape."""

from __future__ import annotations

from dataclasses import replace
from decimal import ROUND_UP, Decimal, localcontext


import market_service.microstructure as fm
from market_service.microstructure.fitting_common import ARITHMETIC
from market_service.microstructure.fitting_route_c import feature_schema_hash

SYMBOL = "BTCUSDT"
VENUE = "spot"
TICK = Decimal("0.01")


def _quote(
    update_id: int, ts: int, bid_qty: str, *, bid: str = "100",
    ask: str = "102", ask_qty: str = "2",
) -> fm.BestQuoteState:
    return fm.BestQuoteState(
        symbol=SYMBOL, venue=VENUE, update_id=update_id, exchange_ts_ms=ts,
        received_ts_ms=ts, bid_price=Decimal(bid), bid_qty=Decimal(bid_qty),
        ask_price=Decimal(ask), ask_qty=Decimal(ask_qty),
    )


def _events(*quotes: fm.BestQuoteState) -> list[fm.OrderBookEvent]:
    return [fm.OrderBookEvent(prev, curr, fm.event_contribution(prev, curr))
            for prev, curr in zip(quotes, quotes[1:])]


def _regression_tape() -> list[fm.OrderBookEvent]:
    # +1 at the anchor, then +30 when both prices rise 5.5s later.
    return _events(
        _quote(1, 10_100, "1"),
        _quote(2, 11_000, "2"),
        _quote(3, 16_500, "28", bid="100.01", ask="102.01"),
    )


def _tie_tape() -> list[fm.OrderBookEvent]:
    # The first quote is only transition context outside the sliced window;
    # it does not count as a depth sample. The 20_000 event starts a new bucket.
    # The third bucket's mean depth divides exactly, so the published value
    # depends on the precision context it was computed in.
    return _events(
        _quote(1, 10_100, "1"),
        _quote(2, 11_000, "2"),
        _quote(3, 11_000, "4"),
        _quote(4, 19_999, "28", bid="100.01", ask="102.01"),
        _quote(5, 20_000, "29", bid="100.01", ask="102.01"),
        _quote(6, 20_500, "28", bid="100.01", ask="102.01"),
    )


def _replay(events, *, intervals=None, spans=None):
    if intervals is None:
        intervals = fm.replay_intervals(events, interval_ms=10_000)
    # The replay window is a declared time range, not a function of the order
    # the tape is supplied in: it is the span of the events' exchange times.
    # Deriving it from the first and last supplied event instead would make a
    # reversed tape declare an inverted window, which the frozen-window
    # contract now refuses.
    stamps = [event.current.exchange_ts_ms for event in events]
    return fm.replay_forward_window(
        events, intervals, symbol=SYMBOL, venue=VENUE, tick_size=TICK,
        window_start_ms=min(stamps), window_end_ms=max(stamps), degraded_spans=spans,
    )


def test_future_quote_changes_label_and_closed_interval_not_anchor_vector():
    tape = _regression_tape()
    prefix, _, prefix_pairs, _ = _replay(tape[:1])
    full, _, full_pairs, _ = _replay(tape)

    assert full[0].to_dict() == prefix[0].to_dict()
    assert full[0].fields["ofi_10s"] == "1"
    assert full[0].fields["ad_10s"] == "2"
    assert full[1].fields["ofi_10s"] == "31"
    assert full[1].fields["ad_10s"] == "8.5"
    assert prefix_pairs[0].excluded[5_000] == "end_of_window"
    assert full_pairs[0].y_ticks[5_000] == "1"
    assert full_pairs[0].price_source == "microstructure_mid"
    assert full_pairs[0].x == full[0]

    # Legacy A/B still see closed-interval OFI/AD and their frozen estimator.
    (closed,) = fm.replay_intervals(tape, interval_ms=10_000)
    assert (closed.ofi, closed.average_depth) == (Decimal(31), Decimal("8.5"))
    assert closed.depth_estimator == "event_mean_best_bid_ask_v1"


def test_every_prefix_is_stable_across_ties_and_bucket_boundaries():
    tape = _tie_tape()
    full, _, _, _ = _replay(tape)
    for index in range(1, len(tape) + 1):
        prefix, _, prefix_pairs, _ = _replay(tape[:index])
        assert prefix == full[:index]
        assert [pair.x for pair in prefix_pairs] == prefix

    assert [v.fields["ofi_10s"] for v in full] == ["1", "3", "33", "1", "0"]
    # The mean depth is a division, so it is only defined against a named
    # precision context. The canonical ARITHMETIC context is the one the
    # production forward population already used; the offline replay must
    # publish the same value for the same tape.
    with localcontext(ARITHMETIC):
        expected_ad = [
            Decimal(2), Decimal("2.5"), Decimal(20) / 3, Decimal("15.5"), Decimal("15.25"),
        ]
    assert [Decimal(v.fields["ad_10s"]) for v in full] == expected_ad
    assert full[0].def_versions["ofi_10s"] == "interval_ofi_prefix_reset-v3"
    assert full[0].def_versions["ad_10s"] == "event_mean_best_bid_ask_prefix_reset_v2"
    legacy_defs = dict(full[0].def_versions, ofi_10s="interval_ofi-v2",
                       ad_10s="event_mean_best_bid_ask_v1")
    assert full[0].feature_schema_hash != feature_schema_hash(
        vector_version=full[0].vector_version, feature_keys=full[0].feature_keys,
        def_versions=legacy_defs,
    )


def test_feature_values_do_not_depend_on_the_ambient_decimal_context():
    # The same tape must publish the same feature values whatever context the
    # caller happens to be running in: identical versioned inputs must produce
    # identical typed outputs. The mean depth is a division, so it is the
    # field that exposes an ambient-precision dependency.
    tape = _tie_tape()
    baseline = _replay(tape)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 6, ROUND_UP
        assert _replay(tape) == baseline


def test_out_of_order_tape_does_not_expose_a_later_exchange_timestamp():
    tape = _regression_tape()
    ordered, _, _, _ = _replay(tape)
    unordered, _, _, _ = _replay(tape[::-1])
    # Event-time features are calculated as of the anchor, but vector output
    # remains aligned with the supplied tape order.
    assert unordered == ordered[::-1]


def test_quality_spans_stay_window_scoped():
    tape = _events(
        _quote(0, 10_000, "1"), _quote(1, 11_000, "2"), _quote(2, 12_000, "3"),
        _quote(3, 13_000, "4"), _quote(4, 16_000, "5"), _quote(5, 17_000, "6"),
    )
    tape[1] = replace(tape[1], source_quality="sequence_gap")
    spans = [
        {"start_ts_ms": 1_000, "end_ts_ms": 2_000, "quality": "old_gap"},
        {"start_ts_ms": 13_500, "end_ts_ms": 15_000, "quality": "capture_gap"},
    ]
    vectors, _, pairs, log = _replay(tape, spans=spans)
    assert vectors[0].quality == "exact_feed"
    assert vectors[1].quality == "sequence_gap"
    assert pairs[0].y_ticks[1_000] == "0"  # touching a span start is not crossing it
    assert pairs[0].excluded[5_000] == "capture_gap"
    assert pairs[1].excluded[1_000] == "sequence_gap"
    assert pairs[3].y_ticks[1_000] == "0"  # recovered; old spans don't poison the window
    assert pairs[4].excluded[1_000] == "end_of_window"
    assert log["excluded_total"] == sum(len(pair.excluded) for pair in pairs)


def test_future_degradation_cannot_regrade_anchor_and_recovery_restarts_prefix():
    tape = _regression_tape()
    tape[-1] = replace(tape[-1], source_quality="sequence_gap")
    tape.extend(_events(
        tape[-1].current,
        _quote(4, 17_000, "30", bid="100.01", ask="102.01"),
        _quote(5, 18_000, "31", bid="100.01", ask="102.01"),
    ))
    (interval,) = fm.replay_intervals(tape, interval_ms=10_000)
    spans = [{"start_ts_ms": 15_000, "end_ts_ms": 17_000, "quality": "capture_gap"}]
    prefix, _, _, _ = _replay(tape[:1])
    # Some callers can supply closed bucket metadata that summarizes future
    # degradation. It is not an event-time input, including field presence.
    full, _, pairs, _ = _replay(tape, intervals=[replace(
        interval, quality="insufficient", average_depth=None,
    )], spans=spans)
    absent, _, _, _ = _replay(tape, intervals=[])
    assert full[0].to_dict() == prefix[0].to_dict()
    assert full == absent
    assert pairs[0].excluded[5_000] == "capture_gap"
    assert full[1].quality == "sequence_gap"
    assert "ofi_10s" not in full[1].fields and "ad_10s" not in full[1].fields
    assert full[2].quality == "exact_feed"
    assert full[2].fields["ofi_10s"] == "2"
    assert full[2].fields["ad_10s"] == "16"
    assert pairs[2].y_ticks[1_000] == "0"
    assert full[3].fields["ofi_10s"] == "3"
    assert full[3].fields["ad_10s"] == "16.25"
