# Hermes Stage 2 — Gate 0 qualification record

**Status:** Gate 0 qualification evidence complete for Stage 2B offline
calculation and Stage 2C capture continuity, including the isolated
fail/recover rehearsal and a live pilot-pair measurement. The live
calculation route, HTTP adapter, Hermes scenario/diagnostic tools and
production deployment remain closed until Stage 3.

- **Source:** `ab4115d75f9c915c0eba2d6444a9802618244b9e` (`ab4115d`,
  clean working tree)
- **Candidate image:** built fresh from that source with
  `GIT_DIRTY=false` (`sha256:e3ed8de1866e51171841568ede7ba3012eacc816b696d657eca13e0506db6618`);
  provenance recorded
  `GIT_SHA=ab4115d75f9c915c0eba2d6444a9802618244b9e`,
  `BUILD_UTC=2026-12-23T03:16:44Z`, and `ticks-v2` (SOLUSDT futures
  `0.01`).
- **Isolation:** tests and offline commands ran in containers with
  `--network none --read-only --tmpfs /tmp`. Seeded-store qualification ran
  on disposable internal Docker networks with fresh Postgres 16 and Redis
  containers. The deployed Compose stack and its images/volumes were not
  modified.

## 1. Stage 2B offline calculation qualification

### Full regression suite

The full repository suite passed inside the candidate image in an isolated
container:

```text
2152 passed, 1 skipped, 3 warnings, 312 subtests passed in 91.12s
```

The three warnings are pre-existing `SyntaxWarning` escape-sequence warnings
in `fitting_route_a.py` and state-charter tests; no test failed.

The fresh candidate image also passed an image-only smoke check without a
source mount: `calculate` on a frozen midpoint frame returned `ok`, and
`target score` on the separate later tape settled `reached`. Provenance and
`ticks-v2` values were read from the image itself.

### Determinism, maximum bounds and budgets

In the isolated candidate container:

- All **21 operations** produced identical SHA-256 output hashes across two
  separate fresh subprocess passes (`all21_deterministic_ok`).
- A **50,000-row** frame (29,153,283 bytes, under the 64 MiB input ceiling)
  froze in **2.930s**; `ofi_exceedance` at `4h` returned `ok` in 0.027s,
  `midpoint_target` at `4h` returned `ok` in 0.078s, and `observations` with
  limit 24 returned `ok` (7,050 bytes) in 0.003s.
- `terminal_threshold` with the maximum **8 thresholds** returned `ok` at
  13,830 bytes (under the 16 KiB response ceiling).
- `absorption_events` accepted a 2,048-row frame (domain
  `insufficient_exact_event_windows`) and rejected 2,049 rows with
  `operation_row_budget`.
- Offline isolation: `calculate` and `target score` both completed with
  Redis/Postgres/network/provider modules blocked and fake DSNs configured
  (`offline_isolation_ok`).

### Seeded Postgres fit-read qualification

Against an isolated migrated Postgres on an internal network, the named
Stage 2B fit-read queries passed:

```text
stage2b_seeded_pg_ok [('duplicate_fit_id', 1), ('incompatible_fit_context', 1),
('incompatible_method', 2), ('overlapping_prior_block', 1),
('quality_unproved', 1), ('tick_mismatch', 1)]
```

Covered cases: exact and fractional-millisecond `inserted_at` cutoffs, late
inserts excluded at an earlier cutoff, strict `window_end` bound, interval
filtering, exact as-of lookup with no latest fallback, 32-row cap and
deterministic newest-first ordering, conversion of real ledger rows, and
Route B exclusions for incompatible tick/method/context, overlaps,
duplicates and unproved legacy rows.

## 2. Stage 2C continuity and fail/recover qualification

### Schema and read-role checks

- A fresh Postgres migrated cleanly with `python -m alembic upgrade head`
  through `0021_capture_continuity`.
- `db/reader_role.sql` applied cleanly. `interpret_ro` could read
  `microstructure_capture_segment`, `microstructure_capture_frame`,
  `microstructure_capture_transition` and `microstructure_event_tape`, while
  reading `canonical_output` was denied.
- All Stage 2C unit/integration tests passed inside the full suite and in
  focused runs (`277 passed, 49 subtests passed` in the affected suite
  selection).

### Disposable Redis + Postgres fail/recover rehearsal

Using the real capture writer, real `RedisRuntimeStore` and real
`PostgresRuntimeStore`/`interpret_ro` against disposable stores:

- **Clean segment:** `proven`, with `eligible_closed_buckets`
  `{10s: 179, 15s: 119, 30s: 59}` over the 30-minute fixture window; the
  operator `capture_coverage` command returned `status: proven`,
  `live_eligible: true`, same bucket counts, and exit behavior consistent
  with proof.
