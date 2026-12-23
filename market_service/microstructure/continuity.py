"""Versioned capture-continuity policy and pure proof verifier.

The verifier never reads a store and never infers continuity from the absence
of observations. It consumes bounded durable evidence assembled by the
Postgres reader and returns a typed disposition. A window is proven only when
one open segment, its raw-frame chain, its quote sequence, its quality
transitions, a predecessor quote, retention and clock bounds all hold.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from market_service.runtime.horizons import LONG_HORIZONS_MS

CONTINUITY_POLICY_VERSION = "capture-continuity-v1"
INTERVAL_SECONDS = (10, 15, 30)
INTERVAL_MS = tuple(seconds * 1_000 for seconds in INTERVAL_SECONDS)


@dataclass(frozen=True, slots=True)
class ContinuityPolicy:
    version: str = CONTINUITY_POLICY_VERSION
    max_clock_skew_ms: int = 5_000
    max_observed_latency_ms: int = 15_000
    max_commit_lag_ms: int = 15_000
    retention_ms: int = 48 * 60 * 60_000
    intervals_ms: tuple[int, ...] = INTERVAL_MS
    max_transition_history: int = 512


DEFAULT_POLICY = ContinuityPolicy()
ALLOWED_OPEN_REASONS = frozenset({
    "bootstrap", "restart", "reconnect", "gap", "persistence_recovery",
})
ALLOWED_CLOSE_REASONS = frozenset({
    "gap", "reconnect", "stopped", "unconfirmed_persistence", "restart",
    "writer_superseded",
})


def _is_int(value: Any) -> bool:
    return type(value) is int


def _closed_bucket_count(start_ms: int, through_ms: int, interval_ms: int) -> int:
    """Epoch-aligned half-open buckets fully contained in the proven range."""
    if interval_ms <= 0 or through_ms < start_ms:
        return 0
    first = ((start_ms + interval_ms - 1) // interval_ms) * interval_ms
    if through_ms - first < interval_ms:
        return 0
    last = ((through_ms - interval_ms) // interval_ms) * interval_ms
    if last < first:
        return 0
    return (last - first) // interval_ms + 1


def _row(evidence: dict[str, Any], key: str) -> dict[str, Any]:
    value = evidence.get(key)
    return value if isinstance(value, dict) else {}


def verify_continuity(
    *, scope: Any, start_ms: int, end_ms: int, read_at_ms: int, interval_ms: int,
    evidence: dict[str, Any], policy: ContinuityPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Prove or degrade one requested window from durable evidence."""
    if not 0 < start_ms < end_ms or not _is_int(read_at_ms) or read_at_ms < end_ms:
        raise ValueError("invalid continuity window")
    if interval_ms not in policy.intervals_ms:
        raise ValueError("unsupported continuity interval")
    unknown: set[str] = set()
    degraded: set[str] = set()

    def miss(code: str) -> None:
        unknown.add(code)

    def degrade(code: str) -> None:
        degraded.add(code)

    segments = evidence.get("segments")
    transitions = evidence.get("transitions")
    if not isinstance(segments, list) or not isinstance(transitions, list):
        miss("continuity_evidence_malformed")
        segments, transitions = [], []
    db_now_ms = evidence.get("db_now_ms")
    if not _is_int(db_now_ms) or db_now_ms <= 0:
        miss("database_clock_missing")
    elif abs(read_at_ms - db_now_ms) > policy.max_clock_skew_ms:
        degrade("reader_clock_skew")

    segment: dict[str, Any] | None = None
    if segments:
        candidates = [row for row in segments if isinstance(row, dict)]
        candidates.sort(key=lambda row: row.get("segment_seq") if _is_int(row.get("segment_seq")) else -1,
                        reverse=True)
        segment = candidates[0] if candidates else None
    if segment is None:
        miss("capture_segment_missing")

    watermark: dict[str, Any] | None = None
    proven_through: int | None = None
    if segment is not None:
        segment_id = segment.get("segment_id")
        if not isinstance(segment_id, str) or not segment_id:
            miss("capture_segment_missing")
        if segment.get("state") != "open":
            degrade("capture_not_running")
            close_reason = segment.get("close_reason")
            if isinstance(close_reason, str) and close_reason:
                degrade(f"capture_closed_{close_reason}")
        open_reason = segment.get("open_reason")
        if open_reason not in ALLOWED_OPEN_REASONS:
            degrade("capture_boundary_unrecognized")
        opened_observer = segment.get("opened_observer_ms")
        opened_at = segment.get("opened_at_ms")
        if not _is_int(opened_observer) or not _is_int(opened_at):
            miss("capture_boundary_clock_missing")
        elif abs(opened_observer - opened_at) > policy.max_clock_skew_ms:
            degrade("capture_clock_skew")
        start_exchange = segment.get("start_exchange_ts_ms")
        start_update = segment.get("start_update_id")
        if not _is_int(start_exchange) or start_exchange <= 0 or not _is_int(start_update):
            miss("capture_segment_start_missing")
        elif start_exchange > start_ms:
            miss("window_starts_before_segment")

        required_wm = (
            "last_raw_seq", "last_quote_seq", "committed_update_id",
            "committed_exchange_ts_ms", "committed_received_ts_ms",
            "committed_observer_ms", "committed_at_ms",
        )
        if all(_is_int(segment.get(key)) for key in required_wm):
            watermark = {
                "segment_id": segment.get("segment_id"),
                "segment_seq": segment.get("segment_seq"),
                "writer_session_id": segment.get("writer_session_id"),
                "last_raw_seq": segment["last_raw_seq"],
                "last_quote_seq": segment["last_quote_seq"],
                "committed_update_id": segment["committed_update_id"],
                "committed_exchange_ts_ms": segment["committed_exchange_ts_ms"],
                "committed_received_ts_ms": segment["committed_received_ts_ms"],
                "committed_observer_ms": segment["committed_observer_ms"],
                "committed_at_ms": segment["committed_at_ms"],
            }
            committed_exchange = segment["committed_exchange_ts_ms"]
            committed_received = segment["committed_received_ts_ms"]
            committed_observer = segment["committed_observer_ms"]
            committed_at = segment["committed_at_ms"]
            if segment["last_raw_seq"] < 1 or segment["last_quote_seq"] < 1:
                miss("committed_tape_missing")
            if abs(committed_observer - committed_at) > policy.max_clock_skew_ms:
                degrade("commit_clock_skew")
            if (committed_at - committed_received > policy.max_commit_lag_ms
                    or committed_received - committed_at > policy.max_clock_skew_ms):
                degrade("commit_lag_exceeded")
            if _is_int(db_now_ms):
                if db_now_ms - committed_at > policy.max_commit_lag_ms:
                    degrade("capture_commit_stale")
                elif committed_at - db_now_ms > policy.max_clock_skew_ms:
                    degrade("commit_after_read_clock")
            proven_through = min(end_ms, committed_exchange)
            if proven_through < start_ms:
                miss("tape_ends_before_window_start")
            elif end_ms - proven_through > policy.max_observed_latency_ms:
                degrade("watermark_behind_window_end")
        else:
            miss("watermark_missing")

        # Durable quality history: current segment must be running and all
        # transitions from its opening onward must be running and ordered.
        if evidence.get("transitions_capped"):
            degrade("transition_history_capped")
        clean_transitions = [row for row in transitions if isinstance(row, dict)]
        clean_transitions.sort(
            key=lambda row: row.get("transition_seq") if _is_int(row.get("transition_seq")) else -1)
        if not clean_transitions:
            miss("capture_transitions_missing")
        else:
            for index, row in enumerate(clean_transitions):
                seq = row.get("transition_seq")
                if not _is_int(seq) or seq < 1:
                    degrade("transition_sequence_invalid")
                if index and _is_int(seq) and _is_int(clean_transitions[index - 1].get("transition_seq")):
                    if seq != clean_transitions[index - 1]["transition_seq"] + 1:
                        degrade("transition_sequence_gap")
                if row.get("to_state") not in (
                    "starting", "reconnecting", "stopped", "connected", "running", "gap",
                ):
                    degrade("transition_state_invalid")
                left, right = row.get("observer_at_ms"), row.get("recorded_at_ms")
                if not _is_int(left) or not _is_int(right):
                    miss("transition_clock_missing")
                elif abs(left - right) > policy.max_clock_skew_ms:
                    degrade("capture_clock_skew")
                if index:
                    previous = clean_transitions[index - 1]
                    if (_is_int(row.get("observer_at_ms")) and _is_int(previous.get("observer_at_ms"))
                            and row["observer_at_ms"] < previous["observer_at_ms"]):
                        degrade("transition_clock_order_invalid")
            latest = clean_transitions[-1]
            if latest.get("to_state") != "running":
                degrade("capture_not_running")
            if latest.get("segment_id") != segment.get("segment_id"):
                degrade("capture_transition_segment_mismatch")
            if latest.get("writer_session_id") != segment.get("writer_session_id"):
                degrade("capture_transition_writer_mismatch")
            opened_observer = segment.get("opened_observer_ms")
            epoch = [
                row for row in clean_transitions
                if (row.get("segment_id") == segment.get("segment_id")
                    or (_is_int(opened_observer) and _is_int(row.get("observer_at_ms"))
                        and row["observer_at_ms"] > opened_observer))
            ]
            for previous, row in zip(epoch, epoch[1:]):
                if row.get("from_state") != previous.get("to_state"):
                    degrade("transition_chain_inconsistent")
            for row in epoch:
                if row.get("to_state") != "running":
                    degrade("non_running_transition_observed")
            if not evidence.get("transitions_capped"):
                first_seq = clean_transitions[0].get("transition_seq")
                if _is_int(first_seq) and first_seq != 1:
                    degrade("transition_sequence_gap")

        quote = _row(evidence, "segment_quote")
        stats = quote.get("stats") if isinstance(quote.get("stats"), dict) else {}
        counts = ("count", "min_seq", "max_seq", "bad_window_quality", "order_break")
        if any(not _is_int(stats.get(key)) for key in counts):
            miss("quote_evidence_missing")
        else:
            last_quote = segment.get("last_quote_seq")
            if (stats["min_seq"] != 1 or stats["count"] != last_quote
                    or stats["max_seq"] != last_quote):
                degrade("quote_sequence_gap")
            if stats["bad_window_quality"]:
                degrade("non_exact_quote_quality")
            if stats["order_break"]:
                degrade("quote_transition_order_invalid")
        predecessor = quote.get("predecessor")
        if not isinstance(predecessor, dict):
            miss("predecessor_quote_missing")
        else:
            pred_seq = predecessor.get("quote_seq")
            if (not _is_int(pred_seq) or pred_seq < 1
                    or pred_seq > (segment.get("last_quote_seq") or 0)):
                degrade("predecessor_sequence_invalid")
            if predecessor.get("source_quality") != "exact_feed":
                degrade("predecessor_quote_not_exact")
            pred_exchange = predecessor.get("exchange_ts_ms")
            if not _is_int(pred_exchange) or pred_exchange > start_ms:
                miss("predecessor_quote_missing")

        frames = _row(evidence, "segment_frames")
        frame_counts = (
            "count", "min_seq", "max_seq", "seq_break", "book_chain_break",
            "pu_mismatch", "bridge_boundary_bad", "spot_missed",
            "invalid_range", "advanced_after_mismatch",
            "max_receive_lag_ms", "min_receive_lag_ms",
        )
        if any(not _is_int(frames.get(key)) for key in frame_counts):
            miss("frame_evidence_missing")
        else:
            last_raw = segment.get("last_raw_seq")
            if (frames["min_seq"] != 1 or frames["count"] != last_raw
                    or frames["max_seq"] != last_raw or frames["seq_break"]):
                degrade("raw_frame_sequence_gap")
            if any(frames[key] for key in (
                "book_chain_break", "pu_mismatch", "bridge_boundary_bad",
                "spot_missed", "invalid_range", "advanced_after_mismatch",
            )):
                degrade("raw_frame_chain_invalid")
            if frames["max_receive_lag_ms"] > policy.max_observed_latency_ms:
                degrade("transport_lag_exceeded")
            if frames["min_receive_lag_ms"] < -policy.max_clock_skew_ms:
                degrade("frame_clock_skew")

        link = _row(evidence, "link")
        if not _is_int(link.get("missing_quote")) or not _is_int(link.get("orphan_quote")):
            miss("frame_quote_link_evidence_missing")
        elif link["missing_quote"] or link["orphan_quote"]:
            degrade("frame_quote_link_broken")

    findings = sorted(degraded | unknown)
    if degraded:
        status = "degraded"
    elif unknown:
        status = "unknown"
    else:
        status = "proven"
    proven = status == "proven"
    proof = {
        "policy_version": policy.version,
        "status": status,
        "live_eligible": False,
        "proven_continuous_from_ms": start_ms if proven else None,
        "proven_through_ms": proven_through if proven else None,
        "segment_id": segment.get("segment_id") if segment else None,
        "segment_seq": segment.get("segment_seq") if segment else None,
        "watermark": watermark,
        "retention_floor_ms": (
            segment.get("start_exchange_ts_ms") if segment is not None else None
        ),
        "retention_required_ms": policy.retention_ms,
        "eligible_closed_windows": None,
        "eligible_closed_buckets": {str(seconds): None for seconds in INTERVAL_SECONDS},
        "findings": findings,
    }
    if proven and proven_through is not None:
        buckets = {
            str(seconds): _closed_bucket_count(start_ms, proven_through, seconds * 1_000)
            for seconds in INTERVAL_SECONDS
        }
        proof["eligible_closed_buckets"] = buckets
        proof["eligible_closed_windows"] = buckets[str(interval_ms // 1_000)]
        proof["live_eligible"] = True
    return proof


def required_ofi_buckets(horizon: str, interval_seconds: int) -> int | None:
    """Minimum closed buckets for a 15m OFI exceedance window (30 rolling windows)."""
    horizon_ms = LONG_HORIZONS_MS.get(horizon)
    if (interval_seconds not in INTERVAL_SECONDS or horizon_ms is None
            or horizon_ms % (interval_seconds * 1_000)):
        return None
    horizon_intervals = horizon_ms // (interval_seconds * 1_000)
    return horizon_intervals + 30 - 1


__all__ = [
    "ALLOWED_CLOSE_REASONS", "ALLOWED_OPEN_REASONS", "CONTINUITY_POLICY_VERSION",
    "ContinuityPolicy", "DEFAULT_POLICY", "INTERVAL_MS", "INTERVAL_SECONDS",
    "required_ofi_buckets", "verify_continuity",
]
