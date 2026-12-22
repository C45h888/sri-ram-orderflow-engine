"""V1 request validation, independent of the input reader and transport."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal
from typing import Any, ClassVar, Collection, Literal

from market_service.runtime.horizons import LONG_HORIZONS_MS
from market_service.runtime.scope import Scope

SCHEMA_VERSION = 1
MAX_REQUEST_BYTES = 8 * 1024
MAX_RESULT_BYTES = 16 * 1024
INTERVAL_SECONDS = (10, 15, 30)
OPERATION_NAMES = (
    "ofi_exceedance", "ofi_intervals", "average_depth", "observations", "fit_evidence",
    "price_impact_fit", "depth_scaling_fit", "impact_diagnostic", "forward_features",
    "forward_pairs", "forward_fit", "forward_distribution", "forward_forecast",
    "terminal_threshold", "midpoint_target", "absorption_events", "wall_events",
    "flow_response_comparison", "hypothesis_test", "skill_decay", "discipline_audit",
)
_PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,12})?")
_SIGNED = re.compile(r"-?[0-9]{1,12}(?:\.[0-9]{1,12})?")
_SYMBOL = re.compile(r"[A-Z0-9]{1,32}")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]*")
_IDENTITY_FIELDS = ("schema_version", "operation", "symbol", "venue")
Status = Literal["ok", "insufficient", "refused", "error"]


def decimal_text(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("non-finite decimal")
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def wire_value(value: Any) -> Any:
    """Project typed values onto v1 JSON; no binary floats on the wire."""
    if value is None or type(value) in (str, int, bool):
        return value
    if isinstance(value, Decimal) or type(value) is float:
        return decimal_text(value if isinstance(value, Decimal) else Decimal(str(value)))
    if isinstance(value, (list, tuple)):
        return [wire_value(item) for item in value]
    if isinstance(value, dict) and all(type(key) is str for key in value):
        return {key: wire_value(item) for key, item in value.items()}
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: wire_value(getattr(value, field.name)) for field in fields(value)}
    raise TypeError("not a calculation wire value")


class InvalidRequest(ValueError):
    def __init__(self, code: str, field: str):
        self.code, self.field = code, field
        super().__init__(f"{code}: {field}")


class ResultTooLarge(ValueError):
    """The typed result exceeded the v1 response ceiling."""


@dataclass(frozen=True, slots=True)
class Reason:
    code: str
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "details": self.details}


@dataclass(frozen=True, slots=True)
class CalculationEnvelope:
    """One versioned result shape shared by every typed operation."""

    operation: str
    method_version: str
    policy_version: str
    request: dict[str, Any]
    status: Status
    reason: Reason | None
    snapshot: dict[str, Any]
    coverage: dict[str, Any]
    sources: list[dict[str, Any]]
    result: dict[str, Any] | None
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        if self.status not in ("ok", "insufficient", "refused", "error"):
            raise ValueError("unknown result status")
        if self.status == "ok" and (self.reason is not None or not isinstance(self.result, dict)):
            raise ValueError("an ok result requires a result object and no reason")
        if self.status != "ok" and (self.reason is None or self.result is not None):
            raise ValueError("a non-ok result requires a reason and no result")
        return wire_value({
            "schema_version": self.schema_version,
            "operation": self.operation,
            "method_version": self.method_version,
            "policy_version": self.policy_version,
            "request": self.request,
            "status": self.status,
            "reason": self.reason.to_dict() if self.reason is not None else None,
            "snapshot": self.snapshot,
            "coverage": self.coverage,
            "sources": self.sources,
            "result": self.result,
        })

    def to_bytes(self) -> bytes:
        payload = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True, allow_nan=False).encode("ascii")
        if len(payload) > MAX_RESULT_BYTES:
            raise ResultTooLarge(f"typed result exceeds {MAX_RESULT_BYTES} bytes")
        return payload


def validation_error(error: InvalidRequest) -> dict[str, Any]:
    """The separate validation shape; no domain result is fabricated."""
    return {"schema_version": SCHEMA_VERSION,
            "error": {"code": error.code, "fields": [error.field]}}


@dataclass(frozen=True, slots=True)
class ScopedRequest:
    """Base for discriminated, immutable offline request variants."""

    scope: Scope
    operation: ClassVar[str]

    def __post_init__(self) -> None:
        if not isinstance(self.scope, Scope) or not _SYMBOL.fullmatch(self.scope.symbol):
            raise InvalidRequest("invalid_scope", "symbol")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION, "operation": self.operation,
            **self.scope.to_state(),
            **{
                field.name: wire_value(getattr(self, field.name))
                for field in fields(self) if field.name != "scope"
            },
        }


@dataclass(frozen=True, slots=True)
class OFIRequest(ScopedRequest):
    operation: ClassVar[str] = "ofi_exceedance"
    target_price: Decimal
    horizon: str
    interval_seconds: int = 10
    fit_window_minutes: int = 30
    distribution_lookback_minutes: int = 120

    def __post_init__(self) -> None:
        ScopedRequest.__post_init__(self)
        price = self.target_price
        if (not isinstance(price, Decimal) or not price.is_finite() or price <= 0
                or price >= Decimal("1e12") or price.as_tuple().exponent < -12):
            raise InvalidRequest("invalid_price", "target_price")
        if not isinstance(self.horizon, str) or self.horizon not in LONG_HORIZONS_MS:
            raise InvalidRequest("unsupported_horizon", "horizon")
        if type(self.interval_seconds) is not int or self.interval_seconds not in INTERVAL_SECONDS:
            raise InvalidRequest("invalid_interval", "interval_seconds")
        for field, upper in (("fit_window_minutes", 120), ("distribution_lookback_minutes", 360)):
            value = getattr(self, field)
            if type(value) is not int or not 1 <= value <= upper:
                raise InvalidRequest("out_of_range", field)

    @property
    def horizon_ms(self) -> int:
        return LONG_HORIZONS_MS[self.horizon]


def request_fields(
    body: dict[str, Any], required: Collection[str] = (), optional: Collection[str] = (),
) -> Scope:
    """Validate one variant's field set and normalize its market identity."""
    for field in (*_IDENTITY_FIELDS, *required):
        if field not in body:
            raise InvalidRequest("missing_field", field)
    if set(body).difference(_IDENTITY_FIELDS, required, optional):
        raise InvalidRequest("unknown_field", "request")
    for field in ("symbol", "venue"):
        if type(body[field]) is not str or not body[field].isascii() or len(body[field]) > 32:
            raise InvalidRequest("invalid_scope", field)
    if not _SYMBOL.fullmatch(body["symbol"].strip().upper()):
        raise InvalidRequest("invalid_scope", "symbol")
    try:
        return Scope(body["symbol"], body["venue"])
    except ValueError as exc:
        raise InvalidRequest("invalid_scope", "venue") from exc


