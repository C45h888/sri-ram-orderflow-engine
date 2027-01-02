# Hermes Stage 2B — offline calculation workflow

**Current source** — The [calculation accuracy review](CALCULATION_ACCURACY.md)
lists revised methods and replay requirements. The Stage 2 qualification
below records the earlier candidate. The evaluator registry owns current
method versions and the original operation names remain in place.

**Status:** All 21 contracted operations are implemented in the source tree for
frozen offline replay. Isolated Docker qualification passed on the fresh
candidate image and is recorded in
[HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md). The running
image was not rebuilt, and there is no HTTP route, Hermes registration or live
data admission for this workflow.

## Run one calculation

Use Python 3.12 with the candidate source, not `docker compose exec` on the
unchanged running image. For example, save this as `request.json`:

```json
{"schema_version":1,"operation":"ofi_exceedance","symbol":"SOLUSDT","venue":"futures","target_price":"101.005","horizon":"15m","interval_seconds":10,"fit_window_minutes":30,"distribution_lookback_minutes":120}
```

```sh
python -m market_service.commands.calculate \
  --request request.json --frame frozen.json > result.json
```

An operator or fixture harness produces `frozen.json` with `freeze_frame` and
`frame_to_bytes`, or with `FrozenInputs(frame, fit_history)` and
`inputs_to_bytes`. An enriched bundle binds the optional ledger slice into the
snapshot ID. `--frame` accepts either format. One input may be `-` for stdin.
This command never fetches a new tape, modifies a fixture, or consults a model.
A validated request can deterministically return `ok`, `insufficient` or
`refused` (exit 0; always check `status`). Validation errors have a separate
JSON body and exit 2; CLI usage errors use `argparse` stderr and exit 2. An
operational `error` envelope exits 1. A saved frame/bundle that cannot be
read, verified or re-hashed is such an input error; a valid non-offline or
capped frame still reaches the domain gates. An observed zero is not a null.

For `midpoint_target`, save the returned envelope before obtaining any later
tape. Score it only through the separate operator command:

```sh
python -m market_service.commands.target score \
  --hypotheses result.json --tape later-tape.json > settlement.json
```

The later tape must contain the bound quote (the first transition's predecessor
can supply it). Settlement preserves the frozen question, requires the exact
canonical `BestQuoteState.to_dict()` shape and values for the bound reference
quote, and distinguishes observed outcomes from pending, incomplete, gap,
ambiguous and late outcomes. An offline issuance time remains
`assumed_as_of`, not verified publication. A hash binds content, not authorship.

## Runtime map

```text
request JSON ──► contracts.parse_request ──► normalized request variant
                        │
       only if valid ───┤
                        ▼
saved frame/bundle ──► frame + inputs ──► verified tape and optional ledger cut
                        │
                        ▼
                   registry.evaluate ──► common offline/coverage/size gates
                        │
                        ▼
                   operation family ──► typed result + provenance or reason
                        │
                        └── midpoint only: separate later-tape settlement
```

| File | Responsibility and value |
|---|---|
| [`market_service/market_calculation/__init__.py`](../market_service/market_calculation/__init__.py) | Public fixture, prior-evidence and replay entry points. |
| [`contracts.py`](../market_service/market_calculation/contracts.py), [`operation.py`](../market_service/market_calculation/operation.py), [`registry.py`](../market_service/market_calculation/registry.py) | Typed variants, validation before input I/O, stable reason/disposition shape, shared budgets and dispatch. The registry must match the closed 21-operation inventory. |
| [`results.py`](../market_service/market_calculation/results.py) | Closed top-level success variants for all 21 operations. The registry rejects a missing, extra or wrong-typed top-level field as a typed `result_contract_mismatch` error; nested method evidence remains owned by each evaluator. |
| [`frame.py`](../market_service/market_calculation/frame.py), [`inputs.py`](../market_service/market_calculation/inputs.py) | Bounded canonical best-quote tape, durable-first merge, source and snapshot digests, explicit quality exclusions and verifiable saved bundles. |
| [`fit_history.py`](../market_service/market_calculation/fit_history.py), [`evidence_replay.py`](../market_service/market_calculation/evidence_replay.py) | Typed ledger rows, exact lookup, as-of selection and offline quality receipts. `prove_fit_by_replay` re-estimates an entire prior closed block and must reproduce the typed fit; a legacy row or a caller's coverage assertion alone is not proof. |
| [`runtime/postgres_store.py`](../market_service/runtime/postgres_store.py) | Code-only named `read_prior_microstructure_fits` and `read_microstructure_fit_as_of` seams. They select bounded original ledger columns by scope and `inserted_at`; the CLI never opens this adapter. No grants or schema changed. |
| [`impact.py`](../market_service/market_calculation/impact.py), [`ofi_exceedance.py`](../market_service/market_calculation/ofi_exceedance.py) | Interval and observation summaries, depth, Route A/B fits and signed impact, and empirical rolling OFI exceedance with separate fit/distribution windows. |
| [`forward_population.py`](../market_service/market_calculation/forward_population.py), [`forward.py`](../market_service/market_calculation/forward.py) | Point-in-time features, stable endpoint labels, native fit/OOS evidence, labeled bridge, exact comparison calibration, and same-snapshot composite forecasts. |
| [`midpoint.py`](../market_service/market_calculation/midpoint.py), [`commands/target.py`](../market_service/commands/target.py), [`microstructure/target_replay.py`](../market_service/microstructure/target_replay.py) | Freeze the exploratory midpoint question, then score the unchanged export on separate tape. Formation cannot see settlement data. |
| [`events.py`](../market_service/market_calculation/events.py) | Coverage-qualified BBO absorption, persistent displayed best-bid and native response summaries. No L2, execution attribution, or participant identity. |
| [`audit.py`](../market_service/market_calculation/audit.py) | Named descriptive hypotheses, native-horizon skill and evidence-derived discipline checks; no caller attestations or bot authorization. |
| [`commands/calculate.py`](../market_service/commands/calculate.py) | Local request + saved input → one bounded result. No service transport. |
| [`microstructure/tick.py`](../market_service/microstructure/tick.py) | `ticks-v2` records the observed Binance instrument metadata; ETHUSDT/SOLUSDT USD-M are `0.01`, BTCUSDT USD-M `0.10`. The currently deployed code is not updated by this workflow. |

