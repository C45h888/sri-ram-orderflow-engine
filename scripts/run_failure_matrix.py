#!/usr/bin/env python3
"""Execute the Phase 3-4 live failure/refusal matrix against a scenario service.

Read-only: every case sends a request the service must REJECT or refuse; no
case mutates stores, triggers workers, or requires credentials. Domain refusals arrive as HTTP 200 with the full versioned envelope
carrying `status: "refused"` (the contract delivers refusal as an answer,
not as a transport error); only transport/size/content problems use 4xx/5xx.
Cases map to
docs/HERMES_STAGE3_4_RELEASE_MATRIX.md §"Live failure / refusal matrix" rows
1, 6, 7, 8 (transport/identity/size class); continuity-bearing stale/gap
cases need a seeded stack and stay with the staged run.

Usage (from inside the service's toolplane network):
  docker run --rm --network <project>_toolplane -v "$PWD/scripts:/s:ro" \
    --entrypoint python <client-image> -B /s/run_failure_matrix.py \
    --base-url http://market-scenarios-toolplane:8070
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import time
from urllib.parse import urlsplit

# schema_version precedes every other check ("validation precedes any input
# read"), so every syntactic case must carry it to reach the intended check.
BASE_REQUEST = {
    "schema_version": 1,
    "operation": "ofi_exceedance", "symbol": "SOLUSDT", "venue": "futures",
    "target_price": "101.05", "horizon": "15m",
}


def _cases() -> list[tuple[str, bytes, dict[str, str] | None, int, str | None]]:
    oversized = json.dumps({**BASE_REQUEST, "pad": "x" * 9000}).encode()
    return [
        ("wrong_pair", json.dumps({**BASE_REQUEST, "symbol": "BTCUSDT"}).encode(),
         {"Content-Type": "application/json"}, 200, "symbol_not_captured"),
        ("wrong_venue", json.dumps({**BASE_REQUEST, "venue": "spot"}).encode(),
         {"Content-Type": "application/json"}, 200, "symbol_not_captured"),
        ("wrong_horizon", json.dumps({**BASE_REQUEST, "horizon": "1h"}).encode(),
         {"Content-Type": "application/json"}, 200, "unsupported_horizon"),
        ("unknown_operation", json.dumps({**BASE_REQUEST, "operation": "made_up"}).encode(),
         {"Content-Type": "application/json"}, 400, "unknown_operation"),
        ("bad_price_format", json.dumps({**BASE_REQUEST, "target_price": "1o1.05"}).encode(),
         {"Content-Type": "application/json"}, 400, "invalid_price"),
        ("malformed_json", b"{not json",
         {"Content-Type": "application/json"}, 400, "invalid_json"),
        ("empty_body", b"", {"Content-Type": "application/json"}, 400, "invalid_json"),
        ("missing_content_type", json.dumps(BASE_REQUEST).encode(), None, 400,
         "invalid_content_type"),
        ("oversized_request", oversized,
         {"Content-Type": "application/json"}, 413, "invalid_request_size"),
    ]


def _wall_cases() -> list[tuple[str, bytes, dict[str, str] | None, int, str | None]]:
    # Wall request ceiling is 16 KiB (SCENARIO_WALL_MAX_REQUEST_BYTES); the
    # boundary must reject the FIRST byte over, not the last byte under.
    exact = (b'{"pad":"' + b'x' * (16 * 1024 - len('{"pad":"') - len('"}')) + b'"}')
    assert len(exact) == 16 * 1024, len(exact)
    return [
        ("wall_boundary_over", exact + b"x", {"Content-Type": "application/json"},
         413, "wall_analysis request exceeds configured limit"),
        # The exact-boundary body passes the size check and fails content
        # validation as a typed HTTP 200 error — the boundary is "> limit",
        # not ">=".
        ("wall_boundary_exact", exact, {"Content-Type": "application/json"},
         200, None),
        # Unparseable JSON is rejected 400; the wall route phrases it as its
        # own finite-JSON message.
        ("wall_malformed", b"{not json", {"Content-Type": "application/json"},
         400, None),
        ("wall_wrong_content_type", b"{}", {"Content-Type": "text/plain"},
         400, "invalid_content_type"),
    ]


def run_case(host: str, port: int, name: str, body: bytes,
             headers: dict[str, str] | None, want_status: int, want_code: str | None,
             timeout: float, path: str = "/v1/market/calculate") -> dict:
    started = time.monotonic()
    code = None
    reply_status = None
    error = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("POST", path, body, headers or {})
        response = conn.getresponse()
        reply_status = response.status
        raw = response.read(65536)
        conn.close()
        try:
            envelope = json.loads(raw.decode("utf-8"))
            reason = envelope.get("reason")
            if isinstance(reason, dict):
                code = reason.get("code")
            elif isinstance(reason, str):
                code = reason  # the wall route reports plain-string reasons
            elif isinstance(envelope.get("error"), dict):
                code = envelope["error"].get("code")
        except (ValueError, UnicodeDecodeError):
            code = "<unparseable>"
    except (OSError, http.client.HTTPException) as exc:
        error = f"{type(exc).__name__}: {exc}"
    elapsed = time.monotonic() - started
    ok = error is None and reply_status == want_status and (
        want_code is None or code == want_code)
    return {
        "case": name, "ok": ok, "want_status": want_status, "got_status": reply_status,
        "want_code": want_code, "got_code": code, "transport_error": error,
        "latency_ms": round(elapsed * 1000, 1),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--wall", action="store_true",
                        help="run the /v1/market/wall boundary cases instead")
    parser.add_argument("--latency-samples", type=int, default=0,
                        help="run N repeated refusal calls and report latency percentiles")
    parser.add_argument("--out")
    args = parser.parse_args()

    url = urlsplit(args.base_url)
    host, port = url.hostname, url.port or 80

    if args.latency_samples:
        import statistics
        case = next(c for c in _cases() if c[0] == "wrong_pair")
        latencies = []
        codes = set()
        for _ in range(args.latency_samples):
            row = run_case(host, port, case[0], case[1], case[2], case[3], case[4], args.timeout)
            assert row["ok"], f"refusal case failed mid-distribution: {row}"
            latencies.append(row["latency_ms"])
            codes.add(row["got_code"])
        payload = {
            "mode": "refusal-latency", "case": case[0], "calls": len(latencies),
            "reason_codes": sorted(codes),
            "latency_ms": {
                "min": min(latencies), "p50": round(statistics.median(latencies), 2),
                "p95": round(sorted(latencies)[int(0.95 * (len(latencies) - 1))], 2),
                "max": max(latencies),
            },
            "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        print(json.dumps(payload, indent=2))
        if args.out:
            with open(args.out, "w", encoding="utf-8") as out:
                json.dump(payload, out, indent=2)
                out.write("\n")
        return

    if args.wall:
        results = [run_case(host, port, name, body, headers, want_status, want_code,
                            args.timeout, path="/v1/market/wall")
                   for name, body, headers, want_status, want_code in _wall_cases()]
    else:
        results = [run_case(host, port, name, body, headers, want_status, want_code, args.timeout)
                   for name, body, headers, want_status, want_code in _cases()]

    passed = sum(1 for row in results if row["ok"])
    summary = {
        "base_url": args.base_url,
        "passed": passed, "total": len(results),
        "all_passed": passed == len(results),
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "results": results,
    }
    print(json.dumps(summary, indent=2))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as out:
            json.dump(summary, out, indent=2)
            out.write("\n")
    sys.exit(0 if summary["all_passed"] else 1)


if __name__ == "__main__":
    main()
