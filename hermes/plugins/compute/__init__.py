"""CLI/gateway client and current-turn market-read gate for compute tools.

This plugin never runs model code. Only code and JSON inputs cross the private
compute link for ``compute``; ``wall_analysis`` is a closed sibling tool that
fetches bounded probe slices, compacts them, and asks the isolated compute
service to run trusted wall operations. The receipt gates ordering, not the
accuracy or provenance of each value the model passes to ``compute``.
"""

from __future__ import annotations

import hmac
import http.client
import json
import math
import os
import secrets
import urllib.error
import urllib.request
from contextlib import closing
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

_URL_ENV = "HERMES_COMPUTE_URL"
_NAME = "compute"
_SURFACES = ("telegram", "cli")
_RECEIPT = "compute_receipt"
_CODE_BYTES = 4_096
_REQUEST_BYTES = 16_384
_RESPONSE_BYTES = 8_192
_DESCRIPTION = (
    "Calculate an unpublished derived value in isolated Python. First read the relevant "
    "published inputs with market_read in this turn, then pass its compute_receipt and "
    "copy the cited values into inputs. Write a small Python program assigning a JSON "
    "value to result (not print). No market access, network, files, shell or persistent "
    "state. Use the worker's published value if it already exists. Label the answer "
    "derived and cite the input paths."
)
_SCHEMA = {
    "description": _DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            _RECEIPT: {
                "type": "string",
                "description": "Copy compute_receipt from a successful market_read this turn.",
            },
            "code": {
                "type": "string",
                "maxLength": _CODE_BYTES,
                "description": (
                    "Python (not Markdown), up to 4 KiB. Read the inputs dict and assign result. "
                    "Supports math, statistics, decimal, fractions, collections, itertools, "
                    "functools, operator, bisect, heapq, and json."
                ),
            },
            "inputs": {
                "type": "object",
                "minProperties": 1,
                "description": "Named JSON values; pass only the relevant values, not whole reads.",
            },
        },
        "required": [_RECEIPT, "code", "inputs"],
        "additionalProperties": False,
    },
}

_WALL_NAME = "wall_analysis"
_WALL_OPERATIONS = ("snapshot", "levels", "balance", "context")
_WALL_SCHEMA_VERSION = 1
_PROBE_TIMEOUT_S = 10
_MAX_PROBE_BYTES = 65_536
_WALL_PARAM_DEFAULTS = {
    "side": "both",
    "band_bps": 100.0,
    "min_notional": 0.0,
    "top_n": 5,
}
_WALL_DESCRIPTION = (
    "Derived wall analysis over the runtime's published wall planes. Use a closed "
    "operation (snapshot, levels, balance, context) after a successful market_read "
    "this turn and pass its compute_receipt. The trusted plugin fetches bounded wall "
    "readings from the probe, computes derived metrics in the isolated service, and "
    "returns sources, ages, warnings and derived values. Use published wall analysis "
    "planes directly when they already answer; label wall_analysis output derived and "
    "cite the returned sources. Do not copy wall arrays into compute."
)
_WALL_SCHEMA = {
    "description": _WALL_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            _RECEIPT: {
                "type": "string",
                "description": "Copy compute_receipt from a successful market_read this turn.",
            },
            "operation": {
                "type": "string",
                "enum": list(_WALL_OPERATIONS),
                "description": (
                    "snapshot: bounded current wall picture; levels: ranked book walls "
                    "within band; balance: bid/ask wall aggregates within band; context: "
                    "published wall migration/absorption state plus derived distances."
                ),
            },
            "symbol": {
                "type": "string",
                "description": "Instrument; default SOLUSDT.",
            },
            "venue": {
                "type": "string",
                "enum": ["futures", "spot"],
                "description": "Venue; default futures.",
            },
            "side": {
                "type": "string",
                "enum": ["both", "bid", "ask"],
                "description": "Wall side filter for snapshot/levels; default both.",
            },
            "band_bps": {
                "type": "number",
                "minimum": 1,
                "maximum": 2000,
                "description": "Distance band around mid in basis points; default 100.",
            },
            "min_notional": {
                "type": "number",
                "minimum": 0,
                "description": "Minimum wall notional to include; default 0.",
            },
            "top_n": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": "Maximum rows returned; default 5.",
            },
        },
        "required": [_RECEIPT, "operation"],
        "additionalProperties": False,
    },
}

