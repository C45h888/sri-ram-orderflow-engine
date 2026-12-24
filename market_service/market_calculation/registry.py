"""Market-service-owned operation registry.

Request parsing happens before acquisition. Evaluation happens only after a
trusted caller has frozen one bounded frame for the normalized request.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict
from decimal import localcontext
from types import MappingProxyType
from typing import Any

from .audit import OPERATIONS as AUDITS
from .contracts import (
    MAX_REQUEST_BYTES, CalculationEnvelope, InvalidRequest, Reason, ResultTooLarge,
    ScopedRequest, Status, decimal_text, request_operation_names,
)
from .events import OPERATIONS as EVENTS
from .forward import OPERATIONS as FORWARD
from .frame import ARITHMETIC, FRAME_VERSION, MAX_ROWS, FrozenFrame
from .impact import OPERATIONS as IMPACT
from .inputs import FrozenInputs
from .midpoint import MIDPOINT_OPERATION
from .ofi_exceedance import OFI_OPERATION
from .operation import (
    DomainDisposition, LiveAttestation, NonOK, Operation, RunContext, insufficient, refused,
)
from .results import RESULT_SHAPES, validate_success


def _registry() -> dict[str, Operation]:
    specs = (OFI_OPERATION, *IMPACT, *FORWARD, MIDPOINT_OPERATION, *EVENTS, *AUDITS)
    index = {spec.name: spec for spec in specs}
    expected = request_operation_names()
    if len(specs) != len(index) or set(index) != set(expected) or set(index) != set(RESULT_SHAPES):
        raise RuntimeError("incomplete Stage 2B registry")
    if any(not 1 <= spec.max_rows <= MAX_ROWS for spec in specs):
        raise RuntimeError("invalid calculation operation budget")
    return {name: index[name] for name in expected}


OPERATIONS = MappingProxyType(_registry())


def operation_names() -> tuple[str, ...]:
    return tuple(OPERATIONS)


def registry_is_complete() -> bool:
    return tuple(OPERATIONS) == request_operation_names()


def _operation(request: ScopedRequest) -> Operation:
    spec = OPERATIONS.get(getattr(request, "operation", None))
    if spec is None or type(request) is not spec.request_type:
        raise TypeError("a registered typed calculation request is required")
    return spec


def _snapshot(inputs: FrozenInputs) -> dict[str, Any]:
    frame, anchor = inputs.frame, inputs.frame.anchor
    return {
        "id": inputs.snapshot_id,
        "tape_snapshot_id": frame.snapshot_id,
        "as_of_ms": anchor.current.exchange_ts_ms if anchor is not None else None,
        "anchor_update_id": anchor.current.update_id if anchor is not None else None,
        "read_at_ms": frame.read_at_ms,
        "frame_version": FRAME_VERSION,
        "tick_size": decimal_text(frame.tick.size),
        "price_unit": frame.tick.price_unit,
        "tick_source": frame.tick.source,
        "tick_version": frame.tick.version,
        "tick_observed_at_ms": frame.tick.observed_at_ms,
        "fit_history_id": inputs.fit_history.history_id if inputs.fit_history is not None else None,
    }


def _coverage(frame: FrozenFrame) -> dict[str, Any]:
    start = frame.events[0].current.exchange_ts_ms if frame.events else None
    end = frame.events[-1].current.exchange_ts_ms if frame.events else None
    return {
        "live_eligible": False, "continuity": "not_attested", "offline_fixture": frame.offline_fixture,
        "frame_start_ms": frame.start_ms, "read_at_ms": frame.read_at_ms,
        "event_count": len(frame.events), "event_start_ms": start, "event_end_ms": end,
        "event_span_ms": end - start if end is not None and start is not None else None,
        "duplicates": frame.duplicates, "exclusions": len(frame.exclusions),
        "source_capped": any(source.capped for source in frame.sources),
        "returned_source_rows": sum(source.returned_rows for source in frame.sources),
        "excluded_source_rows": sum(
            source.returned_rows - source.eligible_rows for source in frame.sources
        ),
    }


def _admit(
    request: ScopedRequest, spec: Operation, inputs: FrozenInputs,
    *, live_attestation: LiveAttestation | None = None,
) -> RunContext:
    frame = inputs.frame
    if request.scope != frame.scope:
        raise refused("frame_scope_mismatch", request=request.scope.to_state(),
                      frame=frame.scope.to_state())
    if not frame.offline_fixture:
        if not isinstance(live_attestation, LiveAttestation):
            raise refused("live_continuity_unproved", detail="trusted continuity proof missing")
        lookback_ms = max(
            getattr(request, "fit_window_minutes", 0) * 60_000,
            getattr(request, "distribution_lookback_minutes", 0) * 60_000,
            getattr(request, "observation_window_minutes", 0) * 60_000,
            getattr(request, "lookback_minutes", 0) * 60_000,
            getattr(request, "lookback_seconds", 0) * 1_000,
        )
        if (live_attestation.scope != request.scope
                or live_attestation.read_at_ms != frame.read_at_ms
                or lookback_ms <= 0
                or not (frame.start_ms <= live_attestation.window_start_ms
                        < live_attestation.window_end_ms <= frame.read_at_ms)
                or live_attestation.continuity_policy != "capture-continuity-v2"):
            raise refused("live_continuity_unproved", detail="proof does not match request window")
    if any(source.capped for source in frame.sources):
        raise insufficient("source_capped", capped_sources=[
            source.kind for source in frame.sources if source.capped
        ])
    rows = sum(source.returned_rows for source in frame.sources)
    if rows > spec.max_rows:
        raise insufficient("operation_row_budget", max_rows=spec.max_rows, returned_rows=rows)
    anchor = frame.anchor
    if anchor is None:
        raise insufficient("empty_event_tape", required_events=1, available_events=0)
    if anchor.source_quality != "exact_feed":
        raise refused("anchor_not_exact_feed", source_quality=anchor.source_quality)
    stamp = anchor.current.exchange_ts_ms
    covering = [span for span in frame.exclusions if span.start_ts_ms <= stamp < span.end_ts_ms]
    if covering:
        raise refused("anchor_excluded", exclusions=len(covering))
    coverage = _coverage(frame)
    if not frame.offline_fixture and isinstance(live_attestation, LiveAttestation):
        if (live_attestation.window_start_ms > stamp - lookback_ms
                or live_attestation.window_end_ms < stamp):
            raise refused("live_continuity_unproved", detail="proof does not cover anchor and lookback")
        coverage.update({
            "live_eligible": True,
            "continuity": "proven",
            "continuity_policy": live_attestation.continuity_policy,
            "proven_from_ms": live_attestation.window_start_ms,
            "proven_through_ms": live_attestation.window_end_ms,
            "live_read_at_ms": live_attestation.read_at_ms,
        })
    counts = Counter(span.reason for span in frame.exclusions)
    shown = sorted(counts.items())[:8]
    coverage["exclusions_by_reason"] = {
        "counts": dict(shown), "total_reasons": len(counts),
        "remaining_exclusions": len(frame.exclusions) - sum(count for _, count in shown),
    }
    return RunContext(inputs, anchor, coverage)


def input_problem(
    request: ScopedRequest, status: NonOK, code: str, **details: Any,
) -> CalculationEnvelope:
    """Typed result after request validation but before a usable frozen input."""
    spec = _operation(request)
    return CalculationEnvelope(
        operation=spec.name, method_version=spec.method_version, policy_version=spec.policy_version,
        request=request.to_dict(), status=status, reason=Reason(code, details),
        snapshot={"id": None, "as_of_ms": None, "anchor_update_id": None, "read_at_ms": None},
        coverage={"live_eligible": False, "continuity": "not_attested"}, sources=[], result=None,
    )


def evaluate(
    request: ScopedRequest, frame: FrozenFrame | FrozenInputs,
    *, live_attestation: LiveAttestation | None = None,
) -> CalculationEnvelope:
    """Dispatch one normalized request on an immutable, offline or attested snapshot."""
    spec = _operation(request)
    echo = request.to_dict()
    # Direct Python callers use the same typed validation as wire callers.
    # A forged/wrong request type cannot reach a reader or the evaluator.
    encoded = json.dumps(echo, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    if len(encoded) > MAX_REQUEST_BYTES:
        raise InvalidRequest("invalid_request_size", "request")
    request = spec.parse(echo)
    echo = request.to_dict()
    inputs = frame if isinstance(frame, FrozenInputs) else FrozenInputs(frame)
    tape_coverage = _coverage(inputs.frame)
    snapshot = _snapshot(inputs)
    sources = [{"series": "best_quote_tape", **asdict(source)} for source in inputs.frame.sources]
    if inputs.fit_history is not None:
        sources.append(inputs.fit_history.source_ref())

    coverage = tape_coverage

    def envelope(
        status: Status, reason: Reason | None, result: dict[str, Any] | None,
    ) -> CalculationEnvelope:
        return CalculationEnvelope(
            spec.name, spec.method_version, spec.policy_version, echo, status, reason,
            snapshot, coverage, sources, result,
        )

    try:
        context = _admit(request, spec, inputs, live_attestation=live_attestation)
        coverage = context.coverage
        with localcontext(ARITHMETIC):
            result = envelope("ok", None, spec.run(request, context))
    except DomainDisposition as exc:
        result = envelope(exc.status, exc.reason, None)
    except Exception:
        coverage = tape_coverage
        result = envelope("error", Reason("calculation_failed", {}), None)
    try:
        result.to_bytes()  # Budget applies in-process too, not just at transport.
    except ResultTooLarge:
        coverage = tape_coverage
        return envelope("error", Reason("result_budget_exceeded", {}), None)
    except (TypeError, ValueError, ArithmeticError, RecursionError):
        coverage = tape_coverage
        return envelope("error", Reason("result_encoding_failed", {}), None)
    if result.status == "ok":
        try:
            validate_success(spec.name, result.to_dict()["result"])
        except ValueError:
            coverage = tape_coverage
            return envelope("error", Reason("result_contract_mismatch", {}), None)
    return result
