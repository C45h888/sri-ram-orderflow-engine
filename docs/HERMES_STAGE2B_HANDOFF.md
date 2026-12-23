# Stage 2B handoff — offline calculation workflow

> **Gate 0 status update:** the isolated Stage 2B qualification and Stage 2C
> fail/recover/pilot evidence are recorded in
> [HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md). Live
> admission, HTTP and Hermes registration remain closed for Stage 3. The
> original handoff body below is preserved as historical context.

**State at handoff:** The full Stage 2B deterministic offline calculation
workflow is implemented in source and has passed focused verification. It is
not deployed or rigorously Docker-qualified. No commit, service rebuild,
deployment, live store access, schema change, HTTP route, Hermes registration,
model call, or live admission was performed.

## Repository state

- Workspace: `/Users/kamii/harness-crypto-analysis`
- Branch: `main`, ahead of `origin/main` by 4 commits.
- `HEAD` remains `89c8537`; no commits were made for this work.
- The working tree is intentionally dirty with pre-existing Stage 2A/2C work
  and the Stage 2B changes. Preserve all uncommitted changes, including the
  prior modified `market_service/__pycache__/__init__.cpython-312.pyc`.
- The running calculation container/image `5538f4a5375e` predates Stage 2B,
  still contains `ticks-v1`, and does not contain the candidate calculation
  package. It was used only as a disposable test runner.

## What was completed

### 21-operation registry

All contracted offline operations are implemented and registered:

- `ofi_exceedance`, `ofi_intervals`, `average_depth`, `observations`
- `fit_evidence`, `price_impact_fit`, `depth_scaling_fit`,
  `impact_diagnostic`
- `forward_features`, `forward_pairs`, `forward_fit`,
  `forward_distribution`, `forward_forecast`, `terminal_threshold`
- `midpoint_target`
- `absorption_events`, `wall_events`, `flow_response_comparison`
- `hypothesis_test`, `skill_decay`, `discipline_audit`

### Core implementation

The package is under `market_service/market_calculation/`:

- `contracts.py` — strict typed request variants, closed fields, schema and
  version checks, decimal/token/price validation, 8 KiB request ceiling.
- `operation.py` — immutable operation dispatch and shared run context.
- `registry.py` — closed 21-operation inventory, common offline/scope/row/
  anchor/exclusion gates, 16 KiB response ceiling and sanitized errors.
- `results.py` — closed top-level success shapes for every operation.
- `frame.py` — bounded canonical best-quote tape, durable-first source merge,
  cutoff and tick checks, transition ordering and quality exclusions, stable
  snapshot identity.
- `inputs.py` — bare frozen frame or enriched frame plus optional fit-history
  bundle with snapshot digest verification.
- `fit_history.py` — bounded typed ledger rows/receipts, exact lookup,
  as-of `inserted_at` filtering, quality proofs, eligibility and overlap
  checks.
- `evidence_replay.py` — `prove_fit_by_replay` re-estimates an entire prior
  fit block and verifies exact typed fit reproduction.
- `impact.py` and `ofi_exceedance.py` — interval/depth diagnostics, exact
  Route A/B fits, signed impact, rolling OFI exceedance with separate fit and
  distribution windows, and bounded counts.
- `forward_population.py` and `forward.py` — causal native endpoint labels
  with delay limits, native OLS/purged OOS, route comparisons, gated terminal
  probabilities, and long-horizon bridge labeling.
- `midpoint.py` — frozen exploratory midpoint target with barriers, expiry,
  abstention and no calibrated probability.
- `events.py` — coverage-qualified BBO absorption, displayed best-bid walls
  and native flow-response comparison.
- `audit.py` — descriptive hypothesis means, native skill-decay evidence and
  evidence-based discipline audit without invented authorizations.

### Offline operator commands

```sh
python -m market_service.commands.calculate \
  --request request.json --frame frozen.json

python -m market_service.commands.target score \
  --hypotheses result.json --tape later-tape.json
```

`calculate` validates the request before loading the saved input, writes typed
JSON to stdout, and uses these exit classes:

- `0` — domain `ok`, `insufficient` or `refused` (always check `status`).
- `2` — request validation or CLI usage error.
- `1` — operational input/envelope error.

The midpoint scorer preserves the frozen question, checks the exact canonical
`reference_quote` binding for new envelopes, and supports valid legacy exports.

### Supporting integration changes

- `market_service/runtime/postgres_store.py` adds code-only bounded named
  reads `read_prior_microstructure_fits` and `read_microstructure_fit_as_of`,
  using precise `inserted_at` cutoffs. No production caller, grant or schema
  change was made.
