"""The read tool the interpretation runtime calls.

One tool — ``ns.read`` — shaped like the engine's own ``ns.read``: the
namespace is data, not API surface. A new projection must not require a new
tool, and the model should not have to learn a name per plane.

Two front doors, one implementation: ``probe_server`` (HTTP, what the Hermes
plugin talks to) and ``probe_cli`` (direct, for tests and operators). Both go
through :func:`dispatch`.

Discipline carried from the interaction plane:

* every response is the existing envelope —
  ``{tool, status, reason, data, null_fields, budget_receipt}``;
* a closed namespace is refused **with the declared reason** (status
  ``refused``), never silently emptied;
* ``null`` means not-provided, never zero;
* the probe reads. It never computes, never writes, never triggers a cycle.

The probe speaks only reader credentials: ``PROBE_REDIS_URL`` (the
``interpret`` ACL user) and ``READER_DATABASE_URL`` (the ``interpret_ro``
role), without falling back to the worker's store URLs.
The agent's container holds neither.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any

from market_service.interaction_plane.budgets import TOOLRESULT_INLINE_LIMIT, list_cap
from market_service.interaction_plane import parsing
from market_service.runtime import history, read_paths, surface
from market_service.runtime.redis_store import NAMESPACES, RedisRuntimeStore
from market_service.runtime.scope import (
    DEFAULT_SYMBOL,
    DEFAULT_VENUE,
    normalize_venue,
)

TOOL_NAMES: tuple[str, ...] = ("ns.read",)

DEFAULT_COUNT = 5
MAX_COUNT = 50
DEFAULT_PATH_COUNT = 20
DEFAULT_MANIFEST_COUNT = 20
MAX_OFFSET = 200
#: Highest absolute entry index reachable in one read: a page may start at
#: ``MAX_OFFSET`` and contain up to ``MAX_COUNT`` entries.
MAX_PATH_INDEX = MAX_OFFSET + MAX_COUNT - 1

_MAX_STRING = 120
_HISTORY_MAX_FIELDS = 24
_PROJECTION_DISPLAY_LIMIT = 20
# Leave room for the envelope wrapper, namespace metadata and the projection
# summary so a bounded view never collapses to an uncitable preview.
_VIEW_CHAR_BUDGET = max(1_500, TOOLRESULT_INLINE_LIMIT - 2_000)
_PATH_CHAR_BUDGET = _VIEW_CHAR_BUDGET
_ENVELOPE_OMISSION = "__envelope__"
_MODES = ("view", "manifest", "full", "describe")
_SIMPLE_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class PathError(ValueError):
    """A path cannot be parsed or does not resolve inside the read value."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.reason = message

_store: RedisRuntimeStore | None = None


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def open_store() -> RedisRuntimeStore:
    """Build the store with an explicit reader URL; never use the writer URL."""
    url = (os.environ.get("PROBE_REDIS_URL") or "").strip()
    if not url:
        raise RuntimeError("PROBE_REDIS_URL is not set — Redis reader credentials are required")
    return RedisRuntimeStore(
        url,
        os.environ.get("REDIS_KEY_PREFIX", "marketflow"),
        int(os.environ.get("REDIS_STREAM_MAXLEN", "1200")),
        reader=True,
    )


def get_store() -> RedisRuntimeStore:
    """Process-wide store; redis-py reconnects on its own after a restart."""
    global _store
    if _store is None:
        _store = open_store()
    return _store


async def close_store() -> None:
    global _store
    if _store is not None:
        await _store.close()
        _store = None


# ---------------------------------------------------------------------------
# Projection helpers
# ---------------------------------------------------------------------------

