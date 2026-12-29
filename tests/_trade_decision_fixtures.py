"""Shared golden fixtures for the shadow trade-decision tests.

The latest-source payloads are the flat selected-field maps the probe returns
for the closed selectors; ``capture_segments`` is the projected newest row.
"""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "hermes" / "plugins" / "trade_decision"
BASE_TS = 1_700_000_000_000


def load_plugin():
    """Load the plugin as a package (relative imports enabled)."""
    name = "trade_decision_under_test"
    if name in sys.modules:
        return sys.modules[name]
    init = PLUGIN_DIR / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        name, init, submodule_search_locations=[str(PLUGIN_DIR)],
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def base_payloads(read_at_ms: int = BASE_TS, horizon: str = "15m") -> dict[str, dict]:
    computed = read_at_ms - 10_000
    payloads: dict[str, dict] = {
        "analysis.regime": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.verdict": "TREND-UP (long build confirmed)",
            "output.funding_rate": 0.0001,
        },
        "analysis.stage": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.stage": "MARKUP", "output.score": 4, "output.confidence": "MEDIUM",
        },
        "analysis.demand": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.verdict": "SPOT-DEMAND (durable bid)",
            "output.components.spot_buy_share": 0.70,
            "output.components.futures_buy_share": 0.70,
            "output.components.funding": 0.0001,
            "output.components.oi_change_pct": 1.0,
        },
        "analysis.liquidation": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.signal": "ORGANIC_BUYING",
            "output.cumulative_oi_change_pct": 0.1,
            "output.cumulative_price_change_pct": 0.2,
        },
        "analysis.floor_ledger": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.entry.top1": 149.50,
            "output.entry.keystone_fut": 149.50,
            "output.entry.keystone_spot": 149.50,
            "output.entry.mid": 149.80,
            "output.entry.captured_at_ms": computed,
            "output.entry.effective_label": "C.STABLE",
            "output.entry.delta_vs_prior": 0.0,
        },
        "analysis.wall_migration": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.events": [],
            "output.walls": {"149.50": 50000.0},
            "output.keystone": {"keystone": 149.50},
            "output.keystone_travel": 0.0,
            "output.wall_band": 0.45,
            "output.depth_at_keystone": 50000.0,
            "output.level_absorption": [],
        },
        "substrate.tape": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.futures_flow.last_price": 149.80,
            "output.futures_flow.vwap": 149.50,
            "output.futures_flow.cvd": 5.0,
            "output.futures_flow.buy_share": 0.70,
            "output.futures_flow.buy_sell_ratio": 2.33,
            "output.futures_flow.obi": 0.25,
            "output.futures_flow.spread_bps": 1.2,
            "output.futures_flow.book_bid_notional": 600000.0,
            "output.futures_flow.book_ask_notional": 600000.0,
            "output.futures_flow.book_levels": 20,
            "output.futures_flow.trade_count": 500,
            "output.futures_flow.last_ts": read_at_ms - 1_000,
        },
        "substrate.volume_profile": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.fut_volume_profile.summary.poc": 149.80,
            "output.fut_volume_profile.summary.vah": 151.00,
            "output.fut_volume_profile.summary.val": 148.50,
            "output.fut_volume_profile.summary.high": 151.50,
            "output.fut_volume_profile.summary.low": 148.00,
            "output.fut_volume_profile.summary.bucket_count": 40,
        },
        "substrate.density": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.fut_keystone.keystone": 149.50,
            "output.fut_keystone.bid": 149.50,
            "output.fut_keystone.window_qty": 5000.0,
            "output.fut_keystone.tight.lo": 149.45,
            "output.fut_keystone.tight.hi": 149.55,
            "output.fut_keystone.wide.lo": 149.40,
            "output.fut_keystone.wide.hi": 149.60,
            "output.fut_keystone.mid": 149.80,
            "output.fut_top_density_bids[0].price": 149.50,
            "output.fut_top_density_bids[0].window_qty": 5000.0,
            "output.magnet_clusters.count": 2,
            "output.magnet_clusters.band.lo": 149.50,
            "output.magnet_clusters.band.hi": 150.00,
            "output.magnet_clusters.centre": 149.75,
            "output.magnet_clusters.spread": 0.50,
        },
        "substrate.technicals": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.atr_pct": 0.30,
            "output.trend_slope": 0.02,
            "output.trend_drift": 0.50,
            "output.ema_position": {"ema21": "ABOVE"},
            "output.kline_count": 48,
        },
        "substrate.absorption": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.event_count": 0,
            "output.dropped_payloads": 0,
            "output.absorption": [],
            "output.absorption_log": {},
            "output.walls": [],
            "output.wall_log": {},
            "output.newest_event_ts_ms": None,
        },
        "substrate.ofi_windows": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.count": 10,
            "output.interval_s": 1.0,
            "output.span_s": 10.0,
            "output.flips": 2,
            "output.corr": 0.30,
            "output.depth_median": 100.0,
            "output.depth_mean": 110.0,
            "output.last": [0.2, 0.5],
            "output.newest_end_ts_ms": read_at_ms - 1_000,
        },
        "substrate.signals": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.signals": [],
            "output.snapshot.spot_buy_share": 0.70,
            "output.snapshot.futures_buy_share": 0.70,
            "output.snapshot.spot_obi_top_n": 0.25,
            "output.snapshot.open_interest": 1000000.0,
        },
        "substrate.oi": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.raw_open_interest": 1000000.0,
            "output.bars_available": 14,
            "output.oi_decomposition": {},
            "output.inflow_outflow": {},
        },
        "substrate.anchors": {
            "status": "healthy", "computed_at_ms": computed, "symbol": "SOLUSDT",
            "missing_inputs": [],
            "output.tick_size": 0.01,
            "output.step": 0.05,
            "output.anchor_source": "dynamic",
        },
        "micro.status": {
            "symbol": "SOLUSDT", "venue": "futures", "state": "running",
            "updated_at_ms": computed, "sequence_gaps": 0, "reconnects": 0,
            "last_update_id": 12345, "error": None,
            "ofi_interval_seconds": 1.0, "schema_version": 1,
        },
        "capture_segments": {
            "symbol": "SOLUSDT", "venue": "futures", "state": "open",
            "segment_id": "seg-1", "segment_seq": 1,
            "committed_update_id": 12345,
            "committed_received_ts_ms": read_at_ms - 5_000,
            "committed_at_ms": read_at_ms - 5_000,
            "committed_exchange_ts_ms": read_at_ms - 5_000,
            "committed_observer_ms": read_at_ms - 5_000,
            "last_raw_seq": 10, "last_quote_seq": 10,
        },
    }
    if horizon in ("1h", "4h"):
        payloads["substrate.technicals"][f'horizons["{horizon}"].output'] = {
            "atr_pct": 0.30, "trend_slope": 0.02, "trend_drift": 0.50,
            "ema_position": {"ema9": "ABOVE"}, "candle_count": 8,
            "source": "fold_candles",
        }
    return payloads


