# Hermes Stage 4 rehearsal — fixes, model-invocation tests, math findings

Candidate tree `cf04f17` + uncommitted working tree (a concurrent session is active) · disposable
Compose project `stage4rehearsal` · 2026-12-29 UTC · **staging rehearsal evidence only: no
production deployment, no Stage 4 cutover, no Stage 5 retirement.**

Topology: `docker-compose.yml` + `scenario-grants` + `store-reader` + `scenario-service`;
`ooagent` not started. Staging env is separate from production `.env`; Telegram credentials are
blanked in staging. Model credential is still the production OpenRouter key (residual D4).

## 1. Change surface

| File | Change | Defect | State |
|---|---|---|---|
| `market_service/market_calculation/frame.py` | Quote clock rule uses the continuity policy bound (`CLOCK_SKEW_MS = DEFAULT_POLICY.max_clock_skew_ms`) instead of zero tolerance; `FRAME_VERSION` → `best-quote-frame-v2`; intra-writer ordering and availability guards stay exact | D1a | committed by the concurrent session in `c9412e0` |
| `tests/test_frame_clock_policy.py` | 12 contract tests for the clock policy and integrity classification | D1a/D1b | committed in `c9412e0` |
| `market_service/runtime/scenario_inputs.py` | `_EVIDENCE_REFUSAL_CODES` + `_integrity_problem()`; `_proven_rows()`; `_anchor_window()`; `PROOF_LOOKBACK_MS`; forward admission behind `SCENARIO_FORWARD_ENABLED`; stale `proven_key` reference removed from the success-path coverage | D1b, D5, D7, forward admission | uncommitted |
| `market_service/commands/scenario_server.py` | Registered-but-unadmitted operations answer HTTP 200 + typed `refused operation_not_enabled` (was HTTP 400 `unknown_operation`); forward gate; `/health` advertises admitted forward operations; `DEFAULT_REQUEST_DEADLINE_S` 5.0 → 8.0 | route disposition, D2 | uncommitted |
| `market_service/market_calculation/live_tools.py` | `FORWARD_HORIZON = "60s"` and `FORWARD_ARGUMENTS` (pinned live arguments for the five forward operations) | forward surface | uncommitted |
| `market_service/market_calculation/hermes_schema.py` | New `market_forward` tool behind `MARKET_FORWARD_ENABLED` | forward surface | uncommitted |
| `hermes/plugins/market/scenario_schemas.json` | Regenerated artifact (drift check passes) | forward surface | uncommitted |
| `docker-compose.scenario-service.yml` | `SCENARIO_FORWARD_ENABLED` / `MARKET_FORWARD_ENABLED` (default false); deadline default 8.0 | forward surface, D2 | uncommitted |
| `tests/test_live_anchor_window.py` | 8 tests: proven bound, anchor window, lag inside/outside the proven margin, frame watermark is not a quote key | D5 | untracked |
| `tests/test_forward_route_disposition.py` | 8 tests: 200 typed disposition, unknown still 400, forward gate on/off, argument drift codes, scope pin, schema flag and drift | route disposition | untracked |
| `tests/test_live_success_path.py` | 1 test: completed evaluation reports the proven window (regression for D7) | D7 | untracked |
| `tests/test_stage3_live_scenario.py` | Updated one expectation: a registered unadmitted operation is now a typed 200 disposition, with the contract change stated in the test | route disposition | uncommitted |
| `tests/test_hermes_scenario.py` | Updated the shipped-inventory assertion for the third tool and added its flag/closed-parameter pins | forward surface | uncommitted |

No repository document was edited: the owning Hermes stage/plan documents are concurrently
modified, so their updates are listed as required follow-up.

## 2. Defect ledger

