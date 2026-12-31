# FaultManager Fault Management Design Document

## Overview

FaultManager is the core component responsible for fault tolerance management in the MindIE Motor Controller. It listens to instance lifecycle events through the observer pattern, uniformly manages hardware faults (reported via ConfigMap) and software faults (engine anomalies), coordinates ResourceMonitor for fault detection, and works with InstanceManager for instance isolation and recovery.

> **Capability boundary:** Engine Server has been deleted. The NodeManager directly polls the native engine's
> `/fault_tolerance/status` HTTP interface; that interface must be explicitly provided by the target engine version.

## Architecture Overview

### Module Split

FaultManager splits its functionality into three modules via the Mixin pattern, reducing single-file complexity:

```text
motor/controller/fault_tolerance/
+-- fault_manager.py                       FaultManager main class
+-- fault_types.py                         Enums + Pydantic data models
+-- mixin/
|   +-- __init__.py
|   +-- resource_manager.py                _ResourceManagerMixin
|   +-- persistence.py                     _PersistenceMixin
+-- strategy/                              Strategy implementations
```

```python
class FaultManager(_PersistenceMixin, _ResourceManagerMixin, ThreadSafeSingleton, Observer):
```

| Mixin | Responsibility | Main methods |
|-------|------|---------|
| `_ResourceManagerMixin` | Node sync, ownership swap, resource monitoring | `_sync_instance_nodes`, `_add_new_instance_with_nodes`, `_swap_node_ownership`, `_create_resource_monitor_for_node`, `_handle_fault_info_update`, `_handle_node_status_update` |
| `_PersistenceMixin` | ETCD persistence and restore | `persist_data`, `restore_data`, `_get_next_version` |
| FaultManager itself | Lifecycle, configuration, fault evaluation, strategy processing | `start`, `stop`, `_refresh_instance_fault_level`, `_process_instance_strategy`, `report_software_fault` |

All Mixins declare no `__init__` of their own; member attributes are uniformly initialized by `FaultManager.__init__`, and Mixin methods access them directly through `self`.

### Functional Architecture

```text
Controller side:
  FaultManager (core)
  +-- Hardware faults: ResourceMonitor -> ConfigMap -> _handle_fault_info_update()
  +-- Software faults: NodeManager/EngineFtManager -> HTTP API -> report_software_fault()
  +-- Fault evaluation: _refresh_instance_fault_level() -> combines hardware + software fault levels
  +-- Strategy center: _ft_strategy_center() -> generates/manages recovery strategies by fault_level
  +-- Node swap: _swap_node_ownership() -> cross-job inter-instance node ownership swap
  +-- Data persistence: ETCD Client

Cross-component common baseline:
  +-- NodeManager: process state, native /health, Pod-level recovery
  +-- Coordinator: request anomalies, circuit breaking, instance isolation and recovery probing

NodeManager side:
  EngineFtManager (held by Daemon)
  +-- HTTP polling -> GET {endpoint.business_port}/fault_tolerance/status (vLLM FT API)
  +-- State dedup -> only reports dead/unhealthy changes
  +-- Consecutive max_poll_failures poll failures -> reports as dead
  +-- Paused/resumed by Daemon during engine relaunch (polling state cleared after relaunch for a startup grace)
  +-- HTTP POST -> Controller /controller/report_software_fault
```

### Fault Capability Layering

| Layer | Source | Target-state requirement |
|---|---|---|
| Common baseline | Native process state, `/health`, request transport/5xx/protocol anomalies, Coordinator circuit breaking, ConfigMap, Node Watch | Must be preserved for all native engine deployments |
| Engine extension | vLLM `/fault_tolerance/status` | When EngineFtManager is enabled, the target engine must provide this HTTP interface |

## Native Engine Fault Reporting Chain (End-to-End)

