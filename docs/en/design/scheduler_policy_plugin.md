# Coordinator Custom Scheduler Policy Plugin Design

## Background and Goals

MindIE Motor provides round-robin, load balancing, KV affinity, and dynamic bucketing as built-in selection policies. When users need custom algorithms, modifying Motor's core code increases delivery and upgrade costs.

This design reuses the existing `policy_plugin` socket, extending in-role new-pin placement, existing-pin migration, and endpoint ranking through standalone plugins, with the following goals:

- **Independent delivery**: package the algorithm as a Python wheel, enabled via configuration, without modifying Motor source.
- **Per-role configuration**: Prefill, Decode, Union, and Encode can each use a plugin or a built-in policy.
- **Unified socket**: reuses the existing `mindie_motor.scheduling_policies` Entry Point and `policy_plugin` configuration, adding no separate affinity plugin socket.
- **Partial override**: an API v3 plugin can override `placement`, `migration`, and `ranked` separately; session affinity state is still derived internally by Motor, and uncovered capabilities use Motor's built-in implementations.
- **Fault fallback**: on plugin exception, timeout, busy, or rejected decision, the current request falls back to the corresponding built-in policy.
- **Core constraints retained**: Motor remains responsible for the pin table, shared memory, candidate filtering, CAS commits, migration admission, load accounting, and release.
- **Observable**: plugin loading, calls, and fallbacks are visible through Worker logs and metrics.

Without a plugin loaded, Motor's built-in session affinity, fresh placement, and soft pin rebalancing are fully usable; plugins like MindAgent-Boost are optional enhancements/backup, not prerequisites. The plugin only decides on the candidate pool of the role already determined by the Router, and is not responsible for the topology selection between colocation and PD disaggregation. Requests pinned by `SchedulingConstraint`, precision probes, and KV manage requests keep hard constraints and do not participate in migration.

## Design Overview

### Architecture and Responsibilities

```mermaid
flowchart TD
    R[Router determines role] --> C[Inference Worker: filter candidates and build snapshot]
    C -->|Role has a customer plugin| P[Select PolicyRunner by role]
    P --> S[Customer plugin subprocess<br/>API v3 decide / API v2 rank]
    C --> A[Motor built-in affinity / placement / rebalancing<br/>missing or rejected capabilities]
    C -->|No customer plugin configured| B[Built-in endpoint policies]
    S -->|placement / migration / ranked| C
    A --> C
    B --> C
    C --> M[Rust SHM: CAS allocation and load accounting]
    C --> E[Forward the request and release the load on completion]
    P --> O[Worker metaserver: plugin metrics]
```

| Component | Responsibility |
|------|------|
| Router | Determines the request's topology and role. |
| Inference Worker | Filters candidates, builds the snapshot, calls the plugin, merges Motor's built-in capabilities, and performs result validation, allocation, and release. |
| SessionAffinityRuntime | Motor's built-in affinity state derivation, pin lifecycle, placement/migration decision validation and conditional write-back; depends only on `policy/*` and `affinity/store.py`, not reversely on `runtime/*`. |
| `policy/affinity.py` / `policy/rebalance.py` | Pure algorithm layer: `BuiltinAffinityPolicy` for balanced placement, `BuiltinRebalancePolicy` / `MigrationScore` for built-in migration scoring. |
| `affinity/store.py` | The `SessionAffinityStore` Protocol; the in-process table and shared-memory table both implement the protocol, and the runtime calls protocol methods directly, no longer probing capabilities via `getattr`. |
| `runtime/pin_rebalance.py` | The generic migration admission layer: `RebalanceGuard` only handles the role whitelist, session cooldown, role budget sidecar, and metrics; `create_rebalance_guard_from_config()` assembles from configuration. |
| Built-in endpoint policy registry | Resolves the in-process endpoint selection policy by the per-role configured policy name. |
| PolicyRunner | Manages the customer plugin process, calls, timeout, cooldown, and metrics for the corresponding role. |
| Customer plugin subprocess | Receives the request, candidates, and affinity snapshot, and returns an API v3 partial decision or an API v2 ranking. |
| Rust SHM | Holds the load and membership state, completing atomic allocation through CAS. |
| Worker metaserver | Exposes that Worker's plugin metrics. |

Each Worker creates a Runner and subprocess per role configured with a customer plugin, at most four. Even when multiple roles use the same plugin name, they do not share processes, locks, cooldown state, or plugin objects. Mgmt and Obs do not load customer plugins.

The subprocess uses the same Python environment and system privileges as the Worker. The process isolation is for recovering faulty plugins, not a security sandbox; the current process recovery depends on POSIX.

