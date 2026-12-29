"""Pure hard-trade-v1 pipeline over one frozen evidence snapshot.

admission -> regime -> location -> setup -> trigger -> risk -> score/vetoes.
A failed mandatory gate stops the pipeline; later evidence cannot rescue it.
No I/O, no clock, no environment, no Hermes/runtime imports. The journal
history used by the re-entry veto is an explicit input.
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

from . import admission as admission_gate
from . import contracts, facts, setups, strategy_v1 as s


def _gates() -> list[dict[str, Any]]:
    return [contracts.gate_result(name, "SKIP", None) for name in contracts.GATE_NAMES]


def _set_gate(gates: list[dict[str, Any]], name: str, status: str, reason: str | None = None) -> None:
    for gate in gates:
        if gate["gate"] == name:
            gate["status"] = status
            gate["reason_code"] = reason
            return
    raise KeyError(name)


def _envelope(
    snapshot: dict[str, Any], request: dict[str, str], *,
    decision: str = "NO_TRADE",
    regime: str | None = None,
    location: str | None = None,
    setup: str | None = None,
    direction: str | None = None,
    entry: Decimal | None = None,
    invalidation: Decimal | None = None,
    target: Decimal | None = None,
    rr: Decimal | None = None,
    score: int | None = None,
    gates: list[dict[str, Any]] | None = None,
    vetoes: list[str] | None = None,
    reason_codes: list[str] | None = None,
    evidence_gaps: list[dict[str, Any]] | None = None,
    expiry_ms: int | None = None,
) -> dict[str, Any]:
    gates = gates if gates is not None else _gates()
    vetoes = vetoes or []
    reason_codes = reason_codes or []
    evidence_gaps = evidence_gaps or []
    content = {
        "tick_version": s.TICK_POLICY_VERSION,
        "request": dict(request),
        "decision": decision,
        "regime": regime,
        "location": location,
        "setup": setup,
        "direction": direction,
        "entry_reference": facts.out_price(entry),
        "invalidation_price": facts.out_price(invalidation),
        "target_price": facts.out_price(target),
        "reward_to_risk": facts.out_rr(rr),
        "score": score,
        "gate_results": gates,
        "vetoes": vetoes,
        "signal_expiry_ms": expiry_ms,
        "reason_codes": reason_codes,
        "evidence_gaps": evidence_gaps,
    }
    snapshot_id = snapshot.get("snapshot_id")
    decision_id = contracts.decision_id(
        content, s.STRATEGY_VERSION, snapshot_id if isinstance(snapshot_id, str) else "",
    )
    return {
        "tool": contracts.TOOL_NAME,
        "strategy_version": s.STRATEGY_VERSION,
        "tick_version": s.TICK_POLICY_VERSION,
        "decision_id": decision_id,
        "snapshot_id": snapshot_id,
        **content,
        "provenance": {
            "read_at_ms": snapshot.get("read_at_ms"),
            "sources": [record["source"] for record in snapshot.get("sources", [])],
            "ages": {record["source"]: record.get("age_ms") for record in snapshot.get("sources", [])},
        },
        "mode": contracts.MODE,
    }


def _stop(
    snapshot: dict[str, Any], request: dict[str, str], gate_name: str, reason: str,
    *, gates: list[dict[str, Any]], evidence_gaps: list[dict[str, Any]] | None = None,
    regime: str | None = None, location: str | None = None,
    setup: str | None = None, direction: str | None = None,
    entry: Decimal | None = None, invalidation: Decimal | None = None,
    target: Decimal | None = None, rr: Decimal | None = None,
    score: int | None = None, vetoes: list[str] | None = None,
    reason_codes: list[str] | None = None, expiry_ms: int | None = None,
) -> dict[str, Any]:
    _set_gate(gates, gate_name, "FAIL", reason)
    codes = reason_codes if reason_codes is not None else [reason]
    return _envelope(
        snapshot, request, decision="NO_TRADE", regime=regime, location=location,
        setup=setup, direction=direction, entry=entry, invalidation=invalidation,
        target=target, rr=rr, score=score, gates=gates, vetoes=vetoes,
        reason_codes=codes, evidence_gaps=evidence_gaps, expiry_ms=expiry_ms,
    )


def _invalid_reason(snapshot: dict[str, Any], request: dict[str, str], reason: str, gates, **kw) -> dict[str, Any]:
    return _stop(snapshot, request, "DATA_ADMISSION", reason, gates=gates, **kw)


def evaluate(
    snapshot: dict[str, Any], request: dict[str, str], history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    history = history or []
    read_at_ms = facts.int_value(snapshot.get("read_at_ms")) or 0
    gates = _gates()
    gaps, by_source = admission_gate.admission(snapshot, request)
    if gaps:
        codes: list[str] = []
        for gap in gaps:
            if gap["reason"] not in codes:
                codes.append(gap["reason"])
        return _stop(
            snapshot, request, "DATA_ADMISSION", codes[0] if codes else "EVIDENCE_UNAVAILABLE",
            gates=gates, evidence_gaps=gaps, reason_codes=codes,
        )
    _set_gate(gates, "DATA_ADMISSION", "PASS")

    tape = by_source["substrate.tape"]
    price = facts.num(facts.field(tape, "output.futures_flow.last_price"))
    vwap = facts.num(facts.field(tape, "output.futures_flow.vwap"))
    cvd = facts.num(facts.field(tape, "output.futures_flow.cvd"))
    buy_share = facts.num(facts.field(tape, "output.futures_flow.buy_share"))
    spread_bps = facts.num(facts.field(tape, "output.futures_flow.spread_bps"))
    bid_notional = facts.num(facts.field(tape, "output.futures_flow.book_bid_notional"))
    ask_notional = facts.num(facts.field(tape, "output.futures_flow.book_ask_notional"))
    book_levels = facts.num(facts.field(tape, "output.futures_flow.book_levels"))
    if price is None or price <= 0 or vwap is None or vwap <= 0:
        return _invalid_reason(snapshot, request, "PRICE_UNAVAILABLE", gates)
    if (
        spread_bps is None or spread_bps > s.MAX_SPREAD_BPS
        or bid_notional is None or bid_notional < s.MIN_BOOK_SIDE_NOTIONAL_USD
        or ask_notional is None or ask_notional < s.MIN_BOOK_SIDE_NOTIONAL_USD
        or book_levels is None or book_levels < s.MIN_BOOK_LEVELS
    ):
        return _invalid_reason(snapshot, request, "LIQUIDITY_NOT_ADMITTED", gates)
    summary = by_source["substrate.volume_profile"]
    poc = facts.num(facts.field(summary, "output.fut_volume_profile.summary.poc"))
    vah = facts.num(facts.field(summary, "output.fut_volume_profile.summary.vah"))
    val = facts.num(facts.field(summary, "output.fut_volume_profile.summary.val"))
    high = facts.num(facts.field(summary, "output.fut_volume_profile.summary.high"))
    low = facts.num(facts.field(summary, "output.fut_volume_profile.summary.low"))
    if any(v is None or v <= 0 for v in (poc, vah, val)) or val > vah:
        return _invalid_reason(snapshot, request, "PRICE_UNAVAILABLE", gates)
    technicals = by_source["substrate.technicals"]
    atr_pct = facts.num(facts.field(technicals, "output.atr_pct"))
    hz = request["horizon"]
    if hz in ("1h", "4h"):
        hz_output = facts.field(technicals, f'horizons["{hz}"].output')
        if isinstance(hz_output, dict):
            hz_atr = facts.num(hz_output.get("atr_pct"))
            if hz_atr is not None and hz_atr > 0:
                atr_pct = hz_atr
    if atr_pct is None or atr_pct <= 0:
        return _invalid_reason(snapshot, request, "PRICE_UNAVAILABLE", gates)
    atr = s.atr_distance(price, atr_pct)
    if not math.isfinite(atr) or atr <= 0:
        return _invalid_reason(snapshot, request, "PRICE_UNAVAILABLE", gates)
    anchors = by_source["substrate.anchors"]
    tick = facts.num(facts.field(anchors, "output.tick_size"))
    if (
        tick is None or tick <= 0 or not math.isfinite(tick)
        or facts.field(anchors, "output.anchor_source") != "dynamic"
    ):
        return _invalid_reason(snapshot, request, "TICK_UNAVAILABLE", gates)

    # Gate 1 — regime + closed vocabulary resolution.
    regime_rec = by_source["analysis.regime"]
    stage_rec = by_source["analysis.stage"]
    demand_rec = by_source["analysis.demand"]
    liq_rec = by_source["analysis.liquidation"]
    absorption_rec = by_source["substrate.absorption"]
    wall_rec = by_source["analysis.wall_migration"]
    regime_class, err = s.map_regime(facts.field(regime_rec, "output.verdict"))
    if err:
        return _stop(snapshot, request, "REGIME", err, gates=gates, evidence_gaps=[
            {"source": "analysis.regime", "reason": err,
             "detail": str(facts.field(regime_rec, "output.verdict"))[:80]}])
    stage_class, err = s.map_stage(facts.field(stage_rec, "output.stage"))
    if err:
        return _stop(snapshot, request, "REGIME", err, gates=gates, evidence_gaps=[
            {"source": "analysis.stage", "reason": err,
             "detail": str(facts.field(stage_rec, "output.stage"))[:80]}])
    demand_class, err = s.map_demand(facts.field(demand_rec, "output.verdict"))
    if err:
        return _stop(snapshot, request, "REGIME", err, gates=gates, evidence_gaps=[
            {"source": "analysis.demand", "reason": err,
             "detail": str(facts.field(demand_rec, "output.verdict"))[:80]}])
    liquidation_class, err = s.map_liquidation(facts.field(liq_rec, "output.signal"))
    if err:
        return _stop(snapshot, request, "REGIME", err, gates=gates, evidence_gaps=[
            {"source": "analysis.liquidation", "reason": err,
             "detail": str(facts.field(liq_rec, "output.signal"))[:80]}])
    absorption_classes, err = s.map_absorption(facts.field(absorption_rec, "output.absorption"))
    if err:
        return _stop(snapshot, request, "REGIME", err, gates=gates, evidence_gaps=[
            {"source": "substrate.absorption", "reason": err, "detail": "absorption event vocabulary"}])
    _, err = s.map_wall_migration_events(facts.field(wall_rec, "output.events"))
    if err:
        return _stop(snapshot, request, "REGIME", err, gates=gates, evidence_gaps=[
            {"source": "analysis.wall_migration", "reason": err, "detail": "wall_migration event vocabulary"}])
    if regime_class == "NO_TRADE":
        return _stop(snapshot, request, "REGIME", "REGIME_NO_TRADE", gates=gates, regime=regime_class)
    _set_gate(gates, "REGIME", "PASS")

    # Gate 2 — location over published levels.
    structure, keystone, magnetic = facts.structure_levels(by_source)
    location = s.classify_location(
        price=price, vwap=vwap, vah=vah, val=val, atr=atr,
        structure_levels=structure, liquidation_class=liquidation_class,
    )
    if location == "NO_MANS_LAND":
        return _stop(snapshot, request, "LOCATION", "LOCATION_NO_MANS_LAND",
                     gates=gates, regime=regime_class, location=location)
    _set_gate(gates, "LOCATION", "PASS")

    # Gate 3/4 — setup selection and trigger.
    ofi_last_raw = facts.field(by_source["substrate.ofi_windows"], "output.last")
    ofi_last = None
    if isinstance(ofi_last_raw, list) and ofi_last_raw:
        ofi_last = facts.num(ofi_last_raw[-1])
    selected, expired = setups.trigger_and_setup(
        price=price, vwap=vwap, vah=vah, val=val, atr=atr,
        regime=regime_class, location=location, structure=structure,
        keystone=keystone, magnetic=magnetic,
        buy_share=buy_share if buy_share is not None else 0.5,
        cvd=cvd if cvd is not None else 0.0,
        absorption_classes=absorption_classes, ofi_last=ofi_last,
    )
    if expired:
        return _stop(snapshot, request, "SETUP_SELECTION", expired,
                     gates=gates, regime=regime_class, location=location)
    if selected is None:
        return _stop(snapshot, request, "SETUP_SELECTION", "SETUP_NONE",
                     gates=gates, regime=regime_class, location=location)
    setup = selected["setup"]
    direction = selected["direction"]
    _set_gate(gates, "SETUP_SELECTION", "PASS")

    levels = [vwap, val, vah, poc,
              high if high is not None and high > 0 else price,
              low if low is not None and low > 0 else price, *structure]
    levels = [x for x in levels
              if isinstance(x, (int, float)) and math.isfinite(x) and x > 0]
    entry, invalidation, target = facts.geometry(
        setup, direction, price=price, atr=atr, tick=tick,
        reference=selected["reference"], levels=levels, vwap=vwap, vah=vah, val=val,
    )
    rr = None
    if entry is not None and invalidation is not None and target is not None:
        risk_distance = abs(entry - invalidation)
        reward_distance = abs(target - entry)
        if risk_distance > 0:
            rr = reward_distance / risk_distance
    expiry_ms = read_at_ms + s.EXPIRY_MS[hz]
    if not selected["trigger"]:
        _set_gate(gates, "TRIGGER", "WAIT", "TRIGGER_ABSENT")
        return _envelope(
            snapshot, request, decision="WAIT", regime=regime_class, location=location,
            setup=setup, direction=direction, entry=entry, invalidation=invalidation,
            target=target, rr=rr, score=None, gates=gates, vetoes=[],
            reason_codes=["TRIGGER_ABSENT"], evidence_gaps=[], expiry_ms=expiry_ms,
        )
    _set_gate(gates, "TRIGGER", "PASS")

    # Gate 5 — risk approval.
    if target is None:
        return _stop(snapshot, request, "RISK_APPROVAL", "TARGET_UNAVAILABLE",
                     gates=gates, regime=regime_class, location=location,
                     setup=setup, direction=direction, entry=entry,
                     invalidation=invalidation, target=target, rr=None)
    if invalidation is None or (
        direction == "LONG" and not (invalidation < entry < target)
    ) or (
        direction == "SHORT" and not (invalidation > entry > target)
    ):
        return _stop(snapshot, request, "RISK_APPROVAL", "INVALIDATION_NOT_BEYOND_ENTRY",
                     gates=gates, regime=regime_class, location=location,
                     setup=setup, direction=direction, entry=entry,
                     invalidation=invalidation, target=target, rr=rr)
    if rr is None or rr < s.MIN_REWARD_TO_RISK:
        return _stop(snapshot, request, "RISK_APPROVAL", "REWARD_TO_RISK_BELOW_MIN",
                     gates=gates, regime=regime_class, location=location,
                     setup=setup, direction=direction, entry=entry,
                     invalidation=invalidation, target=target, rr=rr)
    _set_gate(gates, "RISK_APPROVAL", "PASS")

    # Gate 6 — score and vetoes.
    demand_funding = facts.num(facts.field(demand_rec, "output.components.funding"))
    regime_funding = facts.num(facts.field(regime_rec, "output.funding_rate"))
    funding = regime_funding if regime_funding is not None else demand_funding
    vetoes: list[str] = []
    if funding is not None:
        if direction == "LONG" and funding > s.FUNDING_EXTREME_ABS:
            vetoes.append("FUNDING_CROWDING")
        if direction == "SHORT" and funding < -s.FUNDING_EXTREME_ABS:
            vetoes.append("FUNDING_CROWDING")
    current_snapshot = snapshot.get("snapshot_id")
    for record in history:
        if not isinstance(record, dict) or not facts.was_trade_record(record):
            continue
        if record.get("symbol") != request["symbol"] or record.get("venue") != request["venue"]:
            continue
        if record.get("setup") != setup or record.get("direction") != direction:
            continue
        if record.get("snapshot_id") == current_snapshot:
            continue
        timestamp = facts.int_value(record.get("timestamp"))
        if timestamp is None:
            continue
        delta = read_at_ms - timestamp
        if 0 <= delta <= s.REENTRY_COOLDOWN_MS:
            vetoes.append("REENTRY_COOLDOWN")
            break
    components = {
        "regime": s.score_regime(setup, direction, regime_class),
        "location": s.score_location(setup, direction, location),
        "flow": s.score_flow(
            direction=direction, buy_share=buy_share, cvd=cvd,
            ofi_last=ofi_last, demand_class=demand_class,
        ),
        "trigger": selected["trigger_quality"],
        "risk": s.score_risk(rr),
    }
    score = sum(components.values())
    if vetoes:
        return _stop(snapshot, request, "SCORE_VETO", "VETOED",
                     gates=gates, regime=regime_class, location=location,
                     setup=setup, direction=direction, entry=entry,
                     invalidation=invalidation, target=target, rr=rr,
                     score=score, vetoes=vetoes, reason_codes=["VETOED"])
    if score < s.MIN_TRADE_SCORE:
        return _stop(snapshot, request, "SCORE_VETO", "SCORE_BELOW_THRESHOLD",
                     gates=gates, regime=regime_class, location=location,
                     setup=setup, direction=direction, entry=entry,
                     invalidation=invalidation, target=target, rr=rr,
                     score=score, vetoes=[])
    _set_gate(gates, "SCORE_VETO", "PASS")
    return _envelope(
        snapshot, request, decision="TRADE", regime=regime_class, location=location,
        setup=setup, direction=direction, entry=entry, invalidation=invalidation,
        target=target, rr=rr, score=score, gates=gates, vetoes=[],
        reason_codes=[], evidence_gaps=[], expiry_ms=expiry_ms,
    )
