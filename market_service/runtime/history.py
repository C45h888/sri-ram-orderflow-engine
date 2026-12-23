"""Read-only Postgres history for the interpretation probe.

Three declared series, three queries, one credential. This module is the
ONLY place that reads Postgres on the agent's behalf, and it reads
``READER_DATABASE_URL`` — never ``DATABASE_URL`` — so a container that holds
the reader credential cannot accidentally inherit the writer's.

The role behind that URL is granted SELECT on the three tables and nothing
else, with ``default_transaction_read_only = on`` (``db/reader_role.sql``).
Row caps are enforced here as well: the envelope is a budget, and a series
is a window into a ledger, not a download.

``asyncpg`` is imported lazily so this module stays importable in a test
environment without a database driver.
"""

from __future__ import annotations

import json
import os
from typing import Any

READER_URL_ENV = "READER_DATABASE_URL"

MAX_ROWS = 50
DEFAULT_ROWS = 10
MAX_OFFSET = 10_000

_SUBSTRATE_SQL = """
    SELECT id, symbol, substrate, status, observed_at, computed_at,
           trigger, freshness, missing_inputs, payload, schema_version,
           created_at
      FROM substrate_calculation
     WHERE symbol = $1 AND substrate = $2
     ORDER BY computed_at DESC
     LIMIT $3 OFFSET $4
"""

_EVIDENCE_SQL = """
    SELECT symbol, venue, evidence_id, generated_at_ms, interval_seconds,
           window_start_ms, window_end_ms, depth_estimator, input_hash,
           model_version, block_average_depth, coverage, status,
           price_impact_fit, sensitivity_fit, depth_scaling_fit
      FROM microstructure_evidence
     WHERE symbol = $1 AND venue = $2
     ORDER BY window_end_ms DESC
     LIMIT $3 OFFSET $4
"""

_TAPE_SQL = """
    SELECT update_id, symbol, venue, exchange_ts_ms, received_ts_ms,
           segment_id, frame_seq, quote_seq, source_quality, payload, captured_at
      FROM microstructure_event_tape
     WHERE symbol = $1 AND venue = $2
     ORDER BY exchange_ts_ms DESC, update_id DESC
     LIMIT $3 OFFSET $4
"""

_CAPTURE_SEGMENTS_SQL = """
    SELECT symbol, venue, segment_id, writer_session_id, segment_seq,
           open_reason, close_reason, state, opened_observer_ms,
           CEIL(EXTRACT(EPOCH FROM opened_at) * 1000)::bigint AS opened_at_ms,
           closed_observer_ms,
           CEIL(EXTRACT(EPOCH FROM closed_at) * 1000)::bigint AS closed_at_ms,
           start_update_id, start_exchange_ts_ms, start_received_ts_ms,
           last_raw_seq, last_quote_seq, committed_update_id,
           committed_exchange_ts_ms, committed_received_ts_ms,
           committed_observer_ms,
           CEIL(EXTRACT(EPOCH FROM committed_at) * 1000)::bigint AS committed_at_ms,
           config
      FROM microstructure_capture_segment
     WHERE symbol = $1 AND venue = $2
     ORDER BY segment_seq DESC
     LIMIT $3 OFFSET $4
"""

_CAPTURE_FRAMES_SQL = """
    SELECT segment_id, frame_seq, first_update_id, final_update_id,
           previous_update_id, book_update_id_before, book_update_id_after,
           exchange_ts_ms, received_ts_ms, observer_ms, produced_quote_seq,
           payload_digest,
           CEIL(EXTRACT(EPOCH FROM committed_at) * 1000)::bigint AS committed_at_ms
      FROM microstructure_capture_frame
     WHERE symbol = $1 AND venue = $2
     ORDER BY exchange_ts_ms DESC, frame_seq DESC
     LIMIT $3 OFFSET $4
"""

_CAPTURE_TRANSITIONS_SQL = """
    SELECT transition_seq, segment_id, writer_session_id, observer_at_ms,
           from_state, to_state, error_code,
           CEIL(EXTRACT(EPOCH FROM recorded_at) * 1000)::bigint AS recorded_at_ms
      FROM microstructure_capture_transition
     WHERE symbol = $1 AND venue = $2
     ORDER BY transition_seq DESC
     LIMIT $3 OFFSET $4
"""

_SUBSTRATE_COUNT_SQL = """
    SELECT COUNT(*)
      FROM substrate_calculation
     WHERE symbol = $1 AND substrate = $2
"""

_EVIDENCE_COUNT_SQL = """
    SELECT COUNT(*)
      FROM microstructure_evidence
     WHERE symbol = $1 AND venue = $2
"""

_TAPE_COUNT_SQL = """
    SELECT COUNT(*)
      FROM microstructure_event_tape
     WHERE symbol = $1 AND venue = $2
"""

_CAPTURE_SEGMENTS_COUNT_SQL = """
    SELECT COUNT(*) FROM microstructure_capture_segment
     WHERE symbol = $1 AND venue = $2
"""

_CAPTURE_FRAMES_COUNT_SQL = """
    SELECT COUNT(*) FROM microstructure_capture_frame
     WHERE symbol = $1 AND venue = $2
"""

_CAPTURE_TRANSITIONS_COUNT_SQL = """
    SELECT COUNT(*) FROM microstructure_capture_transition
     WHERE symbol = $1 AND venue = $2
"""

