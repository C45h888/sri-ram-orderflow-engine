"""Causal, event-keyed Route C populations over a frozen best-quote fixture.

Keep the native OLS and purged split unchanged. This wrapper changes the label
join: after each native horizon only a bounded observation delay is allowed,
and a path must pass the quality checks through the actual resolving quote.
"""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field, replace
from decimal import Decimal, localcontext
from typing import Any

from market_service.microstructure.contracts import FeatureVector, ForwardFit, ForwardObservation, OrderBookEvent
from market_service.microstructure.fitting_common import _degraded_ranges, replay_interval_prefixes
from market_service.microstructure.fitting_route_c import (
    FORWARD_BUCKET_MS, FORWARD_HORIZONS_MS, build_feature_vector, fit_forward_ols,
)
from market_service.microstructure.microprice import mid
from market_service.runtime.scope import Scope

from .contracts import decimal_text
from .frame import ARITHMETIC
from .operation import RunContext, insufficient

LABEL_VERSION = "first-observed-mid-bounded-delay-v1"
OBSERVATION_DELAY_MS = {1_000: 250, 5_000: 500, 30_000: 1_000, 60_000: 2_000}
MAX_FORWARD_ROWS = 20_000
MAX_LOOKBACK_MINUTES = 120
DEFAULT_LOOKBACK_MINUTES = 30
FEATURE_UNITS = {
    "ad_10s": "base_quantity", "dmu": "quote_price", "obi_top": "ratio",
    "ofi_10s": "base_quantity", "skew_bps": "basis_points", "spread_bps": "basis_points",
}
_FIT_FEATURE_KEYS = tuple(sorted(FEATURE_UNITS))
_PRICE_SOURCE = "microstructure_mid"


def _key(event: OrderBookEvent) -> tuple[int, int]:
    return event.current.exchange_ts_ms, event.current.update_id


def digest(payload: object) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class _FeatureTape:
    events: tuple[OrderBookEvent, ...]
    prefixes: list[tuple[Decimal, Decimal] | None]
    span_starts: list[int]
    span_ends: list[int]

    def vector(self, i: int) -> FeatureVector:
        event = self.events[i]
        q = event.current
        prefix = self.prefixes[i]
        ofi, depth = prefix if prefix is not None else (None, None)
        quality = event.source_quality
        if prefix is None and quality == "exact_feed":
            quality = "capture_gap"
        return build_feature_vector(symbol=q.symbol, venue=q.venue, ts_ms=q.exchange_ts_ms,
                                    ofi=ofi, average_depth=depth, quote=q, quality=quality)


