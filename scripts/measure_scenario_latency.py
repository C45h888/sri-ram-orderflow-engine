#!/usr/bin/env python3
"""Measure typed calculation-service latency for Phase 3-4 (read-only).

Run from the toolplane network against the pinned ``market-scenarios``
service.  Each ``--request-file`` may contain either a raw typed request or
an evidence fixture containing a ``request`` object; repeated files are
sampled separately (for example one live ``ok`` request and one
qualified-null/refusal request).  The service remains read-only: this script
only issues ``POST /v1/market/calculate`` (or a chosen path) and records
wall-clock latency, HTTP/envelope status, reason code and response bytes.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100.0 * (len(ordered) - 1))))
    return ordered[index]


def _load_request(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(document, dict) and isinstance(document.get("request"), dict):
        return document["request"]
    if not isinstance(document, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return document


def _call(url: str, body: bytes, *, timeout: float) -> dict[str, Any]:
    started = time.perf_counter()
    request = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    http_status: int | None = None
    error: str | None = None
    raw = b""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            http_status = response.status
            raw = response.read(17 * 1024)
    except urllib.error.HTTPError as exc:
        http_status = exc.code
        raw = exc.read(17 * 1024)
    except Exception as exc:  # noqa: BLE001 — transport failure is a sample
        error = f"{type(exc).__name__}: {exc}"
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    envelope: dict[str, Any] = {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
        if isinstance(parsed, dict):
            envelope = parsed
    except (UnicodeDecodeError, ValueError):
        if http_status is not None:
            error = error or "unparseable_response"
    reason = envelope.get("reason")
    code = reason.get("code") if isinstance(reason, dict) else reason
    return {
        "latency_ms": elapsed_ms,
        "http_status": http_status,
        "envelope_status": envelope.get("status"),
        "reason_code": code,
        "response_bytes": len(raw),
        "transport_error": error,
    }


def _summary(label: str, samples: list[dict[str, Any]]) -> dict[str, Any]:
    latencies = [row["latency_ms"] for row in samples]
    statuses: dict[str, int] = {}
    for row in samples:
        key = str(row["envelope_status"] or row["http_status"])
        statuses[key] = statuses.get(key, 0) + 1
    return {
        "label": label,
        "samples": len(samples),
        "http_statuses": {
            str(status): sum(1 for row in samples if row["http_status"] == status)
            for status in sorted({row["http_status"] for row in samples}, key=str)
        },
        "envelope_statuses": statuses,
        "reason_codes": sorted({str(row["reason_code"]) for row in samples if row["reason_code"]}),
        "transport_errors": sum(1 for row in samples if row["transport_error"]),
        "latency_ms": {
            "min": round(min(latencies), 3) if latencies else None,
            "p50": round(_percentile(latencies, 50), 3) if latencies else None,
            "p95": round(_percentile(latencies, 95), 3) if latencies else None,
            "p99": round(_percentile(latencies, 99), 3) if latencies else None,
            "max": round(max(latencies), 3) if latencies else None,
            "mean": round(statistics.fmean(latencies), 3) if latencies else None,
        },
        "response_bytes": {
            "min": min((row["response_bytes"] for row in samples), default=None),
            "max": max((row["response_bytes"] for row in samples), default=None),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://market-scenarios-toolplane:8070/v1/market/calculate")
    parser.add_argument("--request-file", action="append", type=Path, default=[],
                        help="request or fixture JSON; may be repeated")
    parser.add_argument("--target-price", help="build the approved OFI pilot request with this target")
    parser.add_argument("--samples", type=int, default=50)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--duration", type=float, default=0.0,
                        help="if >0, keep sampling this request until both samples and duration are reached")
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--label", default="scenario-latency")
    parser.add_argument("--out")
    args = parser.parse_args()

    specs: list[tuple[str, dict[str, Any]]] = []
    for path in args.request_file:
        specs.append((path.stem, _load_request(path)))
    if not specs:
        if not args.target_price:
            parser.error("provide --request-file or --target-price")
        specs.append(("pilot", {
            "schema_version": 1, "operation": "ofi_exceedance",
            "symbol": "SOLUSDT", "venue": "futures",
            "target_price": args.target_price, "horizon": "15m",
            "interval_seconds": 10, "fit_window_minutes": 20,
            "distribution_lookback_minutes": 20,
        }))

    results: list[dict[str, Any]] = []
    for label, request in specs:
        body = json.dumps(request, sort_keys=True, separators=(",", ":")).encode("utf-8")
        for _ in range(max(0, args.warmup)):
            _call(args.url, body, timeout=args.timeout)
        samples: list[dict[str, Any]] = []
        started = time.monotonic()
        while True:
            if len(samples) >= args.samples and (
                args.duration <= 0 or time.monotonic() - started >= args.duration
            ):
                break
            samples.append(_call(args.url, body, timeout=args.timeout))
            if args.duration <= 0 and len(samples) >= args.samples:
                break
        results.append(_summary(label, samples))

    payload = {
        "label": args.label,
        "url": args.url,
        "recorded_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "results": results,
    }
    print(json.dumps(payload, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
