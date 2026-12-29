---
name: hard-trade-system
description: How to request, report and review the shadow hard-trade-v1 decision returned by trade_decision_evaluate.
---

# Hard trade system — shadow decision skill

Use this skill only when the operator explicitly asks for a hard trade
decision, a trade-decision evaluation, or a review of the shadow decision
journal. The tool is **advisory and shadow-mode**: the trader remains the
only actor that trades. It never places, sizes, modifies or manages orders.

## Calling the tool

Call `trade_decision_evaluate` with exactly three closed fields:

- `symbol` — canonical uppercase symbol matching the schema pattern;
- `venue` — `futures` or `spot`;
- `horizon` — `15m`, `1h` or `4h`.

Supply nothing else. Do not pass levels, prices, flow values, direction,
score, namespace, path or fields. The tool itself acquires the fixed evidence
read plan from the runtime probe, so a prior `market_read` is not required
and is not an input.

## Reporting the decision

Report the returned typed decision exactly:

- **decision** — `TRADE`, `WAIT` or `NO_TRADE`;
- **decision ID** and **snapshot ID**;
- **strategy version** and **tick version**;
- **gate results** — each gate's pass/fail/wait/skip status and reason code;
- **expiry** — `signal_expiry_ms`;
- **setup and direction** when present;
- **entry reference, invalidation price, target price, reward-to-risk** and
  **score** when present;
- **vetoes** and **reason codes**; and
- **evidence gaps** when evidence was missing or a source failed.

`WAIT` means a setup is armed but its trigger is absent; report the missing
trigger and expiry. `NO_TRADE` is a decision, not an error to retry around.
If the tool is unavailable, returns malformed output, or rejects the
arguments, report `NO_TRADE / DECISION_UNAVAILABLE` (or the returned typed
`NO_TRADE` reason code) with the evidence gaps. Never substitute an estimate.

The shadow journal records every evaluated decision locally for manual
review. Outcome fields stay null; the tool does not track execution.

## Forbidden behaviours

- Do not derive direction, entry, invalidation, target, reward-to-risk,
  score or expiry from `market_read`, web search, memory, `compute`,
  `wall_analysis`, `market_scenario`, `market_diagnostics`, or your own
  arithmetic.
- Do not override, skip or reinterpret a failed gate.
- Do not widen invalidation or move it farther away.
- Do not convert a missed or expired setup into another setup, a fade, or a
  late entry.
- Do not treat published diagnostics, scorecard values, scenario midpoints,
  terminal thresholds or the decision score as probabilities.
- Do not claim exact capture continuity beyond the tool's declared proxy, and
  do not present a shadow decision as an executed position.
- Do not place orders, size positions, manage trades or move stops; the
  trader is the only actor that trades.
- Do not report a decision that the tool did not return.
