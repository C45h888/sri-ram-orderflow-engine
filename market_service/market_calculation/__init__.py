"""Read-only, deterministic market calculations over frozen inputs.

The registry is offline-only. Nothing here opens a store, fetches exchange
metadata, publishes a fit, or registers a Hermes tool.
"""

from .contracts import (
    CalculationEnvelope, InvalidRequest, OFIRequest, Reason, ResultTooLarge,
    SCHEMA_VERSION, ScopedRequest, parse_request, request_operation_names, validation_error,
)
from .evidence_replay import prove_fit_by_replay
from .fit_history import FitEvidenceRow, FitHistory, FitQualityProof, fit_evidence_row_from_ledger
from .frame import (
    Exclusion, FrameError, FrozenFrame, SourceRef, TapeRow, TapeSlice, TickEvidence,
    frame_from_bytes, frame_from_document, frame_to_bytes, frame_to_document, freeze_frame,
    registered_tick_evidence,
)
from .inputs import (
    FrozenInputs, inputs_from_bytes, inputs_from_document, inputs_to_bytes, inputs_to_document,
)
from .ofi_exceedance import evaluate_ofi_exceedance
from .operation import LiveAttestation
from .registry import OPERATIONS, evaluate, operation_names, registry_is_complete

__all__ = [
    "CalculationEnvelope", "Exclusion", "FrameError", "FrozenFrame", "FrozenInputs",
    "FitEvidenceRow", "FitHistory", "FitQualityProof", "fit_evidence_row_from_ledger",
    "InvalidRequest", "OFIRequest", "ScopedRequest",
    "LiveAttestation", "OPERATIONS", "Reason", "ResultTooLarge", "SCHEMA_VERSION", "SourceRef", "TapeRow",
    "TapeSlice", "TickEvidence", "evaluate", "evaluate_ofi_exceedance", "freeze_frame",
    "frame_from_bytes", "frame_from_document", "frame_to_bytes", "frame_to_document",
    "inputs_from_bytes", "inputs_from_document", "inputs_to_bytes", "inputs_to_document",
    "operation_names", "parse_request", "registered_tick_evidence", "validation_error",
    "registry_is_complete", "request_operation_names", "prove_fit_by_replay",
]
