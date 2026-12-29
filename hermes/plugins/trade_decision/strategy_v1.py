"""hard-trade-v1 — the single owner of strategy parameters and vocabulary maps.

Pure stdlib module: no I/O, no Hermes imports, no runtime imports, no clock.
Every numeric threshold, distance, cap, expiry and band lives here. The
narrative contract lives in docs/TRADE_DECISION_SPEC.md and links here rather
than duplicating numbers. A future parameter change lands as strategy_v2.py
selected by the strategy-version constant, never by editing v1 in place.
"""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

STRATEGY_VERSION = "hard-trade-v1"
# Tick policy is plugin-owned: the published anchors grid is an adapter
# heuristic, not the frozen exchange tick table (documented limitation).
TICK_POLICY_VERSION = "anchors-grid-v1"

HORIZON_MS = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
# An armed/approved setup expires after this much read time per horizon.
EXPIRY_MS = {"15m": 300_000, "1h": 1_200_000, "4h": 3_600_000}

FRESHNESS_BUDGET_MS: dict[str, int] = {
    "micro.status": 120_000,
    "substrate.tape": 180_000,
    "substrate.density": 180_000,
    "substrate.anchors": 180_000,
    "substrate.absorption": 300_000,
    "substrate.ofi_windows": 180_000,
    "substrate.signals": 180_000,
    "substrate.oi": 300_000,
    "substrate.technicals": 300_000,
    "substrate.volume_profile": 300_000,
    "analysis.regime": 600_000,
    "analysis.stage": 600_000,
    "analysis.demand": 600_000,
    "analysis.liquidation": 600_000,
    "analysis.floor_ledger": 600_000,
    "analysis.wall_migration": 600_000,
    "capture_segments": 300_000,
}
MAX_CAPTURE_WATERMARK_AGE_MS = 300_000
CLOCK_SKEW_MS = 5_000
REENTRY_COOLDOWN_MS = 1_800_000

# Risk / liquidity limits (initial calibration defaults for shadow review).
MIN_REWARD_TO_RISK = Decimal("1.5")
MAX_SPREAD_BPS = 10.0
MIN_BOOK_SIDE_NOTIONAL_USD = 50_000.0
MIN_BOOK_LEVELS = 5

# Score caps and decision bands.
SCORE_CAPS = {
    "regime": 25,
    "location": 25,
    "flow": 25,
    "trigger": 15,
    "risk": 10,
}
SCORE_BAND_A = 85
SCORE_BAND_B = 75
MIN_TRADE_SCORE = SCORE_BAND_B

# Geometry / location distances in ATR units.
VALUE_MID_BAND_ATR = 0.25
LOCATION_BAND_ATR = 0.25
PULLBACK_MAX_ATR = 1.5
CHASE_MAX_ATR = 1.0
BREAKOUT_ARM_ATR = 0.50
BREAKOUT_ACCEPT_ATR = 0.15
BREAKOUT_COMPRESSION_MAX_ATR = 3.0
FADE_EXTENSION_MIN_ATR = 0.50
INVALIDATION_BUFFER_ATR = 0.25

# Flow / funding thresholds owned by the decision policy (not re-defined from
# calculation modules; these are scoring/veto inputs only).
FLOW_BUY_SHARE_STRONG = 0.55
FLOW_BUY_SHARE_WEAK = 0.45
FUNDING_EXTREME_ABS = 0.0005

REGIME_VERDICT_MAP: dict[str, str] = {
    "TREND-UP (long build confirmed)": "TREND_UP",
    "TREND-DOWN (short build confirmed)": "TREND_DOWN",
    "TRAP-LONG (smart money fading retail longs)": "NO_TRADE",
    "TRAP-SHORT (smart money fading retail shorts)": "NO_TRADE",
    "LONG-SQUEEZE RISK (crowded + sellers winning)": "NO_TRADE",
    "SHORT-SQUEEZE RISK (crowded + buyers winning)": "NO_TRADE",
    "ABSORPTION / SQUEEZE": "TRANSITION",
    "CHOP / RANGE": "RANGE",
    "WEAK-UP": "TRANSITION",
    "WEAK-DOWN": "TRANSITION",
    "MIXED": "TRANSITION",
}

STAGE_VERDICT_MAP: dict[str, str] = {
    "DISTRIBUTION (late stage — high conviction)": "DISTRIBUTION",
    "DISTRIBUTION (early/mid stage)": "DISTRIBUTION",
    "MARKUP": "MARKUP",
    "MARKDOWN": "MARKDOWN",
    "ACCUMULATION": "ACCUMULATION",
    "TRANSITION / UNCLEAR": "TRANSITION",
}

