#!/usr/bin/env python3
"""Sample published-fact freshness via the probe (Phase 3-4 matrix row).

Read-only: repeated `POST /tool/ns.read` (mode=view) for each declared
namespace, recording the envelope status and any age fields found
(`age_ms` / `computed_at_ms` / `observed_at_ms`). Summarises min/median/max
age per namespace over the sampling window. Freshness doctrine: durable
freshness comes from the capture watermark; these probe ages are the
published-projection view the model actually sees.

Usage (from inside the probe's toolplane network):
  docker run --rm --network <project>_toolplane -v "$PWD/scripts:/s:ro" \
    --entrypoint python <client-image> -B /s/measure_freshness.py \
    --url http://calculation:8050 --samples 20 --interval 2
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.error
import urllib.request

DEFAULT_NAMESPACES = "raw.latest,derivatives.latest,micro.status,substrate.oi,substrate.tape"


def find_keys(node, wanted: set[str], found: dict, depth: int = 0) -> None:
    if depth > 8 or len(found) == len(wanted):
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if key in wanted and key not in found and isinstance(value, (int, float)):
                found[key] = value
            else:
                find_keys(value, wanted, found, depth + 1)
    elif isinstance(node, list):
        for item in node[:20]:
            find_keys(item, wanted, found, depth + 1)


def read_once(url: str, namespace: str, timeout: float, *, mode: str = "view",
              count: int | None = None) -> dict:
    payload: dict = {"namespace": namespace, "mode": mode}
    if count is not None:
        payload["count"] = count
    body = json.dumps(payload).encode()
    request = urllib.request.Request(
        f"{url.rstrip('/')}/tool/ns.read", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            status = payload.get("status", "<missing>")
            found: dict = {}
            find_keys(
                payload.get("data", {}),
                {"age_ms", "computed_at_ms", "observed_at_ms",
                 "committed_update_id", "committed_exchange_ts_ms",
                 "last_quote_seq", "last_raw_seq", "updated_at_ms"},
                found,
            )
            return {"status": status, **found}
    except urllib.error.HTTPError as exc:
        return {"status": f"http_{exc.code}"}
    except Exception as exc:  # transport failure is a sample, not a crash
        return {"status": f"transport:{type(exc).__name__}"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://calculation:8050")
    parser.add_argument("--namespaces", default=DEFAULT_NAMESPACES)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--mode", default="view")
    parser.add_argument("--count", type=int, default=None)
    parser.add_argument("--out")
    args = parser.parse_args()

    namespaces = [name.strip() for name in args.namespaces.split(",") if name.strip()]
    series: dict[str, list[dict]] = {name: [] for name in namespaces}
    for _ in range(args.samples):
        for name in namespaces:
            series[name].append(read_once(
                args.url, name, args.timeout, mode=args.mode, count=args.count))
        if args.interval:
            time.sleep(args.interval)

    summary: dict[str, dict] = {}
    for name, samples in series.items():
        ages = [sample["age_ms"] for sample in samples if "age_ms" in sample]
        statuses: dict[str, int] = {}
        for sample in samples:
            statuses[sample["status"]] = statuses.get(sample["status"], 0) + 1
        summary[name] = {
            "samples": len(samples),
            "statuses": statuses,
            "age_ms": {
                "min": round(min(ages), 1) if ages else None,
                "median": round(statistics.median(ages), 1) if ages else None,
                "max": round(max(ages), 1) if ages else None,
                "n": len(ages),
            },
            "last_computed_at_ms": next(
                (s["computed_at_ms"] for s in reversed(samples) if "computed_at_ms" in s), None),
            "watermark": {
                key: next((s[key] for s in reversed(samples) if key in s), None)
                for key in ("committed_update_id", "committed_exchange_ts_ms",
                            "last_quote_seq", "last_raw_seq", "updated_at_ms")
            },
        }

    payload = {
        "url": args.url, "namespaces": namespaces, "samples_per_namespace": args.samples,
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "summary": summary,
    }
    print(json.dumps(payload, indent=2))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as out:
            json.dump(payload, out, indent=2)
            out.write("\n")


if __name__ == "__main__":
    main()