### Built-In Selection Plugins

The Worker's built-in registry provides the four in-process plugins `round_robin`, `load_balance`, `kv_cache_affinity`, and `dynamic_bucket` by policy name. `prefill_scheduler_type` and `decode_scheduler_type` select the default plugin for the corresponding role, and the original configuration works as-is. Customer plugins install independently via Entry Point and run in the Worker's subprocess. When a customer plugin is unavailable, the Worker calls the corresponding role's built-in plugin.

The built-in plugins implement `BuiltinEndpointPolicy`. The Worker calls `rank()` to get the suggested candidates and the actually executed policy name for sorting, then that policy's `prepare_candidates()` assembles the CAS candidates. The load demand is computed by the role's **configured** built-in policy, so degradation between built-in policies also preserves the original accounting semantics. Candidate filtering, pins, CAS commit, and release are executed by the core. The built-in plugins ship with Motor, with no additional wheel to install.

| Built-in plugin | Candidates and fallback |
|----------|-----------|
| `round_robin` | Selects an instance using the Worker's role round-robin counter and starting offset, then selects an endpoint. |
| `load_balance` | Reuses the existing load scoring and Decode KV usage penalty, falling back to round-robin when candidates are missing. |
| `kv_cache_affinity` | Keeps the Conductor query, hit-rate threshold, and the hit information needed for CAS. Falls back to load balancing when affinity-based selection is impossible. |
| `dynamic_bucket` | Selects a bucket by request length, handing the in-bucket candidates to the core for reselection by real-time load, falling back to load balancing when bucketing is impossible. |

### Customer Plugin Interface

An API v3 plugin inherits `SchedulingPolicy`, declares `api_version = 3`, implements the synchronous `decide(selection)`, returning `SchedulingDecision | None`. API v2's `EndpointSelectionPolicy.rank(selection)` remains compatible, and `LoadBalancingPolicy` remains a compatible alias of `EndpointSelectionPolicy`. The constructor parameter `options` comes only from configuration, with no implicit environment-variable reads.

#### API v3 Inputs and Decisions

| Input or output | Main content |
|------------|----------|
| `SelectionInput.request` | Request ID, role, model, prompt/max output token count, and optional user/session metadata. |
| `SelectionInput.candidates` | Candidate IDs, endpoints and instance loads, addresses, engine types, and available KV cache usage. |
| `SelectionInput.excluded` / `attempt` | Excluded candidate IDs, and the 0-based count of selection attempts for this request. |
| `SelectionInput.affinity` | Motor-provided `AffinityContext`; `None` when session affinity is not enabled. |
| `SchedulingDecision.placement` | Optional `PlacementDecision(instance_id, endpoint_id=None)`, proposing the target instance for a new pin; `None` uses Motor's built-in placement. |
| `SchedulingDecision.migration` | Optional `MigrationDecision(instance_id, migration_cost, migration_benefit)`, proposing a migration target for an existing own pin; `None` uses Motor's built-in scoring. |
| `SchedulingDecision.ranked` | Optional tuple of `RankedCandidate`, overriding endpoint ranking; `None` uses the role's built-in selection policy. |

`AffinityContext` is a read-only snapshot containing `session_id`/`parent_session_id`/`epoch`, `own_pin`/`parent_pin`, the complete `eligible_instance_ids` and the gated `placement_eligible_instance_ids`, `pin_counts`, `instance_active_tokens`, `request_active_tokens`, `route_enabled`, `migration_allowed`, and `hard_pin`. `PinSnapshot` contains `instance_id`, `endpoint_id`, `epoch`. The revision and `placement_seq` are Motor's internal optimistic-commit metadata, not exposed to plugins. `hard_pin=true` means a `SchedulingConstraint` or KV manage hard pin: the own pin is exempt from load-gate filtering and migration is forbidden; new-pin placement still uses only `placement_eligible_instance_ids`.

The three decision fields are independent. Returning `None`, an empty `SchedulingDecision()`, or all fields `None` means using all built-in capabilities; when only one field is returned, the remaining capabilities continue on Motor's built-in path. Therefore a plugin can do endpoint ranking only, propose new-pin placement only, propose migration only, or combine several. The plugin does not return `hit/parent/fresh/stale/epoch/migrate/none`, `drop_own`, or `expected_own`; own/parent hits, epoch/stale invalidation, old-pin deletion, and whether new placement is needed are all derived internally by Motor from the authoritative state.

`PlacementDecision` takes effect only in the new-pin placement phase, and its fields contain only `instance_id` and an optional `endpoint_id`:

- `instance_id` must be a non-negative non-bool integer within `placement_eligible_instance_ids`; `endpoint_id` must be a non-negative non-bool integer or `None`.
- Motor records a per-role pin revision in the internal snapshot and conditionally commits the candidate via `record_if_revision_or_reuse`. If a compatible pin has appeared during concurrency, that pin is reused; without a compatible pin and on revision conflict, no loop retry happens — Motor's built-in placement takes over directly: with `MOTOR_SESSION_AFFINITY_PLACEMENT=balanced`, balanced by the "pin count -> active tokens -> `placement_seq`" triple; otherwise the role's regular selection policy.
- After allocation, `record_after_allocation()` conditionally writes back the actually committed or reused pin, avoiding overwriting a newer binding after a concurrent epoch update or finalize.

`MigrationDecision` takes effect only when Motor derives an own-pin hit and `affinity.migration_allowed=true`:

- `instance_id` must be a non-negative non-bool integer, different from the own pin and within the complete `eligible_instance_ids`; the own pin must still be eligible and the epoch matching.
- `request_active_tokens` must be positive; `migration_cost` must be finite and no less than `request_active_tokens`; `migration_benefit` must be finite and greater than 0.
- Only when `session_affinity_rebalance.enabled=true`, the current role is in `roles`, and the request is not forbidden to migrate by hard pin/manage does Motor set `migration_allowed=true`; after semantic validation, it goes to `RebalanceGuard.admit_migration()`, which atomically checks the session cooldown, role budget, and sidecar. On semantic invalidity, a WARNING is logged and the built-in capability takes over; on `cooldown`/`budget`/`degraded` rejection, the own pin is kept, without trying other migration targets within the same request.

The `RankedCandidate` list must be non-empty, its IDs from this round's candidates, without duplicates and not in `excluded`, and `score` must be finite. Motor uses only the first item, and on a CAS conflict falls back directly to the built-in path for API v3; API v2 refreshes the snapshot and recalls the plugin at most three times.

#### API v2 Compatibility

`EndpointSelectionPolicy.rank()` only overrides endpoint ranking. With an API v2 plugin, Motor's built-in session affinity, fresh placement, and soft pin rebalancing still execute on their original paths. API v3's `placement`/`migration` require `MOTOR_SESSION_AFFINITY=1` and the request carrying a session or parent session identity; without session affinity, `selection.affinity=None` and `migration_allowed=false`, and the plugin can still return `ranked`.

The candidate and affinity data are snapshots, with no writable SHM handles provided; `node_address` is the endpoint IP, not necessarily the physical host. user/session is request metadata, not an authenticated identity. Plugin-private state is not shared across Workers, roles, or process restarts.

The built-in and customer policies share the engine type, dispatch capability, and priority admission filters on the role's candidate pool. The IPC snapshot also excludes broken instances, blocked or invalidated shared-memory slots, and this round's exclusions; the core re-validates candidates before committing.

### Communication Protocol

The Worker and the customer plugin subprocess communicate over stdin/stdout with a JSON Lines protocol (each message a single-line JSON object), a per-message cap of 1 MiB (1048576 bytes), with `NaN`/`Infinity` and other non-standard JSON constants disabled.

To prevent plugin code or third-party library prints from polluting the protocol stream, when the subprocess starts, the protocol pipe handles are reserved first, then the plugin process's Python `sys.stdout` is redirected to `sys.stderr`. An input message exceeding the cap or failing to serialize as valid JSON falls back directly on the parent side (`invalid_input`), without interrupting the plugin process; a response exceeding the cap, malformed, or read as an incomplete line is treated as a plugin fault and the process is reclaimed.

### Configuration and Loading

Plugins are configured under `motor_coordinator_config.scheduler_config` using the `policy_plugin` list. Each item matches an installed plugin by its `mindie_motor.scheduling_policies` Entry Point name and specifies one or more roles. That configuration carries both API v3's placement/migration/ranking overrides and API v2's ranking plugin; there is no longer a separate `session_affinity_policy` configuration.

| Field | Default | Description |
|------|--------|------|
| `role` | Required | Non-empty array; options `prefill`, `decode`, `union`, `encode`. Each role may appear only once. |
| `name` | Required | Non-empty Entry Point name, at most 128 characters, must match exactly. |
| `options` | `{}` | JSON-serializable plugin parameters, no NaN or Infinity allowed; the plugin's algorithm parameters pass in here. |
| `timeout_ms` | `50` | The wait budget for one `decide()`/`rank()` message exchange, range 1-60000 ms. |
| `startup_timeout_ms` | `5000` | The wait budget for the startup handshake, range 1-60000 ms. |
| `cooldown_seconds` | `30` | The recovery cooldown after a plugin fault, at least 1 second. |

