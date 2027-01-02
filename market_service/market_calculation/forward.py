"""Typed offline Route C diagnostics and terminal-threshold calculations.

No comparison borrows calibration from another threshold, comparator, fit or
horizon. For a bridged horizon there are no labels at all at the requested
horizon; only the named native-fit projection is available.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, localcontext
from typing import Any, ClassVar, Literal

from market_service.microstructure.contracts import FeatureVector, ForwardFit
from market_service.microstructure.fitting_common import MIN_OBSERVATIONS
from market_service.microstructure.fitting_route_c import (
    MIN_OOS_OBSERVATIONS, predict_distribution, verified_oos_pairs,
)
from market_service.microstructure.forward_probability import (
    calibrated_scale, gaussian_tail as _tail, mean_ticks,
)
from market_service.microstructure.horizon_bridge import SOURCE_HORIZON_MS, bridge_forward_fit
from market_service.microstructure.microprice import mid
from market_service.runtime.horizons import LONG_HORIZONS_MS, NATIVE_HORIZONS_MS

from .contracts import (
    INTERVAL_SECONDS, InvalidRequest, ScopedRequest, choice, decimal_text, integer, price, request_fields,
)
from .forward_population import (
    DEFAULT_LOOKBACK_MINUTES, FEATURE_UNITS, LABEL_VERSION, MAX_FORWARD_ROWS, MAX_LOOKBACK_MINUTES,
    ForwardPopulation, build_forward_population, digest, latest_forward_feature,
)
from .frame import ARITHMETIC
from .operation import Operation, RunContext, insufficient

MAX_THRESHOLDS = 8
PAIR_DETAIL_LIMIT = 8
# A residual scale below a thousandth of a tick cannot be observed on this
# price grid. Such a fit is numerically degenerate: it would publish a
# zero-width interval and an exact probability.
MIN_RESIDUAL_STD_TICKS = Decimal("0.001")
_HORIZONS = {**NATIVE_HORIZONS_MS, **LONG_HORIZONS_MS}
_TERMINAL_COMPARISONS = ("gte", "lte")
_ESTIMAND = "conditional_terminal_midpoint_displacement"
_CALIBRATION_METHOD = "purged-oos-gaussian-reliability-by-comparison-v3"
_OOS_POPULATION_ROLE = "shared_with_model_validation_and_requested_thresholds"
_N_BINS = 5
_MIN_BIN_N = 5
_MAX_BIN_ERROR = Decimal("0.10")
_Comparison = Literal["gt", "gte", "lte"]


@dataclass(frozen=True, slots=True)
class ForwardFeaturesRequest(ScopedRequest):
    operation: ClassVar[str] = "forward_features"
    lookback_minutes: int = DEFAULT_LOOKBACK_MINUTES


@dataclass(frozen=True, slots=True)
class _HorizonRequest(ScopedRequest):
    horizon: str
    lookback_minutes: int = DEFAULT_LOOKBACK_MINUTES

    @property
    def horizon_ms(self) -> int:
        return _HORIZONS[self.horizon]


@dataclass(frozen=True, slots=True)
class ForwardPairsRequest(_HorizonRequest):
    operation: ClassVar[str] = "forward_pairs"


@dataclass(frozen=True, slots=True)
class ForwardFitRequest(_HorizonRequest):
    operation: ClassVar[str] = "forward_fit"


@dataclass(frozen=True, slots=True)
class ForwardDistributionRequest(_HorizonRequest):
    operation: ClassVar[str] = "forward_distribution"


@dataclass(frozen=True, slots=True)
class ForwardForecastRequest(_HorizonRequest):
    operation: ClassVar[str] = "forward_forecast"
    interval_seconds: int = 10
    fit_window_minutes: int = 30


@dataclass(frozen=True, slots=True)
class TerminalThreshold:
    price: Decimal
    comparison: Literal["gte", "lte"]


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalThresholdRequest(_HorizonRequest):
    operation: ClassVar[str] = "terminal_threshold"
    thresholds: tuple[TerminalThreshold, ...]


def _lookback(body: dict[str, Any]) -> int:
    return integer(body, "lookback_minutes", default=DEFAULT_LOOKBACK_MINUTES,
                   minimum=1, maximum=MAX_LOOKBACK_MINUTES)


def _parse_features(body: dict[str, Any]) -> ForwardFeaturesRequest:
    return ForwardFeaturesRequest(request_fields(body, optional=("lookback_minutes",)), _lookback(body))


def _parse_horizon(body: dict[str, Any], request_type: type[_HorizonRequest], *, native: bool) -> _HorizonRequest:
    scope = request_fields(body, required=("horizon",), optional=("lookback_minutes",))
    return request_type(scope, choice(body, "horizon", NATIVE_HORIZONS_MS if native else _HORIZONS), _lookback(body))


def _parse_forecast(body: dict[str, Any]) -> ForwardForecastRequest:
    scope = request_fields(body, required=("horizon",), optional=(
        "lookback_minutes", "interval_seconds", "fit_window_minutes",
    ))
    return ForwardForecastRequest(
        scope, choice(body, "horizon", _HORIZONS), _lookback(body),
        choice(body, "interval_seconds", INTERVAL_SECONDS, default=10),
        integer(body, "fit_window_minutes", minimum=1, maximum=120, default=30),
    )


def _parse_terminal(body: dict[str, Any]) -> TerminalThresholdRequest:
    scope = request_fields(body, required=("horizon", "thresholds"), optional=("lookback_minutes",))
    horizon = choice(body, "horizon", _HORIZONS)
    values = body["thresholds"]
    if type(values) is not list or not 1 <= len(values) <= MAX_THRESHOLDS:
        raise InvalidRequest("invalid_threshold_count", "thresholds")
    thresholds = []
    for item in values:
        if type(item) is not dict or item.keys() != {"price", "comparison"}:
            raise InvalidRequest("invalid_threshold", "thresholds")
        thresholds.append(TerminalThreshold(price(item["price"], "thresholds.price"),
                                            choice(item, "comparison", _TERMINAL_COMPARISONS)))
    return TerminalThresholdRequest(scope, horizon, _lookback(body), thresholds=tuple(thresholds))


def _number(text: str | None) -> str | None:
    return decimal_text(Decimal(text)) if text else None


def _reference(ctx: RunContext) -> dict[str, Any]:
    with localcontext(ARITHMETIC):
        return {
            "reference_mid": decimal_text(mid(ctx.anchor.current)),
            "price_unit": ctx.frame.tick.price_unit,
            "tick_size": decimal_text(ctx.frame.tick.size),
            "anchor_ts_ms": ctx.as_of_ms,
            "anchor_update_id": ctx.anchor.current.update_id,
        }


def _feature(x: FeatureVector) -> dict[str, Any]:
    return {
        "vector_version": x.vector_version, "feature_schema_hash": x.feature_schema_hash,
        "input_hash": x.input_hash, "quality": x.quality,
        "fields": {key: _number(value) for key, value in x.fields.items()},
        "definition_versions": dict(x.def_versions),
        "units": {key: FEATURE_UNITS[key] for key in x.fields},
        "missing_fields": sorted(set(FEATURE_UNITS).union({"cvd_slope_60s"}).difference(x.fields)),
    }


def _run_features(request: ForwardFeaturesRequest, ctx: RunContext) -> dict[str, Any]:
    x, candidates, exact = latest_forward_feature(ctx, request.lookback_minutes)
    if x is None or x.quality != "exact_feed":
        raise insufficient("forward_feature_unavailable", candidates=candidates, exact=exact)
    return {**_reference(ctx), "feature": _feature(x), "candidate_vectors": candidates,
            "exact_vectors": exact, "excluded_vectors": candidates - exact}


def _run_pairs(request: ForwardPairsRequest, ctx: RunContext) -> dict[str, Any]:
    population = build_forward_population(ctx, request.lookback_minutes)
    labels = population.label_summary(request.horizon_ms)
    if not labels["usable"]:
        raise insufficient("insufficient_windows", required=1, **labels)
    return {**_reference(ctx), "horizon_ms": request.horizon_ms, "labels": labels,
            "pairs": population.pair_details(request.horizon_ms, PAIR_DETAIL_LIMIT)}


def _fit_summary(fit: ForwardFit) -> dict[str, Any]:
    diagnostic = fit.numerical_diagnostics
    scored = fit.comparator
    return {
        "fit_id": fit.fit_id, "input_hash": fit.input_hash, "model_version": fit.model_version,
        "fit_status": fit.status, "estimation_status": fit.estimation_status,
        "validation_status": fit.validation_status, "horizon_ms": fit.horizon_ms,
        "feature_schema_hash": fit.feature_schema_hash, "feature_keys": list(fit.feature_keys),
        "label_version": diagnostic["label_version"],
        "label_population_id": diagnostic["label_population_id"],
        "observations": fit.n_obs, "excluded_observations": fit.n_excluded,
        "rank": diagnostic.get("rank"), "solver": diagnostic.get("solver"),
        "dropped_features": list(diagnostic.get("dropped_features", ())),
        "r2": _number(fit.r2), "resid_std_ticks": _number(fit.resid_std),
        "heteroskedasticity_flag": fit.hetero_flag,
        "split": {
            "method": fit.split_method, "cutoff_ts_ms": fit.oos_cutoff_ts_ms,
            "pre_purge_cut": fit.oos_cut, "n_train": fit.n_train, "n_oos": fit.n_oos,
            "n_train_purged": fit.n_train_purged, "n_train_unresolved": fit.n_train_unresolved,
            "n_oos_unresolved": fit.n_oos_unresolved,
            "n_oos_nonoverlapping": diagnostic.get("n_oos_nonoverlapping"),
            "n_oos_unsupported": diagnostic.get("n_oos_unsupported"),
            "train_r2": _number(fit.train_r2), "oos_r2": _number(fit.oos_r2),
            "oos_mae_ticks": _number(fit.oos_mae), "oos_rmse_ticks": _number(fit.oos_rmse),
        },
        "comparators_on_same_split": {
            "ofi_only": {"beta_ticks_per_base_quantity": _number(scored.get("beta_ofi")),
                         "oos_r2": _number(fit.baseline_oos_r2), "oos_mae_ticks": _number(fit.baseline_oos_mae)},
            "no_change": {"oos_r2": _number(scored.get("no_change_oos_r2")),
                          "oos_mae_ticks": _number(scored.get("no_change_oos_mae")),
                          "oos_rmse_ticks": _number(scored.get("no_change_oos_rmse"))},
        },
    }


def _estimable_fit(population: ForwardPopulation, horizon_ms: int) -> ForwardFit:
    fit = population.fit(horizon_ms)
    if fit.estimation_status != "fitted":
        raise insufficient("fit_unusable", fit_status=fit.status, observations=fit.n_obs,
                           minimum_observations=MIN_OBSERVATIONS, labels=population.label_summary(horizon_ms))
    _guard_degenerate(fit)
    _guard_independent_labels(fit)
    return fit


def _guard_degenerate(fit: ForwardFit) -> None:
    """Refuse a numerically degenerate fit instead of reporting certainty.

    A residual scale below a thousandth of a tick cannot be observed on this
    grid; it would publish a zero-width band and an exact probability.
    """
    diagnostic = fit.numerical_diagnostics
    residual_text = fit.resid_std
    try:
        residual = Decimal(residual_text) if residual_text is not None else None
    except (ArithmeticError, TypeError, ValueError):
        residual = None
    rank = diagnostic.get("rank")
    if (residual is None or not residual.is_finite() or residual < MIN_RESIDUAL_STD_TICKS
            or not isinstance(rank, int) or rank < 1):
        raise insufficient(
            "degenerate_fit", fit_id=fit.fit_id, horizon_ms=fit.horizon_ms,
            resid_std_ticks=residual_text, floor_ticks=decimal_text(MIN_RESIDUAL_STD_TICKS),
            rank=rank, dropped_features=list(diagnostic.get("dropped_features", ())),
        )


def _guard_independent_labels(fit: ForwardFit) -> None:
    """Enforce the independent out-of-sample label minimum on every fit.

    Overlapping anchors inflate ``observations``; only the disjoint holdout
    counts. Below the minimum the fit is not admissible evidence, so the
    operation refuses instead of returning an unvalidated model.
    """
    available = fit.numerical_diagnostics.get("n_oos_nonoverlapping")
    if not isinstance(available, int) or available < MIN_OOS_OBSERVATIONS:
        raise insufficient(
            "insufficient_independent_labels", fit_id=fit.fit_id, horizon_ms=fit.horizon_ms,
            required=MIN_OOS_OBSERVATIONS,
            available=available if isinstance(available, int) else 0,
            observations=fit.n_obs,
        )


def _run_fit(request: ForwardFitRequest, ctx: RunContext) -> dict[str, Any]:
    population = build_forward_population(ctx, request.lookback_minutes)
    fit = _estimable_fit(population, request.horizon_ms)
    return {**_reference(ctx), "horizon_ms": fit.horizon_ms,
            "labels": population.label_summary(fit.horizon_ms), "fit": {
                **_fit_summary(fit), "coefficients": {key: _number(value) for key, value in fit.betas.items()},
                "coefficient_stderr_hc0": {key: _number(value) for key, value in fit.stderr.items()},
                "coefficient_units": "ticks_per_feature_unit_intercept_in_ticks",
            }}


@dataclass(frozen=True, slots=True)
class _CalibrationKey:
    comparison: _Comparison
    delta_quote: str
    delta_ticks: str
    horizon_ms: int
    fit_id: str
    label_version: str
    label_population_id: str | None
    oos_population_id: str | None
    split_method: str | None
    oos_cutoff_ts_ms: int | None
    n_oos: int
    n_oos_nonoverlapping: int | None
    oos_population_role: str
    probability_sigma_ticks: str | None


@dataclass(frozen=True, slots=True)
class _CalibrationReceipt:
    key: _CalibrationKey
    status: Literal["not_run", "failed", "passed"]
    reason: str | None
    min_bin_observations: int | None = None
    max_bin_error: str | None = None
    n_hits: int | None = None
    n_equal: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"method_version": _CALIBRATION_METHOD, **asdict(self.key), "status": self.status,
                "reason": self.reason, "n_bins": _N_BINS, "observed_min_bin_n": self.min_bin_observations,
                "required_min_bin_n": _MIN_BIN_N, "observed_max_bin_error": self.max_bin_error,
                "allowed_max_bin_error": decimal_text(_MAX_BIN_ERROR), "n_hits": self.n_hits,
                "n_equal": self.n_equal}


@dataclass(frozen=True, slots=True)
class _ReliabilityDesign:
    fit: ForwardFit
    oos_population_id: str | None
    train_sigma: Decimal | None
    rows: list[tuple[Decimal, Decimal]] | None  # train-only prediction in ticks, observed move in quote
    reason: str | None = None
    n_oos_nonoverlapping: int | None = None

    def key(self, comparison: _Comparison, quote: Decimal, ticks: Decimal) -> _CalibrationKey:
        fit = self.fit
        return _CalibrationKey(
            comparison, decimal_text(quote), decimal_text(ticks), fit.horizon_ms, fit.fit_id, LABEL_VERSION,
            fit.numerical_diagnostics.get("label_population_id") if not fit.bridge else None,
            self.oos_population_id, fit.split_method or None, fit.oos_cutoff_ts_ms, fit.n_oos,
            (self.n_oos_nonoverlapping if self.n_oos_nonoverlapping is not None
             else len(self.rows) if self.rows is not None else None),
            _OOS_POPULATION_ROLE,
            decimal_text(self.train_sigma) if self.train_sigma is not None else None,
        )


def _reliability_design(population: ForwardPopulation, fit: ForwardFit) -> _ReliabilityDesign:
    if fit.bridge:
        return _ReliabilityDesign(fit, None, None, None, "long_horizon_calibration_not_tested")
    if fit.validation_status != "validated":
        return _ReliabilityDesign(fit, None, None, None, "forecast_validation_not_passed")
    oos = verified_oos_pairs(fit, population.pairs)
    label_id = fit.numerical_diagnostics.get("label_population_id")
    if (oos is None or not label_id or fit.numerical_diagnostics.get("label_version") != LABEL_VERSION
            or label_id != population.label_population_id(fit.horizon_ms, fit.input_hash)):
        return _ReliabilityDesign(fit, None, None, None, "purged_oos_population_unverified")
    # Reliability uses the outcome-blind greedy disjoint subset of the verified
    # holdout. The same rows also promoted the fit and may score several
    # requested thresholds, so the receipt says so instead of implying an
    # independent confirmation sample.
    disjoint = []
    end = -1
    for pair in oos:
        endpoint = pair.resolved_target_ts_ms[fit.horizon_ms]
        if pair.x.ts_ms >= end:
            disjoint.append(pair)
            end = endpoint
    if len(disjoint) != fit.numerical_diagnostics.get("n_oos_nonoverlapping"):
        return _ReliabilityDesign(fit, None, None, None, "purged_oos_population_unverified")
    # Bind the receipt to the exact disjoint quote population as well as the
    # fixture/label identity, which covers quote IDs and the delay rule.
    oos_id = digest([
        label_id, fit.input_hash, fit.split_method, fit.oos_cutoff_ts_ms, fit.oos_cut, len(oos),
        [[pair.x.ts_ms, pair.x.input_hash, pair.resolved_target_ts_ms[fit.horizon_ms],
          pair.y_quote.get(fit.horizon_ms)] for pair in disjoint],
    ])
    sigma = Decimal(fit.oos_resid_std) if fit.oos_resid_std is not None else None
    if not fit.oos_betas or sigma is None or not sigma.is_finite() or sigma <= 0:
        return _ReliabilityDesign(fit, oos_id, None, None, "train_only_oos_predictions_unavailable",
                                  len(disjoint))
    if len(disjoint) < MIN_OOS_OBSERVATIONS:
        return _ReliabilityDesign(fit, oos_id, None, None, "insufficient_oos_probability_observations",
                                  len(disjoint))
    with localcontext(ARITHMETIC):
        betas = {k: Decimal(v) for k, v in fit.oos_betas.items()}
        rows = []
        for pair in disjoint:
            y_quote = pair.y_quote.get(fit.horizon_ms)
            if y_quote is None or not Decimal(y_quote).is_finite():
                return _ReliabilityDesign(fit, None, None, None, "purged_oos_population_unverified")
            rows.append((mean_ticks(betas, pair.x), Decimal(y_quote)))
    return _ReliabilityDesign(fit, oos_id, sigma, rows, None, len(disjoint))


def _score_reliability(design: _ReliabilityDesign, key: _CalibrationKey) -> _CalibrationReceipt:
    quote, ticks = Decimal(key.delta_quote), Decimal(key.delta_ticks)
    if key != design.key(key.comparison, quote, ticks):
        return _CalibrationReceipt(key, "not_run", "calibration_scope_mismatch")
    if design.rows is None or design.train_sigma is None:
        return _CalibrationReceipt(key, "not_run", design.reason)
    sizes = [0] * _N_BINS
    hits = [0] * _N_BINS
    sums = [Decimal(0)] * _N_BINS
    n_equal = 0
    with localcontext(ARITHMETIC):
        for expected, actual_quote in design.rows:
            p = _tail(expected, design.train_sigma, ticks, key.comparison)
            b = min(int(p * _N_BINS), _N_BINS - 1)
            n_equal += int(actual_quote == quote)
            # Use quote displacement for the observed comparison: rounding a
            # tick division must not change equality or a strict inequality.
            if key.comparison == "gte":
                realized = actual_quote >= quote
            elif key.comparison == "lte":
                realized = actual_quote <= quote
            else:
                realized = actual_quote > quote
            sizes[b] += 1
            sums[b] += p
            hits[b] += int(realized)
        max_error = max(abs((sums[b] - hits[b]) / n) for b, n in enumerate(sizes) if n)
    passed = min(sizes) >= _MIN_BIN_N and max_error <= _MAX_BIN_ERROR
    return _CalibrationReceipt(key, "passed" if passed else "failed", None if passed else "reliability_gate_failed",
                               min(sizes), decimal_text(max_error), sum(hits), n_equal)


def _probability(key: _CalibrationKey, receipt: _CalibrationReceipt, *,
                 mean: Decimal, sigma: Decimal | None) -> tuple[str | None, str | None]:
    if key != receipt.key:
        return None, "calibration_scope_mismatch"
    if receipt.status != "passed":
        return None, receipt.reason or "calibration_not_passed"
    if not key.oos_population_id or not key.label_population_id:
        return None, "purged_oos_population_unverified"
    if sigma is None or not sigma.is_finite() or sigma <= 0:
        return None, "forecast_residual_scale_unavailable"
    if key.probability_sigma_ticks is None:
        return None, "calibration_scope_mismatch"
    try:
        calibrated_sigma = Decimal(key.probability_sigma_ticks)
    except ArithmeticError:
        return None, "calibration_scope_mismatch"
    if calibrated_sigma != sigma:
        return None, "calibration_scope_mismatch"
    with localcontext(ARITHMETIC):
        return decimal_text(_tail(mean, sigma, Decimal(key.delta_ticks), key.comparison)), None


@dataclass(slots=True)
class _Prediction:
    body: dict[str, Any]
    design: _ReliabilityDesign
    mean: Decimal
    sigma: Decimal | None

    def probability(self, comparison: _Comparison, quote: Decimal, ticks: Decimal) -> dict[str, Any]:
        key = self.design.key(comparison, quote, ticks)
        receipt = _score_reliability(self.design, key)
        value, reason = _probability(key, receipt, mean=self.mean, sigma=self.sigma)
        return {"probability": value, "probability_reason": reason,
                "probability_status": "model_implied" if value is not None else "withheld",
                "calibration": receipt.to_dict()}


def _prediction(request: _HorizonRequest, ctx: RunContext) -> _Prediction:
    population = build_forward_population(ctx, request.lookback_minutes)
    source_horizon = SOURCE_HORIZON_MS if request.horizon in LONG_HORIZONS_MS else request.horizon_ms
    source = _estimable_fit(population, source_horizon)
    x = population.x
    if x is None or x.quality != "exact_feed":
        raise insufficient("forward_feature_unavailable")
    if x.feature_schema_hash != source.feature_schema_hash:
        raise insufficient("prediction_unusable", reason="feature_schema_mismatch", fit_id=source.fit_id)
    with localcontext(ARITHMETIC):
        fit = bridge_forward_fit(source, request.horizon_ms)
        # Preserve the primitive's numerical support and interval gates. Never
        # pass it a legacy sign report to authorize an inclusive probability.
        try:
            raw = predict_distribution(fit, x)
        except ValueError as exc:
            raise insufficient("prediction_unusable", reason="fitted_support_or_scale_unavailable",
                               fit_id=fit.fit_id) from exc
        reference_mid = mid(ctx.anchor.current)
        mean = mean_ticks({key: Decimal(value) for key, value in fit.betas.items()}, x)
        interval = [raw["interval_lo_95"], raw["interval_hi_95"]] if raw["interval_lo_95"] is not None else None
        bridge = None
        if fit.bridge:
            bridge = dict(fit.bridge)
            for name in ("ratio", "sigma_scale", "skill_decay"):
                bridge[name] = _number(bridge[name])
            bridge["source_oos"] = {**bridge["source_oos"], **{
                name: _number(bridge["source_oos"][name]) for name in ("oos_r2", "baseline_oos_r2")
            }}
        body = {
            **_reference(ctx), "horizon_ms": request.horizon_ms, "expires_at_ms": ctx.as_of_ms + request.horizon_ms,
            "estimand": _ESTIMAND, "forecast_type": raw["forecast_type"],
            "horizon_regime": raw["horizon_regime"], "bridge": bridge,
            "fit_id": fit.fit_id, "model_version": fit.model_version, "fit_status": fit.status,
            "estimation_status": fit.estimation_status, "validation_status": fit.validation_status,
            "native_fit": _fit_summary(source), "labels": population.label_summary(source_horizon),
            "feature_input_hash": x.input_hash, "expected_ticks": decimal_text(mean),
            "expected_terminal_mid": decimal_text(reference_mid + mean * ctx.frame.tick.size),
            "expected_value_source_horizon_ms": source.horizon_ms,
            "expected_value_semantics": (
                "source_horizon_mean_carried_without_drift_scaling" if fit.bridge
                else "native_horizon_mean"
            ),
            "resid_std_ticks": _number(fit.resid_std),
            "prediction_interval_ticks": [_number(value) for value in interval] if interval else None,
            "prediction_interval_status": raw["interval_status"], "prediction_interval_reason": raw["interval_reason"],
            "prediction_interval_semantics": "normal_residual_model_not_parameter_confidence",
            "probability_assumption": "continuous_normal_approximation_checked_against_exact_observed_comparison",
        }
    probability_mean, probability_sigma = calibrated_scale(fit, x)
    if probability_mean is None or probability_sigma is None:
        probability_mean, probability_sigma = mean, None
    return _Prediction(body, _reliability_design(population, fit), probability_mean, probability_sigma)


def _distribution(prediction: _Prediction) -> dict[str, Any]:
    return {**prediction.body, "positive_terminal_displacement": {
        "comparison": "gt", "delta_ticks": "0", **prediction.probability("gt", Decimal(0), Decimal(0)),
    }}


def _run_distribution(request: ForwardDistributionRequest, ctx: RunContext) -> dict[str, Any]:
    return _distribution(_prediction(request, ctx))


def _run_forecast(request: ForwardForecastRequest, ctx: RunContext) -> dict[str, Any]:
    from .impact import impact_components

    route_c = _distribution(_prediction(request, ctx))
    impact = impact_components(ctx, interval_seconds=request.interval_seconds,
                               fit_window_minutes=request.fit_window_minutes)

    def not_comparable() -> dict[str, str | None]:
        return {"status": "not_comparable", "reason": "different_estimands", "absolute_difference_ticks": None}

    return {
        "horizon_ms": request.horizon_ms, "expires_at_ms": route_c["expires_at_ms"],
        "composition": "same_snapshot_no_blending",
        "route_a": impact["route_a"], "route_b": impact["route_b"], "route_c": route_c,
        "impact_estimand": impact["estimand"], "impact_ofi_input": impact["ofi_input"],
        "impact_assumptions": impact.get("assumptions", ["diagnostic_not_point_prediction"]),
        "agreement": {"route_a_vs_route_b": impact["agreement"],
                      "route_a_vs_route_c": not_comparable(), "route_b_vs_route_c": not_comparable()},
    }


def _run_terminal(request: TerminalThresholdRequest, ctx: RunContext) -> dict[str, Any]:
    prediction = _prediction(request, ctx)
    tick = ctx.frame.tick.size
    reference_mid = Decimal(prediction.body["reference_mid"])
    thresholds = []
    with localcontext(ARITHMETIC):
        for threshold in request.thresholds:
            delta = threshold.price - reference_mid
            ticks = delta / tick
            thresholds.append({
                "price": decimal_text(threshold.price), "comparison": threshold.comparison,
                "delta_ticks": decimal_text(ticks), "delta_quote": decimal_text(delta),
                **prediction.probability(threshold.comparison, delta, ticks),
                "probability_range": None, "probability_range_reason": "joint_uncertainty_unavailable",
            })
    return {**prediction.body, "thresholds": thresholds, "semantics": "terminal_midpoint_comparison_not_path_touch"}


OPERATIONS: tuple[Operation, ...] = (
    Operation(ForwardFeaturesRequest, _parse_features, _run_features, "forward-features-v2", MAX_FORWARD_ROWS),
    Operation(ForwardPairsRequest, lambda body: _parse_horizon(body, ForwardPairsRequest, native=True),
              _run_pairs, "forward-pairs-v2", MAX_FORWARD_ROWS),
    Operation(ForwardFitRequest, lambda body: _parse_horizon(body, ForwardFitRequest, native=True),
              _run_fit, "forward-fit-v3", MAX_FORWARD_ROWS),
    Operation(ForwardDistributionRequest, lambda body: _parse_horizon(body, ForwardDistributionRequest, native=False),
              _run_distribution, "forward-distribution-v3", MAX_FORWARD_ROWS),
    Operation(ForwardForecastRequest, _parse_forecast, _run_forecast, "forward-forecast-v3", MAX_FORWARD_ROWS),
    Operation(TerminalThresholdRequest, _parse_terminal, _run_terminal, "terminal-threshold-v3", MAX_FORWARD_ROWS),
)
