# Gold Decomposition — Technical Spec (Half 1 only)

Status: IMPLEMENTED IN THE WORKING TREE through the shell-deletion pass.
Sections 1–10 preserve the original proposal; sections 11 onward record
subsequent operator-approved scope changes and implementation. Live parity
and deployment have not been verified; deletion was explicitly authorised
without that gate.
Scope decision (operator, 2026-12-16): implement ONLY the "awaken the dormant
system" half. The formatting plane / new orthogonal plane is DROPPED for now.

---

## 1. What this pass does, and what it deliberately does not

IN SCOPE
1. Awaken the dormant functions that already exist in the calculation and
   analysis modules, by calling them from the worker that already owns them.
2. Publish the gold-level facts each worker owns, as new keys on that worker's
   existing projection.
3. Delete the shell-side gold implementation once parity is proven.

OUT OF SCOPE (dropped)
- Any new plane or new compose service. Domain workers in the existing
  planes were subsequently authorised (sections 12–13).
- Any formatting/rendering layer. After this pass there is NO 15-section gold
  report and NO `market.read(mode="report")`. The agent reads published
  namespaces and composes its own answer. That is the accepted consequence.

---

## 2. Constraints this pass must not break (verified in code)

| Rule | Where | Effect on this pass |
|---|---|---|
| A worker imports exactly ONE substrate module | `tests/test_worker_conformance.py:65` | New calls must come from the module the worker already imports |
| No banned module-scope imports (clients, composition, flow/orderbook/technical/volume_profile/delta/signals, binance) | `tests/test_worker_conformance.py:76` | No client-taking functions may be awakened |
| No sibling worker imports | `tests/test_worker_conformance.py:85` | No worker may read another worker's module |
| DEPENDENCIES restricted to the allow-map (only `signals -> tape`) | `tests/test_worker_conformance.py:98` | No new cross-worker data edges |
| Substrates never import each other / runtime / clients; analysis never imports calculations at module scope | `tests/test_substrate_graph.py:77,89,106` | Cross-substrate facts belong to analysis workers or to a new pure function in the owning module |
| Analysis worker must declare a `substrate:*` input | `governance/analysis_fsm.py` `_plane_rules` | No analysis worker may be added without one |
| Manifests derive from the registries | `governance/manifest.py:147` | Adding no worker means no governance change |
| Published payload lists are capped at 128 items with a `__truncated__` marker | `substrate_worker/contracts.py:166` | Every new list key must fit or accept the marker |
| Stored schema mismatch cold-starts the worker | `core/base.py:335-345` | A `SUBSTRATE_STATE_SCHEMA_VERSION` bump invalidates prior state for every worker |

Cadence bounds the freshness of everything published (current values):
`large_print` 5s/60s · `signals` 15s/120s · `anchors`/`density`/`ladders`/`tiers` 30s/120s ·
`delta`/`tape` 60s/180s · `oi`/`volume_profile` 60s/300s · `technicals`/`migration` profile-defined ·
analysis workers 60s–300s cooldown, 600s staleness.

---

## 3. Per-worker changes (the core of the pass)

Each row: the dormant function, the new output key, and the shell code it
replaces. All functions below already exist and are already importable by the
named worker — this pass adds calls and keys, not math.

### Calculation plane

**density_worker** (`calculations/substrates/density.py`)
- awaken `rolling_density`, `zone_depth`, `zone_ratio_grid`, `zone_buy_sell`
  → new keys `rolling_density`, `zone_depth`, `zone_ratio_grid`, `zone_buy_sell`
  → replaces gold `_depth_bands` / `_touch_ba` / `_crossing`
  (`hermes/tooling/gold_format.py:737-791`)
- new pure function in `density.py`: combined spot+futures wall detection with
  the local-ratio (40-level median) rule → key `book_walls`
  → replaces gold `Context._walls` / `Context._local_ratios`
  (`gold_format.py:404-442`). The worker already reads both books
  (`density_worker.py` reads `evidence["spot"]` and `evidence["futures"]`).
- new pure function in `density.py`: cluster the top density windows → key
  `magnet_clusters` → replaces gold `_magnet_cluster` (`gold_format.py:557`)

**delta_worker** (`calculations/substrates/delta.py`)
- awaken `delta_variable`, `range_imbalance`, `tbr_avg_pct`
  → keys `delta_variable`, `range_imbalance`, `tbr_avg_pct`

**tape_worker** (`calculations/substrates/tape.py`)
- awaken `price_bucketed_flow`, `correlate`
  → keys `price_bucketed_flow`, `flow_correlation`
- see gap G1/G2 below for OFI and absorption, which have no owner today

**technicals_worker** (`calculations/substrates/technicals.py`)
- awaken `wick_rejections` → key `wick_rejections`

