# Hermes Compute CLI Promotion and Wall Analysis Sibling — Implementation Spec

**Status:** IMPLEMENTED — 2026-12-20. **Date:** 2026-12-20.
**Scope authority:** This spec is the working authority for the compute tool for
now. The migration plan/contract are not authoritative for compute-tool
changes and are left untouched by this work.
**Delivery order:** Stage 1 (CLI `compute` promotion) is the current
implementation scope. Stage 2 (`wall_analysis` sibling tool) starts only after
Stage 1 is implemented and verified. Both stages keep the existing compute
sandbox, networks, limits, and credential split unchanged.

**Phase 3-2 routing note (2026-12-23):** the historical compute sandbox and
its existing limits remain unchanged. When `MARKET_SCENARIO_URL` is supplied
by the opt-in Phase 3-2 Compose overlay, the `wall_analysis` client sends its
already-fetched bounded request to the read-only `market-scenarios` service
route `/v1/market/wall`; without that URL it keeps the existing
`hermes-compute` `/wall` path for rollback. Wall request/response limits are
configurable per tool (`HERMES_WALL_*`, `SCENARIO_WALL_*`) rather than
introducing a new global gate. `compute` itself remains in `hermes-compute`
because it executes model Python and must not run in a store-connected
service. See [HERMES_STAGE3_2_CALCULATOR.md](HERMES_STAGE3_2_CALCULATOR.md).

## 1. Decisions at a glance

| Topic | Decision |
|---|---|
| Compute tool scope | **Unchanged.** Explicit JSON `inputs` + small Python `code`, same-turn `market_read` receipt, isolated `hermes-compute` execution, derived working only. It gains no data access, no wall operations, and no new network or credential. |
| CLI promotion | Move the three gates together so `compute` appears on both `telegram` and classic `cli`. Only `{"telegram", "cli"}` are allowed; TUI/desktop/ACP/other surfaces stay refused. |
| Wall sibling | New sibling tool `wall_analysis` in the same `compute` plugin and `market_compute` toolset, parallel to `compute` with its own schema and handler. Added in Stage 2, after Stage 1 is complete. |
| Wall data path | The trusted Hermes plugin fetches bounded wall slices from `MARKET_PROBE_URL` (already its only data path), compacts them, and sends them to `hermes-compute` for trusted fixed wall operations. `hermes-compute` stays credential-free and data-access-free. |
| Compute limits | Unchanged in both stages: 4 KiB code, 16 KiB request, 8 KiB response, 2 s CPU, 5 s wall, 96 MiB address space, one calculation at a time. Wall requests compact/subselect within these limits (review item §7). |
| Known data defects | `substrate.density.output.fut_significant_levels` is capped at 128 real entries plus a trailing `"__truncated__"` string; the surviving levels are all low bids. Wall engine does not consume that path; use `book_walls`, `ask_wall_ladder`, absorption, and `wall_migration` instead. Worker/probe fix is a separate data-plane follow-up. |

## 2. Evidence from the running stack (2026-12-20)

Collected read-only from the live Compose stack. No repository or profile
changes were made while collecting this data.

### 2.1 Runtime and CLI facts

- Services: `poller`, `calculation`, `analysis`, `postgres`, `redis`,
  `hermes-compute` healthy; `hermes` running.
- Hermes image version: `1.0.7`.
- Rendered profile: `plugins.enabled: [market, compute]`;
  `platform_toolsets.cli: [market, web, memory]`;
  `platform_toolsets.telegram: [market, market_compute, web, memory, clarify]`.
- Installed `compute` plugin: `_PLATFORM = "telegram"`, middleware check
  `ctx.session_surface() != _PLATFORM`, `default_platforms=(_PLATFORM,)`.
- Hermes container environment contains both
  `MARKET_PROBE_URL=http://calculation:8050` and
  `HERMES_COMPUTE_URL=http://hermes-compute:8060` (same process environment for
  gateway and CLI).
- Built Hermes `1.0.7` source confirms:
  - `context_surface()` returns `"cli"` for the classic CLI process.
  - `tool_execution` middleware exists and passes `session_id` / `turn_id`
    through tool-call identity (`tool_hook_ids`).
