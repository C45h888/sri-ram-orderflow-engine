# Phase 3-4 — 34-0 scope and ownership record

**Release:** `hermes-stage34-20261224134310`  
**Recorded:** 2026-12-24T13:49:54.227966+00:00  
**Closed:** 2026-12-24T16:08:46.863123+00:00  
**Candidate:** `570c2b500f18d9ec4ff7b606491634a6bc7cccb0` (dirty: true)  
**Status:** scope_frozen_closed_by_user_direction  
**Versions frozen from live response:** `ofi-exceedance-v2` / `offline-fixture-v2` / `capture-continuity-v2`.

## Approved pilot (frozen)

| Field | Value |
|---|---|
| Operation | `ofi_exceedance` |
| Scope | `SOLUSDT` / `futures` |
| Horizon / interval | `15m` / `10s` |
| Fit / distribution window | `20m` / `20m` |
| Surfaces | hermes_cli, authorized_telegram |
| Method / policy | `ofi-exceedance-v2` / `offline-fixture-v2` |
| Continuity policy | `capture-continuity-v2` |

## Explicitly not enabled

- Operations: `ofi_intervals`, `average_depth`, `observations`, `fit_evidence`, `price_impact_fit`, `depth_scaling_fit`, `impact_diagnostic`, `forward_features`, `forward_pairs`, `forward_fit`, `forward_distribution`, `forward_forecast`, `terminal_threshold`, `midpoint_target`, `absorption_events`, `wall_events`, `flow_response_comparison`, `hypothesis_test`, `skill_decay`, `discipline_audit`
- Horizons: `1h`, `4h`
- Intervals: `15s`, `30s`
- Windows: any fit/distribution window other than 20m/20m
- Capabilities: `terminal_threshold`, `midpoint_target`, `market_diagnostics`, `route_b`, `4h_midpoint`, `compute_fallback`, `new_scenario_operations`, `production_deployment`, `stage_4_cutover`, `stage_5_ooagent_retirement`

## Ownership / sign-off

- Release owner: C45h888 (repo operator), authorized by direct user instruction on 2026-12-24.
- Market-method owner: C45h888 (user-authorized), recorded from the same user directive.
- This record does not authorize production deployment, Stage 4 cutover or Stage 5 OOAgent retirement.
- Code validation: full suite 2223 passed, 3 skipped, 345 subtests passed; schema drift check passed; fixture validation suite passed.
