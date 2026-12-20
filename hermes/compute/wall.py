"""Trusted pure wall calculations for the isolated compute service.

No model code is accepted here. The Hermes plugin validates and compacts
probe slices, then sends a closed operation/scope/params/inputs document.
This module validates that document and returns bounded derived metrics.
"""

from __future__ import annotations

import math

_OPS = ("snapshot", "levels", "balance", "context")
_DEFAULTS = {"side": "both", "band_bps": 100.0, "min_notional": 0.0, "top_n": 5}
_WALL_FIELDS = ("price", "qty", "notional", "spot_qty", "fut_qty", "spot_pct", "ratio")
_ZONE_FIELDS = ("lo", "hi", "n_levels", "qty", "notional", "cum_notional")
_RUNG_FIELDS = ("price", "qty", "cum_qty")
_TOP_FIELDS = ("price", "qty", "window_qty", "notional")
_WALL_MIGRATION_FIELDS = (
    "events", "walls", "keystone", "keystone_travel", "wall_band",
    "densest_clusters", "level_absorption", "depth_at_keystone",
    "scorecard_factors", "keystone_holds_scorecard",
)
_PATH_ABSORPTION_FIELDS = (
    "entry", "keystone", "bid_floor", "fuel_ratio", "simulated_ascent",
    "simulated_descent", "fall_short_level", "wall_concentration",
    "tbr_oi_combo",
)
_ABSORPTION_FIELDS = ("walls", "absorption")
_MAX_WALL_ROWS = 200
_MAX_ZONES = 100
_MAX_RUNGS = 50
_MAX_TOP = 50


class _Invalid(ValueError):
    pass


