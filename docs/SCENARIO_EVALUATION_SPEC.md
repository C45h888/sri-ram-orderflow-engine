# Scenario Evaluation Spec — Phases 1 + 2

**Source status** — Section 1.1 describes the current calculation. The older
phase and invocation notes document the legacy integration. Current transport
and admission are governed by [runtime conformity](RUNTIME_CONFORMITY.md).
The [accuracy review](CALCULATION_ACCURACY.md) records the method change.

Interaction plane question: **"according to the statistical inference model,
is it possible for price to hit X?"**

**Empirical OFI exceedance** measures the fraction of observed horizon-length
flow sums reaching the fitted requirement. Overlapping samples are dependent.
This statistic alone cannot establish the probability of a future price touch.

Horizon rule (frozen): the OFI distribution is built at the **question's
horizon** — `15m | 1h | 4h` (default `1h`). A 10s distribution is rejected
by design: required flow for a real target always sits far outside 10s
flow, collapsing every answer to "0%". Horizons arrive via `--horizon`;
`--target` carries the price. Both ride the existing `task` threading
pattern — no new invocation model.

Scale assumption (stated, not smuggled): β is fitted per base interval
(10/15/30s) and applied linearly over the horizon —
`Δ_req = n·α + β·OFI_total`, `n = horizon / interval_seconds`.
Impact scale-invariance is an *assumption*, recorded on every output and
as a standing limitation. Challenging it is future work, not this change.

---

## Phase 1 — Deterministic backbone (no LLM, no prompt changes)

### 1.1 Scenario calculation in `microstructure/scenario_flow.py`

```python
def evaluate_scenario(
    target_price: Decimal,
    current_price: Decimal,
    tick_size: Decimal,
    price_fit: PriceImpactFit,          # fitted α/β/SE + status
    intervals: list[OFIInterval],
    *,
    interval_seconds: int,              # 10 | 15 | 30
    horizon: str,                       # "15m" | "1h" | "4h"
    depth_fit: DepthScalingFit | None = None,
    average_depth: Decimal | None = None,
) -> dict[str, Any]
```

Computation (all Decimal, all outputs stringified per repo convention):

1. Require a usable primary tick fit for the same market, tick size and base
   interval. Target and current price must be finite and positive.
2. Compute signed `delta_req_ticks = (target − current) / tick`. An equal
   target refuses. The sign determines the requested direction.
3. Divide the runtime horizon width by the interval width exactly to get
   `n`. Refuse a partial base interval.
4. Compute `drift = n · α` and `required_ofi = (delta_req_ticks − drift) / β`.
   The existing near-zero gate refuses an unidentifiable requirement.
5. Slide by one interval at a time. Each scored window needs `n` contiguous,
   nonempty, aligned exact-feed buckets. Missing time or degraded evidence
   breaks the run. Count rejected candidates separately. Refuse fewer than
   30 usable windows or more than 50,000 supplied intervals. The cap applies
   before any reduction. No truncation or invented zero-flow buckets.
6. Compare each sum directly with the published Decimal requirement.
   Count equality. Use `sum ≥ required_ofi` if the signs of the requested
   move and β agree, otherwise use `sum ≤ required_ofi`. Divide hits by
   usable windows. Remultiplying by a rounded β can lose equality.
7. Score `β ± 1.96 · SE` on the identical population. Sort the two requirement
   endpoints and the two rate endpoints separately. Withhold ranges if the
   error is missing or the interval crosses or approaches zero.
8. Route B uses the same comparison and the shared `depth_slope` calculation
   in `fitting_route_b.py`. Only a compatible current fit and positive
   observed depth can supply `c · AD^(−λ)`. Unavailable Route B leaves
   the usable Route A result intact.
9. The legacy return includes the signed requirement, direction, counts,
   empirical rate, sensitivity, route diagnostics, fit identity and scale
   assumption. Domain refusals raise `ValueError`. The typed evaluator in
   `market_calculation/ofi_exceedance.py` owns its response and refusal
   mapping. Both paths use the same rolling sums, hit count and band logic.

### 1.2 `dispatch_calc_scenario_evaluate()` (`inference/dispatch.py`)

```python
async def dispatch_calc_scenario_evaluate(
    store, symbol, venue, *,
    target_price: Any, horizon: str = "1h",
    interval_seconds: int = 10, window_minutes: int = 30,
    tick_size: str = "0.01", postgres=None,
) -> tuple[dict | None, dict]
```

- Scope-validate via `CAPABILITIES["calc.scenario.evaluate"]`.
- Fits via existing `_tool_fit_beta` (same `window_minutes` fit window —
  the *fit* window stays 15/30/60m; only the *distribution* horizon is
  15m/1h/4h).