```text
vLLM EngineCore anomaly -> engine state becomes unhealthy/dead
  -> (HTTP) EngineFtManager polls GET /fault_tolerance/status (per poll_interval_sec)
    -> parses engines[] states -> after dedup (only state changes reported)
      -> _send_fault_to_controller() injects pod_ip
        -> ControllerApiClient.report_software_fault()
          -> POST /controller/report_software_fault
            -> FaultManager.report_software_fault(pod_ip)
              -> NodeMetadata.software_fault_infos += fault
              -> _refresh_instance_fault_level()
                -> combines hardware + software -> updates InstanceMetadata.fault_level
                  -> strategy center -> generates/escalates recovery strategies
```

## Data Structures

### FaultInfo (Unified Fault Model)

```python
class FaultInfo(BaseModel):
    # Common fields
    fault_category: FaultCategory  # HARDWARE / SOFTWARE
    fault_level: FaultLevel        # L1 ~ L6 (HEALTHY=0 means no fault)
    fault_code: int                # Hardware fault code or SpecialFaultCode

    # Hardware-specific
    fault_type: HardwareFaultType | None   # CARD_UNHEALTHY / CARD_NETWORK_UNHEALTHY / NODE_UNHEALTHY
    npu_name: str
    origin_fault_level: OriginFaultLevel | None

    # Software-specific (auto-filled by the from_exception factory method)
    exception_type: str | None
    exception_message: str | None
    engine_id: int | None          # -> instance_id
    engine_status: int | None      # EngineStatusType: 0=HEALTHY, 1=DEAD, 2=UNHEALTHY
    timestamp: str | None
    additional_info: dict | None
```

#### OriginFaultLevel -> FaultLevel Static Mapping

`OriginFaultLevel` is the fault handling policy string from the MindCluster upstream ConfigMap, mapped to MindIE Motor's internal `FaultLevel` via `map_fault_level()`:

| OriginFaultLevel | FaultLevel | Semantics |
|---|---|---|
| `NotHandleFault` | **L1** | Not handled |
| `SubHealthFault` | **L1** | Sub-health notification (new) |
| `RestartRequest` | **L2** | Restart request / self-healable |
| `RestartBusiness` | **L3** | Business-level restart |
| `FreeRestartNPU` | **L4** | Restart NPU when idle |
| `RestartNPU` | **L5** | Restart NPU immediately -> triggers instance isolation |
| `SeparateNPU` | **L6** | Isolate NPU (fatal) -> triggers instance isolation |
| `SeparateDPU` | **L6** | Isolate DPU, same as `SeparateNPU` -> triggers instance isolation |
| `PreSeparateNPU` | **L6** (static) | Pre-isolate NPU, **dynamically downgraded at runtime** (see below) |

#### PreSeparateNPU Dynamic Level Adjustment

`PreSeparateNPU` in MindCluster means the NPU enters a pre-warning state (node state `PreSeparate`, distinct from `UnHealthy`): no new tasks are scheduled on that NPU, but existing tasks can keep running. MindIE Motor therefore uses **runtime dynamic judgment** rather than static mapping:

```text
PreSeparateNPU fault perception
  +-- Node has INITIAL/ACTIVE instances
  |     -> downgrade to L2 (business running, no isolation, self-healable)
  |     -> participates normally in the instance fault level computation
  +-- Node has no active instances
        -> stays L6 (no business impact, safe to isolate the NPU)
        -> but that fault is excluded from instance-level fault computation
        -> does not trigger separate_instance(), does not trigger ScaleP2D
```

The dynamic judgment happens at two places:

- **On ConfigMap update** (`_handle_fault_info_update`): judged on first receiving the fault
- **On fault level refresh** (`_refresh_instance_fault_level`): re-evaluated, covering the scenario "the instance left the node without a ConfigMap change"

Software fault level mapping: `DEAD(1) -> L2 (ENGINE_DEAD)`, `UNHEALTHY(2) -> L2 (ENGINE_UNHEALTHY)`. Software faults update the instance fault_level, and the unified recovery planner selects fast recovery, scale-down, relaunch, or reconfiguration per the DP state and feature switches.

