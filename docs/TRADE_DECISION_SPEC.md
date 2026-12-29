# Trade Decision Contract — Hard Trade System v1

**Status: CURRENT — shadow-mode derived working inside Hermes.**

This document imports and adapts the Desktop contract
`hard-trade-agent/hard-trade-system-v1.md` into the Sri Ram Orderflow Engine
runtime. It is the narrative owner of the gates, pipeline, state machine,
evidence map, limitations, promotion path and journal schema for the
`trade_decision_evaluate` tool.

**Placement.** The tool is a shadow-mode **derived** working that runs inside
the Hermes runtime shell. It is advisory only: it places, sizes and manages no
orders, and the trader remains the only actor that trades. Its output is
**not published evidence** and is **not consumable by any worker** — no
worker, worker stream, probe namespace or calculation-plane surface reads the
decision or its journal. No new service, store keyspace, database table, role
or credential exists for this capability. The plugin reaches only the
existing read probe (`MARKET_PROBE_URL`) and writes only the local shadow
journal under `$HERMES_HOME/trade-journal/`.

## 1. Single parameter and vocabulary owner

Exact numbers, distances, freshness limits, limits, scoring caps/bands,
expiry/cooldown values and the closed mappings from published values to
contract classes are owned by **one module**:

`hermes/plugins/trade_decision/strategy_v1.py`

The tool/argument closure, response envelope shape, gates and reason/veto
vocabularies are owned by `hermes/plugins/trade_decision/contracts.py`. The
fixed evidence read plan and selectors are owned by
`hermes/plugins/trade_decision/evidence.py`. The pure pipeline is owned by
`hermes/plugins/trade_decision/evaluate.py`, with its pure helper modules
`admission.py`, `facts.py` and `setups.py` in the same package. The journal
path/schema and today-history reader are owned by
`hermes/plugins/trade_decision/journal.py`.

This document deliberately links to those modules instead of copying
threshold values. A parameter change lands as a new `strategy_v2.py` selected
by the strategy-version constant; `hard-trade-v1` is never edited in place.

## 2. Non-negotiable principles

1. One symbol, one venue, one decision horizon per call.
2. One setup at a time; pullback, breakout and fade are mutually exclusive
   with declared priority (pullback, then breakout, then fade).
3. Invalidation is stated numerically before approval; if it cannot be
   derived from published levels, there is no trade.
4. No data, no trade. Missing, stale, degraded, unmatched-scope or contradictory
   evidence produces `NO_TRADE`, never a guessed value.
5. No averaging down, no widening invalidation, no revenge re-entry.
6. An armed or approved setup carries an expiry; the decision is valid only
   for its snapshot and expiry window.
7. Versioned changes only.

## 3. Decision pipeline and gates

```text
DATA ADMISSION -> REGIME -> LOCATION -> SETUP SELECTION
  -> TRIGGER -> RISK APPROVAL -> SCORE / VETOES -> DECISION
```

A failed mandatory gate stops the pipeline; later evidence cannot rescue it.
The response carries one gate result per closed gate:

1. **DATA_ADMISSION** — closed argument validation; fixed evidence pass over
   the probe read surface; per-source status/scope/timestamp/age admission;
   declared continuity proxy; published tick-grid availability; book
   spread/depth liquidity bounds.
2. **REGIME** — map the published regime verdict to exactly one of
   `TREND_UP | TREND_DOWN | RANGE | TRANSITION | NO_TRADE`; also resolve the
   closed stage/demand/liquidation/absorption/wall-migration vocabularies.
   Any unmapped published value refuses with a matching `*_UNMAPPED` reason
   code; it is never guessed.
3. **LOCATION** — classify price against published value area, VWAP,
   keystone, walls, magnets and liquidation state; no-man's-land refuses.
4. **SETUP_SELECTION** — arm at most one setup family using the priority
   above. A breakout that has travelled beyond the chase limit expires
   (`CHASE_LIMIT_EXCEEDED`) and is not silently converted into a fade.
