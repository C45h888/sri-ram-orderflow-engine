"""Append-only local shadow journal for trade decisions.

Writes only ``$HERMES_HOME/trade-journal/decisions-<UTC-date>.jsonl``
(directory 0700, file 0600, one JSON line <= 64 KiB per decision). Outcome
fields stay null for manual review. The re-entry veto reads only today's
journal file and passes an explicit history list into the pure evaluator.
Stdlib only; no store credentials.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import contracts

MAX_JOURNAL_LINE_BYTES = 64 * 1024
MAX_JOURNAL_READ_BYTES = 4 * 1024 * 1024


class JournalError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


def _home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or "/opt/data")


def journal_dir() -> Path:
    return _home() / "trade-journal"


def _utc_date(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def day_file(timestamp_ms: int) -> Path:
    return journal_dir() / f"decisions-{_utc_date(timestamp_ms)}.jsonl"


def build_record(envelope: dict[str, Any]) -> dict[str, Any]:
    """Map one decision envelope onto the §7 journal schema + mode."""
    request = envelope.get("request") or {}
    provenance = envelope.get("provenance") or {}
    return {
        "decision_id": envelope.get("decision_id"),
        "timestamp": provenance.get("read_at_ms"),
        "symbol": request.get("symbol"),
        "venue": request.get("venue"),
        "snapshot_id": envelope.get("snapshot_id"),
        "tick_version": envelope.get("tick_version"),
        "regime": envelope.get("regime"),
        "location": envelope.get("location"),
        "setup": envelope.get("setup"),
        "direction": envelope.get("direction"),
        "entry_reference": envelope.get("entry_reference"),
        "invalidation": envelope.get("invalidation_price"),
        "target": envelope.get("target_price"),
        "reward_to_risk": envelope.get("reward_to_risk"),
        "score": envelope.get("score"),
        "gate_results": envelope.get("gate_results"),
        "vetoes": envelope.get("vetoes"),
        "signal_expiry": envelope.get("signal_expiry_ms"),
        "execution_price": None,
        "exit_price": None,
        "exit_reason": None,
        "rule_violations": None,
        "notes": None,
        "mode": contracts.MODE,
    }


def _encode_line(record: dict[str, Any]) -> bytes:
    try:
        line = json.dumps(
            record, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise JournalError("JOURNAL_UNAVAILABLE", f"journal record is not finite JSON: {exc}") from None
    if len(line) + 1 > MAX_JOURNAL_LINE_BYTES:
        raise JournalError("JOURNAL_UNAVAILABLE", "journal line exceeds 64 KiB cap")
    return line + b"\n"


def append(envelope: dict[str, Any]) -> Path:
    """Append one decision record to today's journal file, fail closed."""
    record = build_record(envelope)
    timestamp = record.get("timestamp")
    if not isinstance(timestamp, int) or isinstance(timestamp, bool):
        raise JournalError("JOURNAL_UNAVAILABLE", "envelope has no integer decision timestamp")
    line = _encode_line(record)
    try:
        directory = journal_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        path = day_file(timestamp)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short journal write")
                view = view[written:]
        finally:
            os.close(fd)
        return path
    except JournalError:
        raise
    except OSError as exc:
        raise JournalError("JOURNAL_UNAVAILABLE", f"journal write failed: {type(exc).__name__}") from None


def read_today(read_at_ms: int) -> list[dict[str, Any]]:
    """Read today's journal records for the re-entry history (fail closed)."""
    path = day_file(read_at_ms)
    try:
        if not path.exists():
            return []
        size = path.stat().st_size
        if size > MAX_JOURNAL_READ_BYTES:
            raise JournalError("JOURNAL_UNAVAILABLE", "today's journal exceeds read cap")
        raw = path.read_text(encoding="utf-8")
    except JournalError:
        raise
    except OSError as exc:
        raise JournalError("JOURNAL_UNAVAILABLE", f"journal read failed: {type(exc).__name__}") from None
    records: list[dict[str, Any]] = []
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            record = json.loads(text)
        except ValueError:
            raise JournalError("JOURNAL_UNAVAILABLE", "today's journal line is not JSON") from None
        if not isinstance(record, dict):
            raise JournalError("JOURNAL_UNAVAILABLE", "today's journal line is not an object")
        records.append(record)
    return records
