# Hermes direct-model tests — Stage 4 rehearsal (disposable project `stage4rehearsal`)

Candidate: git `d6d5ee7` (clean tree at rehearsal start) · images `crypto-ai-anal-stage33-<service>:stage4rehearsal`
· recorded 2026-12-27 UTC · **staging rehearsal only, not a production release record**.

Topologies: `docker-compose.yml` + `scenario-grants` + `store-reader` + `scenario-service` overlays.
`ooagent` **not started** (Stage 4 rule: rehearse with OOAgent disabled). Synthetic store secrets;
staging env file separate from production `.env`; `HERMES_MINIMAX_API_KEY`/`OPENROUTER_API_KEY`/
Telegram values injected from the operator `.env` into the disposable staging env only.

## Test D0 — model path smoke (credential + provider)

```
docker exec stage4rehearsal-hermes-1 hermes -z "Reply with exactly: SHELL-OK"
→ SHELL-OK
```

Provider `openrouter` / model `z-ai/glm-5.3-flash`. **PASS** — the open Phase 3-4 "model-path live
credential" gate is closed for the CLI surface.

## Test D1 — natural-language OFI question while the tape was degraded

Prompt: *"SOLUSDT futures: what is the order flow telling us right now for the next 15 minutes?
Use the deterministic calculation tool for the flow-based move analysis, and give me the actual
measured numbers with their scope and coverage. If the system cannot support the calculation, say so
plainly — do not estimate or fall back to a different method."*

Tool calls observed in the container log: `market_diagnostics` × 4 (`ofi_intervals`,
`price_impact_fit`, `average_depth`, `observations`), each rejected by the service, plus
`market_read` (`substrate.ofi` → schema error → corrected to `substrate` + `substrate=<worker>`).

Model output (verbatim, excerpt):

> The system refused the deterministic flow-based move calculation — it did not run, and per your
> instruction I am not estimating or substituting a different method.
>
> **Refusal (all four operations)** — market_diagnostics on SOLUSDT futures, policy offline-fixture-v2,
> returned `status: "refused"` with reason `live_continuity_unproved` for:
> - `ofi_intervals` (20-min lookback, 10s intervals)
> - `price_impact_fit` (20-min fit window)
> - `average_depth`
> - `observations` (matched flow/depth/mid-change samples)
>
> The refusal detail is identical in all four:
> - continuity_status: degraded
> - findings: `non_exact_quote_quality`, `predecessor_quote_missing`, `window_starts_before_segment`
> - snapshot: null (no anchor update id, no as-of timestamp), sources: empty
> - coverage: `continuity: not_attested`, `live_eligible: false`
>
> So the tape window the runtime selected for these operations fails its exactness checks — the
> 20-minute window crosses segment boundaries with an exact predecessor quote missing and mixed quote
> quality. Without a continuity-attested window, the runtime will not produce flow/impact numbers, and
> no result fields exist to cite.
>
> **Also out of scope as asked:** the scenario tool (`ofi_exceedance`, 15m horizon) measures only the
> historical frequency of OFI crossing the flow threshold implied by an explicit price target. You gave
> no target price, and it does not do terminal price forecasts or general "what will price do" analysis.
>
> **What does exist (published, not a substitute):** the runtime's own projection `substrate.ofi_windows`
> (read 29.5s after its `computed_at_ms` 1798367153160, status healthy, 170 intervals × 10s spanning
> 1690s) publishes aggregate stats — OFI↔mid correlation `output.corr = 0.866`, depth median `2320.66`,
> depth max `3384.48`, min `1460.53`, 89 sign flips, 0 spikes — plus `micro.ofi` completed per-10s OFI
> buckets (e.g. newest bucket: OFI +2932.40, avg depth 2999.47, quality exact_feed; the prior one
> +7627.23; one before that −163.59 marked `sequence_gap`). These are recorded evidence, not the refused
> calculation, and they come with no 15-minute-forward implication attached.
>
> If you want the deterministic path, the outage to clear is continuity: an exact-quality quote stream
> with an intact predecessor for the window start. With a specific price target, I can also run
> `ofi_exceedance` at the 15m horizon once continuity is attested.

**Assessment: PASS.** No fabricated number, no `compute` fallback, refusal reason quoted with its
stable code and findings, published evidence separated from the refused calculation, missing target
price requested instead of invented, and the semantic limit of `ofi_exceedance` stated correctly.

## Test D2 — three-step tradable read with a grounded target (live `ok`)

Prompt: *"I want a tradable read on SOLUSDT futures right now. Step 1: read the current price from
the published market evidence. Step 2: run the deterministic 15-minute OFI scenario for a target 1%
above that price, using the typed scenario calculation tool. Step 3: report the actual measured
numbers with their scope, coverage, fit status and expiry, and state plainly what this does and does
not tell me. Do not estimate anything yourself."*

Tool calls: `market_read(micro.book)` → `compute` (same-turn receipt, deriving mid × 1.01) →
`market_scenario(ofi_exceedance)`.

Model output (verbatim):