- **Redis projection loss:** after `FLUSHDB`, durable Postgres evidence still
  proved `proven`; Redis diagnostics are not the continuity authority.
- **Gap boundary:** `_status("gap")` closed segment 1 with
  `close_reason: gap`; the next bootstrap opened segment 2 with
  `open_reason: gap`. A window crossing the boundary was refused as proof
  (`window_starts_before_segment` plus degraded findings), not extrapolated.
- **Restart boundary:** a new capture session superseded the open segment
  with `close_reason: restart` and opened a new segment; crossing coverage
  remained unproven.
- **Unconfirmed persistence:** closing the open segment externally caused
  the next durable frame commit to fail (`capture_segment_lost`, capture
  raised, `persistence_failed=True`). Recovery opened a new segment with
  `open_reason: persistence_recovery`; crossing coverage stayed
  unproven/degraded.
- **Missing raw frame persistence:** deleting one raw frame row from the
  active segment caused the verifier to return `degraded` with
  `raw_frame_sequence_gap`, `frame_quote_link_broken` and related
  predecessor/watermark findings.

The related unit tests cover missing quote rows, non-exact quality, malformed
or capped transition history, reader/commit/transport clock skew, watermark
staleness, retention/predecessor loss, and restart transition chains.

### Live pilot pair measurement

Pilot scope: **SOLUSDT futures** via the candidate capture image connected to
public Binance depth WebSocket and isolated Postgres/Redis on an internal
Docker network. Measurement window:

- **Duration / segment:** 1,304.7 seconds (21.7 minutes), one uninterrupted
  open segment (`open_reason: bootstrap`, no reconnect/gap/persistence
  boundary).
- **Volume:** 2,580 raw frames and 2,580 quote transitions (`1.98
  frames/s`, `1.98 quote transitions/s`); 1 bootstrap boundary quote and
  2,579 `exact_feed` quote transitions.
- **Operator proof:** `capture_coverage --lookback-minutes 20
  --interval-seconds 10` returned exit `0`, `status: proven`,
  `live_eligible: true`, `eligible_closed_windows: 119`, and
  `eligible_closed_buckets: {"10": 119, "15": 79, "30": 39}` for the
  proven continuous window (`proven_through_ms` at the committed watermark).
  A `--lookback-minutes 30` request (`window_starts_before_segment` because
  the segment is only ~21.7 minutes old) exited `2` with `status: degraded`
  and null proven coverage/buckets — the fail-closed behavior held.
- **Capture clocks/latency:** exchange→receive lag min `-74 ms`, max
  `+843 ms`, avg `+42.5 ms`; durable commit lag min `+1 ms`, max `+53 ms`,
  avg `+5.5 ms`; writer-observer minus DB-commit skew `-34..-1 ms`.
- **Storage at measured rate:** total Postgres relation bytes for the four
  capture/tape tables were 5,521,408 bytes after 1,304.7s (about
  15.2 MB/hour). At that rate the 48-hour retention horizon projects to
  about **0.73 GB** for one pair (frame metadata average row 225 bytes;
  quote event/tape average row 1,186 bytes). Current PG retention is
  unbounded in practice; this measured headroom is the basis for the
  retention budget and later pruning policy.
- **Pilot diagnostic notes:** the Redis-only diagnostics reported one
  stale transition chain left in Redis from the initial setup attempt
  (before the capture was restarted with valid snapshot depth) and one
  frame with exchange time 74 ms ahead of receive time (inside the 5s
  continuity clock bound). Durable continuity proof was unaffected; these
  are reported as diagnostics, not proof evidence.

**Pilot sign-off limitation:** the 4h midpoint operation requires at least
16 hours of eligible continuous history plus boundary context. This cool
pilot run measured the pair's event rate, storage, commit latency and skew,
and proved the 15m/10s OFI 119-closed-bucket requirement where the
20-minute operator window returned proven coverage. It does not yet contain
16 hours of history, so 4h midpoint live eligibility remains explicitly out
of scope until the retention/history gate is observed after the required
duration. The live calculation route is still off and no live admission was
enabled.

## 3. Phase 2C deployment rehearsal, bounded proof and pilot scope

**Status:** complete (2026-12-23, source `ab4115d` + the 2C-2 bounded-proof
and retention change). The rollout was rehearsed on the deployed
`harness-crypto-analysis` Compose stack using its existing volumes — this is
the staging rehearsal 2C-1 asked for, not a production sign-off.

### 2C-1 — Rollout rehearsal on representative existing volumes

