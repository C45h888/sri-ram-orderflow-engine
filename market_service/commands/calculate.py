"""Evaluate a Stage 2B request against a saved offline frame or input bundle."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from market_service.market_calculation.contracts import (
    MAX_REQUEST_BYTES, InvalidRequest, parse_request, validation_error,
)
from market_service.market_calculation.frame import MAX_FRAME_BYTES, FrameError
from market_service.market_calculation.inputs import inputs_from_bytes
from market_service.market_calculation.registry import evaluate, input_problem


def _read(path: str, limit: int) -> bytes:
    if path == "-":
        return sys.stdin.buffer.read(limit + 1)
    with Path(path).open("rb") as stream:
        return stream.read(limit + 1)


def _emit(body: bytes) -> None:
    sys.stdout.buffer.write(body + b"\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, help="typed request JSON file (or '-' for stdin)")
    parser.add_argument("--frame", required=True, help="saved frame/input bundle (or '-' for stdin)")
    args = parser.parse_args(argv)
    if args.request == args.frame == "-":
        parser.error("only one input can read from stdin")

    try:
        request = parse_request(_read(args.request, MAX_REQUEST_BYTES))
    except (InvalidRequest, OSError, ValueError) as exc:
        error = exc if isinstance(exc, InvalidRequest) else InvalidRequest(
            "request_unreadable", "request",
        )
        _emit(json.dumps(validation_error(error), separators=(",", ":")).encode("ascii"))
        return 2

    try:
        inputs = inputs_from_bytes(_read(args.frame, MAX_FRAME_BYTES))
    except FrameError as exc:
        # A saved input that cannot be verified is an operational input error,
        # not a market-domain refusal. A valid non-offline/capped frame still
        # reaches evaluate() and keeps its domain disposition.
        envelope = input_problem(request, "error", exc.code)
    except (OSError, ValueError):
        envelope = input_problem(request, "error", "source_unavailable")
    else:
        envelope = evaluate(request, inputs)
    _emit(envelope.to_bytes())
    return 1 if envelope.status == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