Math reuses the pure `market_service/microstructure` primitives for OFI,
interval/depth aggregation, Route A OLS and HC0, Route B log-log depth scaling,
Route C numerical fit and purged split, midpoint paths, and quote event
classification. Newly versioned policies cover bounded forward labels, exact
terminal comparisons, closed detector windows, and the linear-time signed
OFI rolling pass. There are no store, worker, network, NOOA or Hermes imports
in the evaluator package.

## Operation and acceptance matrix

All requests require `schema_version: 1`, `operation`, `symbol`, and `venue`.
Below, `field=default` is optional; bare fields are required. The closed
interval enum is `10/15/30` seconds (`10` default); **long** means `15m/1h/4h`,
and **native** means `1s/5s/30s/60s`. Numeric prices are bounded decimal strings.
Common gates apply to **every** row of the matrix: wrong scope/non-offline/bad
anchor refuses, empty or capped tape is insufficient, and execution failures
return typed `error` with no partial body. Statistical gates in the last column
still apply after a functional fixture passes. Live eligibility is closed for
all 21 operations.

| Operation | Inputs beyond identity; local row cap | Result and required evidence |
|---|---|---|
| `ofi_exceedance` | `target_price`, long `horizon`, `interval_seconds=10`, `fit_window_minutes=30` (1–120), `distribution_lookback_minutes=120` (1–360); 50,000 rows | Signed historical flow exceedance, usable/hits/degraded denominators, beta sensitivity and optional Route B. Requires usable Route A and 30 eligible rolling windows. Not target-touch odds. |
| `ofi_intervals` | `interval_seconds=10`, `lookback_minutes=30` (1–360), `limit=12` (1–24); 50,000 | Closed OFI intervals with units, time bounds and counted degraded rows; degraded measurements null. |
| `average_depth` | `interval_seconds=10`, `lookback_minutes=30` (1–360); 50,000 | Event-weighted mean best-bid/ask depth and denominator over exact closed intervals. |
| `observations` | `interval_seconds=10`, `observation_window_minutes=30` (1–120), `limit=12` (1–24); 50,000 | Matched OFI, midpoint move and depth inputs to Route A; usable/excluded counts. |
| `fit_evidence` | `evidence_id` (token ≤128); 50,000 plus ledger cap | Exact available ledger fit, provenance and quality state; never substitute latest. |
| `price_impact_fit` | `interval_seconds=10`, `fit_window_minutes=30` (1–120); 50,000 | Route A Decimal OLS with fit identity, HC0 SE and diagnostics; unusable fit insufficient. |
| `depth_scaling_fit` | Same fields as `price_impact_fit`; 50,000 plus ledger cap | Route B log-log fit: ≥3 distinct proved non-overlapping prior blocks with ≥2 distinct positive depths. |
| `impact_diagnostic` | Same fields as `price_impact_fit`, `ofi_shock=null` (optional signed decimal); 50,000 | Same-interval A/B impacts and agreement. Shock is hypothetical; absent shock uses eligible closed observed OFI. |
| `forward_features` | `lookback_minutes=30` (1–120); 20,000 | As-of vector, versions, units and missing fields tied to the same quote key. |
| `forward_pairs` | Native `horizon`, `lookback_minutes=30` (1–120); 20,000 | Entire population counts and latest eight eligible detail rows; names excluded endpoints. |
| `forward_fit` | Same fields as `forward_pairs`; 20,000 | Native fit, split and same-held-out comparators. Estimable need not be validated. |
| `forward_distribution` | Native or long `horizon`, `lookback_minutes=30` (1–120); 20,000 | Conditional terminal diagnostics with separately gated `> 0` probability; long horizon labeled projection. |
| `forward_forecast` | Same fields as `forward_distribution`, `interval_seconds=10`, `fit_window_minutes=30` (1–120) for A/B; 20,000 | Composite A/B/C on one snapshot; comparisons of different estimands explicitly `not_comparable`. |
| `terminal_threshold` | Native or long `horizon`, 1–8 `thresholds` (`{price, comparison}`; `gte`/`lte`), `lookback_minutes=30` (1–120); 20,000 | Endpoint comparisons, not first passage. A usable fit without matching OOS calibration yields null per probability. |
| `midpoint_target` | `target_price`, long `horizon`, `invalidation_price=null`, `lookback_minutes=120/360/1080` by horizon (1–1440); 50,000 | Frozen quote, barriers, expiry and support; `touch`, `no_touch` or `abstain`, never a calibrated probability. Thin valid history abstains. |
| `absorption_events` | `lookback_seconds=300` (1–3600); 2,048 | Closed exact 30s best-bid patterns, eligible denominator and earliest 12 details; no coverage is not zero events. |
| `wall_events` | `lookback_seconds=300` (1–3600); 50,000 | Persistent displayed best-bid lifecycle summaries and coverage; no L2 claims or `wall_analysis` substitution. |
| `flow_response_comparison` | Native `horizon`, `lookback_seconds=300` (1–3600); 50,000 | Descriptive counts over ≥5 disjoint eligible impulses. The last quote at/before the endpoint and the first witness at/after it must each be within 250/1000/2000/5000 ms for `1s/5s/30s/60s`. |
| `hypothesis_test` | Native `horizon`, named `hypothesis` (`positive_mean_at_mean_x`/`negative_mean_at_mean_x`), `hypothesis_id`, `family_id` (tokens ≤96), `lookback_minutes=30` (1–120), `m_tests=1` (1–1000), `adjustment=bonferroni` (`none` only for one); 20,000 | Descriptive complete-case mean-X effect, separately reported OOS and declared multiplicity. SE, CI and p-value withheld because dependence is not modeled. |
| `skill_decay` | `lookback_minutes=30` (1–120); 20,000 | Separate native horizons, purged OOS eligibility, raw metrics/comparator vs validated skill; no long-horizon skill estimate. |
| `discipline_audit` | `lookback_minutes=30` (1–120); 20,000 | Per-horizon evidence predicates and missing evidence; cost/regime not proved, no unsupported authorization. |

