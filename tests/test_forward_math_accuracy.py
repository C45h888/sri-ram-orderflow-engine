"""Independent event joins, tail values and calibration scope for Route C."""

from dataclasses import replace
from decimal import Decimal, ROUND_UP, localcontext

import pytest

import market_service.microstructure as fm
from market_service.market_calculation.forward import _tail
from market_service.microstructure.contracts import ForwardFit
from market_service.microstructure.fitting_common import _norm_cdf
from tests._queue_tape import queue_tape
from tests.test_trackd_d6_d11 import _fit_pairs, _quote, _vec


@pytest.mark.parametrize("changes", [{"symbol": "SOLUSDT"}, {"venue": "futures"},
                                     {"exchange_ts_ms": 1001}])
def test_feature_cannot_borrow_foreign_or_future_quote(changes):
    quote = _quote(1, 1000)
    args = dict(symbol=quote.symbol, venue=quote.venue, ts_ms=1000)
    with pytest.raises(ValueError):
        fm.build_feature_vector(**args, quote=replace(quote, **changes))


@pytest.mark.parametrize("bad", [True, Decimal("NaN"), Decimal("Infinity")])
def test_feature_refuses_fabricated_or_nonfinite_flow(bad):
    with pytest.raises((ValueError, TypeError)):
        fm.build_feature_vector(symbol="BTCUSDT", venue="spot", ts_ms=1000, ofi=bad)


@pytest.mark.parametrize("defect", ["previous_market", "current_market", "future_origin", "late_endpoint"])
def test_ineligible_transition_cannot_enter_a_prefix_or_resolve_an_earlier_label(defect):
    market = dict(symbol="BTCUSDT", venue="spot")
    events = queue_tape(1, **market)[:6]
    row = events[3]
    end = events[-1].current.exchange_ts_ms
    if defect == "previous_market":
        events[3] = replace(row, previous=replace(row.previous, symbol="ETHUSDT"))
    elif defect == "current_market":
        events[3] = replace(row, current=replace(row.current, venue="futures"))
    elif defect == "future_origin":
        events[3] = replace(row, previous=replace(row.previous, exchange_ts_ms=end))
    else:
        end -= 1
    with pytest.raises(ValueError, match="another market|future quote|outside"):
        fm.replay_forward_window(events, **market, tick_size=Decimal(".01"),
                                 window_start_ms=10_000, window_end_ms=end)


def test_tied_anchors_use_each_occurrence_but_first_resolving_quote():
    vectors = [_vec(1000, "1"), _vec(1000, "2")]
    mids = [(1000, Decimal(100)), (1000, Decimal(101)), (2000, Decimal(102)), (2000, Decimal(109))]
    pairs, log = fm.build_forward_observations(vectors, mids, tick_size=Decimal("0.5"), venue="spot")
    assert [pair.y_ticks[1000] for pair in pairs] == ["4", "2"]
    assert [pair.y_quote[1000] for pair in pairs] == ["2", "1"]
    assert [pair.resolved_target_ts_ms[1000] for pair in pairs] == [2000, 2000]
    assert log["excluded_total"] == sum(len(pair.excluded) for pair in pairs)


@pytest.mark.parametrize("n_vectors,n_mids", [(1, 2), (2, 1)])
def test_mismatched_occurrence_counts_do_not_guess_anchor(n_vectors, n_mids):
    mids = [(1000, Decimal(100 + i)) for i in range(n_mids)] + [(2000, Decimal(102))]
    pairs, log = fm.build_forward_observations(
        [_vec(1000)] * n_vectors, mids, tick_size=Decimal(1), venue="spot",
    )
    for pair in pairs:
        assert pair.excluded[1000] == "ambiguous_anchor_quote"
        assert pair.y_ticks[1000] is None and pair.y_quote[1000] is None
        assert 1000 not in pair.resolved_target_ts_ms
    assert log["excluded_1000"] == n_vectors


def test_opposite_small_tails_retain_known_normal_mass():
    # Integral of the unit normal from 9 to infinity, rounded to 16 digits.
    p = pytest.approx(1.128588405953841e-19, abs=0, rel=2e-14)
    assert _norm_cdf(-9) == p
    assert _norm_cdf(0) == 0.5
    for threshold, side in [(9, "gte"), (9, "gt"), (-9, "lte")]:
        assert float(_tail(Decimal(0), Decimal(1), Decimal(threshold), side)) == p