**oi_worker** (`calculations/substrates/positioning.py`, already live:
`find_walls`, `oi_implied_value`, `oi_inflow_outflow`, `oi_weighted_contracts`)
- new pure function: OI long/short decomposition over the worker's own prior
  state / events → key `oi_decomposition`
  → replaces gold `_positioning` decomp block (`gold_format.py:620-643`)

**No dormant functions** (already publish what gold re-shapes; the shell just
stops re-shaping): `anchors_worker`, `ladders_worker`, `large_print_worker`,
`migration_worker`, `signals_worker`, `tiers_worker`, `volume_profile_worker`.
`signals_worker` already carries `snapshot` + `own_last_output`, which is the
natural home for the cross-cycle diff gold computes in §8.

### Analysis plane

**wall_migration_worker** (`analysis/wall_migration.py`)
- awaken `densest_clusters`, `level_absorption`, `depth_qty`, `depth_qty_at`,
  `default_wall_band`, `keystone_holds_scorecard`
  → keys `densest_clusters`, `level_absorption`, `depth_bands`, `wall_band`,
  `keystone_holds_scorecard`
- closes the worker's own documented Pass-2 gap: `scorecard_factors.bid_ask_qty_ratio`
  is currently `None` ("needs depth book — Pass 2", `wall_migration_worker.py`)

**oi_analysis_worker** (`analysis/oi.py`)
- awaken `wall_break_assessment` → key `wall_break_assessment`
  (leave `analyze_open_interest` dormant: it takes a Binance client, banned)

**liquidation_worker** (`analysis/liquidations.py`)
- awaken `trade_clusters` → key `trade_clusters`
  (leave `analyze_liquidation_pressure` dormant: client-taking, banned)

**stage_worker** (`analysis/stage.py`)
- awaken `vol_direction_split` → key `vol_direction_split`

**demand_worker / regime_worker** — nothing dormant (`bind_flow_summary` is a
seam, not a fact).

---

## 4. Gaps: gold facts with no worker owner

These must be decided in this pass or explicitly deferred, because deleting the
shell implementation removes them otherwise.

- **G1 — OFI window aggregates.** Gold `_ofi_metrics` (`gold_format.py:468-554`)
  computes window sums, flip counts, depth spikes and OFI/mid correlation over
  the `micro.ofi` stream. No worker reads `micro.ofi`. Candidate homes:
  `tape_worker` (flow domain, already `ws_input=True`) or `delta_worker`.
- **G2 — absorption / wall lifecycle.** `microstructure/events.py`
  `detect_absorption` / `detect_walls` / `replay_agreement` are called only by
  the OO plane (`nooa_harness/inference/tooling/tools_evidence.py:114-116`).
  They need `OrderBookEvent` rows from `micro.raw` / `micro.events`. Candidate
  homes: `tape_worker` or `large_print_worker` (both `ws_input=True`).
- **G3 — path absorption / cascade.** `analysis/path_absorption.py`
  (`cum_ask_to`, `cum_bid_to`, `fuel_ratio`, `simulated_ascent`,
  `simulated_descent`, `wall_concentration`, `fall_short_level`,
  `tbr_oi_combo`) has NO worker. It is cross-substrate (book + tape + OI), so
  it belongs to an analysis worker — but an analysis worker importing a second
  analysis module breaks the documented "exactly one analysis module" rule
  (`analysis_worker/__init__.py` docstring). Amending that rule is a decision.
- **G4 — auction + macro.** `analysis/auction.py` (pure over trades/book) and
  `analysis/macro.py` (client-taking, banned) have no workers. Auction is
  awakenable; macro is not, under the current conformance rules.
- **G5 — prior snapshot / floor history.** Gold §8 cross-cycle diff and §12
  floor history are backed by the shell's `state_store.py` files. `signals_worker`
  can host the cross-cycle diff via `snapshot` + `own_last_output`; the floor
  history ledger has no owner and will be lost unless one is chosen.

---

## 5. Contract changes