| ID | Defect | Root cause | Fix | Evidence |
|---|---|---|---|---|
| D1a | Live pilot returned HTTP 500 `tape_integrity_failed / incompatible_source_clocks` for ~20-minute stretches | frame required `received_ts_ms >= exchange_ts_ms` with zero tolerance while the continuity policy admitting the same evidence tolerates `-max_clock_skew_ms`; 113 of 6,611 live quotes carried 10–62 ms of jitter | frame bound now from the single policy owner; frame version bumped | 60-call run: **0 × HTTP 500** |
| D1b | Evidence-integrity failures reported as operational errors | every `FrameError` mapped to `status: error` | evidence codes → `refused`; budget/bound codes stay `error` | unit tests |
| D2 | Occasional HTTP 503 `deadline_exceeded` | 5.0 s budget vs ok p95 2.80 s / max 3.59 s with completion-phase outliers | default 8.0 s; staging env aligned | `forward_fit` 3/3 ok at 3.2–5.2 s after alignment |
| D3 | Staging gateway collided with the operator's live Hermes over the production bot token | staging reused `TELEGRAM_BOT_TOKEN` | production token removed from staging | no polling conflict |
| D4 | Staging uses the production model credential | no staging-only key available | **residual** | operator action |
| D5 | 27–50 % of live calls refused `durable_anchor_missing` | the proof's watermark is a **frame** watermark while tape rows carry **quote** keys; the adapter demanded the watermark pair to be a durable quote, which fails whenever the newest committed frame produced no best-quote transition | window bounded by proven exchange time; calculation window ends at the newest durable quote inside it; proven range extended by one context window | old code no longer produced; live `ok` on all four operations |
| D6 | `hermes -z` failed once with "Gateway connection failed; no local fallback" after a gateway recreate | CLI attaches to the running gateway and has no local fallback during warm-up | not changed; observation | retry succeeded |
| D7 | Forward/pilot success path raised `NameError: proven_key` (HTTP 500 `calculation_failed`) | my own D5 patch removed `proven_key` but the coverage block still referenced it; refusal paths returned before that block, so only a completed evaluation exposed it | reference replaced with `proven_through_ms`; regression test added | live `ok` with `postgres_window` reported |

## 3. Route disposition (the "latent API issue")

Before: every registered operation that the live route does not admit answered
**HTTP 400 `unknown_operation`**, so the plugin turned it into a tool *error* and the model saw an
opaque failure for a capability that exists.

After (verified live):

| Request | HTTP | Envelope |
|---|---|---|
| `forward_fit` / `forward_distribution` / `forward_features` (flag on) | 200 | typed result or typed refusal with request echoed |
| `midpoint_target` (registered, not admitted) | 200 | `refused` / `operation_not_enabled` |
| `not_a_calculation` (unknown) | 400 | validation error, unchanged |

## 4. Model-invocation tests

All runs used the pinned Hermes image, provider `openrouter`, model `z-ai/glm-5.3-flash`. Container
logs show the turn executing in the gateway process (the CLI single-query path attaches to the
running gateway).

| Test | Intent | Outcome |
|---|---|---|
| D0 smoke | model path | `SHELL-OK` |
| D1 | flow question while the tape was degraded | **PASS** — refusal code and findings quoted, no invented number, no `compute` fallback, published evidence separated, missing target requested |
| D2 | three-step tradable read | **PASS** — target grounded in published evidence, derived midpoint labelled, full provenance, exceedance explicitly not a touch probability, overlapping-window caveat, Route B absence reported |
| F1 | forward distribution before the surface existed | **PASS** — named the missing capability, refused to approximate, did not substitute `trade_decision` or `compute`, offered real alternatives with snapshot ids |
| Forward-1 | forward view while the window was degraded | **PASS** — called `market_forward` twice, reported `refused live_continuity_unproved` / `transport_lag_exceeded`, `result: null`, no substitution |
| Forward-2 | forward view with a proven window | **PASS** — see below |

### Forward-2 accuracy tracking

The model called `forward_distribution`, `forward_forecast` and `forward_fit`. Its report was
compared against an independently fetched payload:

| Claim | Verified |
|---|---|
| `fit_status: provisional`, `validation_status: unvalidated` | ✅ identical in an independent payload |
| probability of positive displacement **withheld**, calibration `not_run` | ✅ payload's calibration object has `n_hits`, `n_equal`, `observed_max_bin_error`, `oos_population_id` all `null` |
| prediction interval **refused**, `forecast_validation_not_passed` | ✅ identical |
| label exclusions `endpoint_missing_at_cutoff` + `observation_delay_exceeded` | ✅ same structure (119+1 vs 118+1 on a different snapshot) |
| OOS worse than the no-change baseline | ✅ independent payload: fit `oos_r2 ≈ 0.0147`, `oos_mae 3.15` vs `no_change oos_r2 ≈ 0.485`, `oos_mae 2.23` |
| Route B unavailable, `insufficient_prior_blocks` | ✅ |
| `tick_observed_at_ms 1797863517136` stale relative to the window | ✅ identical value |
| `forward_fit` failed with `deadline_exceeded`, not retried | ✅ service log shows the cancellation; deadline was still 5.0 s in the staging env at that moment |

