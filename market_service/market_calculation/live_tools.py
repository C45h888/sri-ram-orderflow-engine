"""Bound arguments for the live pilot and the opt-in tape diagnostics."""

from market_service.runtime.scope import Scope

PILOT_SCOPE = Scope("SOLUSDT", "futures")
PILOT_OPERATION = "ofi_exceedance"
PILOT_HORIZON = "15m"
PILOT_INTERVAL_SECONDS = 10
PILOT_WINDOW_MINUTES = 20

PILOT_ARGUMENTS = {
    "horizon": PILOT_HORIZON,
    "interval_seconds": PILOT_INTERVAL_SECONDS,
    "fit_window_minutes": PILOT_WINDOW_MINUTES,
    "distribution_lookback_minutes": PILOT_WINDOW_MINUTES,
}

DIAGNOSTIC_ARGUMENTS = {
    "ofi_intervals": {
        "interval_seconds": PILOT_INTERVAL_SECONDS,
        "lookback_minutes": PILOT_WINDOW_MINUTES,
        "limit": 12,
    },
    "average_depth": {
        "interval_seconds": PILOT_INTERVAL_SECONDS,
        "lookback_minutes": PILOT_WINDOW_MINUTES,
    },
    "observations": {
        "interval_seconds": PILOT_INTERVAL_SECONDS,
        "observation_window_minutes": PILOT_WINDOW_MINUTES,
        "limit": 12,
    },
    "price_impact_fit": {
        "interval_seconds": PILOT_INTERVAL_SECONDS,
        "fit_window_minutes": PILOT_WINDOW_MINUTES,
    },
}
