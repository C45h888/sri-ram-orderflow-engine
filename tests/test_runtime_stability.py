"""Regression tests for data continuity, numerical safety, freshness and target replay."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal

import pytest

import market_service.microstructure as fm
from market_service.microstructure.fitting_route_c import _ols_diagnostics, _solve_ols
from market_service.microstructure.hypothesis import test_hypothesis
from market_service.microstructure.orderbook import BookGapError, OrderBookReconstructor
from market_service.microstructure.target_hypothesis import build_target_hypothesis
from market_service.microstructure.target_replay import score_target, score_target_history
from market_service.runtime.freshness import evaluate_freshness


def _quote(i, ts, bid="100", ask="101", bid_qty="2", ask_qty="3", venue="futures"):
    return fm.BestQuoteState(
        symbol="SOLUSDT", venue=venue, update_id=i, exchange_ts_ms=ts,
        received_ts_ms=ts, bid_price=Decimal(bid), bid_qty=Decimal(bid_qty),
        ask_price=Decimal(ask), ask_qty=Decimal(ask_qty),
    )


def _events(quotes):
    return [fm.OrderBookEvent(a, b, fm.event_contribution(a, b))
            for a, b in zip(quotes, quotes[1:])]


def _frozen_tape(count: int = 130) -> list[dict]:
    """BTCUSDT/spot quote tape used by the descriptive-hypothesis test."""
    base_ts = 1_760_000_000_000
    tick = Decimal("0.01")
    quotes = []
    for i in range(count + 1):
        mid = Decimal(100) + Decimal(i * i * 17 % 41) * tick
        half = Decimal(1 + i * 13 % 6) * tick
        quotes.append(fm.BestQuoteState(
            symbol="BTCUSDT", venue="spot", update_id=i,
            exchange_ts_ms=base_ts + i * 1000, received_ts_ms=base_ts + i * 1000,
            bid_price=mid - half, ask_price=mid + half,
            bid_qty=Decimal(1 + i * i * 19 % 71) / 10,
            ask_qty=Decimal(1 + (i * 37 + i * i * 7) % 97) / 10,
        ))
    return [fm.OrderBookEvent(a, b, fm.event_contribution(a, b)).to_dict()
            for a, b in zip(quotes, quotes[1:])]


def test_futures_pu_chain_is_required_after_bootstrap_and_bad_frame_does_not_mutate():
    book = OrderBookReconstructor("SOLUSDT", "futures")
    book.bootstrap({"lastUpdateId": 100, "bids": [["100", "2"]], "asks": [["101", "3"]]},
                   received_ts_ms=1)
    bad = fm.DepthDelta.from_binance(
        {"s": "SOLUSDT", "U": 200, "u": 210, "pu": 180, "E": 100,
         "b": [["100", "9"]]}, venue="futures", received_ts_ms=101)
    with pytest.raises(BookGapError):
        book.apply(bad, bridging=True)
    assert book.last_update_id == 100 and book.bids[Decimal("100")] == Decimal("2")
    good = replace(bad, previous_update_id=100)
    event = book.apply(good, bridging=True)
    assert event is not None and event.source_quality == "bootstrap"
    assert book.last_update_id == 210
    with pytest.raises(BookGapError):
        book.apply(replace(good, first_update_id=300, final_update_id=310,
                           previous_update_id=None))
    assert book.last_update_id == 210
    # Duplicate inside the applied range is ignored without a gap.
    assert book.apply(replace(good, final_update_id=210)) is None


def test_interval_replay_marks_partial_and_gap_buckets_and_resets_prefix():
    quotes = [_quote(0, 1_000), _quote(1, 11_000, bid_qty="5"),
              _quote(2, 21_000, bid_qty="7"), _quote(3, 31_000, bid_qty="9")]
    events = _events(quotes)
    intervals = fm.replay_intervals(
        events, interval_ms=10_000,
        degraded_spans=[{"start_ts_ms": 20_500, "end_ts_ms": 30_500,
                         "quality": "capture_gap"}],
    )
    assert intervals[0].quality == "partial"  # starts mid-bucket
    assert intervals[1].quality == "sequence_gap"
    assert intervals[-1].quality == "sequence_gap"  # intersects the trailing gap
    prefixes = fm.replay_interval_prefixes(
        events, interval_ms=10_000,
        degraded_spans=[{"start_ts_ms": 20_500, "end_ts_ms": 30_500,
                         "quality": "capture_gap"}],
    )
    assert prefixes[0] is not None and prefixes[1] is None
    # Recovery starts a fresh prefix instead of carrying pre-gap OFI.
    assert prefixes[2][0] == events[2].contribution


def test_ols_inverse_and_hc0_standard_error_match_closed_form():
    X = [[Decimal(1), Decimal(0)], [Decimal(1), Decimal(1)], [Decimal(1), Decimal(2)]]
    y = [Decimal(2), Decimal(0), Decimal(4)]
    solved = _solve_ols(X, y)
    assert solved is not None
    beta, inverse = solved
    assert abs(beta[0] - 1) < Decimal("1e-40")
    assert abs(beta[1] - 1) < Decimal("1e-40")
    expected_inverse = [[Decimal(5) / 6, -Decimal("0.5")],
                        [-Decimal("0.5"), Decimal("0.5")]]
    assert all(abs(a - b) < Decimal("1e-25")
               for row_a, row_b in zip(inverse, expected_inverse)
               for a, b in zip(row_a, row_b))
    se = _ols_diagnostics(X, y, beta, inverse)["stderr"][1]
    # HC0 slope variance = sum((x_i - xbar)^2 * e_i^2) / sum((x_i-xbar)^2)^2
    residuals = [Decimal(0), Decimal(-1), Decimal(1)]
    expected = (Decimal(1) * residuals[1] ** 2 + Decimal(1) * residuals[2] ** 2).sqrt() / Decimal(2)
    assert abs(se - expected) < Decimal("1e-25")


def _sol_blowup_tape():
    from random import Random

    tick = fm.resolve_tick_size("SOLUSDT", "futures")
    rng = Random(0)
    bid = Decimal("150.0")
    quotes = []
    for i in range(501):
        ts = 1_000_000 + i * 200
        bid += tick * rng.randrange(-1, 2)
        quotes.append(fm.BestQuoteState(
            symbol="SOLUSDT", venue="futures", update_id=i,
            exchange_ts_ms=ts, received_ts_ms=ts, bid_price=bid,
            bid_qty=Decimal(rng.randrange(1, 100)) / 100,
            ask_price=bid + tick * (2 if i == 500 else 1),
            ask_qty=Decimal(rng.randrange(1, 100)) / 100,
        ))
    events = _events(quotes)
    vectors, _mids, pairs, _ = fm.replay_forward_window(
        events, symbol="SOLUSDT", venue="futures", tick_size=tick,
        window_start_ms=1_000_000, window_end_ms=1_100_000, degraded_spans=[],
    )
    fit, _ = fm.fit_forward_ols(
        pairs, symbol="SOLUSDT", venue="futures", horizon_ms=5_000)
    return fit, vectors


def test_unsupported_live_notional_forecast_is_refused_not_emitted():
    fit, vectors = _sol_blowup_tape()
    assert fit.status in ("validated", "provisional")
    with pytest.raises(ValueError, match="outside_fitted_support"):
        fm.predict_distribution(fit, vectors[-1])


def test_hypothesis_is_descriptive_without_overlapping_sample_inference():
    fit, vectors = _sol_blowup_tape()
    assert fit.betas
    from market_service.microstructure.contracts import OrderBookEvent, ForwardObservation
    events = [OrderBookEvent.from_dict(row) for row in _frozen_tape(120)]
    vecs, mids, obs, _ = fm.replay_forward_window(
        events, symbol="BTCUSDT", venue="spot", tick_size=Decimal("0.01"),
        window_start_ms=events[0].current.exchange_ts_ms,
        window_end_ms=events[-1].current.exchange_ts_ms, degraded_spans=[],
    )
    fit2, _ = fm.fit_forward_ols(obs, symbol="BTCUSDT", venue="spot", horizon_ms=5_000)
    if fit2.status not in ("validated", "provisional"):
        pytest.skip("fixture has insufficient fit status")
    evidence = test_hypothesis(fit2, obs, hypothesis_id="descriptive-test")
    assert evidence.p_value is None and evidence.se is None
    assert evidence.ci_lo is None and evidence.ci_hi is None
    assert "descriptive" in evidence.method


def test_legacy_negative_beta_scenario_requires_move_in_target_direction():
    from market_service.microstructure.contracts import OFIInterval, PriceImpactFit
    fit = PriceImpactFit(
        fit_id="negative-beta", symbol="BTCUSDT", venue="spot",
        window_start_ms=0, window_end_ms=1_800_000, interval_seconds=10,
        alpha=Decimal(0), beta=Decimal(-1), stderr_beta=Decimal("0.1"),
        robust_se_method="HC0", n_observations=100, excluded_observations=0,
        r2=Decimal("0.1"), residual_std=Decimal("1"), heteroskedasticity_flag=False,
        mean_ad=Decimal("100"), price_unit="ticks", tick_size=Decimal("0.1"),
        input_hash="h", model_version="ofi-depth-v1", sensitivity=False,
        status="validated",
    )
    intervals = [OFIInterval(
        symbol="BTCUSDT", venue="spot", start_ts_ms=i * 10_000,
        end_ts_ms=(i + 1) * 10_000, event_count=1, ofi=Decimal("135"),
        average_depth=Decimal("100"), first_update_id=i, last_update_id=i,
        quality="exact_feed", depth_estimator=fm.DEPTH_ESTIMATOR,
    ) for i in range(151)]
    out = fm.evaluate_scenario(
        Decimal("100.10"), Decimal("100"), Decimal("0.1"), fit, intervals,
        interval_seconds=10, horizon="15m",
    )
    assert Decimal(out["required_ofi"]) == Decimal("-1")
    assert out["exceedance"] == "0"
    assert out["exceedance_hits"] == 0


def test_freshness_gate_refuses_stale_or_stopped_capture():
    now = 1_000_000
    snap = {
        "status": {"state": "running", "updated_at_ms": now - 1_000},
        "latest_event": {"current": {"exchange_ts_ms": now - 1_000},
                         "source_quality": "exact_feed"},
        "active_gap": False,
    }
    assert evaluate_freshness(snap, now_ms=now, quote_max_age_ms=10_000,
                              status_max_age_ms=20_000) is None
    stale = {**snap, "latest_event": {"current": {"exchange_ts_ms": now - 30_000}}}
    assert evaluate_freshness(stale, now_ms=now, quote_max_age_ms=10_000,
                              status_max_age_ms=20_000)["reason"] == "quote_stale"
    stopped = {**snap, "status": {"state": "reconnecting", "updated_at_ms": now}}
    assert evaluate_freshness(stopped, now_ms=now, quote_max_age_ms=10_000,
                              status_max_age_ms=20_000)["reason"] == "capture_not_running"


def _target_quotes(n=92, step=10_000, start=2_000_000, path=None):
    quotes = [_quote(0, start, bid="99.5", ask="100.5")]
    for i in range(1, n + 1):
        ts = start + i * step
        if path:
            mid = Decimal(str(path(i)))
        else:
            mid = Decimal("100")
        quotes.append(_quote(i, ts, bid=str(mid - Decimal("0.5")),
                             ask=str(mid + Decimal("0.5"))))
    return quotes


def _target_hypothesis(as_of, reference="100", target="101", stop="99",
                       prediction="touch", **extra):
    return {
        "hypothesis_id": "target-test", "symbol": "SOLUSDT", "venue": "futures",
        "horizon": "15m", "as_of_ms": as_of, "expires_at_ms": as_of + 900_000,
        "published_at_ms": as_of, "reference_price": reference,
        "target_price": target, "invalidation_price": stop,
        "direction": "up", "prediction": prediction, "ofi": "1", **extra,
    }


def test_target_replay_is_first_midpoint_touch_and_waits_for_maturity():
    start = 2_000_000
    quotes = _target_quotes(path=lambda i: "101" if i == 2 else ("100" if i < 40 else "99"))
    events = _events(quotes)
    h = _target_hypothesis(start)
    row = score_target(h, events)
    assert row["outcome"] == "reached" and row["resolved_at_ms"] == start + 20_000
    assert row["actual"] == "touch" and row["correct"] is True
    pending_h = _target_hypothesis(start, prediction="touch")
    row2 = score_target(pending_h, events[:1])
    assert row2["outcome"] == "pending" and row2["matured"] is False
    # Opposite barrier wins first when it is touched earlier.
    quotes2 = _target_quotes(path=lambda i: "99" if i == 1 else "100")
    row3 = score_target(_target_hypothesis(start, prediction="no_touch"), _events(quotes2))
    assert row3["outcome"] == "invalidated" and row3["actual"] == "no_touch"


def test_target_replay_treats_gaps_and_publication_after_start_as_unscored():
    start = 2_000_000
    quotes = _target_quotes()
    events = _events(quotes)
    gap = [{"start_ts_ms": start + 30_000, "end_ts_ms": start + 45_000,
            "quality": "capture_gap"}]
    row = score_target(_target_hypothesis(start), events, degraded_spans=gap)
    assert row["outcome"] == "gap" and row["actual"] is None
    late = _target_hypothesis(start, prediction="no_touch",
                              published_at_ms=start + 900_000)
    assert score_target(late, events)["outcome"] == "late"
    # No maturity before expiry yields no hit-rate denominator.
    report = score_target_history([_target_hypothesis(start)], events[:3])
    assert report["groups"][0]["n_matched"] == 0
    assert report["validation_status"] == "unvalidated"


def test_target_hypothesis_builder_abstains_without_prior_completed_paths():
    start = 2_000_000
    events = _events(_target_quotes(n=5, path=lambda i: "100"))
    hyp = build_target_hypothesis(
        events, symbol="SOLUSDT", venue="futures", target_price="101",
        invalidation_price="99", horizon="15m",
    )
    assert hyp["prediction"] == "abstain"
    assert hyp["price_source"] == "microstructure_mid"
    assert hyp["expires_at_ms"] == hyp["as_of_ms"] + 900_000
    assert hyp["target_price"] == "101" and hyp["invalidation_price"] == "99"


def test_capture_gap_discards_partial_flow_and_publishes_gap_state():
    from market_service.microstructure.capture import (
        BinanceSpotDepthCapture, MicrostructureSettings,
    )

    settings = MicrostructureSettings(
        redis_url="redis://unused", redis_prefix="test", symbol="SOLUSDT",
        venue="futures", tape_postgres=False,
    )
    capture = BinanceSpotDepthCapture(settings)

    class Store:
        def __init__(self):
            self.published = []

        async def publish(self, namespace, payload, *, ids=None, maxlen=None):
            self.published.append((namespace, payload))
            return "1-0"

    store = Store()
    capture.store = store
    capture._last_written_status_state = "running"
    capture._book = OrderBookReconstructor("SOLUSDT", "futures")
    capture._book.bootstrap(
        {"lastUpdateId": 100, "bids": [["100", "2"]], "asks": [["101", "3"]]},
        received_ts_ms=1,
    )

    def delta(U, u, pu, qty, ts):
        return fm.DepthDelta.from_binance(
            {"s": "SOLUSDT", "U": U, "u": u, "pu": pu, "E": ts,
             "b": [["100", qty]]},
            venue="futures", received_ts_ms=ts,
        )

    async def run():
        await capture._apply_and_publish(delta(200, 210, 100, "5", 10), bridging=True)
        await capture._apply_and_publish(delta(250, 260, 210, "6", 20))
        assert len(capture._aggregator._events) == 2
        with pytest.raises(BookGapError):
            await capture._apply_and_publish(delta(300, 310, 999, "7", 30))
        assert capture._aggregator._events == []
        assert capture._book.last_update_id == 260
        statuses = [payload for namespace, payload in store.published
                    if namespace == "micro.status"]
        assert statuses[-1]["state"] == "gap"

    asyncio.run(run())