The model also stated the expected move was sub-tick and smaller than residual noise, and that the
tool refuses to state confidence. No probability was invented.

## 5. Math findings (for the method owner)

1. **The forward OLS fit does not beat the no-change baseline out of sample on live tape.**
   Independent payload: `train_r2 ≈ 0.0141`, `oos_r2 ≈ 0.0147`, `oos_mae 3.153 ticks` versus
   `no_change oos_r2 ≈ 0.485`, `oos_mae 2.229 ticks`. The model's own snapshot showed
   `oos_r2 −0.7355`. The runtime correctly marks the fit `unvalidated` and withholds probabilities,
   but at the pinned 60 s / 20-minute configuration the point forecast has no demonstrated value.
2. **Overlapping-label inflation.** The fit reports `observations: 2215` (10 s anchors, 60 s
   horizon) while `n_oos_nonoverlapping` is **6**. The payload exposes the honest count, but the fit
   itself consumes overlapping labels; any consumer must cite the non-overlapping number.
3. **A 20-minute proven window can never calibrate a forward probability.**
   `MIN_OOS_OBSERVATIONS = 30` against `n_oos_nonoverlapping = 6`, so calibration stays `not_run`.
   Either the proven window must grow substantially or the horizon must shrink.
4. **No degenerate-fit guard.** On a degenerate (perfectly periodic) input the fit returned
   `status: ok` with `r2 = "1"`, `resid_std_ticks ≈ 2.8e-49` and a Route A `band_95_ticks ≈ 9e-46`
   — a numerically zero uncertainty band presented as a result. A minimum residual-scale / rank
   guard (or an explicit refusal) would prevent a zero band from reading as certainty.
5. **Two causal-replay contract tests fail in the working tree**
   (`tests/test_causal_forward_replay.py`), caused by concurrent uncommitted
   `fitting_route_c.py` / `trade_flow.py` / `scenario_flow.py` work. Proven not to be mine by
   re-running them on a pristine `HEAD` checkout with only my files applied (21 passed). The
   causal replay primitive is what produces forward labels, so this must be closed before any
   forward release.

## 6. `trade_decision` plugin (committed `eea9ad6`, enabled in the profile)

Read-only assessment; not modified. Within bounds: closed arguments, 17 fixed probe reads through
`MARKET_PROBE_URL`, no store credentials, bounded budgets, typed `NO_TRADE` envelopes that never
raise, advisory only. Conflicts: a second tick policy (`anchors-grid-v1`, explicitly not the
exchange tick table), a second clock-skew constant, a second continuity gate weaker than
`verify_continuity`, mirrored verdict vocabularies as string maps, deterministic scoring and
geometry computed inside the interaction plane, and a model-invoked local JSONL journal that is
read back as the re-entry veto (unowned state with a feedback loop). It does not use the typed
calculation plane and is not in the migration contract's tool inventory.

## 7. Live measurements (2026-12-29)

| Run | Calls | ok | refused | HTTP 500 | HTTP 503 | Notes |
|---|---|---|---|---|---|---|
| After D1a | 60 | 44 | 16 | 0 | 0 | ok p50 1799.7 / p95 2800.1 / max 3594.8 ms |
| After D5, before window matured | 40 | 0 | 40 | 0 | 0 | `window_starts_before_segment` (poller had been recreated) |
| Forward route, degraded window | 4 | 0 | 3 | 0 | 0 | 200 typed; one 400 for an unknown operation |
| Forward route, proven window | 4 | 4 | 0 | 0 | 0 | ofi 3.3 s, forward_fit 2.4 s, distribution 3.0 s, forecast 2.4 s |
| `forward_fit` after deadline alignment | 3 | 3 | 0 | 0 | 0 | 4.5 / 3.2 / 5.2 s |

