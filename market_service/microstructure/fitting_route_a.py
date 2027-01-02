r"""Route A — Direct OFI model (single-factor OLS baseline).

Statistical inference: Y_t(h) = alpha + beta * OFI_t + epsilon_t

This substrate answers: "Given the current OFI, what price displacement does
the direct OFI relationship imply?"

Output: \(\hat\mu_A=\hat\alpha+\hat\beta OFI_t\) along with its uncertainty,
sample size, estimation window, and validation status.

This is your direct microstructure baseline.  It lives independently of the
depth-scaling (Route B) and the full multivariate model (Route C).
"""

from __future__ import annotations

from decimal import Context, Decimal, localcontext
from typing import Any

from .contracts import (
    FIT_MODEL_VERSION,
    OFIInterval,
    OrderBookEvent,
    PriceImpactFit,
    PriceImpactObservation,
    decimal_text,
)
from .ofi import DEPTH_ESTIMATOR
from .fitting_common import ARITHMETIC, MIN_OBSERVATIONS, input_hash, _fit_id

SENSITIVITY_MODEL_VERSION = "ofi-queue-sensitivity-v2"
# Preserve Route A's original default precision for the stored block mean.
_BLOCK_DEPTH_CONTEXT = Context(prec=28)


def check_price_fit(fit: PriceImpactFit, tick_size: Decimal, interval_seconds: int | None = None) -> None:
    """A primary tick regression cannot be substituted with a sensitivity or other grid."""
    if not isinstance(tick_size, Decimal) or not tick_size.is_finite() or tick_size <= 0:
        raise ValueError("tick_size must be positive and finite")
    if (fit.model_version != FIT_MODEL_VERSION or fit.sensitivity or fit.price_unit != "ticks"
            or not fit.tick_size.is_finite() or fit.tick_size != tick_size
            or (interval_seconds is not None and fit.interval_seconds != interval_seconds)
            or not fit.alpha.is_finite() or not fit.beta.is_finite()
            or (fit.stderr_beta is not None and (not fit.stderr_beta.is_finite() or fit.stderr_beta < 0))):
        raise ValueError("incompatible_price_fit: method, units or coefficients")


def _queue_flows(intervals: list[OFIInterval], events: list[OrderBookEvent]) -> dict[int, Decimal]:
    """Reconcile scored buckets before interpreting an empty queue subset as zero."""
    width = intervals[0].end_ts_ms - intervals[0].start_ts_ms if intervals else 0
    if width <= 0:
        raise ValueError("cannot derive interval length for sensitivity OFI")
    scored = {i.start_ts_ms: i for i in intervals
              if i.quality == "exact_feed" and i.mid_start is not None and i.mid_end is not None}
    buckets: dict[int, list[OrderBookEvent]] = {start: [] for start in scored}
    for event in events:
        start = event.current.exchange_ts_ms // width * width
        if start in scored:
            buckets[start].append(event)
    flows: dict[int, Decimal] = {}
    with localcontext(ARITHMETIC):
        for start, rows in buckets.items():
            interval = scored[start]
            market = interval.symbol, interval.venue
            if not rows or len(rows) != interval.event_count:
                raise ValueError("incomplete sensitivity event coverage")
            rows.sort(key=lambda event: event.current.exchange_ts_ms)
            ids = [row.current.update_id for row in rows]
            if (ids[0] != interval.first_update_id or ids[-1] != interval.last_update_id
                    or any(a >= b for a, b in zip(ids, ids[1:]))
                    or any(row.source_quality != "exact_feed" or not row.contribution.is_finite()
                           or (row.current.symbol, row.current.venue) != market
                           or (row.previous.symbol, row.previous.venue) != market for row in rows)
                    or sum((row.contribution for row in rows), Decimal(0)) != interval.ofi):
                raise ValueError("sensitivity events disagree with the scored interval")
            flows[start] = sum((row.contribution for row in rows if not row.price_changed), Decimal(0))
    return flows