- Probe health: `{"status":"ok","tools":["ns.read"]}`. Wall reads from the
  Hermes container take ~1–2 ms (first call ~19 ms cold).

### 2.2 Live wall data shapes and sizes

| Source / path | Live shape | Compact JSON | Behaviour / notes |
|---|---|---:|---|
| `substrate.ladders` | stored payload ~11.7 KB | — | `mode=full` truncates to preview; `view` withholds both arrays |
| `substrate.ladders` → `output.ask_wall_ladder.zones` | 61 buckets, mid→+3.05, step 0.05 | 8,040 B | Fields `lo, hi, n_levels, qty, notional, cum_notional`; probe path read requires 2 pages (25 then 36 items) |
| `substrate.ladders` → `output.fut_absorption_ladder` | 10 rungs | 446 B | Fields `price, qty, cum_qty` |
| `substrate.density` | stored payload ~18.5 KB | — | `status: degraded` (`horizon_degraded: 4h oldest_entry_ms=…`); `view` withholds 5 arrays |
| `substrate.density` → `output.book_walls.bids` | 18–19 walls | 2,911 B | Fields `price, qty, notional, spot_qty, fut_qty, spot_pct, ratio` |
| `substrate.density` → `output.book_walls.asks` | 18–20 walls | 3,097 B | Same shape; both sides usable |
| `substrate.density` → `output.fut_top_density_bids` | 5 rows | 392 B | Usable |
| `substrate.density` → `output.fut_significant_levels` | 129 stored entries | 6,609 B (real entries) | **Not usable:** 128 dicts + trailing string `"__truncated__"`; with `SIGNIFICANT_MIN_QTY=0.0` and the 128-item worker cap on price-sorted levels, only low bids (54.76–56.03) survive against mid ~59.7; probe still reports `projection.complete: true` |
| `analysis.wall_migration` | full payload 3,457 B | complete | Response ~5.0 KB; `output.events` 11 (5 `wall_formed`, 5 `wall_absorbed` with `qty: null`, 1 `keystone_migrated`), `output.walls` 5, `densest_clusters` 6, `level_absorption` 5, `wall_band`; 16 null fields |
| `analysis.path_absorption` | output ~1.5 KB | complete | Fuel ratio, simulated ascent/descent, wall concentration |
| `substrate.absorption` | `output.walls` 1 item 440 B; `output.absorption` 5 items 1,538 B | small | Wall object carries `distance_bps`, persistence, adds/cancels/executions, replenishment, `detector_version`, `input_hash` |
| History streams | `ladders.events` 117; `density.events` 92; `wall_migration.events` 10; `path_absorption.events` 10 | paged | Available for prior-cut context; separate reads are not atomic |

**Budget consequence:**

- Raw usable core wall arrays (`zones` 8,040 + `book_walls.bids` 2,911 +
  `book_walls.asks` 3,097 + `absorption` 446) = **14,494 B**, leaving ~1.9 KB
  for wrapper/code/params under the 16 KiB request ceiling.
- Adding `fut_significant_levels` (6,609 B) pushes the total to **21,191 B**,
  which the 16 KiB request ceiling rejects.
- A compact projection (needed fields only) of core walls + absorption + mid
  is **11,004 B**.

### 2.3 Compute service measurements

- Valid wall calculation over 61 zones + 128 real levels: request 15,270 B,
  **72–113 ms**, result 247 B.
- Request exactly **16,384 B accepted**; **16,385 B → HTTP 413**.
- Result 6,634 B accepted; results over 8 KiB rejected.
- Import allowlist enforced: `re` and `numpy` fail with `ImportError`.
- Infinite-loop probe returned an error at ~3.9 s.
- **Single-threaded service confirmed:** a 1.19 s calculation queued a second
  request behind it (second completed at 1.30 s). CLI and Telegram wall
  calculations serialize; callers see the 8 s plugin timeout/5 s wall limit.

## 3. Stage 1 — Promote `compute` to the CLI (implement first)

### 3.1 Scope and invariants

In scope:

- Move all three surface gates together so `compute` is available on the
  classic `hermes` CLI (`session_surface() == "cli"`) and Telegram.
- Keep `compute`'s schema, semantics, receipt ordering gate, sandbox,
  container, compose wiring, limits, and derived-only doctrine unchanged.

Explicitly out of scope for Stage 1:

- No wall analysis, no market data access from `compute`, no change to
  `hermes/compute/server.py` or `runner.py`, no compose/network/credential
  changes.
- No TUI/desktop/ACP surfaces. Only `{"telegram", "cli"}`.
- No edits to `docs/HERMES_MIGRATION_CONTRACT.md` or
  `docs/HERMES_MIGRATION_PLAN.md` (not authoritative for compute now).

### 3.2 Required changes

**1. `hermes/plugins/compute/__init__.py`**

- Replace `_PLATFORM = "telegram"` with an explicit tuple allowlist:
  `_SURFACES = ("telegram", "cli")`.
- In `scope_turn`, refuse to issue/accept receipts unless
  `ctx.session_surface() in _SURFACES` (keep the existing fail-closed checks
  for missing `session_id`/`turn_id`, unrelated tools, and non-callable
  middleware/session APIs).
- Pass `default_platforms=_SURFACES` in `register_tool`.
- Keep the HMAC receipt construction, per-session/turn scope, handler
  `expected` ContextVar check, size/finite validation, and only forwarding
  `code` + `inputs` unchanged.

**2. `hermes/profile/config.yaml.tmpl`**

- `platform_toolsets.cli: [market, market_compute, web, memory]`.
- `platform_toolsets.telegram` remains
  `[market, market_compute, web, memory, clarify]`.
- Update the comment from “The Telegram gateway may delegate…” to state that
  both CLI and Telegram may delegate derived arithmetic after a read.

**3. Documentation and prompt stack**

- `hermes/profile/HERMES.md`: rename `### compute (Telegram gateway)` to
  `### compute (CLI and Telegram)`; keep receipt/input/derived rules.
- `docs/RUNTIME_CONFORMITY.md`: replace “Gateway compute” with compute
  available on CLI and Telegram; say the receipt is from the same session/turn
  on an allowed surface (`telegram` or `cli`); keep isolation/network facts.
- `docs/HERMES_RUNTIME_INTEGRATION.md` §23 (and its top summary lines):
  replace “Gateway-only”/“Telegram gateway” wording with CLI + Telegram;
  state that base-image middleware/session context was verified on `1.0.7`
  and must be rechecked on upgrades.
- `SOUL.md` and `market-doctrine/SKILL.md` are already surface-neutral
  (“when offered”); only adjust if a stale Telegram-only phrase is found.

**4. Tests**

- `tests/test_hermes_compute.py`:
  - Registration test expects `default_platforms` includes `"cli"` and
    `"telegram"` (and toolset `market_compute` unchanged).
  - Add a CLI success test: set `platform = "cli"`, call `market_read`, pass
    `compute_receipt` to `compute`, assert ok result and sandbox body contains
    only `code` + `inputs`.
  - Replace the current CLI-refusal assertion with non-allowed surfaces
    (e.g. `"whatsapp"`, `"api_server"`, `"tui"`, `"desktop"`, `""`): no receipt
    issued, compute errors, sandbox never called.
  - Keep tests for forgery, replay, turn/session mismatch, empty context, and
    bare handler dispatch failing closed.
  - Keep metadata/empty/refused/preview/null receipt tests and size/transport
    tests unchanged.
- `tests/test_hermes_profile.py`:
  - Pin `platform_toolsets.cli` to include `market_compute` and keep
    `telegram` unchanged.
  - Assert runtime map/doctrine still contain `compute_receipt`, “no local
    code-execution tool”, and no Telegram-only claim for compute.
  - Keep assertions forbidding `code_execution`, `terminal`, `file`,
    `browser`, `delegation` in both surfaces.
- `tests/test_compute_sandbox.py`: unchanged (sandbox unchanged).

**5. Shell check (optional structural gate)**

- Extend `scripts/hermes_shell_check.sh` step 4 to assert rendered
  `platform_toolsets.cli` contains `market_compute` and no forbidden toolsets
  (model-free).
