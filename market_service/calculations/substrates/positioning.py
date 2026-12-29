"""Positioning substrate — open-interest wall + contract composition math.

Owns the pure OI-derived primitives: seller-wall cluster search
(``find_walls``), OI-weighted long/short contract splits, windowed OI
inflow/outflow, and implied dollar-per-contract. The analysis module
re-exports the historical primitives from here.

Pure math; never touches Binance, Redis, or another substrate.
"""

from __future__ import annotations

import math

# Source bar period of futures open-interest history (RUNTIME_DATA_AUTHORITY).
_OI_BAR_MINUTES = 5


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _field(row: object, *keys: str) -> float | None:
    if isinstance(row, dict):
        for key in keys:
            if key in row:
                return _number(row[key])
    return None


def _history_count(row: object) -> float | None:
    return _field(row, "sumOpenInterest", "sum_open_interest", "openInterest", "open_interest")


def oi_counts(history: list[dict] | None) -> list[float]:
    """Observed counts for consumers of a single series, never for joining columns."""
    return [count for row in history or [] if (count := _history_count(row)) is not None]


def latest_long_share(series: list[dict] | None) -> float | None:
    """Read the last cohort bar without filling gaps from an older observation."""
    if not isinstance(series, list) or not series:
        return None
    share = _field(series[-1], "longAccount", "long_account")
    return share if share is not None and share <= 1 else None


def _source_bar(row: object) -> dict:
    timestamp = row.get("timestamp") if isinstance(row, dict) else None
    if isinstance(timestamp, str) and timestamp.isdecimal():
        try:
            timestamp = int(timestamp)
        except ValueError:
            timestamp = None
    if type(timestamp) is not int or timestamp < 0:
        timestamp = None
    return {
        "bucket": timestamp,
        "oi": _history_count(row),
        "oi_value": _field(row, "sumOpenInterestValue", "sum_open_interest_value"),
    }


def _trailing_counts(bars: list[dict]) -> list[float]:
    """Only the contiguous suffix ending at the latest source bar proves a duration."""
    counts = []
    newer = None
    for bar in reversed(bars):
        timestamp = bar["bucket"]
        if timestamp is None or bar["oi"] is None:
            break
        if newer is not None and newer - timestamp != _OI_BAR_MINUTES * 60_000:
            break
        counts.append(bar["oi"])
        newer = timestamp
    return counts[::-1]


def oi_metrics(
    open_interest: dict | None, oi_history: list[dict] | None,
    top_ls: list[dict] | None, global_ls: list[dict] | None,
) -> dict:
    """Reduce one frozen current observation and a bounded, oldest-first cache window.

    Keep source timestamps in milliseconds and keep incomplete bars in place.
    The available count measures actual OI observations independently of
    notional availability. Only consecutive counts feed elapsed-time changes.
    """
    current = _field(open_interest, "open_interest")
    bars = [_source_bar(row) for row in oi_history] if isinstance(oi_history, list) else []
    weighted = (
        oi_weighted_contracts(current, latest_long_share(top_ls), latest_long_share(global_ls))
        if current is not None
        else {"oi": None, "top_long_contracts": None, "global_long_contracts": None}
    )
    return {
        "weighted_contracts": weighted,
        "inflow_outflow": oi_inflow_outflow(_trailing_counts(bars)),
        "implied_value": oi_implied_value(bars),
        "raw_open_interest": current,
        "bars_available": sum(bar["oi"] is not None for bar in bars),
    }


def find_walls(asks: list[list[float]], price: float, lo_dist: float, hi_dist: float,
               window: float = 0.05, top_n: int = 5) -> list[dict]:
    """Densest rolling ask-cluster centres within ``[price+lo_dist, price+hi_dist]``.

    A seller wall is a concentrated ask cluster above price. Returns the top-N
    clusters as ``{"price", "qty"}`` sorted by cluster quantity descending.

    Legacy source: oi_analysis.find_walls.
    """
    lo, hi = price + lo_dist, price + hi_dist
    seen: set[float] = set()
    clusters: list[dict] = []
    for p, _ in asks:
        p = float(p)
        if not (lo <= p <= hi):
            continue
        c = round(p, 4)
        if c in seen:
            continue
        seen.add(c)
        qty = sum(q for ap, q in asks if p - window / 2 <= float(ap) <= p + window / 2)
        clusters.append({"price": p, "qty": qty})
    clusters.sort(key=lambda c: c["qty"], reverse=True)
    return clusters[:top_n]