def build_observations(
    intervals: list[OFIInterval], *, tick_size: Decimal, sensitivity: bool = False,
    events: list[OrderBookEvent] | None = None,
) -> tuple[list[PriceImpactObservation], int]:
    """Join intervals to same-window mid-price changes (ΔP_k in ticks).

    Excludes intervals that cannot form an observation: quality other than
    ``exact_feed`` or missing boundary mids. Returns the observations plus
    the excluded count.

    ``sensitivity=True`` recomputes OFI per interval using ONLY queue events
    (price-changing events dropped, paper tautology caveat). It requires the
    raw ``events`` so contributions can be re-summed; ΔP_k keeps the full
    price change because the interval mid boundaries are unchanged.
    """
    if not isinstance(tick_size, Decimal) or not tick_size.is_finite() or tick_size <= 0:
        raise ValueError("tick_size must be positive")

    sens_ofi: dict[int, Decimal] | None = None
    if sensitivity:
        if events is None:
            raise ValueError("sensitivity observations require the raw events")
        sens_ofi = _queue_flows(intervals, events)

    observations: list[PriceImpactObservation] = []
    excluded = 0
    for interval in intervals:
        if interval.quality != "exact_feed" or interval.mid_start is None or interval.mid_end is None:
            excluded += 1
            continue
        ofi = interval.ofi if sens_ofi is None else sens_ofi[interval.start_ts_ms]
        with localcontext(ARITHMETIC):
            delta_quote = interval.mid_end - interval.mid_start
            delta_ticks = delta_quote / tick_size
        observations.append(PriceImpactObservation(
            interval_start_ts_ms=interval.start_ts_ms,
            interval_end_ts_ms=interval.end_ts_ms,
            ofi=ofi,
            delta_ticks=delta_ticks,
            delta_quote=delta_quote,
            mid_start=interval.mid_start,
            mid_end=interval.mid_end,
            average_depth=interval.average_depth,
            quality=interval.quality,
        ))
    return observations, excluded


def sensitivity_config(observations: list[PriceImpactObservation]) -> dict[str, Any]:
    """Bind the scored queue flows in closed-interval order for both immutable IDs."""
    return {
        "sensitivity_model_version": SENSITIVITY_MODEL_VERSION,
        "queue_ofi": [decimal_text(row.ofi) for row in observations],
    }