- Keep the live CLI model smoke manual/documented because it consumes a model
  call.

### 3.3 Surface/behaviour matrix

| Surface | `market_read` receipt | `compute` allowed |
|---|---|---|
| `telegram` | issued after qualifying same-turn data read | yes, with same-turn receipt |
| `cli` | issued after qualifying same-turn data read | yes, with same-turn receipt |
| `whatsapp`, `api_server`, `tui`, `desktop`, `acp`, `""`, unknown | not issued | no (fail closed) |
| Missing `session_id` or `turn_id` | not issued | no (fail closed) |
| Prior turn / other session | receipt does not match | no |
| Bare handler dispatch | no expected receipt context | no |

### 3.4 Acceptance and rollback

Pre-flight maturity gate:

- Pin `HERMES_IMAGE` to the digest for the verified `1.0.7` image in `.env`
  (deployment config; `.env.example` documents the variable). The repo currently
  defaults to `nousresearch/hermes-agent:latest`; broadening compute to the CLI
  depends on the verified plugin middleware/session-context API.

Automated checks:

```sh
python -m pytest -q tests/test_hermes_compute.py tests/test_hermes_profile.py tests/test_compute_sandbox.py
./scripts/hermes_shell_check.sh --no-model
```

Build and smoke:

- Rebuild `hermes` image and recreate the `hermes` service.
- CLI: verify `hermes` tool catalog includes `compute` (headless/one-shot
  smoke), then ask a small derived calculation and confirm a successful
  `market_read` precedes `compute` and the answer is labelled derived with
  cited input paths.
- CLI without a prior read: `compute` returns the receipt error, no local
  fallback.
- Telegram: repeat one existing compute calculation to prove no regression.
- Confirm forbidden toolsets remain absent from both surfaces and compose
  networks/env/limits are unchanged.

Rollback: revert the plugin/config/docs/test commit; no volumes, data, or
schema migrations are involved.

## 4. Stage 2 — `wall_analysis` sibling tool (after Stage 1 is complete)

### 4.1 Goals and invariants

Goals:

- Give the model a semantically separate wall-analysis tool parallel to
  `compute`, under the same `compute` plugin, `market_compute` toolset, surface
  allowlist, receipt middleware, and isolated compute service.
- Model can ask for wall analysis in typed operations without copying large
  wall arrays into freeform Python.
- Return derived wall computations plus explicit per-source provenance and
  caveats; the model explains and cites them.

Invariants:

- `compute` tool scope remains exactly Stage 1: explicit inputs, model Python
  code, derived arithmetic only. No wall data or typed wall operations are
  added to `compute`.
- `hermes-compute` remains credential-free, with no probe/store/egress network,
  no mounts, read-only root, non-root, seccomp-locked workers, and the same
  resource ceilings. No new service or compose network.
- The probe remains the only data boundary. No probe schema expansion is
  required; the plugin uses existing `/tool/ns.read` calls.
- Probe reads are not claimed to be one atomic snapshot; the result reports
  per-source cutoffs, ages, status, and caveats.
- Published wall products remain published evidence; derived wall metrics are
  labelled derived and cited. No order, fill, probability, or recommendation
  claims are introduced.

### 4.2 Architecture and flow

```text
model: wall_analysis(operation, args)
  -> same-turn receipt + surface gate (telegram | cli)
  -> Hermes compute plugin (trusted stdlib client)
       -> bounded MARKET_PROBE_URL reads (existing ns.read)
       -> compact/select only fields needed by the operation
  -> POST /wall to hermes-compute
       -> validates closed request schema + bounds
       -> runs fixed trusted wall operation in locked worker
       -> returns bounded derived result under 8 KiB
  -> model explains result, cites sources, labels derived
```

### 4.3 Registration, schema, and authorization

- Same plugin directory `hermes/plugins/compute/` registers a second tool
  `wall_analysis` with `toolset="market_compute"`,
  `default_platforms=_SURFACES` (`telegram`, `cli`), and
  `requires_env=["HERMES_COMPUTE_URL"]`. The existing `compute` registration
  and handler stay unchanged.
