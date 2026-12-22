"""Build or score frozen midpoint targets from local JSON, never from live stores."""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from market_service.microstructure.contracts import (
    MICROSTRUCTURE_SCHEMA_VERSION, OrderBookEvent,
)
from market_service.microstructure.target_hypothesis import build_target_hypothesis
from market_service.microstructure.target_replay import score_target_history
from market_service.runtime.horizons import HORIZON_NAMES


def _invalid_constant(token: str) -> None:
    raise ValueError(f"{token} is not a JSON number")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    row = {}
    for key, value in pairs:
        if key in row:
            raise ValueError(f"duplicate JSON key {key!r}")
        row[key] = value
    return row


def _read_json(path: str, label: str) -> Any:
    options = dict(parse_float=Decimal, parse_constant=_invalid_constant,
                   object_pairs_hook=_unique_keys)
    source = "stdin" if path == "-" else repr(path)
    try:
        if path == "-":
            return json.load(sys.stdin, **options)
        with Path(path).expanduser().open(encoding="utf-8") as stream:
            return json.load(stream, **options)
    except (OSError, RuntimeError, ValueError, ArithmeticError) as exc:
        raise ValueError(f"cannot read {label} JSON from {source}: {exc}") from exc


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label} must be a non-empty string without surrounding whitespace")
    return value


def _scope(row: dict[str, Any], label: str) -> tuple[str, str]:
    return (_text(row.get("symbol"), f"{label}.symbol").upper(),
            _text(row.get("venue"), f"{label}.venue"))


def _uint(value: Any, label: str) -> int:
    # Accept legacy integer strings, but not bools or silently truncated decimals.
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _event(value: Any, label: str) -> OrderBookEvent:
    row = _object(value, label)
    if row.get("event_type", "best_quote_transition") != "best_quote_transition":
        raise ValueError(f"{label}.event_type must be best_quote_transition")
    quality = row.get("source_quality")
    if quality is None:
        # Never promote an unlabeled legacy transition to exact-feed quality.
        quality = "unclassified_legacy"
    _text(quality, f"{label}.source_quality")
    schema_version = row.get("schema_version", MICROSTRUCTURE_SCHEMA_VERSION)
    if type(schema_version) is not int or schema_version != MICROSTRUCTURE_SCHEMA_VERSION:
        raise ValueError(f"{label}.schema_version must be {MICROSTRUCTURE_SCHEMA_VERSION}")
    if row.get("l2") is not None:
        _object(row["l2"], f"{label}.l2")
    quotes = {}
    for name in ("previous", "current"):
        prefix = f"{label}.{name}"
        quote = _object(row.get(name), prefix).copy()
        quote["symbol"], quote["venue"] = _scope(quote, prefix)
        for key in ("exchange_ts_ms", "received_ts_ms", "update_id"):
            quote[key] = _uint(quote.get(key), f"{prefix}.{key}")
        quotes[name] = quote
    try:
        event = OrderBookEvent.from_dict({
            **row, **quotes, "source_quality": quality, "schema_version": schema_version,
        })
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise ValueError(f"{label} is not a valid order-book event: {exc}") from exc
    if not event.contribution.is_finite() or any(
        not value.is_finite() for quote in (event.previous, event.current)
        for value in (quote.bid_price, quote.bid_qty, quote.ask_price, quote.ask_qty)
    ):
        raise ValueError(f"{label} contains a non-finite price, quantity or contribution")
    return event


def _spans(document: Any) -> list[dict[str, Any]]:
    rows = document.get("degraded_spans") if isinstance(document, dict) else document
    if not isinstance(rows, list):
        raise ValueError("spans JSON must be a list or contain a degraded_spans list")
    spans = []
    for i, value in enumerate(rows):
        label = f"degraded_spans[{i}]"
        row = _object(value, label)
        start = _uint(row.get("start_ts_ms"), f"{label}.start_ts_ms")
        end = _uint(row.get("end_ts_ms"), f"{label}.end_ts_ms")
        if end < start:
            raise ValueError(f"{label} ends before it starts")
        if row.get("quality") is not None:
            _text(row["quality"], f"{label}.quality")
        for key in ("symbol", "venue"):
            if key in row:
                _text(row[key], f"{label}.{key}")
        spans.append({**row, "start_ts_ms": start, "end_ts_ms": end})
    return spans


