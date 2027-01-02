"""Route C — Full multivariate, horizon-native forward model.

Statistical inference (plain-ASCII form; LaTeX backslashes removed so the
module parses without escape warnings):

    Y_t(h) = beta_0 + sum_j beta_j * X_t,j + epsilon_t

with the feature information set

    X_t = [OFI, AD, DMU, Spread, OBI, CVD_slope, Skew]

and the forward target

    Y_t(h) = Mid(t+h) - Mid(t)          for h in {1s, 5s, 30s, 60s, ...}

This substrate answers: "Given the complete observable market state at event
time t, what future price-displacement distribution does the model imply at
horizon h?"

It produces mu_C = beta_0 + sum_j beta_j * X_j and sigma_C (residual
uncertainty), and — only if the probability validation gate passes — the
conditional exceedance probability

    P(Y > theta | X) = Phi((mu_C - theta) / sigma_C)

Route C is independent of Route A and Route B, sharing only contracts and
common utilities.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Iterable

from .contracts import (
    FEATURE_VECTOR_VERSION,
    FORWARD_MODEL_VERSION,
    BestQuoteState,
    FeatureVector,
    ForwardFit,
    ForwardObservation,
    OFIInterval,
    OrderBookEvent,
)
from .fitting_common import ARITHMETIC, MIN_OBSERVATIONS, _fit_id, replay_interval_prefixes
from .microprice import MICROPRICE_ESTIMATOR, SKEW_VERSION, displacement_bps, mid as quote_mid
from .forward_labels import build_forward_observations
from .forward_probability import (
    calibrated_scale, gaussian_tail, matching_receipt, mean_ticks, score_holdout,
)
from market_service.runtime.horizons import NATIVE_HORIZON_ORDER

# ---------------------------------------------------------------------------
# Route C frozen constants
# ---------------------------------------------------------------------------

# Phase S-2 (docs/STATE_CHARTER_SPEC.md): the native forward horizons are
# owned by the tree-wide charter module — this is an IDENTITY to
# runtime/horizons.NATIVE_HORIZON_ORDER, not a local copy. Route C remains
# the plane that FITS at these horizons; the vocabulary is chartered.
FORWARD_HORIZONS_MS: tuple[int, ...] = NATIVE_HORIZON_ORDER
MIN_OOS_OBSERVATIONS = 30
OOS_SPLIT_METHOD = "time-ordered-70/30-purged-by-label-end-v1"
FORWARD_SCENARIO_VERSION = "fwd-scenario-v2"
FORWARD_BUCKET_MS = 10_000

# Unit-free tolerance after centering and scaling. Quote features are derived
# at finite Decimal precision, so algebraic identities such as dmu = spread *
# OBI / 2 on a fixed-spread tape are not necessarily *exact* digit for digit.
_RANK_TOL = Decimal("1e-8")
_SOLVER = "centered-scaled-reorthogonalized-qr-v1"

# The xt-v2 wire shape is unchanged. The OFI/AD definitions distinguish an
# event-time prefix (reset on source degradation) from the old closed bucket;
# these versions enter the vector and fit schema hashes.
FEATURE_DEF_VERSIONS: dict[str, str] = {
    "ofi_10s": "interval_ofi_prefix_reset-v3",
    "ad_10s": "event_mean_best_bid_ask_prefix_reset_v2",
    "dmu": MICROPRICE_ESTIMATOR,
    "spread_bps": "spread-v1",
    "obi_top": "obi-top-v1",
    "cvd_slope_60s": "cvd-slope-v1",
    "skew_bps": SKEW_VERSION,
}


# ---------------------------------------------------------------------------
# Feature schema & input hashing
# ---------------------------------------------------------------------------


def feature_schema_hash(
    *, vector_version: str, feature_keys: Iterable[str],
    def_versions: dict[str, str], quality_policy: str = "null-omission-v1",
) -> str:
    """Hash the exact feature information set and its definition versions."""
    keys = tuple(sorted(str(k) for k in feature_keys))
    payload = {
        "vector_version": vector_version,
        "feature_keys": keys,
        "def_versions": {k: def_versions.get(k, "") for k in keys},
        "quality_policy": quality_policy,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def feature_input_hash(
    *, symbol: str, venue: str, ts_ms: int,
    fields: dict[str, str], def_versions: dict[str, str],
) -> str:
    """SHA-256 over the canonical feature-vector bytes (replay guarantee)."""
    keys = tuple(sorted(fields))
    payload = {
        "symbol": symbol.upper(), "venue": venue, "ts_ms": ts_ms,
        "fields": fields, "def_versions": def_versions,
        "feature_keys": keys,
        "feature_schema_hash": feature_schema_hash(
            vector_version=FEATURE_VECTOR_VERSION,
            feature_keys=keys, def_versions=def_versions,
        ),
        "vector_version": FEATURE_VECTOR_VERSION,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Feature vector builder
# ---------------------------------------------------------------------------


def build_feature_vector(
    *,
    symbol: str,
    venue: str,
    ts_ms: int,
    ofi: Decimal | None = None,
    average_depth: Decimal | None = None,
    quote: BestQuoteState | None = None,
    displacement: Decimal | None = None,
    cvd_slope: Decimal | None = None,
    quality: str = "exact_feed",
) -> FeatureVector:
    """Promote Decimal measurements into a versioned xt-v2 vector (pure).

    Floats from substrates/poller must NEVER be passed here — recompute in
    Decimal from raw events/trades first. Unavailable fields are omitted
    (NULL = not-provided, never zero-filled). ``ofi`` and ``average_depth``
    describe the in-window exact-feed prefix of the aligned 10s bucket through
    this event, restarting after any degraded source event. ``displacement``
    may be passed explicitly (D1 output) or derived from ``quote``; an explicit
    value wins.
    """
    if not symbol or not venue:
        raise ValueError("symbol and venue are required")
    if type(ts_ms) is not int or ts_ms <= 0:
        raise ValueError("ts_ms must be a positive integer")
    if quote is not None:
        if (quote.symbol, quote.venue) != (symbol.upper(), venue):
            raise ValueError("feature quote belongs to another market")
        if quote.exchange_ts_ms > ts_ms:
            raise ValueError("feature quote is after the exchange-time anchor")
    for name, value in (("ofi", ofi), ("average_depth", average_depth),
                         ("displacement", displacement), ("cvd_slope", cvd_slope)):
        if value is not None and not isinstance(value, Decimal):
            raise TypeError(f"{name} must be Decimal")
        if value is not None and not value.is_finite():
            raise ValueError(f"{name} must be finite")
    fields: dict[str, str] = {}
    defs: dict[str, str] = {}

    def _put(key: str, value: Decimal | None) -> None:
        if value is not None:
            fields[key] = format(value, "f")
            defs[key] = FEATURE_DEF_VERSIONS[key]

    _put("ofi_10s", ofi)
    _put("ad_10s", average_depth)
    with localcontext(ARITHMETIC):
        if quote is not None:
            from .microprice import displacement as quote_displacement
            quote.validate()
            if displacement is None:
                displacement = quote_displacement(quote)
        _put("dmu", displacement)
        if quote is not None:
            midpoint = quote_mid(quote)
            _put("spread_bps", (quote.ask_price - quote.bid_price) / midpoint * Decimal(10000))
            queue = quote.bid_qty + quote.ask_qty
            _put("obi_top", (quote.bid_qty - quote.ask_qty) / queue if queue != 0 else None)
            _put("skew_bps", displacement_bps(quote))
    _put("cvd_slope_60s", cvd_slope)
    keys = tuple(sorted(fields))
    schema_digest = feature_schema_hash(
        vector_version=FEATURE_VECTOR_VERSION,
        feature_keys=keys, def_versions=defs,
    )
    digest = feature_input_hash(
        symbol=symbol, venue=venue, ts_ms=ts_ms, fields=fields, def_versions=defs,
    )
    return FeatureVector(
        symbol=symbol.upper(), venue=venue, ts_ms=ts_ms,
        vector_version=FEATURE_VECTOR_VERSION, fields=fields, def_versions=defs,
        quality=quality, input_hash=digest,
        feature_keys=keys, feature_schema_hash=schema_digest,
    )


# ---------------------------------------------------------------------------
# Internal helpers for the OLS solver
# ---------------------------------------------------------------------------


def _forward_input_hash(symbol: str, venue: str, horizon_ms: int,
                        pairs: list[ForwardObservation], *,
                        feature_keys: tuple[str, ...] = (),
                        feature_schema_hash_value: str = "") -> str:
    payload = {
        "symbol": symbol.upper(), "venue": venue, "horizon_ms": horizon_ms,
        "model_version": FORWARD_MODEL_VERSION,
        "feature_keys": feature_keys,
        "feature_schema_hash": feature_schema_hash_value,
        "xs": [p.x.to_dict() for p in pairs],
        "ys": [p.y_ticks.get(horizon_ms) for p in pairs],
        "excluded": [p.excluded.get(horizon_ms) for p in pairs],
        "label_ends": [p.resolved_target_ts_ms.get(horizon_ms) for p in pairs],
        "split_method": OOS_SPLIT_METHOD,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _dot(a: list[Decimal], b: list[Decimal]) -> Decimal:
    return sum((v * w for v, w in zip(a, b, strict=True)), Decimal(0))


@dataclass(frozen=True)
class _RankedOLS:
    active: list[int]
    beta: list[Decimal]
    inverse: list[list[Decimal]]
    basis: list[list[Decimal]]
    dependencies: list[list[Decimal]]
    leverage_limit: Decimal

    def diagnostics(self, columns: list[str], y: list[Decimal]) -> dict[str, Any]:
        # Both matrices act on [1, *feature_keys], *including* dropped columns.
        # Persist only O(k²) information, never the tape or the n-by-k Q matrix.
        def encode(matrix: list[list[Decimal]]) -> list[list[str]]:
            return [[str(v) for v in row] for row in matrix]

        return {
            "solver": _SOLVER, "rank": len(self.active), "rank_tolerance": str(_RANK_TOL),
            "dropped_features": [name for i, name in enumerate(columns) if i not in self.active],
            "support_basis": encode(self.basis), "support_constraints": encode(self.dependencies),
            "leverage_limit": str(self.leverage_limit), "max_abs_target_ticks": str(max(map(abs, y))),
        }


def _ranked_ols(X: list[list[Decimal]], y: list[Decimal]) -> _RankedOLS | None:
    """Small deterministic QR, in fixed feature order, with a second MGS pass.

    Track each orthonormal column q as X @ t in original units. For retained
    columns Q = X_active @ T, so beta = T Q' y and (X'X)^-1 = T T'. Rejected
    directions give constraints on future x, **not** assumed zero coefficients
    for arbitrary extrapolations. Never form the ill-conditioned normal equations.
    """
    n = len(y)
    if not X or n != len(X) or not X[0]:
        return None
    k = len(X[0])
    if any(len(row) != k for row in X):
        return None
    with localcontext(ARITHMETIC):
        intercept = all(row[0] == 1 for row in X)
        active: list[int] = []
        orthogonal: list[list[Decimal]] = []
        basis: list[list[Decimal]] = []
        dependencies: list[list[Decimal]] = []
        scales: list[Decimal] = []
        for j in range(k):
            col = [row[j] for row in X]
            weights = [Decimal(0)] * k
            weights[j] = Decimal(1)
            center = sum(col, Decimal(0)) / n if intercept and j else Decimal(0)
            if center:
                weights[0] = -center
                col = [v - center for v in col]
            norm = _dot(col, col).sqrt()
            scales.append(norm)
            if norm <= _RANK_TOL * abs(center) * Decimal(n).sqrt():
                # Includes an all-zero column and a numeric constant with
                # different wire spellings (e.g. "1" and "1.00").
                size = abs(center) or Decimal(1)
                dependencies.append([v / size for v in weights])
                continue
            col = [v / norm for v in col]
            weights = [v / norm for v in weights]
            for _ in range(2):
                for q, t in zip(orthogonal, basis):
                    projection = _dot(q, col)
                    col = [v - projection * u for v, u in zip(col, q)]
                    weights = [v - projection * u for v, u in zip(weights, t)]
            residual_norm = _dot(col, col).sqrt()
            # Also reject directions that amplify a chain of near-dependencies.
            start = 1 if intercept and j else 0
            amplification = max(abs(weights[i]) * scales[i] for i in range(start, j + 1))
            if residual_norm <= _RANK_TOL * amplification:
                dependencies.append([v / amplification for v in weights])
                continue
            active.append(j)
            orthogonal.append([v / residual_norm for v in col])
            basis.append([v / residual_norm for v in weights])

        if not active:
            return None
        qty = [_dot(q, y) for q in orthogonal]
        transform = [[t[i] for t in basis] for i in active]
        beta = [_dot(row, qty) for row in transform]
        inverse = [[_dot(a, b) for b in transform] for a in transform]
        max_leverage = max(sum(v * v for v in row) for row in zip(*orthogonal))
        # Do not extrapolate more than twice the most extreme fitted leverage,
        # or beyond unit leverage. The small tolerance covers Decimal roundoff.
        limit = min(Decimal(1), 2 * max_leverage) + _RANK_TOL
        return _RankedOLS(active, beta, inverse, basis, dependencies, limit)


def _solve_ols(
    X: list[list[Decimal]], y: list[Decimal],
) -> tuple[list[Decimal], list[list[Decimal]]] | None:
    """Strict full-rank OLS. A rank-deficient design has no inverse."""
    solved = _ranked_ols(X, y)
    if solved is None or len(solved.active) != len(X[0]):
        return None
    return solved.beta, solved.inverse


def _ols_diagnostics(
    X: list[list[Decimal]], y: list[Decimal], beta: list[Decimal],
    inverse: list[list[Decimal]],
) -> dict[str, Any]:
    """Calculate fit diagnostics, HC0 errors, and heteroskedasticity flag."""
    n = len(y)
    k = len(beta)
    yhat = [sum(b * v for b, v in zip(beta, row)) for row in X]
    residuals = [actual - predicted for actual, predicted in zip(y, yhat)]
    ybar = sum(y, Decimal(0)) / Decimal(n)
    sst = sum((value - ybar) ** 2 for value in y)
    ssr = sum(value ** 2 for value in residuals)
    r2 = (Decimal(1) - ssr / sst) if sst != 0 else None
    resid_std = (ssr / Decimal(max(n - k, 1))).sqrt() if n > k else None
    # HC0 diagonal = sum_i (e_i * [(X'X)^-1 x_i]_j)^2. Squaring each
    # influence before summing avoids cancellation in the sandwich product.
    # No residual degrees of freedom means no usable uncertainty estimate.
    stderr = [sum((_dot(row, x) * e) ** 2 for x, e in zip(X, residuals)).sqrt()
              if n > k else None for row in inverse]
    order = sorted(range(n), key=lambda i: abs(yhat[i] - ybar))
    half = n // 2
    low = sum(residuals[i] ** 2 for i in order[:half]) / Decimal(max(half, 1))
    high = sum(residuals[i] ** 2 for i in order[half:]) / Decimal(max(n - half, 1))
    return {
        "yhat": yhat, "residuals": residuals, "r2": r2,
        "resid_std": resid_std, "stderr": stderr,
        "hetero": bool((high > low * 2) or (low > high * 2)) if n >= 4 else False,
    }


def _prediction_metrics(actual: list[Decimal], predicted: list[Decimal],
                        baseline: Decimal) -> dict[str, Decimal | None]:
    """OOS metrics against a fixed baseline mean."""
    if not actual:
        return {"r2": None, "mae": None, "rmse": None}
    errors = [a - p for a, p in zip(actual, predicted)]
    sse = sum(e ** 2 for e in errors)
    sst = sum((a - baseline) ** 2 for a in actual)
    return {
        "r2": (Decimal(1) - sse / sst) if sst != 0 else None,
        "mae": sum(abs(e) for e in errors) / Decimal(len(errors)),
        "rmse": (sse / Decimal(len(errors))).sqrt(),
    }


def _supported(row: list[Decimal], basis: list[list[Decimal]],
               dependencies: list[list[Decimal]], limit: Decimal) -> bool:
    """The live vector must lie on the fitted subspace and within its leverage support."""
    with localcontext(ARITHMETIC):
        return (all(abs(_dot(row, null)) <= _RANK_TOL for null in dependencies)
                and sum(_dot(row, t) ** 2 for t in basis) <= limit)


def _disjoint_indices(rows: list[ForwardObservation], horizon_ms: int) -> list[int]:
    """Greedy, outcome-blind non-overlapping subset; not a claim of independence."""
    indices = []
    end = -1
    for i, pair in enumerate(rows):
        if pair.x.ts_ms >= end:
            indices.append(i)
            end = pair.resolved_target_ts_ms[horizon_ms]
    return indices


def _beats_benchmarks(actual: list[Decimal], predicted: list[Decimal],
                      ofi: list[Decimal], train_mean: Decimal) -> bool:
    """Strict MAE and squared-error gains; numerical ties are not evidence of skill."""
    if not actual or not ofi:
        return False
    def losses(forecast: list[Decimal]) -> tuple[Decimal, Decimal]:
        errors = [a - p for a, p in zip(actual, forecast, strict=True)]
        return sum(map(abs, errors)), _dot(errors, errors)

    mae, sse = losses(predicted)
    margin = Decimal(1) - Decimal("1e-12")
    for baseline in (ofi, [Decimal(0)] * len(actual)):
        base_mae, base_sse = losses(baseline)
        if mae >= base_mae * margin or sse >= base_sse * margin:
            return False
    return sse < sum((a - train_mean) ** 2 for a in actual) * margin


# ---------------------------------------------------------------------------
# Per-horizon multivariate OLS
# ---------------------------------------------------------------------------


def _eligible_forward_rows(
    pairs: list[ForwardObservation], horizon_ms: int, keys: tuple[str, ...],
    *, symbol: str, venue: str,
) -> list[ForwardObservation]:
    """Select finite, complete rows in the supplied chronological tape order."""
    eligible = []
    for pair in pairs:
        x = pair.x
        target = pair.y_ticks.get(horizon_ms)
        if (x.quality != "exact_feed" or x.symbol.upper() != symbol.upper()
                or x.venue != venue or target is None or horizon_ms in pair.excluded):
            continue
        try:
            if Decimal(target).is_finite() and all(Decimal(x.fields[k]).is_finite() for k in keys):
                eligible.append(pair)
        except (ArithmeticError, KeyError, TypeError, ValueError):
            continue
    return eligible


@dataclass(frozen=True)
class _PurgedSplit:
    train: tuple[int, ...]
    test: tuple[int, ...]
    cut: int
    cutoff_ts_ms: int | None
    n_train_purged: int
    n_train_unresolved: int
    n_oos_unresolved: int


def _purged_split(rows: list[ForwardObservation], horizon_ms: int) -> _PurgedSplit:
    """Keep the nominal OOS suffix; purge unsafe labels from its training prefix.

    A label whose endpoint shares the first test timestamp isn't knowable
    strictly before that origin. Do not backfill purged rows from the holdout.
    """
    n = len(rows)
    cut = max(1, n * 7 // 10) if n else 0
    if cut == n:
        return _PurgedSplit((), (), cut, None, 0, 0, 0)
    cutoff = rows[cut].x.ts_ms
    train, test = [], []
    purged = train_unknown = test_unknown = 0
    for i, pair in enumerate(rows):
        endpoint = pair.resolved_target_ts_ms.get(horizon_ms)
        valid = type(endpoint) is int and endpoint >= pair.x.ts_ms + horizon_ms
        if i < cut:
            if not valid:
                train_unknown += 1
            elif endpoint >= cutoff:
                purged += 1
            else:
                train.append(i)
        elif not valid:
            test_unknown += 1
        else:
            test.append(i)
    return _PurgedSplit(tuple(train), tuple(test), cut, cutoff, purged, train_unknown, test_unknown)


def verified_oos_pairs(fit: ForwardFit, pairs: list[ForwardObservation]) -> list[ForwardObservation] | None:
    """Reconstruct the exact validation population, or refuse unverifiable provenance."""
    if (fit.horizon_ms not in FORWARD_HORIZONS_MS or fit.model_version != FORWARD_MODEL_VERSION
            or fit.split_method != OOS_SPLIT_METHOD or fit.oos_cutoff_ts_ms is None or not fit.n_train):
        return None
    ordered = sorted(pairs, key=lambda p: p.x.ts_ms)
    if _forward_input_hash(fit.symbol, fit.venue, fit.horizon_ms, ordered,
                           feature_keys=fit.feature_keys,
                           feature_schema_hash_value=fit.feature_schema_hash) != fit.input_hash:
        return None
    if _fit_id("fwd", fit.input_hash) != fit.fit_id:
        return None
    rows = _eligible_forward_rows(ordered, fit.horizon_ms, fit.feature_keys,
                                  symbol=fit.symbol, venue=fit.venue)
    split = _purged_split(rows, fit.horizon_ms)
    if (fit.oos_cut, fit.oos_cutoff_ts_ms, fit.n_train, fit.n_oos, fit.n_train_purged,
        fit.n_train_unresolved, fit.n_oos_unresolved) != (
            split.cut, split.cutoff_ts_ms, len(split.train), len(split.test), split.n_train_purged,
            split.n_train_unresolved, split.n_oos_unresolved):
        return None
    return [rows[i] for i in split.test]


def fit_forward_ols(
    pairs: list[ForwardObservation],
    *,
    symbol: str,
    venue: str,
    horizon_ms: int,
    feature_keys: list[str] | None = None,
    min_observations: int = MIN_OBSERVATIONS,
    min_oos_observations: int = MIN_OOS_OBSERVATIONS,
) -> tuple[ForwardFit, list[ForwardObservation]]:
    """Per-horizon multivariate OLS Y(h) ~ X (Decimal, time-ordered OOS).

    Usable rows: vector quality ``exact_feed`` with a non-NULL y for this
    horizon. Design columns: ``feature_keys`` (default: explicit sorted
    union of present fields, complete-case rows only, intercept always added).
    OOS coefficients use the first 70% minus labels not known strictly before
    the first holdout anchor. Deployment coefficients still use the full
    fitted window. ``status``
    remains the compatibility projection, while ``estimation_status`` and
    ``validation_status`` distinguish a fitted model from a validated one.
    """
    if horizon_ms not in FORWARD_HORIZONS_MS:
        raise ValueError(f"unsupported horizon_ms: {horizon_ms!r}")
    pairs = sorted(pairs, key=lambda p: p.x.ts_ms)  # stable; keep tape order for ties
    candidates = _eligible_forward_rows(pairs, horizon_ms, (), symbol=symbol, venue=venue)
    requested_keys = tuple(sorted(feature_keys or {k for p in candidates for k in p.x.fields}))
    usable = _eligible_forward_rows(candidates, horizon_ms, requested_keys, symbol=symbol, venue=venue)
    split = _purged_split(usable, horizon_ms)
    n_excluded = len(pairs) - len(usable)
    definition_versions: dict[str, str] = {}
    for key in requested_keys:
        definitions = {p.x.def_versions.get(key) for p in usable}
        if len(definitions) > 1:
            raise ValueError(f"mixed feature definitions for {key}")
        if definitions and None not in definitions:
            definition_versions[key] = definitions.pop()
    schema_digest = feature_schema_hash(
        vector_version=FEATURE_VECTOR_VERSION,
        feature_keys=requested_keys, def_versions=definition_versions,
    )
    digest = _forward_input_hash(
        symbol, venue, horizon_ms, pairs,
        feature_keys=requested_keys, feature_schema_hash_value=schema_digest,
    )
    model_meta: dict[str, Any] = {
        "feature_keys": requested_keys,
        "feature_schema_hash": schema_digest,
        "feature_definition_versions": definition_versions,
        "split_method": OOS_SPLIT_METHOD,
        "train_r2": None, "oos_r2": None, "oos_mae": None,
        "oos_rmse": None, "baseline_oos_r2": None,
        "baseline_oos_mae": None, "estimation_status": "insufficient",
        "validation_status": "unvalidated", "probability_status": "not_requested",
        "oos_betas": {}, "oos_resid_std": None,
    }

    def _make(betas: dict[str, Decimal], stderr: dict[str, Decimal | None],
              r2: Decimal | None, resid: Decimal | None, hetero: bool,
              oos: Decimal | None, comp: dict[str, str],
              status: str, n: int) -> ForwardFit:
        return ForwardFit(
            fit_id=_fit_id("fwd", digest), symbol=symbol.upper(), venue=venue,
            horizon_ms=horizon_ms,
            betas={k: format(v, "f") for k, v in betas.items()},
            stderr={k: (format(v, "f") if v is not None else None) for k, v in stderr.items()},
            r2=format(r2, "f") if r2 is not None else None,
            resid_std=format(resid, "f") if resid is not None else None,
            hetero_flag=hetero, n_obs=n, n_excluded=n_excluded,
            oos_skill=format(oos, "f") if oos is not None else None,
            comparator=comp, input_hash=digest,
            model_version=FORWARD_MODEL_VERSION, status=status,
            feature_keys=model_meta["feature_keys"],
            feature_schema_hash=model_meta["feature_schema_hash"],
            feature_definition_versions=model_meta["feature_definition_versions"],
            n_train=len(split.train), n_oos=len(split.test),
            split_method=model_meta["split_method"],
            train_r2=(format(model_meta["train_r2"], "f")
                      if model_meta["train_r2"] is not None else None),
            oos_r2=(format(model_meta["oos_r2"], "f")
                    if model_meta["oos_r2"] is not None else None),
            oos_mae=(format(model_meta["oos_mae"], "f")
                     if model_meta["oos_mae"] is not None else None),
            oos_rmse=(format(model_meta["oos_rmse"], "f")
                      if model_meta["oos_rmse"] is not None else None),
            baseline_oos_r2=(format(model_meta["baseline_oos_r2"], "f")
                             if model_meta["baseline_oos_r2"] is not None else None),
            baseline_oos_mae=(format(model_meta["baseline_oos_mae"], "f")
                             if model_meta["baseline_oos_mae"] is not None else None),
            estimation_status=model_meta["estimation_status"],
            validation_status=model_meta["validation_status"],
            probability_status=model_meta["probability_status"],
            oos_betas={k: format(v, "f") for k, v in model_meta["oos_betas"].items()},
            oos_resid_std=(format(model_meta["oos_resid_std"], "f")
                           if model_meta["oos_resid_std"] is not None else None),
            oos_cut=split.cut, oos_cutoff_ts_ms=split.cutoff_ts_ms,
            n_train_purged=split.n_train_purged, n_train_unresolved=split.n_train_unresolved,
            n_oos_unresolved=split.n_oos_unresolved,
            numerical_diagnostics=model_meta.get("numerical_diagnostics", {}),
        )

    keys = list(requested_keys)
    with localcontext(ARITHMETIC):
        if len(usable) < 2:
            return _make({"intercept": Decimal(0)}, {"intercept": None},
                          None, None, False, None, {}, "insufficient", len(usable)), usable
        cols = ["intercept", *keys]
        kept = usable
        X = [[Decimal(1), *(Decimal(p.x.fields[k]) for k in keys)] for p in kept]
        y = [Decimal(p.y_ticks[horizon_ms]) for p in kept]
        n = len(y)
        solved = _ranked_ols(X, y)
        if solved is None or len(solved.active) < 2 or n <= len(solved.active):
            # The intercept-only null model has no feature information. A
            # saturated model cannot support a residual distribution either.
            return _make({"intercept": sum(y, Decimal(0)) / n}, {"intercept": None},
                          None, None, False, None, {}, "insufficient", n), kept

        diagnostics = solved.diagnostics(cols, y)
        model_meta["numerical_diagnostics"] = diagnostics
        full_design = [[row[i] for i in solved.active] for row in X]
        full_stats = _ols_diagnostics(full_design, y, solved.beta, solved.inverse)
        active_cols = [cols[i] for i in solved.active]
        betas = dict(zip(active_cols, solved.beta))
        se = dict(zip(active_cols, full_stats["stderr"]))
        r2 = full_stats["r2"]
        resid_std = full_stats["resid_std"]
        hetero = bool(full_stats["hetero"])

        # Rank, centering and scaling for validation come from training only.
        train_X = [X[i] for i in split.train]
        train_y = [y[i] for i in split.train]
        test_X = [X[i] for i in split.test]
        test_y = [y[i] for i in split.test]
        disjoint = _disjoint_indices([kept[i] for i in split.test], horizon_ms)
        diagnostics["n_oos_nonoverlapping"] = len(disjoint)
        train_solved = _ranked_ols(train_X, train_y)
        train_mean = sum(train_y, Decimal(0)) / len(train_y) if train_y else Decimal(0)
        test_hat: list[Decimal] = []
        baseline_hat: list[Decimal] = []
        oos: Decimal | None = None
        oos_metrics: dict[str, Decimal | None] = {"r2": None, "mae": None, "rmse": None}
        train_stats: dict[str, Any] | None = None
        if train_solved is not None and 1 < len(train_solved.active) < len(train_y):
            active = train_solved.active
            train_design = [[row[j] for j in active] for row in train_X]
            train_stats = _ols_diagnostics(train_design, train_y, train_solved.beta, train_solved.inverse)
            test_hat = [_dot(train_solved.beta, [row[j] for j in active]) for row in test_X]
            oos_metrics = _prediction_metrics(test_y, test_hat, train_mean)
            oos = oos_metrics["r2"]
            model_meta["oos_betas"] = {cols[j]: b for j, b in zip(active, train_solved.beta)}
            model_meta["oos_resid_std"] = train_stats["resid_std"]
            diagnostics["train_rank"] = len(active)
            diagnostics["n_oos_unsupported"] = sum(
                not _supported(row, train_solved.basis, train_solved.dependencies, train_solved.leverage_limit)
                for row in test_X
            )
        model_meta["train_r2"] = train_stats["r2"] if train_stats else None
        model_meta["oos_r2"] = oos_metrics["r2"]
        model_meta["oos_mae"] = oos_metrics["mae"]
        model_meta["oos_rmse"] = oos_metrics["rmse"]
        # Univariate OFI comparator on the identical time split.
        comp: dict[str, str] = {}
        baseline_oos: dict[str, Decimal | None] = {"r2": None, "mae": None, "rmse": None}
        if "ofi_10s" in keys:
            ofi_index = 1 + keys.index("ofi_10s")
            baseline_train_X = [[Decimal(1), row[ofi_index]] for row in train_X]
            baseline_test_X = [[Decimal(1), row[ofi_index]] for row in test_X]
            baseline_train = _solve_ols(baseline_train_X, train_y)
            if baseline_train is not None:
                baseline_beta, _baseline_inverse = baseline_train
                baseline_hat = [sum(b * v for b, v in zip(baseline_beta, row))
                                for row in baseline_test_X]
                baseline_oos = _prediction_metrics(test_y, baseline_hat, train_mean)
                comp = {
                    "beta_ofi": format(baseline_beta[1], "f"),
                    "n": str(len(train_y) + len(test_y)),
                    "oos_r2": (format(baseline_oos["r2"], "f")
                               if baseline_oos["r2"] is not None else ""),
                    "oos_mae": (format(baseline_oos["mae"], "f")
                                if baseline_oos["mae"] is not None else ""),
                }
        model_meta["baseline_oos_r2"] = baseline_oos["r2"]
        model_meta["baseline_oos_mae"] = baseline_oos["mae"]
        if train_y and test_y:
            no_change = _prediction_metrics(test_y, [Decimal(0)] * len(test_y), train_mean)
            comp.update({f"no_change_oos_{k}": format(v, "f")
                         for k, v in no_change.items() if v is not None})

        if n < min_observations:
            status = "insufficient"
            model_meta["estimation_status"] = "insufficient"
            model_meta["validation_status"] = "unvalidated"
        else:
            model_meta["estimation_status"] = "fitted"
            enough_oos = len(disjoint) >= min_oos_observations
            enough_train = len(train_y) >= min_observations
            if not enough_oos or oos is None or not enough_train:
                model_meta["validation_status"] = "unvalidated"
            else:
                # Report scores on the complete original holdout. Do not
                # promote a model on the strength of overlapping labels alone.
                beats_both = (_beats_benchmarks(test_y, test_hat, baseline_hat, train_mean)
                              and _beats_benchmarks([test_y[i] for i in disjoint],
                                                    [test_hat[i] for i in disjoint],
                                                    [baseline_hat[i] for i in disjoint], train_mean))
                diagnostics["beats_ofi_and_no_change"] = beats_both
                supported = (train_solved is not None and train_solved.active == solved.active
                             and diagnostics.get("n_oos_unsupported") == 0)
                validated = (beats_both and supported and train_stats is not None
                             and not train_stats["hetero"] and not hetero)
                model_meta["validation_status"] = "validated" if validated else "provisional"
            status = ("validated" if model_meta["validation_status"] == "validated"
                      else "provisional")
            # A fit alone does not provide a threshold-specific reliability report.
            model_meta["probability_status"] = "not_requested"
        return _make(betas, se, r2, resid_std, hetero, oos, comp, status, n), kept


# ---------------------------------------------------------------------------
# Distribution prediction & calibration
# ---------------------------------------------------------------------------


def predict_distribution(
    fit: ForwardFit, x: FeatureVector, *, theta_ticks: Decimal | None = None,
    calibration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Expected Y(h) plus intervals and explicitly gated probabilities.

    The Gaussian calculation is retained, but probabilities are only emitted
    when an explicit OOS calibration report has ``status == 'passed'``.
    Without that report the mean and residual interval remain available while
    probability fields are null with a refusal reason.
    """
    if fit.status not in ("validated", "provisional"):
        raise ValueError(f"cannot predict from {fit.status} forward fit {fit.fit_id}")
    if (x.symbol.upper(), x.venue) != (fit.symbol.upper(), fit.venue):
        raise ValueError("feature vector belongs to a different instrument")
    if fit.feature_keys:
        if fit.feature_schema_hash != x.feature_schema_hash:
            raise ValueError(
                "feature schema hash mismatch: "
                f"fit={fit.feature_schema_hash!r}, vector={x.feature_schema_hash!r}"
            )
        expected = tuple(sorted(k for k in fit.feature_keys if k != "intercept"))
        actual = tuple(sorted(x.fields))
        if actual != expected:
            raise ValueError(
                "feature schema mismatch: "
                f"fit={expected!r}, vector={actual!r}"
            )
        if fit.feature_definition_versions:
            for key in expected:
                expected_def = fit.feature_definition_versions.get(key)
                actual_def = x.def_versions.get(key)
                if expected_def and actual_def != expected_def:
                    raise ValueError(
                        f"feature definition mismatch for {key}: "
                        f"fit={expected_def!r}, vector={actual_def!r}"
                    )
    if theta_ticks is not None and isinstance(theta_ticks, float):
        raise TypeError("theta_ticks must be Decimal, not float")
    threshold = theta_ticks if theta_ticks is not None else Decimal(0)
    if not threshold.is_finite():
        raise ValueError("theta_ticks must be finite")
    diagnostic = fit.numerical_diagnostics or {}
    version_ok = (fit.model_version == FORWARD_MODEL_VERSION
                  or (bool(fit.bridge)
                      and fit.model_version.startswith(FORWARD_MODEL_VERSION + "+long-bridge-")))
    if not version_ok or not diagnostic.get("support_basis"):
        raise ValueError("prediction_support_diagnostics_unavailable")
    keys = tuple(fit.feature_keys)
    if not keys or keys != tuple(sorted(keys)):
        raise ValueError("prediction_feature_order_invalid")
    try:
        row = [Decimal(1), *(Decimal(x.fields[k]) for k in keys)]
        basis = [[Decimal(value) for value in r] for r in diagnostic["support_basis"]]
        constraints = [[Decimal(value) for value in r]
                       for r in diagnostic["support_constraints"]]
        leverage_limit = Decimal(diagnostic["leverage_limit"])
        max_abs_y = Decimal(diagnostic["max_abs_target_ticks"])
        if (any(not value.is_finite() for value in row)
                or not basis
                or any(len(r) != len(row) for r in basis + constraints)
                or any(len(r) != len(basis[0]) for r in basis)):
            raise ValueError("prediction_support_diagnostics_invalid")
        if not _supported(row, basis, constraints, leverage_limit):
            raise ValueError("prediction_input_outside_fitted_support")
    except (KeyError, TypeError, ArithmeticError, InvalidOperation) as exc:
        raise ValueError("prediction_input_outside_fitted_support") from exc
    train_mean, train_sigma = calibrated_scale(fit, x)
    if fit.bridge:
        probability_reason = "long_horizon_calibration_not_tested"
    elif fit.validation_status != "validated":
        probability_reason = "forecast_validation_not_passed"
    elif (fit.model_version != FORWARD_MODEL_VERSION or fit.split_method != OOS_SPLIT_METHOD
          or fit.oos_cutoff_ts_ms is None or not fit.n_train or not fit.n_oos):
        probability_reason = "purged_oos_population_unverified"
    elif calibration is None:
        probability_reason = "calibration_not_provided"
    elif calibration.get("status") != "passed":
        probability_reason = str(calibration.get("reason") or "calibration_not_passed")
    elif not matching_receipt(fit, calibration, threshold):
        probability_reason = "calibration_scope_mismatch"
    elif train_mean is None or train_sigma is None:
        probability_reason = "train_only_oos_predictions_unavailable"
    elif fit.resid_std is None or Decimal(fit.resid_std) <= 0:
        probability_reason = "forecast_residual_scale_unavailable"
    else:
        probability_reason = None
    probability_allowed = probability_reason is None
    with localcontext(ARITHMETIC):
        betas = {kk: Decimal(vv) for kk, vv in fit.betas.items()}
        exp = mean_ticks(betas, x)
        resid = Decimal(fit.resid_std) if fit.resid_std is not None else None
        if not exp.is_finite() or abs(exp) > max(Decimal(1), max_abs_y * Decimal(10)):
            raise ValueError("prediction_estimate_outside_fitted_scale")
        if resid is not None and (not resid.is_finite() or resid <= 0):
            resid = None
        interval_allowed = (fit.validation_status == "validated" and not fit.bridge
                            and resid is not None)
        interval_reason = None if interval_allowed else (
            "long_horizon_interval_not_validated" if fit.bridge else
            "forecast_validation_not_passed" if fit.validation_status != "validated" else
            "forecast_residual_scale_unavailable")
        def _tick_text(value: Decimal) -> str:
            if value == 0 or abs(value) < Decimal("1e-40"):
                return "0"
            return str(value.normalize())

        out: dict[str, Any] = {
            "expected_ticks": _tick_text(exp),
            "variance_ticks": _tick_text(resid * resid) if interval_allowed else None,
            "interval_lo_95": _tick_text(exp - Decimal("1.96") * resid) if interval_allowed else None,
            "interval_hi_95": _tick_text(exp + Decimal("1.96") * resid) if interval_allowed else None,
            "interval_status": "model_implied" if interval_allowed else "refused",
            "interval_reason": interval_reason,
            "p_positive": None,
            "p_above_theta": None,
            "probability_status": "model_implied" if probability_allowed else "refused",
            "probability_reason": probability_reason,
            "resid_std": _tick_text(resid) if resid is not None else None,
            "fit_id": fit.fit_id,
            "horizon_ms": fit.horizon_ms,
            "forecast_type": "long_horizon_bridge" if fit.bridge else "native_forecast",
            "horizon_regime": "long" if fit.bridge else "native",
            **({"bridge": dict(fit.bridge), "calibration_scope": "source_horizon_only"} if fit.bridge else {}),
            "assumptions": {
                "gaussian_probability": True,
                "linear_impact_scaling": False,
            },
            "assumption": "normal-approx probabilities from residual std; stated, not proven",
            "calibration": calibration,
            "numerical_diagnostics": {
                "solver": diagnostic.get("solver"),
                "rank": diagnostic.get("rank"),
                "dropped_features": list(diagnostic.get("dropped_features") or ()),
                "leverage_limit": diagnostic.get("leverage_limit"),
                "supported": True,
            },
        }
        if probability_allowed and train_mean is not None and train_sigma is not None:
            probability = str(gaussian_tail(train_mean, train_sigma, threshold, "gt"))
            if threshold == 0:
                out["p_positive"] = probability
            if theta_ticks is not None:
                out["p_above_theta"] = probability
        return out