The call budget excludes all process creation, encoding/decoding, and reclamation overhead, and is not a hard limit on the request's end-to-end duration. Union and Encode must be explicitly configured and do not inherit the Prefill plugin.

#### Session Affinity and Rebalancing Configuration

All 9 parameters of the soft pin rebalancing live in `motor_coordinator_config.scheduler_config.session_affinity_rebalance`, no longer read from environment variables; the configuration is validated at startup and dispatched to the Inference Workers, and a change requires a restart.

| Field | Default | Validation and description |
|------|--------|------------|
| `enabled` | `false` | Boolean switch; when on, requires `budget > 0`. |
| `roles` | `["prefill", "union"]` | Non-empty, duplicate-free role array; options `prefill`, `decode`, `union`, `encode`. |
| `budget` | `0.0` | The cumulative `migration_cost` cap per role per budget window; must be a finite non-negative number, `0` when off and must be positive when on; `0` is not an infinite budget. |
| `budget_window_s` | `10.0` | The budget window length (seconds), finite and `> 0`. |
| `cooldown_s` | `30.0` | The minimum interval (seconds) between two migrations of the same `(session_id, role)`, finite and `>= 0`; `0` disables the per-session cooldown. |
| `load_weight` | `1.0` | The weight of the instance load difference in the built-in migration scoring, finite and `>= 0`. |
| `min_cost` | `0.0` | The minimum cost floor of the built-in migration scoring, finite and `>= 0`. |
| `skew_ratio` | `0.3` | The hysteresis ratio relative to the pinned instance's load in the built-in scoring, finite and `>= 0`. |
| `state_dir` | `/dev/shm` | The absolute directory path of the cross-Worker budget/cooldown sidecar; non-empty, no leading/trailing whitespace or NUL; the directory must exist and be writable, otherwise the sidecar is unavailable and it fails closed as `degraded`. |

Unknown fields, invalid types, `NaN`/`Infinity`, empty role lists, duplicate roles, and out-of-range values all error at configuration validation. Example:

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

`load_weight`, `min_cost`, and `skew_ratio` are used only by `BuiltinRebalancePolicy` in `policy/rebalance.py`; `runtime/pin_rebalance.py` via `create_rebalance_guard_from_config()` extracts only `enabled`, the role whitelist, cooldown, budget window/cap, and `state_dir`/`shm_key` to build the admission layer and sidecar, not keeping the scoring parameters; the sidecar file name still keys on `MOTOR_SESSION_AFFINITY_SHM_KEY`. Plugins receive their algorithm parameters through `policy_plugin[].options` themselves and give cost/benefit in `MigrationDecision`.

The built-in migration computes for the currently pinned instance `A` and each legal non-pinned target `B`:

```text
effective_cost = max(request_active_tokens, min_cost)
benefit(B)     = load_weight * (load(A) - load(B) - skew_ratio * load(A)) - effective_cost
```

Only when `MigrationScore.valid && benefit > 0` is a migration attempted; tied targets rotate by the internal `placement_seq`, with missing loads counted as `0` and negative loads clamped to `0`. `MigrationScore` is the pure scoring result of `policy/rebalance.py`, not carrying budget, cooldown, or sidecar.

Session affinity itself continues to be controlled by the following environment variables (not a substitute for the rebalancing configuration):

| Environment variable | Description |
|----------|------|
| `MOTOR_SESSION_AFFINITY` | The session affinity master switch; set to `1` to enable affinity, built-in rebalancing, and the plugin `AffinityContext`. |
| `MOTOR_SESSION_AFFINITY_SHARED` | Set to `1` to use the `/dev/shm` shared affinity table; falls back to the in-process table when unavailable. |
| `MOTOR_SESSION_AFFINITY_PLACEMENT` | Motor's built-in new-pin placement mode: `policy` (default) or `balanced`; does not affect the plugin's legal `PlacementDecision`. |
| `MOTOR_SESSION_AFFINITY_ROUTE` | Set to `0`/`false` to only record pins, not route by pin. |
| `MOTOR_SESSION_AFFINITY_SHM_KEY` | The shared affinity table key, also the rebalancing sidecar file name key. |
| `MOTOR_SESSION_AFFINITY_MAX` | The affinity table capacity cap, default `65536`. |