def _feature_tape(ctx: RunContext, lookback_minutes: int) -> _FeatureTape:
    if type(lookback_minutes) is not int or not 1 <= lookback_minutes <= MAX_LOOKBACK_MINUTES:
        raise ValueError("unsupported forward lookback")
    # FrozenFrame orders by exchange time AND update ID; the prefix primitive
    # keeps that order on ties. Never pair a vector with another quote at t.
    events = ctx.window(lookback_minutes * 60_000)
    anchor_key = _key(ctx.anchor)
    events = tuple(e for e in events if _key(e) <= anchor_key)
    if len(events) > MAX_FORWARD_ROWS:
        raise insufficient("source_budget_exceeded", limit=MAX_FORWARD_ROWS, available=len(events))

    merged: list[tuple[int, int]] = []
    for start, end in _degraded_ranges(ctx.spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    spans = [{"start_ts_ms": start, "end_ts_ms": end, "quality": "gap"} for start, end in merged]
    prefixes = replay_interval_prefixes(list(events), interval_ms=FORWARD_BUCKET_MS, degraded_spans=spans)
    return _FeatureTape(events, prefixes, [start for start, _ in merged], [end for _, end in merged])


def latest_forward_feature(ctx: RunContext, lookback_minutes: int) -> tuple[FeatureVector | None, int, int]:
    """Build only the as-of vector when the caller does not need labels."""
    with localcontext(ARITHMETIC):
        tape = _feature_tape(ctx, lookback_minutes)
        return (tape.vector(len(tape.events) - 1) if tape.events else None,
                len(tape.events), sum(prefix is not None for prefix in tape.prefixes))


@dataclass(frozen=True, slots=True)
class _PairRef:
    anchor_update_id: int
    anchor_mid: Decimal
    endpoint_ids: dict[int, int]


@dataclass(slots=True)
class ForwardPopulation:
    scope: Scope
    tick_size: Decimal
    frame_id: str
    requested_start_ms: int
    as_of_ms: int
    pairs: list[ForwardObservation]
    _refs: list[_PairRef]
    _exclusions: dict[int, Counter[str]]
    _fits: dict[int, ForwardFit] = field(default_factory=dict)

    @property
    def x(self) -> FeatureVector | None:
        return self.pairs[-1].x if self.pairs else None

    def label_summary(self, horizon_ms: int) -> dict[str, Any]:
        counts = self._exclusions[horizon_ms]
        excluded = sum(counts.values())
        return {
            "label_version": LABEL_VERSION,
            "label_source": _PRICE_SOURCE,
            "horizon_ms": horizon_ms,
            "max_observation_delay_ms": OBSERVATION_DELAY_MS[horizon_ms],
            "requested_start_ms": self.requested_start_ms,
            "first_anchor_ms": self.pairs[0].x.ts_ms if self.pairs else None,
            "cutoff_ms": self.as_of_ms,
            "candidate_anchors": len(self.pairs),
            "usable": len(self.pairs) - excluded,
            "excluded": excluded,
            "exclusion_counts": dict(counts),
        }

    def fit(self, horizon_ms: int) -> ForwardFit:
        """Return the native fit (including insufficient fits), never a bridge."""
        if horizon_ms not in self._fits:
            with localcontext(ARITHMETIC):
                fit, _ = fit_forward_ols(
                    self.pairs, symbol=self.scope.symbol, venue=self.scope.venue,
                    horizon_ms=horizon_ms, feature_keys=list(_FIT_FEATURE_KEYS),
                )
            # Retain the underlying OLS fit ID/input hash for the pure split
            # verifier. Add a distinct identity covering this label policy and
            # the frozen event keys (the legacy hash only binds timestamps).
            self._fits[horizon_ms] = replace(fit, numerical_diagnostics={
                **fit.numerical_diagnostics, "label_version": LABEL_VERSION,
                "label_population_id": self.label_population_id(horizon_ms, fit.input_hash),
                "max_observation_delay_ms": OBSERVATION_DELAY_MS[horizon_ms],
            })
        return self._fits[horizon_ms]

    def label_population_id(self, horizon_ms: int, fit_input_hash: str) -> str:
        # Fit hash already binds vectors, tick labels, exclusions and resolved
        # exchange timestamps. Bind update IDs and exact quote displacements
        # too: reliability scores inclusive comparisons on the quote moves.
        return digest([
            LABEL_VERSION, horizon_ms, OBSERVATION_DELAY_MS[horizon_ms],
            self.frame_id, self.requested_start_ms, self.as_of_ms, fit_input_hash,
            [[ref.anchor_update_id, ref.endpoint_ids.get(horizon_ms), pair.y_quote.get(horizon_ms)]
             for pair, ref in zip(self.pairs, self._refs, strict=True)],
        ])

    def pair_details(self, horizon_ms: int, limit: int) -> dict[str, Any]:
        """Return the most recent eligible pairs, ordered chronologically."""
        rows = []
        for pair, ref in zip(reversed(self.pairs), reversed(self._refs), strict=True):
            if horizon_ms not in ref.endpoint_ids:
                continue
            endpoint_ms = pair.resolved_target_ts_ms[horizon_ms]
            rows.append({
                "anchor_ts_ms": pair.x.ts_ms,
                "anchor_update_id": ref.anchor_update_id,
                "anchor_mid": decimal_text(ref.anchor_mid),
                "feature_input_hash": pair.x.input_hash,
                "endpoint_ts_ms": endpoint_ms,
                "endpoint_update_id": ref.endpoint_ids[horizon_ms],
                "observation_delay_ms": endpoint_ms - pair.x.ts_ms - horizon_ms,
                "y_ticks": pair.y_ticks[horizon_ms],
                "y_quote": pair.y_quote[horizon_ms],
            })
            if len(rows) == limit:
                break
        return {"total": self.label_summary(horizon_ms)["usable"], "returned": len(rows),
                "selection": "latest_usable_by_event_key_in_ascending_order", "rows": rows[::-1]}


def build_forward_population(ctx: RunContext, lookback_minutes: int) -> ForwardPopulation:
    """Build one all-native population, including censored rows, for fit and audit.

    The first quote at or after each nominal endpoint wins, even on timestamp
    ties. If that quote is late, missing, or across an outage, censor it; don't
    search ahead for a better quote. Endpoint cursors sweep once per horizon.
    """
    tick = ctx.frame.tick.size
    cut = ctx.as_of_ms
    pairs: list[ForwardObservation] = []
    refs: list[_PairRef] = []
    exclusions: dict[int, Counter[str]] = {h: Counter() for h in FORWARD_HORIZONS_MS}
    cursors = dict.fromkeys(FORWARD_HORIZONS_MS, 0)
    with localcontext(ARITHMETIC):
        tape = _feature_tape(ctx, lookback_minutes)
        stamps = [event.current.exchange_ts_ms for event in tape.events]
        mids = [mid(event.current) for event in tape.events]
        # Count degraded events by event index, in addition to timestamp spans.
        # A degraded earlier/later tie must not masquerade as a different quote.
        degraded_through = [0]
        for prefix in tape.prefixes:
            degraded_through.append(degraded_through[-1] + int(prefix is None))
        for i, ts in enumerate(stamps):
            vector = tape.vector(i)
            next_span = bisect_right(tape.span_ends, ts)
            y_quote: dict[int, str | None] = {}
            y_ticks: dict[int, str | None] = {}
            endpoint_times: dict[int, int] = {}
            endpoint_ids: dict[int, int] = {}
            excluded: dict[int, str] = {}
            for horizon in FORWARD_HORIZONS_MS:
                nominal = ts + horizon
                j = max(i + 1, cursors[horizon])
                while j < len(stamps) and stamps[j] < nominal:
                    j += 1
                cursors[horizon] = j
                if vector.quality != "exact_feed":
                    reason = "anchor_not_exact_feed"
                elif j == len(stamps) or stamps[j] > cut:
                    reason = "endpoint_missing_at_cutoff"
                elif (degraded_through[j + 1] != degraded_through[i + 1]
                      or (next_span < len(tape.span_starts) and tape.span_starts[next_span] <= stamps[j])):
                    reason = "label_path_gap"
                elif stamps[j] - nominal > OBSERVATION_DELAY_MS[horizon]:
                    reason = "observation_delay_exceeded"
                else:
                    reason = None

                if reason is not None:
                    y_quote[horizon] = y_ticks[horizon] = None
                    excluded[horizon] = reason
                    exclusions[horizon][reason] += 1
                else:
                    endpoint_times[horizon] = stamps[j]
                    endpoint_ids[horizon] = tape.events[j].current.update_id
                    move = mids[j] - mids[i]
                    y_quote[horizon] = decimal_text(move)
                    y_ticks[horizon] = decimal_text(move / tick)
            pairs.append(ForwardObservation(vector, y_ticks, y_quote, _PRICE_SOURCE, excluded,
                                            resolved_target_ts_ms=endpoint_times))
            refs.append(_PairRef(tape.events[i].current.update_id, mids[i], endpoint_ids))
    return ForwardPopulation(ctx.frame.scope, tick, ctx.frame.snapshot_id,
                             cut - lookback_minutes * 60_000, cut, pairs, refs, exclusions)
