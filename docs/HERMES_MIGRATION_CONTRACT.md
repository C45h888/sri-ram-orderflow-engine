# Hermes Runtime Migration Contract

**Status:** Target contract for implementation. This document does not describe
features already deployed. [Runtime Conformity](RUNTIME_CONFORMITY.md) and the
[Hermes integration notes](HERMES_RUNTIME_INTEGRATION.md) describe the existing
split. Update the current-runtime docs at cutover; retain the older specs as
implementation history.

**Stage 5 executed (2027-01-02, repository side):** the old OO/NOOA runtime
was removed: `ooagent` service, `nooa_harness/`, `./nooa`, `nooa-market`, the
`nooa`/`nooa-cli` dependencies, the KB image copy and the NOOA credential
fallback are deleted; docs/runbook updated. Live cutover and rollback
acceptance remain operator-controlled.

**Phase 3-2 source status (not a deployment claim):** the isolated
`market-scenarios` read-only service, live OFI input adapter and
`market_scenario` Hermes client are implemented behind independent
disabled-by-default switches; `wall_analysis` can use the same service route.
See the [Phase 3-2 handoff](HERMES_STAGE3_2_CALCULATOR.md) and
[Phase 3-1 store-access runbook](HERMES_STAGE3_1_STORE_ACCESS.md). The
existing probe/`market_read` surface and the isolated `compute` sandbox are
not moved or broadened. Staging enablement, production rollout and OOAgent
retirement remain approval gates.

## 1. Decision

**Hermes becomes the only operator-facing analyst. Market code remains the
authority for calculation.** Move the useful deterministic capabilities out of
the OOAgent engine, not the engine into Hermes. A model asks for a named
operation; trusted code selects and freezes the inputs, applies the method,
and returns a versioned, typed result **directly to the Hermes tool call**. The
model explains the result. It does not fit statistical models, choose the
source of truth, fill in nulls, or promote a diagnostic to a probability.

Retire the `ooagent` service, the `nooa market` mount, and the hard-tracked
inference cycle. The older CodeAct specialist suite is already inactive; do not
revive it, port its prompts/FSM, or add a second agent for fallback. Keep
commands that change or inspect the running system as explicit **operator**
commands, normally run through `docker compose exec`. No order placement,
sizing, or management is in scope.

## 2. Production ownership: today and after cutover

At the contract's writing, Compose shipped a one-shot `ooagent` service and
`market inference run` entered the old inference runner; the engine
orchestrated tools and could write a `canonical_output` record with a Redis
`inference.*` projection. **Stage 5 (2027-01-02) deleted that runtime**
(`ooagent`, `nooa_harness/`, `./nooa`, `nooa-market`, the `nooa`/`nooa-cli`
dependencies and the NOOA credential fallback). It was not the trigger for the
continuous market pipeline. Hermes has a separate path: `market_read` calls
the bounded probe hosted by `calculation`. Telegram's `compute` executes
snippets in a separate service and is not a scenario calculator.

After cutover:

```text
Ingest ──► raw evidence ──► calculation workers ──► substrate projections
                                                        │
                                                        ▼
                               analysis projections ◄── analysis workers

Ingest ──► captured tape ──► operator fit/publish ──► fitted evidence

Published Redis/Postgres data ──► market_read ────────┐
Bounded market inputs ──► typed calculator ───────────┴──► Hermes ──► operator
```

| Owner | Responsibility | Must not do |
|---|---|---|
| Ingest (`poller`, including capture) | Exchange I/O, raw evidence and derivative refresh, tape and capture quality. | Depend on an analyst or take requests from Hermes. |
| Calculation and analysis workers | Own scheduled/data-driven outputs, governance, heartbeats, consumer groups and persisted projections. | Require a chat turn to publish, or be instantiated by a tool call. |
| Bounded read surface (`market_read`) | Read one declared namespace/series with existing view, manifest, full and describe rules. | Calculate, fire a worker, expose agent history, or widen store grants. |
| Typed calculation surface (new) | Run trusted, read-only deterministic code over one bounded snapshot; return data, provenance and limits. | Publish evidence, run a worker, call an LLM, execute model code, or run an inference cycle. |
| Hermes CLI and Telegram | Choose tools, clarify the question, explain/present market evidence; own conversational context. | Connect directly to stores, control workers, or treat chat memory, web, or old run prose as market evidence. |
| Operator commands | Inspect health/telemetry, make deliberate control changes, publish fitted evidence, score offline, and access archived runs if retained. | Be callable by the model or start an alternate analyst. |

The decision is **one analyst**, not one process. Store state, worker cadence,
worker governance and the existing read contract are unchanged. Turning off
the gateway must not stop ingest, fit publication by operators, or workers.

## 3. Separate the three tool surfaces