- `market_service/microstructure/tick.py` defines `ticks-v2`: ETHUSDT and
  SOLUSDT USD-M are `0.01`; BTCUSDT USD-M remains `0.10`; source/time metadata
  is recorded.
- `market_service/microstructure/flow_comparison.py` supports a pinned tick
  and validates degraded spans for legacy callers.
- `market_service/microstructure/target_replay.py` performs strict canonical
  bound-quote validation while retaining legacy export behavior.

### Documentation

- [Stage 2B runtime map and 21-operation acceptance matrix](HERMES_STAGE2B_RUNTIME_MAP.md)
- [Stage 2 operator runbook](HERMES_MIGRATION_STAGE2.md)
- [Migration plan](HERMES_MIGRATION_PLAN.md)
- [Migration contract](HERMES_MIGRATION_CONTRACT.md)
- [README](../README.md)

## Review fixes completed

The final integration review identified and these were fixed:

- Midpoint settlement requires the exact canonical `BestQuoteState` shape and
  values for `reference_quote`; malformed or hand-edited quote shapes reject.
- Unreadable, malformed, oversized or hash-mismatched saved inputs return
  operational errors with exit code `1`, distinct from domain refusals.
- Legacy flow-response comparison rejects malformed degraded spans as
  `not_tested` rather than silently truncating or failing opaquely.
- Route B diagnostics expose prior fitted depth bounds, current-depth support
  status and explicit extrapolation labeling.
- Route C reliability uses the outcome-blind disjoint holdout subset, reports
  its size and labels the population as shared with model validation and
  threshold scoring.
- Optional composite impact components propagate genuine arithmetic or
  operational faults instead of reporting them as benign unavailable
  components.
- Bridged long-horizon outputs name the 60-second source horizon and
  carried-drift semantics at top level.
- Result-shape enforcement, bounded exclusion-reason detail (first 8 sorted
  reasons plus totals), and transition-predecessor ordering validation were
  added.

## Verification already completed

- **209 targeted tests passed** in a disposable cached calculation container
  with `--network none --read-only`, covering all six Stage 2B test modules,
  offline target replication, fit-evidence tests, and the nearest legacy
  microstructure, fitting, forward-replay, split-provenance, scenario and
  task-evidence regressions.
- **371 Python files compiled** successfully without writing bytecode.
- `git diff --check` passed.
- Local Markdown links in README and docs passed validation.
- SQL tests use a stub pool, not a live Postgres database.
- No full repository/Compose suite is claimed.

Relevant focused tests:

```text
tests/test_stage2b_workflow.py
tests/test_stage2b_ofi_exceedance.py
tests/test_stage2b_impact.py
tests/test_stage2b_forward.py
tests/test_stage2b_events.py
tests/test_stage2b_audit.py
tests/test_stage2_offline_target.py
```

## Where the previous model stopped

The previous model had completed the full 21-operation implementation and main
documentation updates, then stopped during final integration review. Two
independent reviews had surfaced edge cases; those were not fully addressed,
the final aggregate regression run was not complete, and the persisted
implementation goal remained open. Those review fixes, final documentation and
the 209-test regression run were completed in the handoff session, and the
implementation goal was marked complete.

## Open gates and boundaries

1. **Stage 2B rigorous Docker qualification is pending.** The candidate source
   still needs a freshly built, pinned image and isolated Docker testing.
2. **Live admission remains closed.** Retained or gap-free tape does not prove
   historical continuity.
3. **No HTTP calculation service or Hermes registration exists** for Stage 2B.
4. **Stage 2C live continuity/retention is not signed off.** The read-only
   `capture_coverage` report exists, but current evidence cannot prove exact
   historical intervals.
5. **No production Postgres reader grants, Redis authentication changes,
   service-network changes, deployment or cutover occurred.**
6. **Stage 3 remains separate:** production tape acquisition, HTTP/auth,
   store grants, deployed concurrency/deadlines, Hermes registration and
   rollout.

## Recommended next sequence

### A. Immediate next phase: Stage 2B rigorous Docker qualification

1. Build a fresh pinned candidate from the current source; do not qualify only
   the old cached image.
2. Run the full relevant regression suite in isolated disposable containers.
3. Repeat fixture outputs byte-for-byte across fresh runs.
4. Test named Postgres fit reads against isolated seeded Postgres:
   `inserted_at` cutoffs, late inserts, capped reads, incompatible
   tick/method/extent, duplicates, overlaps and unproved legacy rows.