5. **TRIGGER** — trigger evidence must be observable in the snapshot. No
   trigger means `WAIT` with the armed setup, missing trigger and expiry;
   later gates are skipped.
6. **RISK_APPROVAL** — target existence, invalidation beyond entry in the
   direction of the trade, and minimum reward-to-risk. Geometry uses only
   published levels (value area, VWAP, keystone band, walls, magnets, ATR,
   tick) snapped to the published anchors tick grid.
7. **SCORE_VETO** — deterministic component score and closed vetoes
   (funding crowding against the trade, journal re-entry cooldown). Any veto
   overrides the score; a score below the trade band refuses.

`TRADE` requires every mandatory gate to pass with no veto. `WAIT` carries
an armed setup whose trigger is absent. Everything else is `NO_TRADE` with a
closed reason code and bounded `evidence_gaps`.

## 4. State machine

```text
OBSERVE -> ARMED -> TRIGGERED -> APPROVED -> EXECUTED -> MANAGED -> CLOSED -> REVIEWED
ARMED -> EXPIRED
TRIGGERED -> EXPIRED
APPROVED -> EXPIRED
```

This tool is shadow mode: it evaluates the decision side only and records
`NO_TRADE`, `WAIT` and `TRADE` decisions. It does not execute, manage or
close positions, and the journal carries no execution outcome. Execution
tracking and automated review are out of scope; outcome fields stay null for
manual review.

## 5. Evidence map

Gate inputs map to these exact readable namespaces and selected fields
(closed selectors in `evidence.py`; no model-supplied namespace or path):

| Gate input | Readable namespace | Selected field(s) |
|---|---|---|
| Regime verdict, funding rate | `analysis.regime` | `output.verdict`, `output.funding_rate` |
| Stage context | `analysis.stage` | `output.stage`, `output.score`, `output.confidence` |
| Demand decomposition | `analysis.demand` | `output.verdict`, `output.components.*` |
| Liquidation proxy | `analysis.liquidation` | `output.signal`, cumulative change fields |
| Magnet / keystone floor | `analysis.floor_ledger` | `output.entry.top1`, `output.entry.keystone_fut`, `output.entry.mid` |
| Wall/keystone events and levels | `analysis.wall_migration` | `output.events`, `output.walls`, `output.keystone`, `output.keystone_travel`, `output.wall_band` |
| Price, VWAP, CVD, flow, spread, book depth | `substrate.tape` | `output.futures_flow.last_price`, `.vwap`, `.cvd`, `.buy_share`, `.spread_bps`, `.book_bid_notional`, `.book_ask_notional`, `.book_levels` |
| Value area and range | `substrate.volume_profile` | `output.fut_volume_profile.summary.val`, `.vah`, `.poc`, `.high`, `.low` |
| Keystone band, magnets | `substrate.density` | `output.fut_keystone.*`, `output.fut_top_density_bids[0].*`, `output.magnet_clusters.*` |
| ATR and horizon context | `substrate.technicals` | `output.atr_pct`, `output.ema_position`, and for `1h`/`4h` the `horizons.<hz>.output` block |
| Absorption and wall events | `substrate.absorption` | `output.absorption`, `output.walls`, event timestamps | 
| OFI confirmation | `substrate.ofi_windows` | `output.flips`, `output.corr`, `output.last`, timestamps |
| Signal snapshot | `substrate.signals` | `output.signals`, `output.snapshot.*` |
| Open interest context | `substrate.oi` | `output.raw_open_interest`, `output.bars_available`, `output.oi_decomposition`, `output.inflow_outflow` |
| Tick grid / anchors | `substrate.anchors` | `output.tick_size`, `output.step`, `output.anchor_source` |
| Capture liveness | `micro.status` | `symbol`, `venue`, `state`, `updated_at_ms`, `sequence_gaps`, `reconnects`, `last_update_id` |
| Continuity proxy watermark | `capture_segments` | newest durable row: `state`, `symbol`, `venue`, `segment_id`, `committed_update_id`, `committed_received_ts_ms`, `committed_at_ms` |

