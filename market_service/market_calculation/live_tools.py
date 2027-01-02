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

# Opt-in forward-fitting surface (SCENARIO_FORWARD_ENABLED / MARKET_FORWARD_ENABLED).
# One owner for the pinned live arguments. The window is derived from the
# enforced independent-label minimum, not chosen for convenience: the fit is
# admitted only with at least MIN_OOS_OBSERVATIONS disjoint out-of-sample
# labels, and only ~30 % of a window reaches the holdout, so a 60-minute window
# at the native 30s horizon yields ~36 independent labels. A 20-minute window
# is not admissible for a forward fit. Nothing here widens the continuity,
# quality or calibration gates.
from market_service.microstructure.fitting_route_c import MIN_OOS_OBSERVATIONS

FORWARD_HORIZON = "30s"
FORWARD_WINDOW_MINUTES = 60
FORWARD_MIN_INDEPENDENT_LABELS = MIN_OOS_OBSERVATIONS
FORWARD_ARGUMENTS = {
    "forward_features": {
        "lookback_minutes": FORWARD_WINDOW_MINUTES,
    },
    "forward_pairs": {
        "horizon": FORWARD_HORIZON,
        "lookback_minutes": FORWARD_WINDOW_MINUTES,
    },
    "forward_fit": {
        "horizon": FORWARD_HORIZON,
        "lookback_minutes": FORWARD_WINDOW_MINUTES,
    },
    "forward_distribution": {
        "horizon": FORWARD_HORIZON,
        "lookback_minutes": FORWARD_WINDOW_MINUTES,
    },
    "forward_forecast": {
        "horizon": FORWARD_HORIZON,
        "interval_seconds": PILOT_INTERVAL_SECONDS,
        "fit_window_minutes": PILOT_WINDOW_MINUTES,
        "lookback_minutes": FORWARD_WINDOW_MINUTES,
    },
    "terminal_threshold": {
        "horizon": FORWARD_HORIZON,
        "lookback_minutes": FORWARD_WINDOW_MINUTES,
    },
}
