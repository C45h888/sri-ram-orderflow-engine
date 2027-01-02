# Calculation Accuracy — revised methods, replay boundary, compatibility

Status: **CURRENT (2027-01-02).** This file is the single source of truth for
which calculation methods were revised, what the revision changes, and where
the replay/compute boundary now sits. When a stage or plan document describes
a method, this file wins on the *method*; the owning module wins on the
*formula*. Older documents are kept for provenance and must point here instead
of restating the method.

Scope: the deterministic calculation plane
(`market_service/microstructure/`, `market_service/calculations/`,
`market_service/market_calculation/`) and the operator fit-evidence command.
It does **not** own runtime admission, tool inventory or worker publication —
those belong to [runtime conformity](RUNTIME_CONFORMITY.md), the
[hermes migration contract](HERMES_MIGRATION_CONTRACT.md) and the
[plane governance spec](PLANE_GOVERNANCE_SPEC.md).

## 1. Revised methods (version transitions)

Every transition below is a change to a published method version, so the
version tag changed in the same change. Historic evidence tagged with the older
version stays exactly readable; it is **not** comparable with recomputed
evidence (§3).

| Method / policy version | Before | After | What changed | Owner |
|---|---|---|---|---|
| `price-impact-fit` | `price-impact-fit-v1` | `price-impact-fit-v2` | Route A's fit identity now binds the scored queue-only flows alongside the closed intervals, so an identical total flow can no longer conceal a different sensitivity fit. Non-finite contributions and a non-`Decimal` tick size are refused. | `market_service/microstructure/fitting_route_a.py`, `market_service/market_calculation/impact.py` |
| operator fit evidence | `operator-fit-v1` | `operator-fit-v2` | The published evidence ID binds the same queue-flow configuration, so two evidence documents with equal total flow no longer share an ID. | `market_service/commands/fit_evidence.py` |
| `forward_fit` | `forward-fit-v2` | `forward-fit-v3` | Admitted only with at least 30 **disjoint** out-of-sample labels, and refused when the fit is numerically degenerate. | `market_service/market_calculation/forward.py` |
| `forward_distribution` | `forward-distribution-v2` | `forward-distribution-v3` | Same two gates; the distribution inherits the fit's admissibility. | `market_service/market_calculation/forward.py` |
| `forward_forecast` | `forward-forecast-v2` | `forward-forecast-v3` | Same two gates on the composite forecast. | `market_service/market_calculation/forward.py` |
| `terminal_threshold` | `terminal-threshold-v2` | `terminal-threshold-v3` | Same two gates; a probability is still released only against a matching calibration receipt. | `market_service/market_calculation/forward.py` |

Unchanged and still owned by their modules: `ofi-exceedance-v3`
(`microstructure/scenario_flow.py`), `ofi-queue-sensitivity-v2`
(`microstructure/fitting_route_a.py`), `fwd-scenario-v2` and the feature
definition versions in `microstructure/fitting_route_c.py`.

## 2. The two forward-fit gates

Both gates are refusals, not adjustments. A refused fit publishes no number,
and a refusal is evidence rather than a retry trigger.

1. **Independent-label minimum.** A forward fit is admissible only with at
   least `MIN_OOS_OBSERVATIONS` (30) *disjoint* out-of-sample labels. The
   overlapping-anchor `observations` count is not evidence: it inflates with
   anchor density while the holdout stays small. The live window is pinned at
   60 minutes at the native 30s horizon because a 20-minute window cannot
   reach the minimum — the window is derived from the gate, not chosen for
   convenience. See `market_service/market_calculation/live_tools.py` and
   `market_service/microstructure/fitting_route_c.py`.
2. **Degenerate-fit refusal.** A residual scale below `MIN_RESIDUAL_STD_TICKS`
   (0.001 tick) or a rank-deficient design is refused. Such a fit would
   publish a zero-width prediction band and an exact probability, which reads
   as certainty the grid cannot observe.

These close findings 2–4 of the Stage 4 rehearsal evidence
([`docs/artifacts/hermes-stage4-fixes-20261229/fix_and_assessment.md`](artifacts/hermes-stage4-fixes-20261229/fix_and_assessment.md)).
Finding 1 of that bundle — the forward OLS fit not beating the no-change
baseline out of sample on live tape — is **not** closed by these gates. It
remains a method decision for the owner of the forward model; the runtime
correctly marks such fits `unvalidated` and withholds probability.

## 3. Compatibility and the recompute boundary

- **Historical evidence is never silently mixed.** A fit or evidence document
  produced under an older method version stays readable under its own tag.
  Comparing it with a recomputed artifact is only valid after recomputing
  from the original tape, because the identity binds values that the revised
  method changed.
- **Recompute required** for: `price-impact-fit` (v1 → v2) and operator fit
  evidence (`operator-fit-v1` → `operator-fit-v2`), where the identity now
  binds the queue-flow configuration; and for every forward artifact
  (`forward-*-v2` → `forward-*-v3`), where admissibility now depends on the
  disjoint-label count.
- **No recompute required** for the feature definition versions: the revised
  arithmetic makes the offline replay agree with the value the production
  forward population already published, so the definition did not change
  meaning (§4).

## 4. The replay/compute boundary

One feature vector, one value. Two code paths used to build it:

- the **production** forward population
  (`market_service/market_calculation/forward_population.py`), which computes
  the interval prefix under the canonical `ARITHMETIC` context
  (`microstructure/fitting_common.py`, precision 50);
- the **offline** replay (`market_service/microstructure/fitting_route_c.py`),
  which computed the same prefix under the caller's *ambient* decimal
  context.

Because the mean depth is a division, the two paths published different
`ad_10s` values for the same tape under one shared definition version
(`event_mean_best_bid_ask_prefix_reset_v2`). The offline path now computes
under the same canonical context, so the published value is the production
value and no longer depends on the caller's ambient precision. This is a
correction of a divergent path, not a change of meaning, so the definition
version is unchanged.

The offline replay also tightened its admission, and these are refusals:

- a feature quote must belong to the same market as the vector and must not
  be later than the exchange-time anchor;
- feature inputs must be finite `Decimal` (a `float` is refused, never
  coerced);
- a replay tape must belong to one market and must not contain a transition
  whose previous quote is later than its current quote;
- a replay window is a declared time range: an inverted window, or an event
  outside it, is refused;
- an inadmissible feature vector is no longer silently dropped from the
  replay — it is an error.

## 5. Depth and notional ownership

`market_service/microstructure/book_depth.py` (`BookDepth`) is the single
owner of quantity and quote notional over a price interval on one book side.
The substrate reductions in `market_service/calculations/substrates/`
(`density.py`, `ladders.py`, `delta.py`, `migration.py`, `tiers.py`) consume
it instead of re-deriving band totals, half-open zone assignment or
cumulative ladders. The reductions convert to `float` only at their public
boundary; the arithmetic itself is `Decimal` under the canonical context.

## 6. Qualification status

Code complete and test complete for this change set. Docker qualification and
live admission are separate states and are reported separately in the change
description; the Stage 4 rehearsal evidence above is **staging only** — no
production deployment, no Stage 4 cutover, no live admission of the forward
surface.

The forward surface is admitted only behind its own opt-in flags
(`SCENARIO_FORWARD_ENABLED` on the service, `MARKET_FORWARD_ENABLED` on the
plugin). The flags default to false. Admitting it live, and the release
qualification it still needs, are operator decisions.