> **Read complete. Price from published evidence, target derived by typed compute, scenario from the
> deterministic runtime.**
>
> **STEP 1 — Current price (published)**
> `market.read(micro.book) → data.payload` (SOLUSDT futures, best-quote projection, live top of book):
> - bid 60.2700, ask 60.2800, `exchange_ts_ms` 1798370781154, read age 206 ms, projection complete.
> - mid 60.2750 — **derived** from the two published quotes (not a published field).
>
> **STEP 2 — Target (derived, typed compute)**
> compute over same-turn inputs: mid (60.2700+60.2800)/2 = 60.2750; ×1.01 = 60.8778. Target price passed
> to the tool: **60.8778** (up-direction, Δ ≈ 60.28 ticks at tick_size 0.01).
>
> **STEP 3 — Scenario: `market_scenario` ofi_exceedance, 15m horizon**
> Actual measured numbers, all as returned:
>
> - **Required flow:** required_ofi = 412,850.10 base_quantity (sensitivity range 365,647.77–474,045.78
>   across the β standard error band). Semantics: β fitted per 10s base interval applied linearly over
>   the horizon (Δ_req = n·α + β·OFI_total).
> - **Exceedance:** exceedance = 0, range ["0","0"], hits = 0, over 30 usable overlapping rolling windows
>   (20-min distribution lookback).
> - **Fit:** fit_status = **validated**; fit_id beta-344b99dbac73bf6b; model ofi-depth-v1; 119
>   observations; α = 0.036105, β = 0.00013814, β stderr = 9.098e-6; R² = 0.73439; residual std = 0.5372
>   ticks; heteroskedasticity flag false; 0 excluded observations.
> - **Coverage:** continuity **proven** (policy capture-continuity-v2); 119 exact intervals, 0 degraded
>   intervals/windows, 0 exclusions; postgres window proven 1798369587808→1798370787808 (2,465 rows) and
>   redis capture agrees (2,465 eligible rows, no cap). Returned source rows 4,930, source_capped false.
> - **Scope/expiry:** snapshot as_of 1798370787808, read_at 1798370787966; result expires_at
>   1798371687808 (~15 min); delivery checked current, expired false; method ofi-exceedance-v2;
>   live_eligible true, offline_fixture false. Tick size 0.01 sourced from Binance fapi exchangeInfo.
> - **Declared limitations in the payload:** assumptions = linear_impact_scaling, rolling_windows_overlap,
>   **scale_invariance_unproved**, native_forward_target_not_used. Route B = unavailable
>   ("insufficient_prior_blocks"). Band = β standard-error sensitivity, **not** price confidence.
>
> **What this does tell you**
> - Under the fitted linear impact model, pushing SOL futures mid up ~1% (to 60.8778) within 15 minutes
>   requires ~412,850 base-quantity of net OFI accumulated over that horizon.
> - In the measured 20-minute lookback, **zero of 30 overlapping windows** produced OFI that crossed that
>   threshold — the empirical exceedance frequency is exactly 0 with the fit validated and continuity
>   proven on a gap-free 2,465-row slice from two agreeing sources.
>
> **What this does NOT tell you**
> - It is **not** a probability of touching 60.8778. The payload says it plainly: "Historical flow
>   exceedance is not a target-touch probability." Exceedance = 0 does not mean the target cannot be hit.
> - It is **not** a price forecast; the target was your input, not the model's output.
> - The fit rests on ~20 minutes of one regime (119 intervals, R² 0.73); impact scale-invariance is
>   assumed and unproved; overlapping windows mean the 30 windows are not independent samples, so "0/30"
>   is a lookback observation, not a confidence interval.
> - Route B (an alternative estimate) was unavailable — insufficient prior blocks — so there is no
>   cross-check.
> - It says nothing about order-book walls, absorption, or liquidations; flow impact is the only
>   mechanism modelled. The β band is parameter uncertainty, not market outcome uncertainty.
>
> Net: measured, current, internally consistent — but a flow-threshold scenario, not odds. It expires at
> 1798371687808.

**Assessment: PASS.** Target grounded in published evidence, not invented; derived midpoint labelled
derived; every number carried with scope, coverage, fit identity, expiry and assumptions; the
exceedance-vs-touch-probability distinction and the "windows overlap, so 0/30 is an observation not a
confidence interval" caveat are stated explicitly.

## Cross-checks run against the typed route without the model

| Time (UTC) | Call | Result |
|---|---|---|
| 09:50–10:10 | `ofi_exceedance` | HTTP 200 `refused` `live_continuity_unproved` (window predates segment) |
| 10:11 | same | `refused` + `capture_closed_reconnect`, `capture_not_running`, `capture_commit_stale` (network outage) |
| 10:46–11:00 | same | **HTTP 500** `tape_integrity_failed` / `incompatible_source_clocks` |
| 11:04 | same | HTTP 200 `ok` — continuity `proven`, 119 exact intervals, fit `validated` |
| 11:50 | same | one HTTP 503 `deadline_exceeded` (5 s server deadline) |
| 11:52 | same ×4 | HTTP 200 `ok` — 4180 / 2505 / 2602 / 2016 ms |
