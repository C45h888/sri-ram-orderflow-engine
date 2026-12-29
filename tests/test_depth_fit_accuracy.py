"""Known-answer and evidence identity checks for queue and depth fits."""

from dataclasses import replace
from decimal import ROUND_UP, Decimal, localcontext

import pytest

from market_service.microstructure.contracts import (
    FIT_MODEL_VERSION, BestQuoteState, OrderBookEvent, PriceImpactFit,
)
from market_service.microstructure.fitting_common import MIN_OBSERVATIONS, input_hash, replay_intervals
from market_service.microstructure.fitting_route_a import fit_price_impact
from market_service.microstructure.fitting_route_b import fit_depth_scaling
from market_service.microstructure.ofi import event_contribution


_MARKET = {"symbol": "BTCUSDT", "venue": "spot"}
_TICK = Decimal("0.01")


def _block(i: int, beta: str) -> PriceImpactFit:
    return PriceImpactFit(
        **_MARKET, fit_id=f"beta-{i}", window_start_ms=i * 600_000,
        window_end_ms=(i + 1) * 600_000, interval_seconds=10, n_observations=60,
        excluded_observations=0, alpha=Decimal(0), beta=Decimal(beta), mean_ad=Decimal(i),
        stderr_beta=Decimal(0), robust_se_method="HC0", residual_std=Decimal(0),
        r2=Decimal(1), heteroskedasticity_flag=False, price_unit="ticks", tick_size=_TICK,
        input_hash=f"block-{i}", model_version=FIT_MODEL_VERSION, sensitivity=False,
        status="validated",
    )


@pytest.mark.parametrize("beta", ["2", "0.002", "1"])
def test_constant_beta_has_no_response_variance_or_depth_effect(beta):
    blocks = [_block(i, beta) for i in range(1, 7)]
    fit = fit_depth_scaling(blocks, **_MARKET)
    assert fit.r2 is None
    assert fit.status == "provisional"
    assert (fit.c, fit.lambda_, fit.stderr_lambda) == (Decimal(beta), 0, 0)
    assert fit.model_version != FIT_MODEL_VERSION
    # Even the constant model needs an identifiable depth axis.
    flat = [replace(block, mean_ad=Decimal(1)) for block in blocks]
    assert fit_depth_scaling(flat, **_MARKET).status == "insufficient"


def test_repeated_fit_cannot_supply_support_or_change_the_regression_weight():
    a, b, c = _block(1, "2"), _block(2, "0.8"), _block(3, "0.7")
    thin = fit_depth_scaling([a, b, a], **_MARKET)
    assert thin.status == "insufficient" and thin.n_blocks == 2
    assert (thin.c, thin.lambda_, thin.r2, thin.stderr_lambda) == (None,) * 4
    original = fit_depth_scaling([a, b, c], **_MARKET)
    repeated = fit_depth_scaling([a, b, replace(a), c, b, c], **_MARKET)
    assert original.n_blocks == 3
    assert repeated == original


def test_no_false_constant_or_validation_when_distinct_log_responses_round_together():
    blocks = [_block(i, "2." + "0" * 55 + str(i)) for i in range(1, 7)]
    fit = fit_depth_scaling(blocks, **_MARKET)
    assert fit.status == "insufficient"
    assert (fit.c, fit.lambda_, fit.r2, fit.stderr_lambda) == (None,) * 4


def test_constant_response_requires_residual_degrees_of_freedom_for_hc0():
    fit = fit_depth_scaling([_block(1, "2"), _block(2, "2.00")], min_blocks=2, **_MARKET)
    assert (fit.c, fit.lambda_, fit.stderr_lambda, fit.r2) == (2, 0, None, None)
    assert fit.status == "provisional"


def test_conflicting_duplicate_is_never_selected_by_arrival_order():
    first = _block(1, "2")
    conflict = replace(first, beta=Decimal("0.5"))
    blocks = [first, _block(2, "1"), _block(3, "0.5"), _block(4, "0.25"), conflict]
    left = fit_depth_scaling(blocks, **_MARKET)
    right = fit_depth_scaling(blocks[::-1], **_MARKET)
    assert left.fit_id == right.fit_id
    for fit in (left, right):
        assert fit.status == "insufficient"
        assert (fit.c, fit.lambda_, fit.r2, fit.stderr_lambda) == (None,) * 4


def test_depth_fit_numbers_are_invariant_to_permutation_and_ambient_rounding():
    blocks = [_block(i, beta) for i, beta in enumerate(
        ["1", "0.5", "0.33", "0.25", "0.2", "0.16"], start=1,
    )]
    original = fit_depth_scaling(blocks, **_MARKET)
    assert original.status == "validated"
    reverse = blocks[::-1]
    permuted = fit_depth_scaling(reverse, **_MARKET)
    assert replace(permuted, fit_ids=original.fit_ids) == original
    with localcontext() as ctx:
        ctx.prec = 7
        ctx.rounding = ROUND_UP
        reordered = fit_depth_scaling(reverse, **_MARKET)
    assert reordered.fit_ids == tuple(block.fit_id for block in reverse)
    assert replace(reordered, fit_ids=original.fit_ids) == original