### Domain gates and fixture evidence

| Family | Domain non-ok gates and qualified internal nulls | Focused evidence |
|---|---|---|
| OFI exceedance | `horizon_interval_mismatch` and `target_eq_current` refuse; `insufficient_windows` and `fit_unusable` are insufficient. Route B remains an unavailable component for absent/capped/incompatible history, unstable depth fit or unusable current depth. | `tests/test_stage2b_ofi_exceedance.py`, `tests/test_stage2b_impact.py` |
| Route A/B diagnostics | `no_eligible_observations` and `fit_unusable` are insufficient; replay/fit arithmetic failures are typed errors, including inside the optional composite where they fail the whole envelope. Exact evidence lookup refuses history-scope/cutoff and row tick/method/interval/context/clock mismatches; absent, capped, late, foreign-scope or ineligible evidence is insufficient, and a conflicting ID is an error. | `tests/test_stage2b_impact.py` |
| Route C | `forward_feature_unavailable`, `insufficient_windows`, `fit_unusable` and `prediction_unusable` are insufficient. Label exclusions are `anchor_not_exact_feed`, `endpoint_missing_at_cutoff`, `label_path_gap` and `observation_delay_exceeded`. Probability nulls retain validation, verified-population, OOS-size, reliability-gate and bridge reasons. | `tests/test_stage2b_forward.py` |
| Midpoint | `anchor_not_usable`, `target_eq_current` and `invalid_barrier_side` refuse. A valid frozen question can still return `abstain` for missing/interrupted recent flow, insufficient comparable paths or mixed evidence. | `tests/test_stage2b_workflow.py`, `tests/test_stage2_offline_target.py` |
| Event/flow | `insufficient_exact_event_windows` and `insufficient_eligible_impulses` are insufficient. Detector/anchor disagreement is a typed error. Coverage names non-exact, left-boundary, transition-discontinuity and unclosed-anchor counts. | `tests/test_stage2b_events.py` |
| Hypothesis/audit | `insufficient_windows` and `fit_unusable` are insufficient. Hypothesis inference is explicitly unavailable because dependence is not modeled; multiplicity is declared but not applied. Discipline checks retain unavailable cost/regime evidence and never authorize execution. | `tests/test_stage2b_audit.py` |