def _leaf(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = value if isinstance(value, str) else str(value)
    if len(text) > _MAX_STRING:
        return text[: _MAX_STRING - 1] + "…"
    return text


def _leaf_truncates(value: Any) -> bool:
    if value is None or isinstance(value, (int, float, bool)):
        return False
    text = value if isinstance(value, str) else str(value)
    return len(text) > _MAX_STRING


def scalars(
    payload: Any, *, max_fields: int = _HISTORY_MAX_FIELDS, depth: int = 2,
) -> dict[str, Any]:
    """Flatten a payload to bounded scalars. Lists become a count, not a dump."""
    out: dict[str, Any] = {}
    if not isinstance(payload, dict):
        if isinstance(payload, list):
            return {"__list__": f"{len(payload)} items"}
        return {"__value__": _leaf(payload)}

    def walk(node: dict[str, Any], prefix: str, remaining: int) -> None:
        for key, value in node.items():
            if len(out) >= max_fields:
                return
            path = f"{prefix}{key}"
            if isinstance(value, dict):
                if remaining > 0:
                    walk(value, f"{path}.", remaining - 1)
                else:
                    out[path] = "{…}"
            elif isinstance(value, (list, tuple)):
                out[path] = f"[{len(value)} items]"
            else:
                out[path] = _leaf(value)

    walk(payload, "", depth)
    return out


def project(
    payload: Any, *, max_fields: int = 48, depth: int = 3,
    max_chars: int | None = None, withheld: list[str] | None = None,
    truncated: list[str] | None = None,
) -> tuple[Any, list[str]]:
    """Bounded view that never starves a top-level field.

    Depth 0 is **prioritised**: every top-level scalar is considered before
    any nesting spends the budget. The old flattener spent its budget
    depth-first, so a big nested record (an engine `run_record`, a 1 000-level
    book) pushed later top-level fields out of frame — and the model, seeing
    them absent, concluded the payload did not carry them. A view may be
    partial; it may not silently be wrong about shape.

    Returns ``(view, omitted)`` where *omitted* names the dict paths that did
    not fit (or the empty-dict marker could not be shown). Empty ``omitted``
    means nothing was cut from the view. ``max_chars`` bounds the serialized
    size of the view as well as ``max_fields`` bounds its width.

    ``withheld`` (optional sink) collects paths of non-empty arrays that the
    view summarised as ``[N items]``. The array values were not cut by the
    budget, but the caller should know they are not in the scalar view; use
    ``mode="manifest"`` or ``path=...`` to read them.

    ``truncated`` (optional sink) collects paths of scalar strings whose
    displayed leaf was shortened with ``…``. The field is present, but its
    value is not complete.
    """
    if not isinstance(payload, dict):
        return _scalars_flat(payload), []

    view: dict[str, Any] = {}
    omitted: list[str] = []
    nested: list[tuple[str, dict[str, Any]]] = []
    used = 0

    def cost(path: str, value: Any) -> int:
        try:
            return (
                len(json.dumps(path, ensure_ascii=False, default=str))
                + len(json.dumps(value, ensure_ascii=False, default=str))
                + 4  # ": ", separator and braces contribution
            )
        except Exception:  # noqa: BLE001 — projection must not fail on a value
            return len(str(path)) + len(str(value)) + 4

    def can_add(path: str, value: Any) -> bool:
        if len(view) >= max_fields:
            return False
        if max_chars is not None and used + cost(path, value) > max_chars:
            return False
        return True

    def add(path: str, value: Any) -> None:
        nonlocal used
        view[path] = value
        used += cost(path, value)

    def exhausted() -> bool:
        if len(view) >= max_fields:
            return True
        return max_chars is not None and used >= max_chars

    def walk(node: dict[str, Any], prefix: str, remaining: int) -> None:
        for child_key, child_value in node.items():
            path = _join_key(prefix, child_key)
            if isinstance(child_value, dict):
                if not child_value:
                    if can_add(path, "{}"):
                        add(path, "{}")
                    else:
                        omitted.append(path)
                elif remaining > 0:
                    if exhausted():
                        omitted.append(path)
                    else:
                        walk(child_value, path, remaining - 1)
                else:
                    omitted.append(path)
            elif isinstance(child_value, (list, tuple)):
                marker = f"[{len(child_value)} items]"
                if can_add(path, marker):
                    add(path, marker)
                    if child_value and withheld is not None:
                        withheld.append(path)
                else:
                    omitted.append(path)
            else:
                leaf = _leaf(child_value)
                if can_add(path, leaf):
                    add(path, leaf)
                    if truncated is not None and _leaf_truncates(child_value):
                        truncated.append(path)
                else:
                    omitted.append(path)

    # Pass 1 — every depth-0 scalar is considered before any nesting.
    for key, value in payload.items():
        path = _join_key("", key)
        if isinstance(value, dict):
            if not value:
                if can_add(path, "{}"):
                    add(path, "{}")
                else:
                    omitted.append(path)
            else:
                nested.append((path, value))
        elif isinstance(value, (list, tuple)):
            marker = f"[{len(value)} items]"
            if can_add(path, marker):
                add(path, marker)
                if value and withheld is not None:
                    withheld.append(path)
            else:
                omitted.append(path)
        else:
            leaf = _leaf(value)
            if can_add(path, leaf):
                add(path, leaf)
                if truncated is not None and _leaf_truncates(value):
                    truncated.append(path)
            else:
                omitted.append(path)

    # Pass 2 — nesting, only with what is left. The computed ``output`` is
    # the evidence; wake triggers and provenance are metadata and must never
    # starve it out of the view (large_print's per-print trigger predicate
    # map alone can fill the whole field budget). Stable order is preserved
    # within each priority group.
    nested.sort(key=lambda item: 0 if item[0] == "output" else 1)
    for path, value in nested:
        if exhausted():
            omitted.append(path)
            continue
        walk(value, path, depth - 1)

    return view, omitted


def _scalars_flat(payload: Any) -> dict[str, Any]:
    if isinstance(payload, list):
        return {"__list__": f"{len(payload)} items"}
    return {"__value__": _leaf(payload)}


def _shown_count(payload: Any) -> int:
    """Number of flattened fields (or entries) present in a returned payload."""
    if isinstance(payload, dict):
        return len(payload)
    if isinstance(payload, list):
        return sum(len(item) if isinstance(item, dict) else 1 for item in payload)
    return 1


def _projection_summary(
    omitted: list[str], shown: int,
    withheld_arrays: list[str] | None = None,
    truncated_values: list[str] | None = None,
) -> dict[str, Any]:
    withheld = list(withheld_arrays or [])
    truncated = list(truncated_values or [])
    return {
        "complete": not omitted and not withheld and not truncated,
        "shown": shown,
        "omitted": omitted[:_PROJECTION_DISPLAY_LIMIT],
        "omitted_count": len(omitted),
        "withheld_arrays": withheld[:_PROJECTION_DISPLAY_LIMIT],
        "withheld_arrays_count": len(withheld),
        "truncated_values": truncated[:_PROJECTION_DISPLAY_LIMIT],
        "truncated_values_count": len(truncated),
    }


def _age_ms(payload: Any) -> int | None:
    """Read-time age from whichever timestamp the plane publishes."""
    if isinstance(payload, list):
        payload = payload[0] if payload and isinstance(payload[0], dict) else None
    if not isinstance(payload, dict):
        return None
    for key in (
        "computed_at_ms", "observed_at_ms", "updated_at_ms", "generated_at_ms",
        "generated_at", "received_ts_ms", "exchange_ts_ms",
        "captured_at_ms", "window_end_ms", "computed_at", "observed_at",
        "captured_at",
    ):
        value = payload.get(key)
        if value is not None:
            age = read_paths._age_ms(value)
            if age is not None:
                return age
    return None


def _ids(template: str, symbol: str, venue: str) -> dict[str, Any]:
    ids: dict[str, Any] = {}
    if "{symbol}" in template:
        ids["symbol"] = symbol
    if "{venue}" in template:
        ids["venue"] = venue
    return ids


def _symbol(value: Any) -> str:
    return (str(value).strip().upper() if value else "") or DEFAULT_SYMBOL


def _venue(value: Any) -> str:
    text = (str(value).strip().lower() if value else "") or DEFAULT_VENUE
    # Resolve the frozen alias vocabulary (perps -> futures) before any key
    # or filter is built, so one request cannot read Redis under the
    # canonical venue and filter Postgres under the alias. Unknown tokens
    # keep their legacy lowercase pass-through.
    try:
        return normalize_venue(text)
    except ValueError:
        return text


def _count(value: Any, default: int = DEFAULT_COUNT) -> int:
    try:
        return max(1, min(int(value), MAX_COUNT))
    except (TypeError, ValueError):
        return default


def _offset(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = 0
    return max(0, min(parsed, MAX_OFFSET))


# ---------------------------------------------------------------------------
# Path / manifest helpers
# ---------------------------------------------------------------------------

def _join_key(prefix: str, key: Any) -> str:
    text = str(key)
    if _SIMPLE_KEY.match(text):
        return f"{prefix}.{text}" if prefix else text
    encoded = json.dumps(text, ensure_ascii=False)
    return f"{prefix}[{encoded}]" if prefix else f"[{encoded}]"


def _join_index(prefix: str, index: int) -> str:
    return f"{prefix}[{index}]" if prefix else f"[{index}]"


def _prefix_path(base: str, rel: str) -> str:
    """Attach a project()-style relative path to a canonical base path."""
    if not base:
        return rel
    if not rel:
        return base
    return f"{base}{rel}" if rel.startswith("[") else f"{base}.{rel}"


def _parse_path(path: str) -> list[int | str]:
    """Parse dot/bracket path into key (str) and index (int) tokens.

    Simple keys use ``a.b``; keys containing dots/spaces/etc use
    ``a["key.with.dots"]``; list items use ``a[0]``. The manifest always
    emits canonical paths in this form, so a model can copy a path verbatim.
    """
    text = (path or "").strip()
    if not text:
        return []
    tokens: list[int | str] = []
    i, n = 0, len(text)
    decoder = json.JSONDecoder()
    while i < n:
        ch = text[i]
        if ch == ".":
            raise PathError(f"unexpected '.' at position {i} in path {text!r}")
        if ch == "[":
            i += 1
            while i < n and text[i].isspace():
                i += 1
            if i >= n:
                raise PathError(f"unterminated '[' in path {text!r}")
            if text[i] in ('"', "'"):
                quote = text[i]
                if quote == '"':
                    try:
                        key, end = decoder.raw_decode(text, i)
                    except Exception as exc:  # noqa: BLE001
                        raise PathError(f"invalid quoted key in path {text!r}: {exc}") from exc
                else:
                    j = i + 1
                    pieces: list[str] = []
                    while j < n and text[j] != "'":
                        if text[j] == "\\" and j + 1 < n:
                            pieces.append(text[j + 1])
                            j += 2
                        else:
                            pieces.append(text[j])
                            j += 1
                    if j >= n:
                        raise PathError(f"unterminated quoted key in path {text!r}")
                    key, end = "".join(pieces), j + 1
                i = end
                while i < n and text[i].isspace():
                    i += 1
                if i >= n or text[i] != "]":
                    raise PathError(f"expected ']' after key in path {text!r}")
                tokens.append(str(key))
                i += 1
            else:
                j = i
                while j < n and text[j].isdigit():
                    j += 1
                if j == i:
                    raise PathError(f"expected list index or quoted key at position {i} in {text!r}")
                index = int(text[i:j])
                i = j
                while i < n and text[i].isspace():
                    i += 1
                if i >= n or text[i] != "]":
                    raise PathError(f"expected ']' after index in path {text!r}")
                tokens.append(index)
                i += 1
        else:
            j = i
            while j < n and text[j] not in ".[":
                j += 1
            key = text[i:j]
            if not key:
                raise PathError(f"empty key at position {i} in path {text!r}")
            tokens.append(key)
            i = j
        if i < n:
            if text[i] == ".":
                i += 1
                if i >= n:
                    raise PathError(f"path {text!r} ends with '.'")
            elif text[i] != "[":
                raise PathError(f"unexpected character {text[i]!r} at position {i} in {text!r}")
    return tokens


def _canonical_path(tokens: list[int | str], *, prefix: str = "") -> str:
    out = prefix
    for token in tokens:
        out = _join_index(out, token) if isinstance(token, int) else _join_key(out, token)
    return out


def _resolve_path(root: Any, tokens: list[int | str]) -> Any:
    node = root
    walked: list[int | str] = []
    for token in tokens:
        if isinstance(token, int):
            if not isinstance(node, (list, tuple)):
                expected = "a list" if isinstance(node, list) else type(node).__name__
                raise PathError(
                    f"path {_canonical_path(walked)!r} is {expected}; "
                    f"cannot index [{token}]")
            if token < 0 or token >= len(node):
                raise PathError(
                    f"index [{token}] out of range at "
                    f"{_canonical_path(walked) or '<root>'!r} (length {len(node)})")
            node = node[token]
        else:
            if not isinstance(node, dict):
                raise PathError(
                    f"path {_canonical_path(walked) or '<root>'!r} is "
                    f"{type(node).__name__}; cannot read key {token!r}")
            if token not in node:
                keys = sorted(str(k) for k in node.keys())
                shown = ", ".join(keys[:12]) + (" …" if len(keys) > 12 else "")
                raise PathError(
                    f"key {token!r} not found at "
                    f"{_canonical_path(walked) or '<root>'!r}; available: {shown}")
            node = node[token]
        walked.append(token)
    return node


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:  # noqa: BLE001
        return len(str(value))


def _slice_meta(
    path: str, total: int | None, offset: int, count: int,
    returned: int, *, has_more: bool | None = None,
) -> dict[str, Any]:
    if has_more is None:
        if total is None:
            has_more = returned >= count and returned > 0
        else:
            has_more = offset + returned < total
    next_offset = offset + returned if has_more else None
    capped = False
    if next_offset is not None and next_offset > MAX_OFFSET:
        # The offset parameter is bounded; never advertise a next_offset the
        # probe cannot serve (that would trap a paging caller in a loop).
        has_more = False
        next_offset = None
        capped = True
    return {
        "path": path,
        "total": total,
        "offset": offset,
        "count": count,
        "returned": returned,
        "has_more": bool(has_more),
        "next_offset": next_offset,
        "capped": capped,
    }


def _scalar_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return type(value).__name__


def _describe_node(path: str, value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return {"path": path, "kind": "dict", "size": len(value)}
    if isinstance(value, (list, tuple)):
        desc: dict[str, Any] = {
            "path": path, "kind": "list", "length": len(value),
            "length_known": True,
        }
        if value:
            first = value[0]
            if isinstance(first, dict):
                desc["item_kind"] = "dict"
                desc["item_keys"] = sorted(str(k) for k in first.keys())[:20]
            elif isinstance(first, (list, tuple)):
                desc["item_kind"] = "list"
                desc["item_length"] = len(first)
            else:
                desc["item_kind"] = _scalar_type(first)
        else:
            desc["item_kind"] = None
        return desc
    desc = {
        "path": path,
        "kind": "scalar",
        "type": _scalar_type(value),
        "value": _leaf(value),
    }
    if _leaf_truncates(value):
        desc["value_truncated"] = True
    return desc


def _manifest_node(
    value: Any, path: str, *, offset: int, count: int,
    total_override: int | None = None, length_known: bool = True,
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    """Build one manifest level (immediate children only) plus slice meta."""
    if isinstance(value, dict):
        total = len(value)
        items_all = list(value.items())
        page = items_all[offset:offset + count]
        children = [
            _describe_node(_join_key(path, key), child)
            for key, child in page
        ]
        meta_slice = _slice_meta(path, total, offset, count, len(children))
        node = {
            "path": path, "kind": "dict", "size": total,
            "children": children,
        }
        return node, (meta_slice if total > count or offset else None), []
    if isinstance(value, (list, tuple)):
        total = (
            total_override if total_override is not None
            else (len(value) if length_known else None)
        )
        page = list(enumerate(value))[offset:offset + count]
        children = [
            _describe_node(_join_index(path, idx), child)
            for idx, child in page
        ]
        meta_slice = _slice_meta(path, total, offset, count, len(children))
        node = {
            "path": path, "kind": "list", "length": total,
            "length_known": total is not None,
            "children": children,
        }
        return node, meta_slice, []
    node = {
        "path": path, "kind": "scalar", "type": _scalar_type(value),
        "value": _leaf(value),
    }
    if _leaf_truncates(value):
        node["value_truncated"] = True
    return node, None, []


def _envelope(
    tool: str, data: Any, *, segment: str, mode: str,
    status: str = "ok", reason: str | None = None,
) -> dict[str, Any]:
    # Sanitise once, here: live payloads carry NaN/Inf and Decimal, and both
    # front doors (HTTP and CLI) must emit strictly valid JSON.
    safe_data = read_paths.json_safe(data)
    projection = safe_data.get("projection") if isinstance(safe_data, dict) else None
    envelope = parsing.wrap_result(
        tool, safe_data, segment=segment, mode=mode,
        status=status, reason=reason, enforce_list_cap=False)
    # A read's projection is the truth about cut-offs. If the envelope itself
    # had to truncate the data, preserve the marker instead of losing it.
    if isinstance(projection, dict):
        wrapped = envelope.get("data")
        receipt = envelope.get("budget_receipt") or {}
        if isinstance(wrapped, dict) and (
            wrapped.get("_truncated") or receipt.get("truncated")
        ):
            wrapped["projection"] = _mark_projection_truncated(projection)
    return envelope


def _mark_projection_truncated(
    projection: dict[str, Any], marker: str = _ENVELOPE_OMISSION,
) -> dict[str, Any]:
    omitted = list(projection.get("omitted") or [])
    count = int(projection.get("omitted_count") or len(omitted))
    if marker not in omitted:
        omitted.append(marker)
        count += 1
    return {
        **projection,
        "complete": False,
        "omitted": omitted[:_PROJECTION_DISPLAY_LIMIT],
        "omitted_count": count,
    }


def _error(reason: str, *, data: Any | None = None) -> dict[str, Any]:
    return _envelope(
        "ns.read", data if data is not None else {}, segment="control",
        mode="compact", status="error", reason=reason)


def _project_view(
    payload: Any, *, max_fields: int, depth: int, max_chars: int,
) -> tuple[dict[str, Any], list[str], list[str], list[str]]:
    withheld: list[str] = []
    truncated: list[str] = []
    view, omitted = project(
        payload, max_fields=max_fields, depth=depth, max_chars=max_chars,
        withheld=withheld, truncated=truncated)
    return view, omitted, withheld, truncated


def _path_error_envelope(name: str, path: str, reason: str) -> dict[str, Any]:
    return _envelope(
        "ns.read",
        {"namespace": name, "path": path, "invalid_path": True},
        segment="control", mode="compact", status="error", reason=reason)


def _bounded_path_value(
    value: Any, *, base_path: str, count: int, offset: int,
    budget: int = _PATH_CHAR_BUDGET,
) -> tuple[Any, list[str], list[str], list[str], dict[str, Any] | None, str | None]:
    """Return the addressed node (or list slice) within one response budget."""
    value = read_paths.json_safe(value)
    if isinstance(value, list):
        total = len(value)
        start = min(offset, total)
        take = min(count, total - start)
        # Shrink the page until it fits the response budget.
        while take > 1 and _json_size(value[start:start + take]) > budget:
            take = max(1, take // 2)
        sliced = value[start:start + take]
        omitted: list[str] = []
        withheld: list[str] = []
        truncated: list[str] = []
        if sliced and _json_size(sliced) > budget:
            # A single item is itself too large: project it so the model can
            # see its scalar shape and drill further via path.
            item = sliced[0]
            item_path = _join_index(base_path, start)
            if isinstance(item, (list, tuple)):
                sliced = [{"__list__": f"{len(item)} items"}]
                if item:
                    withheld.append(item_path)
            else:
                view, item_omitted, item_withheld, item_truncated = _project_view(
                    item, max_fields=48, depth=3, max_chars=max(500, budget - 300))
                sliced = [view]
                omitted = [_prefix_path(item_path, p) for p in item_omitted]
                withheld = [_prefix_path(item_path, p) for p in item_withheld]
                truncated = [_prefix_path(item_path, p) for p in item_truncated]
                if not isinstance(item, dict) and _leaf_truncates(item):
                    truncated.append(item_path)
        meta = _slice_meta(base_path, total, offset, count, len(sliced))
        return sliced, omitted, withheld, truncated, meta, None
    if isinstance(value, dict):
        if _json_size(value) <= budget:
            return value, [], [], [], None, None
        view, omitted, withheld, truncated = _project_view(
            value, max_fields=48, depth=3, max_chars=budget)
        return (
            view,
            [_prefix_path(base_path, p) for p in omitted],
            [_prefix_path(base_path, p) for p in withheld],
            [_prefix_path(base_path, p) for p in truncated],
            None,
            "target is larger than one response; read a child path or mode=manifest",
        )
    if _json_size(value) <= budget:
        return value, [], [], [], None, None
    # Very large scalar: truncate explicitly instead of collapsing the envelope.
    text = value if isinstance(value, str) else str(value)
    return text[: budget - 1] + "…", [base_path or "<value>"], [], [], None, None


def _bound_list_page(
    items: list[Any], *, base_path: str, absolute_offset: int,
    budget: int = _PATH_CHAR_BUDGET,
) -> tuple[list[Any], list[str], list[str], list[str]]:
    """Bound a page already fetched at ``absolute_offset``."""
    items = read_paths.json_safe(list(items))
    if not items:
        return [], [], [], []
    take = len(items)
    while take > 1 and _json_size(items[:take]) > budget:
        take = max(1, take // 2)
    sliced = items[:take]
    omitted: list[str] = []
    withheld: list[str] = []
    truncated: list[str] = []
    if sliced and _json_size(sliced) > budget:
        item = sliced[0]
        item_path = _join_index(base_path, absolute_offset)
        if isinstance(item, (list, tuple)):
            sliced = [{"__list__": f"{len(item)} items"}]
            if item:
                withheld.append(item_path)
        else:
            view, item_omitted, item_withheld, item_truncated = _project_view(
                item, max_fields=48, depth=3, max_chars=max(500, budget - 300))
            sliced = [view]
            omitted = [_prefix_path(item_path, p) for p in item_omitted]
            withheld = [_prefix_path(item_path, p) for p in item_withheld]
            truncated = [_prefix_path(item_path, p) for p in item_truncated]
            if not isinstance(item, dict) and _leaf_truncates(item):
                truncated.append(item_path)
    return sliced, omitted, withheld, truncated


def _trim_manifest_node(
    node: dict[str, Any], meta: dict[str, Any] | None,
    *, path: str, offset: int, count: int,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Keep a manifest level inside the response budget without lying."""
    if _json_size(node) <= _PATH_CHAR_BUDGET:
        return node, meta
    children = list(node.get("children") or [])
    trimmed = False
    while children:
        candidate = {**node, "children": children}
        if trimmed:
            candidate["page_truncated"] = True
        if _json_size(candidate) <= _PATH_CHAR_BUDGET:
            break
        children.pop()
        trimmed = True
    node = {**node, "children": children}
    if trimmed:
        node["page_truncated"] = True
    kind = node.get("kind")
    if kind == "dict":
        total = int(node.get("size") or 0)
    elif node.get("length_known"):
        total = node.get("length")
        total = int(total) if total is not None else None
    else:
        total = None
    if total is not None:
        has_more = bool(children) and offset + len(children) < total
    else:
        has_more = bool(children) and bool(meta and meta.get("has_more"))
    meta = _slice_meta(
        path, total, offset, count, len(children), has_more=has_more)
    if trimmed and not children and total is not None and offset < total:
        # Even one child exceeded the response budget. Never advertise the
        # same offset as ``next_offset`` (that is a guaranteed loop); mark the
        # page as capped and let the model drill into a narrower path.
        meta = {**meta, "has_more": True, "next_offset": None, "capped": True}
    return node, meta


def _manifest_projection(manifest: dict[str, Any]) -> dict[str, Any]:
    children = manifest.get("children") or []
    truncated = [
        child["path"] for child in children
        if isinstance(child, dict) and child.get("value_truncated")
        and isinstance(child.get("path"), str)
    ]
    if (manifest.get("value_truncated")
            and isinstance(manifest.get("path"), str)
            and manifest["path"]):
        truncated.append(manifest["path"])
    omitted = ["__manifest__"] if manifest.get("page_truncated") else []
    return _projection_summary(omitted, len(children), [], truncated)


def _bounded_manifest(
    value: Any, path: str, *, offset: int, count: int,
    total_override: int | None = None, length_known: bool = True,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    node, meta, _ = _manifest_node(
        value, path, offset=offset, count=count,
        total_override=total_override, length_known=length_known)
    if isinstance(value, (dict, list, tuple)):
        node, meta = _trim_manifest_node(
            node, meta, path=path, offset=offset, count=count)
    return node, meta


def _normalize_fields(value: Any) -> list[str] | None:
    """Normalize the optional ``fields`` selector; None means invalid."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = list(value)
    else:
        return None
    fields: list[str] = []
    for item in values:
        text = str(item).strip()
        if text and text not in fields:
            fields.append(text)
    if len(fields) > 20:
        return None
    return fields


def _select_fields(
    root: Any,
    fields: list[str],
    *,
    budget: int = _VIEW_CHAR_BUDGET,
) -> tuple[dict[str, Any], list[str], list[str], list[str]]:
    """Resolve exact canonical paths into one bounded, citable map.

    The selector is intentionally all-or-nothing: a missing or malformed
    path raises ``PathError`` rather than silently returning a partial map
    the model could mistake for complete.
    """
    parsed: list[tuple[str, Any]] = []
    for raw in fields:
        tokens = _parse_path(raw)
        parsed.append((_canonical_path(tokens), _resolve_path(root, tokens)))

    per_field = max(300, budget // max(1, len(parsed)))
    selected: dict[str, Any] = {}
    omitted: list[str] = []
    withheld: list[str] = []
    truncated: list[str] = []
    for path, value in parsed:
        value = read_paths.json_safe(value)
        if isinstance(value, dict):
            if _json_size(value) <= per_field:
                selected[path] = value
            else:
                view, field_omitted, field_withheld, field_truncated = _project_view(
                    value, max_fields=48, depth=3, max_chars=per_field)
                selected[path] = view
                omitted.extend(_prefix_path(path, p) for p in field_omitted)
                withheld.extend(_prefix_path(path, p) for p in field_withheld)
                truncated.extend(_prefix_path(path, p) for p in field_truncated)
        elif isinstance(value, (list, tuple)):
            if _json_size(value) <= per_field:
                selected[path] = list(value)
            else:
                selected[path] = f"[{len(value)} items]"
                if value:
                    withheld.append(path)
        else:
            if _json_size(value) <= per_field:
                selected[path] = _leaf(value)
                if _leaf_truncates(value):
                    truncated.append(path)
            else:
                text = value if isinstance(value, str) else str(value)
                selected[path] = text[: max(1, per_field - 1)] + "…"
                omitted.append(path)
    return selected, omitted, withheld, truncated


def _namespace_info(name: str) -> dict[str, Any] | None:
    return surface.describe_namespace(name)


def _attach_namespace_info(envelope: dict[str, Any], name: str) -> dict[str, Any]:
    """Add static declaration metadata to a successful read's data."""
    info = _namespace_info(name)
    if info and isinstance(envelope.get("data"), dict):
        envelope["data"]["namespace_info"] = info
    return envelope


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------

def surface_payload() -> dict[str, Any]:
    """The declaration as maps, not lists.

    A 49-entry list trips the segment's list cap and comes back as a
    ``__truncated__`` envelope — the one response that must never be
    partial. Maps carry the same information and are not capped.
    """
    return {
        "version": surface.SURFACE_VERSION,
        "redis": {
            "readable": {ns.id: ns.kind for ns in surface.readable_redis_namespaces()},
            "closed": {item["id"]: item["reason"]
                       for item in surface.closed_redis_namespaces()},
        },
        "postgres": {
            "readable": {series: table for series, table, _ in surface.READABLE_POSTGRES},
            "closed": {table: reason for table, reason in surface.CLOSED_POSTGRES},
        },
        "unclassified": surface.validate(),
    }


def surface_envelope() -> dict[str, Any]:
    """Operator HTTP /surface response — not a model-callable namespace."""
    return _envelope(
        "surface", surface_payload(), segment="control", mode="compact")


async def _read_postgres_series(
    fetch: Any, count_fn: Any, name: str, sym: str, ven: str, substrate: Any,
    *, limit: int, off: int, requested_mode: str,
    path_tokens: list[int | str], path_text: str,
) -> dict[str, Any]:
    def _base(tokens: list[int | str]) -> str:
        return _canonical_path(tokens, prefix="rows")

    rel = list(path_tokens)
    if rel and rel[0] == "rows":
        rel = rel[1:]

    async def _call(rows_limit: int, rows_offset: int) -> list[Any]:
        rows = await fetch(
            name, sym, venue=ven, substrate=substrate,
            limit=rows_limit, offset=rows_offset)
        return list(rows or [])

    async def _total() -> int | None:
        if count_fn is None:
            return None
        try:
            return int(await asyncio.wait_for(
                count_fn(name, sym, venue=ven, substrate=substrate),
                timeout=2.0))
        except Exception:  # noqa: BLE001 — length is best-effort metadata
            return None

    def _empty_data(*, mode: str, path: str | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {
            "namespace": name, "source": "postgres-durable",
            "symbol": sym, "venue": ven, "substrate": substrate,
            "limit": limit, "mode": mode, "rows": [],
            "projection": _projection_summary([], 0, []),
        }
        if path is not None:
            data["path"] = path
        return data

    def _root_manifest(rows: list[Any], total: int | None) -> tuple[dict[str, Any], dict[str, Any]]:
        children = [
            _describe_node(_join_index("rows", off + index), row)
            for index, row in enumerate(rows)
        ]
        node = {
            "path": "rows", "kind": "list", "length": total,
            "length_known": total is not None, "children": children,
        }
        meta = _slice_meta(
            "rows", total, off, limit, len(children),
            has_more=(bool(rows) and len(rows) >= limit) if total is None else None)
        return _trim_manifest_node(
            node, meta, path="rows", offset=off, count=limit)

    if requested_mode == "manifest":
        if not rel:
            rows = await _call(limit, off)
            total = await _total()
            manifest, meta = _root_manifest(rows, total)
            data: dict[str, Any] = {
                "namespace": name, "source": "postgres-durable",
                "symbol": sym, "venue": ven, "substrate": substrate,
                "limit": limit, "mode": "manifest", "offset": off,
                "path": "rows", "manifest": manifest, "slice": meta,
                "projection": _manifest_projection(manifest),
            }
            return _envelope(
                "ns.read", data, segment="history", mode="snapshot",
                status="ok" if rows else "empty",
                reason=None if rows else (
                    "no rows at this offset"
                    if total is not None and off >= total
                    else "the series holds nothing for this identity"))
        if not isinstance(rel[0], int):
            raise PathError(
                "series root is a list of rows; use rows[0] or [0] to select a row")
        idx = rel[0]
        # A legal last page (offset <= MAX_OFFSET, count <= MAX_COUNT) can
        # advertise rows[MAX_PATH_INDEX]; the drill-down must be able to
        # follow every path the manifest emits (same rule as streams).
        if idx > MAX_PATH_INDEX:
            raise PathError(
                f"row index [{idx}] exceeds the readable row index cap "
                f"({MAX_PATH_INDEX}); page with offset instead")
        base = _base(rel)
        rows = await _call(1, idx)
        if not rows:
            return _envelope(
                "ns.read", _empty_data(mode="manifest", path=base),
                segment="history", mode="snapshot", status="empty",
                reason="the series holds nothing for this identity")
        node = _resolve_path(rows[0], rel[1:])
        manifest, meta = _bounded_manifest(
            node, base, offset=off, count=limit)
        data = {
            "namespace": name, "source": "postgres-durable",
            "symbol": sym, "venue": ven, "substrate": substrate,
            "limit": limit, "mode": "manifest", "path": base,
            "manifest": manifest,
            "projection": _manifest_projection(manifest),
        }
        if meta is not None:
            data["slice"] = meta
        return _envelope(
            "ns.read", data, segment="history", mode="snapshot", status="ok")

    if path_tokens:
        if not rel:
            base = _base([])
            rows = await _call(limit, off)
            total = await _total()
            omitted: list[str] = []
            withheld: list[str] = []
            truncated: list[str] = []
            if requested_mode == "full":
                payload: Any = read_paths.json_safe(rows)
            else:
                payload, omitted, withheld, truncated = _bound_list_page(
                    rows, base_path=base, absolute_offset=off)
            meta = _slice_meta(
                base, total, off, limit, len(payload),
                has_more=(bool(payload) and len(payload) >= limit)
                if total is None else None)
            data = {
                "namespace": name, "source": "postgres-durable",
                "symbol": sym, "venue": ven, "substrate": substrate,
                "limit": limit, "mode": requested_mode, "offset": off,
                "path": base, "payload": payload, "slice": meta,
                "projection": _projection_summary(
                    omitted, _shown_count(payload), withheld, truncated),
            }
            return _envelope(
                "ns.read", data, segment="history", mode="snapshot",
                status="ok" if payload else "empty",
                reason=None if payload else "the series holds nothing for this identity")
        if not isinstance(rel[0], int):
            raise PathError(
                "series root is a list of rows; use rows[0] or [0] to select a row")
        idx = rel[0]
        # A legal last page (offset <= MAX_OFFSET, count <= MAX_COUNT) can
        # advertise rows[MAX_PATH_INDEX]; the drill-down must be able to
        # follow every path the manifest emits (same rule as streams).
        if idx > MAX_PATH_INDEX:
            raise PathError(
                f"row index [{idx}] exceeds the readable row index cap "
                f"({MAX_PATH_INDEX}); page with offset instead")
        base = _base(rel)
        rows = await _call(1, idx)
        if not rows:
            return _envelope(
                "ns.read", _empty_data(mode=requested_mode, path=base),
                segment="history", mode="snapshot", status="empty",
                reason="the series holds nothing for this identity")
        node = _resolve_path(rows[0], rel[1:])
        payload, omitted, withheld, truncated, meta, hint = _bounded_path_value(
            node, base_path=base, count=limit, offset=off)
        data = {
            "namespace": name, "source": "postgres-durable",
            "symbol": sym, "venue": ven, "substrate": substrate,
            "limit": limit, "mode": requested_mode, "path": base,
            "payload": payload,
            "projection": _projection_summary(
                omitted, _shown_count(payload), withheld, truncated),
        }
        if meta is not None:
            data["slice"] = meta
        if hint:
            data["hint"] = hint
        return _envelope(
            "ns.read", data, segment="history", mode="snapshot", status="ok")

    try:
        rows = await _call(limit, off)
    except Exception as exc:  # noqa: BLE001 — surfaced as a finding
        return _envelope(
            "ns.read",
            {**_empty_data(mode=requested_mode), "offset": off},
            segment="history", mode="snapshot",
            status="error", reason=f"{type(exc).__name__}: {exc}")

    omitted = []
    withheld = []
    truncated = []
    if requested_mode == "full":
        payload_rows: list[Any] = read_paths.json_safe(rows)
    else:
        per_row_chars = max(
            120, (_VIEW_CHAR_BUDGET - 100) // max(1, len(rows)))
        projected: list[Any] = []
        for index, row in enumerate(rows):
            row_view, row_omitted, row_withheld, row_truncated = _project_view(
                row, max_fields=_HISTORY_MAX_FIELDS, depth=2,
                max_chars=per_row_chars)
            projected.append(row_view)
            row_path = f"rows[{off + index}]"
            omitted.extend(_prefix_path(row_path, p) for p in row_omitted)
            withheld.extend(_prefix_path(row_path, p) for p in row_withheld)
            truncated.extend(_prefix_path(row_path, p) for p in row_truncated)
        payload_rows = projected
    meta = _slice_meta(
        "rows", None, off, limit, len(payload_rows),
        has_more=bool(len(payload_rows) >= limit and payload_rows))
    data = {
        "namespace": name,
        "source": "postgres-durable",
        "symbol": sym,
        "venue": ven,
        "substrate": substrate,
        "limit": limit,
        "mode": requested_mode,
        "offset": off,
        "rows": payload_rows,
        "slice": meta,
        "projection": _projection_summary(
            omitted,
            sum(_shown_count(row) for row in payload_rows),
            withheld,
            truncated),
    }
    return _envelope(
        "ns.read", data, segment="history", mode="snapshot",
        status="ok" if payload_rows else "empty",
        reason=None if payload_rows else "the series holds nothing for this identity")


async def _stream_length(
    store: Any, name: str, ids: dict[str, Any],
) -> int | None:
    """Exact stream length when the store can report it (`XLEN`)."""
    fn = getattr(store, "read_stream_length", None)
    if fn is None:
        return None
    try:
        return int(await fn(name, ids=ids))
    except Exception:  # noqa: BLE001 — length is best-effort metadata
        return None


async def _read_redis_namespace(
    spec: Any, name: str, sym: str, ven: str, *,
    store: RedisRuntimeStore, limit: int, off: int,
    requested_mode: str, path_tokens: list[int | str], path_text: str,
    fields: list[str] | None = None, cursor: str | None = None,
) -> dict[str, Any]:
    ids = _ids(spec.template, sym, ven)

    if spec.kind == "stream":
        if path_tokens:
            if not isinstance(path_tokens[0], int):
                raise PathError(
                    "stream payload is a list of entries; path must start "
                    "with an index, e.g. [0].output.tape")
            idx = path_tokens[0]
            if idx > MAX_PATH_INDEX:
                raise PathError(
                    f"entry index [{idx}] exceeds the readable path index "
                    f"cap ({MAX_PATH_INDEX})")
            fetched = await store.read(name, ids=ids, count=idx + 1) or []
            if not fetched:
                return _envelope(
                    "ns.read",
                    {"namespace": name, "source": "redis-live",
                     "symbol": sym, "venue": ven, "count": limit,
                     "mode": requested_mode, "age_ms": None, "payload": None,
                     "path": _canonical_path(path_tokens),
                     "projection": _projection_summary([], 0, [])},
                    segment="ledger", mode="snapshot", status="empty",
                    reason="the namespace is declared but holds nothing for this identity")
            node = _resolve_path(fetched, path_tokens)
            base = _canonical_path(path_tokens)
            aged = fetched[idx] if idx < len(fetched) else fetched
            if requested_mode == "manifest":
                manifest, meta = _bounded_manifest(
                    node, base, offset=off, count=limit)
                data: dict[str, Any] = {
                    "namespace": name, "source": "redis-live",
                    "symbol": sym, "venue": ven, "count": limit,
                    "mode": "manifest", "age_ms": _age_ms(aged),
                    "path": base, "manifest": manifest,
                    "projection": _manifest_projection(manifest),
                }
                if meta is not None:
                    data["slice"] = meta
                return _envelope(
                    "ns.read", data, segment="ledger", mode="snapshot",
                    status="ok")
            payload, omitted, withheld, truncated, meta, hint = _bounded_path_value(
                node, base_path=base, count=limit, offset=off)
            data = {
                "namespace": name, "source": "redis-live",
                "symbol": sym, "venue": ven, "count": limit,
                "mode": requested_mode, "age_ms": _age_ms(aged),
                "path": base, "payload": payload,
                "projection": _projection_summary(
                    omitted, _shown_count(payload), withheld, truncated),
            }
            if meta is not None:
                data["slice"] = meta
            if hint:
                data["hint"] = hint
            return _envelope(
                "ns.read", data, segment="ledger", mode="snapshot",
                status="ok")

        if requested_mode == "manifest":
            total = await _stream_length(store, name, ids)
            fetch_count = min(off + limit, MAX_OFFSET + MAX_COUNT)
            fetched = await store.read(name, ids=ids, count=fetch_count) or []
            if not fetched:
                return _envelope(
                    "ns.read",
                    {"namespace": name, "source": "redis-live",
                     "symbol": sym, "venue": ven, "count": limit,
                     "mode": "manifest", "age_ms": None,
                     "path": "", "manifest": None,
                     "projection": _projection_summary([], 0, [])},
                    segment="ledger", mode="snapshot", status="empty",
                    reason="the namespace is declared but holds nothing for this identity")
            manifest, meta = _bounded_manifest(
                fetched, "", offset=off, count=limit,
                total_override=total,
                length_known=total is not None)
            returned = len(manifest.get("children") or [])
            manifest["length"] = total
            manifest["length_known"] = total is not None
            if meta is None:
                meta = _slice_meta(
                    "", total, off, limit, returned,
                    has_more=(returned >= limit and bool(returned))
                    if total is None else None)
            data = {
                "namespace": name, "source": "redis-live",
                "symbol": sym, "venue": ven, "count": limit,
                "mode": "manifest", "age_ms": _age_ms(fetched),
                "path": "", "manifest": manifest, "slice": meta,
                "projection": _manifest_projection(manifest),
            }
            return _envelope(
                "ns.read", data, segment="ledger", mode="snapshot", status="ok")

        if cursor:
            reader = getattr(store, "read_stream_entries", None)
            if reader is None:
                return _error(
                    "cursor paging requires a store that exposes stream entry ids")
            rows = await reader(
                name, ids=ids, count=limit + 1, newest_first=True, cursor=cursor)
            if not rows:
                return _envelope(
                    "ns.read",
                    {"namespace": name, "source": "redis-live",
                     "symbol": sym, "venue": ven, "count": limit,
                     "mode": requested_mode, "age_ms": None, "payload": None,
                     "slice": {**_slice_meta("", 0, 0, limit, 0, has_more=False),
                               "next_cursor": None},
                     "projection": _projection_summary([], 0, [])},
                    segment="ledger", mode="snapshot", status="empty",
                    reason="no stream entries after this cursor")
            page_rows = rows[:limit]
            page_ids = [str(entry_id) for entry_id, _ in page_rows]
            entries = [entry for _, entry in page_rows]
            page = entries
            total = await _stream_length(store, name, ids)
            page_off = 0
            cursor_more = len(rows) > limit
            cursor_next = page_ids[-1] if cursor_more and page_ids else None
        else:
            total = await _stream_length(store, name, ids)
            fetch_count = min(off + limit, MAX_OFFSET + MAX_COUNT)
            reader = getattr(store, "read_stream_entries", None)
            if reader is not None:
                rows = await reader(
                    name, ids=ids, count=fetch_count, newest_first=True,
                    cursor=None)
                entries = [entry for _, entry in rows]
                page_ids = [str(entry_id) for entry_id, _ in rows]
            else:
                raw_payload = await store.read(name, ids=ids, count=fetch_count)
                entries = raw_payload if isinstance(raw_payload, list) else []
                page_ids = []
            if not entries:
                return _envelope(
                    "ns.read",
                    {"namespace": name, "source": "redis-live",
                     "symbol": sym, "venue": ven, "count": limit,
                     "mode": requested_mode, "age_ms": None, "payload": None,
                     "projection": _projection_summary([], 0, [])},
                    segment="ledger", mode="snapshot", status="empty",
                    reason="the namespace is declared but holds nothing for this identity")
            page = entries[off:off + limit]
            page_off = off
            cursor_more = False
            cursor_next = None
        page_present = bool(page)
        omitted: list[str] = []
        withheld: list[str] = []
        truncated: list[str] = []
        if requested_mode == "full":
            payload: Any = read_paths.json_safe(page)
            returned_entries = len(page)
        else:
            cap = max(1, list_cap("ledger"))
            entries_page = list(page)
            if len(entries_page) > cap:
                omitted.extend(
                    f"[{page_off + index}]"
                    for index in range(cap, len(entries_page)))
                entries_page = entries_page[:cap]
            per_entry_chars = (
                max(120, (_VIEW_CHAR_BUDGET - 100) // max(1, len(entries_page)))
                if entries_page else _VIEW_CHAR_BUDGET)
            projected_entries = []
            for index, entry in enumerate(entries_page):
                entry_view, entry_omitted, entry_withheld, entry_truncated = _project_view(
                    entry, max_fields=24, depth=2,
                    max_chars=per_entry_chars)
                projected_entries.append(entry_view)
                entry_path = f"[{page_off + index}]"
                omitted.extend(
                    _prefix_path(entry_path, path) for path in entry_omitted)
                withheld.extend(
                    _prefix_path(entry_path, path) for path in entry_withheld)
                truncated.extend(
                    _prefix_path(entry_path, path) for path in entry_truncated)
            payload = projected_entries
            returned_entries = len(projected_entries)
        if cursor:
            if returned_entries < len(page_ids):
                cursor_next = (
                    page_ids[returned_entries - 1] if returned_entries else None)
                cursor_more = True
            has_more = cursor_more
        else:
            if total is not None:
                has_more = page_off + returned_entries < total
            else:
                has_more = bool(
                    returned_entries and (
                        len(entries) >= page_off + limit
                        or returned_entries < len(page)))
            if page_ids and has_more and page_off + returned_entries > 0:
                cursor_next = page_ids[page_off + returned_entries - 1]
            else:
                cursor_next = None
        meta = _slice_meta(
            "", total, page_off, limit, returned_entries, has_more=has_more)
        if cursor:
            meta = {
                **meta,
                "next_offset": None,
                "next_cursor": cursor_next if has_more else None,
            }
        elif page_ids:
            meta = {**meta, "next_cursor": cursor_next if has_more else None}
        data = {
            "namespace": name, "source": "redis-live",
            "symbol": sym, "venue": ven, "count": limit,
            "mode": requested_mode, "age_ms": _age_ms(page),
            "payload": payload, "slice": meta,
            "projection": _projection_summary(
                omitted, _shown_count(payload), withheld, truncated),
        }
        return _envelope(
            "ns.read", data, segment="ledger", mode="snapshot",
            status="ok" if page_present else "empty",
            reason=None if page_present else "no entries at this offset")

    # latest (dict/document) namespaces
    raw_payload = await store.read(name, ids=ids, count=limit)
    present = raw_payload is not None and raw_payload != []
    age = _age_ms(raw_payload)

    if not present:
        return _envelope(
            "ns.read",
            {"namespace": name, "source": "redis-live",
             "symbol": sym, "venue": ven, "count": limit,
             "mode": requested_mode, "age_ms": age, "payload": None,
             "projection": _projection_summary([], 0, [])},
            segment="ledger", mode="snapshot", status="empty",
            reason="the namespace is declared but holds nothing for this identity")

    if fields:
        selected, omitted, withheld, truncated = _select_fields(raw_payload, fields)
        return _envelope(
            "ns.read",
            {
                "namespace": name,
                "source": "redis-live",
                "symbol": sym,
                "venue": ven,
                "count": limit,
                "mode": "view",
                "age_ms": age,
                "payload": selected,
                "fields": fields,
                "projection": _projection_summary(
                    omitted, _shown_count(selected), withheld, truncated),
            },
            segment="ledger", mode="snapshot", status="ok",
        )

    if path_tokens:
        node = _resolve_path(raw_payload, path_tokens)
        base = _canonical_path(path_tokens)
        if requested_mode == "manifest":
            manifest, meta = _bounded_manifest(
                node, base, offset=off, count=limit)
            data: dict[str, Any] = {
                "namespace": name, "source": "redis-live",
                "symbol": sym, "venue": ven, "count": limit,
                "mode": "manifest", "age_ms": age, "path": base,
                "manifest": manifest,
                "projection": _manifest_projection(manifest),
            }
            if meta is not None:
                data["slice"] = meta
            return _envelope(
                "ns.read", data, segment="ledger", mode="snapshot", status="ok")
        payload, omitted, withheld, truncated, meta, hint = _bounded_path_value(
            node, base_path=base, count=limit, offset=off)
        data = {
            "namespace": name, "source": "redis-live",
            "symbol": sym, "venue": ven, "count": limit,
            "mode": requested_mode, "age_ms": age, "path": base,
            "payload": payload,
            "projection": _projection_summary(
                omitted, _shown_count(payload), withheld, truncated),
        }
        if meta is not None:
            data["slice"] = meta
        if hint:
            data["hint"] = hint
        return _envelope(
            "ns.read", data, segment="ledger", mode="snapshot", status="ok")

    if requested_mode == "manifest":
        manifest, meta = _bounded_manifest(
            raw_payload, "", offset=off, count=limit)
        data = {
            "namespace": name, "source": "redis-live",
            "symbol": sym, "venue": ven, "count": limit,
            "mode": "manifest", "age_ms": age, "path": "",
            "manifest": manifest,
            "projection": _manifest_projection(manifest),
        }
        if meta is not None:
            data["slice"] = meta
        return _envelope(
            "ns.read", data, segment="ledger", mode="snapshot", status="ok")

    omitted = []
    withheld = []
    truncated = []
    if requested_mode == "full":
        payload = raw_payload
        view_label = "full"
    else:
        payload, omitted, withheld, truncated = _project_view(
            raw_payload, max_fields=48, depth=3,
            max_chars=_VIEW_CHAR_BUDGET)
        view_label = "view"
    return _envelope(
        "ns.read",
        {
            "namespace": name,
            "source": "redis-live",
            "symbol": sym,
            "venue": ven,
            "count": limit,
            "mode": view_label,
            "age_ms": age,
            "payload": payload,
            # Explicit, so absence is never mistaken for non-existence.
            "projection": _projection_summary(
                omitted, _shown_count(payload), withheld, truncated),
        },
        segment="ledger", mode="snapshot",
        status="ok" if present else "empty",
        reason=None if present else "the namespace is declared but holds nothing for this identity")


def _describe_envelope(name: str, sym: str, ven: str) -> dict[str, Any]:
    """Static metadata for one namespace, without touching a store."""
    closed_reason = surface.closed_series_reason(name)
    if closed_reason:
        return _envelope(
            "ns.read",
            {"namespace": name, "source": "postgres-durable",
             "refused": True, "symbol": sym},
            segment="ledger", mode="snapshot",
            status="refused", reason=closed_reason)
    if name in surface.POSTGRES_SERIES:
        info = surface.describe_namespace(name) or {}
        return _envelope(
            "ns.read",
            {"mode": "describe", "symbol": sym, "venue": ven, **info},
            segment="history", mode="snapshot", status="ok")
    try:
        surface.require_readable(name)
    except surface.SurfaceRefusal as exc:
        return _envelope(
            "ns.read",
            {"namespace": name, "source": "redis-live", "refused": True,
             "symbol": sym},
            segment="ledger", mode="snapshot",
            status="refused", reason=exc.reason)
    info = surface.describe_namespace(name) or {}
    return _envelope(
        "ns.read",
        {"mode": "describe", "symbol": sym, "venue": ven, **info},
        segment="ledger", mode="snapshot", status="ok")


async def read_tool(
    namespace: str,
    store: RedisRuntimeStore | None = None,
    symbol: Any = None,
    venue: Any = None,
    count: Any = None,
    substrate: Any = None,
    mode: Any = None,
    *,
    path: Any = None,
    offset: Any = None,
    fields: Any = None,
    cursor: Any = None,
    history_fetch: Any = None,
    history_count: Any = None,
) -> dict[str, Any]:
    """Read one namespace — the whole read surface behind one name."""
    name = (namespace or "").strip()

    sym, ven = _symbol(symbol), _venue(venue)
    requested_mode = str(mode or "").strip().lower() or "view"
    if requested_mode not in _MODES:
        return _error(
            f"unknown mode {mode!r}; known: {', '.join(_MODES)}")
    fields_list = _normalize_fields(fields)
    if fields_list is None:
        return _error("fields must be a list of at most 20 canonical paths")
    if fields_list and requested_mode == "describe":
        return _error("fields cannot be combined with mode='describe'")
    if fields_list and requested_mode != "view":
        return _error("fields is only supported with mode='view'")
    cursor_text = str(cursor).strip() if cursor is not None else ""
    if cursor_text and requested_mode != "view":
        return _error("cursor is only supported with mode='view'")
    path_text = str(path).strip() if path is not None else ""
    if fields_list and path_text:
        return _error("fields and path cannot be combined")
    try:
        path_tokens = _parse_path(path_text) if path_text else []
    except PathError as exc:
        return _path_error_envelope(name, path_text, exc.reason)
    if requested_mode == "describe":
        return _describe_envelope(name, sym, ven)
    off = _offset(offset)

    closed_reason = surface.closed_series_reason(name)
    if closed_reason:
        return _envelope(
            "ns.read",
            {"namespace": name, "source": "postgres-durable",
             "refused": True, "symbol": sym},
            segment="ledger", mode="snapshot",
            status="refused", reason=closed_reason)

    if name in surface.POSTGRES_SERIES:
        if fields_list:
            return _error(
                "fields is supported for latest document namespaces; "
                "use mode='manifest' and path=... for durable series")
        if cursor_text:
            return _error(
                "cursor is only supported for stream namespaces; "
                "use mode='manifest' and offset for durable series")
        if ven != DEFAULT_VENUE and name == "substrate":
            return _error(
                f"namespace {name!r} is symbol-scoped and not venue-filtered; "
                f"the runtime captures {DEFAULT_VENUE} only")
        if requested_mode == "full" and path_tokens:
            return _error(
                "mode='full' returns the raw namespace root; use "
                "mode='manifest' and path=... for bounded branch reads")
        default_n = (
            DEFAULT_MANIFEST_COUNT if requested_mode == "manifest"
            else (DEFAULT_PATH_COUNT if path_tokens else DEFAULT_COUNT))
        limit = _count(count, default=default_n)
        fetch = history_fetch or history.fetch
        count_fn = history_count
        if count_fn is None and history_fetch is None:
            count_fn = history.count
        try:
            result = await _read_postgres_series(
                fetch, count_fn, name, sym, ven, substrate,
                limit=limit, off=off, requested_mode=requested_mode,
                path_tokens=path_tokens, path_text=path_text)
            return _attach_namespace_info(result, name)
        except PathError as exc:
            return _path_error_envelope(name, path_text or "rows", exc.reason)
        except Exception as exc:  # noqa: BLE001 — surfaced as a finding
            return _envelope(
                "ns.read",
                {"namespace": name, "source": "postgres-durable",
                 "symbol": sym, "rows": [],
                 "projection": _projection_summary([], 0, [])},
                segment="history", mode="snapshot",
                status="error", reason=f"{type(exc).__name__}: {exc}")

    try:
        spec = surface.require_readable(name)
    except surface.SurfaceRefusal as exc:
        return _envelope(
            "ns.read",
            {"namespace": name, "source": "redis-live", "refused": True, "symbol": sym},
            segment="ledger", mode="snapshot",
            status="refused", reason=exc.reason)

    if ven != DEFAULT_VENUE and "{venue}" not in spec.template:
        return _error(
            f"namespace {name!r} is symbol-scoped and not venue-filtered; "
            f"the runtime captures {DEFAULT_VENUE} only")
    if fields_list and spec.kind == "stream":
        return _error(
            "fields is supported for latest document namespaces; "
            "use mode='manifest' and path/offset for streams")
    if cursor_text:
        if spec.kind != "stream":
            return _error("cursor is only supported for stream namespaces")
        if path_tokens:
            return _error("cursor cannot be combined with path")
        if off != 0:
            return _error("cursor cannot be combined with offset")
    if requested_mode == "full" and path_tokens:
        return _error(
            "mode='full' returns the raw namespace root; use "
            "mode='manifest' and path=... for bounded branch reads")

    default_n = (
        DEFAULT_MANIFEST_COUNT if requested_mode == "manifest"
        else (DEFAULT_PATH_COUNT if path_tokens else DEFAULT_COUNT))
    limit = _count(count, default=default_n)
    store = store or get_store()
    try:
        result = await _read_redis_namespace(
            spec, name, sym, ven, store=store, limit=limit, off=off,
            requested_mode=requested_mode, path_tokens=path_tokens,
            path_text=path_text, fields=fields_list,
            cursor=cursor_text or None)
        return _attach_namespace_info(result, name)
    except PathError as exc:
        return _path_error_envelope(name, path_text or "fields", exc.reason)


# ---------------------------------------------------------------------------
# Dispatch — one table, shared by the server and the CLI
# ---------------------------------------------------------------------------

async def dispatch(
    tool: str,
    params: dict[str, Any] | None = None,
    *,
    store: RedisRuntimeStore | None = None,
    history_fetch: Any = None,
    history_count: Any = None,
) -> dict[str, Any]:
    """Run one tool by name. Always returns an envelope, never raises."""
    args = dict(params or {})
    try:
        if tool != "ns.read":
            return _error(f"unknown tool {tool!r}; known: {', '.join(TOOL_NAMES)}")
        namespace = args.get("namespace")
        if not namespace:
            return _error("`namespace` is required")
        return await read_tool(
            namespace, store, args.get("symbol"), args.get("venue"),
            args.get("count"), args.get("substrate"), args.get("mode"),
            path=args.get("path"), offset=args.get("offset"),
            fields=args.get("fields"),
            cursor=args.get("cursor"),
            history_fetch=history_fetch, history_count=history_count)
    except Exception as exc:  # noqa: BLE001 — a tool failure is an envelope
        return _error(f"{type(exc).__name__}: {exc}")


__all__ = [
    "DEFAULT_COUNT",
    "MAX_COUNT",
    "TOOL_NAMES",
    "close_store",
    "dispatch",
    "get_store",
    "open_store",
    "project",
    "read_tool",
    "scalars",
    "surface_envelope",
    "surface_payload",
]