5. Exercise maximum bounds: `4h` horizons, 50,000-row tapes, eight terminal
   thresholds, 2,048-row absorption limits, detail limits and latency.
6. Prove offline commands cannot reach stores, live services, workers, models
   or NOOA.
7. Treat fixture passes as qualification evidence only, not production
   readiness.

### B. Next integration gate: Stage 2C continuity and retention

Stage 2C is the next integration gate before live use, but distinguish existing
code from sign-off:

- The read-only `capture_coverage` operator report and fail-closed decision
  already exist in source.
- The live gate is intentionally closed: current retained quotes and latest
  `running` status cannot prove an exact historical interval.
- Outstanding Stage 2C work is the ingest/retention follow-up:
  - Persist verifiable segment/epoch boundaries, including bootstrap, restart,
    gap and unconfirmed persistence.
  - Persist a stable ordered source reference and committed coverage watermark
    for the replay-relevant quote path.
  - Detect missing raw or quote persistence rather than imposing consecutive
    update IDs on best-quote transitions.
  - Retain a predecessor plus quality evidence for supported lookbacks at
    measured peak event rates.
  - Bound reader/clock skew and retention lag; failed or recovering states must
    yield unknown or known degradation, never apparent exactness.
  - Rehearse fail/recover on disposable stores and measure a real pilot pair
    before advertising live operations.

Concrete coverage requirements:

- `15m` / `10s` OFI needs at least 119 eligible closed buckets plus boundary
  coverage and a usable fit.
- A `4h` midpoint call needing four disjoint completed paths needs at least 16
  hours of eligible history plus boundary context.

Do not consider Stage 2C live admission until this continuity/retention work
and isolated evidence are complete.

### C. Stage 3: add the isolated read-only tool path

- **Phase 3-1 (source implemented and isolated-qualified):** Redis
  authentication with named writer/probe/maintenance/scenario identities,
  scoped Postgres scenario views, and the opt-in internal store-reader
  network. See [HERMES_STAGE3_1_STORE_ACCESS.md](HERMES_STAGE3_1_STORE_ACCESS.md).
- **Phase 3-2 (source implemented and isolated-qualified):**
  `POST /v1/market/calculate` with the approved OFI pilot only, the live
  read-only input adapter, disabled-by-default service/model switches,
  schema drift check, response identity/expiry validation, `market_scenario`
  for CLI/Telegram, and the optional calculation-service wall route. See
  [HERMES_STAGE3_2_CALCULATOR.md](HERMES_STAGE3_2_CALCULATOR.md).
- **Remaining for the next agent:** build/qualify fresh pinned images on a
  disposable staging project, verify real pinned Hermes CLI and authorized
  Telegram calls with both switches on and off (including an existing profile
  volume), measure freshness/load/probe latency and wall-route limits, then
  run Stage 4 staging rehearsal/cutover and Stage 5 retirement only after
  operator approval. Do not add a compute fallback, worker mutation, write
  path, or production deployment by implication.
- The remaining Stage 3 work is now split into **Phase 3-3** (pinned staging
  deployment and real Hermes CLI/Telegram/tool proof) and **Phase 3-4**
  (release matrix, load/failure proof, rollback artifacts and Stage 3
  sign-off); see `HERMES_STAGE3_2_CALCULATOR.md` for the exact checklist.
- Stage 4 is staging, rehearsal, cutover and rollback; Stage 5 removes the old
  runtime and analyst mount.

## Suggested prompt for the next agent

> Continue the Phase 3-2 handoff in `/Users/kamii/harness-crypto-analysis`
> from the committed `main` worktree. First read
> `docs/HERMES_STAGE3_2_CALCULATOR.md`, `docs/HERMES_STAGE3_1_STORE_ACCESS.md`,
> and `docs/HERMES_MIGRATION_PLAN.md`. Preserve the production stack and its
> volumes: use a disposable explicit-env Compose project, synthetic secrets,
> cached/pinned candidate images and the isolated fixtures. Qualify fresh
> pinned images, verify the real pinned Hermes CLI and authorized Telegram
> calls with independent service/model switches and existing-profile-volume
> rollback, measure freshness/store-load/probe latency and wall-route limits,
> then stage the approved Stage 4 rehearsal. Do not enable production, retire
> OOAgent, broaden the OFI pilot, add a blanket gate/hard cap, or move
> arbitrary Python `compute` into a store-connected service. Report exact
> commands, image IDs, evidence and any failures; do not commit unrelated
> concurrent work.
