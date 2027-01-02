# Hermes Phase 3-4 — release matrix, load proof and Stage 3 sign-off

**Status:** OPEN / release qualification in progress. Phase 3-3 completed
on disposable staging on 2026-12-23; see the
[Phase 3-3 runbook and evidence](HERMES_STAGE3_3_STAGING.md) and
`docs/artifacts/hermes-stage33-20261223164227/`. Phase 3-4 closes the remaining
Stage 3 evidence package for the single approved `ofi_exceedance` pilot.
It does not authorize production deployment, Stage 4 cutover, Stage 5
OOAgent retirement, additional scenario operations/horizons or
`market_diagnostics`.

**34-0 / 34-1 record (2026-12-24):** technical scope frozen with
user-authorized role sign-off recorded; fixture matrix captured on
disposable staging and code-validated in
`docs/artifacts/hermes-stage34-20261224134310/` (`SCOPE.md`, `scope.json`,
`fixtures/manifest.json`, `fixtures/validation.json`,
`code_validation.json`). An actual model-path (CLI + authorized Telegram)
live `ok` proof with a staging-only credential remains open; 34-2
measurements and failure/rollback evidence were captured on a fresh
current-tree staging candidate in `docs/artifacts/hermes-stage34-20261224162049/`
(`README.md`, `release_record.json`, `measurements/summary.json`,
`measurements/failure_matrix_summary.json`, `measurements/rollback/`).
Residual findings are recorded there; the live `capture_status_invalid`
status-clock race under concurrent load was subsequently fixed and retested
(40/40 post-fix loaded calls returned `ok`). The model-path credential gate
remains open.

## Inputs and ownership

| Input | Required decision/evidence |
|---|---|
| **Release owner** | Named operator who can stop the typed route, roll back images/config and preserve the data plane; approval window recorded. |
| **Market-method owner** | Named approver for the approved pilot, method/policy versions, fixture dispositions and withheld/null outcomes. |
| **Candidate release** | Git SHA, exact image IDs/digests and Hermes base digest; fresh disposable staging project created from the current tree. |
| **Approved pilot** | `ofi_exceedance`, `SOLUSDT/futures`, `15m` horizon, `10s` interval, `20m` fit and distribution windows. |
| **Captured tape** | A quality-proven window with the predecessor/boundary coverage and usable fit needed to exercise a live `ok` result; retain refusal fixtures as first-class evidence. |
| **Credentials** | Staging-only model credential and, when Telegram proof is included, an explicitly separate staging bot token and allowed operator ID. Never store secret values in release artifacts. |

## Work packages

| Package | Objective | Dependencies | Exit evidence | Status |
|---|---|---|---|---|
| **34-0 Scope and ownership** | Freeze the approved pilot matrix and record disabled operations/horizons | Release owner and method owner named | Signed scope table and explicit not-enabled list | **Closed (user-authorized sign-off recorded)** |
| **34-1 Release matrix and fixtures** | Prove one accepted `ok` case and the qualified-null/refusal cases for the pilot | 34-0; captured tape; staging project from 3-3 tooling | Versioned request/result fixtures, snapshots, method/policy versions and dispositions | **Fixtures captured and code-validated; model-path live OK credential open** |
| **34-2 Load, latency and budgets** | Measure representative latency, resource use, store load, probe p95, worker health and wall limits; verify cancellation/overload | 34-1 staging stack and baseline | Measurements, chosen per-tool/configurable bounds and overload/deadline results | **Measurements captured on fresh staging candidate; residual findings recorded** |
| **34-3 Failure and refusal matrix** | Exercise every listed failure/refusal path and verify isolation invariants | 34-1 staging stack | Stable typed reason codes, no-fallback/no-write/no-closed-data/no-secret evidence | **Live + seeded matrix executed; evidence recorded** |
| **34-4 Rollback and credential lifecycle** | Prove same-volume rollback, secret rotation/recreate and compatible retained OOAgent/operator binding | Candidate and rollback images; staging store volumes | Image/config rollback record, rotation evidence and auth-compatible legacy binding | **Same-volume rollback, rotation fixture and legacy/operator binding recorded** |
| **34-5 Evidence and Stage 3 sign-off** | Consolidate evidence and obtain operator plus market-method-owner sign-off; hand off Stage 4 rehearsal | 34-1 through 34-4 | Frozen release record and Stage 4 handoff package | **Consolidated staging record + user-directed sign-off recorded; production/Stage 4/5 not authorized** |

