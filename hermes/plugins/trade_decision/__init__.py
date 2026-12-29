"""trade_decision plugin — closed shadow-mode trade decision tool.

One tool, ``trade_decision_evaluate(symbol, venue, horizon)``. The handler
validates the closed arguments, freezes one bounded evidence snapshot from
MARKET_PROBE_URL, runs the pure hard-trade-v1 evaluator with today's journal
history, appends the decision to the local shadow journal and returns the
compact JSON envelope. Every failure is a typed NO_TRADE envelope; nothing
raises into the agent loop. Stdlib only; no store credentials.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import contracts, evaluate, evidence, journal, strategy_v1

_SCHEMAS_PATH = Path(__file__).with_name("schemas.json")
MAX_RESPONSE_BYTES = 32 * 1024


def _load_schema() -> dict[str, Any]:
    with _SCHEMAS_PATH.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    tools = payload.get("tools")
    if not isinstance(tools, list) or len(tools) != 1:
        raise RuntimeError("trade_decision schemas.json must declare exactly one tool")
    return tools[0]


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _sanitized_request(args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {"symbol": None, "venue": None, "horizon": None}
    out: dict[str, Any] = {}
    for key in contracts.ARGUMENT_NAMES:
        value = args.get(key)
        out[key] = value if isinstance(value, str) and len(value) <= 32 else None
    return out


def _gates(stop_gate: str | None = None, reason: str | None = None) -> list[dict[str, Any]]:
    gates = [contracts.gate_result(name, "SKIP", None) for name in contracts.GATE_NAMES]
    if stop_gate is not None:
        for gate in gates:
            if gate["gate"] == stop_gate:
                gate["status"] = "FAIL"
                gate["reason_code"] = reason
                break
    return gates


def _failure_envelope(
    request: dict[str, Any],
    read_at_ms: int,
    reason: str,
    *,
    gate_name: str = "DATA_ADMISSION",
    gap_source: str = "handler",
    snapshot: dict[str, Any] | None = None,
    evidence_gaps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    gates = _gates(gate_name, reason)
    gaps = evidence_gaps if evidence_gaps is not None else [
        {"source": gap_source, "reason": reason, "detail": ""},
    ]
    snapshot_id = snapshot.get("snapshot_id") if isinstance(snapshot, dict) else None
    content = {
        "tick_version": strategy_v1.TICK_POLICY_VERSION,
        "request": request,
        "decision": "NO_TRADE",
        "regime": None,
        "location": None,
        "setup": None,
        "direction": None,
        "entry_reference": None,
        "invalidation_price": None,
        "target_price": None,
        "reward_to_risk": None,
        "score": None,
        "gate_results": gates,
        "vetoes": [],
        "signal_expiry_ms": None,
        "reason_codes": [reason],
        "evidence_gaps": gaps,
    }
    decision_id = contracts.decision_id(
        content, strategy_v1.STRATEGY_VERSION, snapshot_id if isinstance(snapshot_id, str) else "",
    )
    if snapshot is not None:
        provenance = evidence.provenance(snapshot)
    else:
        provenance = {"read_at_ms": read_at_ms, "sources": [], "ages": {}}
    return {
        "tool": contracts.TOOL_NAME,
        "strategy_version": strategy_v1.STRATEGY_VERSION,
        "tick_version": strategy_v1.TICK_POLICY_VERSION,
        "decision_id": decision_id,
        "snapshot_id": snapshot_id,
        **content,
        "provenance": provenance,
        "mode": contracts.MODE,
    }


def _compact(envelope: dict[str, Any]) -> str:
    try:
        return json.dumps(
            envelope, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        )
    except (TypeError, ValueError, RecursionError):
        return json.dumps({
            "tool": contracts.TOOL_NAME,
            "strategy_version": strategy_v1.STRATEGY_VERSION,
            "tick_version": strategy_v1.TICK_POLICY_VERSION,
            "decision_id": None,
            "snapshot_id": None,
            "request": {"symbol": None, "venue": None, "horizon": None},
            "decision": "NO_TRADE",
            "regime": None,
            "location": None,
            "setup": None,
            "direction": None,
            "entry_reference": None,
            "invalidation_price": None,
            "target_price": None,
            "reward_to_risk": None,
            "score": None,
            "gate_results": _gates("DATA_ADMISSION", "DECISION_UNAVAILABLE"),
            "vetoes": [],
            "signal_expiry_ms": None,
            "reason_codes": ["DECISION_UNAVAILABLE"],
            "evidence_gaps": [{"source": "handler", "reason": "DECISION_UNAVAILABLE", "detail": ""}],
            "provenance": {"read_at_ms": 0, "sources": [], "ages": {}},
            "mode": contracts.MODE,
        }, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _encode(envelope: dict[str, Any]) -> str:
    text = _compact(envelope)
    if len(text.encode("utf-8")) <= MAX_RESPONSE_BYTES:
        return text
    minimal = _failure_envelope(
        {"symbol": None, "venue": None, "horizon": None},
        int((envelope.get("provenance") or {}).get("read_at_ms") or 0),
        "RESPONSE_OVERSIZE",
        gap_source="response",
    )
    return _compact(minimal)


def handle(args: dict[str, Any] | None = None, **_extra: Any) -> str:
    read_at_ms = _now_ms()
    try:
        request, error = contracts.validate_request(args)
        if request is None:
            return _encode(_failure_envelope(
                _sanitized_request(args), read_at_ms,
                error or "INVALID_ARGUMENTS", gap_source="request",
            ))
        snapshot = evidence.acquire(request, read_at_ms=read_at_ms)
        try:
            history = journal.read_today(read_at_ms)
        except journal.JournalError as exc:
            return _encode(_failure_envelope(
                request, read_at_ms, exc.code, gate_name="SCORE_VETO",
                gap_source="journal", snapshot=snapshot,
            ))
        try:
            envelope = evaluate.evaluate(snapshot, request, history)
        except Exception as exc:  # noqa: BLE001 — typed failure, never raise
            return _encode(_failure_envelope(
                request, read_at_ms, "DECISION_UNAVAILABLE",
                gap_source="evaluator", snapshot=snapshot,
            ))
        try:
            journal.append(envelope)
        except journal.JournalError as exc:
            return _encode(_failure_envelope(
                request, read_at_ms, exc.code, gate_name="SCORE_VETO",
                gap_source="journal", snapshot=snapshot,
                evidence_gaps=[{
                    "source": "journal", "reason": exc.code,
                    "detail": str(exc.detail)[:120],
                }],
            ))
        return _encode(envelope)
    except Exception as exc:  # noqa: BLE001 — never raise into the agent loop
        return _encode(_failure_envelope(
            _sanitized_request(args), read_at_ms, "DECISION_UNAVAILABLE",
            gap_source="handler",
        ))


def register(ctx: Any, **_extra: Any) -> None:
    """Wire the one closed tool into the trade_decision toolset."""
    spec = _load_schema()
    ctx.register_tool(
        name=spec["exposed"],
        toolset=contracts.TOOLSET,
        schema={
            "description": spec["description"],
            "parameters": spec["parameters"],
        },
        handler=handle,
        description=spec["description"],
        is_async=False,
        emoji="🧭",
        requires_env=[evidence.PROBE_URL_ENV],
    )


__all__ = ["handle", "register"]