def integer(
    body: dict[str, Any], field: str, *, minimum: int, maximum: int, default: int | None = None,
) -> int:
    value = body.get(field, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise InvalidRequest("out_of_range", field)
    return value


def choice(
    body: dict[str, Any], field: str, choices: Collection[Any], *, default: Any = None,
) -> Any:
    value = body.get(field, default)
    if not any(type(value) is type(item) and value == item for item in choices):
        code = {"horizon": "unsupported_horizon", "interval_seconds": "invalid_interval"}
        raise InvalidRequest(code.get(field, "invalid_choice"), field)
    return value


def price(value: Any, field: str, *, signed: bool = False) -> Decimal:
    pattern = _SIGNED if signed else _PRICE
    code = "invalid_decimal" if signed else "invalid_price"
    if type(value) is not str or len(value) > 26 or pattern.fullmatch(value) is None:
        raise InvalidRequest(code, field)
    number = Decimal(value)
    if not signed and number <= 0:
        raise InvalidRequest(code, field)
    return Decimal(decimal_text(number))


def token(value: Any, field: str, max_length: int = 96) -> str:
    if type(value) is not str or len(value) > max_length or _TOKEN.fullmatch(value) is None:
        raise InvalidRequest("invalid_token", field)
    return value


def _parse_ofi(body: dict[str, Any]) -> OFIRequest:
    scope = request_fields(
        body, required=("target_price", "horizon"),
        optional=("interval_seconds", "fit_window_minutes", "distribution_lookback_minutes"),
    )
    return OFIRequest(
        scope, price(body["target_price"], "target_price"),
        choice(body, "horizon", LONG_HORIZONS_MS),
        interval_seconds=choice(body, "interval_seconds", INTERVAL_SECONDS, default=10),
        fit_window_minutes=integer(body, "fit_window_minutes", default=30, minimum=1, maximum=120),
        distribution_lookback_minutes=integer(
            body, "distribution_lookback_minutes", default=120, minimum=1, maximum=360,
        ),
    )


def request_operation_names() -> tuple[str, ...]:
    return OPERATION_NAMES


def _fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidRequest("duplicate_field", "request")
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise InvalidRequest("invalid_json_number", "request")


def parse_request(body: bytes) -> ScopedRequest:
    """Reject over-budget, malformed and unsupported requests before using input."""
    if not isinstance(body, bytes) or len(body) > MAX_REQUEST_BYTES:
        raise InvalidRequest("invalid_request_size", "request")
    try:
        fields = json.loads(body.decode("utf-8"), object_pairs_hook=_fields,
                            parse_constant=_invalid_constant)
    except InvalidRequest:
        raise
    except (ValueError, RecursionError) as exc:
        raise InvalidRequest("invalid_json", "request") from exc
    if not isinstance(fields, dict):
        raise InvalidRequest("expected_object", "request")
    if type(fields.get("schema_version")) is not int or fields["schema_version"] != SCHEMA_VERSION:
        raise InvalidRequest("unsupported_schema_version", "schema_version")
    operation = fields.get("operation")
    from .registry import OPERATIONS

    if type(operation) is not str or operation not in OPERATIONS:
        raise InvalidRequest("unknown_operation", "operation")
    return OPERATIONS[operation].parse(fields)