- Adding keys to `SubstrateStatePayload.output` needs no schema bump (the
  payload's `output` is a free-form dict, `contracts.py:243-336`).
- If a versioned block is preferred, bump `SUBSTRATE_STATE_SCHEMA_VERSION`
  through `SCHEMA_VERSION_REGISTRY` (`contracts.py:24`) — and note that a bump
  cold-starts every worker (`core/base.py:335-345`).
- Every new list key is subject to `bound_arrays` (cap 128). Zone grids,
  clusters and ladders must either fit or carry the `__truncated__` marker
  deliberately.
- No namespace is added, so `redis_store.NAMESPACES`, the probe surface and
  `schemas.json` are unchanged by this pass.

---

## 6. Shell deletion (only after parity)

Delete:
- `hermes/tooling/gold_format.py` (2,175 lines — the Context god object)
- `hermes/tooling/market_state.py` (26-namespace parallel fetch)
- `hermes/tooling/state_store.py`, `hermes/tooling/state_cleanup.py`
- the cleanup daemon in `hermes/entrypoint.sh` and the tooling state dir
  creation in `hermes/render.py`
- `market.read` `mode="report"` in `hermes/plugins/market/__init__.py` and the
  report path in `hermes/tooling/market_read.py` / `helper.py`

Then:
- regenerate `hermes/plugins/market/schemas.json` (`probe_schema --check` first)
  and bump `SURFACE_VERSION` in `market_service/runtime/surface.py`
- rewrite the prompt stack (`hermes/profile/SOUL.md`, `HERMES.md`,
  `skills/market-doctrine/SKILL.md`): no gold skeleton, no `<<FILL>>` slots,
  citation paths per namespace
- update `tests/test_tooling_layer.py` (it tests the deleted modules)

---

## 7. Test plan

1. Per-worker tests: each new key is present on a healthy fire, and absent or
   explicitly null when its input is missing (null discipline, no zero-fill).
2. Parity harness BEFORE deletion: capture a live state fixture, compare every
   gold-derived value against the published key, field by field.
3. Pins to update only if dependencies change: `tests/test_worker_conformance.py`
   allow-map.
4. Acceptance: full suite with no new failures against the current baseline
   (1 pre-existing failure:
   `tests/test_substrate_resume.py::Kill9ResumeTests::test_restart_converges_to_same_output`).

---

## 8. Sequencing

- Phase 0 — parity probe on a captured fixture (decides move vs rewrite per fact).
- Phase 1 — awaken dormant functions per worker, publish new keys. No deletions.
- Phase 2 — dual-read verification against the live stack.
- Phase 3 — delete the shell gold implementation; rewrite the prompt stack;
  regenerate the schema.
- Phase 4 — remove the parity harness's shell side; final suite run.

---

## 9. Risks

- Freshness becomes cadence-bound per worker (5s–300s); there is no
  question-time compute any more.
- Loss of the report, the prior-snapshot diff and the floor-history ledger
  unless gaps G4/G5 get an owner.
- Rule amendments may be needed for G3 (second analysis import).
- Payload growth in Redis latest keys and `.events` streams
  (`REDIS_STREAM_MAXLEN` default 1200).
- The tree already carries a large uncommitted pass; a concurrent writer may
  touch the same worker files.

---

## 10. Open decisions

1. G1/G2 homes: `tape_worker`, `delta_worker`, or `large_print_worker`?
2. G3: amend the one-analysis-module rule and host path_absorption in
   `wall_migration_worker`, or defer cascade entirely?
3. G4: awaken `auction` (pure) — yes/no? (`macro` stays dormant.)
4. G5: host the cross-cycle diff in `signals_worker`; drop floor history?
5. Schema: additive keys without a version bump, or a versioned block?

---

## 11. Implemented (phase 1, additive only — no deletions yet)

Landed 2026-12-16. No namespace, schema, governance or cadence change; no
shell file deleted.

| Worker | New output keys | Source functions |
|---|---|---|
| `density_worker` | `zone_depth`, `zone_ratio_grid`, `zone_buy_sell`, `book_walls`, `magnet_clusters` | `zone_depth`, `zone_ratio_grid`, `zone_buy_sell` (awakened) + new `combined_book_walls`, `cluster_price_levels` in `calculations/substrates/density.py` |
| `tape_worker` | `futures_price_bucketed_flow`, `spot_price_bucketed_flow` | `price_bucketed_flow` (awakened) |
| `technicals_worker` | `wick_rejections` | `wick_rejections` (awakened) |
| `oi_worker` | `oi_decomposition` | new `oi_long_short_decomposition` in `calculations/substrates/positioning.py` |
| `stage_worker` | `vol_direction_split` | `vol_direction_split` (awakened) |

Tests: `tests/test_gold_awakening.py` (15 tests) plus the two compute-shape
pins updated (`tests/test_density_worker.py`, `tests/test_wave1_workers.py`).

Still deferred: G1 (OFI windows), G2 (absorption/wall lifecycle), G3
(path_absorption/cascade — no worker), G4 (auction — no worker), G5
(prior snapshot / floor ledger), and the analysis-plane depth keys
(`wall_migration` densest clusters / level absorption / scorecard, which need
a book in analysis evidence). Shell deletion is phase 3 and is NOT done.

---

## 12. Gap closure — new analysis workers (2026-12-16)

Every open gap now has a projecting owner in the analysis plane. No new
compose service: the workers join the existing `analysis` container through
`ANALYSIS_WORKER_REGISTRY` and `ANALYSIS_NAMES`.

| Gap | Worker | Pure module | Publishes |
|---|---|---|---|
| G3 cascade / fuel | `path_absorption` | `analysis/path_absorption.py` | `fuel_ratio`, `simulated_ascent`, `simulated_descent`, `fall_short_level`, `wall_concentration`, `tbr_oi_combo` |
| G4 auction | `auction` | `analysis/auction.py` | `verdict`, `reasons`, per-venue `microprice` / `flow` / `persistence`, `derivatives` |
| G1 OFI windows | `ofi_windows` | `analysis/ofi_windows.py` (new) | window sums/means/medians, flips, OFI-mid correlation, depth spikes, `newest_end_ts_ms` |
| G2 absorption / walls | `absorption` | `analysis/absorption.py` (new, binds `microstructure.events`) | absorption events, wall lifecycles, detector logs, replay agreement |
| G5 cross-cycle floor | `floor_ledger` | `analysis/floor_ledger.py` (new) | `entry` (mechanical class, effective label, prior age, keystone deltas) + bounded `floor_rows` |

Contract changes: `SURFACE_VERSION` 6 → 7; `hermes/plugins/market/schemas.json`
regenerated (15 new readable namespaces); `tests/test_probe_surface.py`
majority guard restated as a ratio because each worker adds a closed
heartbeat marker.

Tests: `tests/test_gap_workers.py` (17 tests). Full suite: 1943 passed,
1 pre-existing failure (`tests/test_substrate_resume.py`).

Still open: `analysis/macro.py` (client-taking — banned by worker conformance)
and the shell deletion (phase 3).

---

## 13. Gap A + Gap B closed (2026-12-16)

**Current calculation methods** — `calculations/substrates/__init__.py`
owns `METHOD_VERSIONS`. `SubstrateStatePayload.create` tags new computations
in the existing provenance map. Loading an older projection preserves its
original provenance. See the [accuracy review](CALCULATION_ACCURACY.md) for
the affected measurements and the replay boundary. The closeout below is
historical.

**Gap A — `wall_migration` depth-book keys.** The raw window the core builds
already carries the full book, so the worker's documented "Pass 2" deferral is
gone. `wall_migration_worker.compute` now publishes `densest_clusters`,
`level_absorption`, `depth_at_keystone`, `wall_band` and
`keystone_holds_scorecard` (null unless all five factors are numeric), and
`scorecard_factors.bid_ask_qty_ratio` carries a real ratio.

**Gap B — OFI windows + absorption moved to the calculation plane.** Raw-stream
aggregation is not a reduction of substrate state, so it does not belong in
the analysis plane:

| Moved | New home | Deleted |
|---|---|---|
| `ofi_windows` | `calculations/substrates/ofi_windows.py` + `substrate_worker/ofi_windows_worker.py` | `analysis/ofi_windows.py`, `analysis_worker/ofi_windows_worker.py` |
| `absorption` | `calculations/substrates/absorption.py` + `substrate_worker/absorption_worker.py` | `analysis/absorption.py`, `analysis_worker/absorption_worker.py` |

Both workers declare `INPUT_STREAMS = ("raw",)` and read their streams through
a `_cached_evidence` override (`micro.ofi` + `micro.status`, `micro.events`).
`SURFACE_VERSION` 7 → 8; `schemas.json` regenerated.

`analysis/macro.py` is out of scope: client-taking, no runtime relevance.

Suite: 1944 passed, 1 pre-existing failure (`tests/test_substrate_resume.py`).

---

## 14. Shell deletion completed (operator-authorised)

Removed the shell's `gold_format.py`, `market_state.py`, `state_store.py`
and `state_cleanup.py`. Removed the report orchestration and report-building,
prior-snapshot and floor-history helper APIs. Removed cleanup-daemon startup
and automatic creation of the workspace state directory.

`market.read` now requires `namespace`, defaults to `view`, and accepts only
`view`, `manifest`, `full` or `describe`. Report mode is rejected before
transport. The surface contract was version 9 at this step; the subsequent
prune is version 10 and the read-depth pass is version 11.
SOUL, HERMES, doctrine and plugin descriptions now direct the agent to
published namespaces rather than a shell-generated report.

The read-only helper, probe client, `raw_read`, `isolated_read`, the raw
probe route and `execute_code` are now retired. No worker logic or Redis
projection was deleted.

Persistent-volume upgrade: render removes the retired runtime-owned
`/opt/data/tooling` directory and preserves workspace state.

Verification: full pytest returned 1949 passed, 1 failed, 93 subtests passed.
The sole failure remains `Kill9ResumeTests.test_restart_converges_to_same_output`
(`RedisRuntimeStore.publish_raw_evidence` is absent), as recorded before this
pass. Focused unittest returned 88 tests, OK. Generated schema check and shell
syntax check pass. Tests exercise the real read-only HTTP client against a
local stand-in and render an existing home twice to verify idempotent removal.

No Docker rebuild/restart or live-market parity check was performed in this
pass. Source completion is not a claim that the running container was updated.