### NodeMetadata

```python
class NodeMetadata(BaseModel):
    node_name: str                                          # Kubernetes node name (stable identity)
    instance_ids: set[int]                                  # Set of instance IDs running on this node
    instance_pod_ips: dict[int, str]                        # instance_id -> pod_ip
    instance_job_names: dict[int, str]                      # instance_id -> job_name
    node_status: NodeStatus                                 # READY / NOT_READY
    hardware_fault_infos: dict[int, FaultInfo]              # Hardware faults, key=fault_code
    software_fault_infos: dict[int, FaultInfo]              # Software faults, key=fault_code
```

A physical node may host multiple instances (e.g. in a 2P1D deployment, Prefill and Decode share nodes), so `instance_ids`, `instance_pod_ips`, and `instance_job_names` are all set/dict structures.

`instance_job_names` is set at node creation and synchronously updated on swap. Directly reading `node.instance_job_names[instance_id]` replaces frequent `InstanceManager.get_instance()` queries.

Hardware faults refresh by fault_code key; software faults write by fault_code, unaffected by hardware refreshes. `_refresh_instance_fault_level` evaluates both types together.

### InstanceMetadata

```python
class InstanceMetadata(BaseModel):
    instance_id: int
    fault_level: FaultLevel           # Current highest fault level (evaluation result)
    fault_code: int                   # The fault code triggering this level
    strategy_fault_level: FaultLevel  # The fault level corresponding to the currently running strategy
    strategy: Any                     # Strategy instance (not serializable)
    lock: threading.Lock              # Mutex (not serializable)
```

`strategy_fault_level` records the fault level when the current strategy started, for completion logging and state cleanup.
No preemption during a strategy run; new fault evidence waits for re-planning after completion; on success, software faults are cleared and re-evaluated.

## Node Ownership Swap

### job_name Semantics

`job_name` is the **unique identifier of each instance**, not a role classification (like "prefill" / "decode"). It stays unchanged only when the same instance restarts:

```text
P1: job_name="prefill-1"    D1: job_name="decode-1"
P2: job_name="prefill-2"    D2: job_name="decode-2"
```

`instance_id` updates on every restart. `job_name` unchanged + `instance_id` changed is the key to distinguishing "the same instance restarting" from "the node migrating between instances."

### Background

The physical node (`node_name`) is the stable identity, and `NodeMetadata` records the node's fault history. When strategies like `scale_p2d` migrate nodes between instances, the fault records must follow the physical node — otherwise the swapped-away faulty node would keep triggering the original instance's strategy.

### Key Design

- **Nodes are not deleted with the instance**: on `INSTANCE_REMOVED`, only `InstanceMetadata` is removed; `NodeMetadata` stays in `self.nodes`, waiting for the new instance to claim
- **NodeMetadata.job_name direct query**: no longer depends on InstanceManager; O(1) field access determines node ownership
- **Equal exchange**: however many foreign-source nodes are received, the same number of our nodes are returned to the other instance, keeping both sides' node counts corresponding
- **Unique job_name naturally isolates**: the orphan search is restricted to `meta.job_name == new_job_name`; since each instance's job_name is unique, D1's orphan search cannot grab D2's nodes

### Swap Flow

After classification in `_add_new_instance_with_nodes`, `_swap_node_ownership` is called:

1. [Caller] Iterate self.nodes, collecting foreign-source nodes and orphan nodes separately.
2. [Caller] foreign_nodes: node.job_name != new_job_name (nodes swapped in).
3. [Caller] orphaned_nodes: node.job_name == new_job_name and not in the new instance (nodes swapped out).
4. [_swap_node_ownership] Equal pairing: foreign.instance_id/job_name <-> orphaned.instance_id/job_name.
5. [_swap_node_ownership] Remaining foreign sources: one-way takeover (scale-out scenario).
6. [_swap_node_ownership] Remaining orphans: keep original values, waiting for the other instance to claim.

### Scenario Example

