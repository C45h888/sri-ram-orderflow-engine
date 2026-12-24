AGENTS.md — Sri Ram Orderflow Engine
These instructions apply to every coding, research, review and autonomous
workflow agent operating in this repository.
The objective is not merely to produce code. The objective is to increase the
system's technical capability without weakening semantic ownership, runtime
authority, evidence quality or failure behaviour.
Agents are expected to reason deeply, challenge weak assumptions, explore
better designs and use their full technical ability. That freedom applies to
analysis and implementation quality. It does not grant freedom to blur
boundaries, invent semantics, bypass governance or turn mutable data into
authority.
1. Prime directive
Preserve one owner for every semantic concept, state axis, vocabulary,
calculation, tool surface and write path.
If a change would create a second owner, a mirrored definition, a shadow
state, a dual writer or an undocumented authority, stop and redesign it.
The deterministic market runtime owns market facts and calculations. Agents
may request, inspect, explain and propose. Agents do not become the source of
truth by reading data, summarising it or writing it into memory.
The trader remains the final authority for trading decisions. No agent,
plugin, skill, prompt or tool in this repository places, sizes, modifies or
manages orders unless a future, explicitly approved execution contract says
otherwise.
2. Read before acting
Before changing code, identify the governing contract for the area being
touched. At minimum, understand the relevant parts of:
docs/RUNTIME_CONFORMITY.md for the currently running runtime split;
docs/HERMES_MIGRATION_CONTRACT.md for the target migration boundary;
docs/CANONICAL_RUNTIME_DOCTRINE.md for evidence, null and determinism rules;
docs/STATE_CHARTER_SPEC.md for state-axis ownership;
docs/PLANE_GOVERNANCE_SPEC.md for calculation/analysis plane legality;
docs/RUNTIME_DATA_AUTHORITY.md for store and data authority;
the stage, handoff or subsystem spec that owns the requested work.
Distinguish CURRENT, TARGET, SUPERSEDED, HISTORICAL and DEFERRED
material. Never implement a target-state claim as though it were already
deployed, and never revive a historical design merely because its code or
documentation still exists.
If documents disagree, do not average them. Determine which document owns the
question, state the conflict, and update or banner the losing document as part
of the change when authorised.
3. System map and authority
3.1 Ingest plane
Owners:
market_service/clients/ — venue and external-source adapters;
market_service/poller.py — resident REST polling;
market_service/ingest.py — ingest composition and capture integration;
market_service/microstructure/capture.py — websocket capture mechanics;
market_service/microstructure/continuity.py — capture continuity evidence.
Authority:
may perform approved external market-data I/O;
may normalise source payloads at the adapter boundary;
may publish raw evidence and capture-quality state through declared paths;
must not interpret trade direction, classify strategy, invoke analysis or
  accept instructions from Hermes.
Raw evidence is not meaning. Preserve source timestamps, receive timestamps,
coverage, sequence identity and quality state.
3.2 Deterministic calculation plane
Owners:
market_service/microstructure/ — pure microstructure primitives, fitting
  routes, event classification and tick semantics;
market_service/calculations/ — deterministic substrate calculations and
  composition;
market_service/market_calculation/ — typed, bounded, offline calculation
  operations over frozen evidence;
market_service/substrate_worker/ — resident calculation workers and their
  publication lifecycle.
Authority:
deterministic code owns formulas, thresholds, classifications, fits,
  exceedance, diagnostics and typed refusals;
calculation modules receive explicit inputs and return explicit outputs;
resident workers own their cadence and publication through governance;
no calculation may call an LLM, read chat memory, infer operator intent or
  silently substitute missing evidence.
market_calculation is a pure evaluator boundary. It must not import store
clients, worker control, Hermes, NOOA, network clients or operator commands.
Transport, authentication, snapshot acquisition and persistence belong in
separate adapter/service modules.
3.3 Analysis plane
Owners:
market_service/analysis/ — pure deterministic reductions over substrate
  state;
market_service/analysis_worker/ — resident analysis workers and their
  publication lifecycle.
Authority:
analysis workers reduce declared substrate projections;
they must not re-derive raw market facts through a private side path;
they must not write calculation-plane keyspaces;
every analysis output declares its substrate inputs, schema, status family,
  timestamp and provenance.
3.4 Governance plane
Owner:
market_service/governance/
Authority:
governance FSMs own legality for their planes;
workers propose fires, publications and durable writes;
governance allows or denies with a stable rule ID and reason;
telemetry observes adjudicated decisions and never becomes a control bus;
no worker, tool, prompt or operator shortcut may bypass a denial by writing
  directly to Redis or Postgres.