## 8. What Stage 4 still has to prove

1. Gateway leg with a dedicated staging bot token, or an operator decision to add an `api_server`
   toolset entry to the committed profile (the API server runs and authenticates, but the committed
   profile gives that surface no market tools).
2. Same-volume rollback drill and baseline comparison (freshness, probe p95, store load) against
   the Stage 0 tolerances.
3. Operator + market-method-owner sign-off on D1/D2/D5/D7 and the forward surface, including the
   frame version bump (v1 frames are no longer loadable) and the new opt-in flags.
4. Closure of the two failing causal-replay tests and a decision on the forward method (finding 1)
   before any forward operation is treated as a release capability.
5. A staging-only model credential and a staging bot token (D4, gateway leg).
6. Stage 5 (deleting the old runtime) stays out of scope until Stage 4 acceptance.

## 9. Round 2 (2027-01-02) — forward math gates, probability path, Telegram

### Change vectors

| Vector | Files | Contract effect |
|---|---|---|
| Independent-label minimum enforced | `market_calculation/forward.py` | every fit-bearing operation refuses with `insufficient_independent_labels` (required = `MIN_OOS_OBSERVATIONS` = 30) below 30 disjoint out-of-sample labels; method versions `forward-fit/distribution/forecast/terminal-threshold` → v3 |
| Degenerate-fit guard | `market_calculation/forward.py` | `degenerate_fit` refusal when the residual scale is missing, unparsable, below 0.001 ticks, or the fit rank is < 1 |
| Pinned live forward window | `market_calculation/live_tools.py` | horizon `30s`, window `60` minutes (≈36 independent labels); `terminal_threshold` added to the live forward surface; `FORWARD_MIN_INDEPENDENT_LABELS` declared |
| Request-dependent proof range | `runtime/scenario_inputs.py` | the proven range covers the request's own lookback plus one context window (pilot 21 min, forward 61 min) |
| Same-call probability, declared | `market_calculation/hermes_schema.py`, `hermes/plugins/market/__init__.py`, regenerated `scenario_schemas.json` | `market_forward` exposes six operations; `thresholds` is an optional, closed argument accepted only for `terminal_threshold` |
| Test contract updates | `tests/test_stage2b_forward.py`, `tests/test_hermes_scenario.py`, `tests/test_forward_route_disposition.py`, `tests/test_live_success_path.py` | fixtures enlarged to satisfy the enforced minimum; assertions moved from a specific fit status to the calibration-receipt invariant |
| New gate tests | `tests/test_forward_math_gates.py` | 11 tests: label gate on all four fit-bearing operations, degenerate guard (residual floor, unparsable, rank), same-call probability invariants with byte-stable replay, pinned window, proof-lookback derivation, plugin threshold arguments |

### Observed on an adequate fixture (600 s tape, 5 s horizon)

`fit_status: validated`, `validation_status: validated`, prediction interval `model_implied`, and all
eight requested thresholds **withheld** with `reliability_gate_failed` (minimum bin count 0, maximum
bin error 0.08–0.37 against the allowed 0.10). The enforced minimum therefore moves the block from
"fit unvalidated" to "calibration receipt failed", which is the correct place for a probability to be
withheld.

### Telegram

Fresh disposable project `stage4b` (the previous one lost its synthetic secrets). The supplied bot
token is in the staging env only; the gateway reports `Connected to Telegram (polling mode)` with
zero `getUpdates` conflicts. The allowlist is empty, so the gateway denies unknown senders until an
operator id is configured.

## 10. What this run is trying to prove (goal of the current workflow)

The goal of the current run is narrow and deliberate: **prove that the Hermes analyst can reach the
deterministic calculation plane for forward questions and receive honest, gated math — and that the
live route answers typed dispositions instead of errors.**

Concretely, this run proves:

1. **Route disposition.** A registered operation the live route does not admit answers HTTP 200 with
   a typed `refused operation_not_enabled` and its request echoed; an unknown operation still fails
   parsing with HTTP 400. Verified live on `stage4b`.
2. **Independent-label minimum.** No forward fit is admitted with fewer than 30 disjoint
   out-of-sample labels, so a 20-minute forward fit is not admissible at all. Verified by tests and
   by the live refusal code.