def oi_implied_value(rows: list[dict], last_n: int = 8) -> dict:
    """Implied dollar-per-contract from OI notional / OI contracts.

    Returns the series plus the percentage change between its actual
    endpoints. A missing endpoint or zero baseline withholds the change.
    """
    bars = rows[-last_n:] if rows else []
    implied = []
    for r in bars:
        oi = _number(r.get("oi"))
        oi_val = _number(r.get("oi_value"))
        per = (oi_val / oi) if oi and oi_val is not None else None
        implied.append({"bucket": r.get("bucket"), "oi": oi,
                        "oi_value": oi_val, "implied_per_contract": per})
    change = None
    if len(implied) >= 2:
        first = implied[0]["implied_per_contract"]
        last = implied[-1]["implied_per_contract"]
        if first and last is not None:
            change = (last - first) / first * 100
    return {"bars": implied, "implied_per_contract_change_pct": change}


def oi_weighted_contracts(oi: float, top_long_pct: float | None, global_long_pct: float | None) -> dict:
    """Approximate long/short CONTRACT counts = OI * long% per cohort.

    Composition signal: how the open interest splits between top traders and
    the global crowd. Legacy source: oi_analysis_run's OI-weighted positioning.
    """
    out: dict = {"oi": oi}
    if top_long_pct is not None:
        out["top_long_contracts"] = oi * top_long_pct
        out["top_short_contracts"] = oi * (1 - top_long_pct)
    if global_long_pct is not None:
        out["global_long_contracts"] = oi * global_long_pct
        out["global_short_contracts"] = oi * (1 - global_long_pct)
    return out


def oi_inflow_outflow(oi_series: list[float], windows_bars: tuple[int, ...] = (12, 24, 48, 72, 144)) -> dict:
    """Windowed OI change (bars of 5min) — inflow (+) / outflow (-) per horizon."""
    out: dict = {}
    for n in windows_bars:
        if len(oi_series) >= n + 1:
            first, last = oi_series[-n - 1], oi_series[-1]
            change = last - first
            out[f"{n * _OI_BAR_MINUTES // 60}h"] = {
                "change": change,
                "change_pct": (change / first * 100) if first else None,
            }
    return out


def oi_long_short_decomposition(
    current: dict | None,
    prior: dict | None,
) -> dict | None:
    """Decompose the open-interest change between two weighted splits.

    ``current``/``prior`` are ``oi_weighted_contracts`` outputs
    (``oi``/``top_long_contracts``/``top_short_contracts``). The result splits
    the long-contract delta into an OI level effect at the current long share
    and a share effect at the prior OI level.

    Pure and deterministic. Returns ``None`` when either side is missing or
    carries no usable numbers — never a fabricated decomposition.
    """
    if not isinstance(current, dict) or not isinstance(prior, dict):
        return None

    cur_oi, pri_oi = _number(current.get("oi")), _number(prior.get("oi"))
    cur_long, pri_long = _field(current, "top_long_contracts"), _field(prior, "top_long_contracts")
    cur_short, pri_short = _field(current, "top_short_contracts"), _field(prior, "top_short_contracts")
    if None in (cur_oi, pri_oi, cur_long, pri_long, cur_short, pri_short):
        return None

    d_oi = cur_oi - pri_oi
    d_long = cur_long - pri_long
    d_short = cur_short - pri_short
    share = (cur_long / cur_oi) if cur_oi else None
    level_effect = d_oi * share if share is not None else None
    ratio_effect = (d_long - level_effect) if level_effect is not None else None

    if d_long < 0 and d_short > 0:
        label = "LONGS CLOSING, SHORTS ADDING"
    elif d_long < 0 and d_short <= 0:
        label = "LONGS CLOSING"
    elif d_long >= 0 and d_short < 0:
        label = "SHORTS CLOSING"
    else:
        label = "BOTH SIDES ADDING"

    return {
        "d_oi": d_oi,
        "d_long": d_long,
        "d_short": d_short,
        "long_share": share,
        "level_effect": level_effect,
        "ratio_effect": ratio_effect,
        "label": label,
    }
