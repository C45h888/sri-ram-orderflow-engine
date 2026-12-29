# Hermes Phase 3-4 — consolidated staging qualification record

Release: `hermes-stage34-20261224162049` · recorded 2026-12-24 UTC · candidate git `570c2b500f18d9ec4ff7b606491634a6bc7cccb0` (working tree dirty; uncommitted).
This is a **staging qualification record only**. It does not authorize production deployment, Stage 4 cutover or Stage 5 OOAgent retirement.

## Work-package status

| Package | Status | Evidence |
|---|---|---|
| **34-0 Scope and ownership** | Closed with user-directed sign-off | `matrix/scope.json`, `matrix/SCOPE.md` |
| **34-1 Release matrix and fixtures** | Fixtures captured on prior disposable candidate and code-validated; model-path live `ok` credential still open | `matrix/fixtures/manifest.json`, `matrix/fixtures/validation.json`, `matrix/code_validation.json`, `tests/test_stage34_fixtures.py` |
| **34-2 Load, latency and budgets** | Measurements captured on fresh current-tree staging candidate; residual findings recorded | `measurements/summary.json`, `measurements/limit_table.json`, sampler outputs |
| **34-3 Failure and refusal matrix** | Live + seeded cases executed; unit/integration invariants recorded | `measurements/failure_matrix_summary.json`, `measurements/seeded/`, logs |
| **34-4 Rollback and credential lifecycle** | Same-volume flag/config rollback, rotation fixture and retained OOAgent/operator auth binding recorded | `measurements/rollback/` |
| **34-5 Evidence and Stage 3 sign-off** | Consolidated record and user-directed role sign-off recorded; residual/open items documented | `release_record.json`, `approvals.json`, this README |

## 34-2 measurements (2026-12-24 staging candidate)

- Probe p50/p95/p99: baseline `6.13 / 26.43 / 61.22 ms` (120 samples); during 120s scenario load `6.07 / 45.14 / 377.70 ms` (400 samples); during scenario outage `3.97 / 71.76 / 292.44 ms` (120 samples).
- Scenario `ok` under 120s single-client load: 60 calls, 50 `ok`, 7 `refused` (`capture_status_invalid`), 3 `error` (`deadline_exceeded`); p50 `2211.2 ms`, p95 `4908.0 ms`, p99 `5806.7 ms`.
- **Post status-clock fix re-test** (60s single-client load, 40 calls): 40/40 HTTP 200 `ok`, no `capture_status_invalid`, no `deadline_exceeded`; p50 `1905.0 ms`, p95 `2998.7 ms`, p99 `4292.4 ms`; concurrent probe p95 `45.19 ms`.
- Qualified refusal latency: 60 calls, all 200/`refused` `unsupported_horizon`; p50 `0.73 ms`, p95 `3.07 ms`.
- Wall live accept: 20/20 HTTP 200 `ok` on real density book data; p50 `0.658 ms`, p95 `0.877 ms`; legacy `/wall` returned `ok` with matching result keys.
- Saturation burst (8 concurrent × 5; 40 calls): 1 `ok`, 4 `refused` `capture_status_invalid`, 35 `deadline_exceeded` (503, fail-closed); service `/health` remained 200 afterwards.
- Live deadline cancellation (server `SCENARIO_REQUEST_DEADLINE_S=0.0001` staging override): HTTP 503 `error/deadline_exceeded`, `result: null`; service log recorded `scenario request cancelled operation=ofi_exceedance phase=acquisition reason=deadline_exceeded`; service restored afterwards.
- Freshness: 28 readable latest namespaces sampled over 8 cycles baseline and 12 cycles under load; capture watermark sampled over 20 cycles (`committed_exchange_ts_ms`, `last_quote_seq` advanced). Store load sampled over 13 baseline and 11 under-load samples; container CPU/memory sampled during load.

## 34-3 failure/refusal matrix

- Transport/validation/identity/size: **9/9** passed.
- Wall request boundary: **4/4** passed.
- Domain refusals + closed namespaces: wrong window/interval/pair/venue/horizon refused; unknown operation 400; `canonical_output`, `runs`, `inference.latest` refused; `agent_memory` not declared.
- Seeded continuity/status cases: empty segment (`capture_segment_missing`), frame gap, quote gap, predecessor missing, non-exact quote quality, thin tape (`insufficient_windows`), stale status, not-running, missing status, Redis outage (`source_unavailable`) all produced stable typed dispositions.
- Response integrity (truncated/oversized/identity mismatch/no compute fallback): 11 tests passed.
- Compute receipt isolation: 21 tests + 29 subtests passed.
- Capped-source/row-budget/continuity cap unit tests: 37 tests + 24 subtests passed.
- Refusal latency: 150 calls wrong-pair, p50 0.4ms / p95 0.7ms / max 23.4ms.

## 34-4 rollback / credential lifecycle

- Same-volume Hermes flag rollback: `MARKET_SCENARIO_ENABLED=false` → only `market_read` registered; restored `true` → `market_read` + `market_scenario`; same profile volume preserved (marker survived), container recreated.
- Credential rotation/recreate fixture: passed (new credentials authenticate, old secret rejected, AOF publication and worker group survive on same volume).
- Retained OOAgent/operator binding: `market scope`, live `market read` snapshot (authenticated Redis), and PostgreSQL read via OOAgent environment all succeeded on the authenticated staging stack.
- Candidate and rollback image/volume metadata recorded in `measurements/rollback/images_and_volumes.json`.

## Open/residual items

1. Actual model-path CLI + authorized Telegram live `ok` proof still needs a staging-only model credential and separate staging Telegram token/allowed operator ID; no production `.env` credential was used.
2. The live Redis status timestamp vs Postgres read-cutoff race caused `capture_status_invalid` in 7/60 loaded scenario calls and 4/40 saturation calls. It was fixed in `scenario_inputs.py` (tolerate status slightly ahead of the read cutoff within `capture-continuity-v2` 5s clock-skew bounds; far-future statuses still refuse; age clamped to 0) and retested: 40/40 post-fix loaded calls returned `ok` with no status-invalid/deadline errors.
3. Under 120s single-client load, 3/60 scenario calls hit the 5s server deadline; 8-way saturation failed closed with 35/40 `deadline_exceeded`. The measured limit table documents this; no blanket concurrency/queue cap was added.
4. Probe p95 under outage/load showed host-scheduling variance (26.4ms baseline → 45.1ms load → 71.8ms outage); review against the Stage 0 baseline before production.
5. Working tree remains uncommitted/dirty; a clean commit/freeze is required before a formal production follow-up.
6. Production external Redis caller/VPS confirmation and target-DB `PUBLIC`/`pg_hba.conf` checks remain separate operator gates.

## Final validation

- Full test suite: **2225 passed, 3 skipped, 345 subtests passed**.
- Schema drift guard: passed.
- Post status-clock fix load: 40/40 `ok`, p95 2998.7ms.

## Artifact map

- `images.json`, `preflight.json` — fresh current-tree candidate provenance.
- `matrix/` — validated 34-0/34-1 bundle from `docs/artifacts/hermes-stage34-20261224134310/`.
- `measurements/` — all 34-2/34-3/34-4 JSON/log evidence, `summary.json`, `limit_table.json`, `manifest.sha256`.
- `measurements/rollback/` — flag rollback, rotation fixture, OOAgent binding, image/volume record.
- `release_record.json`, `approvals.json` — consolidated record and user-directed sign-offs.
