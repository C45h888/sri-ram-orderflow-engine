"""Path-absorption analysis worker — buyer fuel, simulated ascent/descent.

Wakes on the density substrate's state stream (the keystone/wall geometry it
reads), fires when the entry reference moved against its own last projection,
and computes the path-absorption views over the live book:

* ``fuel_ratio`` — required buy volume to reach the entry vs the bid pool down
  to the keystone floor;
* ``simulated_ascent`` / ``simulated_descent`` — level-by-level fuel exhaustion;
* ``wall_concentration`` — seller-wall share of the required volume;
* ``tbr_oi_combo`` — the demand-source label.

Compute imports exactly ONE analysis module: ``market_service.analysis.path_absorption``.
"""

from __future__ import annotations

from typing import Any

from market_service.analysis.path_absorption import (
    fall_short_level,
    fuel_ratio,
    simulated_ascent,
    simulated_descent,
    tbr_oi_combo,
    wall_concentration,
)
from market_service.analysis_worker.core import AnalysisPlaneMixin
from market_service.substrate_worker.contracts import (
    ArtifactBundle,
    CadenceProfile,
    TriggerDecision,
)
from market_service.substrate_worker.core import SubstrateWorkerCore
from market_service.worker_plane.books import mid as _mid, pairs as _pairs

LEVELS_EACH_SIDE = 5


def _keystone(deps: dict[str, Any]) -> float | None:
    out = ((deps.get("density") or {}).get("output") or {})
    keystone = out.get("fut_keystone") or {}
    value = keystone.get("keystone") if isinstance(keystone, dict) else None
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _tbr_trend(deps: dict[str, Any]) -> str | None:
    out = ((deps.get("delta") or {}).get("output") or {})
    tbr = out.get("tbr_last_pct")
    if not isinstance(tbr, (int, float)):
        return None
    return "BUY PRESSURE BUILDING" if tbr > 50 else "SELL PRESSURE BUILDING"


def _oi_trend(deps: dict[str, Any]) -> str | None:
    out = ((deps.get("oi") or {}).get("output") or {})
    inflow = out.get("inflow_outflow") or {}
    hour = inflow.get("1h") or {}
    change = hour.get("change_pct")
    if not isinstance(change, (int, float)):
        return None
    if change > 0:
        return "OI RISING"
    if change < 0:
        return "OI FALLING"
    return "OI FLAT"


class PathAbsorptionWorker(AnalysisPlaneMixin, SubstrateWorkerCore):
    SUBSTRATE_NAME = "path_absorption"
    INPUT_STREAMS = ("substrate:density",)
    DEPENDENCIES = ("density", "tape", "oi")
    DERIVATIVE_INPUTS = ()
    CADENCE = CadenceProfile(cooldown_s=60, staleness_s=600)

    def probe(
        self, window: dict[str, Any], last_state: dict[str, Any] | None, now_ms: int,
    ) -> TriggerDecision:
        deps = window.get("substrate_dependencies") or {}
        if not isinstance(deps.get("density"), dict):
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_density"})
        fut_book = (window.get("futures") or {}).get("order_book") or {}
        entry = _mid(_pairs(fut_book.get("bids")), _pairs(fut_book.get("asks")))
        if entry is None:
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_entry"})
        prev = (last_state or {}).get("output") or {}
        if prev.get("entry") == entry and prev.get("keystone") == _keystone(deps):
            return TriggerDecision(fired=False, source="probe", predicates={})
        return TriggerDecision(fired=True, source="probe",
                               predicates={"entry": entry})

    def compute(
        self, evidence: dict[str, Any], depth: int,
        artifacts: ArtifactBundle | None = None,
    ) -> dict[str, Any]:
        deps = evidence.get("substrate_dependencies") or {}
        fut_book = (evidence.get("futures") or {}).get("order_book") or {}
        bids = _pairs(fut_book.get("bids"))
        asks = _pairs(fut_book.get("asks"))
        entry = _mid(bids, asks)
        if entry is None or not bids or not asks:
            # Null discipline: no book, no path math.
            return {}

        keystone = _keystone(deps)
        bid_floor = keystone if keystone is not None else entry * 0.99
        fuel = fuel_ratio(bids, asks, entry, bid_floor)

        up_levels = [p for p, _ in asks if p > entry][:LEVELS_EACH_SIDE]
        down_levels = [p for p, _ in bids if p < entry][:LEVELS_EACH_SIDE]
        ascent = simulated_ascent(asks, fuel["available_bid_fuel_sol"], up_levels)
        descent = simulated_descent(
            bids,
            sum(q for _, q in asks),
            fuel["available_bid_fuel_sol"],
            down_levels,
        )

        tbr_trend = _tbr_trend(deps)
        oi_trend = _oi_trend(deps)
        combo = (tbr_oi_combo(tbr_trend, oi_trend)
                 if tbr_trend is not None and oi_trend is not None else None)

        return {
            "entry": entry,
            "keystone": keystone,
            "bid_floor": bid_floor,
            "fuel_ratio": fuel,
            "simulated_ascent": ascent,
            "simulated_descent": descent,
            "fall_short_level": fall_short_level(ascent),
            "wall_concentration": wall_concentration(
                asks, entry, entry * 1.01, fuel["required_buy_vol_sol"],
            ),
            "tbr_oi_combo": combo,
        }
