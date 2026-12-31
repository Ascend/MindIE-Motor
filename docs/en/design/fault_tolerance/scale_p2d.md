# ScaleP2D Fault Recovery Feature

## Table of Contents

- [Overview](#overview)
- [Code Design](#code-design)
- [Class Diagrams](#class-diagrams)
- [Interface Descriptions](#interface-descriptions)
- [Position in the RAS System](#position-in-the-ras-system)
- [Triggering and Scheduling](#triggering-and-scheduling)
- [Recovery Flow](#recovery-flow)
- [Limitations and Future Plans](#limitations-and-future-plans)
- [Related Code and Tests](#related-code-and-tests)

## Overview

**ScaleP2D** (Scale Prefill to Decode) is a fault self-healing strategy of MindIE Motor in **PD-disaggregated** (Prefill / Decode decoupled) scenarios. When a **Decode (D) instance** loses some nodes due to **L4-L6 hardware faults**, it **actively stops several Prefill (P) instances** to release compute and node resources, making room for the faulty D instance's recovery or replacement.

| Item | Description |
|----|------|
| Implementation file | `motor/controller/fault_tolerance/strategy/scale_p2d.py` |
| Scheduler | `FaultManager` strategy center (thread pool async execution) |
| Strategy registration | `strategy.py`'s `level4_strategy` / L5 / L6 |

For usage and configuration, see the [ScaleP2D user guide](../../../zh/user_guide/features/fault_tolerance/scale_p2d.md).

## Code Design

### Design Goals

1. **Safe preemption**: stop P instances only when the D instance is isolated and inactive, avoiding accidental kills while business traffic is not cut off.
2. **Computable capacity**: derive `num_required_node` from the D-side L3+ faulty node count, then compare against the P pool's available capacity.
3. **Extensibility**: the P-instance selection logic is centralized in `_select_instances_algorithm()`, for easy replacement with a cost model.
4. **Decoupled dependencies**: `FaultManager` is **locally imported** inside `_get_faulty_node_count()`, avoiding a module-level circular reference with `scale_p2d`.

### Module Structure

```text
motor/controller/fault_tolerance/strategy/scale_p2d.py
+-- RecoveryState          # Recovery flow state enum
+-- RecoveryContext        # Mutable context of a single recovery run (dataclass)
+-- ScaleP2DStrategy       # Strategy implementation (inherits StrategyBase)
    +-- execute()          # External entry (called by FaultManager)
    +-- stop()             # Interrupt execution
    +-- _execute_recovery_flow()     # Four-step pipeline orchestration
    +-- _get_d_instance()            # Step 1
    +-- _get_faulty_node_count()     # Step 1 sub-logic
    +-- _lookup_node_metadata()      # Node metadata resolution
    +-- _check_d_instance_status()   # Step 2
    +-- _select_p_instances_to_kill()# Step 3
    +-- _select_instances_algorithm()# Step 3 pluggable algorithm
    +-- _kill_and_release_p_instances() # Step 4
```

### Layers and Responsibilities

| Layer | Component | Responsibility |
|------|------|------|
| Scheduling | `FaultManager` | Fault grading, strategy selection, thread-pool `execute` submission, lifecycle, and ETCD persistence |
| Strategy | `ScaleP2DStrategy` | Recovery pipeline, context maintenance, logging, and error semantics |
| Data | `InstanceManager` | D/P instance queries, instance state (`InsStatus`) |
| Fault data | `FaultManager.nodes` | Node-level ConfigMap faults (synced by ResourceMonitor) |
| Execution | `NodeManagerApiClient` | HTTP `stop` issued to P nodes |

### Sequence (with FaultManager)

```mermaid
sequenceDiagram
    participant FM as FaultManager
    participant Pool as ThreadPoolExecutor
    participant SP as ScaleP2DStrategy
    participant IM as InstanceManager
    participant FMD as FaultManager.nodes
    participant NM as NodeManagerApiClient

    FM->>FM: _refresh_instance_fault_level() -> L4+
    FM->>FM: _process_instance_strategy(ins_id)
    FM->>FM: level4_strategy() -> ScaleP2DStrategy
    FM->>Pool: submit(execute, ins_id)
    FM->>FM: ins_metadata.strategy = instance

    Pool->>SP: execute(ins_id)
    SP->>IM: get_instance(ins_id)
    SP->>IM: get_instance(d_id) / get_instances_by_role(P)
    SP->>FMD: count faulty nodes (local import FaultManager)
    SP->>IM: poll the D instance status
    SP->>NM: stop(node_mgr) x N

    SP->>SP: _is_finished = True
    FM->>FM: is_finished() -> reset HEALTHY / clear strategy
```

### Concurrency and Thread Safety

- A single `execute()` runs in a **dedicated thread**; `RecoveryContext` is read and written only within that thread.
- `StrategyBase._lock` protects `_is_finished`; `stop()` notifies `_check_d_instance_status()` to exit polling through a `threading.Event`.
- `FaultManager` updates the `strategy` reference inside `InstanceMetadata.lock`, decoupled from the strategy thread.

## Class Diagrams

### Domain and Strategy Classes

```mermaid
classDiagram
    direction TB

    class StrategyBase {
        <<abstract>>
        +threading.Event event
        +str name
        -bool _is_finished
        -threading.Lock _lock
        +execute(instance_id: int)* void
        +stop()* void
        +is_finished() bool
    }

    class RecoveryState {
        <<enumeration>>
        INIT
        CHECKING
        SELECTING
        KILLING
        SUCCESS
        FAILED
    }

    class RecoveryContext {
        +int d_instance_id
        +str d_instance_job_name
        +Instance d_instance
        +int num_node_per_instance_P
        +int num_node_per_instance_D
        +int num_required_node
        +list~Instance~ selected_p_instances
        +RecoveryState current_state
        +str last_error
        +float start_time
    }

    class ScaleP2DStrategy {
        +RecoveryContext context
        +int CHECK_D_INSTANCE_STATUS_INTERVAL = 3
        +int CHECK_D_INSTANCE_STATUS_TIMEOUT = 30
        +execute(instance_id: int) void
        +stop() void
        -_execute_recovery_flow() bool
        -_get_d_instance() bool
        -_get_faulty_node_count(d_instance) int
        -_lookup_node_metadata(fm, id, node_mgr) NodeMetadata
        -_check_d_instance_status() bool
        -_select_p_instances_to_kill() bool
        -_select_instances_algorithm(instances) list~Instance~
        -_kill_and_release_p_instances() bool
        +_node_has_high_level_fault(node_metadata)$ bool
    }

    StrategyBase <|-- ScaleP2DStrategy
    ScaleP2DStrategy --> RecoveryContext : holds
    ScaleP2DStrategy --> RecoveryState : uses
```

### External Dependency Classes (read-only / invoked)

```mermaid
classDiagram
    direction LR

    class ScaleP2DStrategy
    class InstanceManager {
        +get_instance(ins_id) Instance
        +get_instances_by_role(role) list~Instance~
    }
    class FaultManager {
        +dict nodes
        +K8sClient k8s_client
        +_lookup via pod_ip
    }
    class NodeManagerApiClient {
        +stop(node_mgr)$ bool
    }
    class Instance {
        +int id
        +str job_name
        +InsStatus status
        +get_node_managers() list
    }
    class NodeManagerInfo {
        +str pod_ip
        +str port
    }
    class NodeMetadata {
        +str pod_ip
        +int instance_id
        +dict fault_infos
    }

    ScaleP2DStrategy --> InstanceManager
    ScaleP2DStrategy --> FaultManager : locally imported
    ScaleP2DStrategy --> NodeManagerApiClient
    ScaleP2DStrategy --> Instance
    ScaleP2DStrategy --> NodeManagerInfo
    FaultManager --> NodeMetadata
```

## Interface Descriptions

### 1. Strategy Factory (strategy.py)

ScaleP2D is not directly instantiated by business code; the fault-level mapping function returns a **strategy class** (not an instance).

#### level4_strategy(fault_code, instance_id, config) -> type[StrategyBase] | None

| Parameter | Type | Description |
|------|------|------|
| `fault_code` | `int` | The instance's current highest fault code (unused within ScaleP2D, reserved) |
| `instance_id` | `int` | The faulty instance ID |
| `config` | `ControllerConfig` | The Controller configuration |

| Return | Condition |
|--------|------|
| `ScaleP2DStrategy` | `enable_scale_p2d == true` and `get_instance(instance_id).role == "decode"` |
| `None` | Switch off, instance not found, or role not decode |

`level5_strategy` / `level6_strategy` currently **delegate** to `level4_strategy` with identical behavior.

### 2. ScaleP2DStrategy Public Interfaces

Inherits `StrategyBase`, called by `FaultManager` in the thread pool.

#### execute(instance_id: int) -> None

| Item | Description |
|----|------|
| **Purpose** | Starts one complete ScaleP2D recovery; sets `_is_finished = True` at the end |
| **Parameter** | `instance_id`: the faulty Decode instance ID |
| **Precondition** | The instance is resolvable in `InstanceManager` (otherwise an error is logged and it returns, without creating a context) |
| **Side effects** | Writes `self.context`; may stop the NodeManagers of multiple P instances |
| **Success** | Steps 1-4 of `_execute_recovery_flow()` all return `True` -> `RecoveryState.SUCCESS` |
| **Failure** | Any step returns `False` or a top-level exception -> `RecoveryState.FAILED`, with `last_error` recording the cause |

#### stop() -> None

| Item | Description |
|----|------|
| **Purpose** | Requests the strategy thread to exit as soon as possible (sets `event`); also marks `_is_finished = True` |
| **Caller** | `FaultManager` stopping the old strategy on strategy escalation / instance removal |
| **Effect** | The running `_check_d_instance_status()` polling detects `event` and returns `False` |

#### is_finished() -> bool (inherited)

| Item | Description |
|----|------|
| **Purpose** | Lets `FaultManager` decide whether to clear `strategy` and reset the instance fault level |
| **Thread safety** | Reads under `_lock` |

### 3. RecoveryContext Data Contract

Valid within a single `execute()`; fields are filled by the pipeline steps.

| Field | Type | Written by | Description |
|------|------|----------|------|
| `d_instance_id` | `int` | Constructor | The faulty D instance ID |
| `d_instance_job_name` | `str` | Constructor | The D instance job name (for logging) |
| `d_instance` | `Instance \| None` | `_get_d_instance` | The D instance object reference |
| `num_node_per_instance_D` | `int` | `_get_d_instance` | Nodes per D instance |
| `num_node_per_instance_P` | `int` | `_select_p_instances_to_kill` | Nodes per P instance (from the first P) |
| `num_required_node` | `int` | `_get_d_instance` | Nodes to be freed from the P side |
| `selected_p_instances` | `list[Instance]` | `_select_p_instances_to_kill` | The P instances to stop |
| `current_state` | `RecoveryState` | Steps | The flow state |
| `last_error` | `str \| None` | Failure paths | A human-readable error summary |
| `start_time` | `float` | Constructor | Used for the `elapsed_s` statistic |

### 4. Internal Methods (package / subclass cooperation)

| Method | Input | Return | Description |
|------|------|--------|------|
| `_execute_recovery_flow()` | — | `bool` | Sequentially calls Steps 1-4 |
| `_get_d_instance()` | — | `bool` | Loads the D instance and computes `num_required_node` |
| `_get_faulty_node_count(d_instance)` | `Instance` | `int` | Counts L3+ / missing-metadata nodes |
| `_lookup_node_metadata(fm, instance_id, node_mgr)` | FM, ID, `NodeManagerInfo` | `NodeMetadata \| None` | pod_ip match or K8s reverse lookup of node_name |
| `_check_d_instance_status()` | — | `bool` | D-status gating and polling |
| `_select_p_instances_to_kill()` | — | `bool` | Capacity check + calls the selection algorithm |
| `_select_instances_algorithm(available)` | `list[Instance]` | `list[Instance]` | The **replaceable** P-selection implementation |
| `_kill_and_release_p_instances()` | — | `bool` | Per-node `NodeManagerApiClient.stop` |
| `_node_has_high_level_fault(node_metadata)` | `NodeMetadata` | `bool` | Static method; whether an L3+ fault exists |

### 5. External Dependency Interfaces

#### InstanceManager (singleton)

| Method | ScaleP2D usage |
|------|----------------|
| `get_instance(ins_id: int) -> Instance \| None` | Loads the D instance, status polling |
| `get_instances_by_role(role: PDRole \| str) -> list[Instance]` | Gets all P instances (`ROLE_P` / `"prefill"`) |

**Instance capabilities used:**

| Member / method | Description |
|-------------|------|
| `id`, `job_name` | Identity and logging |
| `status: InsStatus` | `initial` / `active` / `inactive` / `deleted` |
| `role` | decode determination in the factory function (`level4_strategy`) |
| `get_node_managers() -> list[NodeManagerInfo]` | Enumerates the instance's NodeManager endpoints |

#### FaultManager (singleton, locally imported)

| Data / method | ScaleP2D usage |
|-------------|----------------|
| `nodes: dict[str, NodeMetadata]` | Device faults looked up by `pod_ip` + `instance_id` |
| `k8s_client.get_node_hostname_by_pod_ip(pod_ip)` | Secondary metadata lookup |
| `lock` | Locked while iterating `nodes` |

#### NodeManagerApiClient

| Method | Description |
|------|------|
| `stop(node_mgr: NodeManagerInfo) -> bool` | `POST {pod_ip:port}/node-manager/stop` with body `{}`; returns `True` on success |

#### InsStatus / PDRole (motor.common.resources)

```python
class InsStatus(str, Enum):
    INITIAL = "initial"
    INACTIVE = "inactive"
    ACTIVE = "active"
    DELETED = "deleted"

class PDRole(str, Enum):
    ROLE_P = "prefill"
    ROLE_D = "decode"
    ROLE_U = "both"
```

## Position in the RAS System

```mermaid
graph LR
    RM[ResourceMonitor] -->|syncs ConfigMap faults| FM[FaultManager]
    FM -->|L4+ and role=decode| SP[ScaleP2DStrategy]
    SP --> IM[InstanceManager]
    SP --> FMN[FaultManager.nodes]
    SP --> NM[NodeManagerApiClient.stop]
    IM -->|queries P/D instances and status| SP
```

For the more complete FaultManager flow, see the [FaultManager design document](fault_manager.md).

## Triggering and Scheduling

1. `enable_scale_p2d == true`
2. `InstanceManager.get_instance(instance_id).role == "decode"`
3. The instance fault level is **L4 / L5 / L6**

`FaultManager._process_instance_strategy()` executes asynchronously through `ThreadPoolExecutor.submit(new_strategy.execute, ins_id)`; while the strategy is unfinished, `ins_metadata.strategy` and the fault level are kept.

## Recovery Flow

### Flow Diagram

```mermaid
flowchart TD
    Start([execute start]) --> LoadD[1. _get_d_instance]
    LoadD --> CountFault[_get_faulty_node_count]
    CountFault --> CheckStatus[2. _check_d_instance_status]
    CheckStatus -->|INITIAL/ACTIVE| ExitNotNeeded[exit: not needed]
    CheckStatus -->|DELETED / not found| ExitFail[failed]
    CheckStatus -->|preemptable| SelectP[3. _select_p_instances_to_kill]
    SelectP -->|insufficient resources| ExitFail
    SelectP --> KillP[4. _kill_and_release_p_instances]
    KillP -->|all stops succeed| Success[SUCCESS]
    KillP -->|stop failure| ExitFail
    Success --> End([is_finished = true])
    ExitNotNeeded --> End
    ExitFail --> End
```

### Step Summary

| Step | Method | Key points |
|------|------|------|
| 1 | `_get_d_instance` | Loads the D instance; `num_required_node` = the L3+ faulty node count (missing metadata counts as faulty) |
| 2 | `_check_d_instance_status` | `initial`/`active` -> immediate failure; `inactive` etc. -> poll up to 30s; still active on timeout -> failure |
| 3 | `_select_p_instances_to_kill` | Available nodes = `nodes_per_P x (P_count - 1)`; calls the selection algorithm |
| 4 | `_kill_and_release_p_instances` | Calls `stop` on every `NodeManagerInfo` of each selected P |

### Recovery State Machine

| `RecoveryState` | Meaning |
|-----------------|------|
| `init` | Loading the D instance |
| `checking` | Checking the D isolation state |
| `selecting` | Selecting P instances |
| `killing` | Stopping P instances |
| `success` | The whole flow succeeded |
| `failed` | Failure or exception |

**Class constants:**

| Constant | Default | Description |
|------|--------|------|
| `CHECK_D_INSTANCE_STATUS_TIMEOUT` | 30s | The D-instance status wait cap |
| `CHECK_D_INSTANCE_STATUS_INTERVAL` | 3s | The polling interval |

## Limitations and Future Plans

1. **P selection algorithm**: a placeholder implementation (sorted by ID); a load/priority model is yet to be integrated.
2. **D health verification**: `_verify_d_instance_health()` is not enabled (code TODO).
3. **Strategy scope**: Decode + L4-L6 only; L3 goes to other strategies or isolation logic.
4. **Resource assumption**: each P instance is assumed to have the same node count.

## Related Code and Tests

| Path | Description |
|------|------|
| `motor/controller/fault_tolerance/strategy/scale_p2d.py` | The strategy implementation |
| `motor/controller/fault_tolerance/strategy/strategy.py` | L4-L6 registration and switches |
| `motor/controller/fault_tolerance/fault_manager.py` | Scheduling and lifecycle |
| `motor/controller/api_client/node_manager_api_client.py` | The `stop` HTTP client |
| `tests/controller/fault_tolerance/strategy/test_scale_p2d.py` | Unit tests (DT) |

```bash
pytest tests/controller/fault_tolerance/strategy/test_scale_p2d.py -v
```
