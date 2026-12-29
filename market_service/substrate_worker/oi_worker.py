"""Positioning (OI) substrate worker — walls + contract composition.

Bounded to exactly ONE substrate: ``calculations.substrates.positioning``.
Watches open interest against the seller-wall grid; fires when OI moves
>= 1% vs last state; computes the oi section the composition root runs
(``composition._adapt_oi``).

OI history + long/short ratios arrive ONLY via the derivative evidence
cache (cache-only — the worker never touches Binance). The core merges
``oi_history``/``top_ls``/``global_ls`` into the window before the probe;
a missing/stale cache keeps the worker dormant.

Probe: ``|ΔOI| >= 1%`` vs last state's ``raw_open_interest`` (provenance:
the deterministic_signals ``open_interest_shift`` 0.01 threshold).

Both adapter paths use positioning.oi_metrics for source-aligned history.
"""

from __future__ import annotations

from typing import Any

from market_service.calculations.substrates.positioning import (
    find_walls,
    oi_long_short_decomposition,
    oi_metrics,
)
from market_service.microstructure.open_interest import OI_MOVE_PCT, interest_change
from market_service.substrate_worker.contracts import ArtifactBundle, CadenceProfile, TriggerDecision
from market_service.substrate_worker.core import SubstrateWorkerCore
from market_service.worker_plane.books import mid as _best_mid, pairs as _book_pairs



def _pairs(levels: Any, depth: int) -> list[list[float]]:
    return _book_pairs(levels, depth=depth, as_list=True)


def _mid(bids: list[list[float]], asks: list[list[float]]) -> float | None:
    return _best_mid(bids, asks)


class OiWorker(SubstrateWorkerCore):
    SUBSTRATE_NAME = "oi"
    INPUT_STREAMS = ("raw",)
    CADENCE = CadenceProfile(cooldown_s=60, staleness_s=300)
    DERIVATIVE_INPUTS = ("oi_history", "top_ls", "global_ls")

    # ------------------------------------------------------------------
    # Worker-owned scheduling — WHEN this substrate may compute.
    #
    # Absorbed from the deleted core/fire.py: this file (not shared code)
    # owns the cascade order and gates below. Shared primitives (reads,
    # evidence cache, governance gates, fail-closed dedupe, publish) live
    # in core/base.py, governance/, substrate_worker/evidence.py.
    # Policy: OI move >= 1% vs last state; derivative-cache-gated. Cooldown 60s probe-only (hygiene bypasses);
    # staleness 300s.
    # ------------------------------------------------------------------

    async def screen(
        self, latest: dict[str, Any], last_state: dict[str, Any] | None, now_ms: int,
    ) -> bool:
        """Stage-one: OI probe over latest-only snapshot (exact)."""
        window = {"futures": (latest.get("futures") or {}), "spot": (latest.get("spot") or {})}
        return self.probe(window, last_state, now_ms).fired

    # ------------------------------------------------------------------
    # L2 — significance probe (|ΔOI| >= 1%)
    # ------------------------------------------------------------------

    def probe(
        self, window: dict[str, Any], last_state: dict[str, Any] | None, now_ms: int,
        seed: dict[str, Any] | None = None,
    ) -> TriggerDecision:
        fut = window.get("futures") or {}
        oi_raw = fut.get("open_interest") or {}
        oi_value = oi_raw.get("open_interest") if isinstance(oi_raw, dict) else None
        prev = ((last_state or {}).get("output") or {}).get("raw_open_interest")
        move = interest_change(oi_value, prev)
        if move.current is None:
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_open_interest"})
        if not move.crossed or move.fraction is None:
            return TriggerDecision(fired=False, source="probe", predicates={})
        return TriggerDecision(
            fired=True, source="probe",
            predicates={"oi_move": {"from": move.prior, "to": move.current,
                                    "move_pct": round(abs(move.fraction) * 100, 4),
                                    "threshold_pct": OI_MOVE_PCT}})

    # ------------------------------------------------------------------
    # Compute — positioning substrate functions ONLY
    # ------------------------------------------------------------------

    def compute(self, evidence: dict[str, Any], depth: int,
                artifacts: ArtifactBundle | None = None) -> dict[str, Any]:
        fut = evidence.get("futures") or {}
        fut_book = fut.get("order_book") or {}
        asks = _pairs(fut_book.get("asks"), depth)
        bids = _pairs(fut_book.get("bids"), depth)
        last_price = _mid(bids, asks)
        oi_hist = fut.get("oi_history") or []
        metrics = oi_metrics(
            fut.get("open_interest"), oi_hist, fut.get("top_ls"), fut.get("global_ls"),
        )
        if (last_price is None or last_price <= 0) and metrics["raw_open_interest"] is None and not oi_hist:
            # Null discipline: no price, no OI, no history — nothing to say.
            return {}
        # Mirrors composition._adapt_oi section for section.
        walls = (find_walls(asks, float(last_price), 0.005, 0.05)
                 if last_price is not None and last_price > 0 else [])
        return {
            "walls": walls,
            **metrics,
            # Awakened substrate function (gold decomposition, phase 1): the
            # long/short decomposition of the OI change against this worker's
            # own previous projection. Null on a cold start — never fabricated.
            "oi_decomposition": oi_long_short_decomposition(
                metrics["weighted_contracts"],
                (evidence.get("own_last_output") or {}).get("weighted_contracts"),
            ),
        }