- Extend the plugin middleware so the same same-session/same-turn HMAC
  `compute_receipt` gate applies to `wall_analysis` as well as `compute`
  (tool-name allowlist in `scope_turn`; `expected` ContextVar check in the
  wall handler). Fail-closed for unknown surfaces/missing context.
- Closed input schema (proposed):

```json
{
  "type": "object",
  "properties": {
    "compute_receipt": {"type": "string"},
    "operation": {
      "type": "string",
      "enum": ["snapshot", "levels", "balance", "context"]
    },
    "symbol": {"type": "string"},
    "venue": {"type": "string", "enum": ["futures", "spot"]},
    "side": {"type": "string", "enum": ["both", "bid", "ask"]},
    "band_bps": {"type": "number", "minimum": 1, "maximum": 2000},
    "min_notional": {"type": "number", "minimum": 0},
    "top_n": {"type": "integer", "minimum": 1, "maximum": 20}
  },
  "required": ["compute_receipt", "operation"],
  "additionalProperties": false
}
```

- Defaults: `symbol=SOLUSDT`, `venue=futures`, `side=both`,
  `band_bps=100`, `top_n=5`, `min_notional=0`. Server-side validation rejects
  unknown keys, wrong types, booleans in integer fields, non-finite numbers,
  out-of-range values, and over-budget payloads; no `params` escape hatch.
- The model never supplies Python, paths, URLs, Redis/PG keys, or raw
  namespace names to this tool.

### 4.4 Probe data acquisition and data-quality rules

Plugin fetches only the fixed slices needed by the requested operation, via
bounded `POST /tool/ns.read` calls on `MARKET_PROBE_URL` (same stdlib client
style as the market plugin, using `mode=view`/`path` paging where needed):

| Operation | Source slices |
|---|---|
| `snapshot` | `substrate.ladders` (mid, ask ladder totals + nearest buckets, absorption ladder), `substrate.density` (`book_walls`, `fut_top_density_bids`, fut/spot keystone scalars, status), `analysis.wall_migration` (published context summary), optional `substrate.absorption` active-wall summary |
| `levels` | `substrate.ladders` mid + `substrate.density` `output.book_walls.bids` / `.asks` |
| `balance` | `substrate.ladders` mid + `substrate.density` `output.book_walls.bids` / `.asks` |
| `context` | `analysis.wall_migration` full payload, `analysis.path_absorption`, `substrate.absorption` (`output.walls`, `output.absorption`), plus `substrate.ladders` mid and `substrate.density` keystone scalars for derived distances |

Rules:

- **Never read `substrate.density.output.fut_significant_levels`** until the
  128-item marker/cap defect is fixed. If any fetched list contains a
  `"__truncated__"` marker or non-object where an object is required, reject
  or record `list_capped` warning; never treat the marker as data.
- Handle probe paging (`data.slice.has_more`/`next_offset`) and byte bounds;
  compact each record to only the fields the wall operation needs before
  forwarding to `hermes-compute`. Core usable arrays fit; do not forward the
  broken significant-levels list.
- **Mid selection:** prefer `substrate.ladders.output.reference.mid`; require
  finite positive value. If ladders mid is unavailable, use
  `substrate.density.output.fut_keystone.mid` only when present and label the
  source; never average two mids. If both differ, report both and warn; never
  silently substitute.
- **Per-source provenance:** collect for every fetched source: `namespace`,
  `status`, `observed_at_ms`, `computed_at_ms`, `age_ms`,
  `missing_inputs`, relevant `projection` flags, and `null_fields` count/list.
  Density is currently `degraded` (horizon degradation); it is still usable
  for wall fields but must be surfaced as a warning, not hidden.
- **Required vs optional sources:** missing/empty/refused required source
  yields `status: "insufficient"` with a reason code and no fabricated zeros.
  Optional context source absence yields an `ok` result with a warning or
  `insufficient` when the operation requires it. Preserve published `null`
  values (e.g. `wall_absorbed.qty: null`) — never coerce to zero.
- **Freshness/expiry:** return source ages/timestamps; do not claim a single
  snapshot across namespaces. Optional expiry/label rule for stale planes is
  reported rather than silently normalized.
