"""Signals substrate — deterministic, explainable state-change signals.

Pure comparison of a snapshot against the previous snapshot. Deterministic
and bias-free; each signal records the values that caused it so conclusions
can be audited.
"""

from __future__ import annotations

from typing import Any

from market_service.microstructure.open_interest import interest_change


def deterministic_signals(snapshot: dict[str, Any], previous: dict[str, Any] | None) -> list[dict[str, Any]]:
    spot_buy = snapshot.get("spot_buy_share")
    futures_buy = snapshot.get("futures_buy_share")
    signals: list[dict[str, Any]] = []

    def divergence(spot: float | None, futures: float | None) -> str | None:
        if spot is None or futures is None:
            return None
        if spot <= 0.40 and futures >= 0.60:
            return "spot_selling_futures_buying"
        if spot >= 0.60 and futures <= 0.40:
            return "spot_buying_futures_selling"
        return None

    current_divergence = divergence(spot_buy, futures_buy)
    prior_divergence = divergence(
        previous.get("spot_buy_share"), previous.get("futures_buy_share")
    ) if previous else None
    if current_divergence and current_divergence != prior_divergence:
        summary = (
            "Spot takers are selling while futures takers are buying."
            if current_divergence == "spot_selling_futures_buying"
            else "Spot takers are buying while futures takers are selling."
        )
        signals.append({
            "signal_type": "spot_futures_divergence", "severity": 3, "summary": summary,
            "evidence": {
                "rule": "spot_buy_share <= 0.40 and futures_buy_share >= 0.60, or inverse",
                "spot_buy_share": spot_buy, "futures_buy_share": futures_buy,
                "previous": previous,
            },
        })

    obi = snapshot.get("spot_obi_top_n", snapshot.get("spot_obi"))
    prior_obi = previous.get("spot_obi_top_n") if previous else 0.0
    if obi is not None and prior_obi is not None and abs(obi) >= 0.45 and abs(prior_obi) < 0.45:
        signals.append({
            "signal_type": "spot_depth_imbalance", "severity": 2,
            "summary": f"Spot top-of-book depth is materially {'bid' if obi > 0 else 'ask'}-heavy.",
            "evidence": {
                "rule": "abs(spot_obi_top_n) >= 0.45 and previous_abs_obi < 0.45",
                "spot_obi_top_n": obi, "previous_spot_obi_top_n": prior_obi,
            },
        })

    current_oi = snapshot.get("open_interest")
    previous_oi = previous.get("open_interest") if previous else None

    move = interest_change(current_oi, previous_oi)
    if move.crossed:
        signals.append({
            "signal_type": "open_interest_shift", "severity": 2,
            "summary": "Open interest moved by at least 1% between collection intervals.",
            "evidence": {
                "rule": "abs(current_oi - previous_oi) / previous_oi >= 0.01",
                "oi_change": move.fraction,
                "previous_oi": move.prior,
                "current_oi": move.current,
            },
        })
    return signals
