#!/usr/bin/env python3
"""Measure market_read probe latency (Phase 3-4 release-matrix sampler).

Read-only: repeated `POST /tool/ns.read` against a probe door, recording
per-call wall latency and the response status. Produces p50/p95/p99 plus an
optional JSON evidence file. No store credentials are needed or accepted —
the probe door is the reader edge and enforces its own identity.

Run against a toolplane-reachable probe, e.g. from inside the network:

    docker run --rm --network <project>_toolplane \
      -v "$PWD/scripts:/s:ro" -v "$PWD/docs/artifacts:/out" \
      --entrypoint python <client-image> -B /s/measure_probe_latency.py \
      --url http://calculation:8050 --samples 120 --out /out/probe_p95_baseline.json

Phase 3-4 matrix row: "Probe p95 (market_read)". Run a baseline pass and a
second pass during scenario load; record both evidence files.
"""
from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.error
import urllib.request


def call_once(url: str, body: dict, timeout: float) -> tuple[float, int | None, str]:
    started = time.perf_counter()
    try:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read().decode("utf-8", "replace")
            return (time.perf_counter() - started) * 1000.0, resp.status, payload
    except urllib.error.HTTPError as exc:
        return (time.perf_counter() - started) * 1000.0, exc.code, exc.read().decode("utf-8", "replace")[:400]
    except Exception as exc:  # connection errors count as failed samples
        return (time.perf_counter() - started) * 1000.0, None, f"{type(exc).__name__}: {exc}"[:400]


def percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    if not ordered:
        return float("nan")
    index = min(len(ordered) - 1, max(0, round(pct / 100.0 * (len(ordered) - 1))))
    return ordered[index]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://calculation:8050")
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--namespace", default="raw.latest")
    parser.add_argument("--symbol", default="SOLUSDT")
    parser.add_argument("--mode", default="view")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--out", help="write the evidence JSON here")
    parser.add_argument("--label", default="baseline", help="evidence label, e.g. baseline|during-scenario-load")
    args = parser.parse_args()

    url = args.url.rstrip("/") + "/tool/ns.read"
    body = {"namespace": args.namespace, "mode": args.mode, "symbol": args.symbol}

    for _ in range(max(0, args.warmup)):
        call_once(url, body, args.timeout)

    latencies: list[float] = []
    statuses: dict[str, int] = {}
    errors: list[str] = []
    envelope_statuses: dict[str, int] = {}
    for index in range(args.samples):
        latency, http_status, payload = call_once(url, body, args.timeout)
        latencies.append(latency)
        statuses[str(http_status)] = statuses.get(str(http_status), 0) + 1
        if http_status is None:
            errors.append(payload)
        else:
            try:
                envelope = json.loads(payload)
                key = str(envelope.get("status", "<missing>"))
                envelope_statuses[key] = envelope_statuses.get(key, 0) + 1
            except json.JSONDecodeError:
                envelope_statuses["<unparseable>"] = envelope_statuses.get("<unparseable>", 0) + 1

    summary = {
        "label": args.label,
        "url": args.url,
        "namespace": args.namespace,
        "mode": args.mode,
        "samples": len(latencies),
        "http_statuses": statuses,
        "envelope_statuses": envelope_statuses,
        "latency_ms": {
            "min": round(min(latencies), 3) if latencies else None,
            "mean": round(statistics.fmean(latencies), 3) if latencies else None,
            "p50": round(percentile(latencies, 50), 3) if latencies else None,
            "p95": round(percentile(latencies, 95), 3) if latencies else None,
            "p99": round(percentile(latencies, 99), 3) if latencies else None,
            "max": round(max(latencies), 3) if latencies else None,
        },
        "connection_errors": len(errors),
        "first_error": errors[0] if errors else None,
        "measured_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    print(json.dumps(summary, indent=2))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as out:
            json.dump(summary, out, indent=2)
            out.write("\n")


if __name__ == "__main__":
    main()