def _queue_tape(scale: int) -> list[OrderBookEvent]:
    """Every bucket has full OFI 20, queue-only OFI scale*k and k ticks of movement."""
    price = Decimal(100)
    prev = BestQuoteState(**_MARKET, update_id=0, exchange_ts_ms=9_999, received_ts_ms=9_999,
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
            ts = i * 10_000 + offset
            curr = replace(prev, update_id=prev.update_id + 1, exchange_ts_ms=ts,
                           received_ts_ms=ts, bid_price=price, ask_price=price + _TICK,
                           bid_qty=Decimal(bid_qty), ask_qty=Decimal(ask_qty))
            events.append(OrderBookEvent(prev, curr, event_contribution(prev, curr)))
            prev = curr
    return events


def test_queue_only_identity_binds_consumed_flow_without_changing_primary_identity():
    left, right = _queue_tape(1), _queue_tape(2)
    intervals = replay_intervals(left, interval_ms=10_000)
    assert intervals == replay_intervals(right, interval_ms=10_000)
    args = dict(**_MARKET, tick_size=_TICK, interval_seconds=10)
    primary, _ = fit_price_impact(intervals, **args)
    assert primary.model_version == FIT_MODEL_VERSION
    assert primary.input_hash == input_hash(intervals, {
        **args, "tick_size": str(_TICK), "sensitivity": False,
        "min_observations": MIN_OBSERVATIONS,
    })
    a, _ = fit_price_impact(intervals, **args, sensitivity=True, events=left)
    b, _ = fit_price_impact(intervals, **args, sensitivity=True, events=right)
    assert (a.beta, b.beta) == (Decimal(1), Decimal("0.5"))
    assert a.input_hash != b.input_hash and a.fit_id != b.fit_id
    assert a.model_version == b.model_version != primary.model_version
    # The unscored tail cannot change a fit on the same frozen intervals.
    replay, _ = fit_price_impact(intervals, **args, sensitivity=True, events=left[:-3] + right[-3:])
    assert replay == a


def test_numeric_duplicate_has_one_depth_identity_regardless_of_scale():
    a, b, c = _block(1, "2"), _block(2, "1"), _block(3, "0.5")
    equivalent = replace(a, beta=Decimal("2.00"), mean_ad=Decimal("1.00"))
    expected = fit_depth_scaling([a, b, c], **_MARKET)
    assert fit_depth_scaling([equivalent, b, c], **_MARKET) == expected
    assert fit_depth_scaling([a, equivalent, b, c], **_MARKET) == expected


def test_wire_round_trip_does_not_change_depth_result_for_scaled_beta():
    from market_service.market_calculation.inputs import FrozenInputs, inputs_from_bytes, inputs_to_bytes
    from tests.test_stage2b_impact import _alternating, _history, _priors, _scenario

    frame = _alternating()
    first, *remaining = _priors()
    first = replace(first, price_impact_fit=replace(first.price_impact_fit, beta=Decimal("0.2500")))
    original = FrozenInputs(frame, _history(frame, [first, *remaining]))
    restored = inputs_from_bytes(inputs_to_bytes(original))
    before, after = _scenario(original), _scenario(restored)
    assert before.result["route_b"]["status"] == "ok"
    assert before.to_bytes() == after.to_bytes()


@pytest.mark.parametrize("changes", [
    {"symbol": "SOLUSDT"}, {"venue": "futures"}, {"price_unit": "quote"},
    {"model_version": "obsolete"}, {"tick_size": Decimal("0.1")},
    {"interval_seconds": 15}, {"interval_seconds": True}, {"beta": Decimal("Infinity")},
    {"mean_ad": Decimal("NaN")}, {"tick_size": Decimal("NaN")},
])
def test_depth_fit_refuses_mixed_units_or_invalid_inputs_even_when_other_blocks_suffice(changes):
    blocks = [_block(i, str(i)) for i in range(1, 6)]
    blocks[-1] = replace(blocks[-1], **changes)
    fit = fit_depth_scaling(blocks, **_MARKET)
    assert fit.status == "insufficient"
    assert (fit.c, fit.lambda_, fit.r2, fit.stderr_lambda) == (None,) * 4
    assert fit.fit_id == fit_depth_scaling(blocks[::-1], **_MARKET).fit_id


def test_depth_fit_identity_binds_units_even_when_external_ids_are_reused():
    blocks = [_block(i, str(i)) for i in range(1, 6)]
    fit = fit_depth_scaling(blocks, **_MARKET)
    scaled = [replace(row, tick_size=Decimal("0.1")) for row in blocks]
    assert fit.fit_id != fit_depth_scaling(scaled, **_MARKET).fit_id


@pytest.mark.parametrize("changes", [{"symbol": "SOLUSDT"}, {"venue": "futures"},
                                     {"end_ts_ms": 30_001}, {"start_ts_ms": 10_000, "end_ts_ms": 20_000}])
def test_price_fit_checks_every_interval_scope_and_grid(changes):
    intervals = replay_intervals(_queue_tape(1), interval_ms=10_000)
    intervals[1] = replace(intervals[1], **changes)
    with pytest.raises(ValueError):
        fit_price_impact(intervals, **_MARKET, tick_size=_TICK, interval_seconds=10)


@pytest.mark.parametrize("problem", ["absent", "foreign", "duplicate", "degraded"])
def test_missing_or_unrelated_queue_events_cannot_be_measured_as_zero_flow(problem):
    events = _queue_tape(1)
    intervals = replay_intervals(events, interval_ms=10_000)
    if problem == "absent":
        events = []
    elif problem == "foreign":
        events[1] = replace(events[1], current=replace(events[1].current, symbol="SOLUSDT"))
    elif problem == "duplicate":
        events[1] = events[0]
    else:
        events[1] = replace(events[1], source_quality="sequence_gap")
    with pytest.raises(ValueError):
        fit_price_impact(intervals, **_MARKET, tick_size=_TICK, interval_seconds=10,
                         sensitivity=True, events=events)
