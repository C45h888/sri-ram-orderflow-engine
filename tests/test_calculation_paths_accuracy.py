"""The worker and composition entry points must bind identical evidence."""

from market_service.calculations.composition import run_calculations
from market_service.substrate_worker.tape_worker import TapeWorker
from market_service.substrate_worker.technicals_worker import TechnicalsWorker
from tests.test_density_worker import _NoStore


def _book(bid, ask):
    return {"bids": [[99, bid]], "asks": [[101, ask]]}


def test_futures_skew_uses_the_futures_queue_in_both_paths():
    evidence = {"futures": {"order_book": _book(3, 1)}, "spot": {"order_book": _book(1, 3)}}
    tape = TapeWorker(_NoStore(), symbol="SOLUSDT")
    worker = tape.compute(evidence, 20)
    result = run_calculations(evidence, depth=20, window=900)["calculations"]
    assert result["orderbook"]["fut_microprice_skew_bps"] == 50
    assert worker["fut_microprice_skew_bps"] == worker["futures_flow"]["micro_price_skew_bps"] == 50
    assert worker["spot_flow"]["micro_price_skew_bps"] == -50
    assert tape.compute({"spot": evidence["spot"]}, 20)["fut_microprice_skew_bps"] is None


def test_missing_latest_close_does_not_publish_old_ema_as_current():
    rows = [[i, 100, 101, 99, 100] for i in range(25)]
    evidence = {"futures": {"klines": rows + [None]}}
    assert TechnicalsWorker(_NoStore(), symbol="SOLUSDT").compute(evidence, 20) == {}
    technical = run_calculations(evidence, depth=20, window=900)["calculations"]["technical"]
    assert technical["emas"] is technical["emas_source"] is None


def test_method_stamp_only_on_new_results_of_changed_substrates():
    from market_service.calculations.substrates import METHOD_VERSIONS
    from market_service.substrate_worker import WORKER_REGISTRY
    from market_service.substrate_worker.contracts import SubstrateStatePayload, TriggerDecision

    assert set(METHOD_VERSIONS) == {
        "anchors", "delta", "density", "ladders", "large_print", "migration", "ofi_windows",
        "oi", "signals", "tape", "technicals", "tiers", "volume_profile",
    }
    assert METHOD_VERSIONS.keys() <= WORKER_REGISTRY.keys()
    for substrate in (*WORKER_REGISTRY, "oi_analysis"):
        payload = SubstrateStatePayload.create(
            substrate=substrate, symbol="SOLUSDT", trigger=TriggerDecision(True),
            output={"measurement": 0}, observed_at_ms=100, computed_at_ms=110,
        )
        doc = payload.to_dict()
        prov = doc["provenance"]
        assert prov["substrates"] == [substrate]
        assert prov.get("method_version") == METHOD_VERSIONS.get(substrate)
        assert SubstrateStatePayload.from_dict(doc) == payload
        prov.pop("method_version", None)
        assert "method_version" not in SubstrateStatePayload.from_dict(doc).provenance


def test_oi_probe_and_snapshot_rule_agree_on_the_exact_inclusive_edge():
    from market_service.calculations.substrates.signals import deterministic_signals
    from market_service.substrate_worker.oi_worker import OiWorker

    worker = OiWorker(_NoStore(), symbol="SOLUSDT")
    for count, expected in (("10.1", True), (9.9, True), (10.099999999, False),
                            (0, True), (None, False), (True, False), ("NaN", False)):
        window = {"futures": {"open_interest": {"open_interest": count}}}
        decision = worker.probe(window, {"output": {"raw_open_interest": "10"}}, 1000)
        signals = deterministic_signals({"open_interest": count}, {"open_interest": "10"})
        assert decision.fired == bool(signals) == expected


def test_tape_probe_and_summary_agree_on_buy_share_boundary():
    worker = TapeWorker(_NoStore(), symbol="SOLUSDT")
    rows = [{"qty": .1, "price": 100, "ts": i + 1, "is_buyer_maker": i >= 11} for i in range(20)]
    evidence = {"futures": {"trades_normalized": rows}}
    previous = {"output": {"futures_flow": {"buy_share": .50}}}
    assert worker.compute(evidence, 20)["futures_flow"]["buy_share"] == .55
    assert worker.probe(evidence, previous, 1000).predicates["buy_share_cross:futures"]["to"] == .55


def test_delta_worker_replays_the_window_clock():
    from market_service.substrate_worker.delta_worker import DeltaWorker

    window = {"observed_at_ms": 1000, "futures": {
        "order_book": {"bids": [[99.9, 1]], "asks": [[100.1, 1]]},
        "ws_deltas": [
            {"exchange_ts_ms": 999, "received_ts_ms": 1000, "bids": [[99.9, 3]], "asks": [[100.1, 1]]},
            {"exchange_ts_ms": 1000, "received_ts_ms": 1001, "bids": [[99.9, 0]], "asks": [[100.1, 10]]},
        ],
    }}
    worker = DeltaWorker(_NoStore(), symbol="SOLUSDT")
    result = worker.compute(window, 20)
    assert result["deltas"][5]["wall_imbalance"] == .5
    assert result["deltas"][5]["deltas_in_window"] == 1
