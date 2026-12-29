"""Pure setup-selection and trigger rules for hard-trade-v1.

Priority is pullback -> breakout -> fade; setup families are mutually
exclusive. Trigger evidence comes only from fields in the frozen snapshot.
No I/O, no clock, no environment, no Hermes/runtime imports.
"""

from __future__ import annotations

import math
from typing import Any

from . import strategy_v1 as s


def trigger_and_setup(
    *, price: float, vwap: float, vah: float, val: float, atr: float,
    regime: str, location: str, structure: list[float], keystone: float | None,
    magnetic: float | None, buy_share: float, cvd: float,
    absorption_classes: list[str], ofi_last: float | None,
) -> tuple[dict[str, Any] | None, str | None]:
    va_mid = (vah + val) / 2.0
    support_refs = [vwap, val, keystone, *structure]
    support_refs = [x for x in support_refs if x is not None and math.isfinite(x)]

    # Priority 1 — trend pullback.
    if regime in ("TREND_UP", "TREND_DOWN"):
        direction = "LONG" if regime == "TREND_UP" else "SHORT"
        if direction == "LONG":
            refs = [r for r in support_refs
                    if r <= price + 0.05 * atr and price - r <= s.PULLBACK_MAX_ATR * atr]
            ref = max(refs) if refs else None
            if ref is not None:
                trigger = price >= ref and (
                    (buy_share >= 0.5 and cvd > 0)
                    or (ofi_last is not None and ofi_last > 0)
                    or "ABSORPTION_BID" in absorption_classes
                )
                return {
                    "setup": "PULLBACK", "direction": "LONG", "reference": ref,
                    "trigger": trigger, "trigger_kind": "RECLAIM" if trigger else None,
                    "trigger_quality": 15 if trigger else 0,
                }, None
        else:
            refs = [r for r in support_refs
                    if r >= price - 0.05 * atr and r - price <= s.PULLBACK_MAX_ATR * atr]
            ref = min(refs) if refs else None
            if ref is not None:
                trigger = price <= ref and (
                    (buy_share <= 0.5 and cvd < 0)
                    or (ofi_last is not None and ofi_last < 0)
                    or "ABSORPTION_ASK" in absorption_classes
                )
                return {
                    "setup": "PULLBACK", "direction": "SHORT", "reference": ref,
                    "trigger": trigger, "trigger_kind": "RECLAIM" if trigger else None,
                    "trigger_quality": 15 if trigger else 0,
                }, None

    # Priority 2 — breakout acceptance.
    va_width_atr = (vah - val) / atr if atr > 0 else float("inf")
    compression = va_width_atr <= s.BREAKOUT_COMPRESSION_MAX_ATR
    breakout_candidate = None
    if price >= vah - s.BREAKOUT_ARM_ATR * atr:
        distance = price - vah
        if distance > s.CHASE_MAX_ATR * atr:
            if regime != "RANGE":
                return None, "CHASE_LIMIT_EXCEEDED"
        elif compression:
            accepted = price > vah + s.BREAKOUT_ACCEPT_ATR * atr
            flow_confirm = buy_share >= s.FLOW_BUY_SHARE_STRONG and cvd > 0
            trigger = accepted and flow_confirm
            breakout_candidate = {
                "setup": "BREAKOUT", "direction": "LONG", "reference": vah,
                "trigger": trigger,
                "trigger_kind": "BREAKOUT_ACCEPTANCE" if trigger else None,
                "trigger_quality": 15 if trigger else 0,
            }
    elif price <= val + s.BREAKOUT_ARM_ATR * atr:
        distance = val - price
        if distance > s.CHASE_MAX_ATR * atr:
            if regime != "RANGE":
                return None, "CHASE_LIMIT_EXCEEDED"
        elif compression:
            accepted = price < val - s.BREAKOUT_ACCEPT_ATR * atr
            flow_confirm = buy_share <= s.FLOW_BUY_SHARE_WEAK and cvd < 0
            trigger = accepted and flow_confirm
            breakout_candidate = {
                "setup": "BREAKOUT", "direction": "SHORT", "reference": val,
                "trigger": trigger,
                "trigger_kind": "BREAKOUT_ACCEPTANCE" if trigger else None,
                "trigger_quality": 15 if trigger else 0,
            }

    # Priority 3 — fade exhaustion (RANGE only).
    fade_candidate = None
    if regime == "RANGE":
        direction = "SHORT" if price >= va_mid else "LONG"
        extension = abs(price - va_mid)
        allowed_locations = {
            "WALL_KEYSTONE", "LIQUIDATION_POOL", "VALUE_EDGE", "PREMIUM", "DISCOUNT",
        }
        if extension >= s.FADE_EXTENSION_MIN_ATR * atr and location in allowed_locations:
            if direction == "LONG":
                absorption = "ABSORPTION_BID" in absorption_classes
                flow_reversal = buy_share >= 0.5 and cvd > 0
                trigger = absorption or flow_reversal
            else:
                absorption = "ABSORPTION_ASK" in absorption_classes
                flow_reversal = buy_share <= 0.5 and cvd < 0
                trigger = absorption or flow_reversal
            kind = ("ABSORPTION" if (trigger and absorption)
                    else ("REJECTION_FLOW" if trigger else None))
            quality = 15 if kind == "ABSORPTION" else (12 if trigger else 0)
            fade_candidate = {
                "setup": "FADE", "direction": direction,
                "reference": val if direction == "LONG" else vah,
                "trigger": trigger, "trigger_kind": kind, "trigger_quality": quality,
            }
    if breakout_candidate is not None:
        return breakout_candidate, None
    if fade_candidate is not None:
        return fade_candidate, None
    return None, None
