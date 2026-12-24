"""Generate the Hermes model schema and typed calculation wire contract.

The Hermes image does not ship market_service, so the generated JSON artifact
is committed under hermes/plugins/market and checked for drift by tests.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .contracts import SCHEMA_VERSION
from .live_tools import (
    DIAGNOSTIC_ARGUMENTS, PILOT_ARGUMENTS, PILOT_HORIZON, PILOT_OPERATION, PILOT_SCOPE,
)
from .results import RESULT_SHAPES

SCENARIO_SCHEMA_PATH = Path("hermes/plugins/market/scenario_schemas.json")
_WIRE_TYPES = {str: "string", int: "integer", bool: "boolean",
               dict: "object", list: "array", type(None): "null"}


def _tool(
    name: str, flag: str, description: str, arguments: dict,
    *, extra_properties: dict | None = None,
) -> dict[str, Any]:
    properties = {
        "operation": {"type": "string", "enum": list(arguments)},
        "symbol": {"type": "string", "enum": [PILOT_SCOPE.symbol]},
        "venue": {"type": "string", "enum": [PILOT_SCOPE.venue]},
        **(extra_properties or {}),
    }
    return {
        "name": f"market.{name}",
        "exposed": f"market_{name}",
        "enabled_by": flag,
        "description": description,
        "parameters": {
            "type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False,
        },
        "wire_version": SCHEMA_VERSION,
        "arguments": arguments,
        "result_fields": {
            operation: {
                name: [_WIRE_TYPES[kind] for kind in types]
                for name, types in RESULT_SHAPES[operation].items()
            }
            for operation in arguments
        },
    }


SCENARIO_TOOL_SCHEMA: dict[str, Any] = {
    "tools": [
        _tool(
            "scenario", "MARKET_SCENARIO_ENABLED",
            "Use ofi_exceedance for the frequency of historical OFI crossing the flow "
            "threshold implied by an explicit price target. This measures flow exceedance. "
            "A request for price-touch odds or a terminal price forecast is outside this tool's scope. "
            "Call directly with the requested target, scope and supported horizon. The server "
            "selects the tape and returns snapshot, coverage and expiry. Report any refusal or outage.",
            {PILOT_OPERATION: PILOT_ARGUMENTS},
            extra_properties={
                "target_price": {
                    "type": "string", "pattern": "^[0-9]{1,12}(\\.[0-9]{1,12})?$",
                    "description": "Finite positive target price as a decimal string.",
                },
                "horizon": {"type": "string", "enum": [PILOT_HORIZON]},
            },
        ),
        _tool(
            "diagnostics", "MARKET_DIAGNOSTICS_ENABLED",
            "Call directly for one fresh measurement on server-selected tape. Use ofi_intervals "
            "for bounded detail from closed OFI buckets. Use average_depth for event-weighted "
            "displayed best-quote depth. Use observations for matched flow, depth and midpoint-change "
            "samples. Use price_impact_fit for a fresh same-interval impact fit. Read published OFI "
            "windows or saved fit evidence with market_read. Cite snapshot, coverage and sources, "
            "and disclose any capped detail or unavailable result.",
            DIAGNOSTIC_ARGUMENTS,
        ),
    ]
}


def render() -> str:
    return json.dumps(SCENARIO_TOOL_SCHEMA, indent=2) + "\n"


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--output", type=Path, default=SCENARIO_SCHEMA_PATH)
    args = parser.parse_args()
    body = render()
    if args.check:
        if not args.output.is_file() or args.output.read_text(encoding="utf-8") != body:
            print("Regenerate the Hermes schema with market_service.market_calculation.hermes_schema")
            return 1
    else:
        args.output.write_text(body, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
