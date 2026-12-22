"""Content-addressed inputs for an offline invocation, never a store client.

Route C features, labels, splits and calibration are derived from the frozen
tape, not supplied by a caller. Prior fit evidence is the independently cut
ledger slice; adding it changes the invocation snapshot, even if unavailable.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .frame import (
    MAX_FRAME_BYTES, FrameError, FrozenFrame, _document_fields,
    _invalid_document_constant, frame_from_document, frame_to_document,
)

if TYPE_CHECKING:
    from .fit_history import FitHistory

INPUTS_VERSION = "calculation-inputs-v1"


@dataclass(frozen=True, slots=True)
class FrozenInputs:
    frame: FrozenFrame
    fit_history: FitHistory | None = None
    snapshot_id: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.frame, FrozenFrame):
            raise FrameError("invalid_frame")
        history = self.fit_history
        if history is None:
            object.__setattr__(self, "snapshot_id", self.frame.snapshot_id)
            return

        from .fit_history import FitHistory

        if not isinstance(history, FitHistory) or history.scope != self.frame.scope:
            raise FrameError("fit_history_scope_mismatch")
        identity = [INPUTS_VERSION, self.frame.snapshot_id, history.history_id]
        digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode("ascii"))
        object.__setattr__(self, "snapshot_id", f"snapshot-{digest.hexdigest()}")


def inputs_to_document(inputs: FrozenInputs) -> dict[str, Any]:
    from .fit_history import fit_history_to_document

    return {
        "inputs_version": INPUTS_VERSION,
        "snapshot_id": inputs.snapshot_id,
        "frame": frame_to_document(inputs.frame),
        "fit_history": (
            fit_history_to_document(inputs.fit_history) if inputs.fit_history is not None else None
        ),
    }


def inputs_from_document(document: object) -> FrozenInputs:
    """Read an enriched calculation bundle or a bare best-quote frame."""
    if isinstance(document, dict) and "frame_version" in document:
        return FrozenInputs(frame_from_document(document))
    keys = {"inputs_version", "snapshot_id", "frame", "fit_history"}
    if (not isinstance(document, dict) or document.keys() != keys
            or document["inputs_version"] != INPUTS_VERSION):
        raise FrameError("invalid_inputs_document")
    frame = frame_from_document(document["frame"])
    history = None
    if document["fit_history"] is not None:
        from .fit_history import fit_history_from_document

        try:
            history = fit_history_from_document(document["fit_history"])
        except (TypeError, ValueError, ArithmeticError, KeyError) as exc:
            raise FrameError("invalid_fit_history_document") from exc
    inputs = FrozenInputs(frame, history)
    if inputs.snapshot_id != document["snapshot_id"]:
        raise FrameError("snapshot_id_mismatch")
    return inputs


def inputs_to_bytes(inputs: FrozenInputs) -> bytes:
    body = json.dumps(inputs_to_document(inputs), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")
    if len(body) > MAX_FRAME_BYTES:
        raise FrameError("input_budget_exceeded")
    return body


def inputs_from_bytes(body: bytes) -> FrozenInputs:
    if not isinstance(body, bytes) or len(body) > MAX_FRAME_BYTES:
        raise FrameError("input_budget_exceeded")
    try:
        document = json.loads(body.decode("utf-8"), object_pairs_hook=_document_fields,
                              parse_constant=_invalid_document_constant)
    except (ValueError, RecursionError) as exc:
        raise FrameError("invalid_inputs_document") from exc
    return inputs_from_document(document)