def calibration_report(
    fit: ForwardFit,
    pairs: list[ForwardObservation],
    *,
    n_bins: int = 5,
    theta_ticks: Decimal | None = None,
    min_observations: int = MIN_OOS_OBSERVATIONS,
    max_bin_error: Decimal = Decimal("0.10"),
    min_bin_observations: int = 5,
) -> dict[str, Any]:
    """OOS reliability report for the Gaussian event probability.

    The report uses only the held-out segment and the train-only coefficients
    stored on ``ForwardFit``. It compares forecast probabilities with the
    realized binary event ``Y > theta``. A failed or thin report refuses the
    probability; it does not change the underlying mean forecast.
    """
    return score_holdout(
        fit, verified_oos_pairs(fit, pairs), n_bins=n_bins,
        threshold=theta_ticks if theta_ticks is not None else Decimal(0),
        min_observations=min_observations, max_bin_error=max_bin_error,
        min_bin_observations=min_bin_observations,
    )


# ---------------------------------------------------------------------------
# D6 horizon-native scenario evaluation
# ---------------------------------------------------------------------------


def evaluate_forward_scenario(
    fit: ForwardFit,
    x: FeatureVector,
    *,
    spot_price: Decimal,
    targets: list[Decimal],
    invalidations: list[Decimal],
    tick_size: Decimal,
    calibration: dict[str, Any] | None = None,
    calibrated: bool = True,
    calibration_refusal: str | None = None,
) -> dict[str, Any]:
    """D6 horizon-native P(P_{t+h}>=T|X) / P(P_{t+h}<=S|X) curves (pure).

    Read-only over D4/D5. Normal-approx is a stated assumption, recorded on
    every output. Miscalibrated horizon -> probs NULL (never 0).
    """
    if isinstance(tick_size, float):
        raise TypeError("tick_size must be Decimal, not float")
    if tick_size <= 0:
        raise ValueError("tick_size must be positive")
    if isinstance(spot_price, float):
        raise TypeError("spot_price must be Decimal, not float")
    if fit.status not in ("validated", "provisional"):
        raise ValueError(f"cannot scenario from {fit.status} fit {fit.fit_id}")
    if (x.symbol.upper(), x.venue) != (fit.symbol.upper(), fit.venue):
        raise ValueError("feature vector belongs to a different instrument")
    if not targets and not invalidations:
        raise ValueError("at least one target or invalidation is required")
    # ``calibrated`` is retained only as a compatibility input. A true value
    # without a calibration report is not sufficient to unlock probabilities.
    if calibrated is False and calibration is None:
        calibration = {"status": "failed", "reason": calibration_refusal or "caller_refused"}
    if calibration is not None and "refusal" not in calibration:
        calibration = dict(calibration)
        if calibration.get("status") != "passed":
            calibration["refusal"] = calibration_refusal or "probability refused: calibration gate failed"
    calibration_theta = None
    if isinstance(calibration, dict) and calibration.get("theta_ticks") is not None:
        try:
            calibration_theta = Decimal(str(calibration["theta_ticks"]))
        except (ArithmeticError, ValueError, TypeError):
            calibration_theta = None
    dist = predict_distribution(
        fit, x, theta_ticks=calibration_theta, calibration=calibration)
    mu = Decimal(str(dist["expected_ticks"]))
    sig_raw = dist.get("resid_std")
    sig = Decimal(str(sig_raw)) if sig_raw is not None else None
    train_mean, train_sigma = calibrated_scale(fit, x)
    # The strict upper-tail event and the inclusive lower tail are complements.
    # Inclusive upper tails require the same labels on the scored population.
    allowed = calibrated and dist["probability_status"] == "model_implied"
    band_method = "null-no-joint-uncertainty"

    def _probability(delta: Decimal, *, upper: bool) -> str | None:
        if (not allowed or train_mean is None or train_sigma is None
                or calibration is None or calibration_theta != delta
                or (upper and calibration.get("n_equal") != 0)):
            return None
        return str(gaussian_tail(train_mean, train_sigma, delta, "gte" if upper else "lte"))

    with localcontext(ARITHMETIC):
        expected_quote = spot_price + mu * tick_size
    out: dict[str, Any] = {
        "scenario_version": FORWARD_SCENARIO_VERSION,
        "fit_id": fit.fit_id, "horizon_ms": fit.horizon_ms,
        "vector_version": x.vector_version,
        "expected_ticks": format(mu, "f"),
        "expected_quote": format(expected_quote, "f"),
        "resid_std_ticks": format(sig, "f") if sig is not None else None,
        "spot_price": format(spot_price, "f"),
        "tick_size": format(tick_size, "f"),
        "band_method": band_method,
        "band_note": "stderr null: no band range",
        "assumption": "normal-approx from D5 residual std; stated, not proven",
        "calibration": calibration or {
            "status": "not_run", "calibrated": False,
            "refusal": "probability refused: calibration report required",
        },
        "forecast_type": "native_forecast" if not fit.bridge else "long_horizon_bridge",
        "horizon_regime": "native" if not fit.bridge else "long_horizon",
        "assumptions": {
            "gaussian_probability": True,
            "linear_impact_scaling": False,
            **({"bridge": dict(fit.bridge)} if fit.bridge else {}),
        },
        "probability_note": "Threshold probabilities require a matching threshold calibration; zero-threshold sign calibration is not transferable. Bands require joint covariance and are withheld.",
        "kind": "forward-conditional (horizon-native)",
        "targets": [], "invalidations": [],
    }
    with localcontext(ARITHMETIC):
        for T in targets:
            if isinstance(T, float):
                raise TypeError("targets must be Decimal, not float")
            d_req = (T - spot_price) / tick_size
            row: dict[str, Any] = {"T": format(T, "f"), "d_req_ticks": format(d_req, "f"),
                                   "p_ge": None, "p_lo": None, "p_hi": None}
            row["p_ge"] = _probability(d_req, upper=True)
            out["targets"].append(row)
        for S in invalidations:
            if isinstance(S, float):
                raise TypeError("invalidations must be Decimal, not float")
            d_req = (S - spot_price) / tick_size
            row2: dict[str, Any] = {"S": format(S, "f"), "d_req_ticks": format(d_req, "f"),
                                    "p_le": None, "p_lo": None, "p_hi": None}
            row2["p_le"] = _probability(d_req, upper=False)
            out["invalidations"].append(row2)
    refused = (any(row["p_ge"] is None for row in out["targets"])
               or any(row["p_le"] is None for row in out["invalidations"]))
    out["probability_status"] = "refused" if refused else "model_implied"
    out["probability_reason"] = None if not refused else (
        calibration_refusal or dist.get("probability_reason")
        or "target_threshold_calibration_not_provided; zero-threshold calibration is not transferable"
    )
    return out