def _number(value, name, *, positive=False, nonneg=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Invalid(f"{name} must be a finite number")
    if not math.isfinite(value):
        raise _Invalid(f"{name} must be a finite number")
    if positive and value <= 0:
        raise _Invalid(f"{name} must be positive")
    if nonneg and value < 0:
        raise _Invalid(f"{name} must be non-negative")
    return value


def _integer(value, name, *, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Invalid(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise _Invalid(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise _Invalid(f"{name} must be <= {maximum}")
    return value


def _finite_json(value):
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _Invalid("inputs contain a non-finite number")
        return
    if isinstance(value, list):
        for item in value:
            _finite_json(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise _Invalid("inputs contain a non-string key")
            _finite_json(item)
        return
    raise _Invalid("inputs contain a non-JSON value")


def _exact_keys(mapping, required, optional, name):
    if not isinstance(mapping, dict):
        raise _Invalid(f"{name} must be an object")
    keys = set(mapping)
    missing = set(required) - keys
    if missing:
        raise _Invalid(f"{name} missing key(s): {', '.join(sorted(missing))}")
    extra = keys - set(required) - set(optional)
    if extra:
        raise _Invalid(f"{name} has unknown key(s): {', '.join(sorted(extra))}")


def _validate_wall_rows(rows, name):
    if not isinstance(rows, list) or len(rows) > _MAX_WALL_ROWS:
        raise _Invalid(f"{name} must be a list of at most {_MAX_WALL_ROWS} walls")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise _Invalid(f"{name}[{index}] must be an object")
        if not set(("price", "qty", "notional")) <= set(row):
            raise _Invalid(f"{name}[{index}] needs price, qty, notional")
        extra = set(row) - set(_WALL_FIELDS)
        if extra:
            raise _Invalid(f"{name}[{index}] has unknown key(s): {', '.join(sorted(extra))}")
        _number(row["price"], f"{name}[{index}].price", positive=True)
        _number(row["notional"], f"{name}[{index}].notional", nonneg=True)
        if "qty" in row:
            _number(row["qty"], f"{name}[{index}].qty", nonneg=True)
        for key in ("spot_qty", "fut_qty"):
            if key in row:
                _number(row[key], f"{name}[{index}].{key}", nonneg=True)
        for key in ("spot_pct", "ratio"):
            if key in row:
                _number(row[key], f"{name}[{index}].{key}")


def _validate_book_walls(book, name="inputs.book_walls"):
    _exact_keys(book, ("bids", "asks"), (), name)
    _validate_wall_rows(book["bids"], f"{name}.bids")
    _validate_wall_rows(book["asks"], f"{name}.asks")


def _validate_zones(rows):
    if not isinstance(rows, list) or len(rows) > _MAX_ZONES:
        raise _Invalid(f"inputs.ask_zones must be a list of at most {_MAX_ZONES} buckets")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise _Invalid(f"inputs.ask_zones[{index}] must be an object")
        extra = set(row) - set(_ZONE_FIELDS)
        if extra:
            raise _Invalid(f"inputs.ask_zones[{index}] has unknown key(s)")
        for key in ("lo", "hi"):
            if key not in row:
                raise _Invalid(f"inputs.ask_zones[{index}].{key} is required")
            _number(row[key], f"inputs.ask_zones[{index}].{key}", positive=True)
        for key in ("qty", "notional", "cum_notional"):
            if key not in row:
                raise _Invalid(f"inputs.ask_zones[{index}].{key} is required")
            _number(row[key], f"inputs.ask_zones[{index}].{key}", nonneg=True)
        if "n_levels" in row:
            _integer(row["n_levels"], f"inputs.ask_zones[{index}].n_levels", minimum=0)


def _validate_rungs(rows):
    if not isinstance(rows, list) or len(rows) > _MAX_RUNGS:
        raise _Invalid(f"inputs.absorption_ladder must be a list of at most {_MAX_RUNGS} rungs")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise _Invalid(f"inputs.absorption_ladder[{index}] must be an object")
        extra = set(row) - set(_RUNG_FIELDS)
        if extra:
            raise _Invalid(f"inputs.absorption_ladder[{index}] has unknown key(s)")
        for key in _RUNG_FIELDS:
            if key not in row:
                raise _Invalid(f"inputs.absorption_ladder[{index}].{key} is required")
        _number(row["price"], f"inputs.absorption_ladder[{index}].price", positive=True)
        _number(row["qty"], f"inputs.absorption_ladder[{index}].qty", nonneg=True)
        _number(row["cum_qty"], f"inputs.absorption_ladder[{index}].cum_qty", nonneg=True)


def _validate_top_rows(rows):
    if not isinstance(rows, list) or len(rows) > _MAX_TOP:
        raise _Invalid(f"inputs.top_density_bids must be a list of at most {_MAX_TOP} rows")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise _Invalid(f"inputs.top_density_bids[{index}] must be an object")
        extra = set(row) - set(_TOP_FIELDS)
        if extra:
            raise _Invalid(f"inputs.top_density_bids[{index}] has unknown key(s)")
        for key in _TOP_FIELDS:
            if key not in row:
                raise _Invalid(f"inputs.top_density_bids[{index}].{key} is required")
        _number(row["price"], f"inputs.top_density_bids[{index}].price", positive=True)
        for key in ("qty", "window_qty", "notional"):
            _number(row[key], f"inputs.top_density_bids[{index}].{key}", nonneg=True)


def _validate_published_dict(value, allowed_fields, name, *, max_lists=None):
    if not isinstance(value, dict):
        raise _Invalid(f"{name} must be an object")
    extra = set(value) - set(allowed_fields)
    if extra:
        raise _Invalid(f"{name} has unknown key(s): {', '.join(sorted(extra))}")
    if max_lists:
        for key, cap in max_lists.items():
            if key in value and isinstance(value[key], list) and len(value[key]) > cap:
                raise _Invalid(f"{name}.{key} exceeds {cap} rows")


def _validate_request(req):
    _exact_keys(req, ("operation", "scope", "params", "inputs"), (), "request")
    operation = req["operation"]
    if operation not in _OPS:
        raise _Invalid(f"unknown wall operation: {operation!r}")

    scope = req["scope"]
    _exact_keys(scope, ("symbol", "venue"), (), "scope")
    symbol = scope["symbol"]
    if (not isinstance(symbol, str) or not 1 <= len(symbol) <= 32
            or not symbol.isascii()
            or not (symbol.replace("-", "").replace("_", "").isalnum())):
        raise _Invalid("scope.symbol must be 1-32 ASCII letters/digits/underscore/hyphen")
    if scope["venue"] not in ("futures", "spot"):
        raise _Invalid("scope.venue must be futures or spot")

    params = req["params"]
    if not isinstance(params, dict) or set(params) - set(_DEFAULTS):
        raise _Invalid("params contains an unknown key")
    if "side" in params and params["side"] not in ("both", "bid", "ask"):
        raise _Invalid("params.side must be both, bid, or ask")
    if "band_bps" in params:
        _number(params["band_bps"], "params.band_bps")
        if not 1 <= params["band_bps"] <= 2000:
            raise _Invalid("params.band_bps must be between 1 and 2000")
    if "min_notional" in params:
        _number(params["min_notional"], "params.min_notional", nonneg=True)
    if "top_n" in params:
        _integer(params["top_n"], "params.top_n", minimum=1, maximum=20)

    inputs = req["inputs"]
    if not isinstance(inputs, dict):
        raise _Invalid("inputs must be an object")
    _finite_json(inputs)

    if operation in ("levels", "balance"):
        _exact_keys(inputs, ("mid", "mid_source", "book_walls"), (), "inputs")
        _number(inputs["mid"], "inputs.mid", positive=True)
        if not isinstance(inputs["mid_source"], str) or not inputs["mid_source"]:
            raise _Invalid("inputs.mid_source must be a non-empty string")
        _validate_book_walls(inputs["book_walls"])
        return

    if operation == "snapshot":
        _exact_keys(
            inputs,
            ("mid", "mid_source", "book_walls", "ask_zones", "absorption_ladder",
             "top_density_bids", "keystones", "ask_ladder", "wall_migration"),
            ("absorption",),
            "inputs",
        )
        _number(inputs["mid"], "inputs.mid", positive=True)
        if not isinstance(inputs["mid_source"], str) or not inputs["mid_source"]:
            raise _Invalid("inputs.mid_source must be a non-empty string")
        _validate_book_walls(inputs["book_walls"])
        _validate_zones(inputs["ask_zones"])
        _validate_rungs(inputs["absorption_ladder"])
        _validate_top_rows(inputs["top_density_bids"])
        _validate_published_dict(
            inputs["keystones"], ("fut", "spot"), "inputs.keystones")
        for key in ("fut", "spot"):
            if key in inputs["keystones"] and not isinstance(inputs["keystones"][key], dict):
                raise _Invalid(f"inputs.keystones.{key} must be an object")
        _validate_published_dict(
            inputs["ask_ladder"],
            ("price", "hi_limit", "step", "total_qty", "total_notional"),
            "inputs.ask_ladder",
        )
        for key in ("price", "hi_limit", "step"):
            if key not in inputs["ask_ladder"]:
                raise _Invalid(f"inputs.ask_ladder.{key} is required")
            _number(inputs["ask_ladder"][key], f"inputs.ask_ladder.{key}", positive=True)
        for key in ("total_qty", "total_notional"):
            if key not in inputs["ask_ladder"]:
                raise _Invalid(f"inputs.ask_ladder.{key} is required")
            _number(inputs["ask_ladder"][key], f"inputs.ask_ladder.{key}", nonneg=True)
        _validate_published_dict(
            inputs["wall_migration"], _WALL_MIGRATION_FIELDS, "inputs.wall_migration",
            max_lists={"events": 12, "densest_clusters": 6, "level_absorption": 5})
        if "absorption" in inputs:
            _validate_published_dict(
                inputs["absorption"], _ABSORPTION_FIELDS, "inputs.absorption",
                max_lists={"walls": 3, "absorption": 5})
        return

    # context
    _exact_keys(
        inputs,
        ("mid", "mid_source", "keystones", "wall_migration", "path_absorption"),
        ("absorption",),
        "inputs",
    )
    _number(inputs["mid"], "inputs.mid", positive=True)
    if not isinstance(inputs["mid_source"], str) or not inputs["mid_source"]:
        raise _Invalid("inputs.mid_source must be a non-empty string")
    _validate_published_dict(inputs["keystones"], ("fut", "spot"), "inputs.keystones")
    for key in ("fut", "spot"):
        if key in inputs["keystones"] and not isinstance(inputs["keystones"][key], dict):
            raise _Invalid(f"inputs.keystones.{key} must be an object")
    _validate_published_dict(
        inputs["wall_migration"], _WALL_MIGRATION_FIELDS, "inputs.wall_migration",
        max_lists={"events": 12, "densest_clusters": 6, "level_absorption": 5})
    _validate_published_dict(
        inputs["path_absorption"], _PATH_ABSORPTION_FIELDS, "inputs.path_absorption",
        max_lists={"simulated_ascent": 5, "simulated_descent": 5})
    if "absorption" in inputs:
        _validate_published_dict(
            inputs["absorption"], _ABSORPTION_FIELDS, "inputs.absorption",
            max_lists={"walls": 3, "absorption": 5})


def validate_request(req):
    try:
        _validate_request(req)
    except _Invalid as exc:
        return str(exc)
    return None


def _params(params):
    merged = dict(_DEFAULTS)
    merged.update(params)
    return {
        "side": merged["side"],
        "band_bps": float(merged["band_bps"]),
        "min_notional": float(merged["min_notional"]),
        "top_n": int(merged["top_n"]),
    }


def _round(value, digits=6):
    out = round(float(value), digits)
    return 0.0 if out == 0 else out


def _distance(price, mid):
    move = float(price) - float(mid)
    return _round(move / float(mid) * 10_000.0), _round(move / float(mid) * 100.0)


def _wall_rows(book_walls, mid, params):
    side = params["side"]
    band_bps = params["band_bps"]
    min_notional = params["min_notional"]
    out = []
    for row_side, list_key in (("bid", "bids"), ("ask", "asks")):
        if side != "both" and side != row_side:
            continue
        for wall in book_walls[list_key]:
            distance_bps, distance_pct = _distance(wall["price"], mid)
            if abs(distance_bps) > band_bps:
                continue
            if float(wall["notional"]) < min_notional:
                continue
            row = {
                "side": row_side,
                "price": wall["price"],
                "qty": wall["qty"],
                "notional": wall["notional"],
                "distance_bps": distance_bps,
                "distance_pct": distance_pct,
            }
            for key in ("spot_qty", "fut_qty", "spot_pct", "ratio"):
                if key in wall:
                    row[key] = wall[key]
            out.append(row)
    out.sort(key=lambda item: (-float(item["notional"]), float(item["price"]), item["side"]))
    return out


def _levels(inputs, params):
    mid = float(inputs["mid"])
    matched = _wall_rows(inputs["book_walls"], mid, params)
    walls = matched[:params["top_n"]]
    return {
        "mid": inputs["mid"],
        "mid_source": inputs["mid_source"],
        "side": params["side"],
        "band_bps": params["band_bps"],
        "min_notional": params["min_notional"],
        "top_n": params["top_n"],
        "matched": len(matched),
        "returned": len(walls),
        "truncated_by_top_n": len(matched) > len(walls),
        "walls": walls,
    }


def _balance(inputs, params):
    mid = float(inputs["mid"])
    rows = _wall_rows(
        inputs["book_walls"], mid,
        {**params, "side": "both"},
    )
    sides = {}
    for side in ("bid", "ask"):
        selected = [row for row in rows if row["side"] == side]
        qty = sum(float(row["qty"]) for row in selected)
        notional = sum(float(row["notional"]) for row in selected)
        sides[side] = {
            "wall_count": len(selected),
            "qty": _round(qty),
            "notional": _round(notional),
        }
    bid, ask = sides["bid"], sides["ask"]
    return {
        "mid": inputs["mid"],
        "mid_source": inputs["mid_source"],
        "band_bps": params["band_bps"],
        "min_notional": params["min_notional"],
        "bid": bid,
        "ask": ask,
        "total_wall_count": bid["wall_count"] + ask["wall_count"],
        "net_notional": _round(bid["notional"] - ask["notional"]),
        "bid_ask_notional_ratio": (
            _round(bid["notional"] / ask["notional"]) if ask["notional"] > 0 else None
        ),
        "bid_ask_qty_ratio": (
            _round(bid["qty"] / ask["qty"]) if ask["qty"] > 0 else None
        ),
    }


def _keystone_distance(keystones, side, mid):
    row = keystones.get(side) if isinstance(keystones, dict) else None
    if not isinstance(row, dict):
        return None
    price = row.get("keystone")
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    bps, pct = _distance(price, mid)
    return {"price": price, "distance_bps": bps, "distance_pct": pct}


def _snapshot(inputs, params):
    mid = float(inputs["mid"])
    matched = _wall_rows(inputs["book_walls"], mid, params)
    walls = matched[:params["top_n"]]
    zones = sorted(inputs["ask_zones"], key=lambda row: float(row["lo"]))
    nearest = []
    for zone in zones[:params["top_n"]]:
        bps, pct = _distance(zone["lo"], mid)
        item = dict(zone)
        item["lo_distance_bps"] = bps
        item["lo_distance_pct"] = pct
        nearest.append(item)
    published = {
        "keystones": inputs["keystones"],
        "top_density_bids": inputs["top_density_bids"],
        "ask_ladder": inputs["ask_ladder"],
        "absorption_ladder": inputs["absorption_ladder"],
        "wall_migration": inputs["wall_migration"],
    }
    if "absorption" in inputs:
        published["absorption"] = inputs["absorption"]
    return {
        "mid": inputs["mid"],
        "mid_source": inputs["mid_source"],
        "params": params,
        "published": published,
        "derived": {
            "walls_matched": len(matched),
            "walls_returned": len(walls),
            "truncated_by_top_n": len(matched) > len(walls),
            "walls": walls,
            "ask_ladder_nearest": nearest,
        },
    }


def _context(inputs, params):
    mid = float(inputs["mid"])
    wall_migration = inputs["wall_migration"]
    band = wall_migration.get("wall_band")
    band_distances = {"bid_floor": None, "entry": None, "ask_target": None}
    if isinstance(band, dict):
        for key in ("bid_floor", "entry", "ask_target"):
            price = band.get(key)
            if (not isinstance(price, bool) and isinstance(price, (int, float))
                    and math.isfinite(price) and price > 0):
                bps, pct = _distance(price, mid)
                band_distances[key] = {
                    "price": price, "distance_bps": bps, "distance_pct": pct,
                }
    walls_map = wall_migration.get("walls")
    migration_walls = []
    if isinstance(walls_map, dict):
        for key, qty in walls_map.items():
            try:
                price = float(key)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price) or price <= 0:
                continue
            if (isinstance(qty, bool) or not isinstance(qty, (int, float))
                    or not math.isfinite(qty)):
                continue
            bps, pct = _distance(price, mid)
            migration_walls.append({
                "price": price, "qty": qty,
                "distance_bps": bps, "distance_pct": pct,
            })
        migration_walls.sort(key=lambda item: (-float(item["qty"]), float(item["price"])))
        migration_walls = migration_walls[:params["top_n"]]
    published = {
        "wall_migration": wall_migration,
        "path_absorption": inputs["path_absorption"],
    }
    if "absorption" in inputs:
        published["absorption"] = inputs["absorption"]
    return {
        "mid": inputs["mid"],
        "mid_source": inputs["mid_source"],
        "published": published,
        "derived": {
            "keystone_distance_bps": {
                "fut": _keystone_distance(inputs["keystones"], "fut", mid),
                "spot": _keystone_distance(inputs["keystones"], "spot", mid),
            },
            "wall_band_distances": band_distances,
            "migration_walls": migration_walls,
        },
    }


def analyze(req):
    """Run one validated wall operation and return a bounded reply dict."""
    error = validate_request(req)
    if error:
        return {"status": "error", "reason": error}
    operation = req["operation"]
    params = _params(req["params"])
    inputs = req["inputs"]
    try:
        if operation == "levels":
            result = _levels(inputs, params)
        elif operation == "balance":
            result = _balance(inputs, params)
        elif operation == "snapshot":
            result = _snapshot(inputs, params)
        else:
            result = _context(inputs, params)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return {"status": "error", "reason": "wall operation inputs could not be evaluated"}
    return {"status": "ok", "result": result}
