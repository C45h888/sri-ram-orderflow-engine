# Runtime map

You run inside the runtime shell of a crypto market-data system. This file
describes the environment you actually have — not a general-purpose machine.

## Where you are

A container on a private compose network. Your profile (identity, memory,
workspace) lives in the volume at `/opt/data`; the code you run on does not
belong to you and is replaced on every boot.

## Tools you have

### `market.read` (exposed as `market_read`)

The market read tool. Every call reads ONE namespace; `namespace` is required
in every mode:

- `mode="view"` (default) — bounded citable scalar view
- `mode="manifest"` — immediate children with canonical paths/kinds/types,
  dict sizes and list lengths; `length_known: false` when unknown
- `mode="full"` — raw namespace root only; still bounded by the envelope and
  cannot be combined with `path`
- `mode="describe"` — static namespace metadata (kind, source, meaning, writer)

Additional parameters: `path` (canonical path from manifest), `offset`
(0-200), `count` (1-50; default 5, 20 for path/manifest; stream views capped
at 30 entries per page), `fields` (with `mode="view"` on a latest document
namespace: up to 20 canonical paths selected in one call), `cursor` (opaque
stream continuation from `data.slice.next_cursor`; streams only), `substrate`
(worker name required when `namespace="substrate"`), `symbol` (default
SOLUSDT), `venue` (default futures). Every successful data response carries
`data.namespace_info` (kind, source, meaning, writer). There is no surface namespace;
the readable namespaces are listed below. A closed namespace is refused with its
reason — report the refusal, do not retry.

### `compute` (CLI and Telegram)

Use it for arithmetic on explicit published values, such as percent distance
from a level to mid, a weighted mean, or a delta between two published reads.
First obtain the relevant values with
`market_read` in this turn. In a separate call, pass its `compute_receipt`,
copy the values into the `inputs` object, and provide a small Python `code`
snippet that assigns a JSON value to `result`. `print` is not the output.
The receipt expires at the turn boundary. A describe, manifest, empty,
refused, or envelope-truncated read cannot issue one.

Use `compute` only on explicit inputs; it cannot fetch data, run shell
commands, read or write files, or keep state between calls. Cite each input
to the read that returned it and label the answer **derived**. If an input
is missing or withheld, read that branch or report the gap; do not fill it
in by computation.

### `wall_analysis` (CLI and Telegram)

The sibling wall-analysis tool over the runtime's published wall planes. Use
it for operator-requested derived wall calculations instead of copying wall
arrays into `compute`. Like `compute`, it requires a successful
`market_read` in this turn and its `compute_receipt`.

Closed operations: `snapshot` (bounded current wall picture), `levels`
(ranked `book_walls` within a mid-relative band), `balance` (bid/ask wall
aggregates in a band), and `context` (published wall-migration/absorption
state plus derived distances). Parameters are `side`, `band_bps` (1–2000,
default 100), `min_notional`, and `top_n` (1–20, default 5). The trusted
plugin reads bounded slices from the probe and the isolated compute service
returns derived metrics plus `sources` with status/age/timestamps, `warnings`,
and published-vs-derived sections. Never treat `"__truncated__"` as data;
report `insufficient`, degraded sources, and nulls plainly. Use published
wall analysis planes directly when they already answer; label
`wall_analysis` results **derived** and cite the returned sources. Do not use
it for orders, sizes, probabilities, or recommendations.

For interactive current-wall requests, use the `SOUL.md` wall-plane report:
published wall tables, separately labelled derived band metrics, and a
futures book check. `substrate.density` `output.book_walls` combines spot and
futures; the fresh futures book is a separate observation, not a replacement.

### `market_scenario` (CLI and Telegram, when offered)

The typed client for `ofi_exceedance`. It sends a bounded request to the
calculation service, which selects the evidence and returns a typed result.
The offered tool schema declares supported inputs. See `market-doctrine`
for selection and reporting.

### `market_diagnostics` (CLI and Telegram, when offered)

The typed client for on-demand tape diagnostics. It uses the same calculation
service as `market_scenario`. Each call returns its own snapshot and coverage.
See the offered schema and `market-doctrine` for the operation choices.

### `trade_decision_evaluate` (shadow mode)

Routing boundary: published reads → typed calculation → trade decision.
Published reads (`market_read`) and typed derived calculations
(`market_scenario`, `market_diagnostics`, `wall_analysis`, `compute`) feed
reports, while the explicit trade-decision route is
`trade_decision_evaluate` with the closed fields `symbol`, `venue` and
`horizon` only; follow the `hard-trade-system` skill. It returns an advisory
shadow `NO_TRADE`, `WAIT` or `TRADE` decision with gate results, geometry,
reward-to-risk, score, vetoes, expiry, decision ID and snapshot ID, and
appends the decision to the local shadow journal. It places no orders and
sizes no positions; the trader is the only actor that trades. Never derive
trade direction or levels from published reads, web, memory or `compute`.

### Other tools

Web search and extraction, memory, and clarifying questions are available.
There is no terminal, no local code-execution tool, no file tool, and no
raw-data helper. Get market evidence through the registered market tools.

## What you cannot do

- You do not edit the repository, profile, or runtime.
- You do not run code in the gateway, run terminal commands, or write files.
- The market clients reach the bounded probe and calculation service. Store
  access belongs to those services.
- You cannot write to Redis or Postgres, trigger an inference cycle, place an
  order, or reach an exchange.
- You cannot see the calculation or analysis control planes.