_WALL_MIGRATION_FIELDS = (
    "events", "walls", "keystone", "keystone_travel", "wall_band",
    "densest_clusters", "level_absorption", "depth_at_keystone",
    "scorecard_factors", "keystone_holds_scorecard",
)
_SNAPSHOT_WM_FIELDS = (
    "events", "walls", "keystone", "keystone_travel", "wall_band",
    "densest_clusters",
)
_PATH_ABSORPTION_FIELDS = (
    "entry", "keystone", "bid_floor", "fuel_ratio", "simulated_ascent",
    "simulated_descent", "fall_short_level", "wall_concentration",
    "tbr_oi_combo",
)


class _ToolFailure(Exception):
    def __init__(self, status: str, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def _error(reason: str) -> str:
    return json.dumps({"tool": _NAME, "status": "error", "reason": reason})


def _call_sandbox(args: dict[str, Any]) -> str:
    code, values = args.get("code"), args.get("inputs")
    if set(args) != {_RECEIPT, "code", "inputs"} or not isinstance(code, str) or not code.strip():
        return _error("Pass only compute_receipt, non-empty Python code, and inputs.")
    if not isinstance(values, dict) or not values:
        return _error("inputs must be a non-empty JSON object.")
    try:
        if len(code.encode("utf-8")) > _CODE_BYTES:
            return _error("Python code exceeds 4 KiB.")
        # No receipt, credentials, probe URL, or other model parameters are sent.
        body = json.dumps({"code": code, "inputs": values}, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return _error("Code and inputs must be finite, UTF-8 JSON.")
    if len(body) > _REQUEST_BYTES:
        return _error("The compute request exceeds 16 KiB; pass fewer values.")

    try:
        url = urlsplit(os.environ.get(_URL_ENV, ""))
        if (url.scheme != "http" or not url.hostname or url.port is None
                or url.username is not None or url.password is not None
                or url.path not in ("", "/") or url.query or url.fragment):
            return _error(f"The private {_URL_ENV} is not configured correctly.")
        # A fixed POST; no ambient proxy, redirect following, or model-supplied destination.
        with closing(http.client.HTTPConnection(url.hostname, url.port, timeout=8)) as conn:
            conn.request("POST", "/compute", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                return _error(f"The compute sandbox returned HTTP {response.status}.")
            raw = response.read(_RESPONSE_BYTES + 1)
        if len(raw) > _RESPONSE_BYTES:
            return _error("The compute sandbox response exceeded its output limit.")
        reply = json.loads(raw)
        if isinstance(reply, dict) and reply.get("status") == "ok" and "result" in reply:
            return json.dumps({"tool": _NAME, "status": "ok", "derived": True,
                               "result": reply["result"]}, allow_nan=False)
        if isinstance(reply, dict) and reply.get("status") == "error":
            reason = reply.get("reason")
            if isinstance(reason, str) and reason:
                return _error(reason[:200])
    except (OSError, http.client.HTTPException):
        return _error("The compute sandbox is unavailable or timed out.")
    except (ValueError, RecursionError):
        pass
    return _error("The compute sandbox returned an invalid response.")


def _qualifying_read(args: dict[str, Any], response: Any) -> dict[str, Any] | None:
    mode = str(args.get("mode") or "view").strip().lower()
    if mode not in ("view", "full") or not isinstance(response, str):
        return None
    try:
        envelope = json.loads(response)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(envelope, dict) or envelope.get("tool") != "market.read"
            or envelope.get("status") != "ok"):
        return None
    data = envelope.get("data")
    if not isinstance(data, dict) or data.get("mode") != mode or data.get("_truncated"):
        return None
    # A preview, discovery-only response, empty collection, or null is not an
    # input. Zero and false, however, are real scalar values.
    if not any(key in data and data[key] not in (None, {}, [], "") for key in ("payload", "rows")):
        return None
    return envelope


# --- wall_analysis helpers -------------------------------------------------


def _finite_number(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _probe_url() -> str:
    url = (os.environ.get("MARKET_PROBE_URL") or "").strip().rstrip("/")
    if not url:
        raise _ToolFailure("error", "MARKET_PROBE_URL is not set.")
    return url


def _probe_read(params: dict[str, Any]) -> dict[str, Any]:
    try:
        base = _probe_url()
        body = json.dumps(params, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            base + "/tool/ns.read", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=_PROBE_TIMEOUT_S) as response:
                raw = response.read(_MAX_PROBE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(_MAX_PROBE_BYTES + 1)
                envelope = json.loads(raw.decode("utf-8"))
            except Exception:
                envelope = None
            if isinstance(envelope, dict):
                return envelope
            raise _ToolFailure("error", f"The market probe returned HTTP {exc.code}.")
        if len(raw) > _MAX_PROBE_BYTES:
            raise _ToolFailure("error", "The market probe response exceeded its bound.")
        envelope = json.loads(raw.decode("utf-8"))
        if not isinstance(envelope, dict):
            raise _ToolFailure("error", "The market probe returned an invalid envelope.")
        return envelope
    except _ToolFailure:
        raise
    except (OSError, urllib.error.URLError, http.client.HTTPException):
        raise _ToolFailure("error", "The market probe is unavailable or timed out.")
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _ToolFailure("error", "The market probe returned invalid JSON.")


def _flat_get(payload: Any, path: str) -> Any:
    if not isinstance(payload, dict):
        return None
    if path in payload:
        return payload[path]
    current: Any = payload
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _record_source(sources: dict[str, dict[str, Any]], namespace: str,
                   envelope: dict[str, Any], warning: str | None = None) -> None:
    data = envelope.get("data") if isinstance(envelope, dict) else None
    data = data if isinstance(data, dict) else {}
    payload = data.get("payload")
    doc = payload if isinstance(payload, dict) else {}
    entry = sources.setdefault(namespace, {
        "namespace": namespace, "status": None, "age_ms": data.get("age_ms"),
        "_warnings": [],
    })
    if isinstance(entry.get("_warnings"), list) is False:
        entry["_warnings"] = []
    if data.get("age_ms") is not None:
        entry["age_ms"] = data.get("age_ms")
    env_status = envelope.get("status") if isinstance(envelope, dict) else None
    payload_status = doc.get("status") if isinstance(doc.get("status"), str) else None
    if payload_status:
        entry["status"] = payload_status
    elif not entry.get("status"):
        entry["status"] = env_status
    elif env_status not in (None, "ok") and entry.get("status") == "ok":
        entry["status"] = env_status
    for key in ("observed_at_ms", "computed_at_ms"):
        value = doc.get(key)
        if _finite_number(value):
            entry[key] = value

    warnings = entry["_warnings"]

    def add(message: str | None) -> None:
        if message and message not in warnings:
            warnings.append(message)

    if entry.get("status") == "degraded":
        add("source status degraded")
    missing = doc.get("missing_inputs")
    if isinstance(missing, list) and missing:
        add("missing_inputs: " + ", ".join(str(item)[:120] for item in missing[:3]))
    elif isinstance(missing, str) and missing.strip() not in ("", "[0 items]"):
        add("missing_inputs present in source view")
    projection = data.get("projection")
    if isinstance(projection, dict):
        if projection.get("truncated_values_count"):
            add("response had truncated values")
        omitted = projection.get("omitted")
        if isinstance(omitted, list) and "__envelope__" in omitted:
            add("envelope truncated")
    add(warning)


def _finalize_sources(sources: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for entry in sources.values():
        item = {key: value for key, value in entry.items()
                if key != "_warnings" and value is not None}
        warnings = entry.get("_warnings") or []
        if warnings:
            item["warnings"] = list(warnings)
        out.append(item)
    return out


def _ok_payload(envelope: dict[str, Any], namespace: str,
                sources: dict[str, dict[str, Any]]) -> dict[str, Any]:
    _record_source(sources, namespace, envelope)
    status = envelope.get("status")
    if status in ("empty", "refused"):
        reason = envelope.get("reason") or "no data"
        raise _ToolFailure("insufficient", f"{namespace} is {status}: {reason}")
    if status != "ok":
        reason = envelope.get("reason") or status
        raise _ToolFailure("error", f"{namespace} read failed: {reason}")
    data = envelope.get("data")
    if not isinstance(data, dict):
        raise _ToolFailure("error", f"{namespace} returned no data.")
    projection = data.get("projection")
    omitted = projection.get("omitted") if isinstance(projection, dict) else None
    if data.get("_truncated") or (isinstance(omitted, list) and "__envelope__" in omitted):
        raise _ToolFailure(
            "insufficient",
            f"{namespace} response was truncated; reduce scope or read paths individually.")
    return data


def _read_doc(namespace: str, symbol: str, venue: str,
              sources: dict[str, dict[str, Any]], mode: str = "view") -> dict[str, Any]:
    envelope = _probe_read({
        "mode": mode, "namespace": namespace, "symbol": symbol, "venue": venue,
    })
    data = _ok_payload(envelope, namespace, sources)
    payload = data.get("payload")
    if not isinstance(payload, dict):
        raise _ToolFailure("error", f"{namespace} did not return an object payload.")
    return payload


def _read_view_optional(namespace: str, symbol: str, venue: str,
                        sources: dict[str, dict[str, Any]],
                        warnings: list[str]) -> dict[str, Any] | None:
    try:
        return _read_doc(namespace, symbol, venue, sources)
    except _ToolFailure as exc:
        if exc.status == "insufficient":
            warnings.append(f"{namespace} unavailable: {exc.reason}")
            return None
        raise


def _read_full_payload(namespace: str, symbol: str, venue: str,
                       sources: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return _read_doc(namespace, symbol, venue, sources, mode="full")


def _read_path_list(namespace: str, path: str, symbol: str, venue: str,
                    sources: dict[str, dict[str, Any]], *,
                    count: int = 50, max_pages: int = 10,
                    limit: int | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    offset = 0
    page = 0
    while True:
        envelope = _probe_read({
            "mode": "view", "namespace": namespace, "symbol": symbol,
            "venue": venue, "path": path, "count": count, "offset": offset,
        })
        data = _ok_payload(envelope, namespace, sources)
        payload = data.get("payload")
        if not isinstance(payload, list):
            raise _ToolFailure("error", f"{namespace} path {path} did not return a list.")
        for item in payload:
            if not isinstance(item, dict):
                raise _ToolFailure(
                    "insufficient",
                    f"{namespace} {path} contains a truncation marker or non-object item.")
            rows.append(item)
            if limit is not None and len(rows) >= limit:
                break
        if limit is not None and len(rows) >= limit:
            del rows[limit:]
            break
        page += 1
        meta = data.get("slice") if isinstance(data.get("slice"), dict) else {}
        if not meta.get("has_more"):
            break
        nxt = meta.get("next_offset")
        if (not isinstance(nxt, int) or isinstance(nxt, bool)
                or nxt <= offset or page >= max_pages):
            raise _ToolFailure(
                "insufficient", f"{namespace} {path} paging did not terminate cleanly.")
        offset = nxt
    return rows


def _resolve_mid(ladders: dict[str, Any] | None, density: dict[str, Any] | None) -> tuple[float, str]:
    if isinstance(ladders, dict):
        mid = _flat_get(ladders, "output.reference.mid")
        if _finite_number(mid) and mid > 0:
            return float(mid), "substrate.ladders.output.reference.mid"
    if isinstance(density, dict):
        mid = _flat_get(density, "output.fut_keystone.mid")
        if _finite_number(mid) and mid > 0:
            return float(mid), "substrate.density.output.fut_keystone.mid"
    raise _ToolFailure("insufficient", "no usable mid from substrate.ladders or substrate.density.")


def _compact_walls(rows: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        item: dict[str, Any] = {}
        for key in ("price", "qty", "notional"):
            value = row.get(key)
            if not _finite_number(value):
                raise _ToolFailure("insufficient", f"{name} contains a missing or invalid {key}.")
            item[key] = value
        for key in ("spot_qty", "fut_qty", "spot_pct", "ratio"):
            value = row.get(key)
            if _finite_number(value):
                item[key] = value
        out.append(item)
    return out


def _compact_zones(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        item: dict[str, Any] = {}
        for key in ("lo", "hi", "qty", "notional", "cum_notional"):
            value = row.get(key)
            if not _finite_number(value):
                raise _ToolFailure("insufficient", f"ask_wall_ladder zone missing finite {key}.")
            item[key] = value
        levels = row.get("n_levels")
        if isinstance(levels, int) and not isinstance(levels, bool) and levels >= 0:
            item["n_levels"] = levels
        out.append(item)
    return out


def _compact_rungs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        item: dict[str, Any] = {}
        for key in ("price", "qty", "cum_qty"):
            value = row.get(key)
            if not _finite_number(value):
                raise _ToolFailure("insufficient", f"absorption ladder rung missing finite {key}.")
            item[key] = value
        out.append(item)
    return out


def _compact_top(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        item: dict[str, Any] = {}
        for key in ("price", "qty", "window_qty", "notional"):
            value = row.get(key)
            if not _finite_number(value):
                raise _ToolFailure("insufficient", f"top density row missing finite {key}.")
            item[key] = value
        out.append(item)
    return out


def _contains_marker(value: Any) -> bool:
    if isinstance(value, str):
        return value == "__truncated__"
    if isinstance(value, list):
        return any(_contains_marker(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_marker(item) for item in value.values())
    return False


def _compact_output(payload: dict[str, Any], allowed_fields: tuple[str, ...],
                    list_caps: dict[str, int], warnings: list[str],
                    label: str) -> dict[str, Any]:
    output = payload.get("output")
    if not isinstance(output, dict):
        raise _ToolFailure("error", f"{label} payload has no output object.")
    compact: dict[str, Any] = {}
    for key in allowed_fields:
        if key not in output:
            continue
        value = output[key]
        if _contains_marker(value):
            raise _ToolFailure("insufficient", f"{label}.{key} contains a truncation marker.")
        cap = list_caps.get(key)
        if isinstance(value, list) and cap is not None and len(value) > cap:
            compact[key] = value[:cap]
            warnings.append(f"{label}.{key} capped to {cap} rows")
        else:
            compact[key] = value
    return compact


def _ask_ladder_scalars(ladders: dict[str, Any]) -> dict[str, Any]:
    scalars: dict[str, Any] = {}
    for key in ("price", "hi_limit", "step", "total_qty", "total_notional"):
        value = _flat_get(ladders, f"output.ask_wall_ladder.{key}")
        if not _finite_number(value):
            raise _ToolFailure("insufficient", f"ladders ask_ladder.{key} is unavailable.")
        scalars[key] = value
    return scalars


def _keystones_from_density(density: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(density, dict):
        return {}
    result: dict[str, Any] = {}
    for name in ("fut", "spot"):
        prefix = f"output.{name}_keystone"
        item: dict[str, Any] = {}
        for key in ("keystone", "bid", "window_qty", "ask", "mid"):
            value = _flat_get(density, f"{prefix}.{key}")
            if _finite_number(value):
                item[key] = value
        for band in ("tight", "wide"):
            lo = _flat_get(density, f"{prefix}.{band}.lo")
            hi = _flat_get(density, f"{prefix}.{band}.hi")
            if _finite_number(lo) and _finite_number(hi):
                item[band] = {"lo": lo, "hi": hi}
        if item:
            result[name] = item
    return result


def _fetch_absorption(symbol: str, venue: str,
                      sources: dict[str, dict[str, Any]],
                      warnings: list[str], *, include_events: bool = True) -> dict[str, Any] | None:
    view = _read_view_optional("substrate.absorption", symbol, venue, sources, warnings)
    if view is None:
        return None
    walls = _read_path_list("substrate.absorption", "output.walls",
                            symbol, venue, sources, count=50)
    if len(walls) > 3:
        walls = walls[:3]
        warnings.append("substrate.absorption.output.walls capped to 3 rows")
    if _contains_marker(walls):
        raise _ToolFailure("insufficient", "substrate.absorption.output.walls contains a truncation marker.")
    payload: dict[str, Any] = {"walls": walls}
    if include_events:
        events = _read_path_list("substrate.absorption", "output.absorption",
                                 symbol, venue, sources, count=50)
        if len(events) > 5:
            events = events[:5]
            warnings.append("substrate.absorption.output.absorption capped to 5 rows")
        if _contains_marker(events):
            raise _ToolFailure("insufficient", "substrate.absorption.output.absorption contains a truncation marker.")
        payload["absorption"] = events
    if not payload["walls"] and not payload.get("absorption"):
        raise _ToolFailure("insufficient", "substrate.absorption holds no wall or absorption entries.")
    return payload


def _validate_wall_args(args: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]]:
    allowed = set(_WALL_SCHEMA["parameters"]["properties"])
    unknown = set(args) - allowed
    if unknown:
        raise _ToolFailure("error", f"Unknown wall_analysis argument(s): {', '.join(sorted(unknown))}.")
    operation = args.get("operation")
    if operation not in _WALL_OPERATIONS:
        raise _ToolFailure("error", "operation must be one of snapshot, levels, balance, context.")
    symbol = args.get("symbol", "SOLUSDT")
    if (not isinstance(symbol, str) or not 1 <= len(symbol) <= 32
            or not symbol.isascii()
            or not symbol.replace("-", "").replace("_", "").isalnum()):
        raise _ToolFailure("error", "symbol must be 1-32 ASCII letters/digits/underscore/hyphen.")
    venue = args.get("venue", "futures")
    if venue not in ("futures", "spot"):
        raise _ToolFailure("error", "venue must be futures or spot.")
    params = dict(_WALL_PARAM_DEFAULTS)
    if "side" in args:
        if args["side"] not in ("both", "bid", "ask"):
            raise _ToolFailure("error", "side must be both, bid, or ask.")
        params["side"] = args["side"]
    if "band_bps" in args:
        value = args["band_bps"]
        if not _finite_number(value) or not 1 <= value <= 2000:
            raise _ToolFailure("error", "band_bps must be a finite number between 1 and 2000.")
        params["band_bps"] = float(value)
    if "min_notional" in args:
        value = args["min_notional"]
        if not _finite_number(value) or value < 0:
            raise _ToolFailure("error", "min_notional must be a finite non-negative number.")
        params["min_notional"] = float(value)
    if "top_n" in args:
        value = args["top_n"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 20:
            raise _ToolFailure("error", "top_n must be an integer between 1 and 20.")
        params["top_n"] = value
    return operation, symbol, venue, params


def _build_wall_inputs(operation: str, symbol: str, venue: str,
                       params: dict[str, Any], sources: dict[str, dict[str, Any]],
                       warnings: list[str]) -> dict[str, Any]:
    ladders = _read_view_optional("substrate.ladders", symbol, venue, sources, warnings)
    density = _read_view_optional("substrate.density", symbol, venue, sources, warnings)
    mid, mid_source = _resolve_mid(ladders, density)

    if operation in ("levels", "balance"):
        if density is None:
            raise _ToolFailure("insufficient", "substrate.density is unavailable for wall levels.")
        bids = _compact_walls(
            _read_path_list("substrate.density", "output.book_walls.bids",
                            symbol, venue, sources), "book_walls.bids")
        asks = _compact_walls(
            _read_path_list("substrate.density", "output.book_walls.asks",
                            symbol, venue, sources), "book_walls.asks")
        if not bids and not asks:
            raise _ToolFailure("insufficient", "substrate.density book_walls is empty.")
        return {
            "mid": mid,
            "mid_source": mid_source,
            "book_walls": {"bids": bids, "asks": asks},
        }

    if operation == "snapshot":
        if ladders is None:
            raise _ToolFailure("insufficient", "substrate.ladders is unavailable for wall snapshot.")
        if density is None:
            raise _ToolFailure("insufficient", "substrate.density is unavailable for wall snapshot.")
        zones = _compact_zones(_read_path_list(
            "substrate.ladders", "output.ask_wall_ladder.zones",
            symbol, venue, sources, limit=params["top_n"]))
        if not zones:
            raise _ToolFailure("insufficient", "ask_wall_ladder zones are empty.")
        rungs = _compact_rungs(_read_path_list(
            "substrate.ladders", "output.fut_absorption_ladder",
            symbol, venue, sources))
        if not rungs:
            warnings.append("substrate.ladders absorption ladder is empty")
        bids = _compact_walls(
            _read_path_list("substrate.density", "output.book_walls.bids",
                            symbol, venue, sources), "book_walls.bids")
        asks = _compact_walls(
            _read_path_list("substrate.density", "output.book_walls.asks",
                            symbol, venue, sources), "book_walls.asks")
        if not bids and not asks:
            raise _ToolFailure("insufficient", "substrate.density book_walls is empty.")
        top_bids = _compact_top(_read_path_list(
            "substrate.density", "output.fut_top_density_bids",
            symbol, venue, sources))
        ask_ladder = _ask_ladder_scalars(ladders)
        keystones = _keystones_from_density(density)
        wall_migration: dict[str, Any] = {}
        try:
            wm_payload = _read_full_payload("analysis.wall_migration", symbol, venue, sources)
            wall_migration = _compact_output(
                wm_payload, _SNAPSHOT_WM_FIELDS,
                {"events": 12, "densest_clusters": 6}, warnings, "analysis.wall_migration")
        except _ToolFailure as exc:
            if exc.status == "error":
                raise
            warnings.append(f"analysis.wall_migration unavailable: {exc.reason}")
        inputs: dict[str, Any] = {
            "mid": mid,
            "mid_source": mid_source,
            "book_walls": {"bids": bids, "asks": asks},
            "ask_zones": zones,
            "absorption_ladder": rungs,
            "top_density_bids": top_bids,
            "keystones": keystones,
            "ask_ladder": ask_ladder,
            "wall_migration": wall_migration,
        }
        try:
            absorption = _fetch_absorption(symbol, venue, sources, warnings, include_events=False)
        except _ToolFailure as exc:
            if exc.status == "error":
                raise
            warnings.append(f"substrate.absorption unavailable: {exc.reason}")
            absorption = None
        if absorption is not None:
            inputs["absorption"] = absorption
        return inputs

    # context
    wm_payload = _read_full_payload("analysis.wall_migration", symbol, venue, sources)
    wall_migration = _compact_output(
        wm_payload, _WALL_MIGRATION_FIELDS,
        {"events": 12, "densest_clusters": 6, "level_absorption": 5},
        warnings, "analysis.wall_migration")
    pa_payload = _read_full_payload("analysis.path_absorption", symbol, venue, sources)
    path_absorption = _compact_output(
        pa_payload, _PATH_ABSORPTION_FIELDS,
        {"simulated_ascent": 5, "simulated_descent": 5},
        warnings, "analysis.path_absorption")
    inputs = {
        "mid": mid,
        "mid_source": mid_source,
        "keystones": _keystones_from_density(density),
        "wall_migration": wall_migration,
        "path_absorption": path_absorption,
    }
    try:
        absorption = _fetch_absorption(symbol, venue, sources, warnings, include_events=True)
    except _ToolFailure as exc:
        if exc.status == "error":
            raise
        warnings.append(f"substrate.absorption unavailable: {exc.reason}")
        absorption = None
    if absorption is not None:
        inputs["absorption"] = absorption
    return inputs


def _wall_error_json(status: str, reason: str, *, operation: str | None = None,
                     scope: dict[str, str] | None = None,
                     sources: list[dict[str, Any]] | None = None,
                     warnings: list[str] | None = None) -> str:
    payload: dict[str, Any] = {"tool": _WALL_NAME, "status": status, "reason": reason}
    if operation is not None:
        payload["operation"] = operation
    if scope is not None:
        payload["scope"] = scope
    if sources:
        payload["sources"] = sources
    if warnings:
        payload["warnings"] = warnings
    return json.dumps(payload, allow_nan=False)


def _call_wall_service(body: bytes) -> dict[str, Any]:
    try:
        calculation_url = (os.environ.get("MARKET_SCENARIO_URL") or "").strip()
        base_env = "MARKET_SCENARIO_URL" if calculation_url else _URL_ENV
        url = urlsplit(calculation_url or os.environ.get(_URL_ENV, ""))
        if (url.scheme != "http" or not url.hostname or url.port is None
                or url.username is not None or url.password is not None
                or url.path not in ("", "/") or url.query or url.fragment):
            raise _ToolFailure("error", f"The private {base_env} is not configured correctly.")
        with closing(http.client.HTTPConnection(url.hostname, url.port, timeout=8)) as conn:
            path = "/v1/market/wall" if calculation_url else "/wall"
            conn.request("POST", path, body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise _ToolFailure("error", f"The wall service returned HTTP {response.status}.")
            limit = _wall_response_limit()
            raw = response.read(limit + 1)
        if len(raw) > limit:
            raise _ToolFailure("error", "The wall service response exceeded its output limit.")
        reply = json.loads(raw)
        if not isinstance(reply, dict):
            raise _ToolFailure("error", "The wall service returned an invalid response.")
        return reply
    except _ToolFailure:
        raise
    except (OSError, http.client.HTTPException):
        raise _ToolFailure("error", "The wall service is unavailable or timed out.")
    except (ValueError, RecursionError):
        raise _ToolFailure("error", "The wall service returned an invalid response.")


def _wall_request_limit() -> int:
    try:
        value = int(os.environ.get("HERMES_WALL_REQUEST_BYTES", str(_REQUEST_BYTES)))
    except ValueError:
        return _REQUEST_BYTES
    return value if value > 0 else _REQUEST_BYTES


def _wall_response_limit() -> int:
    try:
        value = int(os.environ.get("HERMES_WALL_RESPONSE_BYTES", str(_RESPONSE_BYTES)))
    except ValueError:
        return _RESPONSE_BYTES
    return value if value > 0 else _RESPONSE_BYTES


# --- plugin registration ---------------------------------------------------


def register(ctx: Any) -> None:
    """Require a receipt issued by this process, for this CLI or gateway session and turn."""
    if not callable(getattr(ctx, "register_middleware", None)) or not callable(
        getattr(ctx, "session_surface", None)
    ):
        return  # Unverified/older Hermes: no compute tool, not an ungated fallback.

    key = secrets.token_bytes(32)
    expected: ContextVar[str | None] = ContextVar("compute_read_receipt", default=None)

    def scope_turn(*, tool_name, args, next_call, session_id="", turn_id=""):
        if (tool_name not in ("market_read", _NAME, _WALL_NAME)
                or not session_id or not turn_id
                or ctx.session_surface() not in _SURFACES):
            return next_call(args)
        scope = json.dumps(["compute-after-market-read-v1", session_id, turn_id]).encode()
        receipt = hmac.digest(key, scope, "sha256")[:16].hex()
        if tool_name == "market_read":
            reply = next_call(args)
            envelope = _qualifying_read(args, reply) if os.environ.get(_URL_ENV) else None
            return json.dumps({**envelope, _RECEIPT: receipt}) if envelope is not None else reply

        token = expected.set(receipt)
        try:
            return next_call(args)
        finally:
            expected.reset(token)

    def _receipt_ok(args: Any) -> bool:
        receipt = args.get(_RECEIPT) if isinstance(args, dict) else None
        want = expected.get()
        return not (
            want is None or not isinstance(receipt, str) or len(receipt) != len(want)
            or not receipt.isascii() or not hmac.compare_digest(receipt, want)
        )

    def handle_compute(args: dict[str, Any] | None = None, **_extra: Any) -> str:
        # Only middleware's Hermes-owned context is trusted. Tool arguments
        # cannot supply session/turn metadata and hooks cannot fail this open.
        if not _receipt_ok(args):
            return _error("Call market_read for the needed values first in this turn, then copy "
                          "compute_receipt into a separate compute call.")
        return _call_sandbox(args)

    def handle_wall(args: dict[str, Any] | None = None, **_extra: Any) -> str:
        if not _receipt_ok(args):
            return _wall_error_json(
                "error",
                "Call market_read for the needed values first in this turn, then copy "
                "compute_receipt into a separate wall_analysis call.")
        sources: dict[str, dict[str, Any]] = {}
        warnings: list[str] = []
        operation: str | None = None
        scope: dict[str, str] | None = None
        try:
            operation, symbol, venue, params = _validate_wall_args(args)
            scope = {"symbol": symbol, "venue": venue}
            inputs = _build_wall_inputs(operation, symbol, venue, params, sources, warnings)
            request = {
                "operation": operation,
                "scope": scope,
                "params": params,
                "inputs": inputs,
            }
            try:
                body = json.dumps(request, ensure_ascii=False, allow_nan=False,
                                  separators=(",", ":")).encode("utf-8")
            except (TypeError, ValueError, RecursionError):
                raise _ToolFailure("error", "Wall arguments must be finite UTF-8 JSON.")
            if len(body) > _wall_request_limit():
                raise _ToolFailure(
                    "error",
                    f"The wall analysis request exceeds {_wall_request_limit() // 1024} KiB "
                    f"({len(body)} bytes); "
                    "request a narrower band or fewer rows.")
            reply = _call_wall_service(body)
        except _ToolFailure as exc:
            return _wall_error_json(
                exc.status, exc.reason, operation=operation, scope=scope,
                sources=_finalize_sources(sources), warnings=warnings or None)

        status = reply.get("status")
        if status == "ok" and isinstance(reply.get("result"), dict):
            output = {
                "tool": _WALL_NAME,
                "status": "ok",
                "derived": True,
                "schema_version": _WALL_SCHEMA_VERSION,
                "operation": operation,
                "scope": scope,
                "sources": _finalize_sources(sources),
                "warnings": warnings,
                "result": reply["result"],
            }
            try:
                return json.dumps(output, allow_nan=False)
            except (TypeError, ValueError, RecursionError):
                return _wall_error_json(
                    "error", "The wall result must be finite JSON.",
                    operation=operation, scope=scope,
                    sources=_finalize_sources(sources), warnings=warnings or None)
        reason = reply.get("reason")
        reason = reason if isinstance(reason, str) and reason else "The wall service returned an invalid response."
        if status == "insufficient":
            return _wall_error_json(
                "insufficient", reason[:200], operation=operation, scope=scope,
                sources=_finalize_sources(sources), warnings=warnings or None)
        return _wall_error_json(
            "error", reason[:200], operation=operation, scope=scope,
            sources=_finalize_sources(sources), warnings=warnings or None)

    ctx.register_middleware("tool_execution", scope_turn)
    ctx.register_tool(name=_NAME, toolset="market_compute", schema=_SCHEMA,
                      handler=handle_compute, description=_DESCRIPTION, is_async=False,
                      requires_env=[_URL_ENV], default_platforms=_SURFACES)
    ctx.register_tool(name=_WALL_NAME, toolset="market_compute", schema=_WALL_SCHEMA,
                      handler=handle_wall, description=_WALL_DESCRIPTION, is_async=False,
                      requires_env=[_URL_ENV, "MARKET_PROBE_URL"],
                      default_platforms=_SURFACES)
