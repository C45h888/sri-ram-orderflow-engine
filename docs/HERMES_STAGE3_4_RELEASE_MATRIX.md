# Hermes Phase 3-4 — release matrix, measurement, and sign-off work package

This is the Phase 3-4 package defined by the
[migration plan](HERMES_MIGRATION_PLAN.md) ("Close the release matrix") and
handed over by the [Phase 3-3 staging runbook](HERMES_STAGE3_3_STAGING.md)
package 33-9. It owns the measured release matrix for the single approved
`ofi_exceedance` pilot plus the wall route, the live failure/refusal matrix,
and the operator + market-method-owner sign-off record. It does **not**
authorize a production deployment, add operations/horizons, or introduce a
blanket queue/concurrency cap — existing contracts stay, and any per-tool
limit is chosen from measurements and documented here.

## Non-negotiable contract constraints

- No new global request gate, queue gate, or one-size-fits-all tool cap
  (Phase 3-2 keeps the typed `8 KiB`/`16 KiB` request ceilings owned by
  `market_service/market_calculation`, the operation input bounds, the
  `scenario_ro` statement/lock/connection settings, and the existing Hermes
  tool output limits).
- Wall limits remain the existing wall-tool defaults, configurable without
  code: `SCENARIO_WALL_MAX_REQUEST_BYTES`, `SCENARIO_WALL_MAX_RESPONSE_BYTES`,
  `HERMES_WALL_REQUEST_BYTES`, `HERMES_WALL_RESPONSE_BYTES`.
- Per-operation ceilings and measured resource bounds are enforced; larger
  future tools add operation-specific bounds, never a common new cap.

## Measurement matrix

Every row must be measured against the pinned Phase 3-3 candidate images on
the disposable staging stack, over representative cadences (multiple
derivative refreshes and worker cycles), not a single green probe.

| Dimension | Method / source of truth | Existing reference points | Evidence to record |
|---|---|---|---|
| Worker freshness | Advancing `raw.latest` / `derivatives.latest` / eligible substrate + analysis outputs vs the Stage 1 cadence rehearsal; durable freshness = `capture_segments` watermark fields, never Redis stream ids | Baseline advancement deltas (+4,032…+4,906 ms payload timestamps; `HERMES_MIGRATION_BASELINE.md`) | Per-plane age/lag curves over ≥3 refresh cycles; agreed ceiling from the Stage 0 baseline |
| Probe p95 (market_read) | Repeated `POST /tool/ns.read` against `calculation-probe:8050` under the staging cadence | 8.03 ms pre-change / 6.23 ms candidate over 12 calls (baseline) | ≥100-sample p50/p95/p99 before and during scenario load |
| Store load | Redis `used_memory` + prune counters vs `REDIS_MAXMEMORY` guard; Postgres row growth/retention prune counts | ~15.2 MB/h, ~0.73 GB per 48h horizon per pair; post-prune ledger 54,440 tape rows | Memory/load samples under cadence + scenario traffic; prune evidence |
| Scenario latency | `POST /v1/market/calculate` end-to-end (service handler, adapter, continuity proof, registry execution) | Gate 0 offline: 50k-row frame freeze 2.93 s; `ofi_exceedance` 4h 0.027 s; durable commit avg +5.5 ms | p50/p95 over ≥50 real calls incl. success + qualified-null |
| Wall route limits | `POST /v1/market/wall` size/timeout behavior; legacy `/wall` comparison | 72–113 ms at 15,270 B; 16,384 B accepted / 16,385 B → HTTP 413; result >8 KiB rejected; ~3.9 s probe error | Measured limit table per configured bound; legacy-route parity |
| Deadline cancellation | Client-side deadline firing mid-acquisition and mid-computation; service log shows cancelled acquisition; no partial result is returned as success | `capture_coverage` exit contract (0 proven / 2 unknown+degraded / 1 error) | Transcript of a cancelled call showing fail-closed status |
| Compute isolation | `compute` remains sandbox-only; scenario refusal never falls back to `compute` | Receipt failure cases pinned in `tests/test_hermes_compute.py` | Refusal→no-compute-fallback transcript |
| Tool surface integrity | `market_read` unchanged while scenario switches flip; catalogs match the flag matrix | `tests/test_probe_surface.py`, `tests/test_hermes_profile.py` | Catalog dumps per switch state |

