# Hermes wall-plane report — contract and rollout

**Status:** Walls-only profile contract implemented in source. An isolated
CLI run against the live stack reproduced the layout and tool-backed wall
tables; the strict freshness-calculation check remains open. The production
gateway was not updated and Telegram delivery was not tested. See the
[Stage 2 deployment snapshot](HERMES_MIGRATION_STAGE2.md#source-and-deployment-status)
for the data-plane and model status.

**Phase 3-2 routing note:** the report contract is unchanged. If the optional
calculation service is enabled, `wall_analysis` calls its trusted
`/v1/market/wall` route using inputs fetched through the current read-only
probe path; otherwise it retains the existing isolated `hermes-compute`
wall route. Neither path changes this report's evidence/freshness rules or
permits Hermes to hold store credentials. See
[HERMES_STAGE3_2_CALCULATOR.md](HERMES_STAGE3_2_CALCULATOR.md).

## Problem and scope

The operator wants a self-contained report for SOLUSDT perps: published
bid/ask wall planes, a clearly labelled in-band calculation, and a separately
timestamped futures-book check. Hermes already knows how to read and calculate
the inputs, but the generic full-read doctrine specified evidence rules and
section topics, not a wall-report layout. A narrative report and an aligned
table could both satisfy that doctrine. A model swap, session history and the
scope of the question can alter composition; Telegram rendering and message
splitting affect delivery, not which projection a number came from.

The wall contract lives in [the shared identity prompt (`SOUL.md`)](../hermes/profile/SOUL.md#interactive-wall-plane-report-cli-and-telegram),
with pointers in [market-doctrine §4.1](../hermes/profile/skills/market-doctrine/SKILL.md#41-wall-plane-report-cli-and-telegram)
and [the model's runtime map](../hermes/profile/HERMES.md). This placement
matters: the live CLI candidate rendered a skill-only version but skipped the
format. Hermes v1.0.8 gates `skills.auto_load` injection on skills tools that
this restricted profile does not expose. The identity prompt carries the
contract without granting any additional tools.
It applies to interactive wall reads on both surfaces. It does not replace
the full-read or scheduled monitor contracts, add a formatter or tool, change
the provider, or repair any density, delta or capture-quality issue. The model
still renders the reply; this is a prompt contract, not byte-for-byte output
enforcement. The compute spec's wall-tool “Stage 2” and migration Stage 2A–2C
are separate from this presentation change.

## Report at a glance

| Section | Evidence and handling |
|---|---|
| **ANCHOR** | Wall mid and source, observation clock/age, and the separate raw futures book time and touch. `substrate.ladders.output.reference.mid` is preferred, but cite the actual mid source. |
| **1) PUBLISHED WALLS IN BAND (derived)** | Same-turn `market_read` receipt, then `wall_analysis(levels)` and `wall_analysis(balance)` with the same filters. Default band is ±100 bps. Use tool counts, quantities, notionals, ratio and net; no totals from a capped display or incompatible cuts. |
| **2/3) PUBLISHED BID/ASK WALL LIST** | Bounded path reads of `substrate.density.output.book_walls.bids` and `.asks`; preserve source order, values and truncation. These walls and their aggregate are **spot + futures**, not futures-only. |
| **4) FRESH-BOOK CHECK** | `raw.latest` → `futures.order_book`; `micro.book` is a best-quote-only fallback. Use `compute` for raw `observed_at_ms` minus wall `observed_at_ms`, or report `gap: n/a`; exchange `T` is separate. Exact-level changes are opt-in and compare against `fut_qty` at the same side and price from timestamped reads. Unseen is not zero. |
| **5) OTHER PUBLISHED WALL CONSTRUCTS** | Optional, when requested: cite bounded published ladders, keystones, migration or absorption. |
| **DATA NOTES** | Record stale/degraded inputs, unavailable rows, substitutions, different cuts, and any limits. |

Only combine results with matching scope, mid, filters and known source
timestamps. Even matching metadata is not an atomic snapshot guarantee. Keep
excerpts from prior chats or example prices out of the report's current evidence.

## Qualification and rollout

For a no-restart live check, use a separate Hermes candidate with a disposable
home, the compatible baked profile plus only the wall-report changes, the
existing read-only probe/compute endpoints and the same model route. Run a
sessions-only gateway with no Telegram token and attach the CLI as that
gateway's OS user. Do not mount the production profile volume. This tests
live market reads and model output, not deployment or Telegram delivery.

1. **Verify in source.** With Python 3.12+ and PyYAML, run:

   ```sh
   python -m unittest discover -s tests -p 'test_hermes*.py' -v
   ```

   The suite covers the shared render, template order, unchanged toolsets,
   and existing receipt/handler behavior. It does not exercise model output.
2. **Choose a compatible release base.** A gateway build copies the whole
   profile and market schema, including any Stage 2C changes present at the
   selected revision. To roll out the format in isolation, apply the
   wall-report profile changes to the running-compatible release base. If
   taking Stage 2C too, coordinate the probe, migration, reader grants and
   poller qualification separately; rebuilding Hermes does not apply them.
3. **Rebuild and recreate only Hermes after approval.** Retain the previous
   image for rollback and record its ID plus the intended base digest,
   provider and model. Check for exported `HERMES_IMAGE`, `HERMES_PROVIDER`,
   and `HERMES_MODEL` overrides of `.env` without printing secrets. Do not
   change the credential binding or volumes.

   ```sh
   docker compose up -d --build --no-deps --force-recreate hermes
   shasum -a 256 hermes/profile/SOUL.md
   docker compose exec -T hermes sha256sum /opt/data/SOUL.md
   ```

   Compare hashes against the selected release source. Check the active
   provider/model and run `scripts/hermes_shell_check.sh` with the intended
   configuration. A shell pass is not wall-report or Telegram acceptance.
4. **Verify the same request on both surfaces.** On the running CLI:

   ```sh
   docker compose exec -T hermes hermes -z \
     'Give me the current bid and ask walls for SOLUSDT perps (futures), as published by the runtime, plus a fresh-book check.'
   ```

   Send the same text in an authorized fresh Telegram session, then repeat
   in a session with history. Compare the complete reply if Telegram splits
   it; matching live values across runs is not expected. Check actual tool
   calls and returned paths, not a model's claimed tool use. Pass when:

   - `ANCHOR`, numbered wall/fresh-book sections and `DATA NOTES` appear in
     order, without unrelated flow or trade commentary. A full read or single
     exact-level lookup is not forced into the wall template.
   - Published rows are copied from their actual cut with scope and caps
     visible, derived values are from the tools, and separation between
     `levels`, `balance` and raw-book reads survives a moving book.
   - Missing, stale, or truncated evidence gets a labelled limitation, not a
     fabricated zero, a list reconstructed from memory, or a claim of fills.
   - The book gap is supported by the two cited like-clock timestamps and
     any exact-level quantity delta compares futures to futures.
5. **Record and roll back.** Record the image, rendered identity hash, effective model
   on each surface, acceptance outcomes and known limitations. If the format
   or tool bindings regress, restore the prior compatible Hermes image and
   config and recreate only that service. The profile is rendered at boot;
   do not edit the live volume or roll back DB migrations for a format issue.
