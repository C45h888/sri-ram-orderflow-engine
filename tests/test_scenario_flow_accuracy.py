"""Known-answer tests for signed empirical OFI exceedance across both evaluators."""

from dataclasses import replace
from decimal import Decimal, Inexact, ROUND_CEILING, localcontext

import pytest

from market_service.market_calculation import FrozenInputs
from market_service.market_calculation.frame import ARITHMETIC
from market_service.microstructure.fitting_common import MAX_SCENARIO_INTERVALS, replay_intervals
from market_service.microstructure.fitting_composer import evaluate_scenario
from market_service.microstructure.fitting_route_a import fit_price_impact
from market_service.microstructure.fitting_route_b import fit_depth_scaling
from market_service.microstructure.scenario_flow import rolling_ofi
from tests.test_scenario import _fit, _interval
from tests.test_stage2b_impact import BUCKET, SCOPE, TICK, _history, _priors, _scenario, _tape


def _third_slope_frame(side):
    # All transitions are symmetric size changes except a one-tick move at
    # index 40 and its reversal at 119. The paired (OFI, ticks) are ±(3, 1).
    price = "100.01" if side == 1 else "99.99"
    updates = [
        (i * BUCKET, price if 40 <= i < 119 else "100", 1 + i % 2, 1 + i % 2)
        for i in range(120)
    ]
    # Two depths, 2 and 1, produce a final interval mean of 1.5. The prior
    # blocks follow beta = 0.5 / depth, so Route B has the same ideal slope.
    updates.extend(((119 * BUCKET + 1, "100", 1, 1), (120 * BUCKET, "100", 2, 2)))
    return _tape(updates, initial_qty=(2, 2))


@pytest.mark.parametrize("side", (1, -1))
def test_third_slope_inclusive_requirement_and_nearest_price_neighbors(side):
    frame = _third_slope_frame(side)
    priors = _priors()
    inputs = FrozenInputs(frame, _history(frame, priors))
    reference = Decimal("100.005")
    with localcontext(ARITHMETIC):
        closed = replay_intervals(list(frame.events), interval_ms=BUCKET)[:-1]
        fit, _ = fit_price_impact(closed, **SCOPE.to_state(), tick_size=TICK, interval_seconds=10)
        depth = fit_depth_scaling([row.price_impact_fit for row in priors], **SCOPE.to_state())
        assert fit.alpha == 0 and fit.beta == Decimal(1) / 3
        assert closed[-1].average_depth == Decimal("1.5")
        # Windows starting at 0..29 contain just the outward move. The
        # window starting at 30 also contains its reversal, so the sum is 0.
        for offset, hits in ((0, 30), (-1, 30), (1, 0)):
            target = reference + side * (TICK + offset * Decimal("1e-12"))
            expected = Decimal(hits) / 31
            envelope = _scenario(inputs, target_price=str(target), fit_window_minutes=20,
                                 distribution_lookback_minutes=20)
            assert envelope.status == "ok", envelope.reason
            typed = envelope.result
            legacy = evaluate_scenario(target, reference, TICK, fit, closed, interval_seconds=10,
                                       horizon="15m", depth_fit=depth, average_depth=closed[-1].average_depth)
            if offset == 0:
                assert Decimal(typed["required_ofi"]) == Decimal(legacy["required_ofi"]) == side * 3
            assert typed["usable_windows"] == legacy["n_windows_usable"] == 31
            assert typed["hits"] == legacy["exceedance_hits"] == hits
            for result in (typed, legacy):
                assert Decimal(result["exceedance"]) == expected
                assert list(map(Decimal, result["exceedance_range"])) == [expected, expected]
            route_b = typed["route_b"]["result"]
            required = Decimal(route_b["required_ofi"])
            assert required == Decimal(legacy["route_b"]["required_ofi"])
            expected_b = 30 if side * required <= 3 else 0
            assert route_b["hits"] == expected_b
            assert Decimal(legacy["route_b"]["exceedance"]) == Decimal(expected_b) / 31
            assert envelope.method_version == legacy["method_version"] == "ofi-exceedance-v3"