## Live failure / refusal matrix (staging, seeded and live paths)

Each case: trigger → observed status/reason → no retry loop → `market_read`
surface unchanged afterwards.

1. Stale capture status / stale anchor (aged `micro.status`).
2. Open gap inside the requested window (`raw_frame_sequence_gap`).
3. Non-exact quote quality in the window (`non_exact_quote_quality`).
4. Missing predecessor (`predecessor_quote_missing`, incl. past the 48h
   retention floor).
5. Missing source (segment lost / `capture_segment_lost`,
   `persistence_failed=True` → `degraded`).
6. Capped tape (window exceeding the row/frame caps → explicit `capped`,
   never silent truncation).
7. Wrong pair / venue / horizon / window (request identity mismatch →
   refused with the supported scope named).
8. Malformed request and oversized request (→ typed validation error / 413).
9. Service outage mid-call (connection refused/timeout → client fail-closed).
10. Tampered or truncated response (client integrity verification refuses).
11. Closed-namespace probe reads (e.g. `canonical_output`, `agent_memory`) —
    refusal text unchanged.
12. Compute receipt forgery / replay / turn-session mismatch (negative checks
    already pinned; rerun in the built image).

## Per-tool limit table (pinned by code/config; boundary-measured where marked)

No blanket queue/concurrency cap exists or is added; these are the existing,
operation-specific limits the release matrix enforces and documents.

| Surface | Limit | Value | Source | Boundary measured |
|---|---|---|---|---|
| Typed scenario request | `MAX_REQUEST_BYTES` | 8 KiB | `market_service/market_calculation/contracts.py:15` | yes — oversized → HTTP 413 `invalid_request_size` (failure matrix 9/9) |
| Typed scenario result | `MAX_RESULT_BYTES` | 16 KiB | `contracts.py:16` | client-side `response_too_large` guard (plugin); service-side encode guard |
| Frame input rows | `MAX_ROWS` | 50,000 | `market_calculation/frame.py:28` | Gate 0 offline (50k-row freeze 2.93 s) |
| Absorption event rows | `ABSORPTION_MAX_ROWS` | 2,048 | `market_calculation/events.py:29` | offline fixtures |
| Linear/wall event rows | `LINEAR_MAX_ROWS` | 50,000 | `market_calculation/events.py:30` | offline fixtures |
| Wall service route request | `SCENARIO_WALL_MAX_REQUEST_BYTES` | 16 KiB (configurable) | `market_service/commands/scenario_server.py:30` | yes — 16,385 B → 413; 16,384 B passes (wall boundary 4/4) |
| Wall service route response | `SCENARIO_WALL_MAX_RESPONSE_BYTES` | 8 KiB (configurable) | `scenario_server.py:31` | service-side encode guard |
| Hermes wall plugin | `HERMES_WALL_REQUEST_BYTES` / `HERMES_WALL_RESPONSE_BYTES` | configurable | `hermes/plugins/compute/` | plugin-level; exercised in 33-7 |
| `scenario_ro` PG role | statement / lock / idle timeouts, connections | 2 s / 250 ms / 3 s / 4 | `db/scenario_reader_role.sql:106-109` | enforced server-side; live ACL checks in 33-3 |
| Probe `ns.read` paging | `MAX_OFFSET` / `MAX_COUNT` | 200 / 50 (path index ≤ 249) | `market_service/runtime/probe.py:48-54` | existing probe tests |
| Hermes tool output | `tool_output.max_bytes` / `max_lines` / `max_line_length` | 50,000 / 2,000 / 2,000 | `hermes/profile/config.yaml.tmpl` | profile tests |
| OFI pilot scope | symbol/venue/horizon/buckets/windows | SOLUSDT/futures, 15m, 10s, 20m/20m | pinned in `hermes/plugins/market/__init__.py` `_SCENARIO_PILOT` | refusal evidence: out-of-scope → `status:"refused"` at HTTP 200 |

## Harness pieces already built (runnable before the stack)

- `scripts/measure_probe_latency.py` — probe p95 sampler (read-only); a
  loaded-host baseline is archived in `docs/artifacts/stage3-peer/`.
- `scripts/measure_store_load.py` — Redis memory/persistence/keyspace +
  Postgres table/size + engine stats sampler (read-only, in-container probes
  only); loaded-host baseline archived alongside.