- **No direct store access:** plugin only uses `MARKET_PROBE_URL`; compute
  service only receives explicit JSON payload from the plugin.

### 4.5 Compute-service wall protocol

- Add a separate route `POST /wall` (do not overload `/compute`; existing
  `/compute` validation and `calculate()` remain unchanged). Reuse the same
  HTTP server, body-size/content-type checks, timeout, output cap, and
  isolation discipline.
- Add pure stdlib wall math in the compute image (e.g.
  `hermes/compute/wall.py`) and a trusted wall worker invoked by `/wall`
  (no model-supplied code). Any worker executing wall operations runs under
  the same libseccomp/resource lockdown and empty environment; update the
  compute Dockerfile to copy the new files (currently only `server.py` and
  `runner.py` are copied).
- Server validates the closed wall request schema (`operation`, `scope`,
  `params`, compact `inputs`, all finite, bounded array lengths, exact keys)
  before spawning a worker. Unknown operations/fields are rejected; malformed
  JSON/oversize body returns explicit error/HTTP 4xx. No raw exceptions,
  credentials, or environment data in responses.
- Keep existing limits: request ≤ 16 KiB, response ≤ 8 KiB, 2 s CPU, 5 s wall,
  96 MiB address space, one calculation at a time. `/wall` shares the
  single-threaded service; document that concurrent CLI/Telegram calculations
  serialize and return the existing timeout error if queued past the client
  deadline. Add a `/wall` startup self-check alongside the existing compute
  self-check; do not listen if isolation/self-check fails.
- Error mapping in plugin: transport/HTTP failures → tool error; domain
  missing/empty/degraded-required → `insufficient`; invalid arguments →
  tool error; never fall back to local execution or to `compute`.

### 4.6 Operations, results, and semantics

- Tool result envelope (returned as JSON like `compute`):

```json
{
  "tool": "wall_analysis",
  "status": "ok",
  "derived": true,
  "schema_version": 1,
  "operation": "levels",
  "scope": {"symbol": "SOLUSDT", "venue": "futures"},
  "sources": [
    {
      "namespace": "substrate.density",
      "status": "degraded",
      "age_ms": 12345,
      "observed_at_ms": 1797759765716,
      "computed_at_ms": 1797759765671,
      "warnings": ["horizon_degraded: 4h ..."]
    }
  ],
  "warnings": [],
  "result": {}
}
```

- Non-ok statuses: `insufficient` (usable inputs missing/empty; reason code +
  source details, no fabricated numbers) and `error` (validation, transport,
  isolation, budget). Plugin returns `error` JSON on malformed/unauthorized
  requests before any probe read or compute call.
- Proposed v1 `result` content (all bounded, summary-only, ≤ 8 KiB):
  - `snapshot`: `mid` + `mid_source`, fut/spot keystone levels, top walls per
    side within band (ranked by notional), ask-ladder nearest buckets and
    absorption ladder summary, plus warnings/provenance. Published and derived
    sections kept distinct.
  - `levels`: ranked `book_walls` rows filtered by `side`, `band_bps` around
    mid, `min_notional`; each row includes published fields (price, qty,
    notional, spot/fut split, ratio) and derived distance in bps/percent from
    mid; `top_n` total rows max 20.
  - `balance`: aggregate bid/ask qty and notional of walls within `band_bps`
    around mid, net and ratio, with counts and source ages; ratios null when
    denominator is zero (never zero-filled).
  - `context`: published `wall_migration` events/walls/keystone/wall_band/
    densest clusters/level absorption, `path_absorption` fuel/absorption
    summary, `substrate.absorption` active wall/absorption summary, plus
    derived distances of key levels/keystone/wall band from mid. Published
    values stay verbatim under a published section; derived numbers are in a
    derived section with rounding explicitly stated.
- Model doctrine: use published wall analysis planes directly for their
  published verdicts; use `wall_analysis` for derived operator-requested wall
  arithmetic; cite every number to a source path and label derived values;
  do not use `compute` for wall engine operations or copy wall arrays into
  `compute`; report `insufficient`/warnings/degraded status plainly.