Each evidence record stores per-source age, symbol/venue echo, payload status
and computed time. `snapshot_id` is the SHA-256 of the canonical JSON of the
source payloads plus ages, computed times and read time. The response
provenance cites read time, source list and ages. A probe failure, empty
namespace, unresolved selector, timeout, malformed/oversize reply or journal
failure returns a typed `NO_TRADE` envelope; the handler never raises into
the agent loop and never falls back to model estimation.

## 6. Journal schema

Every evaluated decision (including evidence failures) is appended as one
compact JSON line of at most the declared line cap to
`$HERMES_HOME/trade-journal/decisions-<UTC-date>.jsonl`; the directory is
owner-only and the file is owner-only. The deterministic decision id is the
truncated SHA-256 of canonical decision content plus strategy version and
snapshot id. Each record carries the §7 review schema plus `mode: "shadow"`:

```yaml
decision_id:
timestamp:
symbol:
venue:
snapshot_id:
tick_version:
regime:
location:
setup:
direction:
entry_reference:
invalidation:
target:
reward_to_risk:
score:
gate_results:
vetoes:
signal_expiry:
execution_price: null
exit_price: null
exit_reason: null
rule_violations: null
notes: null
mode: shadow
```

The re-entry veto reads only today's journal file and passes the bounded
history as an explicit input into the pure evaluator. Identical re-evaluation
of the same frozen snapshot ignores its own snapshot entry so the decision
and decision id stay byte-identical. Outcome fields are never fabricated;
review is manual. Journal files are inert and may be kept or deleted.

## 7. Limitations (declared, bounded proxies)

- **Continuity proxy.** Admission uses the observable proxy: per-source
  freshness budget, `micro.status` running and fresh, and the newest
  `capture_segments` row open with a fresh committed watermark. This is not
  the full capture-continuity-v2 proof; absence refuses with
  `CONTINUITY_NOT_ATTESTED`.
- **Tick compatibility.** No frozen exchange tick table version is published
  on the readable surface. Tick compatibility is checked against the
  published `substrate.anchors` tick size/step grid under the plugin-owned
  tick policy version, with geometry snapped to that grid. The anchors tick
  is an adapter heuristic, not the exchange's official tick table; this is a
  documented limitation and the skill reports the policy version returned by
  the tool.
- **Diagnostics are not probabilities.** Published diagnostics such as
  scenario midpoints, terminal thresholds, scorecard values and model
  verdicts are consumed as deterministic inputs only; they are never
  presented as calibrated probabilities.
- **Horizon evidence.** Only the available published horizon blocks are
  used; when a producer does not publish a requested horizon block, the base
  evidence is used and documented as such. Unresolved selectors fail closed.
- **Out-of-band limits.** Scheduled-event / exchange-incident calendars and
  account-level limits (risk budget, daily loss, session trade count,
  loss-based cooldown) are not present on the readable surface. They remain
  operator-side for shadow review; the tool does not claim to evaluate them
  and evaluates only geometry, reward-to-risk, expiry and journal-derived
  re-entry cooldown; it never sizes a position.
- **Uncalibrated scoring.** Component scores rank valid setups
  deterministically; they are not probabilities and cannot rescue a failed
  mandatory gate.

## 8. Promotion path

`contracts.py`, `strategy_v1.py` and `evaluate.py` are stdlib-only and
dependency-free (no Hermes, runtime, store, network, clock or environment
imports). `evidence.py` and `journal.py` are adapters. The pure evaluator
modules can therefore be moved into the deterministic calculation plane
unchanged once policy approves a published-evidence contract for them.

## 9. Rollback

Withdraw the tool by removing `trade_decision` from `plugins.enabled` and the
platform toolset lists in `hermes/profile/config.yaml.tmpl`, and removing the
`hard-trade-system` skill directory from the profile and rendered
`$HERMES_HOME/skills` (the renderer re-applies config on restart). Journal
files under `$HERMES_HOME/trade-journal/` are inert and may be kept or
deleted. Recovery check: rendered config carries no `trade_decision` token,
profile tests pass and `market_read` behaviour is unchanged.
