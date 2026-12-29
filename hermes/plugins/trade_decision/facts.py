"""Pure fact extraction and geometry helpers for the trade decision pipeline.

Reads the flat selected-field payloads returned by the probe and derives the
structure levels / tick-snapped geometry from published values only. No I/O,
no clock, no environment, no Hermes/runtime imports.
"""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from . import contracts, strategy_v1 as s


def rec(by_source: dict[str, dict[str, Any]], source: str) -> dict[str, Any] | None:
    return by_source.get(source)


def field(record: dict[str, Any] | None, path: str, default: Any = None) -> Any:
    if not record or not isinstance(record.get("payload"), dict):
        return default
    payload = record["payload"]
    if path in payload:
        return payload[path]
    return default


def num(value: Any) -> float | None:
    return s.finite_number(value)


def int_value(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def out_price(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


def out_rr(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def structure_levels(
    by_source: dict[str, dict[str, Any]],
) -> tuple[list[float], float | None, float | None]:
    levels: list[float] = []
    walls = field(by_source.get("analysis.wall_migration"), "output.walls")
    if isinstance(walls, dict):
        for key, value in walls.items():
            try:
                level = float(key)
            except (TypeError, ValueError):
                continue
            if math.isfinite(level) and level > 0 and num(value) is not None:
                levels.append(level)
    elif isinstance(walls, list):
        for item in walls:
            if isinstance(item, dict):
                level = num(item.get("price")) or num(item.get("level"))
                if level is not None and level > 0:
                    levels.append(level)
    keystone = num(field(by_source.get("substrate.density"), "output.fut_keystone.keystone"))
    magnet = num(field(by_source.get("substrate.density"), "output.fut_top_density_bids[0].price"))
    floor_top = num(field(by_source.get("analysis.floor_ledger"), "output.entry.top1"))
    for value in (keystone, magnet, floor_top):
        if value is not None and value > 0:
            levels.append(value)
    return sorted(set(levels)), keystone, magnet if magnet is not None else floor_top


def snap(value: float, tick: float) -> Decimal:
    return s.snap_price(value, tick)


def _nearest_above(entry: Decimal, levels: list[float], tick: float) -> Decimal | None:
    candidates = [snap(level, tick) for level in levels if snap(level, tick) > entry]
    return min(candidates) if candidates else None


def _nearest_below(entry: Decimal, levels: list[float], tick: float) -> Decimal | None:
    candidates = [snap(level, tick) for level in levels if snap(level, tick) < entry]
    return max(candidates) if candidates else None


def geometry(
    setup: str, direction: str, *, price: float, atr: float, tick: float,
    reference: float, levels: list[float], vwap: float, vah: float, val: float,
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    entry = snap(price, tick)
    buffer = Decimal(str(s.INVALIDATION_BUFFER_ATR * atr))
    if setup == "PULLBACK":
        ref = snap(reference, tick)
        if direction == "LONG":
            invalidation = ref - buffer
            target = _nearest_above(entry, levels, tick)
        else:
            invalidation = ref + buffer
            target = _nearest_below(entry, levels, tick)
    elif setup == "BREAKOUT":
        broken = snap(vah if direction == "LONG" else val, tick)
        if direction == "LONG":
            invalidation = broken - buffer
            target = _nearest_above(entry, levels, tick)
        else:
            invalidation = broken + buffer
            target = _nearest_below(entry, levels, tick)
    elif setup == "FADE":
        extremes = [level for level in levels
                    if (level < price if direction == "LONG" else level > price)]
        if direction == "LONG":
            extreme = max(extremes) if extremes else val
            invalidation = snap(extreme, tick) - buffer
            fade_targets = [x for x in (vwap, (vah + val) / 2.0, vah) if x > price]
            target = (snap(min(fade_targets), tick) if fade_targets
                      else _nearest_above(entry, levels, tick))
        else:
            extreme = min(extremes) if extremes else vah
            invalidation = snap(extreme, tick) + buffer
            fade_targets = [x for x in (vwap, (vah + val) / 2.0, val) if x < price]
            target = (snap(max(fade_targets), tick) if fade_targets
                      else _nearest_below(entry, levels, tick))
    else:
        return None, None, None
    invalidation = snap(float(invalidation), tick)
    target = snap(float(target), tick) if target is not None else None
    return entry, invalidation, target


def was_trade_record(record: dict[str, Any]) -> bool:
    """Infer a prior TRADE from the §7 journal record (no extra field)."""
    gates = record.get("gate_results")
    if not isinstance(gates, list) or len(gates) != len(contracts.GATE_NAMES):
        return False
    if any(not isinstance(g, dict) or g.get("status") != "PASS" for g in gates):
        return False
    return not record.get("vetoes") and record.get("setup") is not None and record.get("direction") is not None
