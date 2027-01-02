"""Tiers substrate — USD-notional tier buckets + institutional balance.

TierConfig carries the USD-notional bucket thresholds (mega/large/medium/small)
so tier classification is price-aware: 200 SOL at $150 is ``small`` while 200
BTC at $65k is ``mega``. Owns the tier-bucket engine, the institutional
bid-vs-ask balance, and mega-tier concentration at the keystone.

The legacy raw-qty ladder (``_BID_TIER_THRESHOLDS``) and its
``compute_bid_tiers`` wrapper remain as DEPRECATED fallbacks for backward
compatibility; new code MUST use ``TierConfig`` via
``compute_bid_tiers_usd``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from market_service.microstructure.fitting_common import ARITHMETIC

BIAS_THRESHOLD = 1.2

# Tier thresholds lifted from legacy institutional_buyers.py:100-108.
# Mega: institutional-sized; Large: notable size; Medium: standard; Small: thin.
#
# Phase 1.2: these are kept as a DEPRECATED raw-qty fallback for the
# legacy function ``compute_bid_tiers``. New code MUST use
# ``TierConfig`` (USD-notional buckets) via ``compute_bid_tiers_usd``
# so thresholds are price-aware: 200 SOL ≈ $30k vs 200 BTC ≈ $13M are
# not equivalent.
_BID_TIER_THRESHOLDS: tuple[tuple[str, float, float | None], ...] = (
    ("mega",   5000.0, None),      # qty >= 5000
    ("large",  1000.0, 5000.0),    # 1000 <= qty < 5000
    ("medium", 200.0, 1000.0),     # 200 <= qty < 1000
    ("small",  None,  200.0),      # qty < 200
)


@dataclass(frozen=True)
class TierConfig:
    """USD-notional bucket thresholds for bid / ask tier classification.

    Defaults are tuned for the deep-mid-cap crypto order book (SOL, ETH,
    majors at retail venues): a $250k notional mega bid is roughly an
    institutional print; $50k large; $10k medium; anything below is
    thin. Callers can override per-instrument.

    The thresholds are USD-denominated so they generalize across price
    regimes — 200 BTC at $65k is $13M (mega) while 200 SOL at $150 is
    $30k (small). The legacy raw-qty tiers (``_BID_TIER_THRESHOLDS``)
    conflated these into a single ladder and were hardcoded for one SOL
    session; they remain only for backwards compatibility in the
    ``compute_bid_tiers`` wrapper.
    """

    mega_usd: float = 250_000.0
    large_usd: float = 50_000.0
    medium_usd: float = 10_000.0
    # Tier ordering is fixed: mega > large > medium > small. Anything
    # below medium_usd falls into ``small`` by exclusion.

    def thresholds(self) -> tuple[tuple[str, float, float | None], ...]:
        """Materialize the (name, lo_usd, hi_usd) ladder used by the engine.

        ``lo`` is inclusive; ``hi`` is exclusive (None for the top tier).
        Returns the same shape as ``_BID_TIER_THRESHOLDS`` so the engine
        is identical between the legacy and USD-aware paths.
        """
        return (
            ("mega",   self.mega_usd, None),
            ("large",  self.large_usd, self.mega_usd),
            ("medium", self.medium_usd, self.large_usd),
            ("small",  None, self.medium_usd),
        )

    def to_dict(self) -> dict[str, float]:
        return {
            "mega_usd": self.mega_usd,
            "large_usd": self.large_usd,
            "medium_usd": self.medium_usd,
        }


def _levels(rows) -> list[tuple[Decimal, Decimal]]:
    """Read positive, finite levels without rounding the price or quantity."""
    levels = []
    for row in rows or ():
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        try:
            price, qty = Decimal(str(row[0])), Decimal(str(row[1]))
        except InvalidOperation:
            continue
        if price.is_finite() and qty.is_finite() and price > 0 and qty > 0:
            levels.append((price, qty))
    return levels


def _bid_tiers_impl(
    bids: list[list[float]] | list[tuple[float, float]],
    thresholds: tuple[tuple[str, float, float | None], ...],
) -> dict[str, Any]:
    """Apply inclusive lower and exclusive upper USD limits before float conversion."""
    zero = Decimal(0)
    bands = [(name, Decimal(str(lo)) if lo is not None else None,
              Decimal(str(hi)) if hi is not None else None) for name, lo, hi in thresholds]
    total_qty = total_notional = zero
    tier_qty = {name: zero for name, _, _ in bands}
    tier_count = {name: 0 for name, _, _ in bands}
    tier_notional = {name: zero for name, _, _ in bands}
    with localcontext(ARITHMETIC):
        for price, qty in _levels(bids):
            notional = price * qty
            total_qty += qty
            total_notional += notional
            for name, lo, hi in bands:
                if (lo is None or notional >= lo) and (hi is None or notional < hi):
                    tier_qty[name] += qty
                    tier_count[name] += 1
                    tier_notional[name] += notional
                    break
        out: dict[str, Any] = {"total_qty": float(total_qty), "total_notional": float(total_notional)}
        for name, _, _ in bands:
            out[name] = {
                "count": tier_count[name], "qty": float(tier_qty[name]),
                "notional": float(tier_notional[name]),
                "pct": float(100 * tier_qty[name] / total_qty) if total_qty else 0.0,
            }
    return out


def compute_bid_tiers_usd(
    bids: list[list[float]] | list[tuple[float, float]],
    tier_config: TierConfig | None = None,
) -> dict[str, Any]:
    """Bucket bids into mega/large/medium/small tiers by USD notional.

    Returns per-tier ``{count, qty, notional, pct}`` plus ``total_qty``
    and ``total_notional``. ``pct`` is the tier's qty share of total
    bid qty, in %.

    This is the price-aware replacement for ``compute_bid_tiers``: the
    legacy function used raw qty thresholds that were correct for one
    SOL session and wrong for everything else. ``tier_config`` carries
    the USD thresholds; default ``TierConfig()`` matches the
    ``institutional_buyers`` legacy for SOL-scale venues.
    """
    cfg = tier_config or TierConfig()
    out = _bid_tiers_impl(bids, cfg.thresholds())
    out["tier_config"] = cfg.to_dict()
    return out


def compute_bid_tiers(bids: list[list[float]] | list[tuple[float, float]]) -> dict[str, Any]:
    """Bucket bids into mega/large/medium/small tiers.

    Returns per-tier ``{count, qty, notional, pct}`` plus ``total_qty``.
    ``pct`` is the tier's qty share of total bid qty, in %.

    Legacy source: institutional_buyers.py:100-108 (the size-tier discriminator).
    A bid row that does not parse falls into the small tier (defensive default).

    DEPRECATED: raw-qty thresholds are price-blind. Use
    ``compute_bid_tiers_usd`` with a ``TierConfig`` for new callers.
    """
    total_qty = 0.0
    tier_qty: dict[str, float] = {name: 0.0 for name, _, _ in _BID_TIER_THRESHOLDS}
    tier_count: dict[str, int] = {name: 0 for name, _, _ in _BID_TIER_THRESHOLDS}
    tier_notional: dict[str, float] = {name: 0.0 for name, _, _ in _BID_TIER_THRESHOLDS}

    for row in bids:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        try:
            p, q = float(row[0]), float(row[1])
        except (TypeError, ValueError):
            continue
        if q <= 0:
            continue
        total_qty += q
        for name, lo, hi in _BID_TIER_THRESHOLDS:
            in_lo = (lo is None) or (q >= lo)
            in_hi = (hi is None) or (q < hi)
            if in_lo and in_hi:
                tier_qty[name] += q
                tier_count[name] += 1
                tier_notional[name] += p * q
                break

    out: dict[str, Any] = {"total_qty": total_qty}
    for name, _, _ in _BID_TIER_THRESHOLDS:
        out[name] = {
            "count": tier_count[name],
            "qty": tier_qty[name],
            "notional": tier_notional[name],
            "pct": (tier_qty[name] / total_qty * 100.0) if total_qty > 0 else 0.0,
        }
    return out


def _mega_limit(config: TierConfig | None, legacy: float | None) -> tuple[float | None, Decimal]:
    """Resolve the USD or legacy quantity cutoff identically for both views."""
    usd = config.mega_usd if config is not None else None
    cutoff = usd if usd is not None else legacy if legacy is not None else _BID_TIER_THRESHOLDS[0][1]
    limit = Decimal(str(cutoff))
    if not limit.is_finite() or limit < 0:
        raise ValueError("mega threshold must be finite and non-negative")
    return usd, limit


def bid_tier_balance(
    bids: list[list[float]] | list[tuple[float, float]],
    asks: list[list[float]] | list[tuple[float, float]],
    mega_threshold: float | None = None,
    bias_threshold: float = BIAS_THRESHOLD,
    tier_config: TierConfig | None = None,
) -> dict[str, Any]:
    """Compare mega-tier bid qty vs mega-tier ask qty.

    Returns ``{mega_bids, mega_asks, delta, ratio, verdict, total_bids, total_asks}``.
    ``verdict`` is INSTITUTIONAL-BID-HEAVY / -ASK-HEAVY / BALANCED based on a
    strict 20% bias threshold (configurable via ``bias_threshold``). A single
    nonempty mega side dominates. Two empty mega sides have no ratio.

    Mega-tier classification is by USD notional when ``tier_config`` is
    provided (price-aware: a 5 BTC bid at $65k is mega, a 5 SOL bid at
    $150 is small). When omitted, ``mega_threshold`` defaults to the
    legacy raw-qty value of 5000 for backwards compatibility; new
    callers should pass a ``TierConfig``.

    Output field units: on the USD path BOTH ``mega_threshold`` and
    ``mega_threshold_usd`` carry the USD threshold (the legacy raw-qty
    interpretation does NOT apply — ``q >= mega_threshold`` would be a
    unit error). The mirror exists so readers of the legacy field never
    see NULL and coerce it to 0 (which would classify every level as
    MEGA). Classification itself stays USD-notional; the legacy raw-qty
    threshold only applies on the no-tier_config path.

    Legacy source: institutional_buyers.py:167-171 (institutional bid vs ask balance).
    """
    bids_p, asks_p = _levels(bids), _levels(asks)
    usd, limit = _mega_limit(tier_config, mega_threshold)
    bias = Decimal(str(bias_threshold))
    if not bias.is_finite() or bias <= 0:
        raise ValueError("bias threshold must be finite and positive")

    def _mega(levels: list[tuple[Decimal, Decimal]]) -> Decimal:
        return sum((q for p, q in levels if (p * q if usd is not None else q) >= limit), Decimal(0))

    with localcontext(ARITHMETIC):
        buy, sell = _mega(bids_p), _mega(asks_p)
        ratio = float(buy / sell) if sell else (float("inf") if buy else None)
        if buy > bias * sell:
            verdict = "INSTITUTIONAL-BID-HEAVY"
        elif sell > bias * buy:
            verdict = "INSTITUTIONAL-ASK-HEAVY"
        else:
            verdict = "BALANCED"
        return {
            "mega_threshold": float(limit), "mega_threshold_usd": usd,
            "mega_bids": float(buy), "mega_asks": float(sell), "delta": float(buy - sell),
            "ratio": ratio, "verdict": verdict,
            "total_bids": float(sum(q for _, q in bids_p)),
            "total_asks": float(sum(q for _, q in asks_p)),
            "one_sided_threshold": float("inf") if usd is not None else float(limit),
        }


def mega_at_keystone(
    bids: list[list[float]] | list[tuple[float, float]],
    keystone_price: float,
    threshold: float | None = None,
    tol: float = 0.10,
    tier_config: TierConfig | None = None,
) -> dict[str, Any]:
    """Mega-tier bid qty within ``±tol`` of the keystone price.

    Returns ``{keystone_price, threshold, threshold_usd, tol, count, qty, notional, levels}``.
    A bid is included when both (a) it sits within ``keystone_price ± tol`` and
    (b) its classification meets the mega threshold. With ``tier_config``
    the classification is USD-notional-based (price-aware); without it
    the legacy raw-qty threshold of 5000 is used for backwards
    compatibility. The level list preserves price + qty so briefings
    can show the institutional bid stack around the keystone.

    Legacy source: institutional_buyers.py:129 (mega bids at the 75.00 zone).
    """
    if tol < 0:
        raise ValueError("tol must be non-negative")
    usd, limit = _mega_limit(tier_config, threshold)
    center, width = Decimal(str(keystone_price)), Decimal(str(tol))
    with localcontext(ARITHMETIC):
        parsed = [(p, q) for p, q in _levels(bids) if abs(p - center) <= width
                  and (p * q if usd is not None else q) >= limit]
        parsed.sort(key=lambda x: x[0])
        return {
            "keystone_price": keystone_price, "threshold": threshold,
            "threshold_usd": usd, "tol": tol, "count": len(parsed),
            "qty": float(sum(q for _, q in parsed)),
            "notional": float(sum(p * q for p, q in parsed)),
            "levels": [{"price": float(p), "qty": float(q)} for p, q in parsed],
        }
