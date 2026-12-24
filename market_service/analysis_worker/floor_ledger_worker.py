"""Floor-ledger analysis worker — the cross-cycle magnet/keystone record.

Replaces the shell's file-backed snapshot and floor history with a projection:
the worker wakes on the density substrate's state stream, fires when the top
magnet moved against its own last row, and publishes the new floor entry plus
the bounded ledger of recent rows.

Compute imports exactly ONE analysis module: ``market_service.analysis.floor_ledger``.
"""

from __future__ import annotations

from typing import Any

from market_service.analysis.floor_ledger import TRAIL_ROWS, build_floor_entry
from market_service.analysis_worker.core import AnalysisPlaneMixin
from market_service.substrate_worker.contracts import (
    ArtifactBundle,
    CadenceProfile,
    TriggerDecision,
)
from market_service.substrate_worker.core import SubstrateWorkerCore
from market_service.worker_plane.books import mid as _best_mid, pairs as _pairs

#: Floor rows carried in the published projection (bounded by the payload cap).
LEDGER_ROWS = 60


def _mid(book: dict[str, Any]) -> float | None:
    return _best_mid(
        _pairs(book.get("bids")), _pairs(book.get("asks")), require_both=True,
    )


def _magnet(deps: dict[str, Any]) -> tuple[float | None, float | None]:
    out = ((deps.get("density") or {}).get("output") or {})
    windows = out.get("fut_top_density_bids") or []
    if not windows or not isinstance(windows[0], dict):
        return None, None
    top = windows[0]
    try:
        price = float(top.get("price")) if top.get("price") is not None else None
    except (TypeError, ValueError):
        price = None
    try:
        qty = float(top.get("window_qty")) if top.get("window_qty") is not None else None
    except (TypeError, ValueError):
        qty = None
    return price, qty


def _keystones(deps: dict[str, Any]) -> tuple[float | None, float | None]:
    out = ((deps.get("density") or {}).get("output") or {})
    values = []
    for key in ("fut_keystone", "spot_keystone"):
        block = out.get(key) or {}
        raw = block.get("keystone") if isinstance(block, dict) else None
        try:
            values.append(float(raw) if raw is not None else None)
        except (TypeError, ValueError):
            values.append(None)
    return values[0], values[1]


class FloorLedgerWorker(AnalysisPlaneMixin, SubstrateWorkerCore):
    SUBSTRATE_NAME = "floor_ledger"
    INPUT_STREAMS = ("substrate:density",)
    DEPENDENCIES = ("density", "tape")
    DERIVATIVE_INPUTS = ()
    CADENCE = CadenceProfile(cooldown_s=60, staleness_s=600)

    def probe(
        self, window: dict[str, Any], last_state: dict[str, Any] | None, now_ms: int,
    ) -> TriggerDecision:
        deps = window.get("substrate_dependencies") or {}
        if not isinstance(deps.get("density"), dict):
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_density"})
        top1, _ = _magnet(deps)
        if top1 is None:
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_magnet"})
        prev = ((last_state or {}).get("output") or {}).get("entry") or {}
        if prev.get("top1") == top1:
            return TriggerDecision(fired=False, source="probe", predicates={})
        return TriggerDecision(fired=True, source="probe",
                               predicates={"top1": top1, "prior_top1": prev.get("top1")})

    def compute(
        self, evidence: dict[str, Any], depth: int,
        artifacts: ArtifactBundle | None = None,
    ) -> dict[str, Any]:
        deps = evidence.get("substrate_dependencies") or {}
        top1, window_qty = _magnet(deps)
        if top1 is None:
            # Null discipline: no magnet — no floor row.
            return {}

        fut_mid = _mid((evidence.get("futures") or {}).get("order_book") or {})
        spot_mid = _mid((evidence.get("spot") or {}).get("order_book") or {})
        fut_keystone, spot_keystone = _keystones(deps)

        prior_output = evidence.get("own_last_output") or {}
        prior_entry = prior_output.get("entry") or {}
        prior_rows = prior_output.get("floor_rows") or []

        entry = build_floor_entry(
            captured_at_ms=evidence.get("observed_at_ms"),
            symbol=self.symbol,
            top1=top1,
            window_qty=window_qty,
            mid_fut=fut_mid,
            mid_spot=spot_mid,
            prior_top1=prior_entry.get("top1"),
            prior_captured_at_ms=prior_entry.get("captured_at_ms"),
            keystone_fut=fut_keystone,
            prior_keystone_fut=(prior_entry.get("keystone_fut")
                                if prior_entry.get("keystone_fut") is not None else None),
            keystone_spot=spot_keystone,
            prior_keystone_spot=(prior_entry.get("keystone_spot")
                                 if prior_entry.get("keystone_spot") is not None else None),
            trail_prices=[row.get("top1") for row in prior_rows[-TRAIL_ROWS:]
                          if isinstance(row, dict)],
            cluster_count=((deps.get("density") or {}).get("output") or {})
            .get("magnet_clusters", {}).get("count"),
        )
        entry["keystone_fut"] = fut_keystone
        entry["keystone_spot"] = spot_keystone

        rows = [row for row in prior_rows if isinstance(row, dict)][-LEDGER_ROWS + 1:]
        rows.append(entry)
        return {"entry": entry, "floor_rows": rows}
