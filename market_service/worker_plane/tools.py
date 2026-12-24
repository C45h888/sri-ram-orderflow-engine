"""Shared read-projection helpers for the two worker-plane tool modules."""

from __future__ import annotations

from typing import Any, Awaitable, Callable


def project_entry(entry: dict[str, Any] | None, mode: str) -> dict[str, Any]:
    """Project one stored worker projection into compact or full shape."""
    if entry is None or entry.get("available") is False:
        return {"available": False}
    if mode == "full":
        return dict(entry.get("payload") or {})
    payload = entry.get("payload") or {}
    trigger = payload.get("trigger") or {}
    return {
        "available": True,
        "status": payload.get("status"),
        "trigger_source": trigger.get("source"),
        "age_ms": entry.get("age_ms"),
        "computed_at_ms": payload.get("computed_at_ms"),
    }


async def read_projected_state(
    store: Any,
    symbol: str,
    *,
    names: list[str] | tuple[str, ...] | None,
    collection_key: str,
    latest_reader: Callable[[Any, str, str], Awaitable[dict[str, Any] | None]],
    snapshot_reader: Callable[[Any, str], Awaitable[dict[str, dict[str, Any]]]],
    mode: str,
    raw_snapshot_full: bool = False,
) -> dict[str, Any]:
    """Read named or snapshot worker projections from one plane's keyspace."""
    symbol = symbol.upper()
    if names:
        out: dict[str, Any] = {}
        for name in names:
            entry = await latest_reader(store, name.lower(), symbol)
            out[name.lower()] = project_entry(entry, mode)
        return {"symbol": symbol, collection_key: out}
    snapshot = await snapshot_reader(store, symbol)
    if raw_snapshot_full and mode == "full":
        return {"symbol": symbol, collection_key: snapshot}
    return {
        "symbol": symbol,
        collection_key: {
            name: project_entry(entry, mode) for name, entry in snapshot.items()
        },
    }