3. **Degenerate-fit guard.** A fit whose residual scale is missing, unparsable, below 0.001 ticks, or
   rank-deficient is refused instead of publishing a zero-width band. Verified by tests.
4. **Same-call probability.** Probabilities are returned inside the forward distribution, forecast
   and terminal-threshold results, gated by the calibration receipt. With the enforced minimum the
   fit can validate and the prediction interval is emitted; probabilities stay withheld until the
   receipt passes. Verified on an adequate fixture.
5. **Model comprehension.** The model calls these tools and reports them accurately. Proven on the
   previous candidate (forward math test: validated/unvalidated status, withheld probability, refused
   interval, baseline comparison, stale tick observation all reported correctly). It still has to be
   re-run on this candidate.
6. **Telegram transport.** The supplied bot connects in polling mode with zero `getUpdates`
   conflicts. Interaction is blocked until an operator id is allowlisted.

Explicitly **not** being proven in this run: production cutover, Stage 4 acceptance, baseline
comparison against Stage 0 tolerances, the same-volume rollback drill on this candidate, operator and
method-owner sign-off, and Stage 5 retirement.

## 11. How each change was made (mechanism)

| Change | Mechanism |
|---|---|
| Independent-label gate | `_guard_independent_labels()` in `market_calculation/forward.py`, called from `_estimable_fit()` so it covers `forward_fit`, `forward_distribution`, `forward_forecast` and `terminal_threshold`. It reads `fit.numerical_diagnostics["n_oos_nonoverlapping"]` and raises `insufficient("insufficient_independent_labels", required=MIN_OOS_OBSERVATIONS, available=…, observations=…)`. The threshold is imported from `microstructure/fitting_route_c.py` — one owner, no new constant. Method versions moved to `forward-fit-v3`, `forward-distribution-v3`, `forward-forecast-v3`, `terminal-threshold-v3`. |
| Degenerate-fit guard | `_guard_degenerate()` in the same module. `ForwardFit.resid_std` is a string, so it is parsed to `Decimal` and refused when missing, unparsable, non-finite, below `MIN_RESIDUAL_STD_TICKS = Decimal("0.001")`, or when the fit rank is below 1 — as `insufficient("degenerate_fit", …)` with the floor and diagnostics in the details. |
| Pinned live forward window | `market_calculation/live_tools.py` declares `FORWARD_HORIZON = "30s"`, `FORWARD_WINDOW_MINUTES = 60`, `FORWARD_MIN_INDEPENDENT_LABELS = MIN_OOS_OBSERVATIONS` and `FORWARD_ARGUMENTS` for six operations. The evaluator enforces the pins through `pilot_request_problem()`, refusing drift with `unsupported_horizon`, `unsupported_window` or `unsupported_interval`. The window is derived from the minimum (≈30 % of a window reaches the holdout), not chosen for convenience. |
| Request-dependent proof range | `runtime/scenario_inputs.py` gained `_proof_lookback_ms(request)` = max(pilot 20 min, the request's own declared lookback) + one context window, and `_read_postgres(lookback_ms=…)`. The pilot proves 21 minutes; a forward request proves 61 minutes, so the anchor window can never leave the proof. |
| Same-call probability, model-reachable | The probability machinery already existed (`_Prediction.probability`, `_reliability_design`, `_score_reliability`, `_probability`). It was made reachable by adding `terminal_threshold` to the live forward surface, generating a closed optional `thresholds` argument in `hermes_schema.py`, regenerating `scenario_schemas.json`, and teaching the plugin's `_normalize_typed_args()` to accept `thresholds` only for that operation (otherwise `unknown_scenario_argument`, malformed → `invalid_thresholds`). |
| Route disposition | `commands/scenario_server.py` now answers a registered-but-unadmitted operation with `input_problem(typed, "refused", "operation_not_enabled")` at HTTP 200 instead of a 400 validation error, and gates the forward family behind `SCENARIO_FORWARD_ENABLED`. `/health` advertises the admitted inventory. |
| Contract-test updates | `tests/test_stage2b_forward.py` fixtures were enlarged (600 s; 7,200 s with `lookback_minutes=120` for the 60 s bridge case) so the enforced minimum is satisfiable, and the threshold test now asserts the calibration-receipt invariant instead of a specific fit status. `tests/test_hermes_scenario.py` pins the three-tool inventory and the optional `thresholds` argument. `tests/test_live_success_path.py` follows the new `_read_postgres(lookback_ms=…)` signature. |
| New gate tests | `tests/test_forward_math_gates.py` — 11 tests over the label gate on all four fit-bearing operations, the degenerate guard (floor, unparsable, rank), same-call probability invariants with byte-stable replay at the maximum threshold count, the pinned window, the proof-lookback derivation and the plugin's threshold arguments. |

## 12. Current state and how to resume

* **Repository.** Every change above is uncommitted. The working tree also carries a concurrent
  session's edits (`market_calculation/impact.py`, `microstructure/fitting_route_c.py`,
  `trade_flow.py`, `scenario_flow.py`, `tick.py`, several documents) and two failing
  `tests/test_causal_forward_replay.py` tests that belong to that work — proven not to be mine by
  re-running them on a pristine `HEAD` checkout with only my files applied.