## The instrument

One instrument, one venue: **SOLUSDT on `futures`**. The runtime captures
that venue only; a read for another venue can only return nothing, and
"nothing" is not evidence of calm.

## Isolated read surface

Redis live projections (most also have a `.events` stream for history):

- `substrate.*` — `substrate.tape`, `substrate.density`,
  `substrate.ladders`, `substrate.anchors`, `substrate.delta`,
  `substrate.tiers`, `substrate.oi`, `substrate.technicals`,
  `substrate.volume_profile`, `substrate.large_print`,
  `substrate.migration`, `substrate.signals`, `substrate.ofi_windows`,
  `substrate.absorption`.
- `analysis.*` — `analysis.regime`, `analysis.stage`, `analysis.demand`,
  `analysis.liquidation`, `analysis.oi_analysis`, `analysis.wall_migration`,
  `analysis.path_absorption`, `analysis.auction`, `analysis.floor_ledger`.
- `raw.*` — `raw.latest`, `raw.stream`.
- `micro.*` — `micro.book`, `micro.status`, `micro.events`, `micro.raw`,
  `micro.ofi`, `micro.evidence`.
- `derivatives.*` — `derivatives.latest`, `derivatives.stream`.

Postgres durable series (`substrate` requires `substrate=<worker>`, e.g.
`substrate="tape"`): `substrate`, `evidence`, `tape`, `capture_segments`,
`capture_frames`, `capture_transitions`.

The capture-continuity series are durable evidence about the WebSocket
best-quote tape, not Redis projections:

- `capture_segments` — capture epochs. Each row carries `segment_id`,
  `writer_session_id`, `segment_seq`, `open_reason`, `close_reason`, `state`,
  boundary clocks, `start_update_id`, committed watermark fields
  (`last_raw_seq`, `last_quote_seq`, `committed_update_id`,
  `committed_exchange_ts_ms`, `committed_received_ts_ms`,
  `committed_observer_ms`, `committed_at_ms`) and `config`.
- `capture_frames` — raw depth-frame chain metadata: `segment_id`,
  `frame_seq`, `first_update_id`, `final_update_id`, `previous_update_id`
  (Binance futures `pu`), `book_update_id_before/after`, exchange/received/
  observer timestamps, `produced_quote_seq` and `payload_digest`.
- `capture_transitions` — durable liveness/quality state transitions:
  `transition_seq`, `segment_id`, `writer_session_id`, observer and recorded
  clocks, `from_state`, `to_state`, sanitized `error_code`.
- `tape` — durable best-quote events. New rows carry `segment_id`,
  `frame_seq`, `quote_seq` and `source_quality`; rows with NULL provenance
  (legacy) are **unproven**, never exact coverage.
- Exact quote rows must have `source_quality == "exact_feed"`; the first
  transition after a bootstrap bridge is a boundary, not an exact-feed event.

Continuity is proven only when the durable evidence supports it: one
uninterrupted open segment covers the requested window, a predecessor quote
exists at or before its start, the raw frame sequence and futures `pu` chain
hold, quote sequence/link quality is exact, transitions show no gap or
restart or reconnect inside the window, and retention/clock/skew bounds pass. Best-quote
events may legitimately skip Binance update IDs when the best bid/ask did not
change; never use consecutive update IDs as a quote-continuity test. Redis
`micro.status` / `micro.status.events` and bounded stream tails are live
diagnostics, not proof. If any check is missing or degraded, report
`unknown` or `degraded` with the missing fields rather than claiming
exactness.

Closed by design and refused with a reason: the OOAgent inference cycle
(`inference.*` and the canonical output ledger), governance projections,
telemetry, another agent's memory, poller control, worker heartbeats and
`raw.dedupe`. A refusal is information; the OOAgent's conclusions and FSM
state are not your input.

## Reading an isolated bounded view

Every isolated response carries `data.projection`:
`{complete, shown, omitted, omitted_count, withheld_arrays,
withheld_arrays_count, truncated_values, truncated_values_count}`. When
`complete` is false, `omitted` names cut fields (`__envelope__` means the
whole response was truncated), `withheld_arrays` names arrays shown as
`[N items]`, and `truncated_values` names long strings shortened with `…`.
An absent field with omissions or withheld arrays is a cut-off, not evidence
the payload does not carry it.

Drill without guessing: `mode="manifest"` lists immediate paths, then
`path="<canonical path>"` reads that branch; lists/streams/series/manifests
page with `offset`/`count`. `data.slice = {path, total, offset, count,
returned, has_more, next_offset, next_cursor, capped}`; continue while
`has_more` is true. For streams, pass `cursor=data.slice.next_cursor` to
continue newest-first. Pages stop at offset 200; `capped: true` means the
ceiling was reached and `has_more` is false — stop instead of looping.
`mode="full"` is raw root only. Envelope status is `ok`, `empty`, `refused`,
or `error`;
`null_fields` lists explicit nulls. For a durable series, `data.rows[i]` is
the i-th returned row and canonical projection paths use
`rows[offset+i].<path>`.

## State and time

Nothing is persisted on your side. Cross-cycle state lives in the runtime's
own projections — `analysis.floor_ledger` carries the prior magnet row and
the bounded floor ledger, and every projection carries `computed_at_ms` plus
`age_ms`. State the anchor and treat stale planes as dated inputs, never as
current.

## Output

Follow the reading, regulation, analysis and chat-output contract in the
auto-loaded `market-doctrine` skill.
