"""Bounded, pure input for offline ``microstructure_evidence`` ledger reads.

The acquisition boundary supplies the original scoped ledger columns (including
``inserted_at`` rounded **up** to epoch milliseconds), not replay/model claims
of when a fit was published. A legacy row can be read by exact ID but cannot
train Route B on its own. Route B accepts only separately supplied, trusted
offline exact-replay receipts, pinned to the evidence ID, fit ID, input hash and
full frozen row digest. The receipt is a fixture trust boundary; this module
does not verify a signature, attest live continuity or make wire requests into
evidence. In particular, arbitrary ledger ``coverage`` flags are not proof.

Histories carry one scope, cutoff and watermark, at most 32 rows and 32
receipts. The eligible predecessor set is independent of arrival order: use
distinct fit IDs, favor earliest finish when resolving overlapping half-open
blocks, and require every prior block to end strictly before the current fit's
actual extent starts. Capped reads do not establish a Route B population.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from decimal import Decimal
from typing import Any

from market_service.microstructure.contracts import (
    FIT_MODEL_VERSION, MICROSTRUCTURE_SCHEMA_VERSION, PriceImpactFit,
)
from market_service.microstructure.fitting_common import MIN_DEPTH_BLOCKS, MIN_OBSERVATIONS
from market_service.microstructure.ofi import DEPTH_ESTIMATOR
from market_service.runtime.scope import Scope

from .contracts import INTERVAL_SECONDS, decimal_text

FIT_HISTORY_VERSION = "fit-history-v1"
FIT_EVIDENCE_SERIES = "microstructure_evidence"
QUALITY_EVIDENCE_TYPE = "offline_exact_replay_v1"
MAX_FIT_HISTORY_ROWS = 32
MAX_EVIDENCE_ID_LENGTH = 128
MIN_DISTINCT_DEPTHS = 2
MAX_PRIOR_REFS = 8
_MAX_MS = 2**53 - 1
_HEX = re.compile(r"[0-9a-f]{64}")
_SYMBOL = re.compile(r"[A-Z0-9]{1,32}")
_DECIMAL = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_FIT_DECIMALS = ("alpha", "beta", "stderr_beta", "r2", "residual_std", "mean_ad", "tick_size")
_FIT_FIELDS = tuple(item.name for item in fields(PriceImpactFit))
_LEDGER_FIELDS = (
    "symbol", "venue", "evidence_id", "inserted_at_ms", "generated_at_ms", "schema_version",
    "interval_seconds", "window_start_ms", "window_end_ms", "tick_size", "depth_estimator",
    "input_hash", "model_version", "status", "price_impact_fit",
)


class FitHistoryError(ValueError):
    """Malformed or mismatched frozen fit-history input."""


def _int(value: Any, minimum: int = 1, maximum: int = _MAX_MS) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _token(value: Any) -> bool:
    return (type(value) is str and 0 < len(value) <= MAX_EVIDENCE_ID_LENGTH
            and value.isascii() and value.isprintable() and value.strip() == value)


def _hash(value: Any) -> bool:
    return type(value) is str and _HEX.fullmatch(value) is not None


def _digest(document: dict) -> str:
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def _size(value: Any) -> bool:
    return (type(value) is Decimal and value.is_finite() and len(value.as_tuple().digits) <= 96
            and -160 <= value.as_tuple().exponent <= 64 and value.adjusted() <= 64)


def _decimal(value: Any) -> Decimal:
    if (type(value) is str and len(value) <= 256 and _DECIMAL.fullmatch(value) is not None):
        value = Decimal(value)
    if not _size(value):
        raise FitHistoryError("invalid_fit_decimal")
    return value


def _scope(symbol: Any, venue: Any) -> Scope:
    # The ledger identity is already canonical. Do not silently normalize a
    # different stored identity, e.g. a fixture claiming a row was on `perps`.
    if (type(symbol) is not str or not _SYMBOL.fullmatch(symbol)
            or type(venue) is not str or venue not in ("spot", "futures")):
        raise FitHistoryError("invalid_ledger_scope")
    return Scope(symbol, venue)


def _closed_fields(value: Any, names: tuple[str, ...]) -> None:
    if type(value) is not dict or set(value) != set(names):
        raise FitHistoryError("invalid_fit_history_document")


def _json_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise FitHistoryError("duplicate_fit_field")
        result[name] = value
    return result


def _checked_fit(fit: PriceImpactFit) -> None:
    if type(fit) is not PriceImpactFit:
        raise FitHistoryError("invalid_ledger_price_fit")
    _scope(fit.symbol, fit.venue)
    if (not _int(fit.schema_version, 1, MICROSTRUCTURE_SCHEMA_VERSION)
            or not _int(fit.window_start_ms) or not _int(fit.window_end_ms)
            or not fit.window_start_ms < fit.window_end_ms
            or not _int(fit.interval_seconds, 1, 3600)
            or not _int(fit.n_observations, 0, 50_000)
            or not _int(fit.excluded_observations, 0, 50_000)
            or type(fit.heteroskedasticity_flag) is not bool or type(fit.sensitivity) is not bool
            or not all(_token(getattr(fit, name)) for name in (
                "fit_id", "model_version", "robust_se_method", "price_unit", "status",
            )) or not _hash(fit.input_hash)):
        raise FitHistoryError("invalid_ledger_price_fit")
    if (not all(_size(getattr(fit, name)) for name in ("alpha", "beta", "tick_size"))
            or fit.tick_size <= 0
            or fit.r2 is not None and not _size(fit.r2)):
        raise FitHistoryError("invalid_ledger_price_fit")
    for name in ("stderr_beta", "residual_std", "mean_ad"):
        item = getattr(fit, name)
        if item is not None and (not _size(item) or item < 0):
            raise FitHistoryError("invalid_ledger_price_fit")


def price_fit_to_document(fit: PriceImpactFit) -> dict[str, Any]:
    """Typed compact fit projection with canonical decimal strings."""
    document = {name: getattr(fit, name) for name in _FIT_FIELDS}
    for name in _FIT_DECIMALS:
        item = document[name]
        document[name] = None if item is None else decimal_text(item)
    return document


def _price_fit_from_document(value: Any) -> PriceImpactFit | None:
    if value is None:
        return None
    if type(value) is str and len(value) <= 4096:
        try:
            value = json.loads(value, object_pairs_hook=_json_fields)
        except (ValueError, RecursionError) as exc:
            raise FitHistoryError("invalid_ledger_price_fit") from exc
        if value is None:  # PG JSONB literal null, distinct from a malformed fit.
            return None
    _closed_fields(value, _FIT_FIELDS)
    return PriceImpactFit(**{
        name: _decimal(item) if name in _FIT_DECIMALS and item is not None else item
        for name, item in value.items()
    })


@dataclass(frozen=True, slots=True)
class FitEvidenceRow:
    """Original ledger columns plus the independently checked nested Route A fit."""

    scope: Scope
    evidence_id: str
    inserted_at_ms: int
    generated_at_ms: int
    schema_version: int
    interval_seconds: int
    window_start_ms: int
    window_end_ms: int
    tick_size: Decimal
    depth_estimator: str
    input_hash: str
    model_version: str
    status: str
    price_impact_fit: PriceImpactFit | None
    row_digest: str = field(init=False)

    def __post_init__(self) -> None:
        if type(self.scope) is not Scope:
            raise FitHistoryError("invalid_ledger_scope")
        _scope(self.scope.symbol, self.scope.venue)
        if (not all(_int(ts) for ts in (self.inserted_at_ms, self.generated_at_ms,
                                      self.window_start_ms, self.window_end_ms))
                or not self.window_start_ms < self.window_end_ms
                or not _int(self.schema_version, 1, MICROSTRUCTURE_SCHEMA_VERSION)
                or not _int(self.interval_seconds, 1, 3600)
                or not _size(self.tick_size) or self.tick_size <= 0
                or not _hash(self.input_hash)
                or not all(_token(item) for item in (
                    self.evidence_id, self.depth_estimator, self.model_version, self.status,
                ))):
            raise FitHistoryError("invalid_ledger_row")
        if self.price_impact_fit is not None:
            _checked_fit(self.price_impact_fit)
        object.__setattr__(self, "row_digest", _digest(_row_document(self)))

    def reference(self) -> dict[str, Any]:
        return {
            "series": FIT_EVIDENCE_SERIES, "evidence_id": self.evidence_id,
            "inserted_at_ms": self.inserted_at_ms, "start_ms": self.window_start_ms,
            "end_ms": self.window_end_ms,
        }


def _row_document(row: FitEvidenceRow) -> dict[str, Any]:
    doc = row.scope.to_state()
    for name in _LEDGER_FIELDS[2:]:
        item = getattr(row, name)
        if name == "tick_size":
            item = decimal_text(item)
        elif name == "price_impact_fit" and item is not None:
            item = price_fit_to_document(item)
        doc[name] = item
    return doc


def fit_evidence_row_from_ledger(row: Mapping[str, Any]) -> FitEvidenceRow:
    """Convert a named read's actual columns; never source identity from JSON."""
    try:
        return FitEvidenceRow(
            scope=_scope(row["symbol"], row["venue"]),
            **{name: row[name] for name in _LEDGER_FIELDS[2:-1] if name != "tick_size"},
            tick_size=_decimal(row["tick_size"]),
            price_impact_fit=_price_fit_from_document(row["price_impact_fit"]),
        )
    except (KeyError, TypeError) as exc:
        raise FitHistoryError("invalid_ledger_row") from exc


