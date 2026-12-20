# Hermes migration delivery plan

This is the implementation and sign-off plan for the
[target contract](HERMES_MIGRATION_CONTRACT.md), not a claim about what is
deployed. [Runtime Conformity](RUNTIME_CONFORMITY.md) describes the current
split. The [Stage 0–1 evidence record](HERMES_MIGRATION_BASELINE.md) separates
local acceptance results from open operator and production checks.

**First milestone:** `poller`, `calculation`, `analysis`, and the existing
Hermes `market_read` all keep working with the OOAgent package unavailable to
the data plane. Keep the old one-shot entry points in place while proving
this. The first PR is an extraction, not a Hermes feature release.

The target is **one analyst, not one process**. Workers continue to publish
without chat. Operators retain explicit maintenance and fit publication
commands. Hermes reads published facts through `market_read` and asks a
separate, read-only service for new calculations. It neither changes market
state nor has access to stored agent conclusions. Telegram `compute` remains
isolated derived arithmetic, not a scenario fallback.

## Stage 0 — Establish the evidence for go/no-go

| Record | Collect before the extraction PR lands |
|---|---|
| **Caller and command inventory** | List caller, owner, invocation, flags, JSON/exit behavior, side effects, cadence, replacement and proof. In-repo candidates include [`./nooa`](../nooa), `nooa-market` in [`pyproject.toml`](../pyproject.toml#L24-L25), and [`docker compose run --rm ooagent`](../docker-compose.yml#L155-L197). [`deploy-vps.sh`](../scripts/deploy-vps.sh#L39-L59) checks the worker planes on hard-coded ports; it is not an OOAgent caller or proof of freshness. Verify external cron, systemd, CI, scripts and runbooks with their owners. Stale README examples are not evidence of usage. Confirm who publishes fits and whether exact historical answers are still consumed. |
| **Live data-plane baseline** | Record release SHA/images, selected workers, governors/strict-PG settings, and **separately** REST poll scope and WS capture scope. Track age and advancement of `raw.latest`, `derivatives.latest`, and eligible substrate and analysis outputs, plus heartbeats, consumer-group lag, governance findings, probe p95 latency and shared-store load. Observe multiple derivative refreshes and the representative worker cadences, not just `/health`. Agree on acceptable age/lag/latency and load ceilings before comparing the candidate. |
| **Coverage baseline** | At representative event rates, measure oldest retrievable quote versus oldest **quality-proven contiguous** tape, missing transition predecessors, source lag/caps and usable closed windows per captured pair. Record fit cadence and eligible prior blocks. Raw REST retention, a Redis `MAXLEN` setting, and rows in Postgres are not evidence of exact WS history. |
| **Frozen parity fixtures** | Save scope, effective request, fixed clock, tick, ordered events, quality spans, source cutoffs and fit inputs. Record expected math, counts, status and nulls, not model prose. Start with [scenario math](../tests/test_scenario.py), [frozen tape](../tests/test_cycle_frozen_tape.py), [causal forward replay](../tests/test_causal_forward_replay.py) and [runtime stability](../tests/test_runtime_stability.py). Include a success and stale, gap, thin-window and missing-prior cases. |
| **Rollback inputs** | Identify the rollback owner and keep known-good image digests, Compose/profile and compatible credential bindings in the release record (no secret values in fixtures or logs). Use a separate rehearsal project with disposable or sanitized stores; leave production volumes alone. |

The operator and market-method owners sign off on the command dispositions,
baseline tolerances and parity matrix. Identify each change as **same math**,
**stricter eligibility/coverage** or **deliberate versioned method change**.
Do not use an old run's prose as a numeric oracle or count a blank dependency
inventory as “no callers.”

## Stage 1 — First PR: remove two dependencies, preserve behavior

| Commit | Change | What must stay the same |
|---|---|---|
| **1. Neutral adapter validators** | Move the implementation from [`nooa_harness/contracts.py`](../market_service/nooa_harness/contracts.py) to [`calculations/adapter_contracts.py`](../market_service/calculations/adapter_contracts.py). Point [`composition.py`](../market_service/calculations/composition.py) at it. Keep a legacy re-export; one implementation and one `ContractViolation` type. Both governor manifests load `composition.SUBSTRATE_GRAPH` via [`governance/manifest.py`](../market_service/governance/manifest.py#L111-L157). | Conversion rules, errors, section bindings, manifest contents and worker payload shapes. Don't move or redesign the manifests as part of this fix. |
| **2. Neutral derivative fetcher** | Move `fetch_derivative_evidence` and its local helpers from [`pipeline_interpretation.py`](../market_service/nooa_harness/pipeline_interpretation.py) to [`clients/binance_derivatives.py`](../market_service/clients/binance_derivatives.py). Leave the cache contract in `runtime/derivatives.py`; re-export the fetcher from the old module while needed. Point [`_warm_one_symbol`](../market_service/poller.py#L549-L571) and [its mock points](../tests/test_poller_derivative_warm.py) at the neutral path. | Endpoint arguments, optional cross-asset inputs, per-endpoint failure/null behavior, derivative payloads and refresh cadence. `_warm_one_symbol` logs and swallows failures, so a healthy raw poller does **not** prove derivatives work. |

**PR checklist:**

1. Compare manifests, derivative payloads and worker contracts on the same
   inputs. Run the governor, derivative warm-up, probe and control tests in
   the existing Python 3.12 test environment:

   ```sh
   python -m pytest -q tests/test_plane_governance.py tests/test_poller_derivative_warm.py \
     tests/test_probe_surface.py tests/test_calc_control_plane.py
   ```

2. In a separate smoke process/image, make `market_service.nooa_harness`
   unimportable. Boot `poller`, `calculation` and `analysis` with both governors
   on and without provider credentials. An idle `ooagent` container is not
   enough: the shared image still copies the old package. Start with a smoke
   outside pytest, since the [global conftest](../tests/conftest.py#L11-L19)
   imports the engine at collection time; scope that fixture in Stage 2.
   The [Stage 1 regression guard](../tests/test_stage1_data_plane.py) also
   checks governor construction and derivative publication in a fresh process.
3. Over repeat refreshes, verify advancing derivative timestamps, eligible
   worker outputs and heartbeats within baseline tolerances, and a successful
   existing probe read. Compare cadence, payload shape and consumer groups;
   raw ingest liveness or an HTTP 200 alone isn't a pass.
4. Verify the existing OOAgent entry points still load on the normal image.
   No new endpoints, ACL or storage changes, provider migration, command
   removal or empirical-method changes in this PR. Rollback is the previous
   app image; no data rollback is required for the extraction.

## Stage 2 — Split operator work from read-only calculations

**2A · Operator handoff.** Reuse `probe_cli`, `health` and telemetry helpers;
split the eager [`nooa_cli_ext.py`](../market_service/commands/nooa_cli_ext.py)
mount rather than transplanting it. Run the replacements through
`docker compose exec -T <owner> python -m market_service.commands.<module>`.
Keep flags, JSON/nulls and exit behavior where the inventory identifies a
consumer; write a mapping for each retired verb.

| Keep with | Acceptance evidence |
|---|---|
| `poller` — scope and status | Operator sees REST scope and configured WS capture scope separately. REST `set`/`reset` does not move WS capture. No Hermes control tool. |
| `calculation` — worker invoke, bounded reads, telemetry | [Existing control client](../market_service/substrate_worker/control_client.py#L67-L103) reaches `calculation-control` at the configured `CALC_CONTROL_PORT` from `exec`; test a **non-default** port, with no duplicate worker/group. Read-only by default; rebuild and purge require explicit maintenance controls and are not part of cutover. |
| `calculation` or named maintenance job — fit publisher | [Existing publisher](../market_service/commands/nooa_cli_ext.py#L645-L797) writes durable evidence first, then `micro.evidence`. Rehearse a new fit, idempotent repeat, Redis projection recovery, exact `--evidence-id` lookup (no latest substitution), and the same published ID via `market_read`. Keep the publisher out of the scenario route. |
| Offline target build/score and optional archive viewer | Build against the fixed frame; score only with separate post-anchor tape and retain pending/gap/ambiguous outcomes. Exercise a valid legacy hypothesis export and document how inputs reach the offline command; host files aren't visible to `exec` unless provided. If an archive is needed, read exact stored records/answers, leave a stored null as null, and never call a model or expose archives through Hermes. |

Pass criterion: retained commands work without NOOA or a provider key, using
only the store/control access their operator role already requires. Move the
engine-only test reset out of global collection and prove neutral suites
collect without the old package while legacy tests still run normally.

**2B · Frozen calculation core (can proceed alongside 2A).** Build and test
one operation on fixtures before introducing HTTP or model registration:

1. Use a market-service-owned registry for the v1 typed request, result and
   reason variants. Normalize and validate before any read. Agree on concrete
   examples for malformed/unknown fields (HTTP 4xx), understood but disallowed
   work (`refused`), admissible but missing usable coverage (`insufficient`),
   and operational failure (`error`). An unsupported enum and a supported
   horizon with inadequate tape must not collapse into the same outcome.
2. Freeze one `(symbol, venue)` scope, read time, exchange-time anchor,
   source cutoffs, coverage and tick. Bound reads; merge tape stably with
   durable-first deduplication and never imply the stores are atomic together.
   Preserve the [interval time grid](../market_service/microstructure/fitting_common.py#L118-L146)
   so rolling windows cannot join across missing buckets. Use only eligible
   closed intervals for scoring. Keep the historical/fixture path separate
   from live admission; never substitute the REST mark for a tape anchor.
3. Start with `ofi_exceedance` on one captured pair at `15m` / `10s` and a
   **separate** fit window and distribution lookback. The existing
   [evaluator](../market_service/microstructure/fitting_composer.py#L199-L224)
   needs 30 usable rolling windows: even under perfect continuity that is
   at least **19m 50s of closed eligible intervals**, plus boundary coverage
   and a usable fit. Test success, real zero versus null, a `1h` request with
   thin tape (`insufficient_windows`), and stale/gap refusal without a numeric
   result. Never relabel empirical flow exceedance as a touch probability.
4. Route B uses quality-eligible, non-overlapping prior fits available by
   `inserted_at` in `microstructure_evidence`, not earlier runs. The existing
   [latest/list accessors](../market_service/runtime/postgres_store.py#L256-L308)
   are not as-of eligibility queries. Add a bounded named read and tests for
   late inserts, ineligible and duplicate blocks. Unproven legacy fits do
   not qualify. Start tracking warm-up early: today's depth-scaling method
   needs at least three usable blocks and two distinct positive depths.
   Until enough prior fits are published or rebuilt from proven tape, report
   Route B unavailable without discarding a valid primary result.

**2C · Continuity gate.** The [capture transition ledger](../market_service/microstructure/capture.py#L513-L555)
is bounded and its append is best-effort. A latest `running` status or
gap-free durable timestamps do not prove a historical interval was exact.
If the predecessor or continuity cannot be established, keep that coverage
unknown and open a separate ingest ticket for durable or otherwise verifiable
continuity evidence and retention. Don't gate offline development on this,
but gate *live support* on it. A `4h` midpoint call needing four disjoint
completed paths requires at least 16 hours of eligible past tape plus
boundary coverage; the legacy six-hour replay cap cannot support that call.

## Stages 3–5 — Pilot, cut over, then retire

### Stage 3 — Prove the new tool path

1. **Prerequisites before enabling the pilot.** Land Redis authentication
   and scoped grants separately from adding the reader network. The [current
   ACL](../docker-redis/redis-entrypoint.sh#L43-L71) covers the app prefix and
   leaves the default user untouched. Rehearse authenticated writers,
   healthchecks, probe, local retention, migration clients and rollback.
   Run `market-scenarios` only on `toolplane` and an internal store-reader
   network with Redis/Postgres; bind HTTP only on `toolplane`, no published
   port. Grant operation-scoped reader access with [Postgres privilege
   checks](../db/reader_role.sql#L26-L53); no writer env, model secret, egress,
   worker control or shared writable volume. In deployed staging tests, deny
   unauthenticated access, writes and reads of all closed data. Prove the
   typed path neither publishes nor consumes worker groups. Give Hermes only
   the scenario URL, not store credentials or network membership; leave the
   probe and `calculation-control` split intact.
2. **Ship one disabled-by-default vertical slice.** Add the separate
   `POST /v1/market/calculate` route and register only the first operation.
   Turn on the service and model registration independently for staging;
   `market_read` must not depend on either switch. Prove `market_scenario`
   from actual CLI and authorized Telegram on the same pinned Hermes
   image/provider and generated schema. Check actual handler calls, not a
   model's claimed tool list. Validate response identity,
   request echo and status, and verify the model receives a complete typed
   payload within the [profile's output limits](../hermes/profile/config.yaml.tmpl#L46-L49).
   Update doctrine when enabling the tool: cite the snapshot, mark results
   expired at delivery as historical, ask on ambiguous intent, and never fall
   back to `compute`.
   Pin the base by digest instead of the current Compose `:latest` default.
   Introduce a Hermes-owned credential (currently bound to `NOOA_API_KEY`)
   with a temporary fallback; update the [shell check](../scripts/hermes_shell_check.sh#L31-L89)
   to verify the exact artifact and make `--no-model` genuinely model-free.
   Verify flag-off with the **existing profile volume** as well as a fresh
   one; the [renderer](../hermes/render.py#L135-L150) overlays plugin files.
   Absence from both tool catalogs is part of rollback proof. Recheck the
   same-turn read gate for Telegram `compute` and run the
   [Linux sandbox tests](../tests/test_compute_sandbox.py) in the built image.
3. **Close the release matrix.** For each contract operation/disposition,
   record owner, surface, method/policy versions, captured scope and supported
   horizon, success or qualified-null fixture, and measured budgets. Enforce
   the 8 KiB request / 16 KiB response ceilings plus row, query, concurrency,
   queue and time limits. Verify deadline cancellation, and show that a
   saturated queue or a stopped gateway leaves worker freshness, store load
   and probe latency within baseline. A terminal probability needs calibration
   for the exact comparison, displacement, horizon, label version and
   fit/population/split; bridged probabilities stay null. A midpoint target
   remains exploratory and can `abstain`. The OFI pilot is not acceptance of
   the full contract. Any reduced release scope must be explicit and approved
   rather than silently dropping a capability or promising a long horizon.

### Stage 4 — Rehearse and cut over with OOAgent disabled

In a representative Compose project, prove derived worker outputs advance
without analyst traffic, retained operator commands work, typed success and
refusal are honest, and closed data stays closed. Exercise route outage,
off switches and image/config rollback **on the same volumes**, including
the pinned legacy service with the **new** store authentication; don't undo
isolation to make rollback work. If typed results, freshness, maintenance
or isolation regress at cutover, disable the new registration and ingress
first, keep `market_read` and the data plane available, and roll back the
affected image/config as needed. Legacy one-shot reactivation, if needed
during the release window, is operator-only.

### Stage 5 — Remove only after acceptance

Delete the old service, wrappers, package and engine-only tests. Remove
unused dependencies and KB from the build, and declare dependencies that
surviving commands or tests previously received via NOOA. Rehearse a clean
build and boot without the old package or SDK. Remove the credential fallback
after CLI, Telegram and shell checks pass with only the new binding. Update
current runtime docs and the runbook. Retain historical records, telemetry
and rollback artifacts through the agreed window. No legacy table, key or
volume cleanup in this migration.

## Decisions to make now

| Decision | Recommended starting position |
|---|---|
| First deliverable | Approve Stage 0 and the Stage 1 extraction. No tool release or runtime deletion until its governed smoke passes. |
| Fit publisher and command compatibility | Name an operator owner and confirm real consumers, including any archived-answer automation. Keep the exact evidence lookup; retain a read-only archive viewer only if needed. |
| Pilot scope and release budgets | Choose one measured WS-captured pair and the `15m` OFI success case. Approve freshness, continuity, resource and expiry gates before enabling; keep unsupported/insufficient cases visible and distinct. |
| Cutover authority and scope | Assign the operator who can disable/roll back and the market-method owner who approves version changes and withheld results. A successful demo does not authorize retiring the old runtime. |
