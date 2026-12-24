# Hermes Phase 3-4 — 34-0 scope and 34-1 fixture evidence

Release: `hermes-stage34-20261224134310` · recorded 2026-12-24 UTC · candidate git `570c2b500f18d9ec4ff7b606491634a6bc7cccb0` (dirty at capture: yes).

## Contents

- `SCOPE.md` / `scope.json` — 34-0 frozen approved pilot, live-response versions, explicit not-enabled list, and user-directed role sign-off.
- `preflight.json` — four-overlay disposable staging preflight (passed).
- `images.json` — exact image IDs, digests, platforms and Hermes base label.
- `capture_evidence.json` — live capture segment counts and open-segment proof context at the OK fixture.
- `fixtures/manifest.json` — 34-1 release-matrix fixture dispositions and expected/observed matching.
- `fixtures/validation.json` — invariant checks for the OK result, request identity, coverage, expiry, handler delivery label, refusal dispositions and no-compute-fallback.
- `code_validation.json` — full-suite/schema/fixture/diagnostics/deadline code validation at closure.
- `fixtures/*.json` — versioned request/response fixtures:
  - live `ok`: `ok_live.json`, `hermes_handler_ok.json`;
  - refusals/insufficient: `refused_capture_segment_missing.json` (2026-12-23 staging record),
    `refused_live_continuity_unproved_early.json`, `refused_capture_status_stale.json`,
    `refused_capture_not_running.json`, `insufficient_insufficient_windows.json`,
    `refused_unsupported_horizon.json`, `refused_symbol_not_captured.json`,
    `refused_unsupported_window.json`, `refused_unsupported_interval.json`;
  - pinned Hermes handler refusal proof: `hermes_handler_refusal_early.json`.
- `shell-check-no-model.log` — pinned Hermes artifact/profile check on this candidate.

## Open items (not silently marked complete)

- 34-0 scope and user-directed role sign-off are recorded in `scope.json` per the user's 2026-12-24 close instruction (not an independent external signature).
- 34-1 fixture matrix is captured; an actual model-path (CLI and authorized Telegram) live `ok` proof needs a staging-only model credential and, for Telegram, a separate staging bot token/allowed operator ID. No production `.env` credential was used.
- Recovered/closed workflow additions: coverage boundary anchoring to the last proven quote, four opt-in tape diagnostics over the shared service with independent service/Hermes flags, generated schema + Hermes clients, and the server-side request deadline/cancellation path.
- 34-2 measurements/evidence, 34-3 failure-matrix execution, 34-4 rollback/rotation and 34-5 final sign-off remain open; no production cutover is authorized.