When `policy_plugin` is not configured or is `[]`, no customer plugin is loaded and no customer plugin subprocess is created; Motor's built-in session affinity, `BuiltinAffinityPolicy` placement, `BuiltinRebalancePolicy` scoring, and `RebalanceGuard` admission all run. `null`, unknown fields, duplicate roles, or an invalid budget cause configuration validation errors. Plugins support only installed wheel Entry Points, not source-path loading. After changing a plugin package or configuration, the relevant Workers must be restarted.

## Key Flows

### 1. Plugin Loading

1. The user installs the plugin wheel into the Python environment used by the Inference Workers and configures the plugin name and roles.
2. On Worker startup, a Runner is created per role and the plugin subprocesses start concurrently.
3. The subprocess finds the unique Entry Point by name, validates it as an `EndpointSelectionPolicy` (API v2, synchronous `rank()`) or `SchedulingPolicy` (API v3, synchronous `decide()`), and constructs the plugin with the `options` from the configuration.
4. The subprocess returns `ready` and `api_version`; roles that fail to load use the built-in policy and attempt recovery after cooldown.

### 2. Request Decision and Allocation

1. The Router determines the request role; the Worker filters candidates not matching the role, engine capability, priority gate, or circuit-breaking.
2. When the role has an available API v3 plugin, the Worker builds one candidate and `AffinityContext` snapshot and calls `decide()` once on the affinity/plugin scheduling path; the call happens even when an own pin already exists, so the plugin can propose a `migration`. An API v2 plugin calls `rank()` only when no valid pin is hit and the endpoint selection path is entered. Explicit fixed-target allocation or internal retries with the plugin disabled do not call the plugin.
3. The Worker receives whichever of `placement`, `migration`, and `ranked` are actually returned. Missing fields, `None`, or all fields `None` mean the corresponding capability uses Motor's built-in path.
4. Motor internally derives `hit/parent/fresh/stale/epoch/none` and cleanup actions from the own/parent pin, epoch, eligible set, and routing switch; then validates `placement`'s gated eligible and revision, `migration`'s state/cost/benefit, and hands the validated migration to `RebalanceGuard` admission. The first `ranked` item must match the candidate generation again; CAS uses the load in the decision snapshot as the expected value.
5. After a successful allocation the request is forwarded, and the pin is conditionally written back per the actual instance/endpoint; on request completion, the core releases the resources per the committed load.

```mermaid
flowchart TD
    A[Determine role and filter candidates] --> B{Role has an available API v3 plugin?}
    B -->|Yes| C[Build candidates and AffinityContext, call decide]
    B -->|No| D[Motor built-in affinity / placement / rebalancing / selection]
    C --> E{Returned fields}
    E -->|placement / migration / ranked| F[Motor derives state and validates decisions]
    E -->|Missing fields or None| D
    F --> G{Candidate generation and CAS succeed?}
    G -->|Yes| H[Forward request]
    G -->|ranked conflict| D
    G -->|placement revision conflict| D
    G -->|Plugin fault / busy / timeout| D
    D --> H
    H --> I[Conditional write-back per actual pin]
    I --> J[Release load after request completion]
```

CAS uses the load snapshot from the plugin decision, avoiding an old ranking being mistakenly committed due to load changes while waiting for the plugin. API v3's `ranked` falls back directly to the built-in path on a CAS conflict, without recalling the plugin; API v2 recalls at most twice more after refreshing the snapshot (three including the first), falling back to the built-in policy after a membership generation change or reaching the cap. Other CAS errors follow the core scheduling failure path.

API v3's `PlacementDecision` commits conditionally via the per-role pin revision; during concurrency, a reusable pin returns the reuse result, otherwise on revision conflict the current request switches directly to Motor's built-in placement: with `MOTOR_SESSION_AFFINITY_PLACEMENT=balanced`, the triple balance from `policy/affinity.py`; otherwise the role's regular endpoint policy, with no loop retry. The load delta is always computed and committed by Motor; the built-in endpoint policies keep their own computation rules.

The request load is uniformly computed by `scheduler_client` calling `calculate_request_workload()` from `domain/request_workload.py`; entering the session affinity/API v3 path uses the same workload for `request_active_tokens`, allocation accounting, and migration cost. On that external affinity/API v3 workload computation path, when Render is off the scheduler layer injects a lazy local tokenizer factory into that function; when Render is on, the request-entry cached `token_ids` is used, without triggering the local tokenizer loading, falling back to a non-zero heuristic when missing. `domain/request_workload.py` only declares the `RequestTokenizer` Protocol and receives via factory injection, no longer reverse-importing `policy/kv_cache_affinity.py::TokenizerManager`.

### 3. Fault Fallback and Recovery

