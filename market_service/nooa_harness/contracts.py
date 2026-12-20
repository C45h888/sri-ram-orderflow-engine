"""Legacy import path for the calculation adapter validators."""

from market_service.calculations.adapter_contracts import (
    ContractViolation,
    _utc_iso as _utc_iso,
    as_contract_error,
    contract_error_entry,
    require_float,
    require_list_of_pairs,
    strict_call,
)

__all__ = [
    "ContractViolation",
    "as_contract_error",
    "contract_error_entry",
    "require_float",
    "require_list_of_pairs",
    "strict_call",
]