def payloads(read_at_ms: int = BASE_TS, horizon: str = "15m") -> dict[str, dict]:
    return copy.deepcopy(base_payloads(read_at_ms, horizon))


def make_records(plugin, source_payloads: dict[str, dict], read_at_ms: int = BASE_TS) -> list[dict]:
    records = []
    for source in plugin.contracts.SOURCE_ORDER:
        payload = source_payloads[source]
        if source == "capture_segments":
            computed = payload.get("committed_received_ts_ms")
        elif source == "micro.status":
            computed = payload.get("updated_at_ms")
        else:
            computed = payload.get("computed_at_ms")
        records.append({
            "source": source,
            "status": "ok",
            "reason": None,
            "detail": None,
            "payload": payload,
            "computed_at_ms": computed,
            "age_ms": (read_at_ms - computed) if isinstance(computed, int) else None,
            "symbol": "SOLUSDT",
            "venue": "futures",
        })
    return records


def make_snapshot(
    plugin, source_payloads: dict[str, dict] | None = None,
    *, read_at_ms: int = BASE_TS, request: dict | None = None,
) -> dict:
    request = request or {"symbol": "SOLUSDT", "venue": "futures", "horizon": "15m"}
    if source_payloads is None:
        source_payloads = payloads(read_at_ms, request["horizon"])
    records = make_records(plugin, source_payloads, read_at_ms)
    material = plugin.evidence.snapshot_material(read_at_ms, records)
    return {
        "read_at_ms": read_at_ms,
        "sources": records,
        "snapshot_id": plugin.contracts.snapshot_id(material),
    }