| Scenario | Handling |
|------|----------|
| Role has no plugin configured | Directly uses Motor's built-in session affinity, rebalancing, and endpoint policies. |
| Load failure, protocol/structure invalid, call exception, or timeout | Reclaims the plugin process, logs the fault and enters cooldown; the current request uses the built-in policy. |
| Plugin returns `None`, all fields `None`, or some fields missing | Missing capabilities use the built-in policy; returning `None` keeps the process, without cooldown. |
| `placement`/`migration` violates Motor state semantics | Logs a WARNING, counted as `invalid_output` fallback; only that capability switches to the built-in decision, without reclaiming the process for semantic rejection. |
| Plugin `migration` without `migration_allowed`, or rejected by cooldown, budget, or sidecar admission | Keeps the own pin; that request will not try other migration targets. |
| API v3 `ranked` hits a membership generation change | Only that `ranked` is abandoned; the other `placement`/`migration` still take effect; the plugin is not recalled. |
| API v3 `ranked` hits a CAS conflict | The current request falls back to the built-in path, without recalling the plugin. |
| API v2 ranking conflict or membership change | Refreshes the snapshot and recalls at most twice more (three including the first); falls back to the built-in policy after the cap. |
| `PlacementDecision` per-role pin revision conflict | The current request switches directly to the internal placement: the balanced mode uses the triple balance, otherwise the role's regular selection; no loop retry. |
| The current role's plugin busy or in cooldown | This request falls back immediately, without waiting for the plugin; other roles unaffected. Each Worker has only one in-flight call per role. |
| Cooldown expiry | A later request triggers the background recovery, reloading that role's plugin. |
| Request cancelled | The cancellation keeps propagating. The in-flight protocol exchange still holds the execution slot, and the result is discarded after reading. An exchange timeout is treated as a fault. |
| Worker shutdown | Reclaims in-flight plugin processes and recovery tasks; when shutdown interrupts an in-flight call, it is recorded as an `unavailable` fallback, not counted as a plugin error or timeout; load interruptions caused by shutdown do not count as load failures. |
| No available backend even for the built-in policy | Follows the original scheduling failure path. |

Prefill, Union, and Encode use `prefill_scheduler_type` as the default and fallback policy; Decode uses `decode_scheduler_type`. Deleting the plugin configuration and restarting the Workers restores the built-in path.

When an API v3 plugin successfully returns `ranked`, it takes over that role's endpoint ranking for that request, and the built-in KV affinity and dynamic bucketing execute only on fallback; the customer plugin `ranked` path issues no built-in Conductor affinity query, and the `scheduled` log's `matched` and `hit_rate` are `None`. When only `placement`/`migration` are returned, the subsequent endpoint ranking still follows the role's built-in policy. Soft pin rebalancing does not depend on the plugin: when no plugin is configured, the plugin returns no legal `migration`, or the `migration` semantic validation is rejected, Motor can still score with `BuiltinRebalancePolicy` per `scheduler_config.session_affinity_rebalance`.

### 4. Logs and Metrics

The Worker logs `Scheduling plugin loaded ... api_version=3`, faults, fallbacks, and decision results. When an API v3 `ranked` successfully selects, the policy name in the `scheduled` log is `plugin:<name>`; the internally derived affinity results and `placement`/`migration` decisions are logged in the `session affinity ...` lines, with the placement line carrying `placement=candidate|balanced affinity_policy=<name>`, and an admitted migration recording `session affinity rebalance admitted ...`. For API v2 customer plugin requests, `plugin_attempt` is the ranking rounds before a successful allocation, starting from 1. `proposed` keeps the first selection, for comparing whether the final selection changed; `fast_path` remains the boolean for whether the built-in real-time load rescan is skipped.

The Worker metaserver's `GET /metrics` exposes metrics by `{policy,role}`:

| Metric | Meaning |
|------|------|
| `motor_policy_loads_total` / `motor_policy_load_errors_total` | Load success / failure counts. |
| `motor_policy_calls_total` | Plugin `decide()`/`rank()` call counts; API v2 includes CAS reselection, API v3 at most one per allocation attempt. |
| `motor_policy_errors_total` / `motor_policy_timeouts_total` | Call error / timeout counts. |
| `motor_policy_fallbacks_total` | Plugin-path fallback counts, not equal to request failure counts. |
| `motor_policy_fallbacks_by_reason_total` | Fallbacks broken down by the `reason` label: predefined reasons (e.g. `busy`, `unavailable`, `cooldown`, `declined`, `invalid_output`, `timeout`, `plugin_error`, `membership_changed`, `cas_retry_limit`) are exported normally; unknown reasons are also exported, with an `Unknown scheduling plugin fallback reason` WARNING logged. |
| `motor_policy_selection_seconds_sum/count` | The cumulative duration and count of plugin calls. |