- `tests/test_stage34_deadline.py` — deadline-cancellation row: a black-hole
  service must yield the typed `scenario_service_unavailable` error within
  the client deadline, the handler must map it to the typed error envelope
  with no `compute` fallback, and a malformed `MARKET_SCENARIO_TIMEOUT_S`
  must fail safely. Passing offline (repo image).

## Execution prerequisites and sequencing

- Requires Phase 3-3 packages 33-2/33-3 (disposable four-overlay stack,
  topology/auth proof) and the pinned image set from 33-1.
- Runnable **before** the stack exists: the offline unittest suites, the
  `hermes_schema --check`, both fixtures, and the sandbox suite in the built
  compute image; per-tool limit values may be *documented* from these but
  latency/load rows need the live stack.
- Full model-enabled shell check only with the staging credential supplied to
  that process (`HERMES_MINIMAX_API_KEY` path explicitly exercised). Resolved
  at Stage 5 (2027-01-02): the legacy `NOOA_API_KEY` fallback was removed, so
  the Hermes-owned binding is the only binding.

## Sign-off record

Attach to the Phase 3-4 record: project + env path (not values), image
IDs/digests incl. the Hermes base, all matrix rows with raw numbers, the
failure/refusal transcripts (redacted), the per-tool limit table with the
measurements that justified each value, the deadline-cancellation evidence,
and explicit operator + market-method-owner approval of any reduced release
scope. A reduced scope must be explicit and approved — never silently dropped
capability or a promised long horizon. The OFI pilot passing is not acceptance
of the full contract; Route B, other horizons, `market_diagnostics` and 4h
midpoint remain closed.

## Status

- [x] 34-1 fixture matrix captured on disposable staging and code-validated
  `hermes-stage34-20261224134310` (2026-12-24): live `ok` fixture from
  22m20s+ captured SOLUSDT/futures tape, live early/stale/not-running
  refusals, seeded `insufficient_windows`, historical 2026-12-23
  `capture_segment_missing` record, pinned Hermes handler proofs, and
  invariant validation plus automated fixture contract tests
  (`tests/test_stage34_fixtures.py`) — see
  `docs/artifacts/hermes-stage34-20261224134310/` (`scope.json`,
  `fixtures/manifest.json`, `fixtures/validation.json`,
  `code_validation.json`). Server-side request deadline/cancellation is
  implemented in `market_service/commands/scenario_server.py` with tests;
  the measurement campaign remains open.
- [ ] Actual model-path (CLI + authorized Telegram) live `ok` proof needs a
  staging-only model credential (and separate staging Telegram token/operator
  id); no production `.env` credential was used.
- [x] Work-package definition (this document)
- [x] Failure/refusal driver (`scripts/run_failure_matrix.py`): 9/9
  transport/identity/size cases against the pinned staging service;
  domain refusals confirmed as HTTP 200 + `status: "refused"` envelopes
- [x] Wall-limit boundary row (driver `--wall`): 4/4 — the 16 KiB ceiling
  is exact (16,385 → 413; 16,384 passes the size check); wall ACCEPT path
  still needs live book data
- [x] Freshness sampler (`scripts/measure_freshness.py`); loaded-host
  baseline archived
- [x] Fresh current-tree staging 34-2/34-3/34-4 evidence captured in
  `docs/artifacts/hermes-stage34-20261224162049/`: probe baseline/load/outage,
  scenario ok/refusal/wall latency, 120s load + freshness/store/resource
  sampling, saturation burst, live deadline cancellation, seeded continuity
  cases, transport/domain/closed/integrity/compute/capped checks, same-volume
  flag rollback, rotation fixture and retained OOAgent/operator binding.
- [x] Scenario latency sampler (`scripts/measure_scenario_latency.py`) added;
  freshness sampler accepts bounded mode/count + capture-watermark fields;
  store sampler records peak/eviction/expiry/command counters. The staging
  measurement run/judgment remains open (34-2).
- [ ] Baseline re-measure of probe p95 / freshness / store load on the pinned
  staging stack
- [ ] Scenario latency + wall limit measurement runs
- [ ] Deadline-cancellation + failure/refusal matrix execution
- [ ] Per-tool limit table finalized from measurements
- [ ] Operator + market-method-owner sign-off recorded