A denial is evidence. Preserve it. Do not convert it into a retry loop,
fallback authority or silent success.
3.5 Runtime and store plane
Owners:
market_service/runtime/contracts.py — shared runtime contracts and schema
  registry;
market_service/runtime/scope.py — symbol/venue scope semantics;
market_service/runtime/horizons.py — horizon vocabulary and widths;
market_service/runtime/surface.py — readable namespace declaration;
market_service/runtime/redis_store.py — Redis keyspace and projection I/O;
market_service/runtime/postgres_store.py — Postgres persistence adapters;
market_service/runtime/probe.py — bounded read-door transport;
market_service/runtime/history.py — bounded durable-history reads.
Authority:
Redis is the live projection and stream plane, not permanent truth;
Postgres is durable evidence and ledger storage;
store adapters implement persistence mechanics, not market semantics;
key names, table names, schema versions and status families have one owner;
reader credentials must never inherit writer authority.
3.6 Interaction and tool plane
Owners:
market_service/interaction_plane/ — bounded read, parsing, budgeting and
  presentation mechanics;
hermes/plugins/ — thin model-facing tool clients and schemas;
hermes/profile/ — Hermes identity, runtime map and doctrine skills;
hermes/compute/ — isolated derived-compute service.
Tool surfaces are separate capabilities:
market_read reads declared published evidence. It does not calculate,
   fire workers, widen namespaces or expose closed state.
Typed market calculation tools evaluate named deterministic operations over
   backend-frozen evidence. The model supplies only closed, typed arguments.
wall_analysis performs declared derived wall operations over bounded
   slices. It does not replace published wall products.
compute performs small derived arithmetic over explicit inputs. It is not
   a fallback for a refused calculation, unavailable service or missing data.
Operator commands inspect or deliberately control the system. They are not
   model tools and must not be exposed through Hermes by convenience.
Hermes plugins are clients, not data owners. They must not hold Redis,
Postgres, worker-control, Docker or exchange credentials. They must not import
runtime internals merely to reuse a constant or helper.
3.7 Legacy OO/NOOA plane
Owner:
market_service/nooa_harness/
This plane is legacy/current only to the extent declared by
docs/RUNTIME_CONFORMITY.md and the migration contract. Do not add new
authority, new inference semantics or new long-lived features there unless the
task explicitly requires maintaining the current runtime during migration.
Preferred work is extraction of deterministic capability, deletion of retired
authority, compatibility fencing and cutover proof. Do not port the old
hard-tracked loop, prompts or FSM into Hermes.
4. Semantic ownership rules
Every concept has exactly one canonical owner. This includes:
symbol and venue scope;
tick size and price-grid semantics;
horizons, windows, intervals and cadence;
clocks, timestamps and freshness policy;
status families and reason codes;
schema, method and policy versions;
thresholds, weights and classification boundaries;
Redis keyspaces and Postgres tables;
tool names and operation inventories;
worker manifests and substrate dependencies;
calculation formulas and fit eligibility;
capture continuity and coverage semantics;
governance rules and denial vocabulary.
Consumers import, call or read the owner's contract. They do not copy the
value, mirror the enum, recreate the threshold or document a second meaning.
Forbidden patterns:
mirrored constants kept equal by comment;
duplicate enums with overlapping meanings;
silent defaults that map unknown identity to authorised behaviour;
aliases that allow old and new semantics to be used interchangeably;
prompt text acting as the only definition of a runtime rule;
documentation claiming authority that code and tests do not enforce;
compatibility shims without an owner, expiry condition and deletion test;
generic utils, helpers, common, manager or service modules used as
  semantic dumping grounds.
When a semantic correction occurs, historical evidence must be recomputed,
version-tagged and quarantined, or proven compatible operation by operation.
Never silently mix pre- and post-correction evidence.
5. Module design rules
5.1 One semantic responsibility per module
A module should be describable in one sentence without using “and” to join
unrelated responsibilities.
Separate, where applicable:
contracts and typed variants;
pure domain calculation;
policy and eligibility gates;
application orchestration;
store/network adapters;
transport and serialisation;
operator command parsing;
presentation and narration;
tests and fixtures.
Do not combine calculation, persistence, transport, governance and presentation
in one file because they happen to participate in the same workflow.
5.2 Dependency direction
Dependencies point inward toward contracts and pure domain logic:
operator commands / transport / plugins
                |
                v
        application services
                |
                v
     domain policy + calculation
                |
                v
       contracts + primitives