1. **`market_read`** remains the default for facts the system already
   publishes. Do not recalculate a published worker metric by default. The
   [probe declaration](../market_service/runtime/surface.py) continues to
   control readable namespaces; `/tool/ns.read` stays read-only and its schema
   does not expand to include calculations.
2. **`market_scenario` and `market_diagnostics`** are the v1 Hermes names on
   CLI and Telegram. The former accepts scenario operations; the latter
   accepts only the diagnostics in §7. Both are thin clients of a single
   proposed internal `POST /v1/market/calculate` route, with a closed
   discriminated schema. Hermes sends an operation and bounded arguments; the
   backend selects the data and returns the result in that call. No prior
   `market_read`, model-supplied tape, callback, or answer ledger is required.
3. **`compute`** stays Telegram-only, isolated, and limited to simple derived
   arithmetic on explicit inputs after a successful `market_read` in the same
   turn. Its receipt proves read ordering, not that the copied values are
   correct. Do not use it as a fallback for a refused typed calculation or an
   unavailable service. Label its results as derived, not published evidence.

**Deployment:** put the route in a small `market-scenarios` service built from
neutral `market_service` code. Keep the current probe unchanged. A dedicated
service keeps tape replay and fitting off the worker event loop and outside
the worker's writer environment. It is not another agent: no model,
scheduled inference, callbacks, or persistent answer store. Hermes receives
only a configured `MARKET_SCENARIO_URL` for this path, not store credentials,
operator secrets or a Docker socket.

- Put `market-scenarios` on `toolplane` and a dedicated internal data-reader
  network shared with Redis and Postgres only. Bind its HTTP listener on the
  toolplane interface, publish no port, and grant no default/control network
  membership or egress. Hermes never joins the data-reader network; `/invoke`
  remains on `calculation-control`. No shared writable volumes with workers.