Cluster: 5 Prefill instances (1 node each) + 2 Decode instances (4 nodes each), 13 physical nodes total.

```text
P1(id=1, job="prefill-1"): p_1
P2(id=2, job="prefill-2"): p_2
P3(id=3, job="prefill-3"): p_3
P4(id=4, job="prefill-4"): p_4
P5(id=5, job="prefill-5"): p_5

D1(id=6, job="decode-1"): d1_1, d1_2, d1_3(L6 fault), d1_4(L6 fault)
D2(id=7, job="decode-2"): d2_1, d2_2, d2_3(L6 fault), d2_4
```

**Step 1 — Fault trigger**: D1 has 2 faulty nodes, D2 has 1, both triggering L6 -> `scale_p2d`.

- D1 needs to release 2 Prefill instances -> P1, P2 selected
- D2 needs to release 1 Prefill instance -> P3 selected

**Step 2 — Physical allocation after the strategy swap**:

```text
D1'(id=8,  job="decode-1"):  d1_1, d1_2, p_1, p_2    (2 original healthy nodes + 2 P nodes)
D2'(id=9,  job="decode-2"):  d2_1, d2_2, d2_4, p_3    (3 original healthy nodes + 1 P node)
P1'(id=10, job="prefill-1"): d1_3(L6)                  (faulty node swapped in)
P2'(id=11, job="prefill-2"): d1_4(L6)                  (faulty node swapped in)
P3'(id=12, job="prefill-3"): d2_3(L6)                  (faulty node swapped in)
P4'(id=13, job="prefill-4"): p_4                       (not involved in the swap)
P5'(id=14, job="prefill-5"): p_5                       (not involved in the swap)
```

Old instances 1-7 deleted -> `INSTANCE_REMOVED`. `self.nodes` keeps all 13 nodes (instance_id still pointing to old instances), `self.instances` cleared.

**Step 3 — INITIAL processing of D1'(id=8, job="decode-1")**:

Iterate nodes `{d1_1, d1_2, p_1, p_2}`:

```text
d1_1: node.job_name = "decode-1" -> same job OK
d1_2: node.job_name = "decode-1" -> same job OK
p_1:  node.job_name = "prefill-1" -> foreign source X
p_2:  node.job_name = "prefill-2" -> foreign source X
```

`foreign_nodes = {p_1(inst=1), p_2(inst=2)}`

Orphan search — iterate `self.nodes` for those NOT in {d1_1, d1_2, p_1, p_2} and with `meta.job_name == "decode-1"`:

```text
d1_3: job_name = "decode-1" -> orphan OK
d1_4: job_name = "decode-1" -> orphan OK
d2_1: job_name = "decode-2" -> skip (job mismatch)
d2_2: job_name = "decode-2" -> skip
d2_3: job_name = "decode-2" -> skip
d2_4: job_name = "decode-2" -> skip
p_4:  job_name = "prefill-4" -> skip
p_5:  job_name = "prefill-5" -> skip
```

`orphaned = [d1_3, d1_4]` — **exact match, no accidental grab of D2's nodes**.

Swap: `d1_3(inst=6) <-> p_1(inst=1)`, `d1_4(inst=6) <-> p_2(inst=2)`

```text
Result:
  d1_1: inst=8  d1_2: inst=8  p_1: inst=8  p_2: inst=8   <- belongs to D1'
  d1_3: inst=1  d1_4: inst=2                                <- waiting for P1', P2' to claim
```

**Step 4 — INITIAL processing of D2'(id=9, job="decode-2")**:

Iterate `{d2_1, d2_2, d2_4, p_3}`:

```text
d2_1, d2_2, d2_4: node.job_name = "decode-2" -> same job OK
p_3: node.job_name = "prefill-3" -> foreign source X
```

`foreign_nodes = {p_3(inst=3)}`

Orphan search — `meta.job_name == "decode-2"`, NOT in {d2_1, d2_2, d2_4, p_3}:

```text
d1_1, d1_2, p_1, p_2: already updated job_name="decode-1" -> skip
d1_3: job_name = "prefill-1" -> skip
d1_4: job_name = "prefill-2" -> skip
d2_3: job_name = "decode-2" -> orphan OK
p_4, p_5: prefill -> skip
```

`orphaned = [d2_3]` — **only one, exact match**.

Swap: `d2_3(inst=7) <-> p_3(inst=3)`

**Step 5 — INITIAL processing of P1'(id=10, job="prefill-1")**:

Iterate `{d1_3}`:

```text
d1_3: current job_name = "prefill-1" (already updated by D1's swap) -> same job OK
```

No foreign sources; directly update `instance_id = 10`. P2' and P3' likewise.

**Final state**:

```text
self.nodes:
  d1_1, d1_2, p_1, p_2: inst=8  (D1')
  d2_1, d2_2, d2_4, p_3: inst=9  (D2')
  d1_3(L6): inst=10               (P1')
  d1_4(L6): inst=11               (P2')
  d2_3(L6): inst=12               (P3')
  p_4: inst=13                    (P4')
  p_5: inst=14                    (P5')
```

- D1's L6 faults follow `d1_3`, `d1_4` -> P1', P2', no longer triggering D1's strategy
- D2's L6 fault follows `d2_3` -> P3', no longer triggering D2's strategy
- The whole process is **independent of INSTANCE_INITIAL arrival order**: the unique `job_name` naturally guarantees each instance's orphan search only hits its own nodes

### Edge Case: One Side Delayed Over 20 Minutes

If `d1_3`'s hardware fault takes over 20 minutes to recover, old P1(id=1) is removed from InstanceManager. At that point, when P1' is created:

```text
d1_3: job_name="" (old node has no job_name) -> skip foreign-source detection (node_job empty)
-> _ensure_node_metadata directly updates instance_id to 10, job_name="prefill-1"
```

The node is directly claimed without going through the swap. **The fault history follows the physical node — whoever gets the physical node gets it.**

### Non-Equal Scenarios

| Case | Handling |
|------|------|
| Foreign sources > orphans | The surplus foreign sources are one-way takeovers (scale-out) |
| Orphans > foreign sources | The surplus orphans keep the original instance_id, waiting for the other side to claim |

## Strategy Center Core Logic

`_build_recovery_context()` shares a 120-second software state collection window: all UNHEALTHY selects fast recovery; at least one DEAD with the remaining live DPs all UNHEALTHY selects scale-down; an incomplete set on timeout goes to reconfiguration. Only one real-time validation is done before strategy execution, with no repeated waits. `_process_instance_strategy()` selects strategies through the unified recovery planner. During one recovery round, new evidence is kept and evaluated only after the current strategy finishes, avoiding overlapping recoveries.

The planner uses `ScaleDownContext.hardware_fault_codes` to keep this instance's current hardware code set, selecting the concrete strategy by the three classes HBM (1801), Lingqu (00F1FEF5 / 08520003), and OOM not hitting a dedicated code with no severe hardware blocking; 1801 wins over the Lingqu codes, and other non-blocking alarms do not affect the selection. The three branches' switches, issuance parameters, and wrap-up matrix are in [fast recovery strategies](overview.md).

- HBM's code-clearing phase is independent of the engine recovery, executed even when the engine recovery fails; on failure with codes cleared, `EngineRelaunchStrategy` is saved as the subsequent strategy, otherwise reconfiguration.
- `_complete_finished_strategy()` keeps the failure follow-up actions given by the concrete strategy; even when the fault level has recovered to HEALTHY, the post-HBM-failure relaunch or reconfiguration must complete.
- On success, only the hardware fault identity bound to this round is confirmed, software faults are cleaned, and routing re-evaluated; late hardware is still kept, and the issuance and wrap-up re-check whether it is compatible with the current branch.
- L4-L6 severe hardware faults, DEAD, and scale-down continue on the original handling.

L4/L5 -> Decode -> ScaleP2DStrategy

