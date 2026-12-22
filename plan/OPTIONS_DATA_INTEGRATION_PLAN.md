# Options Data Integration Plan — pre-freeze

Status: PROPOSED (docs only — no code changes in this document).
Placement: **one of the last changes before the runtime freeze.** Everything
here is additive; nothing in this plan breaks or rewrites an existing seam.
Governing refs: `ARCHITECTURE.md` (runtime topology), `market_service/rate_limit/`
(surface model), `market_service/runtime/derivatives.py` (cache/merge pattern),
`market_service/calculations/composition.py` (`GROUP_MAP` / `SUBSTRATE_GRAPH`).

## 0. Why this fits, and why now

The system currently measures **micro** conditions (L2 depth, CVD, funding,
futures OI, long/short ratios) and **macro climate** as 24h %change across a
reference symbol set (`analysis/demand.py::macro_climate`). What it cannot
see today is **where the options market is structurally positioned** — dealer
hedging levels, implied-volatility state, and crowd protection demand.

Options levels supply the missing frame:

> Microstructure answers "what is happening at this price right now".
> Options levels answer "where is the market structurally positioned around
> this price" — the macro context every existing reading happens inside.

Timing: options OI/IV move on minutes-to-hours cadence, not 5 seconds, so it
rides the existing **derivative-cache pattern** (poller warm-loop → Redis
cache → TTL-gated merge), never the 5s firehose. That makes it a low-risk,
late-stage addition with zero impact on the hot path — appropriate as a
pre-freeze change.

## 1. Verified API surface (live-probed 2026-12-21)

Base: `https://eapi.binance.com` (European-style options, public, no keys).

| Endpoint | Status | Returns |
|---|---|---|
| `GET /eapi/v1/ping` | ✅ 200 | `{}` |
| `GET /eapi/v1/exchangeInfo` | ✅ 200 | **1,674 option symbols**, 8 underlyings: `BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT, DOGEUSDT, XAUUSDT, XAGUSDT`. BTC: 94 strikes × 11 expiries (dailies through 2027-05). Filters, margins, scales per symbol. |
| `GET /eapi/v1/mark?underlying=X` | ✅ 200 | Per option: `markPrice, bidIV, askIV, markIV, delta, theta, gamma, vega, highPriceLimit, lowPriceLimit, riskFreeInterest` — **full IV surface + greeks in one call**. |
| `GET /eapi/v1/ticker?underlying=X` | ✅ 200 | Per option: `volume` (contracts), `amount` (USDT), `tradeCount`, `bidPrice/askPrice`, `lastPrice`, `exercisePrice` (underlying at last trade). |
| `GET /eapi/v1/index?underlying=X` | ✅ 200 | `{indexPrice, time}` — options-native underlying print. |
| `GET /eapi/v1/openInterest?underlying=&expiry=&strike=` | ⚠️ **erroring** | `-6010 "open interest error data"` on every variant probed (BTC/ETH/SOL; nearest + dated expiries; strike with/without decimals; symbol-form). Retry periodically; all OI-dependent variables are deferred until it returns data. |

Coverage note: the option chain covers 6 of the 8 `MACRO_SYMBOLS`
(missing AVAX/LINK) **plus** metals (`XAUUSDT`, `XAGUSDT`) — metals options
IV is a genuine cross-asset macro-risk input no other part of the system has.

## 2. Integration seams (six, all following existing patterns)

1. **Client** — new `market_service/clients/binance_options.py`, same
   `_Rest` pattern as `binance.py`; base `eapi.binance.com`; snake_case
   normalization at the boundary.
2. **Rate-limit surface** — new `SurfaceId.OPTIONS` in
   `rate_limit/contracts.py` + a bounded worker in `substrate.py`
   (eapi publishes its own weight table).
3. **Fetch** — `fetch_options_evidence(underlying)` alongside
   `fetch_derivative_evidence` in `clients/binance_derivatives.py`;
   per-field None-safe (`exchangeInfo` cached long — universe changes
   slowly; `mark` + `ticker` + `index` per pull).
4. **Poller warm loop** — `_options_warm_loop` sibling of
   `_derivative_warm_loop` (`poller.py`), publishing `options.latest`
   with a longer TTL (15–30 min matches the OI/IV cadence).
5. **Merge** — `runtime/derivatives.py` gains `evidence.options` +
   `options_meta` (TTL, per-expiry symbol counts), identical freshness
   discipline to `_merge_derivatives` (reject future/over-age timestamps).
6. **Analysis section + read plane** — new pure-math
   `market_service/analysis/options.py` (no I/O), registered once in
   `SUBSTRATE_GRAPH` and `GROUP_MAP["positioning"]`, with bounded scalars
   added to `_evidence_headlines` (`runtime/bounds.py`).

Operating rules preserved: deterministic calculation first; the LLM
specialists only interpret persisted, evidenced scalars; no execution
surface.

