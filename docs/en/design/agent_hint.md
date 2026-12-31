# Agent Hint Inference-Side Support: Session Affinity and Scheduling Control Links

## 1. Background and Problems to Solve

Agent frameworks pass scheduling hints to the inference service through the `agent_hint` JSON block in the request body:
session identifiers and derivation relationships (spawn/fork/handoff), cache retention declarations (cache_control),
context rewrite versions (epoch), priority (priority/strict_priority), and state and prediction
(agent_status/prediction).

The Coordinator previously had a minimal implementation: request-body `agent_hint` block parsing (session_control,
context_management manage requests, block coordinates returned to the engine) and the `x-session-id` header fallback.
This design completes Agent Hint's full inference-side support at the protocol layer and the scheduling layer:

1. **Protocol layer**: normalized schema, body as the primary channel, legacy flat field compatible fallback, field default grounding, and wire-layer mapping;
2. **Scheduling layer**: session affinity (role isolation, epoch invalidation, parent session propagation), fresh balanced placement,
   soft priority admission (rate-limit reservation + soft load gate), and the strict_priority trust mechanism;
3. **Session lifecycle**: `session.state` in-band driving (resume/pause/stop/compact mapped to manage requests),
   finalize releasing affinity, and cache_control's keep-alive and expiry release; no public out-of-band state reporting channel is provided.

Overall principle: **malformed input never fails the request** (WARN + drop); all new behaviors are off by default,
with zero baseline scheduling change under the default configuration.

## 2. Protocol Boundary (unified on the request body `agent_hint`)

| Carrier | Responsibility |
| --- | --- |
| Request body `agent_hint` (normalized primary channel) | The sole channel for normalized fields: `session` / `context_management` / `latency_control` / `priority_control` / `cache_control`; missing fields fall back to default values |
| Legacy flat fields within the request body's `agent_hint` | Legacy client compatible fallback; when the normalized block exists, the corresponding normalized block wins, and legacy `session_id`, `agent_status`, `prediction`, `strict_priority`, `session_control`, `cache_control{ttl,msg_offset}` continue to be parsed |
| `x-session-id` / `x-parent-session-id` request headers | Only as the fallback source for legacy session IDs, not carrying the normalized protocol |
| `X-Strict-Priority-Token` request header | The strict_priority credential; the `strict_priority` declaration itself still comes from the request body |

`X-Agent-Hint` no longer carries protocol fields, and the entry no longer decodes or merges that header. Lifecycle state passes only through the in-request
`session.state`; no public `POST/GET /agent-status` endpoint is registered.

Channel arbitration rules:

- The parsing layer (`agent_hint.py`) reads `request_json["agent_hint"]` directly; the normalized nested blocks and the legacy flat
  fields merge within the same body object; **the normalized block wins**, and the legacy flat values take effect only when the corresponding normalized fields are missing;
- Session identity parsing priority: body nested `session{}` > body flat value > `x-session-id` and other header fallbacks;
- `session.state` maps within the same request to a `context_management` manage request: `pause`->`offload`,
  `resume`->`prefetch`, `stop`/`compact`->`evict`; `start`/`append` produce no manage edit. When the same request
  already has a valid session-targeted explicit `context_management`, the explicit block is kept per the legacy-compatible semantics and
  `session_control` is dropped, without appending the state-implied edit; other explicit blocks (non-session-targeted or
  `manage_request=false`) keep the existing edits, append the state-implied session edit and enable
  `manage_request`, without duplicate-appending the same session edit type;
- The legacy request-body `agent_status` field is still parsed as the body compatible fallback, but new requests follow `session.state`; the in-band
  `session.state` is the sole lifecycle control entry;
- Field modification scope: each request may carry or update `session.state`, `session.epoch`, `session.call_index`
  and the five normalized control blocks; `session_id` identifies the session, and `parent_session_id` / `derivation` /
  `agent_type` declare session relationships. Later requests of the same session may update state and hints, but after `finalize` only
  a `running` carrying an updated `epoch` can reuse that `session_id` as a new context generation.
- Unknown top-level fields from the body `agent_hint` are kept into `raw_extra`; unknown fields within known blocks and nested objects are kept
  by dotted path (e.g. `session.vendor_flag`, `context_management.edits[0].vendor_edit`); unknown fields
  never fail the request, reserving entries for future extension; unknown fields do not participate in Motor's scheduling or lifecycle control.

## 3. Modules and Data Flow

```text
Request --> fastapi_middleware (buffered JSON body; rate limiting: priority reservation / strict bypass)
     --> inference_server (request body agent_hint -> parse_agent_hint)
     --> dispatch (strict_priority trust verdict -> request info)
     --> AsyncSchedulerClient
            +-- policy_plugin API v3 (optional, returns placement / migration / ranked in one call)
            +-- SessionAffinityRuntime.resolve (Motor derives hit/parent/fresh/stale/epoch, and validates plugin migration)
            |    +-- BuiltinRebalancePolicy (policy/rebalance.py, computes MigrationScore)
            |    +-- RebalanceGuard (runtime/pin_rebalance.py, role / cooldown / budget sidecar admission only)
            +-- place() (balanced placement from policy/affinity.py, or the plugin candidate's revision conditional commit)
            +-- _apply_priority_load_gate (soft load gate, ordinary request filtering)
            +-- record(session_id, instance, role, epoch)
            +-- cache_declaration (explicit TTL accounting) + keeper (keep-alive / expiry release)
Control plane: in-band session.state --> lifecycle hook --> state machine / KVC ledger (central mode forwards the internal API) --> finalize releases pin / PUB
```

