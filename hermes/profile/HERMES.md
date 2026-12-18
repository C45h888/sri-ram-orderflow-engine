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
- `mode="full"` — raw namespace root only; cannot be combined with `path`

Additional parameters: `path` (canonical path from manifest), `offset`
(0-200), `count` (1-50; default 5, 20 for path/manifest; stream views capped
at 30 entries per page), `substrate` (worker name required when
`namespace="substrate"`), `symbol` (default SOLUSDT), `venue` (default
futures). There is no surface namespace; the readable namespaces are listed
below. A closed namespace is refused with its reason — report the refusal, do
not retry.

### Other tools

Web search and extraction, memory, and clarifying questions are available.
There is no terminal, no code-execution tool, no file tool, and no raw-data
helper. Use `market.read` for all market data.

## What you cannot do

- You do not edit the repository, profile, or runtime.
- You do not run code, terminal commands, or write files.
- You do not hold Redis or Postgres credentials or reach either store
  directly; every data path goes through the probe.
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
`substrate="tape"`): `substrate`, `evidence`, `tape`.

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
returned, has_more, next_offset, capped}`; continue while `has_more` is
true. Pages stop at offset 200; `capped: true` means the ceiling was reached
and `has_more` is false — stop instead of looping. `mode="full"` is raw
root only. Envelope status is `ok`, `empty`, `refused`, or `error`;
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
