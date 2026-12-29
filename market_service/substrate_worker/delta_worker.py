"""Delta substrate worker — the signed -2..+2 DELTA variable.

Bounded to exactly ONE substrate: ``calculations.substrates.delta``. Watches
the futures book + taker buy/sell alignment; fires when the DELTA state band
flips or the taker-buy share crosses the neutral band; computes the delta
section the composition root runs (``composition.run_analysis`` delta
adapter).

Taker buy/sell arrives via the derivative evidence cache (cache-only — the
worker never touches Binance). The core merges ``taker_buy_sell`` into the
window before the probe runs, so the probe stays pure; a missing/stale cache
keeps the worker dormant with a supervisor reason instead of firing.

Probe (deterministic, imported substrate semantics):

  delta_state_flip — ``delta_state(new) != delta_state(last)`` (±0.25/±1.0
                     boundaries owned by the substrate).
  tbr_band_cross   — latest ``tbr_last_pct`` crossed the 50±5 neutral band
                     (sides -1/0/+1 vs [45, 55] differ between last and new).
"""

from __future__ import annotations

from typing import Any

from market_service.calculations.substrates.delta import (
    multi_timeframe_delta,
)
from market_service.substrate_worker.contracts import ArtifactBundle, CadenceProfile, TriggerDecision, artifact_binding
from market_service.substrate_worker.core import SubstrateWorkerCore
from market_service.worker_plane.books import mid as _mid, pairs as _pairs

# TBR neutral band: 50% taker-buy is neutral flow; ±5 marks the
# composition delta adapter's alignment-significance edge.
TBR_BAND = (45.0, 55.0)


def _tbr_side(tbr: float | None) -> int | None:
    if tbr is None:
        return None
    try:
        v = float(tbr)
    except (TypeError, ValueError):
        return None
    lo, hi = TBR_BAND
    if v < lo:
        return -1
    if v > hi:
        return 1
    return 0


def _delta_of(window: dict[str, Any]) -> dict[str, Any] | None:
    """Pure DELTA evaluation over a window (probe + compute share it).

    Combines the fused poller+WS book with the WS delta series, computing
    the multi-timeframe (5m/15m/4h) DELTA aggregation when WS evidence is
    present and falling back to the single live book when it is not.
    """
    fut = window.get("futures") or {}
    book = fut.get("order_book") or {}
    ws_deltas = fut.get("ws_deltas") or (window.get("ws") or {}).get("deltas") or []
    mid = _mid(_pairs(book.get("bids")), _pairs(book.get("asks")))
    if mid is None or mid <= 0:
        return None
    tbr_series = fut.get("taker_buy_sell")
    try:
        payload = multi_timeframe_delta(
            book, tbr_series, mid,
            half_range=0.75, band_step=0.10,
            ws_deltas=ws_deltas or None, now_ms=window.get("observed_at_ms"),
        )
    except (ValueError, TypeError):
        return None
    return payload