def _tape(document: Any) -> tuple[list[OrderBookEvent], list[dict[str, Any]]]:
    rows = document
    spans = []
    if isinstance(document, dict):
        rows = document.get("events", document.get("tape"))
        if document.get("degraded_spans") is not None:
            spans = _spans(document)
    if not isinstance(rows, list):
        raise ValueError("tape JSON must be a list of order-book events or contain events/tape")
    return [_event(row, f"tape[{i}]") for i, row in enumerate(rows)], spans


def _nested(row: dict[str, Any], key: str) -> dict[str, Any]:
    value = row.get(key)
    return {} if value is None else _object(value, key)


def _hypotheses(document: Any) -> list[dict[str, Any]]:
    if isinstance(document, list):
        rows = document
    else:
        row = _object(document, "hypotheses JSON")
        if row.get("operation") == "midpoint_target":
            if (type(row.get("schema_version")) is not int or row["schema_version"] != 1
                    or row.get("status") != "ok" or row.get("reason") is not None):
                raise ValueError("expected a successful v1 midpoint_target envelope")
            result = _object(row.get("result"), "midpoint_target result")
            snapshot = _object(row.get("snapshot"), "midpoint_target snapshot")
            if (not snapshot.get("id") or result.get("source_snapshot_id") != snapshot["id"]
                    or result.get("as_of_ms") != snapshot.get("as_of_ms")
                    or result.get("anchor_update_id") != snapshot.get("anchor_update_id")
                    or not isinstance(result.get("reference_quote"), dict)
                    or result.get("publication_time_source") != "not_recorded_offline"
                    or "published_at_ms" in result):
                raise ValueError("invalid offline midpoint_target provenance")
            rows = [result]
        elif "hypotheses" in row:
            rows = row["hypotheses"]
        elif row.get("target_hypothesis") is not None:
            rows = [row["target_hypothesis"]]
        elif "hypothesis_id" in row:
            rows = [row]
        else:
            record = _object(row["record"], "record") if "record" in row else row
            run = _nested(record, "run_record")
            state = _nested(run, "deterministic_state") or _nested(record, "deterministic_state")
            hypothesis = _nested(state, "acquisition").get("target_hypothesis")
            if hypothesis is None:
                hypothesis = _nested(record, "calculations").get("target_hypothesis")
            if hypothesis is None:
                raise ValueError("no target_hypothesis found in hypotheses JSON")
            rows = [hypothesis]
    if not isinstance(rows, list) or not rows:
        raise ValueError("hypotheses must be a non-empty JSON list or a target hypothesis object")
    hypotheses = []
    for i, value in enumerate(rows):
        label = f"hypotheses[{i}]"
        row = _object(value, label)
        _text(row.get("hypothesis_id"), f"{label}.hypothesis_id")
        _scope(row, label)
        if row.get("horizon") not in HORIZON_NAMES:
            raise ValueError(f"{label}.horizon must be one of {', '.join(HORIZON_NAMES)}")
        hypotheses.append(row)
    return hypotheses


def _build(args: argparse.Namespace) -> dict[str, Any]:
    events, spans = _tape(_read_json(args.tape, "tape"))
    if not events:
        raise ValueError("no_intervals: no captured quote for target")
    latest = events[-1].current
    symbol = latest.symbol if args.symbol is None else _text(args.symbol, "--symbol").upper()
    venue = latest.venue if args.venue is None else _text(args.venue, "--venue")
    for i, event in enumerate(events):
        if any((quote.symbol, quote.venue) != (symbol, venue)
               for quote in (event.previous, event.current)):
            raise ValueError(f"tape[{i}] market scope mismatch: expected {symbol} {venue}")
        if event.previous.exchange_ts_ms > event.current.exchange_ts_ms:
            raise ValueError(f"tape[{i}] previous quote follows its current quote")
        try:
            event.previous.validate()
            event.current.validate()
        except ValueError as exc:
            raise ValueError(f"invalid quote in tape[{i}]: {exc}") from exc
    spans = [span for span in spans if span.get("symbol", symbol).upper() == symbol
             and span.get("venue", venue) == venue]
    return build_target_hypothesis(
        events, symbol=symbol, venue=venue, target_price=args.target, horizon=args.horizon,
        invalidation_price=args.invalidation, degraded_spans=spans,
    )