# ---------------------------------------------------------------------------
# D9 skill decay & population key
# ---------------------------------------------------------------------------


def population_key(x: FeatureVector, horizon_ms: int, regime: str | None) -> str:
    """D9 population-membership key (statistical, not architectural)."""
    import hashlib as _hl
    import json as _js
    payload = {"vector_version": x.vector_version, "horizon_ms": horizon_ms,
               "regime": regime if regime is not None else "all",
               "quality": x.quality}
    return _hl.sha256(_js.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def skill_decay_report(
    pairs: list[ForwardObservation],
    fits: dict[int, ForwardFit],
    *,
    regime_of: dict[int, str] | None = None,
) -> dict[str, Any]:
    """D9 per-horizon skill-decay curves with bands (read-only over D4 OOS)."""
    per_h: dict[str, Any] = {}
    nulls: list[str] = []
    finalized: list[int] = []
    for h in sorted(fits):
        f = fits[h]
        if f.bridge:
            # Long-horizon bridge: no in-window labels exist at h. Report the
            # extrapolation honestly — source labels counted, skill decayed,
            # never "finalized" (an extrapolation is not a validated fit).
            src = int(f.bridge.get("source_horizon_ms") or 0)
            n_src = sum(1 for p in pairs if p.y_ticks.get(src) is not None
                        and p.x.quality == "exact_feed")
            per_h[str(h)] = {
                "oos_skill": f.oos_skill, "n": None, "status": f.status,
                "validation_status": f.validation_status, "n_oos": None,
                "source_n_oos": (f.bridge.get("source_oos") or {}).get("n_oos"),
                "extrapolated": True,
                "bridge": dict(f.bridge),
                "source_horizon_ms": src,
                "source_n_labels": n_src,
            }
            nulls.append(
                f"{h}: extrapolated from {src}ms via {f.bridge.get('method')} "
                f"(no in-window labels at {h}ms; sigma scaled, skill decayed) "
                "— stated, not proven"
            )
            continue
        n = sum(1 for p in pairs if p.y_ticks.get(h) is not None
                and p.x.quality == "exact_feed")
        per_h[str(h)] = {"oos_skill": f.oos_skill, "n": n, "status": f.status,
                         "validation_status": f.validation_status,
                         "n_oos": f.n_oos}
        if (f.status == "insufficient" or f.oos_skill is None
                or f.validation_status != "validated" or not verified_oos_pairs(f, pairs)):
            nulls.append(
                f"{h}: no validated skill (status={f.status}, "
                f"validation={f.validation_status}, n_oos={f.n_oos}) — null is a result"
            )
        else:
            finalized.append(h)
    per_regime = None
    if regime_of:
        per_regime = {}
        regs = sorted(set(regime_of.values()))
        for r in regs:
            per_regime[r] = {str(h): fits[h].oos_skill for h in sorted(fits)}
    return {
        "per_horizon": per_h,
        "per_regime": per_regime,
        "decay_curve": [{"h": h, "skill": fits[h].oos_skill} for h in sorted(fits)],
        "finalized_horizons": finalized,
        "feed_resolution_note": "1s/5s require event grain (D3); 10s intervals cannot resolve them",
        "null_results": nulls,
    }


# ---------------------------------------------------------------------------
# Forward window replay (pure — owns the point-in-time feature math)
# ---------------------------------------------------------------------------

def replay_forward_features(
    windowed: list[OrderBookEvent],
    *,
    symbol: str,
    venue: str,
    degraded_spans: list[dict[str, Any]] | None = None,
) -> tuple[list[FeatureVector], list[dict[str, Any]]]:
    """Build point-in-time vectors from an already sliced replay window.

    Exact events use the aligned 10s bucket's observed prefix including their
    own transition. A degraded source event omits OFI/AD and clears the prefix
    for subsequent events. Quote-derived fields use the event's current quote.
    The external spans are passed on for label exclusions, not used to change
    previously observed feature values or quality.
    """
    market = symbol.upper(), venue
    for event in windowed:
        if ((event.previous.symbol, event.previous.venue) != market
                or (event.current.symbol, event.current.venue) != market):
            raise ValueError("forward tape belongs to another market")
        if event.previous.exchange_ts_ms > event.current.exchange_ts_ms:
            raise ValueError("forward transition contains a future quote")
    with localcontext(ARITHMETIC):
        prefixes = replay_interval_prefixes(
            windowed, interval_ms=FORWARD_BUCKET_MS, degraded_spans=degraded_spans,
        )
    vectors: list[FeatureVector] = []
    quality_spans: list[dict[str, Any]] = [
        span for span in (degraded_spans or ())
        if isinstance(span, dict) and "start_ts_ms" in span and "end_ts_ms" in span
    ]
    for index, (event, prefix) in enumerate(zip(windowed, prefixes)):
        ts = event.current.exchange_ts_ms
        quality = event.source_quality
        ofi, average_depth = prefix if prefix is not None else (None, None)
        if prefix is None and quality == "exact_feed":
            # The external outage span covers this event's observation time.
            quality = "capture_gap"
        vectors.append(build_feature_vector(
            symbol=symbol, venue=venue, ts_ms=ts,
            ofi=ofi, average_depth=average_depth,
            quote=event.current, quality=quality,
        ))
        if quality != "exact_feed":
            next_ts = (windowed[index + 1].current.exchange_ts_ms
                       if index + 1 < len(windowed) else ts + 1)
            quality_spans.append({
                "start_ts_ms": ts,
                "end_ts_ms": next_ts,
                "quality": quality,
                "reason": quality,
            })
    return vectors, quality_spans


def replay_forward_window(
    windowed: list[OrderBookEvent],
    intervals: list[OFIInterval] | None = None,
    *,
    symbol: str,
    venue: str,
    tick_size: Decimal,
    window_start_ms: int,
    window_end_ms: int,
    degraded_spans: list[dict[str, Any]] | None = None,
) -> tuple[list[FeatureVector], list[tuple[int, Decimal]], list[ForwardObservation], dict[str, int]]:
    """Replay point-in-time features and join forward labels on the same tape.

    Tooling supplies events already sliced to the requested window and
    window-scoped spans of capture gaps, discontinuities, or degraded feed.
    Forward targets crossing a degraded span are refused; cumulative transport
    counters are not quality gates. The optional ``intervals`` argument is
    accepted for backwards compatibility but ignored: neither its presence
    nor its completed quality or measurements is known at an earlier event.
    """
    if window_end_ms < window_start_ms or any(
        not window_start_ms <= e.current.exchange_ts_ms <= window_end_ms for e in windowed
    ):
        raise ValueError("forward event outside the frozen replay window")
    vectors, quality_spans = replay_forward_features(
        windowed, symbol=symbol, venue=venue, degraded_spans=degraded_spans,
    )
    with localcontext(ARITHMETIC):
        mids = [(e.current.exchange_ts_ms, quote_mid(e.current)) for e in windowed]
    pairs, log = build_forward_observations(
        vectors, mids, tick_size=tick_size, venue=venue,
        quality_spans=quality_spans,
    )
    return vectors, mids, pairs, log
