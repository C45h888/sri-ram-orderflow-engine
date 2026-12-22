"""Offline forward diagnostics; no statistical inference or execution authority."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, ClassVar, Literal

from market_service.microstructure.contracts import (
    FEATURE_VECTOR_VERSION, FORWARD_MODEL_VERSION, ForwardFit, ForwardObservation,
)
from market_service.microstructure.discipline import DISCIPLINE_CHECKLIST, DISCIPLINE_VERSION
from market_service.microstructure.fitting_common import MIN_OBSERVATIONS
from market_service.microstructure.fitting_route_c import (
    MIN_OOS_OBSERVATIONS, OOS_SPLIT_METHOD, feature_schema_hash, verified_oos_pairs,
)
from market_service.microstructure.hypothesis import test_hypothesis as describe_mean_x
from market_service.runtime.horizons import NATIVE_HORIZONS_MS

from .contracts import (
    InvalidRequest, ScopedRequest, choice, decimal_text, integer, request_fields, token,
)
from .forward_population import (
    DEFAULT_LOOKBACK_MINUTES, LABEL_VERSION, MAX_FORWARD_ROWS, MAX_LOOKBACK_MINUTES,
    ForwardPopulation, build_forward_population, digest,
)
from .operation import Operation, RunContext, insufficient

HypothesisName = Literal["positive_mean_at_mean_x", "negative_mean_at_mean_x"]
Adjustment = Literal["bonferroni", "none"]
_HYPOTHESES: dict[HypothesisName, tuple[str, str]] = {
    "positive_mean_at_mean_x": ("lte", "gt"),
    "negative_mean_at_mean_x": ("gte", "lt"),
}
_COMPARISON_TEXT = {"lte": "<=", "gt": ">", "gte": ">=", "lt": "<"}


@dataclass(frozen=True, slots=True)
class HypothesisTestRequest(ScopedRequest):
    operation: ClassVar[str] = "hypothesis_test"
    horizon: str
    hypothesis: HypothesisName
    hypothesis_id: str
    family_id: str
    lookback_minutes: int = DEFAULT_LOOKBACK_MINUTES
    m_tests: int = 1
    adjustment: Adjustment = "bonferroni"

    @property
    def horizon_ms(self) -> int:
        return NATIVE_HORIZONS_MS[self.horizon]


@dataclass(frozen=True, slots=True)
class SkillDecayRequest(ScopedRequest):
    operation: ClassVar[str] = "skill_decay"
    lookback_minutes: int = DEFAULT_LOOKBACK_MINUTES


@dataclass(frozen=True, slots=True)
class DisciplineAuditRequest(ScopedRequest):
    operation: ClassVar[str] = "discipline_audit"
    lookback_minutes: int = DEFAULT_LOOKBACK_MINUTES


def _lookback(fields: dict[str, Any]) -> int:
    return integer(fields, "lookback_minutes", default=DEFAULT_LOOKBACK_MINUTES,
                   minimum=1, maximum=MAX_LOOKBACK_MINUTES)


def parse_hypothesis_test(fields: dict[str, Any]) -> HypothesisTestRequest:
    scope = request_fields(
        fields, required=("horizon", "hypothesis", "hypothesis_id", "family_id"),
        optional=("lookback_minutes", "m_tests", "adjustment"),
    )
    m_tests = integer(fields, "m_tests", default=1, minimum=1, maximum=1_000)
    adjustment = choice(fields, "adjustment", ("bonferroni", "none"), default="bonferroni")
    if adjustment == "none" and m_tests != 1:
        raise InvalidRequest("invalid_multiplicity", "adjustment")
    return HypothesisTestRequest(
        scope, choice(fields, "horizon", NATIVE_HORIZONS_MS),
        choice(fields, "hypothesis", _HYPOTHESES), token(fields["hypothesis_id"], "hypothesis_id"),
        token(fields["family_id"], "family_id"), _lookback(fields), m_tests, adjustment,
    )


def parse_skill_decay(fields: dict[str, Any]) -> SkillDecayRequest:
    scope = request_fields(fields, optional=("lookback_minutes",))
    return SkillDecayRequest(scope, _lookback(fields))


def parse_discipline_audit(fields: dict[str, Any]) -> DisciplineAuditRequest:
    # No attestations, submitted fits, cost prose or claims are request inputs.
    scope = request_fields(fields, optional=("lookback_minutes",))
    return DisciplineAuditRequest(scope, _lookback(fields))


@dataclass(frozen=True, slots=True)
class _NativeEvidence:
    horizon: str
    fit: ForwardFit
    native: bool
    labels: dict[str, Any]
    n_oos: int | None
    n_oos_nonoverlapping: int | None
    oos_population_id: str | None

    @property
    def estimated(self) -> bool:
        f = self.fit
        return (self.native and f.model_version == FORWARD_MODEL_VERSION
                and f.estimation_status == "fitted" and f.status in ("validated", "provisional")
                and f.n_obs >= MIN_OBSERVATIONS)

    @property
    def split_reason(self) -> str | None:
        if self.n_oos is not None:
            return None
        if not self.native:
            return "native_fit_unavailable"
        if self.fit.oos_cutoff_ts_ms is None or not self.fit.n_train or not self.fit.n_oos:
            return "purged_split_unavailable"
        return "purged_split_unverified"

    @property
    def skill_reason(self) -> str | None:
        if not self.estimated:
            return "fit_unusable"
        if self.split_reason is not None:
            return self.split_reason
        if (self.fit.n_train < MIN_OBSERVATIONS
                or self.n_oos_nonoverlapping is None
                or self.n_oos_nonoverlapping < MIN_OOS_OBSERVATIONS):
            return "insufficient_purged_split"
        if self.fit.validation_status != "validated" or _decimal(self.fit.oos_r2) is None:
            return "oos_skill_not_validated"
        return None

    def summary(self) -> dict[str, Any]:
        f = self.fit
        verified = self.n_oos is not None
        return {
            "horizon": self.horizon,
            "horizon_ms": NATIVE_HORIZONS_MS[self.horizon],
            "label_eligibility": self.labels,
            "fit": {
                "status": f.estimation_status if self.native else "unavailable",
                "reason": (None if self.estimated else "fit_unusable" if self.native
                           else "native_fit_unavailable"),
                "validation_status": f.validation_status if verified else None,
                "fit_id": f.fit_id if self.native else None,
                "input_hash": f.input_hash if self.native else None,
                "model_version": f.model_version if self.native else None,
                "feature_schema_hash": f.feature_schema_hash if self.native else None,
                "label_population_id": f.numerical_diagnostics.get("label_population_id")
                if self.native else None,
                "usable_observations": f.n_obs if self.native else None,
                "excluded_observations": f.n_excluded if self.native else None,
            },
            "purged_oos": {
                "status": "verified" if verified else "unavailable",
                "reason": self.split_reason,
                "population_id": self.oos_population_id,
                "method": OOS_SPLIT_METHOD,
                "first_oos_anchor_ms": f.oos_cutoff_ts_ms if verified else None,
                "n_train": f.n_train if verified else None,
                "n_train_purged": f.n_train_purged if verified else None,
                "n_train_unresolved": f.n_train_unresolved if verified else None,
                "n_oos": self.n_oos,
                "n_oos_unresolved": f.n_oos_unresolved if verified else None,
                "n_oos_nonoverlapping": self.n_oos_nonoverlapping,
            },
        }


def _native_evidence(population: ForwardPopulation, horizon: str, ctx: RunContext) -> _NativeEvidence:
    h = NATIVE_HORIZONS_MS[horizon]
    labels = population.label_summary(h)
    fit = population.fit(h)
    scope = ctx.frame.scope
    native = (fit.horizon_ms == h and fit.bridge is None
              and (fit.symbol, fit.venue) == (scope.symbol, scope.venue))
    label_id = fit.numerical_diagnostics.get("label_population_id")
    current_labels = (label_id and fit.numerical_diagnostics.get("label_version") == LABEL_VERSION
                      and label_id == population.label_population_id(h, fit.input_hash))
    oos = verified_oos_pairs(fit, population.pairs) if native and current_labels else None
    if not oos or any(pair.resolved_target_ts_ms[h] > ctx.as_of_ms for pair in oos):
        return _NativeEvidence(horizon, fit, native, labels, None, None, None)
    # Greedy disjoint subset of the actual holdout, not independent trials.
    end = n_disjoint = 0
    for pair in oos:
        if pair.x.ts_ms >= end:
            n_disjoint += 1
            end = pair.resolved_target_ts_ms[h]
    oos_id = digest([
        label_id, fit.input_hash, fit.split_method, fit.oos_cutoff_ts_ms, fit.oos_cut, len(oos),
    ])
    return _NativeEvidence(horizon, fit, native, labels, len(oos), n_disjoint, oos_id)


def _decimal(value: str | None) -> str | None:
    if value is None:
        return None
    number = Decimal(value)
    return decimal_text(number) if number.is_finite() else None


def _descriptive_rows(
    pairs: list[ForwardObservation], fit: ForwardFit, as_of_ms: int,
) -> list[ForwardObservation]:
    """Complete cases of the full-window fit; do not fill missing X fields."""
    h = fit.horizon_ms
    return [
        p for p in pairs
        if p.x.quality == "exact_feed" and (p.x.symbol, p.x.venue) == (fit.symbol, fit.venue)
        and h not in p.excluded and p.y_ticks.get(h) is not None
        and p.x.ts_ms + h <= p.resolved_target_ts_ms.get(h, 0) <= as_of_ms
        and Decimal(p.y_ticks[h]).is_finite()
        and all(k in p.x.fields and Decimal(p.x.fields[k]).is_finite() for k in fit.feature_keys)
    ]


def run_hypothesis_test(request: HypothesisTestRequest, ctx: RunContext) -> dict[str, Any]:
    population = build_forward_population(ctx, request.lookback_minutes)
    e = _native_evidence(population, request.horizon, ctx)
    if e.native and e.fit.n_obs < MIN_OBSERVATIONS:
        raise insufficient("insufficient_windows", horizon_ms=request.horizon_ms,
                           usable=e.fit.n_obs, required=MIN_OBSERVATIONS)
    if not e.estimated:
        raise insufficient("fit_unusable", horizon_ms=request.horizon_ms)
    sample = _descriptive_rows(population.pairs, e.fit, ctx.as_of_ms)
    if len(sample) != e.fit.n_obs:
        raise insufficient("fit_unusable", horizon_ms=request.horizon_ms,
                           detail="full_window_fit_population_mismatch")
    h0, h1 = _HYPOTHESES[request.hypothesis]
    description = describe_mean_x(
        e.fit, sample, hypothesis_id=request.hypothesis_id,
        h0=f"H0: fitted mean at mean-X {_COMPARISON_TEXT[h0]} 0 ticks",
        h1=f"H1: fitted mean at mean-X {_COMPARISON_TEXT[h1]} 0 ticks",
        m_tests=request.m_tests, method=request.adjustment,
    )
    return {
        **e.summary(),
        "method": description.method,
        "hypothesis": {
            "name": request.hypothesis, "id": request.hypothesis_id,
            "null_comparison": h0, "alternative_comparison": h1, "threshold_ticks": "0",
        },
        "effect_population": "full_window_complete_cases_at_mean_x",
        "n_effect": description.n,
        "effect_ticks": _decimal(description.effect),
        "inference": {
            "status": "unavailable", "reason": "dependence_not_modeled",
            "se_ticks": None, "ci_lo_ticks": None, "ci_hi_ticks": None, "p_value": None,
        },
        "multiplicity": {
            "family_id": request.family_id, "m_tests": request.m_tests,
            "adjustment": request.adjustment, "accounting": "declared_not_verified",
            "status": "not_applied", "reason": "inference_unavailable",
        },
    }


def _all_native(
    request: SkillDecayRequest | DisciplineAuditRequest, ctx: RunContext,
) -> list[_NativeEvidence]:
    population = build_forward_population(ctx, request.lookback_minutes)
    evidence = [_native_evidence(population, h, ctx) for h in NATIVE_HORIZONS_MS]
    if not any(e.native and e.fit.n_obs for e in evidence):
        raise insufficient("insufficient_windows", usable=0, required=1)
    return evidence


def _metric_block(reason: str | None, **metrics: str | None) -> dict[str, Any]:
    values = {name: _decimal(value) if reason is None else None for name, value in metrics.items()}
    if reason is not None or not any(v is not None for v in values.values()):
        return {"status": "unavailable", "reason": reason or "metric_undefined", **values}
    if any(v is None for v in values.values()):
        return {"status": "partial", "reason": "metric_undefined", **values}
    return {"status": "available", "reason": None, **values}


def _split_metric_reason(e: _NativeEvidence) -> str | None:
    return e.split_reason if e.estimated else "fit_unusable"


def _ofi_comparator(e: _NativeEvidence) -> dict[str, Any]:
    return _metric_block(_split_metric_reason(e), r2=e.fit.baseline_oos_r2,
                         mae_ticks=e.fit.baseline_oos_mae)


def run_skill_decay(request: SkillDecayRequest, ctx: RunContext) -> dict[str, Any]:
    rows = []
    for e in _all_native(request, ctx):
        f = e.fit
        metric_reason = _split_metric_reason(e)
        if metric_reason is None and not f.oos_betas:
            metric_reason = "training_fit_unusable"
        rows.append({
            **e.summary(),
            "train": _metric_block(metric_reason, r2=f.train_r2),
            "oos": _metric_block(metric_reason, r2=f.oos_r2, mae_ticks=f.oos_mae,
                                 rmse_ticks=f.oos_rmse),
            "ofi_comparator_oos": _ofi_comparator(e),
            "validated_skill": _metric_block(e.skill_reason, r2=f.oos_r2),
        })
    # R² uses the frozen training mean as the fixed OOS reference. Raw holdout
    # diagnostics are separate from validation; no skill is inferred at other horizons.
    return {
        "semantics": "native_horizon_purged_oos_skill",
        "oos_r2_reference": "training_mean",
        "min_training_observations": MIN_OBSERVATIONS,
        "min_nonoverlapping_oos_observations": MIN_OOS_OBSERVATIONS,
        "per_horizon": rows,
    }


def _require_all(
    evidence: list[_NativeEvidence], predicate: Callable[[_NativeEvidence], bool], reason: str,
) -> dict[str, Any]:
    missing = [e.horizon for e in evidence if not predicate(e)]
    return {"status": "unavailable" if missing else "passed", "pass": not missing,
            "reason": reason if missing else None, "unqualified_horizons": missing}


def _versions_pinned(e: _NativeEvidence) -> bool:
    f = e.fit
    return (e.oos_population_id is not None and f.model_version == FORWARD_MODEL_VERSION
            and e.labels["label_version"] == LABEL_VERSION and bool(f.feature_keys)
            and set(f.feature_definition_versions) == set(f.feature_keys)
            and f.feature_schema_hash == feature_schema_hash(
                vector_version=FEATURE_VECTOR_VERSION, feature_keys=f.feature_keys,
                def_versions=f.feature_definition_versions,
            ))


def run_discipline_audit(request: DisciplineAuditRequest, ctx: RunContext) -> dict[str, Any]:
    evidence = _all_native(request, ctx)
    # Keep the checklist vocabulary, not the legacy attestation booleans or go/no-go memo.
    checks = {
        "leakage": _require_all(evidence, lambda e: e.n_oos is not None, "purged_split_unverified"),
        "estimation": _require_all(evidence, lambda e: e.estimated, "fit_unusable"),
        "time_order": _require_all(evidence, lambda e: e.skill_reason is None, "validated_oos_missing"),
        "horizon_separation": _require_all(evidence, lambda e: e.native, "native_fit_unavailable"),
        "regime_separation": {
            "status": "unavailable", "pass": False, "reason": "regime_evidence_unavailable",
        },
        "baseline_comparison": _require_all(
            evidence, lambda e: _ofi_comparator(e)["status"] == "available", "ofi_comparator_missing",
        ),
        "cost_statement": {
            "status": "unavailable", "pass": False, "reason": "execution_cost_evidence_unavailable",
        },
        "calibration": {
            "status": "not_applicable", "pass": None, "reason": "no_probability_claims_audited",
        },
        "multiplicity": {
            "status": "not_applicable", "pass": None,
            "reason": "no_inferential_hypothesis_claims_audited",
        },
        "version_pins": _require_all(evidence, _versions_pinned, "fit_population_or_version_unverified"),
    }
    return {
        "semantics": "diagnostic_only_no_authorization",
        "checklist_version": DISCIPLINE_VERSION,
        "regime_policy": "pooled_no_regime_claim",
        "leakage_check_scope": "training_label_end_strictly_before_first_oos_anchor",
        "per_horizon": [e.summary() for e in evidence],
        "checks": checks,
        "missing_requirements": [key for key in DISCIPLINE_CHECKLIST if checks[key]["pass"] is False],
    }


OPERATIONS: tuple[Operation, ...] = (
    Operation(HypothesisTestRequest, parse_hypothesis_test, run_hypothesis_test,
              "hypothesis-mean-x-offline-v1", MAX_FORWARD_ROWS),
    Operation(SkillDecayRequest, parse_skill_decay, run_skill_decay,
              "native-skill-decay-v1", MAX_FORWARD_ROWS),
    Operation(DisciplineAuditRequest, parse_discipline_audit, run_discipline_audit,
              "frozen-discipline-audit-v1", MAX_FORWARD_ROWS),
)