The Worker metaserver also exposes Motor's own `motor_session_affinity_rebalance_total`, `motor_session_affinity_rebalance_target_total`, and `motor_session_affinity_rebalance_cost` metrics, for observing the admission results, targets, and estimated cost of built-in or plugin migrations; the old `motor_affinity_policy_*` metrics have been removed.

Metrics belong to each Worker and are not automatically aggregated by Obs. The default scrape port is `worker_metaserver_base_port + worker_index`; setting the base port to `0` disables that scrape port. API v2 call counts may include reselection and cannot be used directly as request counts.

## Scenarios

### Example Plugin

The API v3 example in the [quick integration guide](../../zh/user_guide/features/inference_scheduling/scheduler_policy_plugin.md) registers `mycompany.least_load`, whose `decide()` returns only `SchedulingDecision.ranked`, sorting candidates ascending by:

```text
endpoint load + instance_weight x instance load
```

Ties are broken by instance ID then endpoint ID; the unreturned `placement` and `migration` continue using Motor's built-in capabilities. An external plugin adapted to this contract can also return a `PlacementDecision`, and evaluate a `MigrationDecision` when `affinity.migration_allowed=true`; session hits, invalidation, and cleanup state are still derived by Motor. The existing Boost plugin repository needs to be adapted to this contract separately, and is not a dependency of Motor's built-in capabilities.

### Configuration Example

After installing the plugin into all relevant Workers' Python environments, add to the existing `user_config.json`'s `motor_coordinator_config.scheduler_config`:

```json
{
  "policy_plugin": [
    {
      "role": ["prefill", "decode"],
      "name": "mycompany.least_load",
      "options": {"instance_weight": 0.05},
      "timeout_ms": 50
    }
  ]
}
```

This configuration lets Prefill and Decode share the configuration, but both run independent plugin processes. For different parameters, split into two items; colocation scenarios need `union` added explicitly. After configuring and restarting, check the Worker's `Scheduling plugin loaded ... api_version=3` log, then send requests and inspect the `session affinity`/`scheduled` logs and plugin metrics.

For the complete steps from writing, packaging, to deployment verification, see [custom scheduler policy plugin quick integration](../../zh/user_guide/features/inference_scheduling/scheduler_policy_plugin.md).

### Legacy Single-Object Configuration Migration

The old draft used a single object with a `roles` field, which needs changing to a list with a `role` array:

```json
{
  "policy_plugin": [
    {"role": ["prefill", "union"], "name": "mycompany.least_load", "options": {"instance_weight": 0.05}}
  ]
}
```

To disable a role, remove it from the `role` array; when the array is empty, delete the whole item. The old single-object format raises a migration error and is not auto-converted.

### Common Usage Scenarios

| Scenario | Configuration or action | Expected |
|------|------------|------|
| No plugin | Omit `policy_plugin` or set `[]`. | No plugin process created; Motor's built-in session affinity, soft pin rebalancing, and endpoint policies all run. |
| Override endpoint ranking only | API v3 returns only `SchedulingDecision(ranked=...)`, or use API v2 `rank()`. | Ranking taken over by the plugin; affinity, placement, and rebalancing still on Motor's built-in path. |
| Override placement and migration only | API v3 returns only `placement`/`migration`, `ranked=None`. | New-pin targets and migration candidates use the plugin decisions; affinity state still derived by Motor, endpoint ranking by the role's built-in policy. |
| External plugin overriding placement and migration | Install a plugin implementing this contract, and enable and budget `session_affinity_rebalance`. | The plugin gives `placement`/`migration`; Motor derives the affinity state, validates semantics, and executes budget, cooldown, and conditional write-back. |
| P/D sharing an algorithm | Set `role: ["prefill", "decode"]` in one item. | Both roles use the same configuration, running independently. |
| P/D with different parameters | Add separate items for P and D with their own `name` or `options`. | Each role calls its corresponding plugin and parameters. |
| A role's plugin fails | Check that role's logs and `fallbacks` metrics. | The faulty role falls back; other roles continue independently. |
| Disabling a plugin | Delete the corresponding role configuration and restart the Workers. | That role restores the built-in policy. |

## Related Code and Verification