class DeltaWorker(SubstrateWorkerCore):
    SUBSTRATE_NAME = "delta"
    INPUT_STREAMS = ("raw", "microstructure")
    CADENCE = CadenceProfile(cooldown_s=60, staleness_s=180, ws_input=True)
    DERIVATIVE_INPUTS = ("taker_buy_sell",)

    def _prepare_decision_inputs(
        self,
        window: dict[str, Any],
        last_state: dict[str, Any] | None,
        now_ms: int,
    ) -> tuple[dict[str, Any] | None, ArtifactBundle | None]:
        """Artifact-once: the heavy derivation runs exactly once per tick.

        decide evaluates ``_delta_of`` a single time; the probe consumes it as
        seed and compute reuses it from the bundle after verifying the
        build-nonce binding. At worst (no nonce) both recompute as before.
        """
        current = _delta_of(window)
        if current is None:
            return None, None
        bundle = ArtifactBundle(
            producer=self.SUBSTRATE_NAME,
            binding=artifact_binding(
                self.symbol, "delta",
                int(window.get("_artifact_nonce") or 0)),
            values={"delta": current},
        )
        return current, bundle

    # ------------------------------------------------------------------
    # Worker-owned scheduling — WHEN this substrate may compute.
    #
    # Absorbed from the deleted core/fire.py: this file (not shared code)
    # owns the cascade order and gates below. Shared primitives (reads,
    # evidence cache, governance gates, fail-closed dedupe, publish) live
    # in core/base.py, governance/, substrate_worker/evidence.py.
    # Policy: delta-state flip, TBR band cross, or MTF flip; taker_buy_sell-gated. Cooldown 60s probe-only (hygiene bypasses);
    # staleness 180s.
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # L2 — significance probe (state-band flip / TBR band cross)
    # ------------------------------------------------------------------

    def probe(
        self, window: dict[str, Any], last_state: dict[str, Any] | None, now_ms: int,
        seed: dict[str, Any] | None = None,
    ) -> TriggerDecision:
        # Seed is the decide-stage _delta_of result on this same window:
        # reuse it instead of evaluating a second time. Anything else
        # (None, foreign shape) evaluates fresh — purity preserved.
        current = seed if seed else _delta_of(window)
        if current is None:
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_book_mid"})
        predicates: dict[str, Any] = {}
        prev_output = (last_state or {}).get("output") or {}

        prev_state = prev_output.get("state")
        if prev_state is not None and current["state"] != prev_state:
            predicates["delta_state_flip"] = {
                "from": prev_state, "to": current["state"],
                "delta": current["delta"],
            }

        prev_side = _tbr_side(prev_output.get("tbr_last_pct"))
        cur_side = _tbr_side(current.get("tbr_last_pct"))
        if prev_side is not None and cur_side is not None and prev_side != cur_side:
            predicates["tbr_band_cross"] = {
                "from": prev_output.get("tbr_last_pct"), "to": current.get("tbr_last_pct"),
                "band": list(TBR_BAND),
            }

        # Multi-timeframe: ANY horizon state flip is a fire condition.
        cur_windows = current.get("deltas") or {}
        prev_windows = prev_output.get("deltas") or {}
        for h, d in cur_windows.items():
            if not isinstance(d, dict):
                continue
            p = prev_windows.get(h)
            p_state = (p or {}).get("state") if isinstance(p, dict) else None
            if p_state is not None and p_state != d.get("state"):
                predicates[f"delta_state_flip:{h}min"] = {
                    "from": p_state, "to": d.get("state"),
                    "delta": d.get("delta"),
                }

        return TriggerDecision(fired=bool(predicates), source="probe",
                               predicates=predicates)


    # ------------------------------------------------------------------
    # Compute — delta substrate functions ONLY
    # ------------------------------------------------------------------

    def compute(self, evidence: dict[str, Any], depth: int,
                artifacts: ArtifactBundle | None = None) -> dict[str, Any]:
        # Artifact-once: reuse the probe-stage derivation when its binding
        # proves it came from this same window build. No nonce (hand-built
        # evidence, foreign bundle) recomputes — never a stale reuse.
        current: dict[str, Any] | None = None
        nonce = evidence.get("_artifact_nonce")
        if artifacts is not None and nonce:
            try:
                if artifacts.usable_for(
                    self.SUBSTRATE_NAME,
                    artifact_binding(self.symbol, "delta", int(nonce)),
                ):
                    maybe = artifacts.values.get("delta")
                    current = maybe if isinstance(maybe, dict) and maybe else None
            except Exception:
                current = None
        if current is None:
            current = _delta_of(evidence)
        if current is None:
            # Null discipline: without a real mid the DELTA math cannot run.
            return {}
        out = {
            "delta": current["delta"],
            "delta_raw": current["delta_raw"],
            "wall_imbalance": current["wall_imbalance"],
            "flow_alignment": current["flow_alignment"],
            "tbr_last_pct": current["tbr_last_pct"],
            "tbr_3avg_pct": current["tbr_3avg_pct"],
            "n_bands": current["n_bands"],
            "bands": current["bands"],
            "range": current["range"],
            "state": current["state"],
        }
        # Multi-timeframe aggregate: 5m / 15m / 4h signed DELTA + per-window
        # state. Sources poller book fused with the WS microstructure series.
        if isinstance(current.get("deltas"), dict):
            out["deltas"] = current["deltas"]
        else:
            out["deltas"] = {
                5: {"delta": current["delta"], "state": current["state"], "window_min": 5},
                15: {"delta": current["delta"], "state": current["state"], "window_min": 15},
                240: {"delta": current["delta"], "state": current["state"], "window_min": 240},
            }
        return out