@pytest.fixture(scope="module")
def population():
    fit, pairs, _ = _fit_pairs()
    # Exercise binding independently of model validation and calibration success.
    return replace(fit, status="validated", validation_status="validated",
                   oos_betas={"intercept": "0"}, oos_resid_std="1"), pairs


def _receipt(fit, pairs, threshold):
    return {**fm.calibration_report(fit, pairs, theta_ticks=Decimal(threshold)), "status": "passed"}


def _scenario(fit, receipt):
    return fm.evaluate_forward_scenario(
        fit, _vec(5000, "4"), spot_price=Decimal("100"), tick_size=Decimal("0.01"),
        targets=[Decimal("100.09")], invalidations=[Decimal("99.91")], calibration=receipt,
    )


def test_train_only_model_and_scale_govern_probabilities_not_refitted_point_forecast(population):
    fit, pairs = population
    x = _vec(5000, "4")
    receipt = _receipt(fit, pairs, 0)
    dist = fm.predict_distribution(fit, x, calibration=receipt)
    assert Decimal(dist["expected_ticks"]) != 0
    assert Decimal(dist["p_positive"]) == Decimal("0.5")
    assert fm.predict_distribution(fit, x)["p_positive"] is None
    other = replace(fit, oos_resid_std="2")
    assert fm.predict_distribution(other, x, calibration=receipt)["p_positive"] is None
    assert fm.predict_distribution(fit, x, calibration={**receipt, "method_version": "old"})[
        "probability_reason"] == "calibration_scope_mismatch"


def test_terminal_tails_use_raw_training_scale_only_for_matching_threshold(population):
    fit, pairs = population
    positive = _receipt(fit, pairs, 9)
    negative = _receipt(fit, pairs, -9)
    upper = _scenario(fit, positive)
    lower = _scenario(fit, negative)
    expected = pytest.approx(1.128588405953841e-19, abs=0, rel=2e-14)
    assert float(upper["targets"][0]["p_ge"]) == expected
    assert float(lower["invalidations"][0]["p_le"]) == expected
    assert upper["invalidations"][0]["p_le"] is lower["targets"][0]["p_ge"] is None
    assert float(fm.predict_distribution(fit, _vec(5000, "4"), theta_ticks=Decimal(9),
                                         calibration=positive)["p_above_theta"]) == expected
    assert _scenario(fit, None)["targets"][0]["p_ge"] is None


def test_strict_receipt_cannot_include_ties_in_target_successes(population):
    fit, pairs = population
    receipt = _receipt(fit, pairs, 3)
    assert receipt["n_equal"] > 0
    scenario = fm.evaluate_forward_scenario(
        fit, _vec(5000), spot_price=Decimal(100), tick_size=Decimal(".01"),
        targets=[Decimal("100.03")], invalidations=[], calibration=receipt,
    )
    assert scenario["probability_status"] == "refused"
    assert scenario["targets"][0]["p_ge"] is None


def test_replay_never_upgrades_unknown_fit_or_pools_incompatible_features(population):
    fit, pairs = population
    document = fit.to_dict()
    del document["model_version"]
    restored = ForwardFit.from_dict(document)
    with pytest.raises(ValueError):
        fm.predict_distribution(restored, _vec(5000))
    old = replace(pairs[2].x, def_versions={**pairs[2].x.def_versions, "skew_bps": "obsolete"})
    mixed = [*pairs[:2], replace(pairs[2], x=old), *pairs[3:]]
    with pytest.raises(ValueError, match="definition"):
        fm.fit_forward_ols(mixed, symbol=fit.symbol, venue=fit.venue, horizon_ms=fit.horizon_ms)


def test_low_precision_caller_cannot_move_reliability_bins_or_gates(population):
    fit, pairs = population
    reference = _receipt(fit, pairs, 9)
    expected = _scenario(fit, reference)
    with localcontext() as ctx:
        ctx.prec = 5
        ctx.rounding = ROUND_UP
        actual = _receipt(fit, pairs, 9)
        assert actual == reference
        assert _scenario(fit, actual) == expected