Adapters depend on contracts. Contracts do not depend on adapters.
Pure calculation does not depend on Redis, Postgres, HTTP, Hermes, NOOA,
environment variables or the system clock unless time is an explicit input.
Cross-plane communication uses declared contracts, projections, streams or
typed service calls. It does not use private imports into another plane's
implementation.
5.3 No monolithic files
File size is a tripwire, not a substitute for cohesion.
New production modules should normally remain below 350 lines.
A production module above 500 lines requires decomposition before or as part
  of substantial modification.
Existing modules above 500 lines must not grow materially without a written
  decomposition plan in the change description.
Functions should normally remain below 60 lines.
Classes should normally remain below 250 lines.
A module with multiple unrelated public concepts must split even if it is
  short.
Generated files, migrations, fixtures and golden data may exceed these
  limits only when clearly labelled and mechanically produced or reviewed.
Split by semantic ownership, not by arbitrary line count. Do not create a
constellation of tiny files that merely pass dictionaries between one another.
Each extracted module needs a named responsibility, typed boundary and tests.
5.4 Public surfaces
Every package exposes a deliberate public surface.
Prefer explicit imports over wildcard imports.
Keep private implementation private.
Do not re-export another plane's internals as convenience API.
A new public function, operation, namespace, table, keyspace or tool requires
  contract, ownership, bounds, failure semantics and tests.
Closed inventories must fail when an item is added without updating the
  registry, schema and conformance tests.
6. Data, evidence and null discipline
null means unavailable, withheld or not applicable according to the typed
  contract. It never means zero, neutral, healthy or probably fine.
A measured zero remains zero.
Empty, refused, insufficient, degraded and error are distinct outcomes.
Every result carries scope, timestamp or as-of identity, schema/method/policy
  version, coverage and provenance appropriate to its contract.
Freshness is proven, not assumed from process liveness.
Coverage is measured, not inferred from the requested window.
Capture continuity requires segment, sequence, transition and watermark
  evidence appropriate to the claim.
Redis and Postgres cutoffs are recorded separately; do not claim cross-store
  atomicity that the system does not provide.
Future data must not leak into as-of features, fits, labels or decisions.
Model-supplied values are hypothetical inputs only when the contract names
  and labels them as such. They are never observed evidence.
7. Determinism and numerical integrity
Freeze evidence before deterministic evaluation.
Identical versioned inputs must produce identical typed outputs.
Use canonical decimal handling where price, tick, threshold or probability
  precision matters.
Name units in fields and contracts.
Reject NaN, infinity, duplicate JSON keys, invalid enums, unknown fields and
  booleans masquerading as integers at trust boundaries.
Bound rows, windows, payloads, replay work, memory, CPU and response size.
Over-budget work refuses explicitly; it does not truncate silently or return
  a partial result disguised as complete.
Statistical diagnostics must not be promoted to calibrated probabilities
  without out-of-sample calibration evidence.
Method, policy and schema changes are versioned. A semantic change without a
  version change is a defect.
8. Agent operating model
Agents should extract maximum technical value through structured autonomy.
8.1 Task contract
Before substantial work, define:
objective and non-goals;
governing documents;
semantic owner being changed;
allowed write set;
forbidden surfaces;
inputs and evidence required;
acceptance criteria;
tests and Docker qualification required;
rollback or deletion path;
decisions reserved for the operator.
Do not begin by editing the nearest file. First map the authority, dependency
and failure boundaries.
8.2 Specialist roles
For large work, use bounded specialists where available:
scout: maps code, contracts, history and blast radius;
implementer: owns one semantic slice and its tests;
verifier/authenticator: independently checks contract compliance, boundary
  violations, evidence quality and failure behaviour;
integrator: combines accepted slices and resolves interface conflicts.
Parallel agents must have disjoint write sets or isolated workspaces. Two
agents must not independently redefine the same contract, threshold, schema or
state axis.
A summary is not sufficient evidence for critical work. Specialists return
file paths, exact decisions, test results, unresolved risks and evidence
references.
8.3 Technical depth expected
Agents are expected to:
reason from first principles before copying an existing pattern;
identify invariants and prove where they are enforced;
compare at least one credible alternative for architectural changes;
analyse failure modes, race conditions, restart behaviour and partial writes;
consider numerical stability, complexity, memory and latency;
inspect callers and consumers before changing a contract;
write adversarial tests for boundary, stale, missing, duplicate, capped and
  malformed inputs;
