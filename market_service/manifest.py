"""
Canonical runtime manifest for the crypto-ai-anal system.

The legacy root scripts have been fully migrated into the canonical
``market_service`` package (see ``MIGRATIONS`` for provenance) and removed.
This module is the single source of truth for:

  1. The domain-split container architecture (target state): data-access,
     calculation, and analysis each map to their own container/domain.
  2. The clean-market-data surface (stage-2 operator command modules
     under `market_service.commands`): the canonical modules the model and
     the operator CLI read.
  3. The run-all verifier (`market_service.commands.run_all`): confirming the
     canonical modules import cleanly.

Domains:
  data-access  -> pulls raw evidence (clients, market-data pullers)
  calculation  -> pure math over normalized inputs (flow, signals, orderbook)
  analysis     -> derived interpretation (regime, OI, liquidation, macro, walls)
  monitor      -> long-running / exploratory watch + summarise
"""

from __future__ import annotations

DOMAIN_DATA_ACCESS = "data-access"
DOMAIN_CALC = "calculation"
DOMAIN_ANALYSIS = "analysis"
DOMAIN_MONITOR = "monitor"
DOMAINS = (DOMAIN_DATA_ACCESS, DOMAIN_CALC, DOMAIN_ANALYSIS, DOMAIN_MONITOR)

# The canonical package modules that produce the "clean" market-data contract.
# key = contract section, value = package module path (all import-checked).
CLEAN_MODULES: dict[str, str] = {
    "clients": "market_service.clients",
    "substrates": "market_service.calculations.substrates",
    "microstructure": "market_service.microstructure",
    "microstructure_capture": "market_service.microstructure.capture",
    "oi": "market_service.analysis.oi",
    "liquidations": "market_service.analysis.liquidations",
    "auction": "market_service.analysis.auction",
    "demand": "market_service.analysis.demand",
    "regime": "market_service.analysis.regime",
    "wall_migration": "market_service.analysis.wall_migration",
    "path_absorption": "market_service.analysis.path_absorption",
    "stage": "market_service.analysis.stage",
}

# Feature-complete migrations: legacy script -> canonical module(s). The legacy
# files have been deleted; this map records where each feature landed (provenance
# + audit trail so no feature is lost and no history is ambiguous).
MIGRATIONS: dict[str, str] = {
    "auction_dynamics": "analysis/auction.py",
    "demand_diagnostic": "analysis/demand.py",
    "sol_futures": "analysis/regime.py",
    "flow5m": "calculations/substrates/tape.py (price_bucketed_flow)",
    "deep_keystone": "calculations/substrates/density.py",
    "keystone_scan": "calculations/substrates/density.py",
    "long_term_flow": "calculations/substrates/density.py + calculations/substrates/volume_profile.py + analysis/stage.py + clients/binance.py (fut_agg_trades_paginated)",
    "sol_deep_monitor": "calculations/substrates/technicals.py",
    "continue_monitor": "calculations/substrates/tape.py (microprice_skew + spot_turnover_share)",
    "spot_fut_assess": "calculations/substrates/tape.py (price_bucketed_flow)",
    "oi_analysis": "analysis/oi.py (walls, wall-break, implied value)",
    "oi_analysis_run": "analysis/oi.py (OI-weighted contracts, inflow/outflow)",
    "delta_calc": "calculations/substrates/delta.py (wall_imbalance + flow_alignment + DELTA variable)",
    "consolidated": "calculations/substrates/delta.py + analysis/wall_migration.py (DELTA + bid_tier_balance + mega_at_keystone)",
    "institutional_buyers": "analysis/wall_migration.py (compute_bid_tiers, compute_round_anchors, bid_tier_balance, mega_at_keystone)",
    "path_absorption": "analysis/path_absorption.py",
    "seller_wall_check": "analysis/wall_migration.py",
    "wall_analysis": "analysis/wall_migration.py",
    "wall_state_check": "analysis/regime.py (regime) + analysis/oi.py",
}