- Pass explicit reader-only credentials, scoped to the required tape,
  evidence and status inputs. Do not inherit writer URLs or `.env` wholesale.
  Use named queries and operation-specific key allowlists, not generic Redis
  or SQL calls. Keep [the Postgres reader-role checks](../db/reader_role.sql#L26-L53)
  and check any new reader there too. Closed `inference.*`, `agent.*`,
  `canonical_output`, `agent_memory`, governance and telemetry stay closed.
- **Prerequisite to attaching Redis:** the previous `interpret` ACL allowed
  read commands over the app prefix and left the default user unchanged.
  A reader credential alone is not a boundary if unauthenticated
  or privileged default access still works on that interface. Require auth
  and narrowly scope allowed keys/commands before adding the data-reader
  attachment. Follow the [Phase 3-1 runbook](HERMES_STAGE3_1_STORE_ACCESS.md)
  to rehearse writer, healthcheck, local retention and migration clients
  with the resulting authentication config. Do not enable the typed
  route until unauthenticated access, reader writes and closed reads are
  denied in the deployed topology.
- Bound replay CPU, worker count and memory in the service and bound its
  database work too; a separate container does not isolate shared-store load.
  No arbitrary file paths, SQL, Redis keys, URLs or programs at either tool
  interface. No access to exchange/order APIs or worker controls.

## 4. Shared v1 request and result contract

**One schema owner.** Define versioned Python request/result types in the
market service, validate on the server, and generate the Hermes input schemas
from the operation registry. The operation tag selects both the request and
result variant. If the pinned provider cannot expose discriminated unions,
generate a named tool per operation from the same registry; do not weaken
server validation. Test shipped schema drift and response validation. Hermes
validates the returned version, operation, scope, and scenario arguments
against the outgoing call after normalization. A mismatch or malformed
result is an error, not a success parsed from prose. No generic `params`
maps or untyped success bodies.

**Requests.** Require `schema_version`, `operation`, `symbol` and `venue` on
the wire. The client sets the version rather than asking the model to pick one.
Require an explicit horizon for a horizon-bearing operation. Normalize with
[`runtime/scope.py`](../market_service/runtime/scope.py), reject wrong or
uncaptured scope on live requests (REST polling is not proof of captured
tape). Tape identity follows [WS capture settings](../market_service/ingest.py#L34-L39)
and matching capture status, not `poller.active`, which changes the REST set.
Resolve tick size from the [instrument registry](../market_service/microstructure/tick.py).
Do not take scope from model memory or substitute a different market. Reject
unknown keys, invalid enums, excessive counts, duplicate JSON keys,
NaN/infinity, and booleans in integer fields before reading or fitting. Quote prices
(including barriers) are finite positive decimal strings with bounded
magnitude and precision; signed inputs like tick displacement declare their
own domain. Equivalent decimals normalize to the same value. Use the repo's
[canonical horizons](../market_service/runtime/horizons.py) and explicit
window/interval defaults resolved by the server and echoed in the result, not
hidden in a prompt. An observation window, fit window, outcome horizon and
exceedance lookback are separate parameters. A hypothetical input (e.g. OFI
shock for an impact diagnostic) must be a named, typed, labeled input, never
passed off as observed.

| Result field | Required meaning |
|---|---|
| `schema_version`, `operation`, `method_version`, `policy_version` | Stable wire format, selected variant, versioned math and admission/coverage policy. An incompatible wire change gets a new schema version. |
| `request` | The effective normalized request, including resolved defaults. Do not silently revise targets, direction, horizon or venue. |
| `status`, `reason` | `ok`, `insufficient`, `refused`, or `error`. `reason` is `null` on `ok`; otherwise a stable code and code-specific diagnostic fields. Use `insufficient` for unusable coverage/fit, `refused` for invalid or disallowed work (including live quality gates), and `error` for operational/transport failures. Do not expose raw exceptions or credentials. |
| `snapshot`, `coverage`, `sources` | Snapshot ID, exchange-time anchor/update ID, fixed read time, requested window and actual coverage, dropped or degraded counts, cap flags, and bounded source references. References identify a namespace/series and stable evidence ID or event span (not a moving row offset by itself). Nulls/empty refs are explicit if acquisition never succeeded. |
| `result` | An operation-specific object on `ok`, otherwise `null`. `ok` does not mean validated, probable or actionable. Optional unavailable components inside an `ok` result carry their own status, reason and `null` values. |

Use integer UTC epoch milliseconds for clocks and integer counts; name units
for prices, flow, depth, ticks, rates and windows. Numeric values not naturally
integers have canonical decimal-string wire encodings; probabilities/proportions
are fractions in `[0,1]` or `null`. A measured zero remains zero. A withheld
estimate, failed gate, missing denominator or unavailable metric is not zero.
If a detail list is sampled or capped, report its total, returned count and
selection rule. Do not truncate a required numerical field or return a
half-serialized result. Reject over-budget work explicitly.

Malformed JSON, unknown operations or invalid fields use a separate typed
HTTP 4xx validation error (`{schema_version, error: {code, fields}}`), with
no fabricated operation payload. A valid request that cannot be evaluated
returns HTTP 200 with a domain `insufficient` or `refused` envelope. Return
the typed `error` envelope for operational failures after request validation,
with an appropriate HTTP error status. Hermes maps invalid responses and
transport failures to tool errors; it must not retry by changing the question.
Preserve reason codes such as
`unsupported_horizon`, `symbol_not_captured`, `quote_stale`, `capture_gap_open`,
`insufficient_windows`, `fit_unusable`, `source_unavailable`, `service_busy`
and `deadline_exceeded` in tests and operator diagnostics.

Example **illustrative fixture**, not a live quote or an implemented endpoint:

```json
{
  "schema_version": 1,
  "operation": "ofi_exceedance",
  "symbol": "SOLUSDT",
  "venue": "futures",
  "target_price": "150.40",
  "horizon": "1h",
  "interval_seconds": 10,
  "fit_window_minutes": 30,
  "distribution_lookback_minutes": 120
}
```

```json
{
  "schema_version": 1,
  "operation": "ofi_exceedance",
  "method_version": "ofi-exceedance-v2",
  "policy_version": "offline-fixture-v2",
  "request": {
    "schema_version": 1,
    "operation": "ofi_exceedance",
    "symbol": "SOLUSDT",
    "venue": "futures",
    "target_price": "150.4",
    "horizon": "1h",
    "interval_seconds": 10,
    "fit_window_minutes": 30,
    "distribution_lookback_minutes": 120
  },
  "status": "insufficient",
  "reason": {"code": "insufficient_windows", "details": {"required": 30, "usable": 0}},
  "snapshot": {
    "id": "example-snapshot",
    "as_of_ms": 1760000000000,
    "anchor_update_id": 4242,
    "read_at_ms": 1760000000350
  },
  "coverage": {
    "requested_span_ms": 7200000,
    "available_span_ms": 1800000,
    "usable_windows": 0,
    "degraded_windows": 0,
    "capped": false
  },
  "sources": [{"series": "tape", "start_ms": 1759998200000, "end_ms": 1760000000000}],
  "result": null
}
```

On a snapshot with enough coverage, a successful evaluation uses the same
envelope structure with `status: ok`, `reason: null`, and an operation-specific
`result`, for example:

```json
{
  "target_price": "150.4",
  "reference_mid": "150",
  "price_unit": "USDT",
  "tick_size": "0.1",
  "direction": "up",
  "delta_ticks": "4",
  "required_ofi": "80",
  "ofi_unit": "base_quantity",
  "required_ofi_range": null,
  "exceedance": "0.15",
  "exceedance_range": null,
  "band_reason": "standard_error_unavailable",
  "hits": 9,
  "usable_windows": 60,
  "degraded_windows": 5,
  "fit_id": "example-fit",
  "fit_status": "provisional",
  "expires_at_ms": 1760003600000,
  "route_b": {"status": "unavailable", "reason": "insufficient_prior_blocks", "result": null},
  "semantics": "empirical_ofi_exceedance",
  "assumptions": ["linear_impact_scaling"]
}
```

Service latency, transport request IDs, and busy/timeouts are not the
deterministic market result. Report them separately from calculation data.

## 5. What makes a calculation deterministic

**Freeze once, then compute.** Each invocation captures one identity, one
read time, source watermarks and one exchange-time anchor. Fetch capture
status and quality transitions, scoped Redis events and the bounded durable
Postgres tape before compute. Use fixed bounds (and a repeatable read for
related Postgres reads); merge and dedupe by scoped `(exchange_ts_ms,
update_id)` in a stable order, with deterministic durable-first precedence.
Derive gaps and closed intervals on that frame. A quote used as reference
comes from the captured tape, not a model-supplied price, live mark, or a
later mutable view. Redis and Postgres are not one atomic snapshot: record
their cutoffs and reject incompatible/missing inputs instead of claiming
cross-store atomicity. If a data source fails, a declared fallback is allowed
only if it proves equivalent scope/quality for the operation; surface which
source and what coverage were actually used.

- **Live gate:** configured capture scope, capture state running, fresh capture
  status, fresh exact-feed anchor, no open gap and no inadmissible clock
  skew. Lift the useful behavior from the
  [old freshness check](../market_service/nooa_harness/live_gate.py), including
  the distinction between a stale quote and missing capture status. Do not let
  callers override the live policy or use an old snapshot as a live answer.
- **Quality history:** capture transitions use an observer clock; quotes
  carry exchange and receive time. Keep both cutoffs and align under a
  versioned skew policy. Read the predecessor transition before the window
  or other evidence proving its starting quality. The
  [transition stream](../market_service/microstructure/capture.py#L513-L555)
  is bounded and best-effort; durable quotes and a timestamp gap check can
  identify discontinuities but cannot by themselves certify an exact window.
  Exclude intervals whose quality cannot be established, including missing
  transition history from retention, truncation, or failed publication. If
  coverage cannot be proved from current inputs, treat it as unknown until
  ingest can supply bounded continuity evidence. Address retention and
  quality before advertising a horizon as evaluable; do not relax the gate.
- **Causality:** exclude future events/labels from the as-of feature vector,
  status transitions and fit inputs. Drop incomplete intervals and degraded
  windows for methods that require closed/exact samples. An observation's
  outcome may only train an as-of fit if that outcome is known by the cutoff;
  later tape is for separate offline settlement. Preserve purged chronological
  splits, calibration checks and the distinction between native vs bridged
  horizons. Never shorten or substitute a requested horizon to get a result.
- **Fit history:** source earlier quality-eligible blocks from the existing
  `microstructure_evidence` ledger, not from `canonical_output`. Filter by
  identity, interval, compatible method/estimator and tick, and distinct fit
  IDs. Use non-overlapping, quality-proven predecessor blocks and records
  actually available by the frozen read time (`inserted_at`, not just the
  event-time `generated_at_ms`). The
  [legacy prior-fit loader](../market_service/nooa_harness/inference/tooling/history_adapter.py#L89-L129)
  reads agent run records; that coupling is explicitly not migrated. If there
  are too few eligible blocks, Route B is unavailable. The old operator fit
  command reads the Redis tape and does not pass explicit degraded spans to
  the replayer; a row's existence alone is not proof of eligibility. Verify
  quality from recorded evidence or rebuild deterministically from retained
  tape, and accumulate enough eligible blocks before claiming Route B is
  available. The model cannot fill in missing priors.
- **Reproducibility:** comparable results require the same normalized
  request, immutable inputs (including quality, fixed evaluation clock and
  resolved tick), and method/policy versions. Pin arithmetic/rounding and
  stable tie-breaks, serialization, and ordered output. Preserve agreed math
  on identical fixtures; where existing methods use floating-point internals,
  pin the build and test the documented precision rather than silently
  replacing the method. A fresh live call may legitimately see a new snapshot.
  A snapshot ID identifies inputs; it does not promise the full tape is
  retained or replayable indefinitely. Offline reproduction takes a validated
  saved snapshot/fixture, not a new live read.
- **Budgets:** enforce 8 KiB request and 16 KiB response ceilings for v1;
  return compact summaries with counts and references. Before release, pin
  per-operation max lookback/rows, target count, connection and CPU budgets,
  queue/concurrency limits and hard deadlines based on the actual deployment.
  Reject over-limit arguments or shed work as `service_busy`; do not leave
  running replay jobs after deadlines. Report `insufficient` if a bounded
  read cannot establish the requested coverage. Multi-stage scenarios
  compose their pieces within one frozen invocation. Separate calls may be
  presented as same-frame only if their snapshot IDs and cutoff match.

## 6. Scenario variants: questions that must not be conflated

| Operation | Typed inputs beyond the common identity | Required calculation/result semantics |
|---|---|---|
| `ofi_exceedance` | `target_price`, long `horizon` (`15m`, `1h`, `4h`), base `interval_seconds` (`10`, `15`, `30`), and bounded fit and distribution windows. No invalidation argument. | Reference midpoint, direction, delta in ticks, required OFI and optional range, hit/usable/degraded counts, empirical exceedance and optional range, fit identity/status, Route B result or null+reason, and scale assumption. This is the fraction of historical horizon-length OFI windows that met the fitted flow requirement, **not** the probability of touching the target. |
| `terminal_threshold` | `horizon` (`1s`, `5s`, `30s`, `60s` native; `15m`, `1h`, `4h` bridged) and a bounded list of `{price, comparison}` thresholds (`gte` or `lte`). | Reference midpoint, threshold distances in ticks, model diagnostics, native/bridged status, and per-threshold calibration and probability or null+reason. This is a comparison against the observed endpoint at or shortly after `t + horizon`, not the order barriers are touched. |
| `midpoint_target` | `target_price`, long `horizon`, optional `invalidation_price` on the opposite side of the reference midpoint. | A frozen target hypothesis: reference quote, target/stop, direction, as-of, expiry, rule version, quality and comparable-path counts, supporting/opposing evidence, and `touch`, `no_touch` or `abstain`. Current method is exploratory/unvalidated, not a live fill claim or a calibrated probability. If scored later, use a separate offline command with post-anchor tape. |

- [`fitting_composer.evaluate_scenario`](../market_service/microstructure/fitting_composer.py#L154-L320)
  requires enough exact-feed rolling samples (currently 30 usable windows).
  A 30-minute fitting window is not a 1-hour outcome sample, let alone a
  4-hour sample. Select the distribution window separately, count what the
  tape supports, and return `insufficient_windows` when it cannot support the
  question. Rolling windows may overlap; the usable count is not a count of
  independent trials. Require contiguous intervals. Count hits by the sign
  of the requested price move, preserving the fitted beta's sign. A range
  from beta's standard error is sensitivity, not a price confidence band.
  Preserve zero/unstable beta and missing depth-fit refusals/nulls; a fit
  refusal does not prove a target impossible.
- **Route C labels:** the [forward join](../market_service/microstructure/fitting_route_c.py#L218-L304)
  takes the first observed midpoint at or after the nominal endpoint. Pin a
  permitted observation delay per native horizon; censor later, missing or
  gapped labels and count exclusions. Tie the feature vector and price anchor
  to the same `(exchange_ts_ms, update_id)`; choose an endpoint in that stable
  order. Version and refit if this changes legacy labels. Do not describe
  the label as the price at an exact instant that the tape did not observe.
- **Route C probabilities:** retain the validation gates in
  [`evaluate_forward_scenario`](../market_service/microstructure/fitting_route_c.py#L1094-L1225)
  and require a matching receipt keyed by fit/population, horizon, held-out
  split, label version, tick displacement and **comparison**. A zero-threshold
  report does not certify another threshold; `>` does not certify `>=` at
  equality. The old wrapper's single default report does not authorize an
  entire list. Return null with a per-threshold reason until the exact
  comparison qualifies. The
  [long-horizon bridge](../market_service/microstructure/horizon_bridge.py)
  is extrapolation from a native fit, not native evidence. Retain the source
  horizon and scaling assumptions. Never unlock a bridged probability or
  invent bands where joint uncertainty is unavailable.
- [`target_hypothesis`](../market_service/microstructure/target_hypothesis.py)
  and [`target_replay`](../market_service/microstructure/target_replay.py)
  separate hypothesis formation and settlement. Use captured midpoints, not
  prints or fills; preserve pending, gap, incomplete, late and same-time
  ambiguity outcomes. Settlement needs the verified anchor quote and later
  tape; later tape cannot change the issued hypothesis. Record trusted
  issue/publication time separately from the tape anchor when exporting a
  live hypothesis; never backdate it or score barriers already crossed at
  issue. The current rule needs at least four disjoint completed prior paths
  for a directional call. At `4h` that needs at least 16 hours of eligible
  past tape plus boundary coverage; the old six-hour replay cap cannot meet
  it. Pin viable per-horizon lookbacks before promising evaluation; return
  `abstain` when history is thin. Keep the horizon-bearing result's expiry
  (`expires_at_ms = as_of_ms + horizon_ms`) separate from transport timing.
  Hermes checks it at delivery and labels an expired result historical; it
  never advances an anchor to make a result appear live.

| Domain condition | Required disposition |
|---|---|
| Target equals the reference, invalid barrier side, unsupported scope/horizon, stale live capture or open gap | `refused`, no result. Do not produce a live abstention with a fabricated reference price. |
| `ofi_exceedance` lacks a usable primary fit or enough rolling windows | `insufficient`, no exceedance. Missing Route B alone leaves a successful primary result `ok` with Route B unavailable and a reason. |
| `terminal_threshold` lacks an estimable fit, or has a fit but lacks matching calibration | `insufficient` with no result in the former case. `ok` with diagnostics and explicitly withheld probabilities in the latter, including on a bridge. |
| `midpoint_target` has a valid anchor and barriers but thin or inconclusive comparable history | `ok` with `prediction: abstain` and a reason. A frozen question is not a directional call. |
| A diagnostic has no eligible observations | `insufficient`, not an observed zero. A detector may report zero events only over eligible coverage. |

**Hermes reply.** For a quantitative answer, cite the returned operation,
scope, exact target/threshold, anchor, coverage and the qualified result.
Never combine a threshold probability, empirical exceedance, and exploratory
midpoint call into one odds number. If target, horizon or question type is
ambiguous (e.g. “hit” versus “finish above,” or invalidation on an exceedance
request), ask instead of guessing. A follow-up comparison must identify which
scenario has changed. When a surface supplies structured operator arguments,
bind them server-side and reject a model call that changes them; no
model-asserted “confirmed” flag. Free-form chat can propose a typed request,
but an echo of that request is not deterministic verification of intent in
arbitrary prose. Consumers needing machine guarantees must use typed output,
not scrape the model's answer. Report stale/refused/insufficient data as such;
do not fall back to tool-free numeric forecasts or the retired agent.

## 7. Disposition of the current tool registry

Inventory source: the active [tool registry](../market_service/nooa_harness/inference/tooling/registry.py#L11-L45)
and [dispatcher](../market_service/nooa_harness/inference/tooling/executor.py).
Preserve the deterministic capabilities, not a one-to-one translation of
agent tool names, capability logs or call phases. Each operation below must
have a typed success body and qualified/refused result before it is enabled
for that surface. Diagnostic operations expose bounded evidence summaries;
full replay exports remain operator-side.

| Existing capability | Target disposition | Result to preserve |
|---|---|---|
| `ns.read` | Preserve `market_read`. | Current bounded published evidence envelope, not the old unrestricted engine namespace reader. |
| `micro.replay`, `calc.ofi.intervals` | `market_diagnostics: ofi_intervals`; offline replay for explicit tape files. | Closed OFI intervals, time bounds, units, counts and quality. No model-supplied event arrays on the live surface. |
| `calc.depth.average`, `calc.observation.build` | `average_depth`, `observations` | Depth estimator and usable observations with units/quality; bounded, never interpreted estimates. |
| `micro.fit_beta`, `calc.fit.price_impact`, `calc.fit.depth_scaling` | `fit_evidence`, `price_impact_fit`, `depth_scaling_fit` | Deterministic fits, method version, sample size, standard errors/status, and earlier fit IDs. On-demand reads/calcs do not publish. |
| `calc.derived_diagnostic`, `calc.price.delta` | One `impact_diagnostic` | Route A/B signed impact, assumptions and disagreement/nulls. Calculated diagnostic, not point prediction. |
| `calc.scenario.evaluate` | `market_scenario: ofi_exceedance` | Empirical OFI exceedance only. |
| `calc.feature.build`, `calc.forward.join` | `forward_features`, `forward_pairs` | Causal feature vector version, aligned observations, coverage/exclusion counts. |
| `calc.forward.fit`, `calc.forward.distribution`, `calc.forward.forecast` | `forward_fit`, `forward_distribution`, `forward_forecast` | Native fit, comparator, split/OOS provenance, or labeled bridge. Preserve Route C with same-snapshot Route A/B diagnostics and the agreement/`not_comparable` map in the composite forecast. Return gated estimates, bands or qualified nulls; do not average different estimands. |
| `calc.forward.scenario` | `market_scenario: terminal_threshold` | Gated terminal comparisons at the requested horizon. |
| `calc.hypothesis.test` | `hypothesis_test` | Named deterministic test of a declared hypothesis, effect/SE/CI/p-value when supported, OOS sample/split and multiplicity. Text labels do not choose a statistical method. |
| `calc.events.absorption`, `calc.events.walls` | `absorption_events`, `wall_events`; `flow_response_comparison` for the absorption horizon variant. | Typed event summaries, agreement/quality, or native horizon response comparison; no inferred participant identity. |
| `calc.decay.report`, `calc.discipline.audit` | `skill_decay`, `discipline_audit` | Per-horizon eligibility/skill, audit predicates and missing requirements. Not a bot authorization gate; unsupported assertions (such as a cost claim) cannot pass by model attestation. |
| `memory.remember`, `memory.recall`, `memory.forget`, `memory.stats` | Retire NOOA memory tools; use Hermes's own conversational memory. | No import of old memory into market tools and no memory-as-evidence. |
| Target hypothesis built inside old acquisition | `market_scenario: midpoint_target`; optional explicit export to offline scorer. | Frozen hypothesis, not a replacement for the whole inference record. |

## 8. Operator commands and retained data

Do not port the whole NOOA CLI into the model. Keep small Python command
modules in the service image, callable as
`docker compose exec <owning-service> python -m market_service.commands.<module> …`.
Reuse `probe_cli`, `health`, and existing command logic where applicable. The
[Stage 2A/2C runbook](HERMES_MIGRATION_STAGE2.md) records the implemented
operator paths and which analyst/maintenance behaviors are deferred. Keep
stable JSON for scripted commands that have real callers; an
operator is not required to install NOOA or to run a model to do maintenance.

```sh
# Existing operator read: uses calculation's explicit reader configuration.
docker compose exec -T calculation python -m market_service.commands.probe_cli \
  read --namespace micro.evidence --symbol SOLUSDT --venue futures
```

| Old CLI behavior | Replacement boundary |
|---|---|
| `market read`, `substrate-read`, `substrate read`, scope/status inspection | `market_read` for analyst data; read-only probe/status commands for operators. Show REST and WS capture scope separately in operator status. |
| `poller set/reset/status` | Move to `poller`. Neither REST scope changes nor captures can be commanded from Hermes. |
| `substrate invoke` | `calculation` uses the [existing control client](../market_service/substrate_worker/control_client.py#L67-L103) with the `calculation-control` alias and configured `CALC_CONTROL_PORT`. A work request observes the next governed resident decision, not a forced fire, separate worker instance, or old default URL. |
| `store namespaces/purge-legacy`, telemetry status/read (`--rebuild`) | Inventory and read commands stay operator-side. Keep rebuild/retired-key purge under explicit maintenance controls if still needed, with dry run or confirmation before mutation. No cleanup at cutover. |
| `microstructure fit/evidence` vs `microstructure interpret` | Move deterministic fit and **publication** to the operator command (`calculation` or its designated maintenance job), preserving the writer of `microstructure_evidence`/`micro.evidence` and exact `--evidence-id` lookup. Hermes gets the existing evidence read and the on-demand, non-publishing typed fit. Drop the NOOA model `interpret` command. |
| `target build/score` | Keep portable offline commands over typed hypothesis and tape documents. Use the same pure methods as the typed surface; preserve the ability to score hypotheses exported from older records if their fields are valid. No model or live-store calls for scoring. |
| `inference run`, `answer/read/history`, `memory …` | Drop new NOOA runs and memory writes. Preserve existing records and, if needed, an operator-only export/viewer of exact stored answers/records; a stored null answer stays null. Do not migrate old sessions, write new `canonical_output` rows from Hermes, or treat Telegram delivery as durability. |

Keep Postgres tables and old Redis namespaces through cutover; old projections
can age out under existing retention, and historical telemetry must remain
replayable. No destructive schema/key cleanup in this migration. Dropping
closed tables later requires a retention decision and a change to the named
privilege checks in `db/reader_role.sql`. If a real automation needs a new
durable analyst response, approve a separate small versioned receipt design;
do not make that a default requirement or re-create the old run ledger.

## 9. Delivery sequence, gates and rollback

| Stage | Implementation | Gate before advancing |
|---|---|---|
| **0. Inventory and baseline** | Confirm production scripts, archived-answer callers, existing fit publication cadence, tape/transition retention, governors and freshness targets. Capture frozen fixtures with expected numeric results, losses and nulls, not model prose. | Agree on operator compatibility and the parity/version-change list before removing entry points. |
| **1. Decouple without changing behavior** | Move the validators to [`calculations/adapter_contracts.py`](../market_service/calculations/adapter_contracts.py): [`composition.py`](../market_service/calculations/composition.py) imports them during both worker governors' manifest initialization. Move the derivative fetcher to [`clients/binance_derivatives.py`](../market_service/clients/binance_derivatives.py). Point the [poller](../market_service/poller.py#L549-L571) and its tests there. Keep the old runtime in place for this PR. | Boot both workers with their governors on and with the old package unavailable to them; probe responds; `derivatives.latest` advances. Raw ingest liveness alone is insufficient because the old import failure is caught. No changed worker payload or cadence. |
| **2. Extract operator commands and the deterministic core** | Repository operator entry points and a fail-closed continuity report are implemented in [2A/2C](HERMES_MIGRATION_STAGE2.md); the old mount is retained. The source-only 21-operation offline registry, saved-input replay and midpoint settlement are implemented in [2B](HERMES_STAGE2B_RUNTIME_MAP.md). No calculation HTTP adapter, Hermes registration or live admission is present. | Rehearse operator commands without NOOA/provider credentials. Verify fit → PG/Redis → Hermes read and resident invoke on a non-default port. Complete isolated Docker qualification, including typed calculation parity and Route B eligibility/warm-up, before advancing. Unknown tape coverage cannot enable live use. |
| **3. Add the Hermes tool path** | Put the isolated read-only service and tool registration behind an off-by-default switch. Land `ofi_exceedance` first (successful fixture and long-window refusal), then finish the scenarios and registry dispositions. Pin the Hermes base image and migrate to a Hermes-owned credential binding with a temporary fallback (removed at Stage 5 — the binding is now `${HERMES_MINIMAX_API_KEY}`, see [Compose](../docker-compose.yml)). Update the [shell check](../scripts/hermes_shell_check.sh) too. | Test success and refusal through the same tool contract on the actual pinned CLI and Telegram. Prove the network, store, and budget gates (§§3, 5), not just mocked handler output. |
| **4. Rehearse and cut over** | With OOAgent disabled, run the real Compose project against representative stores. Rehearse rollback without replacing volumes. Cut traffic to Hermes only after the gates below pass; leave no permanent parallel production analyst. | Verify raw/derivative/worker refresh and operator commands, compare load and age against baseline, and prove the retained scopes/horizons return results or honest, diagnosed limits. Typed service outage does not affect published reads. Legacy data stays closed. |
| **5. Remove the old runtime** | Delete the `ooagent` service, `./nooa`, `nooa-market`, the old command mount/package and engine-only fixtures. Remove unused dependencies from `requirements.txt`, `pyproject.toml` and `uv.lock`, and the KB copy in the root `Dockerfile`. Declare Click directly if surviving commands use it. Drop NOOA credential fallback after deployment and shell checks no longer need it. Update runtime docs, Hermes doctrine and the operator runbook. | Clean build and production boot without the old package, SDK or NOOA-named secret. Re-run the ingestion, governor, operator, probe and tool checks against that build; rollback artifacts and historical records are still intact. |

Minimum regression coverage before cutover:

- **Deterministic math:** preserve scenario, target settlement, native/bridge,
  calibration, causal replay and forecast fixtures. Start with
  [scenario tests](../tests/test_scenario.py),
  [causal replay](../tests/test_causal_forward_replay.py),
  [frozen tape](../tests/test_cycle_frozen_tape.py), and the independent cases
  in [runtime stability](../tests/test_runtime_stability.py). Test concurrent
  source advances, duplicate ties, future labels, threshold equality and
  delayed endpoints, missing priors, and long requests with too little tape.
  Drop FSM/prose goldens only with the engine.
- **Wire and behavior:** round-trip typed input/results and compare canonical
  output with frozen fixtures; reject wrong type/operation/version and invalid
  numbers; keep the asked identity, target and horizon on refusals as well as
  successes. Compare diagnostic types and verify no unavailable probability
  is presented as a numeric zero. Include pinned-image prompts on CLI and
  Telegram that exercise both quantitative replies and abstention.
- **Boundary and operations:** check [probe](../tests/test_probe_surface.py) and
  [Hermes profile](../tests/test_hermes_profile.py),
  [control-plane separation](../tests/test_calc_control_plane.py),
  [worker governance](../tests/test_plane_governance.py), and
  [derivative warm-up](../tests/test_poller_derivative_warm.py). From Hermes,
  neither store, closed namespace, nor control endpoint is available. Test
  grants and network membership from the scenario service as well. Typed
  requests do not write market data or consume worker groups. Saturate its
  bounded queue and check worker heartbeats, evidence age and probe latency
  against the baseline; verify expiry, cancellation and resource reclamation.
  Check that disabled/busy/unavailable typed calculation leaves reads and
  workers healthy. Run the separate Linux compute checks in the built image.

**Rollback:** keep the pre-cutover pinned images, Compose/config, and a tested
way to re-enable the old one-shot service during the release window. Do not
replace or reset Redis, Postgres or Hermes profile volumes. If typed-tool
correctness, worker freshness, operator maintenance, or credential isolation
regresses, disable the new typed registration/route first; leave Hermes reads
and the data plane operating. Roll back the affected image/config if needed.
Any temporary legacy activation is explicit and operator-controlled, not a
switch Hermes can invoke. Remove rollback artifacts only after acceptance;
historical data retention remains its own decision.

**First change:** stage 1 is a small extraction PR, separate from new tool
endpoints, CLI removal or storage changes. Its proof is a still-governed,
still-fresh market pipeline with no dependency on OOAgent's location.
