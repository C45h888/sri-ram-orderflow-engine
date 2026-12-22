"""Offline Stage 2B hypothesis, skill and discipline diagnostics."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from market_service.market_calculation import (
    InvalidRequest, TapeRow, TapeSlice, TickEvidence, evaluate, freeze_frame, parse_request,
)
from market_service.market_calculation import audit
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.scope import Scope

SCOPE = Scope("SOLUSDT", "futures")
BASE = 1_700_000_000_000
TICK = Decimal("0.01")


def _fields(operation, **overrides):
    fields = {"schema_version": 1, "operation": operation, "symbol": "solusdt", "venue": "perps"}
    if operation == "hypothesis_test":
        fields.update(horizon="5s", hypothesis="positive_mean_at_mean_x",
                      hypothesis_id="mean-5s-a", family_id="mean-x-fixture")
    return {**fields, **overrides}


def _parse(fields):
    return parse_request(json.dumps(fields).encode("utf-8"))


def _request(operation, **overrides):
    return _parse(_fields(operation, **overrides))


def _frame(n=180, *, drift=1, variable=False, reverse=False, cadence_ms=1_000):
    quotes = []
    for i in range(n + 1):
        offset = drift * i + (i * i % 17 if variable else i % 5)
        bid = Decimal("100") + offset * TICK
        ts = BASE + i * cadence_ms
        quotes.append(BestQuoteState(
            symbol=SCOPE.symbol, venue=SCOPE.venue, update_id=i,
            exchange_ts_ms=ts, received_ts_ms=ts + 20,
            bid_price=bid, ask_price=bid + TICK,
            bid_qty=Decimal(10 + (i * i + 3 * i) % 29), ask_qty=Decimal(9 + (i * 7) % 13),
        ))
    rows = tuple(TapeRow(
        OrderBookEvent(previous, current, event_contribution(previous, current)),
        current.received_ts_ms,
    ) for previous, current in zip(quotes, quotes[1:]))
    read_at = rows[-1].available_at_ms + 100
    return freeze_frame(
        scope=SCOPE, start_ms=BASE, read_at_ms=read_at,
        tick=TickEvidence(SCOPE, TICK, "USDT", "synthetic fixture", "audit-test-tick-v1", BASE),
        slices=(TapeSlice("fixture", read_at, "fixture:audit-mode-v1", rows[::-1] if reverse else rows),),
        offline_fixture=True,
    )


def _checked_result(envelope):
    assert envelope.status == "ok", envelope.to_dict()
    assert envelope.reason is None
    return envelope.result


@pytest.mark.parametrize(("op", "request_class"), (
    ("hypothesis_test", audit.HypothesisTestRequest),
    ("skill_decay", audit.SkillDecayRequest),
    ("discipline_audit", audit.DisciplineAuditRequest),
))
def test_registry_parses_named_audit_operations_and_normalizes_defaults(op, request_class):
    parsed = _request(op)
    assert type(parsed) is request_class
    assert parsed.scope == SCOPE
    assert parsed.to_dict()["lookback_minutes"] == 30
    assert _parse(parsed.to_dict()) == parsed
    if op == "hypothesis_test":
        assert parsed.to_dict()["adjustment"] == "bonferroni"
        assert parsed.to_dict()["m_tests"] == 1


@pytest.mark.parametrize(("patch", "code"), (
    ({"hypothesis": "claim an edge and choose a z-test"}, "invalid_choice"),
    ({"hypothesis_id": True}, "invalid_token"),
    ({"family_id": "not a token"}, "invalid_token"),
    ({"h0": "arbitrary null"}, "unknown_field"),
    ({"h1": "arbitrary alternative"}, "unknown_field"),
    ({"method": "z-test"}, "unknown_field"),
    ({"m_tests": True}, "out_of_range"),
    ({"m_tests": 1_001}, "out_of_range"),
    ({"adjustment": "none", "m_tests": 2}, "invalid_multiplicity"),
    ({"adjustment": "holm"}, "invalid_choice"),
    ({"lookback_minutes": 121}, "out_of_range"),
    ({"horizon": "1h"}, "unsupported_horizon"),
))
def test_hypothesis_parser_does_not_select_a_method_from_text(patch, code):
    with pytest.raises(InvalidRequest) as error:
        _request("hypothesis_test", **patch)
    assert error.value.code == code


@pytest.mark.parametrize("required", ("hypothesis", "hypothesis_id", "family_id", "horizon"))
def test_hypothesis_requires_declared_identity_and_native_horizon(required):
    fields = _fields("hypothesis_test")
    del fields[required]
    with pytest.raises(InvalidRequest) as error:
        _parse(fields)
    assert (error.value.code, error.value.field) == ("missing_field", required)


def test_direct_typed_request_is_revalidated():
    request = replace(_request("hypothesis_test"), m_tests=True)
    with pytest.raises(InvalidRequest) as error:
        evaluate(request, _frame(1))
    assert (error.value.code, error.value.field) == ("out_of_range", "m_tests")


@pytest.mark.parametrize(("field", "claim"), (
    ("cost_statement", "Fees, spread and slippage are proven negligible."),
    ("cost_attested", True),
    ("regime_qualified", True),
    ("pooled_horizons", False),
    ("hypotheses", [{"validated": True}]),
    ("calibration_by_horizon", {"1s": True}),
))
def test_discipline_refuses_cost_and_other_caller_attestations(field, claim):
    with pytest.raises(InvalidRequest) as error:
        _request("discipline_audit", **{field: claim})
    assert error.value.code == "unknown_field"


def test_hypothesis_effect_and_verified_oos_provenance_are_separate_and_deterministic():
    request = _request("hypothesis_test", hypothesis="negative_mean_at_mean_x", m_tests=3)
    first = evaluate(request, _frame())
    result = _checked_result(first)
    assert first.to_bytes() == evaluate(request, _frame(reverse=True)).to_bytes()
    assert first.method_version == "hypothesis-mean-x-offline-v1"
    assert len(first.to_bytes()) <= 16 * 1024
    assert result["method"] == "descriptive-mean-x-no-inference-v1"
    assert result["hypothesis"] == {
        "name": "negative_mean_at_mean_x", "id": "mean-5s-a", "null_comparison": "gte",
        "alternative_comparison": "lt", "threshold_ticks": "0",
    }
    assert result["n_effect"] == 175
    # The 5-second bid/mid shift is exactly 5 ticks on this periodic fixture;
    # QR arithmetic can introduce tiny rounding at the stated precision.
    assert abs(Decimal(result["effect_ticks"]) - 5) < Decimal("1e-45")
    assert result["inference"] == {
        "status": "unavailable", "reason": "dependence_not_modeled", "se_ticks": None,
        "ci_lo_ticks": None, "ci_hi_ticks": None, "p_value": None,
    }
    assert result["multiplicity"] == {
        "family_id": "mean-x-fixture", "m_tests": 3, "adjustment": "bonferroni",
        "accounting": "declared_not_verified", "status": "not_applied", "reason": "inference_unavailable",
    }
    split = result["purged_oos"]
    assert split["status"] == "verified"
    assert len(split["population_id"]) == 64
    assert split["first_oos_anchor_ms"] == BASE + 123_000
    assert (split["n_train"], split["n_train_purged"], split["n_oos"]) == (117, 5, 53)
    assert split["n_oos_nonoverlapping"] == 11 < split["n_oos"]


def test_hypothesis_can_describe_full_window_without_a_verified_oos_split():
    result = _checked_result(evaluate(_request("hypothesis_test", horizon="60s"), _frame(100)))
    assert abs(Decimal(result["effect_ticks"]) - 60) < Decimal("1e-45")
    assert result["n_effect"] == 40
    assert result["fit"]["validation_status"] is None
    split = result["purged_oos"]
    assert (split["status"], split["reason"]) == ("unavailable", "purged_split_unavailable")
    assert split["first_oos_anchor_ms"] is split["n_train"] is split["n_oos"] is None
    assert split["population_id"] is None
    assert result["inference"]["p_value"] is None


def test_skill_decay_has_independent_native_populations_and_only_measured_scores():
    request = _request("skill_decay")
    first = evaluate(request, _frame(variable=True))
    result = _checked_result(first)
    assert first.to_bytes() == evaluate(request, _frame(variable=True, reverse=True)).to_bytes()
    rows = result["per_horizon"]
    assert [row["horizon"] for row in rows] == ["1s", "5s", "30s", "60s"]
    assert [row["label_eligibility"]["usable"] for row in rows] == [179, 175, 150, 120]
    assert len({row["fit"]["input_hash"] for row in rows}) == 4
    assert rows[0]["train"]["r2"] is not None
    assert rows[0]["oos"]["r2"] is not None
    assert rows[0]["ofi_comparator_oos"]["r2"] is not None
    assert rows[1]["purged_oos"]["n_oos_nonoverlapping"] < rows[0]["purged_oos"]["n_oos_nonoverlapping"]
    assert rows[1]["validated_skill"] == {
        "status": "unavailable", "reason": "insufficient_purged_split", "r2": None,
    }
    assert all(row["purged_oos"]["status"] == "verified" for row in rows)


def test_undefined_r2_does_not_erase_measured_zero_loss():
    result = _checked_result(evaluate(_request("skill_decay"), _frame(drift=0)))
    five_seconds = result["per_horizon"][1]
    assert five_seconds["purged_oos"]["status"] == "verified"
    assert five_seconds["oos"] == {
        "status": "partial", "reason": "metric_undefined", "r2": None,
        "mae_ticks": "0", "rmse_ticks": "0",
    }
    assert five_seconds["validated_skill"]["r2"] is None


def test_skill_decay_keeps_an_empty_horizon_distinct_from_a_zero_score():
    result = _checked_result(evaluate(_request("skill_decay"), _frame(25)))
    assert [r["label_eligibility"]["usable"] for r in result["per_horizon"]] == [24, 20, 0, 0]
    sixty_seconds = result["per_horizon"][3]
    assert sixty_seconds["fit"]["status"] == "insufficient"
    assert sixty_seconds["purged_oos"]["n_oos"] is None
    assert sixty_seconds["oos"] == {
        "status": "unavailable", "reason": "fit_unusable", "r2": None,
        "mae_ticks": None, "rmse_ticks": None,
    }


def test_skill_decay_does_not_substitute_longer_labels_for_unresolved_native_horizons():
    result = _checked_result(evaluate(_request("skill_decay"), _frame(cadence_ms=2_000)))
    rows = result["per_horizon"]
    assert [row["label_eligibility"]["usable"] for row in rows] == [0, 0, 165, 150]
    assert rows[0]["label_eligibility"]["exclusion_counts"]["observation_delay_exceeded"] == 179
    assert rows[0]["purged_oos"]["status"] == "unavailable"
    assert rows[0]["validated_skill"]["r2"] is None
    assert rows[2]["purged_oos"]["status"] == "verified"


@pytest.mark.parametrize("op", ("hypothesis_test", "skill_decay", "discipline_audit"))
def test_no_eligible_observation_is_insufficient_not_zero(op):
    out = evaluate(_request(op), _frame(1))
    assert (out.status, out.reason.code, out.result) == ("insufficient", "insufficient_windows", None)


def test_discipline_is_a_diagnostic_not_an_authorization_gate():
    request = _request("discipline_audit")
    first = evaluate(request, _frame(variable=True))
    result = _checked_result(first)
    assert first.to_bytes() == evaluate(request, _frame(variable=True, reverse=True)).to_bytes()
    assert result["semantics"] == "diagnostic_only_no_authorization"
    assert "verdict" not in result and "memo_template" not in result and "phase12_gate" not in result
    checks = result["checks"]
    assert checks["leakage"]["pass"] is True
    assert checks["horizon_separation"]["pass"] is True
    assert checks["cost_statement"] == {
        "status": "unavailable", "pass": False, "reason": "execution_cost_evidence_unavailable",
    }
    assert checks["regime_separation"]["pass"] is False
    assert checks["calibration"]["pass"] is checks["multiplicity"]["pass"] is None
    assert "cost_statement" in result["missing_requirements"]
    assert "time_order" in result["missing_requirements"]


@pytest.mark.parametrize("mismatch", ("fit_input_hash", "label_population_id"))
def test_scores_and_audit_predicates_require_verified_population_not_fit_status(monkeypatch, mismatch):
    original = audit.build_forward_population

    class MismatchedPopulation:
        def __init__(self, ctx, lookback):
            self.real = original(ctx, lookback)
            self.pairs = self.real.pairs

        def label_summary(self, horizon_ms):
            return self.real.label_summary(horizon_ms)

        def label_population_id(self, horizon_ms, input_hash):
            return self.real.label_population_id(horizon_ms, input_hash)

        def fit(self, horizon_ms):
            fit = self.real.fit(horizon_ms)
            updates = ({"input_hash": "0" * 64} if mismatch == "fit_input_hash" else {
                "numerical_diagnostics": {**fit.numerical_diagnostics, "label_population_id": "0" * 64},
            })
            return replace(fit, **updates,
                           status="validated", validation_status="validated", oos_r2="1",
                           baseline_oos_r2="1", baseline_oos_mae="0")

    monkeypatch.setattr(audit, "build_forward_population", MismatchedPopulation)
    frame = _frame(variable=True)
    skill = _checked_result(evaluate(_request("skill_decay"), frame))["per_horizon"][0]
    assert skill["purged_oos"]["status"] == "unavailable"
    assert skill["purged_oos"]["reason"] == "purged_split_unverified"
    assert skill["purged_oos"]["population_id"] is skill["purged_oos"]["n_oos"] is None
    assert skill["oos"]["r2"] is skill["ofi_comparator_oos"]["r2"] is None
    assert skill["validated_skill"]["r2"] is None
    result = _checked_result(evaluate(_request("discipline_audit"), frame))
    for name in ("leakage", "time_order", "baseline_comparison", "version_pins", "cost_statement"):
        assert result["checks"][name]["pass"] is False
        assert name in result["missing_requirements"]