DEMAND_VERDICT_MAP: dict[str, str] = {
    "SPOT-ACCUMULATION-vs-FUT-DISTRIBUTION (real bid, but retail crowded long — squeeze risk both ways)": "SPOT_ACCUMULATION",
    "SPOT-ACCUMULATION-vs-FUT-DISTRIBUTION (real bid, smart-money absorbing leverage)": "SPOT_ACCUMULATION",
    "SPOT-DEMAND (durable bid)": "SPOT_DEMAND",
    "DISTRIBUTION-ON-RIP (real sellers to paper buyers — weak tape)": "DISTRIBUTION_ON_RIP",
    "FUTURES-DOMINATED (paper selling, thin spot — fragile)": "FUTURES_DOMINATED",
    "LEVERAGE-OVERHEATED (real + paper demand, long-crowded, funding spiking)": "LEVERAGE_OVERHEATED",
    "LEV-LONG-BUILD (paper longs only — reversible)": "LEV_LONG_BUILD",
    "BOTH-BUYING (broad demand, watch for over-leverage)": "BOTH_BUYING",
    "BOTH-SELLING (broad distribution, weak tape)": "BOTH_SELLING",
    "SPOT-DISTRIBUTION / FUTURES-BID (paper support, real sellers)": "SPOT_DISTRIBUTION_FUTURES_BID",
    "SPOT-BID / FUTURES-DISTRIBUTION (paper friction against real bid)": "SPOT_BID_FUTURES_DISTRIBUTION",
    "MIXED-ABSORPTION (no clear direction)": "MIXED_ABSORPTION",
}

LIQUIDATION_SIGNAL_MAP: dict[str, str] = {
    "LONG_LIQUIDATION_LIKELY": "LONG_LIQUIDATION_LIKELY",
    "SHORT_LIQUIDATION_LIKELY": "SHORT_LIQUIDATION_LIKELY",
    "ORGANIC_SELLING": "ORGANIC_SELLING",
    "ORGANIC_BUYING": "ORGANIC_BUYING",
    "SHORT_ADDING_INTO_WEAKNESS": "SHORT_ADDING_INTO_WEAKNESS",
    "LONG_ADDING_INTO_STRENGTH": "LONG_ADDING_INTO_STRENGTH",
    "MIXED_RANGE_BOUND": "MIXED_RANGE_BOUND",
}

ABSORPTION_DETECTOR_MAP: dict[tuple[str, str], str] = {
    ("absorption-v1", "bid"): "ABSORPTION_BID",
    ("absorption-v1", "ask"): "ABSORPTION_ASK",
    ("wall-v1", "bid"): "WALL_BID",
    ("wall-v1", "ask"): "WALL_ASK",
}

WALL_MIGRATION_EVENT_MAP: dict[str, str] = {
    "wall_formed": "WALL_FORMED",
    "wall_absorbed": "WALL_ABSORBED",
    "keystone_migrated": "KEYSTONE_MIGRATED",
}

SUPPORTIVE_DEMAND = {
    "LONG": {"SPOT_DEMAND", "SPOT_ACCUMULATION", "BOTH_BUYING", "LEV_LONG_BUILD"},
    "SHORT": {"DISTRIBUTION_ON_RIP", "FUTURES_DOMINATED", "BOTH_SELLING",
              "SPOT_DISTRIBUTION_FUTURES_BID"},
}


def map_regime(value: Any) -> tuple[str | None, str | None]:
    if not isinstance(value, str) or value not in REGIME_VERDICT_MAP:
        return None, "REGIME_UNMAPPED"
    return REGIME_VERDICT_MAP[value], None


def map_stage(value: Any) -> tuple[str | None, str | None]:
    if not isinstance(value, str) or value not in STAGE_VERDICT_MAP:
        return None, "STAGE_UNMAPPED"
    return STAGE_VERDICT_MAP[value], None


def map_demand(value: Any) -> tuple[str | None, str | None]:
    if not isinstance(value, str) or value not in DEMAND_VERDICT_MAP:
        return None, "DEMAND_UNMAPPED"
    return DEMAND_VERDICT_MAP[value], None


def map_liquidation(value: Any) -> tuple[str | None, str | None]:
    if not isinstance(value, str) or value not in LIQUIDATION_SIGNAL_MAP:
        return None, "LIQUIDATION_UNMAPPED"
    return LIQUIDATION_SIGNAL_MAP[value], None


def map_absorption(events: Any) -> tuple[list[str] | None, str | None]:
    if events is None:
        return [], None
    if not isinstance(events, list):
        return None, "ABSORPTION_UNMAPPED"
    classes: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            return None, "ABSORPTION_UNMAPPED"
        key = (event.get("detector_version"), event.get("side"))
        if key not in ABSORPTION_DETECTOR_MAP:
            return None, "ABSORPTION_UNMAPPED"
        classes.append(ABSORPTION_DETECTOR_MAP[key])
    return classes, None