`tests/test_stage2b_workflow.py` additionally exercises every parser, the
common fail-closed gates, closed result variants, saved-input identity, CLI
statuses, fit replay and the named Postgres query parameters.

### Shared limits and interpretation

- 8 KiB request, 16 KiB response, 64 MiB saved input, one scope, at most 24h,
  50,000 returned tape rows across sources, 512 exclusions, and 32 ledger rows
  plus 32 receipt slots. Per-operation row caps apply to returned rows before
  evaluation. Bounded detail selection never changes the denominator.
- Source cutoffs are separate. Identical duplicates count; conflicting rows
  refuse. Late rows are retained as provenance, outside evaluation. A
  bootstrap predecessor may have exchange timestamp `0` only with the
  explicit bootstrap label. Tick grid, clock order, transition-predecessor
  order and absence boundaries are checked; a predecessor that moves backward
  is excluded even when its quote values match. These checks do **not** attest
  continuity in a running feed.
- Exclusion coverage reports the first eight sorted reason labels plus the
  total reason count and remaining exclusions. This bounds response detail
  without turning an omitted label into a zero count.
- At 15m/10s, 119 exact closed buckets yield 30 rolling windows; 118 yield 29.
  Fits use their own window. Rolling samples may overlap and their counts
  are not independent trial counts. Route B's absence does not erase a usable
  Route A result.
- Route B starts with candidates whose original `inserted_at` is known by the
  frozen cutoff and whose blocks end before the current fit. Incompatible
  tick/method/extent, duplicate fits, overlaps, late rows and unproved legacy
  rows do not qualify. Receipts may be built from a matching exact prior
  fixture; neither receipts nor these queries authorize live reuse. A Route B
  component in `ofi_exceedance` and `impact_diagnostic` reports the prior
  block-mean depth range and labels whether the current interval mean is
  outside it; standalone `depth_scaling_fit` reports the prior range only.
  Such an extrapolation remains a diagnostic with unpropagated uncertainty,
  not evidence of fitted support.
- Native Route C labels take the first midpoint at or after the nominal
  endpoint with respective maximum delays of 250/500/1000/2000 ms. Late,
  missing and gapped paths are censored through the resolving quote. The
  reliability receipt binds the fit, verified purged holdout, label
  population/version, horizon, displacement and exact comparator (including
  equality). Calibration uses the outcome-blind greedy disjoint holdout subset
  and reports its size plus that the same rows participated in model
  validation and may score other requested thresholds; it is not an
  independent confirmation sample. Long horizons bridge from 60s only and
  have no probabilities; their top-level expected value explicitly names the
  60s source and carried-drift semantics. Probability ranges remain null
  without joint uncertainty. A validated native residual-model prediction
  interval is a different diagnostic.
- Midpoint directional calls require ≥4 disjoint completed comparable paths;
  a 4h call requires at least 16h of eligible history and boundary coverage.
  Row caps or thin tape still apply even with a sufficiently long request.

## Evidence and qualification

Focused implementation checks are in `tests/test_stage2b_workflow.py` (all
21 parsers/gates, replay/CLI, exact-bound settlement, fit-reader parameters and
prior replay proof), `tests/test_stage2b_ofi_exceedance.py`,
`tests/test_stage2b_impact.py`, `tests/test_stage2b_forward.py`,
`tests/test_stage2b_events.py`, and `tests/test_stage2b_audit.py`. Known-answer
fixtures cover the calculations and deliberate null/refusal cases. SQL
parameter tests use a stub pool, not live stores. Targeted legacy tests cover
unchanged primitives and settlement compatibility.

The separate isolated qualification covered a freshly built, pinned candidate:
full regressions; byte-for-byte fixture replay; named ledger reads against
isolated seeded Postgres under clock, capping and incompatibility cases;
4h/maximum rows, eight thresholds, limits and latency; and proof that offline
runs cannot reach stores, live services or NOOA. The evidence is recorded in
[HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md). Do not count
a fixture pass as production readiness. Stage 2C owns live
continuity/retention. Phase 3-1/3-2 now contain the authenticated store
grants, live OFI input adapter, isolated HTTP service and Hermes client
wiring; see [HERMES_STAGE3_1_STORE_ACCESS.md](HERMES_STAGE3_1_STORE_ACCESS.md)
and [HERMES_STAGE3_2_CALCULATOR.md](HERMES_STAGE3_2_CALCULATOR.md). Staging
image qualification, deployed concurrency/deadlines, real CLI/Telegram proof
and production rollout remain open.