- **Migration before grants:** `docker compose run --rm db-init` ran
  `alembic upgrade head` (`0020_drop_dead_chains` → `0021_capture_continuity`)
  and only then re-converged `db/reader_role.sql` (the db-init command chain
  enforces the order). The deployed database revision was read back as
  `0021_capture_continuity`.
- **Images:** fresh builds from source: poller
  (`harness-crypto-analysis-poller`), calculation
  (`crypto-ai-anal-calculation`), db-init and hermes
  (`crypto-ai-anal-hermes`) were created and the running `poller`,
  `calculation` and `hermes` containers recreated on them. The pre-2C
  calculation image (Dec 19) contained none of `worker_control`,
  `market_calculation` or `capture_coverage`; the new image contains all
  three, and the poller image runs the durable capture writer
  (`capture-continuity-v2`, `tape_postgres=True`, pair SOLUSDT/futures — the
  configured WebSocket pair).
- **Reader boundary re-proven on the deployed DB:** as `interpret_ro`,
  `SELECT COUNT(*)` succeeded on `microstructure_capture_segment/frame/
  transition` and on provenance-tagged tape rows; `SELECT` on
  `canonical_output`, `agent_memory`, `runtime_telemetry_event` and
  `governance_ledger` each returned `permission denied`.
- **market_read over the probe:** the actual `market_read` handler was
  invoked inside the running hermes container (store-credential-free):
  `capture_segments` returned `ok` with the live open segment; closed
  namespaces returned typed refusals (`canonical_output` → "The inference
  cycle's ledger…", `agent_memory` → "no such namespace"). The rendered
  profile at `/opt/data` carries the capture series in
  `plugins/market/schemas.json` and the continuity doctrine in
  `workspace/HERMES.md`, `SOUL.md` and `skills/market-doctrine/SKILL.md`.
- **Durable watermark:** the open segment's `last_raw_seq`/
  `committed_update_id` advanced across repeated reads (105→130 in 13 s,
  161→178 in 8 s under v2), and the ledger recorded a real restart boundary:
  segment 1 (`bootstrap`, opened 12:00:56Z) closed with
  `close_reason: restart` when the new writer superseded it, and segment 2
  opened fresh — the fail/recover rehearsal behaviors appear in the deployed
  ledger, not only in fixtures.

### 2C-2 — Bounded reads and enforced retention (capture-continuity-v2)

The Gate 0 numbers were a projection, and the v1 verifier scanned the whole
active segment (`min_seq == 1 && count == last_seq` over every frame and
quote) while its transition read was pair-wide, so enough historical
transitions degraded a clean new segment forever. The source change:

- **Window-scoped evidence contract** (`capture-continuity-evidence-v2`):
  the reader aggregates only the requested window, seeded by the predecessor
  quote (and its frame) at the window boundary and capped by the committed
  watermark. The verifier (now `capture-continuity-v2`) checks the boundary
  (`min_seq == pred_seq + 1`), in-window contiguity, and the watermark chain
  only when the watermark is inside the window; a `window.proof_end_ms`
  cross-check fails closed on reader/verifier disagreement. Proof cost grows
  with the window, not the segment age.
- **Transitions are per-segment**: the 512-transition bound applies to the
  current segment's own durable history; pair-wide history from older
  segments can no longer exhaust it (`transition_history_capped` now means
  this segment's chain is truncated).
- **Enforced retention**: `MICROSTRUCTURE_RETENTION_HOURS` (default 48, `0`
  disables). A periodic prune (15 min cadence, never gating capture) deletes
  tape rows, raw frames, transitions and closed segment rows older than the
  floor; the open segment's prefix is pruned too. Window-scoped proof needs
  only the watermark, the predecessor boundary and in-window sequences, so
  windows reaching past the floor fail closed as `predecessor_quote_missing`
  instead of rescanning pruned history.
- **Tests:** focused Stage 2C suite extended (window-bounded proof at a
  representative 4,000-row segment rate, pair-wide-cap immunity,
  version/window gates, pruned-history fail-closed, watermark-chain gaps,
  prune ordering/floor, capture wiring, env parse). Full regression inside
  the candidate image, offline container:
  **2,176 passed, 2 skipped, 345 subtests passed in 98s**.
- **Live evidence:** the first prune pass on the deployed store deleted
  22,012 tape rows (legacy pre-2C rows older than the floor) with capture
  unaffected; the v2 reader SQL ran against the deployed Postgres and
  window-scoped aggregates matched the verifier's expectations; the young
  segment rejected a 20-minute request fail-closed
  (`window_starts_before_segment`, `predecessor_quote_missing`) until it
  accumulated the window. At 12:52Z, after 22 clean minutes of capture, the
  deployed `capture_coverage --lookback-minutes 20 --interval-seconds 10`
  returned **exit 0, `proven`, `live_eligible: true`, 119 closed 10s
  buckets** (15s: 79, 30s: 39) — the Gate 0 pilot floor reproduced on the
  staging deployment through the window-scoped v2 proof, with the only
  finding being the Redis-side diagnostic
  `retained_transition_chain_inconsistent` (not proof evidence). A 40-minute
  lookback beyond the segment's age returned **exit 2** with
  `window_starts_before_segment` and `predecessor_quote_missing` and no
  windows — the fail-closed boundary held. Post-prune ledger state: 54,440
  tape rows (5,866 provenance-tagged), 5,873 frames, 6 transitions, 2
  segments; capture continued committing throughout.

### 2C-3 — Approved scope: what the evidence supports

- **Approved pilot scope — 15m/10s OFI exceedance only, on SOLUSDT
  futures**, and only per-attempt: immediately before each pilot
  calculation, `capture_coverage --lookback-minutes 20 --interval-seconds 10`
  must return `proven` (exit 0, `live_eligible: true`). Pilot windows are
  explicit and bounded by the proven range: **`fit_window_minutes=20`** and
  **`distribution_lookback_minutes=20`** — the pilot's proven 20-minute
  window yields exactly 119 closed 10s buckets, which is 30 rolling windows,
  the minimum the operation accepts. The offline defaults (30m fit,
  120m distribution) are **not** covered by pilot evidence and remain
  offline-qualification defaults.
- **Not approved live:** every other operation/horizon. In particular the
  **4h midpoint support is deferred**: it needs ≥16 h of eligible continuous
  history plus boundary context — at the measured ~1.98 events/s that is
  ~114,000 quote rows, beyond the 50,000-row frame cap, so it requires a
  framing/segmentation design change first; capture time alone does not
  qualify it.
- **Live calculation route stays closed** (Stage 3): no
  `POST /v1/market/calculate`, no `market_scenario`/`market_diagnostics`
  registration. The 119-closed-bucket proof is the coverage floor for the
  OFI pilot, not a successful live calculation — a usable primary fit and 30
  usable rolling windows still have to be demonstrated per attempt within
  the proven range.
- **Concurrent-work note:** during this rehearsal the working tree gained an
  unrelated, in-progress Redis-authenticated-ACL compose change (secret-file
  mounts under `RUNTIME_SECRET_DIR`, `./.secrets` not yet materialized). It
  blocks plain `docker compose up` recreations of redis/poller; this rollout
  deployed poller/calculation from the HEAD compose definition (project
  `harness-crypto-analysis`) to avoid pulling half of that unfinished work
  into the data plane.

## 4. Gate disposition

- **Stage 2B qualification:** closed for source/isolated candidate
  qualification; fixture passes are qualification evidence, not production
  readiness.
- **Stage 2C isolated fail/recover and pilot measurement:** closed as Gate 0
  evidence; production deployment, Redis authentication/scoping, and Stage 3
  service/tool surfaces remain open.
- **Phase 2C deployment rehearsal (2C-1/2C-2/2C-3):** closed for the staging
  deployment on the existing volumes — migration/grant ordering, image and
  profile verification, advancing watermark, reader boundary, proven
  continuity on the deployed store, bounded proof v2 and enforced retention
  are recorded above. The live calculation route remains closed until Stage
  3; the 4h midpoint scope is deferred with an explicit qualification path;
  the 15m/10s OFI pilot is the only live scope whose coverage precondition
  the deployment has demonstrated.
- **Next phase:** Stage 3 tool path. Do not enable
  `POST /v1/market/calculate`, register `market_scenario`/
  `market_diagnostics`, or cut over until Stage 3 isolation/budget gates and
  Stage 4 rehearsal pass.

## Stage 3-2 follow-up (2026-12-23)

The Stage 2 gate records above remain historical evidence, not a deployment
claim. Phase 3-1 added authenticated Redis identities, scoped scenario grants
and the opt-in internal store-reader topology. Phase 3-2 now adds the
read-only live OFI input adapter, `market-scenarios` service,
`market_scenario` Hermes client and the calculation-service wall route in
source, verified with disposable PostgreSQL/Redis/Compose fixtures. Neither
`POST /v1/market/calculate` nor Hermes tool registration is enabled by
default; production deployment, real pinned Hermes CLI/Telegram call proof
and Stage 4 cutover remain open. See
[HERMES_STAGE3_2_CALCULATOR.md](HERMES_STAGE3_2_CALCULATOR.md) and
[HERMES_STAGE3_1_STORE_ACCESS.md](HERMES_STAGE3_1_STORE_ACCESS.md).