| Path | Role |
|------|------|
| `motor/config/coordinator.py` | Plugin configuration, role validation, and the 9 `session_affinity_rebalance` parameters. |
| `motor/coordinator/scheduler/policy/api.py` | The API v2/v3 plugin interfaces, `AffinityContext`, `SchedulingDecision`, and other data structures. |
| `motor/coordinator/scheduler/policy/affinity.py` | The pure balanced placement algorithm (`BuiltinAffinityPolicy`). |
| `motor/coordinator/scheduler/policy/rebalance.py` | The pure built-in migration scoring (`BuiltinRebalancePolicy` / `MigrationScore`). |
| `motor/coordinator/scheduler/affinity/store.py` | The `SessionAffinityStore` Protocol, `SessionPin`, and common pin reuse verdicts; the in-process/shared table unified implementation. |
| `motor/coordinator/scheduler/affinity/runtime.py` | Motor's internal affinity state derivation, `placement`/`migration` semantic validation, revision conditional commit and write-back. |
| `motor/coordinator/scheduler/runtime/pin_rebalance.py` | The `RebalanceGuard` generic admission (role/cooldown/budget sidecar/metrics) and `create_rebalance_guard_from_config()`. |
| `motor/coordinator/scheduler/runtime/pin_rebalance_state.py` | The cross-Worker budget and cooldown sidecar state. |
| `motor/coordinator/scheduler/runtime/builtin_endpoint_policy.py` | The Worker's built-in selection plugins and registry. |
| `motor/coordinator/scheduler/policy/plugin_runner.py`, `plugin_worker.py` | Plugin process management, loading, calling, and result validation. |
| `motor/coordinator/scheduler/runtime/scheduler_client.py` | Role routing, API v3 one-shot decision, candidate snapshot and context assembly, CAS allocation and fallback. |
| `motor/coordinator/domain/request_workload.py` | The policy-agnostic request load estimation; tokenizer injected via factory, not reverse-importing the policy layer. |
| `tests/coordinator/scheduler/test_policy_plugin.py` | API v2 compatibility, configuration validation, fault isolation, allocation, and metrics tests. |
| `tests/coordinator/scheduler/test_policy_plugin_v3.py` | API v3 Entry Point, public context, `placement`/`migration`/`ranked` partial override and Motor built-in path tests. |
| `tests/coordinator/scheduler/affinity/test_runtime.py` | State derivation, placement/migration validation, revision write-back, and fallback tests. |
| `tests/coordinator/scheduler/runtime/test_pin_rebalance.py` | The 9 configuration validations, pure scoring, admission, and sidecar tests. |
| `tests/coordinator/scheduler/runtime/test_session_affinity.py`, `test_session_affinity_shared.py` | The in-process/shared table behavior under the `SessionAffinityStore` protocol, balanced placement, and per-role revision. |
| `tests/coordinator/scheduler/test_scheduler_connection_manager.py` | `policy_plugin` and `session_affinity_rebalance` configuration passthrough to Workers. |
| `tests/coordinator/domain/test_request_workload.py` | Policy-agnostic workload computation, tokenizer injection, and the Render-on fallback. |

Run the dedicated tests and the scheduling/configuration regressions:

```bash
bash tests/run_tests.sh --serial tests/coordinator/scheduler/test_policy_plugin.py
bash tests/run_tests.sh --serial tests/coordinator/scheduler/test_policy_plugin_v3.py
bash tests/run_tests.sh --serial tests/coordinator/scheduler/affinity/test_runtime.py
bash tests/run_tests.sh --serial tests/coordinator/scheduler/runtime/test_pin_rebalance.py
bash tests/run_tests.sh --serial tests/coordinator/domain/test_request_workload.py
bash tests/run_tests.sh --serial tests/coordinator/scheduler/ tests/config/
```

The above unit and integration cases verify the plugin contract, state derivation, configuration validation, fault isolation, allocation/release, and metric counting; this round's results will be updated after actual execution. The native cases need a loadable Rust SHM library, and the `/dev/shm` cases need Linux.

Compatibility acceptance should cover: without plugins configured, Motor's built-in affinity, balanced placement, built-in scoring, and admission all run; API v2 `rank()` keeps the original contract; after the legacy rebalancing environment variables migrate to `session_affinity_rebalance`, the default-off semantics are unchanged; P/D independent configuration, role fault isolation, explicit Union, metrics, and process reclamation. The current post-split end-to-end and cluster results need to be added after this round's actual run and cannot be replaced by historical baseline records.

Related designs: [Coordinator scheduling hot path Rust refactor](coordinator_scheduler_rust.md), [KV Conductor](kv_conductor.md), [circuit breaker design](circuit_breaker_design.md). Requirement: [Issue #844](https://gitcode.com/Ascend/MindIE-Motor/issues/844).
