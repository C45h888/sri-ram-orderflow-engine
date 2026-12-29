"""Offline first-passage replay of frozen, pre-specified target hypotheses.

Observe best-quote midpoints in (as_of_ms, expires_at_ms], not trades, candles
or interpolated prices. The caller supplies the original prediction and OFI;
this module neither fits a model nor infers those inputs from later events.
Exchange time is the only clock. A resolved barrier is final even if the tape
later degrades, but comparisons wait for the entire horizon to mature.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation, localcontext
from itertools import accumulate

from market_service.runtime.horizons import LONG_HORIZONS_MS

from .contracts import MICROSTRUCTURE_SCHEMA_VERSION, BestQuoteState, OrderBookEvent
from .fitting_common import ARITHMETIC
from .microprice import mid

TARGET_REPLAY_VERSION = "target-before-invalidation-v3"
# Same discontinuity backstop as replay_adapter; no dependency on the I/O plane.
MAX_EVENT_GAP_MS = 15_000
_BLOCK = 64
_INF = Decimal("Infinity")
_NUMBER = re.compile(r"-?[0-9]{1,64}(?:\.[0-9]{1,64})?(?:[eE][+-]?[0-9]{1,4})?")


def _timestamp(row: dict, key: str) -> int:
    value = row.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"{key} must be a non-negative integer timestamp")
    return value


def _number(row: dict, key: str) -> Decimal:
    value = row.get(key)
    if type(value) is not str or len(value) > 160 or _NUMBER.fullmatch(value) is None:
        raise ValueError(f"invalid decimal string for {key}")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal string for {key}") from exc
    if (not number.is_finite() or number.adjusted() > 64 or number.adjusted() < -64
            or (key != "ofi" and number <= 0)):
        raise ValueError(f"invalid decimal string for {key}")
    return number


_QUOTE_FIELDS = {
    "schema_version", "symbol", "venue", "update_id", "exchange_ts_ms", "received_ts_ms",
    "bid_price", "bid_qty", "ask_price", "ask_qty",
}
_QUOTE_INTEGERS = ("schema_version", "update_id", "exchange_ts_ms", "received_ts_ms")
_QUOTE_DECIMALS = ("bid_price", "bid_qty", "ask_price", "ask_qty")


def _bound_quote(payload: object) -> BestQuoteState:
    """Read only the canonical shape emitted by ``BestQuoteState.to_dict``."""
    if type(payload) is not dict or payload.keys() != _QUOTE_FIELDS:
        raise ValueError("invalid bound reference quote")
    if (any(type(payload[name]) is not int for name in _QUOTE_INTEGERS)
            or payload["schema_version"] != MICROSTRUCTURE_SCHEMA_VERSION
            or any(type(payload[name]) is not str for name in ("symbol", "venue", *_QUOTE_DECIMALS))):
        raise ValueError("invalid bound reference quote")
    try:
        values = {name: Decimal(payload[name]) for name in _QUOTE_DECIMALS}
        if any(not value.is_finite() for value in values.values()):
            raise ValueError("invalid bound reference quote")
        quote = BestQuoteState(
            symbol=payload["symbol"], venue=payload["venue"], update_id=payload["update_id"],
            exchange_ts_ms=payload["exchange_ts_ms"], received_ts_ms=payload["received_ts_ms"],
            schema_version=payload["schema_version"], **values,
        )
        quote.validate()
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise ValueError("invalid bound reference quote") from exc
    if quote.to_dict() != payload:
        raise ValueError("invalid bound reference quote")
    return quote


def _spans(spans: list[dict], symbol: str, venue: str) -> list[tuple[int, int, str]]:
    gaps = []
    for span in spans:
        if (span.get("quality") == "exact_feed" or span.get("venue", venue) != venue
                or span.get("symbol", symbol).upper() != symbol):
            continue
        start, end = _timestamp(span, "start_ts_ms"), _timestamp(span, "end_ts_ms")
        if end < start:
            raise ValueError("degraded span ends before it starts")
        if end > start:
            gaps.append((start, end, str(span.get("quality") or "capture_gap")))
    return gaps


def advancing_transition(event: OrderBookEvent) -> bool:
    """Check the update and receive order inside one observed transition."""
    prev, current = event.previous, event.current
    return (all(type(v) is int and v >= 0 for q in (prev, current)
                for v in (q.update_id, q.received_ts_ms, q.exchange_ts_ms))
            and current.update_id > prev.update_id
            and current.received_ts_ms >= prev.received_ts_ms
            and current.exchange_ts_ms >= prev.exchange_ts_ms)


class _Tape:
    """One market, indexed once for all horizons and overlapping hypotheses."""

    def __init__(self, events: list[OrderBookEvent], gaps: list[tuple[int, int, str]]):
        self.times: list[int] = []
        self.mids: list[Decimal] = []
        self.quotes: list[BestQuoteState] = []
        self.last_ts = events[-1].current.exchange_ts_ms if events else None
        prior = None
        for event in events:
            prev, quote = event.previous, event.current
            ts = quote.exchange_ts_ms
            if type(ts) is not int or ts < 0 or (prior and ts < prior.exchange_ts_ms):
                raise ValueError("expected ordered, non-negative exchange timestamps per market")
            if (prev.symbol.upper(), prev.venue) != (quote.symbol.upper(), quote.venue):
                gaps.append((ts, ts + 1, "cross_market_transition"))
            elif prev.exchange_ts_ms > ts:
                gaps.append((ts, ts + 1, "reversed_transition"))
            elif prior is None:
                # The caller may supply only the transitions *after* issuance.
                # Their first predecessor is start context, never a future label.
                self._record(prev, gaps)
                prior = prev
            if prior is not None:
                last = prior.exchange_ts_ms
                # A discontinuity starts *after* the last good observation.
                if (not advancing_transition(event)
                        or prev.update_id < prior.update_id or prev.exchange_ts_ms < last
                        or prev.received_ts_ms < prior.received_ts_ms):
                    gaps.append((min(last + 1, ts), ts + 1, "incompatible_transition_order"))
                elif ts - last >= MAX_EVENT_GAP_MS:
                    gaps.append((last + 1, ts, "tape_discontinuity"))
                elif (prev.bid_price, prev.ask_price) != (prior.bid_price, prior.ask_price):
                    # Unchanged best quotes can skip update ids, not price changes.
                    gaps.append((min(last + 1, ts), ts + 1, "missing_transition"))
            if event.source_quality != "exact_feed":
                gaps.append((ts, ts + 1, event.source_quality or "degraded_event"))
            self._record(quote, gaps)
            prior = quote

        self.gaps = sorted(gaps)
        # Prefix maxima keep the end-time search valid for nested spans.
        self.gap_ends = list(accumulate((g[1] for g in self.gaps), max))
        # Compact min/max tree: skip entire subtrees inside both barriers.
        # O(events) construction, O(log(events) + block size) per first passage.
        blocks = (len(self.mids) + _BLOCK - 1) // _BLOCK
        self.leaves = 1 << max(0, blocks - 1).bit_length()
        self.bounds = [(_INF, -_INF)] * (2 * self.leaves)
        for block in range(blocks):
            values = self.mids[block * _BLOCK:(block + 1) * _BLOCK]
            self.bounds[self.leaves + block] = min(values), max(values)
        for i in range(self.leaves - 1, 0, -1):
            left, right = self.bounds[2 * i], self.bounds[2 * i + 1]
            self.bounds[i] = min(left[0], right[0]), max(left[1], right[1])

    def _record(self, quote: BestQuoteState, gaps: list[tuple[int, int, str]]) -> None:
        ts = quote.exchange_ts_ms
        try:
            quote.validate()
            value = mid(quote)
            if not value.is_finite():
                raise ValueError("non-finite midpoint")
        except (ArithmeticError, TypeError, ValueError):
            gaps.append((ts, ts + 1, "invalid_quote"))
            return
        self.times.append(ts)
        self.mids.append(value)
        self.quotes.append(quote)

    def gap(self, start: int, through: int) -> str | None:
        index = bisect_right(self.gap_ends, start)
        if index < len(self.gaps) and self.gaps[index][0] <= through:
            return self.gaps[index][2]
        return None

    def crossing(self, start: int, stop: int, low: Decimal, high: Decimal) -> int | None:
        def search(node: int, left: int, right: int) -> int | None:
            if right <= start or stop <= left:
                return None
            smallest, largest = self.bounds[node]
            if low < smallest and largest < high:
                return None
            if node >= self.leaves:
                for i in range(max(left, start), min(right, stop)):
                    if not low < self.mids[i] < high:
                        return i
                return None
            center = (left + right) // 2
            hit = search(2 * node, left, center)
            return hit if hit is not None else search(2 * node + 1, center, right)

        return search(1, 0, self.leaves * _BLOCK)


def _score(h: dict, tape: _Tape) -> dict:
    start, expiry = _timestamp(h, "as_of_ms"), _timestamp(h, "expires_at_ms")
    published = _timestamp(h, "published_at_ms") if "published_at_ms" in h else start
    if published < start:
        raise ValueError("published_at_ms precedes as_of_ms")
    if LONG_HORIZONS_MS.get(h.get("horizon")) != expiry - start:
        raise ValueError("expected 15m, 1h or 4h horizon and matching expires_at_ms")
    if h.get("prediction") not in ("touch", "no_touch", "abstain"):
        raise ValueError("invalid prediction")
    reference, target = _number(h, "reference_price"), _number(h, "target_price")
    stop = _number(h, "invalidation_price") if h.get("invalidation_price") is not None else None
    up = h.get("direction") == "up"
    if h.get("direction") not in ("up", "down") or not (target > reference if up else target < reference):
        raise ValueError("target_price must be beyond reference_price in the stated direction")
    if stop is not None and not (stop < reference if up else stop > reference):
        raise ValueError("invalidation_price must be on the opposite side of reference_price")
    baseline = None
    if h.get("ofi") is not None:
        ofi = _number(h, "ofi")
        baseline = "touch" if (ofi > 0 if up else ofi < 0) else "no_touch"

    matured = tape.last_ts is not None and tape.last_ts >= expiry

    def result(outcome: str, reason: str | None = None, *, ts=None, price=None) -> dict:
        actual = {"reached": "touch", "invalidated": "no_touch", "not_reached": "no_touch"}.get(outcome)
        called = h["prediction"] != "abstain"
        return {
            "hypothesis_id": h["hypothesis_id"], "symbol": h["symbol"].upper(), "venue": h["venue"],
            "horizon": h["horizon"], "as_of_ms": start, "expires_at_ms": expiry,
            "published_at_ms": published, "direction": h["direction"],
            "reference_price": h["reference_price"], "target_price": h["target_price"],
            "invalidation_price": h.get("invalidation_price"), "prediction": h["prediction"],
            "ofi_sign_prediction": baseline, "outcome": outcome, "reason": reason,
            "resolved_at_ms": ts, "resolved_mid": format(price, "f") if price is not None else None,
            "matured": matured, "actual": actual,
            "correct": h["prediction"] == actual if actual is not None and called else None,
        }

    if published >= expiry:
        return result("late", "published_at_or_after_expiry")
    if tape.last_ts is None or tape.last_ts < start:
        return result("pending", "no_market_data_since_as_of")
    first, end = bisect_right(tape.times, start), bisect_right(tape.times, expiry)
    if not first:
        return result("incomplete", "missing_start_quote")
    if reason := tape.gap(tape.times[first - 1], start):
        return result("gap", reason)
    if "reference_quote" in h:
        # New typed hypotheses bind the actual quote, not just its midpoint.
        # Legacy exports without that record keep the earlier midpoint check.
        bound = _bound_quote(h["reference_quote"])
        if ((bound.symbol, bound.venue) != (h["symbol"].upper(), h["venue"])
                or bound.exchange_ts_ms != start or type(h.get("anchor_update_id")) is not int
                or bound.update_id != h["anchor_update_id"]
                or mid(bound) != reference):
            raise ValueError("reference quote does not match the hypothesis anchor")
        if tape.quotes[first - 1] != bound:
            same_time = bisect_left(tape.times, start, hi=first)
            if any(quote == bound for quote in tape.quotes[same_time:first]):
                return result("ambiguous", "additional_at_anchor_quote")
            return result("incomplete", "reference_quote_mismatch")
    elif tape.mids[first - 1] != reference:
        return result("incomplete", "reference_price_mismatch")
    low, high = (stop or -_INF, target) if up else (target, stop or _INF)
    hit = tape.crossing(first, end, low, high)
    through = tape.times[hit] if hit is not None else min(expiry, tape.last_ts)
    if reason := tape.gap(start, through):
        return result("gap", reason)
    if hit is not None:
        if through <= published:
            return result("late", "barrier_at_or_before_publication")
        price = tape.mids[hit]
        upper = price >= high
        # No invented sub-millisecond ordering when both barriers are seen.
        for i in range(hit + 1, bisect_right(tape.times, through, lo=hit + 1, hi=end)):
            if (tape.mids[i] <= low if upper else tape.mids[i] >= high):
                return result("ambiguous", "both_barriers_same_timestamp")
        return result("reached" if upper == up else "invalidated", ts=through, price=price)
    if not matured:
        return result("pending", "tape_ends_before_expiry")
    if first == end:
        return result("incomplete", "no_in_window_quotes")
    return result("not_reached", ts=expiry)


def _rate(count: int, total: int) -> str | None:
    return format(Decimal(count) / total, "f") if total else None


def _summarize(rows: list[dict]) -> dict:
    # Reserve windows by issue time/id, before looking at quality, outcomes or
    # abstentions. Never shorten a window to its (future) first-passage time.
    next_start = 0
    matched = []
    for row in sorted(rows, key=lambda r: (r["as_of_ms"], r["hypothesis_id"])):
        if not row["matured"]:
            row["comparison"] = "not_matured"
        elif row["as_of_ms"] < next_start:
            row["comparison"] = "overlap"
        else:
            next_start = row["expires_at_ms"]
            if row["actual"] is None:
                row["comparison"] = "censored"
            elif row["prediction"] == "abstain":
                row["comparison"] = "abstained"
            elif row["ofi_sign_prediction"] is None:
                row["comparison"] = "missing_ofi"
            else:
                row["comparison"] = "matched"
                matched.append(row)

    counts = Counter(r["comparison"] for r in rows)
    n = len(matched)
    calls = n + counts["missing_ofi"]
    eligible = calls + counts["abstained"]
    predicted_touch = [r for r in matched if r["prediction"] == "touch"]
    reached = sum(r["actual"] == "touch" for r in matched)
    return {
        "symbol": rows[0]["symbol"], "venue": rows[0]["venue"], "horizon": rows[0]["horizon"],
        "n_total": len(rows), "outcomes": dict(Counter(r["outcome"] for r in rows)),
        "n_matured": len(rows) - counts["not_matured"], "n_overlap_excluded": counts["overlap"],
        "n_non_overlapping": eligible + counts["censored"], "n_eligible": eligible,
        "n_abstained": counts["abstained"], "coverage": _rate(calls, eligible),
        "n_missing_ofi": counts["missing_ofi"], "n_matched": n,
        "n_reached": reached, "hit_rate": _rate(reached, n),
        "n_predicted_touch": len(predicted_touch),
        "touch_precision": _rate(sum(r["correct"] for r in predicted_touch), len(predicted_touch)),
        "accuracy": _rate(sum(r["correct"] for r in matched), n),
        "no_move_accuracy": _rate(n - reached, n),
        "ofi_sign_accuracy": _rate(sum(r["ofi_sign_prediction"] == r["actual"] for r in matched), n),
    }


def score_target(hypothesis: dict, events: list[OrderBookEvent], *,
                 degraded_spans: list[dict] | None = None) -> dict:
    """Score a frozen hypothesis. See :func:`score_target_history` for tape semantics."""
    return score_target_history([hypothesis], events, degraded_spans=degraded_spans)["scores"][0]


def score_target_history(hypotheses: list[dict], events: list[OrderBookEvent], *,
                         degraded_spans: list[dict] | None = None) -> dict:
    """Return scores in input order and descriptive, matched forward comparisons.

    Events must be ordered per market. Include the as-of quote (the first
    transition's predecessor is sufficient) and coverage through expiry.
    Non-exact spans are [start_ts_ms, end_ts_ms); optional symbol/venue keys
    restrict their scope. With no published_at_ms, issuance at as_of_ms is
    assumed. The caller, not this replay, must establish input provenance.

    Coverage is non-abstaining calls / eligible independent windows. Rates are
    decimal strings or None: hit_rate is the observed target-first frequency;
    touch_precision conditions on predicted touches. Accuracies use identical
    matched windows with original OFI available. No-move predicts no_touch;
    OFI-sign predicts touch only for strictly aligned flow, not zero. There is
    no training or calibration, and no claim of validation or forecast odds.
    """
    by_market = defaultdict(list)
    for event in events:
        by_market[event.current.symbol.upper(), event.current.venue].append(event)
    tapes = {}
    scores = []
    groups = defaultdict(list)
    with localcontext(ARITHMETIC):
        for h in hypotheses:
            for key in ("hypothesis_id", "symbol", "venue"):
                if not isinstance(h.get(key), str) or not h[key].strip():
                    raise ValueError(f"{key} is required")
            market = h["symbol"].upper(), h["venue"]
            if market not in tapes:
                gaps = _spans(degraded_spans or [], *market)
                tapes[market] = _Tape(by_market[market], gaps)
            row = _score(h, tapes[market])
            scores.append(row)
            groups[(*market, LONG_HORIZONS_MS[h["horizon"]])].append(row)
        summaries = [_summarize(groups[key]) for key in sorted(groups)]
    return {"version": TARGET_REPLAY_VERSION, "validation_status": "unvalidated",
            "scores": scores, "groups": summaries}