### 4.7 Documentation and prompt changes

- `hermes/profile/HERMES.md`: add `wall_analysis` section parallel to
  `compute`; explain its operations, receipt requirement, provenance/derived
  rules, and that compute remains explicit-input arithmetic.
- `hermes/profile/SOUL.md` and `market-doctrine/SKILL.md`: teach the sibling
  tool, derived/published distinction, null/degraded/insufficient discipline,
  no order/prediction claims; update “Derived calculations” section so wall
  requests route to `wall_analysis` rather than hand-copied `compute`.
- `docs/RUNTIME_CONFORMITY.md`: document `wall_analysis` as the second
  `market_compute` tool on CLI + Telegram, same isolation boundary.
- `docs/HERMES_RUNTIME_INTEGRATION.md`: add a section after §23 for the wall
  sibling with the same evidence and limits; do not modify migration
  contract/plan.
- `hermes/plugins/compute/plugin.yaml` description/version: mention sibling
  tool only in Stage 2 (Stage 1 keeps plugin scope textual accuracy minimal).

### 4.8 Tests and acceptance

Unit/offline tests:

- `tests/test_hermes_compute.py`: wall tool registration, schema/defaults,
  surface/receipt gating (CLI + Telegram success; unknown surfaces/prior
  turn/forgery fail), probe read error/empty/refused/degraded/marker handling,
  compaction and 16 KiB request bound, error mapping, no fallback to compute.
- `tests/test_compute_sandbox.py` (Linux image): `/wall` valid operations,
  unknown operation/invalid keys/non-finite/oversize rejection, output cap,
  seccomp lockdown and no-network/file behavior for wall workers, startup
  self-check, compute `/compute` regression unchanged.
- `tests/test_hermes_profile.py`: CLI/Telegram toolsets unchanged from Stage 1
  plus wall doctrine/schema assertions; forbidden toolsets still absent.
- Fixtures from live shapes: wall arrays with marker, degraded density,
  null `wall_absorbed.qty`, non-atomic age differences, zero denominators.

Live acceptance (after Stage 1 is verified and deployed):

- Build both images; run compute sandbox tests in the Linux compute image.
- CLI + Telegram: call `wall_analysis` for `snapshot`, `levels`, `balance`,
  and `context`; independently recompute key numbers from the same probe
  snapshot and compare; verify warnings/provenance/derived labels.
- Call `wall_analysis` without same-turn read → receipt error; call with
  unavailable/empty source → honest insufficient; verify no compute local
  fallback, probe schema unchanged, compose networks/env/limits unchanged.
- Measure request/response sizes and latency; confirm requests stay under
  16 KiB and results under 8 KiB; observe single-worker serialization under
  concurrent CLI + Telegram calls.

Rollback: Stage 2 is a separate commit/change set. Revert it to remove the
sibling tool while leaving Stage 1 CLI `compute` and the existing sandbox
untouched. No data or schema changes.

## 5. File map

| Stage | File | Change |
|---|---|---|
| 1 | `hermes/plugins/compute/__init__.py` | `_SURFACES` allowlist, membership gate, `default_platforms` |
| 1 | `hermes/profile/config.yaml.tmpl` | `cli` toolset includes `market_compute`; comment |
| 1 | `hermes/profile/HERMES.md` | compute docs CLI + Telegram |
| 1 | `docs/RUNTIME_CONFORMITY.md` | compute docs surface/authority update |
| 1 | `docs/HERMES_RUNTIME_INTEGRATION.md` | §23/top wording CLI + Telegram |
| 1 | `tests/test_hermes_compute.py` | CLI success + non-allowed surface refusals + registration |
| 1 | `tests/test_hermes_profile.py` | CLI toolset and runtime-map assertions |
| 1 | `scripts/hermes_shell_check.sh` (optional) | structural CLI toolset check |
| 2 | `hermes/plugins/compute/__init__.py` | `wall_analysis` registration, schema, probe fetch/compact, middleware extension |
| 2 | `hermes/plugins/compute/plugin.yaml` | description/version for sibling tool |
| 2 | `hermes/compute/server.py` | `POST /wall` route, validation, self-check |
| 2 | `hermes/compute/wall.py` (new) | trusted pure wall operation math |
| 2 | `hermes/compute/wall_runner.py` (new) or runner extension | locked wall worker |
| 2 | `hermes/compute/Dockerfile` | copy new compute source files |
| 2 | `hermes/profile/HERMES.md`, `SOUL.md`, `market-doctrine/SKILL.md` | wall tool doctrine/usage |
| 2 | `docs/RUNTIME_CONFORMITY.md`, `docs/HERMES_RUNTIME_INTEGRATION.md` | wall sibling docs |
| 2 | `tests/test_hermes_compute.py`, `tests/test_compute_sandbox.py`, `tests/test_hermes_profile.py` | wall tool/sandbox/profile tests |

