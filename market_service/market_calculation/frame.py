"""Freeze bounded best-quote inputs. The source readers are deliberately separate.

Availability clocks and watermarks are supplied by trusted acquisition code.
They are not an atomic cross-store snapshot or a continuity attestation. V1
scores only a declared offline fixture; retained live inputs alone are unknown.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, localcontext
from typing import Literal

from market_service.microstructure.contracts import (
    MICROSTRUCTURE_SCHEMA_VERSION, BestQuoteState, OrderBookEvent,
)
from market_service.microstructure.continuity import DEFAULT_POLICY
from market_service.microstructure.fitting_common import ARITHMETIC
from market_service.microstructure.ofi import event_contribution
from market_service.microstructure.target_replay import MAX_EVENT_GAP_MS
from market_service.runtime.scope import Scope

from .contracts import decimal_text

# v2: the quote clock rule now uses the capture-continuity policy bound
# instead of zero tolerance. A v1 frame document is not loadable under v2;
# recompute and re-tag historical frames rather than reloading them.
FRAME_VERSION = "best-quote-frame-v2"
# Admissible skew between two independent capture clocks (exchange event time
# vs local receive time). One owner: the versioned continuity policy that
# already admits the same evidence — `verify_continuity` degrades only below
# `-max_clock_skew_ms`. A zero-tolerance frame rejected windows its own policy
# had proven, so ordinary sub-second receive jitter failed a whole evaluation.
CLOCK_SKEW_MS = DEFAULT_POLICY.max_clock_skew_ms
MAX_ROWS = 50_000
MAX_SPANS = 512
MAX_SPAN_MS = 24 * 60 * 60_000
MAX_FRAME_BYTES = 64 * 1024 * 1024
_PRIORITY = {"postgres": 0, "redis": 1, "fixture": 2}
_QUOTE_VALUES = ("bid_price", "bid_qty", "ask_price", "ask_qty")
_DECIMAL = re.compile(r"-?[0-9]{1,16}(?:\.[0-9]{1,18})?")


class FrameError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class TickEvidence:
    """Pinned instrument units, from a trusted source, not from request arguments."""

    scope: Scope
    size: Decimal
    price_unit: str
    source: str
    version: str
    observed_at_ms: int


@dataclass(frozen=True, slots=True)
class TapeRow:
    event: OrderBookEvent
    available_at_ms: int  # PG insertion time or Redis stream clock, not exchange time.


@dataclass(frozen=True, slots=True)
class TapeSlice:
    kind: Literal["postgres", "redis", "fixture"]
    cutoff_ms: int
    watermark: str
    rows: tuple[TapeRow, ...]
    capped: bool = False


@dataclass(frozen=True, slots=True)
class SourceRef:
    kind: str
    cutoff_ms: int
    watermark: str
    returned_rows: int
    eligible_rows: int
    capped: bool
    rows_digest: str


@dataclass(frozen=True, slots=True, order=True)
class Exclusion:
    start_ts_ms: int
    end_ts_ms: int
    reason: str

    def to_replay_span(self) -> dict[str, int | str]:
        return {"start_ts_ms": self.start_ts_ms, "end_ts_ms": self.end_ts_ms,
                "quality": "sequence_gap"}


@dataclass(frozen=True, slots=True)
class FrozenFrame:
    snapshot_id: str
    scope: Scope
    read_at_ms: int
    start_ms: int
    tick: TickEvidence
    slices: tuple[TapeSlice, ...]
    events: tuple[OrderBookEvent, ...]
    sources: tuple[SourceRef, ...]
    exclusions: tuple[Exclusion, ...]
    offline_fixture: bool
    duplicates: int

    @property
    def anchor(self) -> OrderBookEvent | None:
        return self.events[-1] if self.events else None


def registered_tick_evidence(scope: Scope) -> TickEvidence:
    """Resolve the versioned static instrument registry without network or store I/O."""
    from market_service.microstructure.tick import (
        TICK_TABLE_OBSERVED_AT_MS, TICK_TABLE_PRICE_UNITS, TICK_TABLE_SOURCES,
        TICK_TABLE_VERSION, resolve_tick_size,
    )

    key = (scope.symbol, scope.venue)
    try:
        return TickEvidence(
            scope=scope, size=resolve_tick_size(*key), price_unit=TICK_TABLE_PRICE_UNITS[key],
            source=TICK_TABLE_SOURCES[scope.venue], version=TICK_TABLE_VERSION,
            observed_at_ms=TICK_TABLE_OBSERVED_AT_MS,
        )
    except KeyError as exc:
        raise FrameError("tick_metadata_unavailable") from exc


def _ms(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**53 - 1


def _token(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 160
            and value.isascii() and value.isprintable())


def _bounded_decimal(value: object) -> bool:
    return (isinstance(value, Decimal) and value.is_finite()
            and value.copy_abs() < Decimal("1e16") and value.as_tuple().exponent >= -18)


def _checked_quote(
    quote: BestQuoteState, scope: Scope, tick: Decimal, *, bootstrap_previous: bool = False,
) -> BestQuoteState:
    if not isinstance(quote, BestQuoteState):
        raise FrameError("invalid_quote")
    if (quote.symbol, quote.venue) != (scope.symbol, scope.venue):
        raise FrameError("scope_mismatch")
    # A REST bootstrap quote has no exchange timestamp. The capture code
    # records 0 deliberately and labels the first transition ``bootstrap``.
    # Preserve that boundary; never generalize zero to an ordinary quote.
    if (not (_ms(quote.exchange_ts_ms) or bootstrap_previous
             and type(quote.exchange_ts_ms) is int and quote.exchange_ts_ms == 0)
            or not _ms(quote.received_ts_ms)
            or type(quote.update_id) is not int or not 0 <= quote.update_id < 2**63):
        raise FrameError("invalid_quote_order")
    if (type(quote.schema_version) is not int
            or quote.schema_version != MICROSTRUCTURE_SCHEMA_VERSION):
        raise FrameError("invalid_quote_schema")
    # Exchange and local-receive clocks are independent, so only skew beyond
    # the policy bound means the two sources are not comparable. Intra-writer
    # ordering (previous -> current) and availability (published before
    # received) stay exact: both are single-clock causality guards, not skew.
    if quote.exchange_ts_ms - quote.received_ts_ms > CLOCK_SKEW_MS:
        raise FrameError("incompatible_source_clocks")
    values = {field: getattr(quote, field) for field in _QUOTE_VALUES}
    if not all(_bounded_decimal(value) for value in values.values()):
        raise FrameError("invalid_quote")
    try:
        quote.validate()
    except ValueError as exc:
        raise FrameError("invalid_quote") from exc
    # Do not require the *midpoint* to be a whole tick: a one-tick spread
    # naturally puts it on a half tick. Prices on both sides must fit the grid.
    if quote.bid_price % tick or quote.ask_price % tick:
        raise FrameError("tick_grid_mismatch")
    return replace(quote, **{
        field: Decimal(decimal_text(value)) for field, value in values.items()
    })


def _checked_event(event: OrderBookEvent, scope: Scope, tick: Decimal) -> OrderBookEvent:
    if not isinstance(event, OrderBookEvent):
        raise FrameError("invalid_event")
    if not _token(event.source_quality):
        raise FrameError("invalid_quote_quality")
    if (type(event.schema_version) is not int
            or event.schema_version != MICROSTRUCTURE_SCHEMA_VERSION):
        raise FrameError("invalid_event_schema")
    previous = _checked_quote(
        event.previous, scope, tick, bootstrap_previous=event.source_quality == "bootstrap",
    )
    current = _checked_quote(event.current, scope, tick)
    if current.exchange_ts_ms < previous.exchange_ts_ms or current.update_id <= previous.update_id:
        raise FrameError("invalid_quote_order")
    if current.received_ts_ms < previous.received_ts_ms:
        raise FrameError("incompatible_source_clocks")
    contribution = event_contribution(previous, current)
    if not _bounded_decimal(event.contribution) or event.contribution != contribution:
        raise FrameError("invalid_contribution")
    # Best-quote v1 excludes the optional L2 projection from both replay and
    # identity. A future L2-dependent operation must freeze its inputs as well.
    return replace(event, previous=previous, current=current, l2=None,
                   contribution=Decimal(decimal_text(contribution)))


def _update(digest, value: object) -> None:
    digest.update(json.dumps(value, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode("ascii"))
    digest.update(b"\n")


def freeze_frame(
    *, scope: Scope, read_at_ms: int, start_ms: int, tick: TickEvidence,
    slices: tuple[TapeSlice, ...], exclusions: tuple[Exclusion, ...] = (),
    offline_fixture: bool = False,
) -> FrozenFrame:
    """Stable durable-first merge and identity on one bounded, offline view.

    `offline_fixture` is trusted test/replay metadata, not a wire request
    field. It declares the intended use; it is not continuity or live-admission
    proof.
    """
    if (not isinstance(scope, Scope) or not _ms(read_at_ms) or not _ms(start_ms)
            or not 0 < read_at_ms - start_ms <= MAX_SPAN_MS
            or type(offline_fixture) is not bool):
        raise FrameError("invalid_read_bounds")
    if (not isinstance(tick, TickEvidence) or tick.scope != scope or not _bounded_decimal(tick.size)
            or tick.size <= 0 or not _token(tick.price_unit) or not _token(tick.source)
            or not _token(tick.version)
            or not _ms(tick.observed_at_ms) or tick.observed_at_ms > read_at_ms):
        raise FrameError("tick_metadata_unavailable")
    tick = replace(tick, size=Decimal(decimal_text(tick.size)))
    if (not isinstance(slices, tuple) or not 1 <= len(slices) <= len(_PRIORITY)
            or any(not isinstance(source, TapeSlice) or not isinstance(source.rows, tuple)
                   for source in slices)
            or sum(len(s.rows) for s in slices) > MAX_ROWS):
        raise FrameError("source_budget_exceeded")
    if not isinstance(exclusions, tuple) or len(exclusions) > MAX_SPANS or any(
        not isinstance(span, Exclusion) or not _ms(span.start_ts_ms)
        or not _ms(span.end_ts_ms)
        or not span.start_ts_ms < span.end_ts_ms <= read_at_ms + 1 or not _token(span.reason)
        for span in exclusions
    ):
        raise FrameError("invalid_exclusions")
    if (any(type(s.kind) is not str or s.kind not in _PRIORITY for s in slices)
            or len({s.kind for s in slices}) != len(slices)):
        raise FrameError("invalid_sources")

    refs: list[SourceRef] = []
    saved_slices: list[TapeSlice] = []
    rows: dict[tuple[int, int], OrderBookEvent] = {}
    duplicate_count = 0
    with localcontext(ARITHMETIC):
        for source in sorted(slices, key=lambda s: _PRIORITY[s.kind]):
            if (not _ms(source.cutoff_ms) or source.cutoff_ms > read_at_ms
                    or not _token(source.watermark) or type(source.capped) is not bool):
                raise FrameError("invalid_source_cutoff")
            used = 0
            normalized_rows = []
            for row in source.rows:
                if not isinstance(row, TapeRow):
                    raise FrameError("invalid_source_row")
                if not _ms(row.available_at_ms):
                    raise FrameError("invalid_source_clock")
                event = _checked_event(row.event, scope, tick.size)
                q = event.current
                if row.available_at_ms < q.received_ts_ms:
                    raise FrameError("incompatible_source_clocks")
                normalized_rows.append((row.available_at_ms, event))
                if (row.available_at_ms > source.cutoff_ms
                        or not start_ms <= q.exchange_ts_ms <= read_at_ms):
                    continue
                used += 1
                key = event.current.exchange_ts_ms, event.current.update_id
                if key in rows:
                    if rows[key] != event:
                        raise FrameError("conflicting_tape_rows")
                    duplicate_count += 1
                else:
                    rows[key] = event
            rows_digest = hashlib.sha256()
            normalized_rows.sort(key=lambda item: (
                item[0], item[1].current.exchange_ts_ms, item[1].current.update_id,
                json.dumps(item[1].to_dict(), sort_keys=True, separators=(",", ":")),
            ))
            for available_at_ms, event in normalized_rows:
                _update(rows_digest, [available_at_ms, event.to_dict()])
            saved_slices.append(replace(source, rows=tuple(
                TapeRow(event, available_at_ms) for available_at_ms, event in normalized_rows
            )))
            refs.append(SourceRef(source.kind, source.cutoff_ms, source.watermark,
                                  len(source.rows), used, source.capped,
                                  rows_digest.hexdigest()))

    events = tuple(rows[k] for k in sorted(rows))
    spans = set(exclusions)
    if events:
        first = events[0]
        lo, hi = first.previous.exchange_ts_ms, first.current.exchange_ts_ms
        if lo and hi - lo >= MAX_EVENT_GAP_MS and max(start_ms, lo + 1) < hi:
            spans.add(Exclusion(max(start_ms, lo + 1), hi, "observation_hole"))
    for a, b in zip(events, events[1:]):
        lo, hi = a.current.exchange_ts_ms, b.current.exchange_ts_ms
        if hi - lo >= MAX_EVENT_GAP_MS:
            spans.add(Exclusion(lo + 1, hi, "observation_hole"))
        # An unchanged BBO does not publish an event, so update IDs and clocks
        # may advance between two published transitions. A changed BBO cannot
        # be explained that way: at least one quote transition is missing or a
        # new capture segment began. Keep the full time grid and mark it.
        if b.source_quality == "bootstrap":
            reason = "capture_boundary"
        elif (b.previous.update_id < a.current.update_id
              or b.previous.exchange_ts_ms < lo
              or b.previous.received_ts_ms < a.current.received_ts_ms):
            reason = "incompatible_transition_order"
        elif any(getattr(a.current, field) != getattr(b.previous, field) for field in _QUOTE_VALUES):
            reason = "missing_quote_transition"
        else:
            reason = None
        if reason is not None:
            spans.add(Exclusion(min(lo + 1, hi), hi + 1, reason))
    if len(spans) > MAX_SPANS:
        raise FrameError("exclusion_budget_exceeded")
    ordered_spans = tuple(sorted(spans))
    digest = hashlib.sha256()
    _update(digest, [FRAME_VERSION, scope.to_state(), read_at_ms, start_ms,
                     [decimal_text(tick.size), tick.price_unit, tick.source, tick.version,
                      tick.observed_at_ms],
                     [asdict(ref) for ref in refs], [asdict(span) for span in ordered_spans],
                     offline_fixture, duplicate_count])
    for event in events:
        _update(digest, event.to_dict())
    return FrozenFrame(f"snapshot-{digest.hexdigest()}", scope, read_at_ms, start_ms, tick,
                        tuple(saved_slices), events, tuple(refs), ordered_spans, offline_fixture,
                       duplicate_count)


def frame_to_document(frame: FrozenFrame) -> dict[str, object]:
    """Serialize one frozen frame for an offline, independently checkable replay."""
    if not isinstance(frame, FrozenFrame):
        raise FrameError("invalid_frame")
    sources = []
    for source in frame.slices:
        rows = []
        for row in source.rows:
            rows.append({"available_at_ms": row.available_at_ms, "event": row.event.to_dict()})
        sources.append({
            "kind": source.kind, "cutoff_ms": source.cutoff_ms,
            "watermark": source.watermark, "capped": source.capped, "rows": rows,
        })
    return {
        "frame_version": FRAME_VERSION, "snapshot_id": frame.snapshot_id,
        "scope": frame.scope.to_state(), "read_at_ms": frame.read_at_ms,
        "start_ms": frame.start_ms, "offline_fixture": frame.offline_fixture,
        "tick": {
            "size": decimal_text(frame.tick.size), "price_unit": frame.tick.price_unit,
            "source": frame.tick.source, "version": frame.tick.version,
            "observed_at_ms": frame.tick.observed_at_ms,
        },
        "sources": sources,
        "exclusions": [asdict(span) for span in frame.exclusions],
    }


def _document_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise FrameError("invalid_frame_document")
        result[key] = value
    return result


def _invalid_document_constant(_: str) -> None:
    raise FrameError("invalid_frame_document")


def _expect_fields(value: object, names: set[str]) -> dict:
    if not isinstance(value, dict) or value.keys() != names:
        raise FrameError("invalid_frame_document")
    return value


def _expect_decimal(value: object) -> Decimal:
    if type(value) is not str or len(value) > 36 or _DECIMAL.fullmatch(value) is None:
        raise FrameError("invalid_frame_document")
    return Decimal(value)


def _document_quote(value: object) -> BestQuoteState:
    row = _expect_fields(value, {
        "schema_version", "symbol", "venue", "update_id", "exchange_ts_ms", "received_ts_ms",
        *_QUOTE_VALUES,
    })
    return BestQuoteState(**{**row, **{key: _expect_decimal(row[key]) for key in _QUOTE_VALUES}})


def _document_event(value: object) -> OrderBookEvent:
    row = _expect_fields(value, {
        "schema_version", "event_type", "source_quality", "contribution", "previous", "current",
    })
    if row["event_type"] != "best_quote_transition":
        raise FrameError("invalid_frame_document")
    return OrderBookEvent(
        previous=_document_quote(row["previous"]), current=_document_quote(row["current"]),
        contribution=_expect_decimal(row["contribution"]), source_quality=row["source_quality"],
        schema_version=row["schema_version"],
    )


def frame_from_document(document: object) -> FrozenFrame:
    """Rebuild and re-hash a frame; a changed payload cannot keep its old ID."""
    try:
        document = _expect_fields(document, {
            "frame_version", "snapshot_id", "scope", "read_at_ms", "start_ms",
            "offline_fixture", "tick", "sources", "exclusions",
        })
        if document["frame_version"] != FRAME_VERSION:
            raise FrameError("invalid_frame_document")
        scope_row = _expect_fields(document["scope"], {"symbol", "venue"})
        scope = Scope(**scope_row)
        if scope.to_state() != scope_row:
            raise FrameError("invalid_frame_document")
        tick_row = _expect_fields(document["tick"], {
            "size", "price_unit", "source", "version", "observed_at_ms",
        })
        tick = TickEvidence(
            scope=scope, size=_expect_decimal(tick_row["size"]),
            price_unit=tick_row["price_unit"], source=tick_row["source"],
            version=tick_row["version"], observed_at_ms=tick_row["observed_at_ms"],
        )
        if (not isinstance(document["sources"], list)
                or not 1 <= len(document["sources"]) <= len(_PRIORITY)
                or not isinstance(document["exclusions"], list)
                or len(document["exclusions"]) > MAX_SPANS):
            raise FrameError("invalid_frame_document")
        slices = []
        returned = 0
        for source in document["sources"]:
            source = _expect_fields(source, {"kind", "cutoff_ms", "watermark", "capped", "rows"})
            if not isinstance(source["rows"], list):
                raise FrameError("invalid_frame_document")
            returned += len(source["rows"])
            if returned > MAX_ROWS:
                raise FrameError("source_budget_exceeded")
            rows = []
            for row in source["rows"]:
                row = _expect_fields(row, {"event", "available_at_ms"})
                rows.append(TapeRow(_document_event(row["event"]), row["available_at_ms"]))
            slices.append(TapeSlice(
                kind=source["kind"], cutoff_ms=source["cutoff_ms"],
                watermark=source["watermark"], rows=tuple(rows), capped=source["capped"],
            ))
        exclusions = tuple(
            Exclusion(**_expect_fields(span, {"start_ts_ms", "end_ts_ms", "reason"}))
            for span in document["exclusions"]
        )
        frame = freeze_frame(
            scope=scope, read_at_ms=document["read_at_ms"], start_ms=document["start_ms"],
            tick=tick, slices=tuple(slices), exclusions=exclusions,
            offline_fixture=document["offline_fixture"],
        )
    except FrameError:
        raise
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise FrameError("invalid_frame_document") from exc
    if frame.snapshot_id != document.get("snapshot_id"):
        raise FrameError("snapshot_id_mismatch")
    return frame


def frame_to_bytes(frame: FrozenFrame) -> bytes:
    body = json.dumps(frame_to_document(frame), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")
    if len(body) > MAX_FRAME_BYTES:
        raise FrameError("input_budget_exceeded")
    return body


def frame_from_bytes(payload: bytes) -> FrozenFrame:
    if not isinstance(payload, bytes) or len(payload) > MAX_FRAME_BYTES:
        raise FrameError("input_budget_exceeded")
    try:
        document = json.loads(payload.decode("utf-8"), object_pairs_hook=_document_fields,
                              parse_constant=_invalid_document_constant)
    except FrameError:
        raise
    except (ValueError, RecursionError) as exc:
        raise FrameError("invalid_frame_document") from exc
    return frame_from_document(document)
