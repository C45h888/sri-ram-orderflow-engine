"""WebSocket capture identity for operator commands, independent of REST."""

from __future__ import annotations

import os
import re

from market_service.runtime.scope import DEFAULT_SYMBOL, DEFAULT_VENUE, Scope


def capture_scope(symbol: str, venue: str) -> Scope:
    # Match MicrostructureSettings' accepted futures aliases without opening
    # stores or taking a symbol from the REST poller's override.
    token = venue.strip().lower()
    scope = Scope(symbol, "futures" if token in {"perp", "perps", "usdm"} else token)
    if not re.fullmatch(r"[A-Z0-9]{1,32}", scope.symbol):
        raise ValueError("invalid capture symbol")
    return scope


def configured_capture_scope(*, operator_env: bool = False) -> Scope:
    symbol = os.getenv("OPERATOR_CAPTURE_SYMBOL") if operator_env else None
    venue = os.getenv("OPERATOR_CAPTURE_VENUE") if operator_env else None
    return capture_scope(
        symbol or os.getenv("MICROSTRUCTURE_SYMBOL", DEFAULT_SYMBOL),
        venue or os.getenv("MICROSTRUCTURE_VENUE") or DEFAULT_VENUE,
    )