- Intervals via the established replay pattern (`read_microstructure_events`
  → `replay_events_from_payloads` → `replay_intervals`).
- Current price resolved **inside the tool**: `read_paths.read_live_price`
  (LIVE projections only — TTL-bounded derivatives cache
  `futures.funding.mark_price`, then microstructure evidence
  `mark_price|last_price|mid_price`, then the venue-scoped book mid); all
  absent/unparseable → refused `no_market_price`. Winning source recorded on
  `price_source`. The collated plane is NOT a price source (it has no
  writer). The agent never supplies prices (NEVER-recompute rule).
- `horizon` validated against the frozen set; `target_price` parsed to
  Decimal or refused.
- Returns `(result, capability_log_entry(...))` with
  `ofi_source`-style provenance (`scenario_arg` target, price source named).

### 1.3 Registry (4 touchpoints, existing convention)

- `capability.py`: `CAPABILITIES["calc.scenario.evaluate"]` (bounded
  symbols/venues = `_INITIAL_*`, description names the refusal discipline).
- `dispatch.py`: `TOOL_NAMES["calc.scenario.evaluate"]`,
  `TOOL_PHASE[...] = "P5"`, `execute_tool` branch forwarding
  `target_price/horizon/interval_seconds/window_minutes/tick_size`.
- No `_normalize_tool_name` change (dotted canonical name, same as peers).

### 1.4 Phase 1 tests (all LLM-free)

- Pure math: upside + downside hand-computed cases; band ordering with
  negative β; `beta_zero` guard; zero-delta / bad-horizon refusals.
- Windows: usable/degraded counting, `< 30` refusal, rolling-sum correctness
  on a synthetic series.
- Dispatch (fake store): `no_market_price`, `insufficient_fit`,
  unparseable-target refusals; registry resolves + phase is P5.

---

## Phase 2 — Invocation plumbing (state echo only, no semantics)

No `_output_format`, validator, or guidance changes — those are Phase 3.
Phase 2 makes `--target/--horizon` reach `deterministic_state` and
byte-identical behaviour without them.

- `harness.py`: `--target <price>` (Decimal-parsed, `> 0`) +
  `--horizon {15m,1h,4h}` (default `1h`); both require `--inference
  --inference-force` (same gate as `--task`); passed as
  `scenario={"target_price": ..., "horizon": ...}`.
- `nooa_cli_ext.py` `inference run`: same two options, same threading.
- `inference_runner.run_inference_once(..., scenario=None)`: forwards to
  `acquire_manual_wake` (echo on manual predicates) and
  `run_cycle(scenario=...)`.
- `engine.run_cycle(..., scenario=None)`: persists
  `deterministic_state["scenario"]`, echoes a `SCENARIO:` block in the TASK
  prompt section, records on the wake capability detail + `cycle_meta`
  (including the gate-refused early return, per the `task` precedent).
- Tests: CLI parse (valid/invalid horizon, non-numeric target),
  threading (scenario echo in state/meta/detail), target-less parity
  (no scenario keys, validator untouched).

## Phase 3 — Agent semantics (INTEGRATED)

- `_output_format` carries the `scenario{...}` contract key (required at
  final only when a SCENARIO block was given); P5 tool list names
  `calc.scenario.evaluate`.
- `_validate_final_turn(parsed, coverage, scenario=None)`: conditional
  clause — complete scenario block (verdict/probability/requirement
  fields), `calc.scenario.evaluate → …` evidence root, and non-empty H0+H1
  reachability pair. Target-less cycles unchanged.
- `_scenario_verdict(tool_result, capability_log, gate, reasons)`: band-edge
  rule (max-edge 0 → invalidated, min-edge ≥ 0.5 → validated, else
  inconclusive), provisional ceiling with reason-carried read, refusals and
  missing evaluations → inconclusive with cause named. Scenario cycles take
  their `hypothesis_verdict` from this helper; all other cycles keep the
  gate mapping byte-identical.
- Steering: per-cycle P5 suffix naming the exact target/horizon args +
  repair-prompt scenario line when unevaluated + scenario reminder beside
  the task reminder.
- `interpretation["scenario"]` persisted (JSON column, no migration).
- Tests: 10 semantics units (validator × 4, verdict × 6) in
  `tests/test_scenario.py::ScenarioSemanticsTests`.

## Explicitly deferred (live-fire + beyond)

P5 guidance + `_output_format` `scenario{...}` block, `_validate_final_turn`
scenario clause (conditional on scenario presence), H0/H1 reachability
framing, verdict mapping, multi-interval horizon compounding, per-symbol
tick registry, docs + live-fire.
