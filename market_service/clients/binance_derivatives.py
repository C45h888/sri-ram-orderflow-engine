"""Collect the poller's derivative-cache inputs from Binance REST."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from market_service.clients.binance import Binance

log = logging.getLogger(__name__)

# Cross-asset universe used for macro climate + cross-asset funding rows.
# Matches analysis/macro.py:DEFAULT_SYMBOLS so the two paths agree on the
# reference set (BTC/ETH/SOL/BNB/XRP/DOGE/AVAX/LINK).
MACRO_SYMBOLS: tuple[str, ...] = (
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT",
    "XRPUSDT", "DOGEUSDT", "AVAXUSDT", "LINKUSDT",
)


def _unwrap(x: Any) -> Any:
    """Treat BaseException as None so one failed Binance call doesn't kill the batch."""
    if isinstance(x, BaseException):
        # %r (repr) — bare %s renders as an empty string for exceptions
        # with no message (e.g. CancelledError, some client errors),
        # making /futures/data batch failures undiagnosable.
        log.warning("derivative fetch returned exception: %r", x)
        return None
    return x


async def fetch_derivative_evidence(
    client: Binance,
    symbol: str,
    *,
    include_cross_asset: bool = True,
    macro_symbols: tuple[str, ...] = MACRO_SYMBOLS,
) -> dict[str, Any]:
    """Collect the derivative-cache payload used by calculation and analysis.

    Each field is independently None-safe so a single Binance 5xx / timeout /
    rate-limit on one endpoint does not drop the whole batch.
    """
    own = await asyncio.gather(
        client.fut_open_interest_history(symbol, period="5m", limit=48),
        client.fut_taker_buy_sell(symbol, period="5m", limit=48),
        client.fut_top_long_short_accounts(symbol, period="5m", limit=12),
        client.fut_long_short_ratio(symbol, period="5m", limit=12),
        client.fut_klines(symbol, interval="5m", limit=48),
        client.fut_funding(symbol),
        # Phase 2.2: funding history for trend-aware scorecard. The funding
        # endpoint above is the CURRENT snapshot; this is the historical
        # fundingRate series (Binance /fapi/v1/fundingRate, ~3 events/day).
        # 30 events covers ~10 days of 8h settlements — enough for a
        # robust trend + z-score without bloating the cycle.
        client.fut_funding_history(symbol, limit=30),
        return_exceptions=True,
    )
    oi_hist, tbr, top_ls, glb_ls, klines_5m, funding_self, funding_hist = (
        _unwrap(v) for v in own
    )

    cross: dict[str, Any] = {"tickers_24h": [], "funding": []}
    if include_cross_asset:
        cross_batches = await asyncio.gather(
            asyncio.gather(*(client.spot_24h(s) for s in macro_symbols),
                           return_exceptions=True),
            asyncio.gather(*(client.fut_funding(s) for s in macro_symbols),
                           return_exceptions=True),
            return_exceptions=True,
        )
        tickers_raw, funding_raw = (_unwrap(b) for b in cross_batches)
        cross["tickers_24h"] = [t for t in (tickers_raw or []) if isinstance(t, dict)]
        cross["funding"] = [
            {"symbol": s, "funding": f}
            for s, f in zip(macro_symbols, (funding_raw or []))
            if isinstance(f, dict)
        ]

    return {
        "observed_at_ms": int(time.time() * 1000),
        "schema_version": 1,
        "futures": {
            "oi_history": oi_hist,
            "taker_buy_sell": tbr,
            "top_ls": top_ls,
            "global_ls": glb_ls,
            "klines": klines_5m,
            "funding": funding_self,
            "funding_history": funding_hist,
        },
        "cross_asset": cross,
    }