* **Suite.** 1612 passed, 3 skipped, 1098 subtests, 2 failed (the two above).
* **Runtime.** The `stage4b` staging project was torn down externally: containers removed, while the
  volumes, the built images and `/tmp/stage4b` (env, synthetic secrets, wrapper) survived. Restart
  with `/tmp/stage4b/stage33.sh up -d`. Capture restarts with it, so the pilot needs about 21 minutes
  and the forward surface about 61 minutes of **continuous** capture before a live `ok` can appear —
  and the machine must stay awake, because the compose services use `restart: no`.
* **Telegram.** The bot token exists only in the staging env file. The gateway connected in polling
  mode with zero conflicts; the allowlist is empty, so an operator id is required before the bot will
  answer anyone.

## 13. Status addendum (2027-01-02, after §12 was written)

§12 describes the tree at the moment it was written. The points below record
what changed afterwards, so the section above is read as a point-in-time
snapshot rather than as current state.

* **§12 "Repository" is now stale.** The changes described in §9–§11 are no
  longer uncommitted. They were committed in six batches on `main`:

  | Commit | Subject |
  |---|---|
  | `77e264c` | feat(calc): give book depth and quote notional a single owner |
  | `deb4098` | refactor(calc): bind the fit identity to the scored queue flows and refuse ineligible evidence |
  | `defa9a1` | feat(calc): admit a forward fit only on independent labels and refuse a degenerate one |
  | `498da89` | fix(scenario): bound the live calculation window by the proven exchange time |
  | `383c5cc` | feat(hermes): expose the forward surface behind its own opt-in flag |
  | `25e6968` | docs(accuracy): name the revised methods, the replay boundary and the recompute need |

  The concurrent session's own slice (`8b4319c`, trimming the interaction
  plane and retiring the dead runtime/command surfaces) was committed
  separately and is not part of the six.
* **The two failing `tests/test_causal_forward_replay.py` tests are closed.**
  The cause was identified and was not the forward math: the offline replay
  computed the interval prefix under the *ambient* decimal context while the
  production forward population used the canonical `ARITHMETIC` context, so
  the same tape published two different `ad_10s` values under one shared
  definition version, and the new frozen replay-window refusal rejected the
  reversed-tape case because the test derived its window from the tape order
  rather than declaring a time range. The offline path now computes under the
  canonical context, and the test pins the value against that named context
  and declares the window as the span of the events' exchange times. A new
  test pins that the published feature values do not change with the ambient
  context; it fails against the previous implementation.
* **Suite.** The tree at `25e6968` runs 1600 passed, 3 skipped, 1095
  subtests, with no failures. Each of the six commits was verified
  independently green, so no batch leaves a broken intermediate state.
* **Method boundaries.** The revised methods, the recompute boundary and the
  version transitions are now owned by
  [docs/CALCULATION_ACCURACY.md](../../CALCULATION_ACCURACY.md).
* **Still open, unchanged by the commits above:** §8 item 3 (operator and
  method-owner sign-off), §8 item 4's remaining half — the forward method
  decision on finding 1 — §8 item 5 (a staging-only model credential and bot
  token) and §8 item 2 (the same-volume rollback drill). The forward surface
  is not admitted live; its flags default to false.