Modules involved: `domain/agent_hint.py` (Pydantic schema), `domain/agent_hint_wire.py`,
`domain/agent_session_status.py` (state machine), `domain/cache_declaration.py` (declaration ledger),
`domain/block_offset_translator.py` (block coordinate guard), `middleware/rate_limiter.py`,
`scheduler/runtime/{session_affinity,session_affinity_shared,scheduler_client,scheduler_server,zmq_protocol}.py`,
`api_server/inference_server.py`.

## 4. Sub-Feature Design

### 4.1 Schema Alignment and Wire Mapping

The normalized models of `agent_hint.py`:

- `SessionHint`: `session_id` / `parent_session_id` / `call_index` / `epoch` /
  `state` (`start|pause|resume|stop|compact|append`) and the existing derived fields;
- `ContextManagement`: `manage_request` + `edits[{type,start,end,target}]`;
- `LatencyControl`: `remaining_calls` / `output_tokens` / `interval_ms` /
  `latency_ms` / `latency_sensitive` / `next_action{state,tools[{name,expected_duration_s}],prob}`;
- `PriorityControl`: `priority{level,reason}` and `strict_priority{level,reason}`;
- `CacheControl`: `type=ephemeral` / `ttl_s` / `msg_offset`.

The parse result continues using the flat `AgentHintInfo` for existing consumers: the priority flattens to
`priority_control.priority: int` + `reason`; `strict_priority` enters
`AgentHintInfo.strict_priority` and passes through the trust gate; missing fields use defaults, and unknown fields go into
`raw_extra` (top-level by field name, within known blocks by dotted path). Legacy body shapes (flat `session_id`, `agent_status`, `prediction`,
top-level `strict_priority`, `session_control`, legacy `cache_control{ttl,msg_offset}`)
continue to be parsed compatibly. `agent_hint_wire.py` only extracts body fields and translates body -> engine fields,
no longer parsing request-header protocols.

cache_control: `type` accepts only `ephemeral` (`pin` is deprecated and removed); `ttl_s` coexists with legacy
`ttl` (`ttl_s` wins, clamped [60, 3600]); `range.unit` **accepts `message` only** —
`range.end` maps to `msg_offset` (the 1-based effective start, aligned with `compute_block_offset`),
and `start>0` and other values (including `token`) drop the range + WARN, keeping `type`/`ttl` and the other fields.
`token` is not a protocol value: storing it without conversion would quietly amplify "keep the first N tokens" into "keep the whole session",
so the whitelist is converged and the dead code branch removed; `compute_block_offset()` adds a guard for `msg_offset=None`.

Observability: the `scheduled` scheduling log appends `prio=<level>`, `aff=<outcome>`, `sp=<level>`,
`reason=` fields.

### 4.2 Session Affinity: Role Isolation, Epoch Invalidation, Parent Session Propagation

- **Role isolation**: the affinity table key changes from `session_id` to `(role, session_id)`. Under PD disaggregation, the same
  request allocates P first then D; a global key would mistakenly delete P's pin, causing topology stickiness failure; the role-pool namespaces
  are mutually invisible.
- **Epoch awareness**: the pin records the `session.epoch` at creation. Invalidation rule: invalid only when both the stored epoch and the
  request epoch are non-None and differ — compatible with clients not carrying epochs (never mis-killed).
- **Parent session propagation**: a sub-agent shares the system prompt and long prefix with the parent session; when the own pin does not exist, the
  parent pin is probed (without epoch validation), avoiding duplicate prefill.

Pin resolution is a pure function `resolve_session_pin(table, session_id, parent_session_id, epoch, role, eligible) -> (instance_id, outcome)`, with outcome in `hit/parent/fresh/stale/epoch/none/-`
i.e. the `aff=` log values. Resolution applies only to requests not pinned by a `SchedulingConstraint` (constraint pinning
takes priority); after a successful allocation, `record` the sub-session's own pin. The affinity table supports an in-process implementation and a
`/dev/shm` shared-memory implementation (`MOTOR_SESSION_AFFINITY_SHARED=1`, visible across workers/restarts,
falling back to the in-process table by catching ImportError when unavailable).

### 4.3 Fresh Balanced Placement

In sticky mode, fresh is the only placement moment, but the regular policy is a memoryless instantaneous load selection: concurrent fresh
bursts (~50ms apart) each read the same workload SHM snapshot, cannot see each other's commits, and the tie arbitration
degenerates into nondeterministic placements; pinning locks in and amplifies the deviation (experiment: 8-session request distribution 71/29, P90 TTFT
1839ms vs baseline 1235ms).

`MOTOR_SESSION_AFFINITY_PLACEMENT=balanced` picks the smallest instance for decisions that will create a new pin
(outcome in fresh/stale/epoch) by the lexicographic order of the triple:

```text
score(i) = ( number of sessions pinned to i in the affinity table,   # sticky committed load (committed at decision time, spread across batch arrivals)
              SHM active_tokens total,      # instantaneous in-flight load
              placement_seq % len(tied) )  # process-local monotonic counter, spreading 50ms-level bursts
```

The `hit`/`parent` paths are unchanged (pin-following is the source of the sticky benefit); the candidate set and the pinning path filters align
(engine_type/dispatch_capability/circuit-breaking), and the selected instance never fails in later pin resolution;
an empty eligible falls back to the regular policy path. The shared table adds a `count_pins_by_instance()` slot scan.
The log appends `placement=balanced` to the affinity INFO line, with the `aff=` value unchanged.

### 4.4 Soft Priority Admission (Rate-Limit Reservation + Scheduling Gate)

Priority is extracted from the request body's `agent_hint`: the middleware reads `priority_control`/`strict_priority` from the limited JSON body
before rate limiting, and replays the same body to the downstream; `X-Agent-Hint`
no longer participates in priority parsing.

- **Rate-limit reservation**: `RateLimitConfig.priority_reserve_ratio` ([0, 0.9], 0=off) —
  the bucket capacity is proportionally reserved; ordinary requests consume down to the reserve (the full-bucket 429 behavior is as today); requests with priority >=
  `priority_admission_level` can penetrate the reserved quota; hot updates recompute synchronously.
- **Scheduling soft load gate**: `SchedulerConfig.priority_load_threshold` (endpoint load score gate,
  0=off) — ordinary requests filter instances where "all endpoint scores >= threshold"; **the gate never causes request failure**;
  an empty filter result returns the original list with a WARNING. The authoritative reselection path (CAS conflict fallback) does no gate filtering.
- The `priority_admission_level` single configuration source is in `SchedulerConfig`, shared by rate limiting and scheduling.

### 4.5 strict_priority Trust Mechanism

`strict_priority` (hard priority) has a forgery risk, so its consumption is gated by a configuration-based trust gate:

```text
Configuration: strict_priority_config { enabled: bool = false, tokens: list[str] = [] }
Request: X-Strict-Priority-Token: <token>
Rule: enabled && tokens non-empty && token matched -> trusted; otherwise stripped at entry (set to None + WARN)
```

The trust rule's sole entry is `strict_priority_trusted()`, shared by dispatch and the rate-limit middleware;
an untrusted declaration is invisible — there is no "unauthenticated but consumed" path. `enabled=true` with empty tokens
is a configuration validation error. The consumption points of a trusted declaration: rate-limiting **global bypass** (no token consumption, never 429),
and full exemption from the soft load gate. The uniqueness of the trust entry lets authentication/signing/mTLS upgrades leave the consumption points untouched.
`priority.reason` has no trust requirement, going into the `reason=` audit field.

### 4.6 Lifecycle State: In-Band `session.state`

The normalized request puts the lifecycle state in the request body's `agent_hint.session.state`. State normalization to the existing lifecycle:

| `session.state` | Lifecycle state | Same-request `context_management` edit |
| --- | --- | --- |
| `start` / `append` | `running` | None |
| `pause` | `pause` | `offload` (target=session) |
| `resume` | `resume` | `prefetch` (target=session) |
| `compact` | `running` | `evict` (target=session) |
| `stop` | `finalize` | `evict` (target=session) |

`apply_session_control_autofill` maps `session.state` into the same request's
`context_management` manage request before dispatch parsing. Therefore the engine actions of resume/pause/stop/compact are carried by the **in-request
manage request**; when the same request already has a valid session-targeted explicit `context_management`
(`manage_request=true` with a session-targeted edit), the explicit block wins per the legacy-compatible semantics,
`session_control` is dropped and no state-implied edit is appended; other explicit blocks (non-session-targeted or
`manage_request=false`) keep the existing edits, append the state-implied session edit and enable
`manage_request`, without duplicate-appending the same session edit type. `session.state` still serves as the in-band lifecycle state.

The dispatch calls `_on_agent_hint_state` after the route returns successfully to update the state machine/KVC ledger: the selection phase still uses the
old session affinity pin, and a failed response does not commit the lifecycle state; a `stop` request does not write a new affinity pin.
When the request already carries a manage request, the hook avoids duplicate engine action dispatch with `dispatch_action=false`; the state is still
recorded, and `finalize` still releases the session affinity pin. After `finalize` the ledger accepts only `evict`, and is not re-marked as offloaded by the same request's
`offload`. Motor no longer maintains idle timers; `pause` does not trigger offload/evict on the server side with a delay.
The session-targeted `context_management` edit types actually carried in the same request synchronously update the session's
`offloaded` / `evicted` ledger: `offload` marks offloaded, `evict` marks evicted and clears the offloaded flag,
`prefetch` clears both; `evict` arriving in the same request with `running` does not falsely report a pause-without-resume alarm.
This update does not wait for the engine response; it records Motor's accepted local residency intent,
not that the physical KV has been completed as intended; when an action cannot be inferred from the normalized state (for example, `compact` and
`start` / `append` both map to `running`), the actual edit types in the request prevail.
With `central_lifecycle=true`, the worker forwards the in-band state to Obs's `/internal/agent-status`
(carrying the same set of flags and session-targeted edit types), with a single owner maintaining the state machine and ledger.
The forwarding enters a bounded queue sent sequentially by a single background worker; on queue full, it drops and alarms; on service shutdown, it stops receiving and waits to clean the unfinished forwards.