L6 -> Prefill / Decode / multi-Pod union in the A2 isolation code set -> NmSuicideStrategy; other Decode L6 -> ScaleP2DStrategy.

> **Note**: A non-A2 PreSeparateNPU with active business is dynamically demoted to L2. The A2 isolation code set (`A2_PD_ISOLATION_FAULT_CODES`, currently only `0x81078603`) stays L6, isolated by the NPU ownership of the instance (instances without `device_id` fail-closed, not isolated), then goes to NmSuicide. Single-Pod union is still demoted to L2. The strategy layer for non-isolation-code / non-A2 Prefill L6 remains a no-op.

### Strategy and Fault Decoupling

The strategy itself is unaware of fault information, only executing recovery actions. `FaultManager` records the fault level corresponding to the strategy via `strategy_fault_level`; after the strategy completes:

1. Clears all software faults of the instance (the recovery action has resolved the root cause)
2. Resets `strategy = None`, `strategy_fault_level = HEALTHY`
3. Calls `_refresh_instance_fault_level()` — hardware faults are asynchronously refreshed by ConfigMap, and remaining faults will be re-evaluated

The cleanup executes outside `ins_metadata.lock`, avoiding a deadlock from the lock ordering with `_refresh_instance_fault_level`.

## Fault Evaluation Flow

`_refresh_instance_fault_level()` computes the instance's combined fault level in three steps:

### Step 1 — Re-evaluate PreSeparateNPU

Iterate the hardware faults of all the instance's nodes, re-judging faults with `origin_fault_level == PRE_SEPARATE_NPU` against the current active instance state:

- Node has INITIAL/ACTIVE instances -> downgrade to L2
- Node has no active instances -> upgrade to L6

This covers the scenario where the level goes stale because "the instance left the node without a ConfigMap change."

### Step 2 — Filter Faults with No Business Impact

Use the `_affects_instance()` filter: PreSeparateNPU L6 faults with no active instances on the node are **excluded from instance-level fault computation**. Such faults are purely node-level issues (the NPU can be safely isolated, no business running) and should not trigger instance isolation or ScaleP2D.

Other faults (including PreSeparateNPU L2) participate normally.

### Step 3 — Take the Highest Level

From the filtered hardware/software faults, take the highest `fault_level` and update `InstanceMetadata`.

## Instance Isolation/Recovery Rules

- **fault_level > L2**: `InstanceManager().separate_instance()` forces isolation
- **fault_level <= L2 and previously isolated**: `recover_instance()` restores
- **fault_level = HEALTHY**: ensure the instance is in a recovered state
- **Special rule — PreSeparateNPU**: after the dynamic level adjustment and filtering (see the fault evaluation flow):
  - With active business, demoted to L2 -> no isolation triggered
  - Without active business, L6 is excluded from instance-level computation -> no isolation or ScaleP2D triggered

## Configuration Parameters

### Controller Side (FaultToleranceConfig)

| Parameter | Type | Description |
|---|---|---|
| enable_fault_tolerance | bool | Whether to enable fault tolerance. Default: `true` |
| strategy_center_check_interval | int | Strategy center check interval (seconds). Default: `1` |
| enable_scale_p2d | bool | Whether to enable the ScaleP2D strategy. Default: `true` |
| enable_fast_recovery | bool | Fast recovery master switch; the branch switches decide the strategy once on. Default: `false` |

### NodeManager Side (FaultToleranceConfig)

| Parameter | Type | Description |
|---|---|---|
| enable_fault_tolerance | bool | Explicitly enables the fault reporting thread; auto-enabled when the engine user config detects FT. Default: false |
| poll_interval_sec | float | Interval for polling the engine FT status interface (seconds). Default: 1.0 |
| poll_timeout_sec | float | HTTP timeout for a single poll (seconds). Default: 5.0 |
| max_poll_failures | int | Consecutive poll failure threshold; after reaching it, reports as `dead`. Default: 3 |
