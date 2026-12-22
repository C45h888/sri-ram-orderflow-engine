"""Build an offline fit-history receipt by re-estimating one ledger block."""

from __future__ import annotations

from bisect import bisect_left
from decimal import localcontext

from market_service.microstructure.fitting_common import MIN_OBSERVATIONS, replay_intervals
from market_service.microstructure.fitting_route_a import fit_price_impact
from market_service.microstructure.ofi import DEPTH_ESTIMATOR

from .contracts import INTERVAL_SECONDS
from .fit_history import (
    QUALITY_EVIDENCE_TYPE, FitEvidenceRow, FitHistoryError, FitQualityProof, price_fit_to_document,
)
from .frame import ARITHMETIC, FrozenFrame


def prove_fit_by_replay(row: FitEvidenceRow, frame: FrozenFrame) -> FitQualityProof:
    """Bind a ledger row to its exact offline block, including its closing quote.

    A later view of tape, a matching coefficient alone, or a self-asserted
    ledger coverage field does not qualify. The frame must have been available
    by generation and reproduce the entire typed fit. This is offline fixture
    evidence, not proof of historical live capture or a ledger publication.
    """
    if not isinstance(row, FitEvidenceRow) or not isinstance(frame, FrozenFrame):
        raise FitHistoryError("invalid_replay_inputs")
    start, end = row.window_start_ms, row.window_end_ms
    if (not frame.offline_fixture or any(source.capped for source in frame.sources)
            or frame.scope != row.scope or row.tick_size != frame.tick.size
            or row.depth_estimator != DEPTH_ESTIMATOR or row.interval_seconds not in INTERVAL_SECONDS
            or row.price_impact_fit is None or frame.start_ms > start
            or not end <= frame.read_at_ms <= row.generated_at_ms <= row.inserted_at_ms):
        raise FitHistoryError("prior_replay_incompatible")
    width_ms = row.interval_seconds * 1_000
    count = (end - start) // width_ms
    if start % width_ms or end % width_ms or count < MIN_OBSERVATIONS:
        raise FitHistoryError("prior_replay_incomplete")
    closing = bisect_left(frame.events, end, key=lambda event: event.current.exchange_ts_ms)
    if closing == len(frame.events) or frame.events[closing].source_quality != "exact_feed":
        raise FitHistoryError("prior_replay_incomplete")
    through = frame.events[closing].current.exchange_ts_ms
    if any(span.start_ts_ms <= through and span.end_ts_ms > start for span in frame.exclusions):
        raise FitHistoryError("prior_replay_degraded")

    # Include at most one leading predecessor and the first closing witness.
    # A quote at or after the right boundary is never a fitted observation.
    first = bisect_left(frame.events, start, key=lambda event: event.current.exchange_ts_ms)
    with localcontext(ARITHMETIC):
        replay = replay_intervals(
            list(frame.events[max(0, first - 1):closing + 1]), interval_ms=width_ms,
        )
        block = [bucket for bucket in replay if start <= bucket.start_ts_ms < end]
        if len(block) != count or any(
            bucket.start_ts_ms != start + index * width_ms or bucket.quality != "exact_feed"
            for index, bucket in enumerate(block)
        ):
            raise FitHistoryError("prior_replay_incomplete")
        rebuilt, _ = fit_price_impact(
            block, symbol=row.scope.symbol, venue=row.scope.venue, tick_size=frame.tick.size,
            interval_seconds=row.interval_seconds,
        )
    if (rebuilt.status not in ("provisional", "validated") or rebuilt.excluded_observations != 0
            or price_fit_to_document(rebuilt) != price_fit_to_document(row.price_impact_fit)
            or (row.input_hash, row.model_version, row.status) != (
                rebuilt.input_hash, rebuilt.model_version, rebuilt.status,
            )):
        raise FitHistoryError("prior_replay_fit_mismatch")
    return FitQualityProof(
        proof_id=f"replay:{frame.snapshot_id}:{row.row_digest[:16]}",
        evidence_type=QUALITY_EVIDENCE_TYPE, evidence_id=row.evidence_id,
        fit_id=rebuilt.fit_id, fit_input_hash=rebuilt.input_hash, row_digest=row.row_digest,
    )
