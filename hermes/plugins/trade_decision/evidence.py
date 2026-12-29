"""Bounded evidence acquisition for the shadow trade decision tool.

The read plan is fixed and hardcoded: 17 probe `ns.read` calls with closed
`fields` selectors (Redis latest documents) plus the newest durable
`capture_segments` row (Postgres series, no model-supplied namespace/path).
Only MARKET_PROBE_URL is contacted. Stdlib only; no store credentials.

`acquire()` freezes one snapshot: per-source payload/status/echo/timestamps,
read_at_ms, and a deterministic snapshot_id over the canonical JSON of source
payloads + ages + computed_at_ms + read_at_ms. It performs no evaluation.
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from . import contracts

PROBE_URL_ENV = "MARKET_PROBE_URL"
PROBE_TIMEOUT_S = 5.0
TOTAL_BUDGET_S = 15.0
MAX_RESPONSE_BYTES = 128 * 1024
_MAX_DETAIL = 200

CAPTURE_REQUIRED_KEYS = (
    "symbol",
    "venue",
    "state",
    "segment_id",
    "committed_update_id",
    "committed_received_ts_ms",
    "committed_at_ms",
)


class EvidenceError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail[:_MAX_DETAIL]


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response key")
        result[key] = value
    return result


def _finite_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("non-finite response number")
    return number


def _probe_url() -> str:
    url = (os.environ.get("MARKET_PROBE_URL") or "").strip().rstrip("/")
    if not url:
        raise EvidenceError("EVIDENCE_UNAVAILABLE", "MARKET_PROBE_URL is not set")
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise EvidenceError("EVIDENCE_UNAVAILABLE", "MARKET_PROBE_URL is not a plain http(s) base URL")
    return url


def post_probe(params: dict[str, Any]) -> dict[str, Any]:
    """POST one bounded ns.read call to MARKET_PROBE_URL. Raises EvidenceError."""
    base = _probe_url()
    body = json.dumps(params, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/tool/ns.read",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT_S) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(MAX_RESPONSE_BYTES + 1)
        except Exception:  # noqa: BLE001
            raise EvidenceError("EVIDENCE_UNAVAILABLE", f"probe returned HTTP {exc.code}") from None
    except Exception as exc:  # noqa: BLE001 — transport failures are typed
        raise EvidenceError("EVIDENCE_UNAVAILABLE", f"probe unreachable: {type(exc).__name__}") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise EvidenceError("EVIDENCE_OVERSIZE", "probe response exceeded cap")
    try:
        reply = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_float=_finite_float,
            parse_constant=_finite_float,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise EvidenceError("EVIDENCE_MALFORMED", "probe response is not valid JSON") from None
    if not isinstance(reply, dict):
        raise EvidenceError("EVIDENCE_MALFORMED", "probe response is not an object")
    return reply


def _selector_fields(source: str, horizon: str) -> list[str]:
    if source == "analysis.regime":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.verdict", "output.funding_rate"]
    if source == "analysis.stage":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.stage", "output.score", "output.confidence"]
    if source == "analysis.demand":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.verdict",
                "output.components.spot_buy_share",
                "output.components.futures_buy_share",
                "output.components.funding",
                "output.components.oi_change_pct"]
    if source == "analysis.liquidation":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.signal", "output.cumulative_oi_change_pct",
                "output.cumulative_price_change_pct"]
    if source == "analysis.floor_ledger":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.entry.top1", "output.entry.keystone_fut",
                "output.entry.keystone_spot", "output.entry.mid",
                "output.entry.captured_at_ms", "output.entry.effective_label",
                "output.entry.delta_vs_prior"]
    if source == "analysis.wall_migration":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.events", "output.walls", "output.keystone",
                "output.keystone_travel", "output.wall_band",
                "output.depth_at_keystone", "output.level_absorption"]
    if source == "substrate.tape":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.futures_flow.last_price",
                "output.futures_flow.vwap",
                "output.futures_flow.cvd",
                "output.futures_flow.buy_share",
                "output.futures_flow.buy_sell_ratio",
                "output.futures_flow.obi",
                "output.futures_flow.spread_bps",
                "output.futures_flow.book_bid_notional",
                "output.futures_flow.book_ask_notional",
                "output.futures_flow.book_levels",
                "output.futures_flow.trade_count",
                "output.futures_flow.last_ts"]
    if source == "substrate.volume_profile":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.fut_volume_profile.summary.poc",
                "output.fut_volume_profile.summary.vah",
                "output.fut_volume_profile.summary.val",
                "output.fut_volume_profile.summary.high",
                "output.fut_volume_profile.summary.low",
                "output.fut_volume_profile.summary.bucket_count"]
    if source == "substrate.density":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.fut_keystone.keystone",
                "output.fut_keystone.bid",
                "output.fut_keystone.window_qty",
                "output.fut_keystone.tight.lo",
                "output.fut_keystone.tight.hi",
                "output.fut_keystone.wide.lo",
                "output.fut_keystone.wide.hi",
                "output.fut_keystone.mid",
                "output.fut_top_density_bids[0].price",
                "output.fut_top_density_bids[0].window_qty",
                "output.magnet_clusters.count",
                "output.magnet_clusters.band.lo",
                "output.magnet_clusters.band.hi",
                "output.magnet_clusters.centre",
                "output.magnet_clusters.spread"]
    if source == "substrate.technicals":
        fields = ["status", "computed_at_ms", "symbol", "missing_inputs",
                  "output.atr_pct", "output.trend_slope", "output.trend_drift",
                  "output.ema_position", "output.kline_count"]
        if horizon in ("1h", "4h"):
            fields.append(f'horizons["{horizon}"].output')
        return fields
    if source == "substrate.absorption":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.event_count", "output.dropped_payloads",
                "output.absorption", "output.absorption_log",
                "output.walls", "output.wall_log",
                "output.newest_event_ts_ms"]
    if source == "substrate.ofi_windows":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.count", "output.interval_s", "output.span_s",
                "output.flips", "output.corr", "output.depth_median",
                "output.depth_mean", "output.last", "output.newest_end_ts_ms"]
    if source == "substrate.signals":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.signals",
                "output.snapshot.spot_buy_share",
                "output.snapshot.futures_buy_share",
                "output.snapshot.spot_obi_top_n",
                "output.snapshot.open_interest"]
    if source == "substrate.oi":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.raw_open_interest", "output.bars_available",
                "output.oi_decomposition", "output.inflow_outflow"]
    if source == "substrate.anchors":
        return ["status", "computed_at_ms", "symbol", "missing_inputs",
                "output.tick_size", "output.step", "output.anchor_source"]
    if source == "micro.status":
        return ["symbol", "venue", "state", "updated_at_ms",
                "sequence_gaps", "reconnects", "last_update_id", "error",
                "ofi_interval_seconds", "schema_version"]
    raise KeyError(source)


_LATEST_SOURCES = (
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
)
SOURCE_ORDER = contracts.SOURCE_ORDER


def build_read_plan(request: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
    """Closed, ordered read plan for the request (no model-supplied paths)."""
    symbol, venue, horizon = request["symbol"], request["venue"], request["horizon"]
    plan: list[tuple[str, dict[str, Any]]] = []
    for source in _LATEST_SOURCES:
        plan.append((source, {
            "mode": "view",
            "namespace": source,
            "symbol": symbol,
            "venue": venue,
            "fields": _selector_fields(source, horizon),
        }))
    plan.append(("capture_segments", {
        "mode": "view",
        "namespace": "capture_segments",
        "symbol": symbol,
        "venue": venue,
        "count": 1,
    }))
    return plan


def _int_not_bool(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _computed_at(source: str, payload: dict[str, Any]) -> int | None:
    if source == "capture_segments":
        for key in ("committed_received_ts_ms", "committed_at_ms"):
            value = _int_not_bool(payload.get(key))
            if value is not None:
                return value
        return None
    for key in ("computed_at_ms", "updated_at_ms"):
        value = _int_not_bool(payload.get(key))
        if value is not None:
            return value
    return None


def _failure_code(envelope: dict[str, Any]) -> tuple[str, str]:
    status = envelope.get("status")
    reason = envelope.get("reason")
    text = str(reason or "")
    lower = text.lower()
    if status == "empty":
        return "EVIDENCE_EMPTY", text or "namespace holds nothing for this identity"
    if status == "refused":
        return "EVIDENCE_UNAVAILABLE", text or "read refused"
    if "not venue-filtered" in lower or "not captured" in lower:
        return "SCOPE_MISMATCH", text
    if any(marker in lower for marker in (
        "not found at", "cannot read key", "out of range", "cannot index",
        "invalid_path", "unexpected", "unterminated", "expected", "ends with",
        "is a list", "is dict", "is str", "is float", "is int", "is NoneType",
    )):
        return "EVIDENCE_UNRESOLVED_SELECTOR", text
    return "EVIDENCE_UNAVAILABLE", text or "probe read failed"


def _record_from_envelope(
    source: str, envelope: dict[str, Any], request: dict[str, str], read_at_ms: int,
) -> dict[str, Any]:
    if envelope.get("tool") not in ("ns.read", None):
        return _error_record(source, "EVIDENCE_MALFORMED", "unexpected probe tool")
    status = envelope.get("status")
    if status != "ok":
        code, detail = _failure_code(envelope)
        return _error_record(source, code, detail)
    data = envelope.get("data")
    if not isinstance(data, dict):
        return _error_record(source, "EVIDENCE_MALFORMED", "probe data is not an object")
    if data.get("namespace") != source:
        return _error_record(source, "EVIDENCE_MALFORMED", "namespace echo mismatch")
    if data.get("symbol") != request["symbol"] or data.get("venue") != request["venue"]:
        return _error_record(source, "SCOPE_MISMATCH", "symbol/venue echo mismatch")
    if source == "capture_segments":
        rows = data.get("rows")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            return _error_record(source, "EVIDENCE_EMPTY", "capture_segments returned no row")
        payload = rows[0]
        if any(key not in payload for key in CAPTURE_REQUIRED_KEYS):
            return _error_record(source, "EVIDENCE_UNRESOLVED_SELECTOR", "capture row fields incomplete")
    else:
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return _error_record(source, "EVIDENCE_MALFORMED", "selected payload is not an object")
    computed_at_ms = _computed_at(source, payload)
    age_ms = read_at_ms - computed_at_ms if computed_at_ms is not None else None
    return {
        "source": source,
        "status": "ok",
        "reason": None,
        "detail": None,
        "payload": payload,
        "computed_at_ms": computed_at_ms,
        "age_ms": age_ms,
        "symbol": data.get("symbol"),
        "venue": data.get("venue"),
    }


def _error_record(source: str, code: str, detail: str) -> dict[str, Any]:
    return {
        "source": source,
        "status": "error",
        "reason": code,
        "detail": str(detail)[:_MAX_DETAIL],
        "payload": None,
        "computed_at_ms": None,
        "age_ms": None,
        "symbol": None,
        "venue": None,
    }


def snapshot_material(read_at_ms: int, records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "read_at_ms": read_at_ms,
        "sources": [
            {
                "source": record["source"],
                "status": record["status"],
                "reason": record["reason"],
                "detail": record["detail"],
                "payload": record["payload"],
                "computed_at_ms": record["computed_at_ms"],
                "age_ms": record["age_ms"],
            }
            for record in records
        ],
    }


def acquire(
    request: dict[str, str],
    *,
    read_at_ms: int | None = None,
    post: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one bounded acquisition pass and freeze the snapshot."""
    if read_at_ms is None:
        read_at_ms = time.time_ns() // 1_000_000
    read_at_ms = int(read_at_ms)
    caller = post or post_probe
    started = time.monotonic()
    records: list[dict[str, Any]] = []
    for source, params in build_read_plan(request):
        if time.monotonic() - started > TOTAL_BUDGET_S:
            records.append(_error_record(source, "EVIDENCE_UNAVAILABLE", "acquisition budget exceeded"))
            continue
        try:
            envelope = caller(params)
            if not isinstance(envelope, dict):
                records.append(_error_record(source, "EVIDENCE_MALFORMED", "probe reply is not an object"))
                continue
            records.append(_record_from_envelope(source, envelope, request, read_at_ms))
        except EvidenceError as exc:
            records.append(_error_record(source, exc.code, exc.detail))
        except Exception as exc:  # noqa: BLE001 — never raise into the agent loop
            records.append(_error_record(source, "EVIDENCE_UNAVAILABLE", f"{type(exc).__name__}"))
    material = snapshot_material(read_at_ms, records)
    return {
        "read_at_ms": read_at_ms,
        "sources": records,
        "snapshot_id": contracts.snapshot_id(material),
    }


def provenance(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {
        "read_at_ms": snapshot["read_at_ms"],
        "sources": [record["source"] for record in snapshot["sources"]],
        "ages": {record["source"]: record["age_ms"] for record in snapshot["sources"]},
    }