## 6. Explicit non-goals and follow-ups

- Do not change `compute` tool scope, code/inputs schema, or arithmetic
  semantics in either stage.
- Do not give `hermes-compute` probe/store credential or network access.
- Do not add TUI/desktop/ACP surfaces in this spec; any future expansion must
  be explicit and verified on the pinned Hermes image.
- Do not fix `substrate.density.fut_significant_levels` worker cap/marker or
  probe projection reporting in this spec; open a separate data-plane fix.
- Do not edit migration contract/plan documents for compute-tool changes.
- No order placement, sizing, position management, calibrated probabilities,
  or new prediction semantics.

## 7. Review questions / defaults to confirm

1. **Receipt requirement for `wall_analysis`:** proposed default is the same
   same-turn `market_read` receipt as `compute`; confirm whether the sibling
   should remain receipt-gated or self-fetch without a prior read.
2. **v1 operation set:** confirm `snapshot`, `levels`, `balance`, `context`
   (or trim/rename). Defaults above are proposals for review.
3. **16 KiB request ceiling:** proposed default keeps the existing limit and
   compacts/subsets in the plugin (core compact wall payload ~11 KB; raw core
   arrays ~14.5 KB). Alternative: raise wall request ceiling to e.g. 32 KiB
   for a combined raw snapshot — requires sandbox/budget review.
4. **Image pin:** confirm pinning `HERMES_IMAGE` to the verified `1.0.7`
   digest as part of Stage 1 release (currently defaults to `:latest`).
5. **Density significant-levels defect:** confirm it stays out of scope for
   this spec and wall engine simply avoids that path.

## 8. Implementation status (2026-12-20)

All proposed defaults were adopted and implemented in one change set:

- Stage 1: `_SURFACES = ("telegram", "cli")`; `platform_toolsets.cli` includes
  `market_compute`; plugin/docs/tests/shell-check updated; compute scope,
  sandbox, compose networks, and limits unchanged.
- Stage 2: sibling `wall_analysis` registered in the same plugin/toolset with
  the same receipt/surface gate and closed schema; operations `snapshot`,
  `levels`, `balance`, `context`; trusted plugin fetch/compaction through the
  probe; new `POST /wall` route and locked `wall_runner.py`/`wall.py` in
  `hermes-compute`; doctrine and docs updated; tests added.
- Verified live after rebuilding and redeploying `hermes-compute` and `hermes`:
  CLI tool list includes `compute` and `wall_analysis`; CLI model calls
  succeeded for `market_read` → `compute` and `market_read` →
  `wall_analysis(snapshot)` with provenance statuses reported; all four wall
  operations returned `ok` through the deployed service. Live wall request
  sizes were ~6.1–10.0 KB (well below 16 KiB) and replies stayed under 8 KiB.
- `HERMES_IMAGE` was pinned to the rebuilt, verified `1.0.8` base digest
  `nousresearch/hermes-agent@sha256:9e2becbb852d515be0261ae813bffbfc5bd0389446e90e7518f93b4d58be90a0`
  in `.env` and `.env.example` (the running stack had reported `1.0.7`
  before the rebuild; the same middleware/session-context API was re-verified
  on `1.0.8`).
- `substrate.density.output.fut_significant_levels` was not consumed; the
  worker cap/marker data-plane fix remains a separate follow-up.
