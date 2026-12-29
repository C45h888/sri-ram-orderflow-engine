"""Closed vocabulary and response contract for the shadow trade decision tool.

Pure stdlib module. It owns the tool name, closed argument vocabulary,
decision/gate/reason/veto/setup/regime/location enums, the response envelope
shape, and canonical JSON + deterministic decision-id helpers. It performs no
I/O and imports nothing from the runtime or Hermes.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

SCHEMA_VERSION = 1
TOOL_NAME = "trade_decision_evaluate"
TOOLSET = "trade_decision"
MODE = "shadow"

# Argument closure — the model may supply ONLY these three fields.
ARGUMENT_NAMES = ("symbol", "venue", "horizon")
SYMBOL_PATTERN = r"^[A-Z0-9]{5,20}$"
_SYMBOL_RE = re.compile(SYMBOL_PATTERN)

VENUES = ("futures", "spot")
HORIZONS = ("15m", "1h", "4h")

SOURCE_ORDER = (
    "analysis.regime",
    "analysis.stage",
    "analysis.demand",
    "analysis.liquidation",
    "analysis.floor_ledger",
    "analysis.wall_migration",
    "substrate.tape",
    "substrate.volume_profile",
    "substrate.density",
    "substrate.technicals",
    "substrate.absorption",
    "substrate.ofi_windows",
    "substrate.signals",
    "substrate.oi",
    "substrate.anchors",
    "micro.status",
    "capture_segments",
)

DECISIONS = ("NO_TRADE", "WAIT", "TRADE")

GATE_NAMES = (
    "DATA_ADMISSION",
    "REGIME",
    "LOCATION",
    "SETUP_SELECTION",
    "TRIGGER",
    "RISK_APPROVAL",
    "SCORE_VETO",
)
GATE_STATUSES = ("PASS", "FAIL", "WAIT", "SKIP")

SETUP_FAMILIES = ("PULLBACK", "BREAKOUT", "FADE")
DIRECTIONS = ("LONG", "SHORT")

REGIME_CLASSES = ("TREND_UP", "TREND_DOWN", "RANGE", "TRANSITION", "NO_TRADE")
LOCATION_CLASSES = (
    "PREMIUM",
    "DISCOUNT",
    "VALUE_MIDPOINT",
    "VALUE_EDGE",
    "WALL_KEYSTONE",
    "LIQUIDATION_POOL",
    "NO_MANS_LAND",
)
STAGE_CLASSES = ("ACCUMULATION", "MARKUP", "DISTRIBUTION", "MARKDOWN", "TRANSITION")
DEMAND_CLASSES = (
    "SPOT_DEMAND",
    "SPOT_ACCUMULATION",
    "DISTRIBUTION_ON_RIP",
    "FUTURES_DOMINATED",
    "LEVERAGE_OVERHEATED",
    "LEV_LONG_BUILD",
    "BOTH_BUYING",
    "BOTH_SELLING",
    "SPOT_DISTRIBUTION_FUTURES_BID",
    "SPOT_BID_FUTURES_DISTRIBUTION",
    "MIXED_ABSORPTION",
)
LIQUIDATION_CLASSES = (
    "LONG_LIQUIDATION_LIKELY",
    "SHORT_LIQUIDATION_LIKELY",
    "ORGANIC_SELLING",
    "ORGANIC_BUYING",
    "SHORT_ADDING_INTO_WEAKNESS",
    "LONG_ADDING_INTO_STRENGTH",
    "MIXED_RANGE_BOUND",
)
ABSORPTION_CLASSES = (
    "ABSORPTION_BID",
    "ABSORPTION_ASK",
    "WALL_BID",
    "WALL_ASK",
)
WALL_MIGRATION_CLASSES = ("WALL_FORMED", "WALL_ABSORBED", "KEYSTONE_MIGRATED")

REASON_CODES = (
    "INVALID_ARGUMENTS",
    "EVIDENCE_UNAVAILABLE",
    "EVIDENCE_EMPTY",
    "EVIDENCE_UNRESOLVED_SELECTOR",
    "EVIDENCE_OVERSIZE",
    "EVIDENCE_MALFORMED",
    "EVIDENCE_DEGRADED",
    "SCOPE_MISMATCH",
    "SOURCE_STALE",
    "SOURCE_CLOCK_INVALID",
    "CONTINUITY_NOT_ATTESTED",
    "TICK_UNAVAILABLE",
    "LIQUIDITY_NOT_ADMITTED",
    "PRICE_UNAVAILABLE",
    "REGIME_UNMAPPED",
    "REGIME_NO_TRADE",
    "STAGE_UNMAPPED",
    "DEMAND_UNMAPPED",
    "LIQUIDATION_UNMAPPED",
    "ABSORPTION_UNMAPPED",
    "WALL_MIGRATION_UNMAPPED",
    "LOCATION_NO_MANS_LAND",
    "SETUP_NONE",
    "CHASE_LIMIT_EXCEEDED",
    "TRIGGER_ABSENT",
    "TARGET_UNAVAILABLE",
    "INVALIDATION_NOT_BEYOND_ENTRY",
    "REWARD_TO_RISK_BELOW_MIN",
    "SCORE_BELOW_THRESHOLD",
    "VETOED",
    "JOURNAL_UNAVAILABLE",
    "RESPONSE_OVERSIZE",
    "DECISION_UNAVAILABLE",
)

VETO_CODES = (
    "STALE_DATA",
    "TICK_INCOMPATIBLE",
    "FUNDING_CROWDING",
    "EVENT_RISK",
    "POOR_LIQUIDITY",
    "MISSING_INVALIDATION",
    "DAILY_LIMIT_BREACH",
    "REENTRY_COOLDOWN",
)

ENVELOPE_FIELDS = (
    "tool",
    "strategy_version",
    "tick_version",
    "decision_id",
    "snapshot_id",
    "request",
    "decision",
    "regime",
    "location",
    "setup",
    "direction",
    "entry_reference",
    "invalidation_price",
    "target_price",
    "reward_to_risk",
    "score",
    "gate_results",
    "vetoes",
    "signal_expiry_ms",
    "reason_codes",
    "evidence_gaps",
    "provenance",
    "mode",
)

JOURNAL_FIELDS = (
    "decision_id",
    "timestamp",
    "symbol",
    "venue",
    "snapshot_id",
    "tick_version",
    "regime",
    "location",
    "setup",
    "direction",
    "entry_reference",
    "invalidation",
    "target",
    "reward_to_risk",
    "score",
    "gate_results",
    "vetoes",
    "signal_expiry",
    "execution_price",
    "exit_price",
    "exit_reason",
    "rule_violations",
    "notes",
    "mode",
)


def validate_request(args: Any) -> tuple[dict[str, str] | None, str | None]:
    """Validate the closed argument object. Returns (request, error_code)."""
    if not isinstance(args, dict):
        return None, "INVALID_ARGUMENTS"
    if set(args.keys()) != set(ARGUMENT_NAMES):
        return None, "INVALID_ARGUMENTS"
    symbol, venue, horizon = (args.get(k) for k in ARGUMENT_NAMES)
    if not all(isinstance(v, str) for v in (symbol, venue, horizon)):
        return None, "INVALID_ARGUMENTS"
    if _SYMBOL_RE.fullmatch(symbol) is None:
        return None, "INVALID_ARGUMENTS"
    if venue not in VENUES or horizon not in HORIZONS:
        return None, "INVALID_ARGUMENTS"
    return {"symbol": symbol, "venue": venue, "horizon": horizon}, None


def canonical_json(value: Any) -> str:
    """Deterministic canonical JSON used for IDs and snapshots."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def snapshot_id(snapshot_material: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(snapshot_material).encode("utf-8")).hexdigest()


def decision_id(
    decision_content: dict[str, Any], strategy_version: str, snapshot: str,
) -> str:
    material = {
        "decision_content": decision_content,
        "strategy_version": strategy_version,
        "snapshot_id": snapshot,
    }
    return hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()[:16]


def gate_result(gate: str, status: str, reason_code: str | None = None) -> dict[str, Any]:
    if gate not in GATE_NAMES:
        raise ValueError(f"unknown gate {gate!r}")
    if status not in GATE_STATUSES:
        raise ValueError(f"unknown gate status {status!r}")
    if reason_code is not None and reason_code not in REASON_CODES:
        raise ValueError(f"unknown reason code {reason_code!r}")
    return {"gate": gate, "status": status, "reason_code": reason_code}