@dataclass(frozen=True, slots=True)
class FitQualityProof:
    proof_id: str
    evidence_type: str
    evidence_id: str
    fit_id: str
    fit_input_hash: str
    row_digest: str

    def __post_init__(self) -> None:
        if (type(self.evidence_type) is not str or self.evidence_type != QUALITY_EVIDENCE_TYPE
                or not all(_token(item) for item in (self.proof_id, self.evidence_id, self.fit_id))
                or not _hash(self.fit_input_hash) or not _hash(self.row_digest)):
            raise FitHistoryError("invalid_fit_quality_proof")


_PROOF_FIELDS = tuple(item.name for item in fields(FitQualityProof))


@dataclass(frozen=True, slots=True)
class FitHistory:
    scope: Scope
    cutoff_ms: int
    watermark: str
    rows: tuple[FitEvidenceRow, ...]
    capped: bool = False
    proofs: tuple[FitQualityProof, ...] = ()
    history_id: str = field(init=False)

    def __post_init__(self) -> None:
        if type(self.scope) is not Scope:
            raise FitHistoryError("invalid_ledger_scope")
        _scope(self.scope.symbol, self.scope.venue)
        if not _int(self.cutoff_ms) or not _token(self.watermark) or type(self.capped) is not bool:
            raise FitHistoryError("invalid_fit_history_source")
        if (type(self.rows) is not tuple or len(self.rows) > MAX_FIT_HISTORY_ROWS
                or type(self.proofs) is not tuple or len(self.proofs) > MAX_FIT_HISTORY_ROWS):
            raise FitHistoryError("fit_history_budget_exceeded")
        if (any(type(row) is not FitEvidenceRow for row in self.rows)
                or any(type(proof) is not FitQualityProof for proof in self.proofs)
                or len({proof.proof_id for proof in self.proofs}) != len(self.proofs)):
            raise FitHistoryError("invalid_fit_history_source")
        object.__setattr__(self, "rows", tuple(sorted(self.rows, key=lambda row: (
            row.inserted_at_ms, row.scope.symbol, row.scope.venue, row.evidence_id, row.row_digest,
        ))))
        object.__setattr__(self, "proofs", tuple(sorted(self.proofs, key=lambda proof: proof.proof_id)))
        object.__setattr__(self, "history_id", "fits-" + _digest(_history_payload(self)))

    def source_ref(self) -> dict[str, Any]:
        return {
            "series": FIT_EVIDENCE_SERIES, "history_id": self.history_id,
            "scope": self.scope.to_state(), "cutoff_ms": self.cutoff_ms,
            "watermark": self.watermark, "returned_rows": len(self.rows), "capped": self.capped,
        }

    def quality_proof(self, row: FitEvidenceRow) -> FitQualityProof | None:
        """A receipt cannot prove some *other* row or a partial estimation extent."""
        fit = row.price_impact_fit
        interval_ms = row.interval_seconds * 1_000
        if (fit is None or fit.excluded_observations or row.window_start_ms % interval_ms
                or row.window_end_ms % interval_ms
                or fit.n_observations != (row.window_end_ms - row.window_start_ms) // interval_ms):
            return None
        return next((proof for proof in self.proofs if (
            proof.evidence_id, proof.fit_id, proof.fit_input_hash, proof.row_digest,
        ) == (row.evidence_id, fit.fit_id, fit.input_hash, row.row_digest)), None)


def _history_payload(history: FitHistory) -> dict[str, Any]:
    return {
        "fit_history_version": FIT_HISTORY_VERSION, "series": FIT_EVIDENCE_SERIES,
        "scope": history.scope.to_state(), "cutoff_ms": history.cutoff_ms,
        "watermark": history.watermark, "capped": history.capped,
        "rows": [_row_document(row) for row in history.rows],
        "proofs": [{name: getattr(proof, name) for name in _PROOF_FIELDS} for proof in history.proofs],
    }


def fit_history_to_document(history: FitHistory) -> dict[str, Any]:
    """Serialize a trusted offline input, not a model-facing result or source reference."""
    if type(history) is not FitHistory:
        raise FitHistoryError("invalid_fit_history_source")
    return {**_history_payload(history), "history_id": history.history_id}


def fit_history_from_document(document: dict[str, Any]) -> FitHistory:
    _closed_fields(document, (
        "fit_history_version", "series", "scope", "cutoff_ms", "watermark", "capped",
        "rows", "proofs", "history_id",
    ))
    if (document["fit_history_version"] != FIT_HISTORY_VERSION
            or document["series"] != FIT_EVIDENCE_SERIES):
        raise FitHistoryError("invalid_fit_history_version")
    _closed_fields(document["scope"], ("symbol", "venue"))
    for name in ("rows", "proofs"):
        if type(document[name]) is not list or len(document[name]) > MAX_FIT_HISTORY_ROWS:
            raise FitHistoryError("fit_history_budget_exceeded")
    for row in document["rows"]:
        _closed_fields(row, _LEDGER_FIELDS)
    for proof in document["proofs"]:
        _closed_fields(proof, _PROOF_FIELDS)
    history = FitHistory(
        scope=_scope(**document["scope"]), cutoff_ms=document["cutoff_ms"],
        watermark=document["watermark"], capped=document["capped"],
        rows=tuple(fit_evidence_row_from_ledger(row) for row in document["rows"]),
        proofs=tuple(FitQualityProof(**proof) for proof in document["proofs"]),
    )
    if history.history_id != document["history_id"]:
        raise FitHistoryError("fit_history_id_mismatch")
    return history


def _source_reason(history: FitHistory, scope: Scope, read_at_ms: int) -> str | None:
    if history.scope != scope:
        return "fit_history_scope_mismatch"
    if history.cutoff_ms > read_at_ms:
        return "fit_history_cutoff_after_read"
    return None


def _context_reason(
    row: FitEvidenceRow, scope: Scope, tick_size: Decimal, cutoff_ms: int, as_of_ms: int,
    interval_seconds: int | None = None,
) -> str | None:
    if row.scope != scope:
        return "scope_mismatch"
    if row.inserted_at_ms > cutoff_ms:
        return "late_insert"
    if not row.window_end_ms <= row.generated_at_ms <= min(row.inserted_at_ms, as_of_ms):
        return "invalid_fit_clock"
    if row.tick_size != tick_size:
        return "tick_mismatch"
    if row.model_version != FIT_MODEL_VERSION or row.depth_estimator != DEPTH_ESTIMATOR:
        return "incompatible_method"
    if row.interval_seconds not in INTERVAL_SECONDS or (
        interval_seconds is not None and row.interval_seconds != interval_seconds
    ):
        return "interval_mismatch"
    fit = row.price_impact_fit
    if fit is None or fit.status not in ("validated", "provisional"):
        return "ineligible_fit"
    interval_ms = row.interval_seconds * 1_000
    if (
        (fit.symbol, fit.venue) != (row.scope.symbol, row.scope.venue)
        or (fit.tick_size, fit.model_version, fit.interval_seconds) != (
            row.tick_size, row.model_version, row.interval_seconds,
        ) or (fit.window_start_ms, fit.window_end_ms, fit.input_hash, fit.status) != (
            row.window_start_ms, row.window_end_ms, row.input_hash, row.status,
        ) or fit.schema_version != row.schema_version or fit.sensitivity
        or fit.robust_se_method != "HC0" or fit.price_unit != "ticks"
        or fit.fit_id != f"beta-{fit.input_hash[:16]}"
        or fit.n_observations < MIN_OBSERVATIONS
        or row.window_start_ms % interval_ms or row.window_end_ms % interval_ms
        or fit.n_observations + fit.excluded_observations != (row.window_end_ms - row.window_start_ms) // interval_ms
    ):
        return "incompatible_fit_context"
    return None


def lookup_fit_evidence(
    history: FitHistory | None, *, scope: Scope, tick_size: Decimal,
    read_at_ms: int, as_of_ms: int, evidence_id: str,
) -> tuple[FitEvidenceRow | None, str | None]:
    if history is None:
        return None, "source_unavailable"
    problem = _source_reason(history, scope, read_at_ms)
    if problem is not None:
        return None, problem
    if history.capped:
        return None, "fit_history_capped"
    matches = {
        row.row_digest: row for row in history.rows
        if row.scope == scope and row.evidence_id == evidence_id and row.inserted_at_ms <= history.cutoff_ms
    }
    if not matches:
        return None, "evidence_not_found"
    if len(matches) != 1:
        return None, "conflicting_evidence_id"
    row = next(iter(matches.values()))
    return row, _context_reason(row, scope, tick_size, history.cutoff_ms, as_of_ms)


@dataclass(frozen=True, slots=True)
class PriorFits:
    rows: tuple[FitEvidenceRow, ...] = ()
    reason: str | None = None
    excluded: tuple[tuple[str, int], ...] = ()


def prior_fit_blocks(
    history: FitHistory | None, *, scope: Scope, tick_size: Decimal, interval_seconds: int,
    read_at_ms: int, as_of_ms: int, current_fit_start_ms: int, current_fit_id: str,
) -> PriorFits:
    if history is None:
        return PriorFits(reason="insufficient_prior_blocks")
    problem = _source_reason(history, scope, read_at_ms)
    if problem is not None or history.capped:
        return PriorFits(reason=problem or "fit_history_capped")
    exclusions: Counter[str] = Counter()
    candidates: list[FitEvidenceRow] = []
    evidence_ids: dict[str, set[str]] = {}
    for row in history.rows:
        if row.scope == scope and row.inserted_at_ms <= history.cutoff_ms:
            evidence_ids.setdefault(row.evidence_id, set()).add(row.row_digest)
    for row in history.rows:
        code = _context_reason(row, scope, tick_size, history.cutoff_ms, as_of_ms, interval_seconds)
        if code is not None:
            exclusions[code] += 1
            continue
        fit = row.price_impact_fit
        assert fit is not None
        if len(evidence_ids[row.evidence_id]) > 1:
            code = "conflicting_evidence_id"
        elif row.window_end_ms >= current_fit_start_ms or fit.fit_id == current_fit_id:
            code = "not_strictly_prior"
        elif fit.beta <= 0 or fit.mean_ad is None or fit.mean_ad <= 0:
            code = "ineligible_fit"
        elif history.quality_proof(row) is None:
            code = "quality_unproved"
        if code is not None:
            exclusions[code] += 1
        else:
            candidates.append(row)

    # Conflicting numeric summaries cannot corroborate the same fit ID even
    # if independently supplied with different, otherwise well-formed IDs.
    by_fit: dict[str, set[str]] = {}
    for row in candidates:
        fit = row.price_impact_fit
        assert fit is not None
        by_fit.setdefault(fit.fit_id, set()).add(_digest(price_fit_to_document(fit)))
    selected: list[FitEvidenceRow] = []
    distinct_depths: set[Decimal] = set()
    seen: set[str] = set()
    for row in sorted(candidates, key=lambda r: (
        r.window_end_ms, r.window_start_ms, r.inserted_at_ms, r.evidence_id,
    )):
        fit = row.price_impact_fit
        assert fit is not None and fit.mean_ad is not None
        if len(by_fit[fit.fit_id]) > 1:
            exclusions["conflicting_fit_id"] += 1
        elif fit.fit_id in seen:
            exclusions["duplicate_fit_id"] += 1
        else:
            seen.add(fit.fit_id)
            if selected and selected[-1].window_end_ms > row.window_start_ms:
                exclusions["overlapping_prior_block"] += 1
            else:
                selected.append(row)
                distinct_depths.add(fit.mean_ad)
    reason = None
    if len(selected) < MIN_DEPTH_BLOCKS:
        reason = "insufficient_prior_blocks"
    elif len(distinct_depths) < MIN_DISTINCT_DEPTHS:
        reason = "insufficient_distinct_depths"
    return PriorFits(tuple(selected), reason, tuple(sorted(exclusions.items())))