@pytest.mark.parametrize("side", (1, -1))
def test_negative_beta_reverses_the_inclusive_tail_without_rounding_away_near_misses(side):
    with localcontext(ARITHMETIC):
        fit = _fit(beta=-Decimal(1) / 3, stderr_beta=Decimal(0))
    for offset, hits in ((-1, 0), (0, 30), (1, 30)):
        value = -side * (Decimal(3) + offset * Decimal("1e-18"))
        rows = [_interval(i, str(value if i == 40 else 0)) for i in range(119)]
        with localcontext() as context:
            context.prec = 6
            context.rounding = ROUND_CEILING
            context.traps[Inexact] = True
            result = evaluate_scenario(Decimal("100.01" if side == 1 else "99.99"),
                                       Decimal(100), TICK, fit, rows, interval_seconds=10, horizon="15m")
        assert Decimal(result["required_ofi"]) == -side * 3
        assert result["exceedance_hits"] == hits
        assert result["exceedance_range"] == [str(hits // 30)] * 2


@pytest.mark.parametrize("seconds", (10, 15, 30))
@pytest.mark.parametrize("defect", ("missing", "empty", "wrong_width", "partial"))
def test_rolling_windows_restart_after_a_discontinuity_on_each_grid(seconds, defect):
    width = seconds * 1000
    horizon = 900 // seconds
    rows = [replace(_interval(i, "1"), start_ts_ms=i * width, end_ts_ms=(i + 1) * width)
            for i in range(horizon + 33)]
    if defect == "missing":
        del rows[3]
    elif defect == "empty":
        rows[3] = replace(rows[3], event_count=0)
    elif defect == "wrong_width":
        rows[3] = replace(rows[3], end_ts_ms=4 * width - 1)
    else:
        rows[3] = replace(rows[3], quality="partial")
    result = evaluate_scenario(Decimal("100.01"), Decimal(100), TICK,
                               _fit(interval_seconds=seconds, beta=Decimal(1)), rows,
                               interval_seconds=seconds, horizon="15m")
    assert result["n_windows_usable"] == result["exceedance_hits"] == 30
    assert result["n_windows_degraded"] == (3 if defect == "missing" else 4)
    with pytest.raises(ValueError, match="insufficient_windows"):
        evaluate_scenario(Decimal("100.01"), Decimal(100), TICK,
                          _fit(interval_seconds=seconds), rows[:-1],
                          interval_seconds=seconds, horizon="15m")


def test_over_budget_scenario_refuses_instead_of_selecting_the_tail():
    rows = [_interval(0, "1")] * (MAX_SCENARIO_INTERVALS + 1)
    with pytest.raises(ValueError, match="scenario_interval_budget_exceeded"):
        evaluate_scenario(Decimal("100.01"), Decimal(100), TICK, _fit(), rows,
                          interval_seconds=10, horizon="15m")


@pytest.mark.parametrize("bad_flow", ("NaN", "Infinity", "-Infinity", "1e60"))
def test_unrepresentable_flow_cannot_corrupt_following_windows(bad_flow):
    rows = [_interval(0, bad_flow), _interval(1, "1"), _interval(2, "0")]
    with pytest.raises(ValueError, match="invalid_scenario_ofi"):
        rolling_ofi(rows, horizon_intervals=2, interval_ms=BUCKET)


def test_eviction_keeps_small_flows_and_resets_at_duplicate_and_off_grid_buckets():
    values = ("9999999999999999", "1e-18", "-9999999999999999", "0", "0")
    rows = [_interval(i, value) for i, value in enumerate(values)]
    # The duplicate breaks the run. The next row is a full width, but starts
    # one millisecond off the UTC grid and cannot start a new run.
    rows.extend((rows[-1], replace(_interval(5, "1"), start_ts_ms=5 * BUCKET + 1,
                                   end_ts_ms=6 * BUCKET + 1)))
    rows.extend(_interval(i, "1") for i in range(6, 9))
    with localcontext() as context:
        context.prec = 5
        sums, degraded = rolling_ofi(rows, horizon_intervals=3, interval_ms=BUCKET)
    assert sums == [Decimal("1e-18"), Decimal("-9999999999999998.999999999999999999"),
                    Decimal("-9999999999999999"), Decimal(3)]
    assert degraded == 4


@pytest.mark.parametrize("change", [
    {"tick_size": Decimal(".1")}, {"sensitivity": True}, {"model_version": "unknown"},
    {"price_unit": "quote"}, {"interval_seconds": 30}, {"alpha": Decimal("NaN")},
    {"beta": Decimal("Infinity")}, {"stderr_beta": Decimal("-1")},
])
def test_incompatible_price_fit_cannot_drive_flow_exceedance(change):
    rows = [_interval(i, "1") for i in range(120)]
    with pytest.raises(ValueError, match="incompatible_price_fit"):
        evaluate_scenario(Decimal("100.01"), Decimal(100), TICK, _fit(**change), rows,
                          interval_seconds=10, horizon="15m")


def test_foreign_interval_cannot_contribute_to_signed_flow():
    rows = [_interval(i, "1") for i in range(120)]
    rows[60] = replace(rows[60], symbol="SOLUSDT")
    with pytest.raises(ValueError, match="scope"):
        evaluate_scenario(Decimal("100.01"), Decimal(100), TICK, _fit(), rows,
                          interval_seconds=10, horizon="15m")


@pytest.mark.parametrize("change", [{"model_version": "ofi-depth-v1"}, {"venue": "futures"},
                                    {"symbol": "SOLUSDT"}, {"depth_estimator": "other"},
                                    {"c": Decimal("NaN")}])
def test_mismatched_depth_fit_does_not_block_valid_direct_math(change):
    from market_service.microstructure.fitting_composer import derive_price_delta
    from tests.test_fitting import _synthetic_depth_fit

    bad = replace(_synthetic_depth_fit(), **change)
    rows = [_interval(i, "1") for i in range(120)]
    out = evaluate_scenario(Decimal("100.01"), Decimal(100), TICK, _fit(), rows,
                            interval_seconds=10, horizon="15m", depth_fit=bad, average_depth=Decimal(1))
    assert out["route_b"]["status"] == "unavailable"
    assert out["n_windows_usable"] == 31
    price = derive_price_delta(_fit(), ofi=Decimal(1), tick_size=TICK, depth_fit=bad,
                               average_depth=Decimal(1))
    assert price["route_b_depth_scaled"]["status"] == "unavailable"
    assert Decimal(price["route_a_direct"]["delta_ticks"]) == Decimal(".001")
