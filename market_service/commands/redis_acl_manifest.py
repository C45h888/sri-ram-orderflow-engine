"""Generate/check the Redis image's snapshot of the declared probe surface."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from market_service.runtime.redis_store import NAMESPACES
from market_service.runtime.surface import readable_redis_ids

DEFAULT_PATH = Path("docker-redis/interpret_namespaces.json")


def render() -> str:
    result = {
        ns_id: {"kind": NAMESPACES[ns_id].kind, "template": NAMESPACES[ns_id].template}
        for ns_id in readable_redis_ids()
    }
    return json.dumps(result, sort_keys=True, indent=2) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    body = render()
    if args.check:
        if not args.output.is_file() or args.output.read_text(encoding="utf-8") != body:
            print("Redis probe ACL manifest is missing or stale; run redis_acl_manifest without --check")
            return 1
    else:
        args.output.write_text(body, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
