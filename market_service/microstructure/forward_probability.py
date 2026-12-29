"""Compute Gaussian tails on the prediction model actually tested on holdout rows.

The typed evaluator owns its separate, comparison-specific disjoint population.
The event replay receipt here scores the strict Y > theta event. Its exact
complement is Y <= theta. Counting equality as an upper-tail success would
change the observed event whenever any label equals the threshold.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, localcontext
from typing import Any, Literal

from .contracts import FeatureVector, ForwardFit, ForwardObservation
from .fitting_common import ARITHMETIC, _norm_cdf

RELIABILITY_METHOD = "purged-oos-gaussian-gt-v2"


def mean_ticks(betas: dict[str, Decimal], x: FeatureVector) -> Decimal:
    """Evaluate selected columns in the fitted order, independent of JSON key order."""
    with localcontext(ARITHMETIC):
        mean = betas["intercept"]
        for column in sorted(betas):
            if column != "intercept":
                mean += betas[column] * Decimal(x.fields[column])
        return mean


def calibrated_scale(fit: ForwardFit, x: FeatureVector) -> tuple[Decimal | None, Decimal | None]:
    """Use training parameters only. A full-sample refit has no holdout receipt."""
    if not fit.oos_betas or fit.oos_resid_std is None:
        return None, None
    try:
        sigma = Decimal(fit.oos_resid_std)
        if not sigma.is_finite() or sigma <= 0:
            return None, None
        mean = mean_ticks({key: Decimal(value) for key, value in fit.oos_betas.items()}, x)
        if not mean.is_finite():
            return None, None
    except (ArithmeticError, TypeError, ValueError, KeyError):
        return None, None
    return mean, sigma


def gaussian_tail(mean: Decimal, sigma: Decimal, threshold: Decimal,
                  comparison: Literal["gt", "gte", "lte"]) -> Decimal:
    """Evaluate the signed tail directly to avoid losing small probabilities."""
    if (comparison not in ("gt", "gte", "lte")
            or not all(v.is_finite() for v in (mean, sigma, threshold)) or sigma <= 0):
        raise ValueError("expected a supported comparator, finite inputs and positive scale")
    with localcontext(ARITHMETIC):
        numerator = threshold - mean if comparison == "lte" else mean - threshold
        return Decimal(str(_norm_cdf(float(numerator / sigma))))


def _train_id(fit: ForwardFit) -> str:
    """Bind the scored coefficients and noise scale as well as the input fixture."""
    model = json.dumps([fit.oos_betas, fit.oos_resid_std], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(model.encode("utf-8")).hexdigest()


def matching_receipt(fit: ForwardFit, receipt: dict[str, Any], threshold: Decimal) -> bool:
    """A replay reliability result applies only to its own model, split and event."""
    try:
        theta = Decimal(str(receipt["theta_ticks"]))
    except (KeyError, ArithmeticError, TypeError, ValueError):
        return False
    return (
        theta.is_finite() and theta == threshold
        and receipt.get("method_version") == RELIABILITY_METHOD
        and receipt.get("comparison") == "gt"
        and receipt.get("train_model_id") == _train_id(fit)
        and receipt.get("fit_id") == fit.fit_id and receipt.get("horizon_ms") == fit.horizon_ms
        and receipt.get("split_method") == fit.split_method
        and receipt.get("oos_cutoff_ts_ms") == fit.oos_cutoff_ts_ms
        and receipt.get("n") == fit.n_oos
        and type(receipt.get("n_equal")) is int and 0 <= receipt["n_equal"] <= fit.n_oos
    )


def score_holdout(
    fit: ForwardFit, rows: list[ForwardObservation] | None, *, threshold: Decimal,
    n_bins: int, min_observations: int, max_bin_error: Decimal, min_bin_observations: int,
) -> dict[str, Any]:
    """Score the verified holdout once using fixed-width bins, with p=1 in the last."""
    if not isinstance(threshold, Decimal) or not threshold.is_finite():
        raise ValueError("theta_ticks must be a finite Decimal")
    if type(n_bins) is not int or n_bins < 2:
        raise ValueError("n_bins must be >= 2")
    if max_bin_error < 0 or min_bin_observations < 1 or min_observations < 1:
        raise ValueError("invalid calibration gate configuration")
    receipt = {
        "method_version": RELIABILITY_METHOD, "comparison": "gt", "train_model_id": _train_id(fit),
        "fit_id": fit.fit_id, "horizon_ms": fit.horizon_ms, "theta_ticks": format(threshold, "f"),
        "split_method": fit.split_method, "oos_cutoff_ts_ms": fit.oos_cutoff_ts_ms,
        "n_bins": n_bins,
    }

    def refused(reason: str, message: str, n: int = 0) -> dict[str, Any]:
        return {**receipt, "n": n, "n_equal": None, "bins": [], "status": "insufficient",
                "calibrated": False, "reason": reason, "refusal": f"probability refused: {message}"}

    if rows is None:
        return refused("purged_oos_population_unverified", "the purged OOS population could not be verified")
    if not fit.oos_betas or fit.oos_resid_std is None:
        return refused("train_only_oos_predictions_unavailable", "OOS prediction population unavailable")
    if len(rows) < min_observations or n_bins > len(rows):
        return refused("insufficient_oos_probability_observations", "insufficient OOS calibration sample", len(rows))

    sizes = [0] * n_bins
    sums = [Decimal(0)] * n_bins
    hits = [0] * n_bins
    equal = 0
    with localcontext(ARITHMETIC):
        for pair in rows:
            mean, sigma = calibrated_scale(fit, pair.x)
            if mean is None or sigma is None:
                return refused("train_only_oos_predictions_unavailable", "OOS prediction population unavailable")
            p = gaussian_tail(mean, sigma, threshold, "gt")
            b = min(int(p * n_bins), n_bins - 1)
            actual = Decimal(pair.y_ticks[fit.horizon_ms])
            equal += int(actual == threshold)
            sizes[b] += 1
            sums[b] += p
            hits[b] += int(actual > threshold)
        return _report(receipt, sizes, sums, hits, equal, max_bin_error, min_bin_observations)


def _report(receipt: dict[str, Any], sizes: list[int], sums: list[Decimal],
            hits: list[int], equal: int, tolerance: Decimal, minimum: int) -> dict[str, Any]:
    bins = []
    max_error = Decimal(0)
    for b, n in enumerate(sizes):
        if not n:
            bins.append({"bin": b, "n": 0, "predicted": None, "realized": None, "absolute_error": None})
            continue
        predicted = sums[b] / n
        realized = Decimal(hits[b]) / n
        error = abs((sums[b] - hits[b]) / n)
        max_error = max(max_error, error)
        bins.append({"bin": b, "n": n, "predicted": format(predicted, "f"),
                     "realized": format(realized, "f"), "absolute_error": format(error, "f")})
    passed = min(sizes) >= minimum and max_error <= tolerance
    return {
        **receipt, "n": sum(sizes), "n_equal": equal, "bins": bins,
        "max_bin_error": format(max_error, "f"), "max_allowed_bin_error": format(tolerance, "f"),
        "status": "passed" if passed else "failed", "calibrated": passed,
        "reason": None if passed else "reliability_gate_failed",
        "refusal": None if passed else "probability refused: OOS calibration gate failed",
    }
