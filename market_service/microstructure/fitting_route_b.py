"""Route B — Depth-scaled OFI model (log-log depth scaling).

Statistical inference — first estimate the relationship between price impact
and depth, then scale the current impact coefficient by current depth:

    beta_i = c * AD_i^(-lambda)                 (block-level log-log fit)
    beta_hat(AD_t) = c_hat * AD_t^(-lambda_hat) (current-depth scenario)

This substrate answers: "How does the OFI-implied price impact change when we
condition on available depth?"  It is a depth-scaled impact scenario, not a
fully materialized combined structural model.

Route B depends on PriceImpactFit outputs from Route A but does NOT import
from fitting_route_a — it receives fits as function arguments.  This keeps
the dependency graph acyclic (both consume contracts).
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, localcontext

from .contracts import FIT_MODEL_VERSION, DepthScalingFit, PriceImpactFit, decimal_text
from .ofi import DEPTH_ESTIMATOR
from .fitting_common import ARITHMETIC, MIN_DEPTH_BLOCKS, _fit_id

DEPTH_SCALING_MODEL_VERSION = "ofi-depth-scaling-v2"


def _compatible(block: PriceImpactFit, symbol: str, venue: str) -> bool:
    """Only primary tick slopes from the same market can share a depth curve."""
    return (
        (block.symbol, block.venue) == (symbol, venue)
        and block.model_version == FIT_MODEL_VERSION and block.price_unit == "ticks"
        and type(block.interval_seconds) is int and block.interval_seconds > 0
        and block.tick_size.is_finite() and block.tick_size > 0
        and block.beta.is_finite() and (block.mean_ad is None or block.mean_ad.is_finite())
    )


def depth_slope(
    fit: DepthScalingFit, depth: Decimal | None, *, symbol: str, venue: str,
) -> Decimal | None:
    """Project only a compatible, estimable depth curve at a positive observed depth."""
    if (fit.model_version != DEPTH_SCALING_MODEL_VERSION or fit.depth_estimator != DEPTH_ESTIMATOR
            or (fit.symbol, fit.venue) != (symbol, venue)
            or fit.status not in ("provisional", "validated")
            or fit.c is None or not fit.c.is_finite() or fit.c <= 0
            or fit.lambda_ is None or not fit.lambda_.is_finite()
            or depth is None or not depth.is_finite() or depth <= 0):
        return None
    try:
        with localcontext(ARITHMETIC):
            beta = fit.c * (-fit.lambda_ * depth.ln()).exp()
    except ArithmeticError:
        return None
    return beta if beta.is_finite() and beta > 0 else None


def _log_log_fit(
    pairs: list[tuple[Decimal, Decimal]],
) -> tuple[Decimal, Decimal, Decimal | None, Decimal | None] | None:
    """Estimate c, lambda, HC0 slope error and R² on canonical (depth, beta) pairs."""
    with localcontext(ARITHMETIC):
        n = len(pairs)
        xs = [ad.ln() for ad, _ in pairs]
        if len(set(xs)) < 2:
            return None
        # Averaging rounded logs of a constant can introduce a fictitious
        # response variance. The identifiable constant fit has undefined R².
        first = pairs[0][1]
        if all(beta == first for _, beta in pairs):
            return first, Decimal(0), Decimal(0) if n > 2 else None, None
        ys = [beta.ln() for _, beta in pairs]
        if len(set(ys)) < 2:
            # Distinct slopes collapsed at working precision.
            return None
        x_bar = sum(xs, Decimal(0)) / Decimal(n)
        y_bar = sum(ys, Decimal(0)) / Decimal(n)
        sxx = sum(((x - x_bar) ** 2 for x in xs), Decimal(0))
        sxy = sum(((x - x_bar) * (y - y_bar) for x, y in zip(xs, ys)), Decimal(0))
        sst = sum(((y - y_bar) ** 2 for y in ys), Decimal(0))
        if sxx == 0:
            return None
        slope = sxy / sxx          # = −λ
        intercept = y_bar - slope * x_bar  # = ln(c)
        residuals = [y - intercept - slope * x for x, y in zip(xs, ys)]
        ssr = sum((e ** 2 for e in residuals), Decimal(0))
        r2 = (Decimal(1) - ssr / sst) if sst != 0 else None
        hc0_var = sum(((e ** 2) * ((x - x_bar) ** 2) for e, x in zip(residuals, xs)), Decimal(0))
        stderr_lambda = (hc0_var.sqrt() / sxx) if n > 2 else None
        return intercept.exp(), -slope, stderr_lambda, r2


def fit_depth_scaling(
    block_fits: list[PriceImpactFit],
    *,
    symbol: str,
    venue: str,
    min_blocks: int = MIN_DEPTH_BLOCKS,
) -> DepthScalingFit:
    """Log-log fit ln(β_i) = ln(c) − λ·ln(AD_i) across estimation blocks.

    A single 30-minute window produces ONE β — depth scaling is unidentified
    from one point. At least ``min_blocks`` distinct fits with positive β, positive
    AD, and at least two distinct AD values are required; otherwise the fit
    is returned with status ``insufficient`` and null coefficients. Repeated
    identities count once. Conflicts, mixed price grids, interval widths or
    instruments invalidate the fit even if enough other blocks remain.
    """
    by_id: dict[str, PriceImpactFit] = {}
    conflicts: set[str] = set()
    for block in block_fits:
        prior = by_id.setdefault(block.fit_id, block)
        if prior != block:
            conflicts.add(block.fit_id)

    # Keep evidence references in caller order, but use the same canonical
    # order for the digest and all finite-precision reductions.
    fit_ids = tuple(by_id)
    pairs: dict[str, tuple[Decimal, Decimal]] = {}
    incompatible: list[str] = []
    units: set[tuple[str, int]] = set()
    for key in sorted(by_id.keys() - conflicts):
        fit = by_id[key]
        if fit.sensitivity or fit.status not in ("validated", "provisional"):
            continue
        if not _compatible(fit, symbol.upper(), venue):
            incompatible.append(key)
            continue
        units.add((decimal_text(fit.tick_size), fit.interval_seconds))
        if fit.mean_ad is not None and fit.mean_ad > 0 and fit.beta > 0:
            pairs[key] = (Decimal(decimal_text(fit.mean_ad)), Decimal(decimal_text(fit.beta)))
    digest = hashlib.sha256(json.dumps({
        "fit_ids": sorted(fit_ids), "model_version": DEPTH_SCALING_MODEL_VERSION,
        "symbol": symbol.upper(), "venue": venue, "depth_estimator": DEPTH_ESTIMATOR,
        "min_blocks": min_blocks, "conflicting_fit_ids": sorted(conflicts),
        "incompatible_fit_ids": incompatible, "tick_and_interval_seconds": sorted(units),
        "depth_beta": [
            (key, decimal_text(ad), decimal_text(beta)) for key, (ad, beta) in pairs.items()
        ],
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    n = len(pairs)
    usable = not conflicts and not incompatible and len(units) == 1 and n >= min_blocks
    estimate = _log_log_fit(list(pairs.values())) if usable else None
    if estimate is None:
        c = lam = stderr_lambda = r2 = None
        status = "insufficient"
    else:
        c, lam, stderr_lambda, r2 = estimate
        status = "validated" if n >= 2 * min_blocks and r2 is not None else "provisional"
    return DepthScalingFit(
        fit_id=_fit_id("depth", digest), symbol=symbol.upper(), venue=venue,
        c=c, lambda_=lam, stderr_lambda=stderr_lambda, n_blocks=n, r2=r2,
        fit_ids=fit_ids, depth_estimator=DEPTH_ESTIMATOR,
        model_version=DEPTH_SCALING_MODEL_VERSION, status=status,
    )