## 3. Data-variable catalog

Naming: snake_case, as everywhere else in `evidence`. Grouped by where the
variable is born: **A** = raw exchange field (lands in `evidence.options`),
**B** = derived level (computed deterministically in `analysis/options.py`),
**C** = deferred (blocked on the OI endpoint or on history accumulation).

### A. Raw exchange variables

| # | Variable | Source field | Significance in this system |
|---|---|---|---|
| A1 | `underlying_index_price` | `/index` `indexPrice` | Options-native underlying print; cross-checks `futures` mark/index and anchors every moneyness calc (ATM selection, ITM/OTM split). |
| A2 | `mark_iv` | `/mark` `markIV` | The volatility dimension the system entirely lacks today. Front-expiry ATM IV becomes the regime/panic gauge for `macro_climate` (which currently sees only BTC/ETH %change + funding). |
| A3 | `bid_iv`, `ask_iv` | `/mark` `bidIV`, `askIV` | IV spread per strike = tradability/liquidity filter; wide spreads disqualify a strike from level formation (thin-market protection). |
| A4 | `delta`, `gamma`, `theta`, `vega` | `/mark` greeks | Dealer hedging posture. Aggregated by strike they produce the level frame (§B); `vega` aggregated = where vol demand sits on the curve. |
| A5 | `risk_free_interest` | `/mark` | Recorded for reproducibility of any Black-Scholes recompute; also a soft macro-rate signal. |
| A6 | `opt_volume_contracts` | `/ticker` `volume` | Per-strike activity; primary input for call/put walls while OI is down. |
| A7 | `opt_amount_usdt` | `/ticker` `amount` | Notional-weighted activity — notional walls are sturdier than print-count walls; used to weight level significance. |
| A8 | `opt_trade_count` | `/ticker` `tradeCount` | Liquidity floor: a strike with 2 prints must never form a "wall". Explicit `__illiquid__` exclusion marker instead. |
| A9 | `opt_bid`, `opt_ask` | `/ticker` `bidPrice/askPrice` | Zero-bid detection (deep OTM quote abandonment) + put/call premium ratio inputs. |
| A10 | `exercise_price` | `/ticker` `exercisePrice` | Underlying price at last option trade — a staleness-aware fallback cross-check when `index` is unavailable. |
| A11 | `chain_meta` (expiry, strike, side, unit, status, filters) | `/exchangeInfo` | The static universe: which strikes/expiries exist, tick/lot bounds. Enables expiry ladder construction and strike normalization. |
| A12 | `options_meta` | derived at merge | TTL, per-expiry symbol counts, coverage — same honesty rule as `derivatives_meta`: horizons are explicit, never implied. |

### B. Derived level variables (deterministic, in `analysis/options.py`)

| # | Variable | Definition | Significance in this system |
|---|---|---|---|
| B1 | `call_wall_strike` / `put_wall_strike` | Strikes with largest notional-weighted activity (A6·A7 weighted, liquidity floor A8) near spot | Tells `wall_migration`/`path_absorption` whether an L2 book wall sits at a *dealer* level (structural magnet/ceiling, hedging-driven) or transient cancellable depth. |
| B2 | `atm_iv_front` / `atm_iv_back` | `markIV` averaged over the 1–2 strikes nearest spot (A1), for nearest vs. next-nearest liquid expiry | Front-end IV spike = event risk priced in; back IV = baseline. Feeds `macro_climate` and `regime`. |
| B3 | `iv_term_ratio` | `atm_iv_front / atm_iv_back` | >1 = front-loaded fear (contango inversion) — risk-off tell; <1 = complacent calm. The single cleanest macro-context scalar in the whole plan. |
| B4 | `iv_skew_25d` | IV of ~-0.25Δ put minus IV of ~+0.25Δ call (A4 selects the strikes) | Crash-protection premium. Positive skew = hedging demand = corroborates crowded-long readings from `top_ls`/`global_ls`. |
| B5 | `put_call_volume_ratio` | Σ put A7 / Σ call A7 (per underlying, per expiry) | Crowd protection demand; cross-checks funding verdicts — crowded puts + crowded longs = squeeze fuel. |
| B6 | `gamma_notional_by_strike` | Σ (γ (A4) × amount (A7)) per strike, calls − puts | Where dealer hedging flows concentrate; the building block of the level frame. |
| B7 | `net_gamma_profile` / `gamma_flip_strike` | Sign change of the B6 profile across strikes | Below the flip, moves amplify instead of dampening — frames how much weight `auction`/`path_absorption` readings deserve intraday. |
| B8 | `aggregate_delta_by_expiry` | Σ (Δ (A4) × A7) | Net directional exposure the options market forces dealers to hedge — pre-hedging pressure estimate. |
| B9 | `vega_concentration_strike` | Argmax of Σ (vega (A4) × A7) | Where vol demand sits; often front-runs realized moves. |
| B10 | `zero_dte_volume_share` | Front-expiry A7 / total A7 | Event-day distortion gauge; on 0DTE-dominant days, intraday levels gain weight vs. multi-day ones. |
| B11 | `otm_put_premium_share` | OTM-put A7 / total A7 | Tail-hedging intensity without needing OI. |
| B12 | `metals_iv_state` (`XAU`/`XAG` A2–A3) | Same B2/B3 math on the metals chains | A cross-asset macro-risk gauge (gold vol) no other seam in the system provides; pure macro-context. |

