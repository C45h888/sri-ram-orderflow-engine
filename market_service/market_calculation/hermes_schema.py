"""One owner for the Hermes typed-scenario input schema.

The Hermes image does not ship market_service, so the generated JSON artifact
is committed under hermes/plugins/market and checked for drift by tests.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

SCENARIO_SCHEMA_PATH = Path("hermes/plugins/market/scenario_schemas.json")

SCENARIO_TOOL_SCHEMA: dict[str, Any] = {
    "tools": [
        {
            "name": "market.scenario",
            "exposed": "market_scenario",
            "description": (
                "Run the approved read-only market scenario calculation. Currently only "
                "ofi_exceedance for SOLUSDT futures, 15m horizon with 10s buckets and 20m "
                "fit/distribution windows. Returns a versioned typed result with snapshot, "
                "coverage and expiry; never a target-touch probability. Do not use compute "
                "as a fallback for a refused or unavailable scenario."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {
                        "type": "string",
                        "enum": ["ofi_exceedance"],
                        "description": "The closed scenario operation.",
                    },
                    "symbol": {
                        "type": "string",
                        "enum": ["SOLUSDT"],
                        "description": "Approved capture scope symbol.",
                    },
                    "venue": {
                        "type": "string",
                        "enum": ["futures"],
                        "description": "Approved capture scope venue.",
                    },
                    "target_price": {
                        "type": "string",
                        "pattern": "^[0-9]{1,12}(\\.[0-9]{1,12})?$",
                        "description": "Finite positive target price as a decimal string.",
                    },
                    "horizon": {
                        "type": "string",
                        "enum": ["15m"],
                        "description": "Approved horizon.",
                    },
                },
                "required": ["operation", "symbol", "venue", "target_price", "horizon"],
                "additionalProperties": False,
            },
        }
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
            print("Hermes scenario schema is stale; regenerate from market_service.market_calculation.hermes_schema")
            return 1
    else:
        args.output.write_text(body, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