challenge tests that merely mirror the implementation;
prefer deletion of obsolete authority over adding compatibility layers;
surface uncertainty instead of filling gaps with plausible prose.
Depth does not mean uncontrolled scope. The best change is the smallest
semantic slice that fully closes the problem.
8.4 Stop conditions
Stop and escalate when:
ownership of a concept cannot be determined;
two governing documents conflict on authority;
the change requires new credentials, network reach or write authority;
live admission, cutover or deletion of a runtime is implied but not approved;
historical evidence compatibility cannot be proven;
the only available implementation would bypass governance or a typed tool;
tests pass only by weakening the contract or redefining the expected result.
Escalation must state the decision required, options, consequences and the
agent's recommendation.
9. Change protocol
Map: identify owner, consumers, state, credentials, networks and tests.
Contract: define or update the typed contract before implementation.
Characterise: pin current behaviour when refactoring or migrating.
Implement: change one semantic slice at a time.
Enforce: add architecture, boundary and conformance tests.
Qualify: run focused tests, broader regression tests and Docker runtime
   checks proportionate to the blast radius.
Document: update the owning document, status banners and generated
   schemas in the same change.
Delete: remove superseded code, mirrors, aliases and stale docs or mark
   them historical with a pointer to current authority.
Report: state what changed, what did not, proof obtained, remaining
   risks and whether live behaviour is admitted.
Do not batch unrelated semantic changes into one opaque commit. Commit subjects
must describe the authority or contract changed, not merely the files touched.
10. Testing and qualification
Pytest count is not proof by itself.
Tests must be derived from contracts and failure modes, not only from the
implementation's current behaviour.
Required layers, as applicable:
pure unit and known-answer tests;
contract and schema-drift tests;
import-boundary and architecture tests;
state-charter and semantic-owner conformance tests;
characterisation and golden-fixture tests for migrations;
property, fuzz or adversarial input tests at trust boundaries;
deterministic replay tests;
stale, gap, duplicate, capped, malformed and unavailable-source tests;
credential-denial and closed-namespace tests;
restart, recovery and partial-failure tests;
Docker qualification with real Redis/Postgres, network boundaries, pinned
  images, health checks and failure injection for runtime changes.
A change is not production-ready merely because unit tests pass. Code complete,
test complete, Docker qualified, live admitted and cut over are separate
states. Report them separately.
Never weaken a test, broaden a fixture or change an expected value merely to
make an implementation pass. If the contract itself is wrong, change the
contract explicitly, version it and explain the semantic consequence.
11. Security and credential boundaries
Least privilege is the default.
Hermes receives tool URLs, not store credentials.
Reader services receive reader-only credentials scoped to named queries,
  tables, namespaces and commands.
Operator authority is not model authority.
No Docker socket in agent containers.
No exchange private keys or order credentials in analytical runtimes.
No arbitrary SQL, Redis key, file path, URL or program execution through a
  model-facing tool.
Secrets never enter prompts, memory, fixtures, logs, commits or tool results.
Authentication failure, authorisation denial and rate limiting are terminal
  for that attempt unless the governing contract defines a safe retry.
A prompt instruction is not a security boundary. Enforce boundaries through
  credentials, networks, schemas, server validation and tests.
12. Documentation discipline
Documentation is part of the semantic system.
One document owns each architectural question.
Current, target, superseded, historical and deferred states are labelled.
Claims about code must be pinned to paths, contracts or tests.
Do not copy a contract into multiple documents where it can drift.
Link to the owner instead of restating its full semantics.
Generated schemas and inventories are regenerated, not hand-edited.
When code moves authority, update the document in the same change.
Historical provenance is preserved, but historical material must not read as
  current instruction.
13. Definition of done
Work is done only when:
the semantic owner is explicit;
no second owner, mirror, shadow state or dual writer was introduced;
module boundaries and dependency direction are preserved;
public contracts are typed, bounded and versioned;
failure, stale, missing and refusal behaviour are explicit;
tests prove the contract and the boundary;
Docker qualification is complete where runtime behaviour changed;
generated artifacts and owning docs are updated;
obsolete paths are deleted, fenced or bannered;
live admission and cutover status are stated honestly;
the final report names residual risks and unproven claims.
If any item is missing, describe the work as partial. Do not call it complete
because the code compiles or the test suite is green.
14. Final instruction to agents
Be ambitious in reasoning and conservative in authority.
Use the full capability of the model to design better contracts, find hidden
coupling, prove invariants, attack failure modes and simplify the system.
Do not use that capability to improvise semantics, bypass deterministic code,
reinterpret mutable data or accumulate unowned state.
The system becomes stronger when every concept has one owner, every tool has
one job, every state transition has one authority and every claim can be
traced to evidence.