### C. Deferred variables (blocked or history-dependent)

| # | Variable | Blocker | Plan |
|---|---|---|---|
| C1 | `oi_by_strike`, `max_pain` | `/openInterest` erroring (-6010) | Watch + retry; classic expiry-magnet level lands in the same section the day it works. |
| C2 | `iv_percentile` / `iv_rank` | Needs an accumulated history of B2 | Store `atm_iv_front` per cycle from day one; percentile math arrives post-freeze with zero backfill (it reads its own table). |
| C3 | `iv_surface_grids`, greeks heatmaps | Presentation-only | Dashboard phase (per `ARCHITECTURE.md` deferred list). |

## 4. Significance map — options variable → existing section it reframes

| Existing section (group) | Reframed by | Effect |
|---|---|---|
| `macro_climate` (demand/flow) | B2, B3, B4, B12 | Macro context stops being "BTC/ETH moved X%" and becomes "vol is priced at Y, skewed Z" — risk state instead of hindsight change. |
| `wall_migration` / `path_absorption` (wall) | B1, B6, B7 | Book walls get a structural-vs-transient classifier: dealer level or cancellable depth. |
| `oi` (positioning) | B5, B8, C1 | Futures OI build + crowded options hedging = leverage-with-tail-risk, a qualitatively different posture than OI build alone. |
| `regime` / `stage` (structure) | B3, B7 | Vol regime (calm/contango vs. fear/backwardation) and gamma regime (dampening vs. amplifying) become explicit inputs. |
| `auction` (flow) | B7 | Gamma flip proximity discounts or amplifies intraday absorption evidence. |
| `delta` (flow) | B5, B4 | A second, options-native confirmation of crowd posture. |

The `macro` specialist (structure group) and `open_interest` specialist
(positioning group) read these scalars from their group envelopes —
`SPECIALIST_GROUP_KINDS` already routes `positioning`/`structure`; no new
specialist is required (a dedicated options specialist is a post-freeze
option, not a requirement).

## 5. Headline scalars added to `_evidence_headlines`

All null-preserving, bounded, snake_case — same discipline as the existing ten:

```text
options_underlying_index, options_atm_iv_front, options_iv_term_ratio,
options_iv_skew_25d, options_put_call_volume_ratio,
options_call_wall_strike, options_put_wall_strike, options_gamma_flip_strike,
options_zero_dte_share, options_metals_atm_iv
```

## 6. Slices and the freeze gate

| Slice | Contents | Risk |
|---|---|---|
| **S1** | Client + `SurfaceId.OPTIONS` + `fetch_options_evidence` + `_options_warm_loop` + merge (`evidence.options`, `options_meta`) + `analysis/options.py` (B1–B11 for BTC/ETH only) + headlines | Additive only; no schema breaks; cache path, never firehose |
| **S2** | Extend to all 8 underlyings incl. metals (B12); skew refinement (B4) | Additive |
| **S3** | C1 max pain when `/openInterest` returns; C2 IV percentile post-freeze | Deferred |

Freeze gate: S1 is the only slice proposed **before** the freeze. S2/S3 are
explicitly listed so the freeze does not silently absorb them — nothing in
this plan requires touching `poller.py`'s 5s path, the envelope schema's
existing keys, or any specialist contract.

## 7. Risks and caveats

1. **Thin liquidity** — Binance options are thin vs. Deribit; every level
   carries the A8 liquidity floor and is labeled `__illiquid__` when it
   fails, rather than fabricating a wall from two prints.
2. **OI endpoint down** — volume-based levels only, until C1 unblocks; the
   envelope must never present volume walls as OI walls (field naming
   keeps them distinct: `*_volume_wall` vs. deferred `*_oi_wall`).
3. **Greeks are exchange-model outputs** — Binance's Black-Scholes marks
   are evidence, not our independent valuation; the system records them
   as such (provenance stays at the client boundary).
4. **Chain churn** — expiries roll daily; `exchangeInfo` is cached long
   but the nearest-expiry pointer must re-resolve per cycle from cached
   metadata, not a hard-coded expiry constant.

## 8. Explicit non-goals

- No option-trading, quoting, or margin logic; the system remains
  collect-and-explain.
- No raw per-option persistence into Postgres beyond the compact
  `evidence.options` projection — full chain dumps stay in the Redis cache
  with TTL, exactly like the derivative cache.
- No new LLM specialist in S1.
