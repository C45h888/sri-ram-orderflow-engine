# Hermes wall-report live test — SOLUSDT futures

**Result: CLI format and wall data passed; full acceptance is open.** The
candidate returned the requested layout and tool-backed wall rows and
aggregates. It did not consistently produce an auditable freshness gap.
The running Hermes/Telegram service was not changed or tested on Telegram.

- **Test window:** 2026-12-23 03:56:24–03:58:53 UTC.
- **Model:** `z-ai/glm-5.3-flash` via OpenRouter, confirmed in the fresh CLI
  turn (`history=0`), using Hermes Agent v1.0.8.
- **Method:** Installed the wall-only profile changes on top of the
  deployed-compatible profile in a separate sessions-only container. The
  candidate used the live read-only market probe and live `hermes-compute`,
  with a disposable profile home and no Telegram token. The rendered
  identity hash was `5463b924340e57ee7dbb489a16af5820a75801714fbe724d3446351e2352cc6a`.
- **Raw artifacts:** [Actual CLI reply](hermes-output.txt) (not edited) and
  [sanitized tool trace](tool-evidence.json).

## What changed

1. The runtime profile now specifies a walls-only reply: `ANCHOR`, derived
   band table and balance, published bid list, published ask list, separate
   fresh-book check, and `DATA NOTES`. The broader report and monitor rules
   are not replaced.
2. The live test exposed an integration issue: the first skill-only profile
   rendered to disk, but the reply omitted the template and never called
   `wall_analysis`. Hermes v1.0.8 only injects `skills.auto_load` when skills
   tools are available in the session. The contract now lives in the shared
   `SOUL.md` identity prompt, with pointers in the runtime map and doctrine.
   No skills toolset, provider change, new API, or store access was added.
3. The identity makes the timing rule explicit: derive book-versus-wall
   gaps from `observed_at_ms` on both sides, not exchange `T`. A top-of-book
   and time comparison is the default; exact-price, futures-only size
   comparisons are optional and require a verified book cut.
4. The runtime integration doc links the wall-report runbook and the Stage 2
   source/deployment record. A gateway rebuild can copy the whole Stage 2C
   profile/schema from source, so a format-only rollout needs a compatible
   release base. No Stage 2 migrations, workers, or model settings were
   changed by this test. All 48 focused profile/tool tests passed.

## Verified snapshot

| Anchor | Value and provenance |
|---|---|
| Wall-band mid | **58.335** — `substrate.ladders` → `data.payload.output.reference.mid`, also returned by both wall operations |
| Wall observation | **03:56:46.809 UTC** (`1797998206809`) — `substrate.density.observed_at_ms`, **degraded** (`wall_analysis` reported missing inputs; the final trace does not identify the horizon) |
| Mid observation | **03:57:04.722 UTC** (`1797998224722`) — `substrate.ladders.observed_at_ms`; different cut from the wall rows |
| Raw futures touch | **58.3400 bid / 58.3500 ask** — `raw.latest` → `futures.order_book.bids[0][0]` and `.asks[0][0]` |
| Raw futures book clock | **03:57:32.913 UTC** (`1797998252913`) at poller observation; exchange `T` separately **03:57:33.020 UTC** (`1797998253020`) |
| Read-time book age | **18.821 s** — `raw.latest` response `data.age_ms` |
| Book versus density gap | **46.104 s newer** — independently verified from `1797998252913 − 1797998206809`, not an accepted model/tool calculation |

In-band metrics are derived from the runtime's **combined spot + futures**
wall rows, around the futures mid; the separate book snapshot is futures-only.

| Within ±100 bps | Count | Quantity | Notional (USDT) |
|---|---:|---:|---:|
| Bid walls | 5 | 84,622.590 | 4,906,368.52 |
| Ask walls | 2 | 40,831.837 | 2,395,119.11 |

`wall_analysis(balance)` returned bid/ask notional ratio **2.048486×** and
net bid notional **+2,511,249.41 USDT** (notionals shown to cents). Source
scope, filters, mid and published timestamps match `wall_analysis(levels)`;
read-time ages differ, and the sources are not one atomic snapshot.

## Acceptance findings

| Check | Outcome |
|---|---|
| Live model route and output | CLI exit 0. The saved reply matches the CLI response and carries the expected headings. |
| Published lists | All **23 bids and 18 asks** in source order; no display cap. Report values matched the trace at displayed precision (notionals were rounded in the model output). |
| Derived in-band row list and totals | Both `levels` and `balance` returned `ok`, used matching source clocks and filters, and returned **7 of 7** in-band rows. Values matched tool evidence at displayed precision. |
| Data-quality disclosure | Density degradation was visible and the published wall rows were distinguished from the raw futures touch. |
| Book age and freshness gap | Correct touch, separate timestamps and `age_ms`. On the prior identity-prompt run, the model mixed exchange `T` with `observed_at_ms` for the gap. With the stricter rule it printed `gap: n/a` and reported bridge JSON errors; the trace has no successful `compute` result. It still mentioned an approximate gap in `DATA NOTES`, contradicting its own `n/a`. Do not count this as a pass. |
| Production gateway / Telegram | Existing service start times and the live profile were unchanged. The candidate was removed. No Telegram message was sent and Telegram parity is not yet verified. |

Before rollout, verify a single tool-backed same-clock gap or consistent
`n/a` across the entire reply when compute fails. The stronger long-term
option is a typed freshness-gap result, so this calculation does not depend
on model-authored tool arguments. Then qualify the same request in an
authorized fresh Telegram chat and a chat with history.
