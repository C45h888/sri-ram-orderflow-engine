"""Closed top-level success shapes for the v1 calculation discriminant.

Each evaluator owns its nested, method-versioned evidence records. This index
keeps operation-specific fields, wire types and nullable fields from silently
drifting into a generic output object at the registry boundary.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any


def _shape(*, text: str = "", integers: str = "", objects: str = "", arrays: str = "",
           flags: str = "", nullable_text: str = "", nullable_ints: str = "",
           nullable_objects: str = "", nullable_arrays: str = "", nulls: str = "") -> dict:
    fields = {}
    for names, types in (
        (text, (str,)), (integers, (int,)), (objects, (dict,)), (arrays, (list,)), (flags, (bool,)),
        (nullable_text, (str, type(None))), (nullable_ints, (int, type(None))),
        (nullable_objects, (dict, type(None))), (nullable_arrays, (list, type(None))),
        (nulls, (type(None),)),
    ):
        for field in names.split():
            if field in fields:
                raise RuntimeError(f"duplicate calculation result field: {field}")
            fields[field] = types
    return fields


_REFERENCE = _shape(text="reference_mid price_unit tick_size", integers="anchor_ts_ms anchor_update_id")
_PREDICTION = {**_REFERENCE, **_shape(
    text="""estimand forecast_type horizon_regime fit_id model_version fit_status estimation_status
            validation_status feature_input_hash expected_ticks expected_terminal_mid
            expected_value_semantics prediction_interval_status prediction_interval_semantics
            probability_assumption""",
    integers="horizon_ms expires_at_ms expected_value_source_horizon_ms",
    objects="native_fit labels", nullable_objects="bridge",
    nullable_text="resid_std_ticks prediction_interval_reason", nullable_arrays="prediction_interval_ticks",
)}
_EVENTS = _shape(text="semantics detector_version quantity_unit", integers="eligible_anchors event_count",
                 objects="parameters details", arrays="events")

RESULT_SHAPES = MappingProxyType({name: MappingProxyType(fields) for name, fields in {
    "ofi_exceedance": _shape(
        text="""target_price reference_mid price_unit tick_size direction delta_ticks required_ofi ofi_unit
                exceedance horizon drift_ticks fit_id fit_status fit_input_hash fit_model_version fit_price_unit
                fit_alpha fit_beta semantics probability_note band_semantics forecast_type horizon_regime
                window_independence rounding scale_assumption""",
        integers="""hits usable_windows degraded_windows horizon_intervals interval_seconds fit_observations
                    fit_excluded_observations expires_at_ms fit_distribution_overlap_intervals arithmetic_precision""",
        objects="route_b", arrays="assumptions", flags="fit_heteroskedasticity_flag",
        nullable_text="band_reason fit_stderr_beta fit_r2 fit_residual_std",
        nullable_arrays="required_ofi_range exceedance_range",
    ),
    "ofi_intervals": _shape(text="ofi_unit midpoint_unit depth_unit depth_estimator", integers="interval_seconds",
                            objects="details", arrays="intervals"),
    "average_depth": _shape(text="average_depth depth_unit depth_estimator weighting",
                             integers="eligible_events eligible_intervals"),
    "observations": _shape(text="tick_size ofi_unit depth_unit depth_estimator price_unit displacement_unit estimand",
                           integers="interval_seconds excluded_observations", objects="details", arrays="observations"),
    "fit_evidence": _shape(text="evidence_id lookup depth_estimator ofi_unit depth_unit quality_status",
                           integers="generated_at_ms", objects="source fit", nullable_objects="quality_receipt"),
    "price_impact_fit": _shape(text="ofi_unit depth_unit depth_estimator depth_weighting estimand", objects="fit"),
    "depth_scaling_fit": _shape(text="current_fit_id tick_size depth_unit ofi_unit estimand",
                                 integers="current_fit_start_ms interval_seconds", objects="fit"),
    "impact_diagnostic": _shape(text="status estimand tick_size price_unit displacement_unit depth_unit",
                                 integers="interval_seconds", objects="route_a route_b agreement ofi_input",
                                 arrays="assumptions", nulls="reason"),
    "forward_features": {**_REFERENCE, **_shape(objects="feature", integers="candidate_vectors exact_vectors excluded_vectors")},
    "forward_pairs": {**_REFERENCE, **_shape(objects="labels pairs", integers="horizon_ms")},
    "forward_fit": {**_REFERENCE, **_shape(objects="labels fit", integers="horizon_ms")},
    "forward_distribution": {**_PREDICTION, **_shape(objects="positive_terminal_displacement")},
    "forward_forecast": _shape(text="composition impact_estimand", integers="horizon_ms expires_at_ms",
                                objects="route_a route_b route_c impact_ofi_input agreement", arrays="impact_assumptions"),
    "terminal_threshold": {**_PREDICTION, **_shape(arrays="thresholds", text="semantics")},
    "midpoint_target": _shape(
        text="""version symbol venue price_source reference_price target_price horizon direction hypothesis_id
                prediction validation_status reason price_unit ofi_unit as_of_quality source_snapshot_id
                publication_time_source decision_reason probability_reason semantics""",
        integers="as_of_ms expires_at_ms anchor_update_id", objects="reference_quote", arrays="supporting opposing",
        nullable_text="invalidation_price ofi mid_change queue_imbalance spread",
        nullable_ints="completed_comparable_paths flow_window_ms", nullable_objects="prior_paths", nulls="probability",
    ),
    "absorption_events": _EVENTS,
    "wall_events": _EVENTS,
    "flow_response_comparison": _shape(
        text="""semantics detector_version horizon endpoint_policy impulse_selection
                min_impulse_pre_update_mean_depth_fraction continuation_mid_response_ticks_exclusive_min
                absorption_absolute_mid_response_ticks_inclusive_max""",
        integers="""horizon_ms max_endpoint_delay_ms min_absorption_size_increase_count min_eligible_impulses
                    impulse_candidates eligible_impulses excluded_impulses response_denominator
                    continuation_like absorption_like mixed_or_neither""",
    ),
    "hypothesis_test": _shape(text="horizon method effect_population", integers="horizon_ms n_effect",
                              objects="label_eligibility fit purged_oos hypothesis inference multiplicity",
                              nullable_text="effect_ticks"),
    "skill_decay": _shape(text="semantics oos_r2_reference",
                          integers="min_training_observations min_nonoverlapping_oos_observations", arrays="per_horizon"),
    "discipline_audit": _shape(text="semantics checklist_version regime_policy leakage_check_scope",
                               objects="checks", arrays="per_horizon missing_requirements"),
}.items()})


def validate_success(operation: str, result: dict[str, Any]) -> None:
    fields = RESULT_SHAPES[operation]
    if (result.keys() != fields.keys()
            or any(type(result[field]) not in expected for field, expected in fields.items())):
        raise ValueError("calculation result does not match its success variant")