The state machine is enabled by `agent_status_config.enabled` **or** `kvc_lifecycle_config.enabled`.
`AgentSessionStateMachine` (bounded LRU in the worker process, default 65536 entries) tolerates out-of-order transition rules, is
`finalize`-terminal-idempotent (after the terminal state, other states applied=false), TTL expires lazily by the server receive time
(not trusting the client clock), and has no background sweeper thread. The legacy `tool`/`suspend` aliases normalize to `pause`.

**finalize -> release the session affinity pin** (cross-worker):

```text
worker (in-band session.state=stop)
  +-- local table directly drop_all_roles(session_id)      # single worker immediate (main path)
  +-- DEALER notify -> Mgmt dispatcher
        +-- PUB topic agent_status -> all worker SUBs
              +-- each worker drop_all_roles (idempotent no-op)
```

New control-plane request type `AGENT_STATUS_NOTIFY` and PUB topic `agent_status`, mirroring
the circuit-breaker event's fire-and-forget pattern (transport disconnect WARN drop). PUB does not queue:
a not-yet-ready worker may miss it, and pin residue is covered by epoch/stale/LRU; in shared-table mode,
`drop_all_roles` takes effect machine-wide with a single local clear, and the PUB broadcast remains
necessary for the fallback table form (in-process table, multi-worker).

### 4.7 cache_control Declaration Lifecycle (Affinity TTL)

The session affinity binding was constrained only by LRU capacity, finalize, and instance loss; the client's "keep this prefix for N seconds"
declaration previously had no consumer. Added `CacheDeclarationTable` (lock-protected bounded LRU OrderedDict,
`time.monotonic` based, TTL double-clamped) + the `AsyncSchedulerClient` background keeper task.

**Naming and boundary**: this phase's deliverable is **affinity TTL** — the declaration ledger and affinity lifecycle
(accounting, keep-alive, expiry release), **not a KV residency guarantee**: the keeper only refreshes the routing table LRU and releases
pins, without changing the engine block retention/eviction policy; when the pin exists the KV may already have been evicted by the engine, and after the pin is
deleted the KV may still reside. Real block-level retain/offload/prefetch requires engine capability negotiation and
completion feedback, and is a subsequent capability after the hook reserved in §4.6 (consistent with vLLM upstream KvHintsEnvelope's
"transport only, no execution" positioning). The acceptance criteria are in the verification document §1.

- **Accounting**: only declarations explicitly carrying `ttl`/`ttl_s` are accounted (the parsing layer adds the server-derived field
  `ttl_explicit`, distinguishing "the client asked for retention" from "the parsing layer default 300"; not serialized into the engine
  payload). The three mainstream harnesses do not send `ttl_s`, and this restriction guarantees zero behavioral impact in production;
- **Expiry release**: the sweep takes out expired declarations and conditionally releases — the pin slot's `renewed_at` (only updated by
  record, get touches don't count) later than this worker's declaration's wall accounting time means another worker has re-allocated/renewed
  the pin after the declaration (whose declaration is later and possibly longer); in that case the release is skipped and the management is handed to
  the renewing worker's keeper, avoiding a local short-TTL ledger mistakenly deleting a binding still valid on the shared table; the release action is
  rate-limited by `_SWEEP_RELEASE_BATCH` (64/round), so a concentrated expiry is digested over multiple rounds without long blocking of the event
  loop; lazy expiry does not lose events — when the request path and the keeper run concurrently, the expired declaration moves into the
  pending-release queue (bounded);
- **Keep-alive protection**: for active declarations, `get(session_id, role)` refreshes the affinity LRU recency one by one,
  without changing the eviction algorithm itself, and the cost stays off the request path;
- **Coordination**: finalize/existing release paths delete the declaration and cancel the pending release (the keeper does not double
  release); capacity eviction only drops the ledger entry without queueing (overflow degrades to today's behavior, without destructive actions the
  client did not request); a keeper single-round failure is swallowed and alarmed, never affecting the request path.

### 4.8 Shared Affinity Table Implementation Hardening (Review Fixes)

The shared memory layout of `session_affinity_shared.py` was upgraded (including subsequent rounds, currently `MSAFF7`),
fixing multiple implementation defects found in review:

- **Tombstone deletion**: the linear-probe table previously zeroed the slot on deletion, truncating the probe chain — subsequent keys starting at the same slot as the deleted key all became
  unreachable (review 194527742, reproduced with a two-session collision). Deletion changed to a
  tombstone mark (preserving the probe chain; insertion prefers reusing tombstones to shorten the chain);
- **Session digest label**: the slot's session area originally stored the raw id truncated to 64 bytes, while the key digest
  was computed on the full id — after record, an overlong/multi-byte id's get/finalize always missed (review
  194527795). Changed to store a `sha256(session_id)[:32]` hex label, consistent for any id throughout;