_JSON_COLUMNS = frozenset({
    "coverage", "price_impact_fit", "sensitivity_fit", "depth_scaling_fit",
    "payload", "trigger", "freshness", "missing_inputs", "config",
})
_TIME_COLUMNS = frozenset({
    "generated_at", "completed_at", "observed_at", "computed_at", "created_at",
    "captured_at",
})


class HistoryUnavailable(Exception):
    """No reader credential, or the driver is missing."""


def reader_url() -> str:
    """The reader-only DSN. Never falls back to the writer's URL."""
    url = (os.environ.get(READER_URL_ENV) or "").strip()
    if not url:
        raise HistoryUnavailable(
            f"{READER_URL_ENV} is not set — durable history is unavailable. "
            "The probe reads only this variable; it never uses DATABASE_URL."
        )
    return url


def clamp_limit(limit: Any, default: int = DEFAULT_ROWS) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, MAX_ROWS))


def clamp_offset(offset: Any, default: int = 0) -> int:
    try:
        value = int(offset)
    except (TypeError, ValueError):
        value = default
    return max(0, min(value, MAX_OFFSET))


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                return json.loads(stripped)
            except (ValueError, json.JSONDecodeError):
                return value
    return value


def _normalise_row(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in dict(row).items():
        if key in _JSON_COLUMNS:
            value = _decode(value)
        elif key in _TIME_COLUMNS and hasattr(value, "isoformat"):
            value = value.isoformat()
        out[key] = value
    return out


async def fetch(
    series: str,
    symbol: str,
    *,
    venue: str = "futures",
    substrate: str | None = None,
    limit: Any = DEFAULT_ROWS,
    offset: Any = 0,
    url: str | None = None,
) -> list[dict[str, Any]]:
    """Read one declared series, newest first, row-capped.

    Raises :class:`HistoryUnavailable` when there is no credential and
    ``ValueError`` for a series or a missing required argument — the probe
    turns both into an envelope, it does not let them escape.
    """
    sym = (symbol or "").strip().upper()
    if not sym:
        raise ValueError("symbol is required")

    rows = clamp_limit(limit)
    skip = clamp_offset(offset)
    dsn = url or reader_url()

    if series == "substrate":
        name = (substrate or "").strip().lower()
        if not name:
            raise ValueError("series=substrate requires the `substrate` name")
        sql, args = _SUBSTRATE_SQL, (sym, name, rows, skip)
    elif series == "evidence":
        sql, args = _EVIDENCE_SQL, (sym, venue or "futures", rows, skip)
    elif series == "tape":
        sql, args = _TAPE_SQL, (sym, venue or "futures", rows, skip)
    elif series == "capture_segments":
        sql, args = _CAPTURE_SEGMENTS_SQL, (sym, venue or "futures", rows, skip)
    elif series == "capture_frames":
        sql, args = _CAPTURE_FRAMES_SQL, (sym, venue or "futures", rows, skip)
    elif series == "capture_transitions":
        sql, args = _CAPTURE_TRANSITIONS_SQL, (sym, venue or "futures", rows, skip)
    else:
        raise ValueError(f"unknown series {series!r}")

    try:
        import asyncpg
    except ImportError as exc:  # pragma: no cover - the runtime image has it
        raise HistoryUnavailable("asyncpg is not installed in this environment") from exc

    conn = await asyncpg.connect(dsn, timeout=5)
    try:
        records = await conn.fetch(sql, *args)
    finally:
        await conn.close()

    return [_normalise_row(record) for record in records]


async def count(
    series: str,
    symbol: str,
    *,
    venue: str = "futures",
    substrate: str | None = None,
    url: str | None = None,
) -> int:
    """Exact row count for one declared series and identity.

    Used by deep manifests to report a real length instead of mistaking a
    fetched page for the whole series. Same read-only credential and
    validation rules as :func:`fetch`.
    """
    sym = (symbol or "").strip().upper()
    if not sym:
        raise ValueError("symbol is required")

    dsn = url or reader_url()
    if series == "substrate":
        name = (substrate or "").strip().lower()
        if not name:
            raise ValueError("series=substrate requires the `substrate` name")
        sql, args = _SUBSTRATE_COUNT_SQL, (sym, name)
    elif series == "evidence":
        sql, args = _EVIDENCE_COUNT_SQL, (sym, venue or "futures")
    elif series == "tape":
        sql, args = _TAPE_COUNT_SQL, (sym, venue or "futures")
    elif series == "capture_segments":
        sql, args = _CAPTURE_SEGMENTS_COUNT_SQL, (sym, venue or "futures")
    elif series == "capture_frames":
        sql, args = _CAPTURE_FRAMES_COUNT_SQL, (sym, venue or "futures")
    elif series == "capture_transitions":
        sql, args = _CAPTURE_TRANSITIONS_COUNT_SQL, (sym, venue or "futures")
    else:
        raise ValueError(f"unknown series {series!r}")

    try:
        import asyncpg
    except ImportError as exc:  # pragma: no cover - the runtime image has it
        raise HistoryUnavailable("asyncpg is not installed in this environment") from exc

    conn = await asyncpg.connect(dsn, timeout=5)
    try:
        value = await conn.fetchval(sql, *args)
    finally:
        await conn.close()
    return int(value or 0)


__all__ = [
    "DEFAULT_ROWS",
    "HistoryUnavailable",
    "MAX_OFFSET",
    "MAX_ROWS",
    "READER_URL_ENV",
    "clamp_limit",
    "clamp_offset",
    "count",
    "fetch",
    "reader_url",
]
