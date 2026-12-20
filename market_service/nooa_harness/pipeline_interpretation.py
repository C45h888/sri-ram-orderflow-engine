"""Legacy imports for interpretation-plane helpers.

Calculation composition and derivative collection belong to the market data
plane. This module preserves the old import path, not a second implementation.
"""

from market_service.calculations.composition import (  # noqa: F401 (legacy re-exports)
    GROUP_MAP,
    WINDOW_MINUTES_MAP,
    _accumulate_prior_walls,
    _adapt_oi,
    _adapt_wall_migration,
    _enrich_fut_keystone,
    _resolve_scorecard_weights,
    _resolve_tier_config,
    _utc_iso,
    resolve_analysis_sections,
    resolve_calc_sections,
    run_analysis,
    run_calculations,
    sections_for_groups,
)
from market_service.clients.binance import Binance as Binance
from market_service.clients.binance_derivatives import (
    MACRO_SYMBOLS,
    _unwrap as _unwrap,
    fetch_derivative_evidence,
)
from market_service.runtime.bounds import (  # noqa: F401
    _bound_arrays,
    _evidence_headlines,
)
from market_service.runtime.contracts import _json_safe as _json_safe
from market_service.runtime.derivatives import (  # noqa: F401
    DERIV_FRESH_MS_DEFAULT,
    DERIV_TTL_S_DEFAULT,
    _is_deriv_fresh,
    _merge_derivatives,
)
from market_service.runtime.raw_window import build_raw_window as read_raw_window

__all__ = [
    "DERIV_FRESH_MS_DEFAULT",
    "DERIV_TTL_S_DEFAULT",
    "GROUP_MAP",
    "MACRO_SYMBOLS",
    "WINDOW_MINUTES_MAP",
    "fetch_derivative_evidence",
    "read_raw_window",
    "run_analysis",
    "run_calculations",
]