def map_wall_migration_events(events: Any) -> tuple[list[str] | None, str | None]:
    if events is None:
        return [], None
    if not isinstance(events, list):
        return None, "WALL_MIGRATION_UNMAPPED"
    classes: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            return None, "WALL_MIGRATION_UNMAPPED"
        value = event.get("event")
        if not isinstance(value, str) or value not in WALL_MIGRATION_EVENT_MAP:
            return None, "WALL_MIGRATION_UNMAPPED"
        classes.append(WALL_MIGRATION_EVENT_MAP[value])
    return classes, None


def finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def snap_price(value: float, tick_size: float) -> Decimal:
    price = Decimal(str(value))
    tick = Decimal(str(tick_size))
    if not price.is_finite() or not tick.is_finite() or tick <= 0:
        raise ValueError("non-finite price or tick")
    return (price / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick


def atr_distance(price: float, atr_pct: float) -> float:
    return price * atr_pct / 100.0


def classify_location(
    *, price: float, vwap: float, vah: float, val: float, atr: float,
    structure_levels: list[float], liquidation_class: str,
) -> str:
    """Deterministic location class over published levels (ATR scaled)."""
    def near(target: float, width: float) -> bool:
        return abs(price - target) <= width

    structure_width = LOCATION_BAND_ATR * atr
    if any(near(level, structure_width) for level in structure_levels):
        return "WALL_KEYSTONE"
    va_mid = (vah + val) / 2.0
    if near(va_mid, VALUE_MID_BAND_ATR * atr):
        return "VALUE_MIDPOINT"
    if near(val, structure_width) or near(vah, structure_width):
        return "VALUE_EDGE"
    if liquidation_class in ("LONG_LIQUIDATION_LIKELY", "SHORT_LIQUIDATION_LIKELY"):
        extension = FADE_EXTENSION_MIN_ATR * atr
        if price > vah + extension or price < val - extension:
            return "LIQUIDATION_POOL"
    if price > vah:
        return "PREMIUM"
    if price < val:
        return "DISCOUNT"
    return "NO_MANS_LAND"


def score_regime(setup: str, direction: str, regime_class: str) -> int:
    if setup == "PULLBACK":
        if (direction == "LONG" and regime_class == "TREND_UP") or (
            direction == "SHORT" and regime_class == "TREND_DOWN"
        ):
            return 25
        return 0
    if setup == "BREAKOUT":
        aligned = (direction == "LONG" and regime_class == "TREND_UP") or (
            direction == "SHORT" and regime_class == "TREND_DOWN"
        )
        if aligned:
            return 25
        if regime_class in ("RANGE", "TRANSITION"):
            return 20
        return 10
    if setup == "FADE":
        return 25 if regime_class == "RANGE" else 0
    return 0


def score_location(setup: str, direction: str, location_class: str) -> int:
    if setup == "PULLBACK":
        table = {
            "VALUE_EDGE": 25, "WALL_KEYSTONE": 25, "VALUE_MIDPOINT": 20,
            "DISCOUNT": 25 if direction == "LONG" else 10,
            "PREMIUM": 25 if direction == "SHORT" else 10,
            "LIQUIDATION_POOL": 15,
        }
        return table.get(location_class, 0)
    if setup == "BREAKOUT":
        aligned_extreme = (
            "PREMIUM" if direction == "LONG" else "DISCOUNT"
        )
        table = {aligned_extreme: 25, "VALUE_EDGE": 20, "WALL_KEYSTONE": 15,
                 "VALUE_MIDPOINT": 10, "LIQUIDATION_POOL": 10}
        return table.get(location_class, 5)
    if setup == "FADE":
        aligned_extreme = "PREMIUM" if direction == "SHORT" else "DISCOUNT"
        table = {
            aligned_extreme: 25, "WALL_KEYSTONE": 25, "LIQUIDATION_POOL": 25,
            "VALUE_EDGE": 20, "VALUE_MIDPOINT": 10,
        }
        return table.get(location_class, 0)
    return 0


def score_flow(
    *, direction: str, buy_share: float | None, cvd: float | None,
    ofi_last: float | None, demand_class: str,
) -> int:
    points = 0
    if buy_share is not None:
        if (direction == "LONG" and buy_share >= FLOW_BUY_SHARE_STRONG) or (
            direction == "SHORT" and buy_share <= FLOW_BUY_SHARE_WEAK
        ):
            points += 10
    if cvd is not None:
        if (direction == "LONG" and cvd > 0) or (direction == "SHORT" and cvd < 0):
            points += 10
    ofi_aligned = ofi_last is not None and (
        (direction == "LONG" and ofi_last > 0) or
        (direction == "SHORT" and ofi_last < 0)
    )
    if ofi_aligned or demand_class in SUPPORTIVE_DEMAND.get(direction, set()):
        points += 5
    return min(SCORE_CAPS["flow"], points)


def score_risk(rr: Decimal) -> int:
    if rr >= Decimal("3.0"):
        return 10
    if rr >= Decimal("2.5"):
        return 9
    if rr >= Decimal("2.0"):
        return 8
    if rr >= Decimal("1.75"):
        return 6
    return 4