## 34-1 — Release matrix

Freeze the following approved scope and versions from the actual response
(do not copy prompt prose):

| Field | Approved value |
|---|---|
| Operation | `ofi_exceedance` |
| Scope | `SOLUSDT` / `futures` |
| Horizon | `15m` |
| Interval | `10s` |
| Fit window | `20m` |
| Distribution lookback | `20m` |
| Surfaces | Hermes CLI and authorized Telegram |
| Method version | Staged response used `ofi-exceedance-v2`. The [revised method](CALCULATION_ACCURACY.md) requires a fresh release qualification. |
| Policy version | Record from the response; include continuity policy evidence |
| Enabled operations | Only `ofi_exceedance`; all others and all other horizons explicitly disabled |

Required dispositions:

1. **Success:** a live captured frame proving continuity and the 20-minute
   fit/distribution window yields `status: ok` with a complete typed result.
   The `15m/10s` case needs at least 119 eligible closed 10s intervals plus
   boundary coverage and a usable fit. Verify request identity, snapshot,
   coverage, sources, expiry (`expires_at_ms`) and historical labeling.
2. **Qualified refusal/insufficient:** keep the typed refusal cases
   (`live_continuity_unproved`, `insufficient_windows`,
   `capture_status_stale`, `capture_not_running`, `unsupported_horizon`,
   `symbol_not_captured`, `unsupported_window`) as real fixtures, including
   the 2026-12-23 staging refusal (`capture_segment_missing`).
3. **No ambiguous substitution:** do not substitute a different horizon,
   pair, window or a `compute` result for any refused scenario.

## 34-2 — Measurements and budgets

Run a representative staging cadence and record:

- typed request latency (median and p95) for the pilot and wall route;
- CPU and memory for `market-scenarios`, Hermes and the compute sandbox;
- Redis/Postgres load and probe p95 latency;
- worker freshness, heartbeats and consumer-group lag;
- wall-route request/response bytes and existing configurable limits
  (`SCENARIO_WALL_MAX_REQUEST_BYTES`, `SCENARIO_WALL_MAX_RESPONSE_BYTES`,
  `HERMES_WALL_REQUEST_BYTES`, `HERMES_WALL_RESPONSE_BYTES`);
- deadline cancellation and saturated/outage behavior.

Document any operation-specific bounds selected from the measurements.
Do not add a blanket queue/concurrency cap. Confirm a busy or stopped
scenario gateway leaves worker freshness, store load and probe latency
within the agreed baseline.

## 34-3 — Failure and refusal matrix

Exercise on the staged stack and record the stable typed disposition:

- stale capture status and stale anchor;
- open capture gap and non-exact quality;
- missing or capped source;
- wrong pair, horizon or window;
- malformed or oversized request;
- tampered response;
- service timeout or outage;
- existing `market_read` regression.

For every case confirm:

- the reason code is stable and the request identity is preserved where a
  request was valid;
- no `compute` fallback occurs;
- no Redis/Postgres writes or worker-group mutation occur;
- closed data remains unreadable and no credential leaks into logs or
  Hermes output.

## 34-4 — Rollback and credential lifecycle

Record exact candidate and rollback image IDs, then prove:

1. route/flag rollback on the same store and Hermes profile volumes;
2. secret rotation and container recreate without resetting volumes;
3. an auth-compatible retained OOAgent/operator binding that still works
   with enforced Redis authentication;
4. no anonymous Redis, no reset store volumes and no evidence deletion.

The production-specific external Redis-caller inventory and site
`pg_hba.conf`/`PUBLIC` privilege checks from the
[Phase 3-1 runbook](HERMES_STAGE3_1_STORE_ACCESS.md) remain separate
operator gates if they have not already been completed for the target
deployment.

## 34-5 — Evidence and Stage 3 sign-off

Store the consolidated record under `docs/artifacts/hermes-stage34-<release>/`
with a sanitized summary, exact image IDs, matrix fixtures, measurements,
failure results, rollback evidence and the named approvals. Sign-off is
complete only when both the operator and market-method owner approve.

After sign-off, hand off the Stage 4 staging/cutover rehearsal with OOAgent
disabled. Phase 3-4 itself does not switch production traffic or retire the
legacy runtime.