def _score_documents(args: argparse.Namespace) -> tuple[Any, Any, list[dict[str, Any]] | None]:
    if args.input is not None:
        bundle = _object(_read_json(args.input, "score input"), "score input")
        if not {"hypotheses", "tape"} <= bundle.keys():
            raise ValueError("score input requires separate hypotheses and tape fields")
        if extra := bundle.keys() - {"hypotheses", "tape", "spans"}:
            raise ValueError(f"unknown score input fields: {', '.join(sorted(extra))}")
        spans = _spans(bundle["spans"]) if "spans" in bundle else None
        return bundle["hypotheses"], bundle["tape"], spans
    return (_read_json(args.hypotheses, "hypotheses"), _read_json(args.tape, "tape"),
            _spans(_read_json(args.spans, "spans")) if args.spans is not None else None)


def _score(args: argparse.Namespace) -> dict[str, Any]:
    hypotheses_doc, tape_doc, spans_override = _score_documents(args)
    hypotheses = _hypotheses(hypotheses_doc)
    events, spans = _tape(tape_doc)
    if spans_override is not None:
        spans = spans_override
    tape_markets = {(event.current.symbol, event.current.venue) for event in events}
    for hypothesis in hypotheses:
        market = hypothesis["symbol"].upper(), hypothesis["venue"]
        if tape_markets and market not in tape_markets:
            raise ValueError(f"score tape market scope mismatch: no events for {' '.join(market)}")
    # Replay owns continuity, invalid-quote gaps, first passage and censoring.
    report = score_target_history(hypotheses, events, degraded_spans=spans)
    for hypothesis, score in zip(hypotheses, report["scores"]):
        # The scorer treats an absent field as issuance at the anchor. No other
        # timestamp in a legacy run establishes when the target was issued.
        score["publication_time_source"] = (
            "supplied" if "published_at_ms" in hypothesis else "assumed_as_of"
        )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser(
        "build", help="freeze a hypothesis at the last quote in a historical tape",
        description="Build offline at the last quote. Does not record a publication time.",
    )
    build.add_argument("tape", help="tape JSON path, or '-' for stdin")
    build.add_argument("--target", required=True, help="target price in quote currency")
    build.add_argument("--invalidation", help="optional opposite-side invalidation price")
    build.add_argument("--horizon", required=True, choices=HORIZON_NAMES)
    build.add_argument("--symbol", help="instrument; defaults to the latest tape quote")
    build.add_argument("--venue", help="venue; defaults to the latest tape quote")

    score = commands.add_parser(
        "score", help="score frozen hypotheses on separate later tape",
        description=("Supply later tape with the anchor quote (the first transition's predecessor "
                     "can provide it). A missing published_at_ms is assumed to be as_of_ms; "
                     "this does not verify live publication provenance."),
    )
    score.add_argument("--hypotheses", help="hypothesis, midpoint envelope or legacy record JSON")
    score.add_argument("--tape", help="later order-book events JSON path, or '-' for stdin")
    score.add_argument("--spans", help="JSON path or '-' to replace any embedded degraded spans")
    score.add_argument(
        "--input", help="JSON bundle path or '-' for stdin: {hypotheses, tape, optional spans}",
    )

    args = parser.parse_args(argv)
    if args.command == "score":
        paths = (args.hypotheses, args.tape, args.spans)
        if args.input is not None and any(path is not None for path in paths):
            score.error("--input cannot be combined with --hypotheses, --tape or --spans")
        if args.input is None and (args.hypotheses is None or args.tape is None):
            score.error("provide --hypotheses and --tape, or --input")
        if paths.count("-") > 1:
            score.error("only one file can be read from stdin; use --input - for a JSON bundle")

    try:
        result = _build(args) if args.command == "build" else _score(args)
        print(json.dumps(result, indent=2, allow_nan=False))
    except (ValueError, ArithmeticError) as exc:
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