- **O(1) per-instance counting**: the balanced placement's pin count previously did a full-table flock
  scan on the request path (tens of milliseconds for a 65536-slot table). The file header adds a per-(role, instance) incremental count area
  (maintained under the same lock by record/drop, reconciled at attach to fix drift), making `count_pins_by_instance`
  an O(1) read; an unknown role, or the existence of a pin with id >= `_COUNTER_INSTANCES` (per-role overflow
  flag non-zero) falls back to the full-table scan, avoiding missing counts for out-of-range instances (PR #1196 review).

### 4.9 Session State Machine Hardening (Review Fixes)

- **Cross-worker terminal state**: the PUB `agent_status` fan-out previously only drove pin release; the workers'
  state machines were independent — after worker A's finalize, worker B could still accept running, violating the terminal-state
  irreversibility contract (review 194528015). Now the fan-out event also drives each worker's local state machine
  (`agent_status_state_listener`; a listener failure only WARNs, without affecting pin release).

### 4.10 Strict Trust Gate Hardening (Review Fixes)

- **Hot-update immediate effect**: the middleware no longer copies enabled/tokens snapshots, instead live-reading
  `RateLimitConfigHolder`, and `_apply_config_changes` synchronously refreshes the holder fields —
  disabling or rotating a token immediately invalidates the old credentials (review 194528148);
- **Credential redaction**: `X-Strict-Priority-Token` is added to the `filter_sensitive_headers`
  list, and the DEBUG header dumps no longer leak plaintext credentials (review 194528212);
- **Numeric tolerance**: all numeric entries of the hint parsing uniformly use `_finite_int` (rejecting `1e999`-type
  non-finite numbers, catching OverflowError), and the Pydantic construction of the nested `prediction.next_action.tools[]` is within the
  exception boundary — a malformed optional hint stays WARN + dropped, without making the inference request
  500 (review 194526933 / 194527501).

### 4.11 Unified Scheduler Policy Plugin and Soft Pin Rebalancing

**Unified socket and responsibility boundary**: session affinity, new-pin placement, and endpoint ranking uniformly reuse
`scheduler_config.policy_plugin` and the Entry Point group `mindie_motor.scheduling_policies`, no longer providing
`session_affinity_policy` configuration, a separate affinity socket, or source-path loading. Plugins must be packaged as wheels installed into the Inference
Worker's Python environment; an independent subprocess is created per role, with constructor parameters only from `options`, not allowing implicit environment-variable reads as a
configuration channel. API v2's `EndpointSelectionPolicy.rank()` remains compatible; API v3's
`SchedulingPolicy.decide(selection) -> SchedulingDecision | None` can return:

| `SchedulingDecision` field | Semantics |
| --- | --- |
| `placement: PlacementDecision \| None` | Proposes a new-pin placement; `PlacementDecision` contains only `instance_id` within the gated eligible and an optional `endpoint_id`; `None` uses Motor's built-in placement |
| `migration: MigrationDecision \| None` | Proposes migrating the existing own pin to another eligible instance; `MigrationDecision` contains only `instance_id`, `migration_cost`, `migration_benefit`; when `None`, Motor's built-in scoring can fill in |
| `ranked: tuple[RankedCandidate, ...] \| None` | Overrides endpoint ranking; `None` uses the role's configured built-in selection policy |

The three fields are independent; uncovered capabilities continue on Motor's built-in path; returning `None` or an empty `SchedulingDecision()` is equivalent to using
all built-in policies. `SelectionInput.affinity` provides a read-only `AffinityContext`, containing `session_id`,
`parent_session_id`, `epoch`, `own_pin`/`parent_pin`, the complete `eligible_instance_ids`, the gated
`placement_eligible_instance_ids`, `pin_counts`, `instance_active_tokens`, `request_active_tokens`,
`route_enabled`, `migration_allowed`, and `hard_pin`. The public contract no longer exposes `pin_snapshot_revision` or
`placement_seq`; both are kept only in Motor's internal `AffinitySnapshot` for revision conditional commits and concurrent burst rotation.

The plugin no longer returns `pin`, `outcome=hit/parent/fresh/stale/epoch/migrate/none`, `drop_own`, or `expected_own`.
Affinity hits, parent session propagation, stale/epoch derivation, and invalid pin cleanup are all decided by Motor from the authoritative pin table. The plugin can only submit
`placement` or `migration` intents, and must not modify the pin table, shared memory, or the migration ledger.

**Contract validation and fallback**: the plugin subprocess matches the unique entry by the Entry Point name, validating the API version (v2 `rank()` or v3
`decide()`) and the synchronous method. Motor validates the protocol, candidate IDs, duplicates/exclusions, finite scores, and output structure in the parent process;
an invalid response, timeout, or exception reclaims the process and cools it per `cooldown_seconds`, with the current request falling back to the built-in path. `SessionAffinityRuntime` re-validates the
decision semantics against Motor state:

- `placement.instance_id` must be a non-negative non-bool integer within `placement_eligible_instance_ids`; `endpoint_id`
  must be `None` or a non-negative non-bool integer. Motor uses per-role pin revision conditional commits, reusing already-compatible concurrent pins;
  on revision conflict or an invalid target, this round switches to the configured built-in placement / normal selection path.
- `migration` is allowed only when `migration_allowed=true` and an own pin exists; the target must differ from the own pin and be within the full
  eligible; the own pin must still be eligible, epoch compatible, `request_active_tokens > 0`, `migration_cost` finite and no less than
  `request_active_tokens`, and `migration_benefit` finite and greater than 0. A semantically invalid field is only rejected, with Motor's built-in scoring
  filling in; when a legal candidate is rejected by the admission layer, the original pin is kept, without retrying the built-in migration.
- `ranked` rules stay unchanged; API v3's `ranked` falls back directly to the built-in path on a CAS conflict, without calling the plugin again.

**Policy, runtime, and admission layers**:

| Module | Responsibility |
| --- | --- |
| `scheduler/policy/api.py` | Public, serializable API v2/v3 DTOs and abstract classes |
| `scheduler/policy/affinity.py` | The pure `balanced` algorithm `select_balanced_instance()` and `BuiltinAffinityPolicy` |
| `scheduler/policy/rebalance.py` | The pure migration scoring `select_migration_target()`, `score_migration()`, `BuiltinRebalancePolicy`, and `MigrationScore` |
| `scheduler/affinity/store.py` | The `SessionAffinityStore` Protocol, `SessionPin`, and reusable verdicts |
| `scheduler/affinity/runtime.py` | Motor state derivation, plugin semantic validation, revision/CAS commit, and migration orchestration; does not import `scheduler/runtime/*` |
| `scheduler/runtime/pin_rebalance.py` | `RebalanceGuard`, role/cooldown/budget sidecar admission, metrics, and `create_rebalance_guard_from_config()` |
| `scheduler/runtime/pin_rebalance_state.py` | The explicit `state_dir`/`shm_key` sidecar files and atomic updates |
| `scheduler/runtime/session_affinity.py`, `session_affinity_shared.py` | The in-process and shared-memory implementations of `SessionAffinityStore` |

**Built-in soft pin rebalancing**: when no Boost or other plugin is loaded, setting `MOTOR_SESSION_AFFINITY=1` and enabling and configuring a positive budget in
`scheduler_config.session_affinity_rebalance` makes Motor independently run the migration evaluation. For each legal
non-pinned target:

```text
effective_cost = max(request_active_tokens, min_cost)
benefit(B)     = load_weight * (load(pin) - load(B) - skew_ratio * load(pin)) - effective_cost
```

Only a maximum `benefit > 0` forms a migration candidate, with tied targets rotated by the internal `placement_seq`; missing loads count as 0, and negative loads are clamped to
0. `BuiltinRebalancePolicy.evaluate()` returns `MigrationScore(valid, target_instance_id, benefit, cost)`,
and only `should_migrate=true` enters `RebalanceGuard.admit_migration()`. The plugin receives its own algorithm parameters through
`policy_plugin.options` and returns a `MigrationDecision`, also validated and admitted by Motor.

All rebalancing parameters live in `motor_coordinator_config.scheduler_config.session_affinity_rebalance`:

```json
{
  "motor_coordinator_config": {
    "scheduler_config": {
      "session_affinity_rebalance": {
        "enabled": true,
        "roles": ["prefill", "union"],
        "budget": 200000,
        "budget_window_s": 10,
        "cooldown_s": 30,
        "load_weight": 1.0,
        "min_cost": 0,
        "skew_ratio": 0.3,
        "state_dir": "/dev/shm"
      }
    }
  }
}
```

| Configuration field | Default | Validation and semantics |
| --- | --- | --- |
| `enabled` | `false` | Must be bool; when `true`, requires `budget > 0` |
| `roles` | `["prefill", "union"]` | Non-empty, no duplicates; only `prefill/decode/union/encode` allowed |
| `budget` | `0.0` | Non-negative finite; when enabled, the per-role per-window cumulative cost cap, which must be a finite positive number; `0` is not an infinite budget |
| `budget_window_s` | `10.0` | Finite and `> 0` |
| `cooldown_s` | `30.0` | Finite and `>= 0`; `0` disables the per-session cooldown |
| `load_weight` | `1.0` | Finite and `>= 0`; the built-in scoring's load-difference weight |
| `min_cost` | `0.0` | Finite and `>= 0`; the built-in scoring's minimum migration cost |
| `skew_ratio` | `0.3` | Finite and `>= 0`; the hysteresis ratio relative to the pinned load |
| `state_dir` | `"/dev/shm"` | A non-empty absolute path without leading/trailing whitespace or NUL |

Unknown fields in the configuration object, non-object values like explicit `null`, bools impersonating numbers, or parameters outside the above bounds error at the configuration validation stage, rather than silently
falling back at runtime. The legacy rebalancing environment variables have all been removed; `MOTOR_SESSION_AFFINITY_SHM_KEY` remains the shared affinity table and
sidecar file name key.

`pin_rebalance_state.py` maintains the cross-worker ledger at
`<STATE_DIR>/motor_session_affinity_rebalance_<SHM_KEY>_s65536_v2.bin`,
magic `MSRBL2` / layout v2, using exclusive `flock` to atomically execute "cooldown check -> budget reserve ->
write cooldown stamp". The budget slot is `(window_start_s, window_s, used)`; changing the window size across restarts resets to the current window, avoiding
permanently refusing traffic; a corrupted negative/NaN `used` in the same window returns `degraded` fail-closed and records a warning/failure counter, automatically resetting
the budget slot and recovering after entering a later window; a closed fd or I/O failure returns `degraded`. An invalid cooldown returns `cooldown` without consuming
budget or writing a stamp. The built-in migration cost unit is tokens; the plugin's `migration_cost` unit is defined by the plugin — Motor only requires finite and no less than
`request_active_tokens`, and the budget window follows the same unit.

**Request path and fallback**: the own-pin rebalancing query uses the full eligible set; the new pin's `place()` uses the gated eligible.
`request_active_tokens` is computed when session affinity or the API v3 plugin participates, reusing one active-token snapshot per request; Prefill/
Union preferentially reuses the request-entry cached `req_info.token_ids`; on the external affinity/API v3 workload computation path, the local tokenizer is used on demand only when
Render is off (preferring `kv_conductor_config.model_path`, or the unique `engine_config.model` when unconfigured).
When Render is on but `token_ids` is missing, that path does not trigger the local tokenizer loading, falling back directly to a non-zero-length heuristic. A request entering the affinity/plugin path uses the same workload
for allocation accounting; when not on that path, `round_robin` still keeps zero demand. `domain/request_workload.py` only defines
the `RequestTokenizer` Protocol and receives the tokenizer through an optional `tokenizer_factory`, no longer reverse-importing
`policy.kv_cache_affinity.TokenizerManager`; the local tokenizer factory is lazily loaded and injected by `AsyncSchedulerClient` when Render
is off.

API v3's `ranked` no longer recalls the plugin after a CAS conflict, falling back directly to the built-in path; `placement` uses internal revision conditional commits,
going directly to the built-in placement/normal selection path after a conflict. When the migration target fails, `_fallback_to_own_pin` passes through the pin fallback permissions, forming the
`migration -> own pin -> policy` bounded two-hop; `drop_session_if_instance()` returns whether to skip subsequent affinity resolution:
true when the pin does not exist / was just deleted / still points to the failed instance after the concurrency window, and false when the pin has been concurrently re-bound to another instance, triggering re-resolution. A request pinned by a
`SchedulingConstraint` and a KV manage request keeps the hard pin through `hard_pin=true`: the own pin resolution bypasses the load
gate and `migration_allowed=false`; the new pin placement still uses the gated `placement_eligible_instance_ids`.

**Metrics**: the Worker metaserver's `motor_policy_*` exposes the unified policy subprocess's loading, calls, exceptions, timeouts, fallback reasons, and
durations; `motor_session_affinity_rebalance_total{role,result}`, `..._target_total{role,instance_id}` record
the admission results and targets of built-in or plugin migrations; the admission result values are `migrate`, `cooldown`, `budget`, `disabled`,
`degraded`, and the admission layer is not called when there is no migration candidate or the benefit is not positive. `motor_session_affinity_rebalance_cost` is a standard cumulative
histogram (`_bucket{role,le}`, `_sum`, `_count`), buckets 256/1024/4096/16384/65536/+Inf, recording the estimated cost only when the admission result is `migrate`. The old `motor_affinity_policy_*`
metrics were removed with the separate socket; when the target allocation fails and falls back, the already-admitted target/cost samples are not rolled back.

### 4.12 Mainstream Harness Native Session Identity Integration (First Batch)

`domain/session_identity.py` extracts a complete `NativeSessionIdentity(session_id, parent_session_id, source)` from the native protocol fields; `parse_agent_hint()` consumes the result when the explicit body / `X-Agent-Hint` does not provide an identity,
and records `AgentHintInfo.session_source`. Supported scope:

| Source | Request fields | `session_source` |
| --- | --- | --- |
| Claude Code | Root: `x-claude-code-session-id`; sub-agent: `x-claude-code-agent-id`; parent: `x-claude-code-parent-agent-id` | `claude_code` |
| Codex | Session: `thread-id`; parent thread: `x-codex-parent-thread-id` | `codex` |
| DSH | `x-deepseek-harness-session-id` | `dsh` |
| OpenCode / legacy compatible | `x-session-id`; parent session: `x-parent-session-id` | `opencode` |
| `/v1/responses` body | `conversation_params.conversation_id` | `responses_conversation` |
| `/v1/responses` body fallback | `client_metadata.thread_id` > `client_metadata.session_id` | `responses_client_metadata` |
| Explicit request body / `X-Agent-Hint` | `agent_hint.session_id` / `session.session_id` | `agent_hint` / `x-agent-hint` |
| Legacy parent header fallback | Reads `x-parent-session-id` only when no native identity is selected | `x-parent-session-id` |

Constraints and boundaries:

- Claude root sessions (no `x-claude-code-agent-id`, or the agent-id equal to the root) ignore `x-claude-code-parent-agent-id`;
  a Claude sub-agent without the parent header falls back to the root as the parent. Codex/OpenCode parent headers take effect directly per protocol;
  DSH's first batch parses only the session ID, without introducing epoch semantics (`x-deepseek-harness-compact` and the like are for later evaluation).
- A native root session never mixes with the generic `x-parent-session-id`; in the OpenCode scenario, `x-session-id + x-parent-session-id`
  parses normally as the same native source. When an explicit body / `X-Agent-Hint` coexists with the generic parent header, the existing per-field fallback semantics are kept.
- The `/v1/responses` body fields are parsed only under the exact route `v1/responses` (`validate_and_sanitize_path()` already strips the leading `/`),
  and are ignored on other paths even if the same-named fields appear. The Responses `conversation_id` takes precedence over the native request headers, which take precedence over
  `client_metadata`.
- The length/invalid-value validation also covers the existing legacy body, `X-Agent-Hint`, and `x-session-id` sources: previously any non-empty string could
  enter the table; after the upgrade, an overlong or control-character-containing ID is treated as no identity (WARN + passthrough, no pin created). Clients must keep
  session IDs within 256 UTF-8 bytes.
- The native fields affect only Motor scheduling; `req_data` does not add `agent_hint`, and the original request body is not rewritten. The entry dispatch logs
  `session identity resolved req_id=... session_id=... parent_session_id=... session_source=...` after a successful parse.
- The first batch does not change the `X-Agent-Hint` protocol boundary, priority, epoch, TTL, or rebalancing logic; the native identity resolves into
  `AgentHintInfo.session_id/parent_session_id` and then reuses the existing affinity scheduling full chain.

## 5. Configuration and Switches

### 5.1 New user_config Sections (all with defaults; default = off = zero behavior change)

| Section | Field | Default | Description |
| --- | --- | --- | --- |
| `rate_limit_config.priority_reserve_ratio` | float | 0.0 | Rate-limit reservation ratio [0, 0.9] |
| `scheduler_config.priority_load_threshold` | int | 0 | Soft load score gate, 0=off |
| `scheduler_config.priority_admission_level` | int | 3 | Priority >= this value is exempt from the gate / penetrates the reserve |
| `strict_priority_config.enabled` | bool | false | Trust gate switch (when on, tokens must be non-empty) |
| `strict_priority_config.tokens` | list[str] | [] | Bootstrap trust tokens |
| `agent_status_config.enabled` | bool | false | Enables the in-band `session.state` state machine (effective at startup; no public state endpoint registered) |
| `agent_status_config.central_lifecycle` | bool | false | When true, Obs's single owner maintains the state machine and KVC ledger, and workers forward events |
| `agent_status_config.session_ttl_s` | int | 3600 | Session record TTL (>0) |
| `agent_status_config.max_sessions` | int | 65536 | Bounded storage cap (>0) |
| `kvc_lifecycle_config.enabled` | bool | false | KVC lifecycle ledger (explicit in-band offload/prefetch/evict); no idle timer eviction |

### 5.2 Environment Variables (following the session affinity env family pattern)

| Environment variable | Meaning | Default |
| --- | --- | --- |
| `MOTOR_SESSION_AFFINITY` | Session affinity master switch | Off |
| `MOTOR_SESSION_AFFINITY_MAX` | Affinity table LRU capacity cap | 65536 |
| `MOTOR_SESSION_AFFINITY_SHARED` | Affinity table shared-memory (across workers/restarts) | Off |
| `MOTOR_SESSION_AFFINITY_PLACEMENT` | Fresh placement policy (`policy`/`balanced`) | policy |
| `MOTOR_SESSION_AFFINITY_ROUTE` | Whether to route by affinity on a pin hit; `0` only records the pin location | On |
| `MOTOR_SESSION_AFFINITY_SHM_KEY` | The shared affinity table and rebalancing sidecar file key | `default` |
| `MOTOR_CACHE_CONTROL_LIFECYCLE` | Declaration lifecycle master switch | Off |
| `MOTOR_CACHE_CONTROL_MAX` | Declaration table capacity | 65536 |
| `MOTOR_CACHE_CONTROL_TTL_MAX_S` | TTL upper clamp | 3600 |
| `MOTOR_CACHE_CONTROL_SWEEP_INTERVAL_S` | Keeper period (floor 1s) | 5 |

## 6. Failure Model and Trust Boundaries

- **Parsing layer**: malformed hints WARN + drop, never failing the request (consistent for the normalized body and legacy flat fields);
- **Scheduling layer**: affinity/gate/placement all follow "availability first" — empty eligible falls back to the regular path;
- **Trust boundary**: `strict_priority` is configuration-token based; the in-band `session.state` can self-report the session state,
  and the written content = the session state record (bounded) + the finalize-triggered pin cleanup (impact = cache affinity disturbance);
  without authentication, it is treated at the same level as self-reported hints; malicious abuse can never fail the request, and security hardening follows subsequent authentication capabilities;
- **Event channel**: ZMQ PUB does not queue and may miss; pin/state residue is covered by TTL/LRU/stale;
- **Resource boundary**: the state machine and declaration table are LRU-bounded, and the pending-release queue is bounded.

## 7. Testing and Verification

Unit and integration tests cover: body normalized protocol parsing (normalized block priority / legacy flat fallback / malformed input), the `session.state`
to manage-request mapping and deduplication, affinity role isolation/epoch/parent/LRU boundaries, balanced placement triples and
burst determinism, rate-limit reservation semantics and hot updates, gate filtering and fallback, trust gate stripping, state machine transition contracts,
finalize cross-process release, and declaration accounting / expiry release / keep-alive coordination. The test list and execution records are in
[Agent Hint verification records](agent_hint_verification.md).