def fit_price_impact(
    intervals: list[OFIInterval],
    *,
    symbol: str,
    venue: str,
    tick_size: Decimal,
    interval_seconds: int,
    min_observations: int = MIN_OBSERVATIONS,
    sensitivity: bool = False,
    events: list[OrderBookEvent] | None = None,
) -> tuple[PriceImpactFit, list[PriceImpactObservation]]:
    """OLS of ΔP_k = α + β·OFI_k over one estimation block (Decimal, HC0 SE).

    Returns the fit plus the observations it consumed. The fit's ``status``
    is the trichotomy gate:

    - ``insufficient`` — fewer than ``min_observations`` usable intervals or
      zero OFI variance. Numeric fields are computed when possible but MUST
      NOT be interpreted.
    - ``provisional`` — fitted, but diagnostics are incomplete (n below
      twice the minimum, or heteroskedasticity detected). Never a signal.
    - ``validated`` — all gates pass.
    """
    if not intervals:
        raise ValueError("fit_price_impact requires at least one interval")
    first, last = intervals[0], intervals[-1]
    if any((i.symbol, i.venue) != (symbol.upper(), venue) for i in intervals):
        raise ValueError("intervals belong to a different instrument")
    if any(i.depth_estimator not in ("", DEPTH_ESTIMATOR) for i in intervals):
        raise ValueError(f"interval depth_estimator differs from frozen {DEPTH_ESTIMATOR}")
    if type(interval_seconds) is not int or interval_seconds <= 0:
        raise ValueError("interval_seconds must be a positive integer")
    width = interval_seconds * 1_000
    if (any(i.end_ts_ms - i.start_ts_ms != width or i.start_ts_ms % width for i in intervals)
            or any(a.end_ts_ms > b.start_ts_ms for a, b in zip(intervals, intervals[1:]))):
        raise ValueError("expected ordered non-overlapping intervals on the declared time grid")

    observations, excluded = build_observations(
        intervals, tick_size=tick_size, sensitivity=sensitivity, events=events,
    )
    config: dict[str, Any] = {
        "symbol": symbol.upper(), "venue": venue, "tick_size": str(tick_size),
        "interval_seconds": interval_seconds, "sensitivity": sensitivity,
        "min_observations": min_observations,
    }
    if sensitivity:
        # Equal full-interval OFI can hide different queue-only flows. Bind
        # exactly the consumed regressors in the interval order already hashed.
        config.update(sensitivity_config(observations))
    digest = input_hash(intervals, config)

    def _make(alpha: Decimal, beta: Decimal, stderr: Decimal | None, r2: Decimal | None,
              resid_std: Decimal | None, hetero: bool, mean_ad: Decimal | None,
              status: str, n_obs: int) -> PriceImpactFit:
        return PriceImpactFit(
            fit_id=_fit_id("sens" if sensitivity else "beta", digest),
            symbol=symbol.upper(), venue=venue,
            window_start_ms=first.start_ts_ms, window_end_ms=last.end_ts_ms,
            interval_seconds=interval_seconds,
            alpha=alpha, beta=beta, stderr_beta=stderr, robust_se_method="HC0",
            n_observations=n_obs, excluded_observations=excluded,
            r2=r2, residual_std=resid_std, heteroskedasticity_flag=hetero,
            mean_ad=mean_ad, price_unit="ticks", tick_size=tick_size,
            input_hash=digest,
            model_version=SENSITIVITY_MODEL_VERSION if sensitivity else FIT_MODEL_VERSION,
            sensitivity=sensitivity, status=status,
        )

    n = len(observations)
    depths = [o.average_depth for o in observations if o.average_depth is not None]
    with localcontext(_BLOCK_DEPTH_CONTEXT):
        mean_ad = sum(depths, Decimal(0)) / Decimal(len(depths)) if depths else None

    with localcontext(ARITHMETIC):
        if n < 2:
            return _make(Decimal(0), Decimal(0), None, None, None, False,
                         mean_ad, "insufficient", n), observations

        xs = [o.ofi for o in observations]
        ys = [o.delta_ticks for o in observations]
        x_bar = sum(xs, Decimal(0)) / Decimal(n)
        y_bar = sum(ys, Decimal(0)) / Decimal(n)
        sxx = sum(((x - x_bar) ** 2 for x in xs), Decimal(0))
        sxy = sum(((x - x_bar) * (y - y_bar) for x, y in zip(xs, ys)), Decimal(0))
        sst = sum(((y - y_bar) ** 2 for y in ys), Decimal(0))

        if sxx == 0:
            return _make(y_bar, Decimal(0), None, None, None, False,
                         mean_ad, "insufficient", n), observations

        beta = sxy / sxx
        alpha = y_bar - beta * x_bar
        residuals = [y - alpha - beta * x for x, y in zip(xs, ys)]
        ssr = sum((e ** 2 for e in residuals), Decimal(0))
        r2 = (Decimal(1) - ssr / sst) if sst != 0 else None
        resid_std = (ssr / Decimal(n - 2)).sqrt() if n > 2 else None
        # White/HC0 variance of the slope for a single-regressor OLS.
        hc0_var = sum(((e ** 2) * ((x - x_bar) ** 2) for e, x in zip(residuals, xs)), Decimal(0))
        stderr_beta = (hc0_var.sqrt() / sxx) if sxx > 0 else None

        # Breusch-Pagan-style proxy: split residuals by |OFI| median and
        # compare squared-residual means. A crude but deterministic flag.
        ordered = sorted(zip(((x - x_bar).copy_abs() for x in xs), residuals))
        half = n // 2
        low_sq = sum((r ** 2 for _, r in ordered[:half]), Decimal(0)) / Decimal(max(half, 1))
        high_sq = sum((r ** 2 for _, r in ordered[half:]), Decimal(0)) / Decimal(max(n - half, 1))
        hetero = (high_sq > low_sq * 2) or (low_sq > high_sq * 2)

        if n < min_observations:
            status = "insufficient"
        elif n < 2 * min_observations or hetero or r2 is None:
            status = "provisional"
        else:
            status = "validated"

        return _make(alpha, beta, stderr_beta, r2, resid_std, hetero,
                     mean_ad, status, n), observations
