# Controller

This document introduces the Controller module, which manages the full lifecycle of all inference instances (registration, assembly, engine startup, heartbeat monitoring, fault isolation, and automatic recovery). This document is intended for developers and O&M personnel who deploy and maintain inference clusters based on MindIE Motor.

## Overview

Controller is the control plane core of the MindIE Motor inference cluster, responsible for managing the full lifecycle of all inference instances—from NodeManager registration, instance assembly, and engine startup, to runtime heartbeat monitoring, fault isolation, and automatic recovery.

In the MindIE Motor architecture, Controller occupies a central position:

```mermaid
flowchart LR
    NM[NodeManager<br/>node agent] -->|registration/heartbeat| Ctrl[Controller<br/>control plane]
    Ctrl -->|StartCmd| NM
    Ctrl -->|instance change events| Coord[Coordinator<br/>scheduling plane]
    Ctrl -->|persistence| ETCD[(ETCD)]
    Ctrl -->|Watch ConfigMap/Node| K8s[K8s API Server]
    NM -->|start/monitor| ES[native vLLM/SGLang<br/>inference engine]
    Coord -->|scheduling request| ES
```

A brief description of the relationships between components:

- **NodeManager**: The node agent of each inference Pod, which registers itself with Controller, receives startup commands, and reports heartbeats and faults.
- **Coordinator**: The scheduling entry for inference requests. The Consumer receives instance status changes pushed by the Controller and determines the routing policy accordingly.
- **Native inference engine**: The vLLM / SGLang process that actually executes inference, directly started by the NodeManager from the StartCmd issued by the Controller.
- **ETCD**: The persistent storage of the Controller, supporting state recovery during active-standby switchover.
- **K8s API Server**: The Controller perceives hardware faults (ConfigMap) and node status changes through the Watch mechanism.

## Architecture View

### Logical View: Module Responsibilities and Collaboration

Controller internally adopts a **modular + Observer pattern** organization. The core modules and their responsibilities are as follows:

```mermaid
classDiagram
    class InstanceManager {
        +instances: dict[int, Instance]
        +handle_heartbeat(msg)
        +separate_instance(id)
        +recover_instance(id)
        +notify(instance, event)
        +persist_data() / restore_data()
    }
    class InstanceAssembler {
        +instances: dict[str, AssembleInstanceMetadata]
        +register(msg)
        +reregister(msg)
        +_assemble_instance(metadata)
        +_send_start_command(metadata)
    }
    class EventPusher {
        +event_queue: Queue
        +update(instance, event)
        +push_event(event_type)
    }
    class FaultManager {
        +nodes: dict[str, NodeMetadata]
        +instances: dict[int, InstanceMetadata]
        +update(instance, event)
        +report_software_fault(fault_info, pod_ip)
    }
    class Observability {
        +add_alarm(record)
        +get_alarms(source_id)
    }
    class ControllerAPI {
        +main_app: FastAPI
        +observability_app: FastAPI
    }
    class Observer {
        <<abstract>>
        +update(instance, event)
    }

    Observer <|-- EventPusher
    Observer <|-- FaultManager
    InstanceManager --> Observer : notify()
    InstanceAssembler ..> InstanceManager : add_instance()
    ControllerAPI ..> InstanceManager
    ControllerAPI ..> InstanceAssembler
    ControllerAPI ..> FaultManager
    ControllerAPI ..> Observability
```

| Module | Source Code | Core Responsibilities |
|------|------|----------|
| InstanceManager | motor/controller/core/instance_manager.py | Instance dictionary maintenance, heartbeat processing, **state machine driving**, instance isolation/recovery, ETCD persistence. |
| InstanceAssembler | motor/controller/core/instance_assembler.py | **Registration and assembly** of new instances (waiting for all Pods to be ready), issuing startup commands, re-registration recovery. |
| EventPusher | motor/controller/core/event_pusher.py | **Observer** that pushes instance lifecycle events (READY/SEPARATED/PAUSED/REMOVED) to the Coordinator |
| FaultManager | motor/controller/fault_tolerance/fault_manager.py | **Observer** that perceives hardware faults (ConfigMap Watch) + software fault reporting, evaluates instance fault levels, and **schedules recovery policies**. |
| Observability | motor/controller/observability/observability.py | Alarm management, inventory collection (for consumption by the northbound management platform). |
| ControllerAPI | motor/controller/api_server/controller_api.py | External HTTP API (FastAPI/uvicorn), including the main API port (default 1026) and the observability API port (default 1027). |

The **Observer pattern** is the core design pattern of Controller. `InstanceManager` acts as the observed subject and calls `notify()` when a critical change occurs in instance state, iterating over all observers. The system currently has two Observers:

- EventPusher: pushes state changes to the Coordinator in real time for scheduling-plane routing updates.
- FaultManager: synchronizes node mappings when an instance is first registered, and updates fault data structures when an instance is isolated/deleted.

To add a new Observer, simply inherit from the `Observer` abstract class and register it with `InstanceManager` (see [Development Extension Guide](#development-extension-guide)).

### Process View: Concurrency Model

Controller uses a **Python multithreading** concurrency model, where each module has an independent background thread that executes polling or daemon tasks:

```mermaid
flowchart TB
    subgraph Main[Main Thread]
        main_loop[main event loop<br/>select/poll stdin]
    end
    subgraph API[ControllerAPI]
        uvicorn_main[uvicorn main API Server<br/>port: 1026]
        uvicorn_obs[uvicorn Observability API Server<br/>port: 1027]
    end
    subgraph IM[InstanceManager]
        mgmt_loop[instance management loop<br/>_instances_management_loop<br/>check heartbeat timeout]
    end
    subgraph IA[InstanceAssembler]
        assembler_loop[assembly polling<br/>_instances_assembler_loop]
        cmd_sender[startup command sending<br/>_start_command_sender]
    end
    subgraph EP[EventPusher]
        event_consumer[event consumption<br/>_event_consumer]
        hb_detector[Coordinator heartbeat detection<br/>_coordinator_heartbeat_detector]
    end
    subgraph FM[FaultManager]
        strategy_center[Policy Center<br/>_ft_strategy_center]
        thread_pool[ThreadPoolExecutor<br/>max_workers=5<br/>asynchronous policy execution]
    end
    subgraph RM[ResourceMonitor x N]
        node_watch[Node Status Watch]
        cm_watch[ConfigMap Watch]
    end
```

**Inter-thread communication mechanisms**

| Mechanism | Usage scenario |
|------|----------|
| queue.Queue | The event queue of EventPusher (producer-consumer). |
| threading.Condition | On-demand wakeup of InstanceAssembler / EventPusher / FaultManager, replacing busy-wait. |
| threading.Lock | Protects shared data such as the `instances` dictionary. |
| threading.RLock | Protects configuration fields (`config_lock`), supporting nested access. |

All core modules (InstanceManager, InstanceAssembler, FaultManager, Observability) inherit from ThreadSafeSingleton, ensuring a globally unique instance and thread safety.

### Development View: Code Organization

```text
motor/controller/
├── main.py                          # Entry: parse configuration, initialize modules, main loop
├── core/                            # Core logic
│   ├── instance_manager.py          # Instance lifecycle + state machine
│   ├── instance_assembler.py        # Registration/assembly/issuance of startup commands
│   ├── event_pusher.py              # Observer: event → Coordinator push
│   ├── observer.py                  # Observer abstract base class + event enumeration
│   └── recovery_service.py          # Unified termination recovery helper functions
├── fault_tolerance/                 # Fault tolerance subsystem
│   ├── fault_manager.py             # RAS core: fault evaluation + policy scheduling
│   ├── fault_types.py               # Fault type definitions (level/classification/metadata model)
│   ├── strategy/                    # Recovery policies
│   │   ├── strategy.py              # StrategyBase + level-to-policy factory
│   │   ├── scale_p2d.py             # Scale P2D (reduce P, keep D)
│   │   └── fast_recovery.py         # Engine fast recovery orchestration (HBM / token re-inference / no fault code)
│   ├── k8s/                         # K8s interaction
│   │   ├── resource_monitor.py      # ConfigMap + Node dual Watch
│   │   ├── configmap_parser.py      # Parse fault ConfigMap
│   │   └── k8s_client.py            # K8s API client
│   └── mixin/                       # Mixin separation of concerns
│       ├── persistence.py           # ETCD persistence
│       └── resource_manager.py      # Node synchronization and ownership exchange
├── observability/                   # Observability subsystem
│   ├── observability.py             # Alarm/inventory facade
│   ├── alarm/alarm_store.py         # In-memory alarm store
│   └── inventory/inventory_collector.py  # Inventory collection
├── api_server/controller_api.py     # HTTP API (FastAPI)
└── api_client/                      # Outbound HTTP client
    ├── coordinator_api_client.py    # Calls the Coordinator API
    └── node_manager_api_client.py   # Calls the NodeManager API
```

### Physical View: Deployment Topology

Controller is deployed within a K8s cluster and supports two deployment modes:

```mermaid
flowchart TB
    subgraph K8s[Kubernetes Cluster]
        subgraph CP[Controller active-standby]
            Master[Controller Master<br/>Pod]
            Standby[Controller Standby<br/>Pod]
        end
        Svc[Controller Service<br/>Domain name: controller-svc.ns.svc.cluster.local]
        NM1[NodeManager Pod]
        NM2[NodeManager Pod]
        NM3[NodeManager Pod]
        ETCD_Pod[ETCD]
        Coordinator[Coordinator Pod]
    end
    Svc -.- Master
    Svc -.- Standby
    Master <-->|distributed lock| ETCD_Pod
    Standby <-->|distributed lock| ETCD_Pod
    NM1 -->|registration/heartbeat| Svc
    NM2 -->|registration/heartbeat| Svc
    NM3 -->|registration/heartbeat| Svc
    Coordinator -->|health probe| Svc
```

**Key design**

- **K8s Service domain name masks IP drift**: NodeManager accesses Controller through the K8s Service domain name (for example, controller-svc.namespace.svc.cluster.local) instead of a hard-coded Pod IP. When the Controller Pod restarts or an active-standby switchover occurs, the Service automatically directs traffic to the new Pod, so NodeManager does not need to perceive the IP change.
- **Single-instance mode** (standby_config.enable_master_standby = false): only one Controller Pod, suitable for development/test environments.
- **Active-standby mode** (standby_config.enable_master_standby = true): two Controller Pods elect a leader through the ETCD distributed lock. The standby only runs ControllerAPI (responding to health checks and registration requests), while the active handles all business logic.
- **External dependencies**: ETCD (persistence + leader election), K8s API Server (Watch ConfigMap/Node), Coordinator (event push target).

### Scenario View: Core Use Cases

#### Scenario 1: First Registration and Assembly of an Instance

```mermaid
sequenceDiagram
    participant NM as NodeManager
    participant API as ControllerAPI
    participant IA as InstanceAssembler
    participant IM as InstanceManager

    NM->>API: POST /controller/register<br/>RegisterMsg(job_name, role, pod_ip, ...)
    API->>IA: register(msg)
    IA->>IA: _eval_register_status()<br/>→ NOT_REGISTERED<br/>Create Instance + assign ID
    Note over IA: Wait for all Pods to complete registration<br/>(is_endpoints_enough)
    loop Assembly polling
        IA->>IA: _assemble_instance()<br/>Check readiness conditions
    end
    IA->>IA: Ready → register_status = ASSEMBLED
    IA->>IM: add_instance(instance)
    IM->>IM: notify(INSTANCE_INITIAL)
    IA->>NM: NodeManagerApiClient.send_start_command()<br/>StartCmdMsg(job_name, instance_id, endpoints, master_dp_ip, ...)
    NM->>NM: parse_start_cmd() + start the native inference engine
    NM->>API: POST /controller/heartbeat<br/>HeartbeatMsg(ins_id, pod_ip, status)
    API->>IM: handle_heartbeat(msg)
    IM->>IM: State machine: INITIAL → ACTIVE
```

#### Scenario 2: Heartbeat and State Transfer

```mermaid
sequenceDiagram
    participant NM as NodeManager
    participant API as ControllerAPI
    participant IM as InstanceManager
    participant EP as EventPusher
    participant Coord as Coordinator

    loop Periodic heartbeat
        NM->>API: POST /controller/heartbeat
        API->>IM: handle_heartbeat(msg) + _handle_state_transition
        IM->>IM: Check endpoint status<br/>→ State machine transition
    end
    alt All endpoints ready
        IM->>IM: INITIAL → ACTIVE
        IM->>EP: notify(INSTANCE_READY)
        EP->>Coord: POST /instances/refresh<br/>EventType.ADD
    else Heartbeat timeout
        IM->>NM: Actively probe _check_node_managers_status()
        alt NM abnormal
            IM->>IM: ACTIVE → INACTIVE
            IM->>EP: notify(INSTANCE_SEPARATED)
            EP->>Coord: POST /instances/refresh<br/>EventType.DEL
        end
    end
```

#### Scenario 3: Automatic Pod Fault Recovery (Domain Name Masking IP Drift)

This is the most critical dynamic recovery capability of Controller. The entire process **does not perceive IP changes and only cares about job_name consistency**.

```mermaid
sequenceDiagram
    participant K8s as K8s
    participant NM as NodeManager<br/>(new Pod, new IP)
    participant Svc as Controller Service<br/>(domain name unchanged)
    participant API as ControllerAPI
    participant IA as InstanceAssembler
    participant IM as InstanceManager

    Note over K8s: Original Pod fault
    K8s->>K8s: Rebuild Pod<br/>assign new IP (10.0.1.5 → 10.0.2.3)
    NM->>NM: Start, read job_name<br/>job_name unchanged
    NM->>Svc: DNS resolve controller-svc<br/>→ obtain Controller Pod IP
    NM->>API: POST /controller/register<br/>RegisterMsg(job_name="pd-1-d", pod_ip="10.0.2.3")
    API->>IA: register(msg)
    IA->>IA: _eval_register_status(job_name)<br/>→ original instance already INACTIVE<br/>→ not in assembled state<br/>→ take the ASSEMBLING path
    Note over IA: Update pod_ip and endpoints<br/>job_name matches, no need to rebuild Instance ID
    IA->>IA: Wait for all Pods to be ready
    IA->>IA: Assembly complete → ASSEMBLED
    IA->>IM: add_instance(instance)
    IA->>NM: StartCmdMsg → start engine
    NM->>API: Heartbeat report
    IM->>IM: State machine: INITIAL → ACTIVE
    Note over IM: The instance resumes service
```

> [!NOTE] Note
> **Key value of domain name abstraction**: pod_ip changes as Pods are rebuilt, but Controller identifies instance identity through job_name. NodeManager accesses Controller through the K8s Service domain name (rather than a hard-coded Pod IP), ensuring that no matter how Pods are rebuilt or how IPs change, registration requests always reach Controller. On the Controller side, only the consistency of job_name matters, as it represents the same logical instance, without the need to perceive underlying IP drift.

#### Scenario 4: Hardware Fault Perception → Isolation → Policy Recovery

```mermaid
sequenceDiagram
    participant K8s as K8s ConfigMap
    participant RM as ResourceMonitor
    participant FM as FaultManager
    participant IM as InstanceManager

    K8s->>RM: Watch ConfigMap change<br/>(DeviceInfoCfg: NPU card fault, or DpuInfoCfg: SeparateDPU)
    RM->>FM: Callback: _handle_fault_info_update(node_name, fault_infos)
    FM->>FM: _refresh_instance_fault_level(ins_id)<br/>Evaluate: highest fault level L4
    alt fault_level > L2
        FM->>IM: separate_instance(ins_id)
        IM->>IM: Add to forced_separated_instances<br/>Mark INACTIVE, notify Observer
    end
    FM->>FM: _process_instance_strategy(ins_id)<br/>Match L4 → ScaleP2DStrategy
    Note over FM: ThreadPoolExecutor.submit(execute)<br/>Asynchronously execute scale P2D policy
```

#### Scenario 5: Active-Standby Switchover

```mermaid
sequenceDiagram
    participant ETCD as ETCD
    participant SM as StandbyManager
    participant Main as Controller(standby)
    participant IM as InstanceManager

    Note over Main: Standby node running<br/>Only ControllerAPI started

    SM->>ETCD: Lease expires (active node down)
    SM->>SM: Acquire distributed lock → become active
    SM->>Main: on_become_master()
    Main->>IM: restore_data()<br/>Restore instance state from ETCD
    IM->>IM: Refresh heartbeat timestamp<br/>Avoid immediate timeout after recovery
    Main->>Main: start_all_modules()<br/>Start InstanceManager<br/>InstanceAssembler, EventPusher<br/>FaultManager
    IM->>IM: Notify EventPusher to send SET event<br/>Coordinator refreshes all instance states
    Note over Main: Takeover complete, standby node promoted to active
```

## Key Features in Detail

### Instance Management: Registration, Assembly, Lifecycle

#### Registration Mechanism

After NodeManager starts, it registers with Controller through `POST /controller/register`, carrying the following information:

- job_name: the **logical unique identifier** of the instance, generated by the deployer and kept unchanged after Pod reconstruction.
- role: the inference role (prefill/decode/union).
- pod_ip: the current Pod IP (which may change).
- parallel_config: the parallel configuration (local_world_size, dp_size, etc.).
- nnodes: the expected number of nodes in the cross-node PCP scenario.
- enable_multi_endpoints: whether to enable the multi-endpoint mode.

Controller has three registration forms:

| Registration Type | Trigger Scenario | Message Type | Behavioral Difference |
|----------|----------|----------|----------|
| First registration | NodeManager starts for the first time | RegisterMsg | Creates a new Instance, assigns a new ID, and sends StartCmd after assembly |
| Re-registration | After Controller restarts | ReregisterMsg (carrying the existing instance_id + endpoints) | Restores the instance identity, **skips StartCmd** (the engine is already running), and directly returns it to InstanceManager |
| Third-party adoption | Customer starts the engine itself (per-node agent) / Controller restarts | AdoptInstanceMsg (`POST /controller/adopt_instance`) | Controller rebuilds the Endpoint (id/status/device_infos), **skips StartCmd**; supports idempotent re-adoption and agent capability declaration |

Key points of `AdoptInstanceMsg`:

- The endpoint input is `AdoptEndpointSpec`. The client only needs `business_port` at minimum (`ip` defaults to `pod_ip`, overridden only in special network scenarios); when `id` is omitted, Controller assigns it and returns it in the response `endpoints[].id`, and the agent heartbeat must use that id.
- `device_infos` is constructed by Controller according to `device_num / number of endpoints / endpoint.id` (`device_id = k*D+j`, `rank_id = endpoint.id*D+j`); the client overrides `device_id` (which can be an integer) only when the visible NPU numbers are non-contiguous, and `rank_id` is always recomputed.
- The adoption interface only accepts `agent_type=external`. When `agent_capabilities` is omitted, only `status` is available; agents requiring `stop` / `engine_restart` / `engine_ft` must declare them explicitly, and declaring `engine_ft` also requires `ft_capability.enabled=true` and an explicit endpoint id. `node_manager` is reserved for the native `register/reregister` path, so adoption records and native records can be distinguished directly by `agent_type`, without adding a new persistence source field.
- Retries of the same `job_name` are idempotent (ACTIVE with the same topology returns `already_managed=true`, and the endpoint's status / heartbeat / workload are preserved); a change in topology (endpoint id, `nnodes`, headless, port, `device_infos`) returns 409. INACTIVE or assembling instances allow reuse and endpoint replacement; a replacement Pod must explicitly report the endpoint id of the replaced Pod.
- Input constraints: `dp_size>=1`; the number of endpoints requested by a single node does not exceed `dp_size`; `enable_multi_endpoints=false` requires exactly one `id=0` endpoint and `device_num>0`; when `nnodes>1`, `node_rank<nnodes`; a PCP group that is entirely headless aborts assembly.
- Device ownership is uniformly assigned to `Endpoint.device_infos`, and the adoption path does not depend on Ranktable.

#### Assembly Process

The assembly process of `InstanceAssembler` is completed through the collaboration of two background threads:

1. **Assembly polling thread** (_instances_assembler_loop)

   - Checks whether all NodeManagers of the instance have been registered (via is_endpoints_enough(), or determined by `nnodes` for cross-node PCP).
   - Filters out abnormal NodeManagers (_filter_abnormal_endpoints()).
   - Marks the instance as ASSEMBLED after all are ready.

2. **Start command sending thread** (_start_command_sender)

   - Sends `StartCmdMsg` to instances in the `ASSEMBLED` state.
   - `StartCmdMsg` contains: job_name, role, instance_id, endpoints, master_dp_ip, d2d_peer_ips (if required).
   - Supports a retry mechanism (send_cmd_retry_times) and gives up after timeout.

Assembly timeout protection: `instance_assemble_timeout` (default 600 seconds), after which incomplete assemblies are automatically cleaned up.

#### Instance Isolation and Recovery

Controller distinguishes two INACTIVE scenarios through the `forced_separated_instances` set:

| Scenario | Trigger Method | Automatic Recovery | Mechanism |
|------|----------|----------|------|
| **Heartbeat timeout** (network jitter) | `_instances_management_loop` detects heartbeat timeout | ✅ Automatically returns to ACTIVE when the next heartbeat is normal | Not in `forced_separated_instances` |
| **Active isolation** (fault/API) | Explicit call to `separate_instance()` | ❌ Cannot be recovered by heartbeat; `recover_instance()` is required | Added to `forced_separated_instances` |

The call path of `separate_instance()`:

- **Fault tolerance**: FaultManager evaluates that the instance fault level is > L2 (`_refresh_instance_fault_level()`)
- **API trigger**: `POST /controller/terminate_instance`
- **Recovery service**: the `terminate_instance_for_recovery()` function

#### State Machine Design

`InstanceManager` maintains a state machine for each instance, and state transitions are driven by heartbeats and the instance management loop:

```text
INITIAL → ACTIVE ⇄ PAUSED
  ▲         ▲        ▲
  │         │        │
  │         │        ▼
  │         │  (RESUMED/NORMAL)
  └────┬────┘
       ▼
    INACTIVE  →  DELETED
              (All states are reachable on timeout)
```

Events that trigger state transitions (InsConditionEvent):

| Transition | Trigger Event |
|------|----------|
| INITIAL → ACTIVE | INSTANCE_NORMAL |
| INITIAL → INACTIVE | INSTANCE_ABNORMAL |
| INITIAL → DELETED | INSTANCE_HEARTBEAT_TIMEOUT |
| ACTIVE → INACTIVE | INSTANCE_HEARTBEAT_TIMEOUT / INSTANCE_ABNORMAL |
| ACTIVE → PAUSED | INSTANCE_PAUSED |
| INACTIVE → ACTIVE | INSTANCE_NORMAL |
| INACTIVE → INITIAL | INSTANCE_INIT |
| INACTIVE → DELETED | INSTANCE_HEARTBEAT_TIMEOUT |
| PAUSED → ACTIVE | INSTANCE_RESUMED / INSTANCE_NORMAL |
| PAUSED → INACTIVE | INSTANCE_ABNORMAL |
| PAUSED → DELETED | INSTANCE_HEARTBEAT_TIMEOUT |

**Side effects of state transitions**

- State changes trigger ETCD persistence (`persist_data()`) — ensuring state consistency after an active-standby switchover.
- State changes trigger Observer notification (`notify()`) — EventPusher synchronizes Coordinator, and FaultManager synchronizes the node mapping.

### Active-Standby Mode: Persistence Supporting Seamless Switchover

#### Why Persistence Is Needed

Controller maintains a large amount of runtime state. Losing this state means:

- All registered instances must be re-registered (assembly starts from scratch, which can take several minutes in a large-scale cluster)
- Fault history is lost (making it impossible to determine whether a node is persistently faulty or experiencing a transient fluctuation)
- Assembly progress is lost (partially ready instances must go through the assembly process again)

> [!NOTE] Note
> Persistence enables the standby node to take over the active node's state within seconds, keeping service interruption to a minimum.

#### ETCD Persistence Design

Three core modules independently persist to different ETCD paths:

| Module | ETCD Path | Persistent Content | Version Control |
|------|----------|------------|----------|
| InstanceManager | /controller/instance_manager | Complete state of all instances, heartbeat timestamps | Monotonically increasing `_data_version` |
| InstanceAssembler | /controller/instance_assembler | Assembly progress, `ins_id_cnt` (ID allocation counter) | Monotonically increasing `_data_version` |
| FaultManager | /controller/fault_manager | Node fault history, instance fault levels | Monotonically increasing `_data_version` |

**Persistence characteristics**

- **Version number + checksum**: Each persistence increments the version number and computes the checksum of `PersistentState`, which is verified during recovery to ensure data integrity.
- **Non-synchronous write**: Persistence is triggered only on state changes (rather than on every heartbeat), reducing ETCD pressure.
- **Refresh heartbeat after recovery**: After recovering ACTIVE instances from ETCD, the heartbeat timestamps of all endpoints are refreshed to the current time, preventing the instances from being incorrectly judged as INACTIVE immediately after recovery due to "heartbeat timeout".
- **Re-registration recovery**: After recovery, EventPusher proactively pushes `SET` events to Coordinator to refresh the state of all instances.

#### Active-Standby Switchover Flow

```text
Standby running state (ControllerAPI only)
      │
      ▼  StandbyManager detects the active node's ETCD lease expiration
      │
      ▼  on_become_master() callback
      │
      ├─► InstanceAssembler.restore_data()   Restore assembly progress and ins_id_cnt
      ├─► InstanceManager.restore_data()      Restore instance state and refresh heartbeat
      ├─► FaultManager.restore_data()         Restore fault history
      │
      ▼  start_all_modules() starts: InstanceManager, InstanceAssembler,
      │   EventPusher, FaultManager
      │
      ▼  After InstanceManager recovery → EventPusher.push_event(SET)
      │  Coordinator receives SET → refreshes the status of all instances
      │
      ▼  Switchover completed
```

**Why the standby runs only the API**

The standby does not run business modules (InstanceManager, FaultManager, and so on); it runs only ControllerAPI, for the following reasons:

1. To avoid a "dual-active" scenario in which two masters manage the same batch of instances simultaneously, causing state conflicts.
2. The standby's API is responsible for responding to NodeManager registration requests. When the active fails, NodeManager accesses Controller through the K8s Service domain name, and traffic is automatically switched to the standby, so registration requests are not lost.
3. The standby's health check interface responds normally, ensuring that the K8s readiness probe passes.

> [!NOTE] Note
> Persistence is not synchronized in real time (it is triggered only on state changes), so an active-standby switchover may lose the last few unpersisted state changes. This is acceptable for instance management: unpersisted states can usually be repaired by NodeManager's re-registration mechanism.

### Fault Awareness and Recovery: Multi-Source Fusion and Policy Tiering

#### Three Fault Perception Paths

Controller perceives faults from three independent sources and evaluates them in a unified manner after fusion:

```mermaid
flowchart LR
    subgraph HW[Hardware Fault Perception]
        CMN["NPU ConfigMap<br/>configmap_prefix + node"] -->|Watch| RM_HW[ResourceMonitor]
        CMD["DPU ConfigMap<br/>dpuinfo- + node"] -->|Watch| RM_HW
    end
    subgraph Node[Node Status Perception]
        K8sNode[K8s Node Status] -->|Watch| RM_Node[ResourceMonitor]
    end
    subgraph SW[Software Fault Perception]
        Engine[vLLM Engine] -->|HTTP polling<br/>GET /fault_tolerance/status| FR[EngineFtManager<br/>NodeManager]
        FR -->|HTTP| API[ControllerAPI<br/>/report_software_fault]
    end
    RM_HW --> FM[FaultManager]
    RM_Node --> FM
    API --> FM
    FM --> Eval[Fault Level Evaluation<br/>_refresh_instance_fault_level]
```

| Path | Fault Type | Perception Method | Data Structure |
|------|----------|----------|----------|
| ConfigMap Watch | NPU: card faults (`CardUnhealthy`), inter-card network faults (`CardNetworkUnhealthy`) in `DeviceInfoCfg`, and switch faults in `SwitchInfoCfg`. Object name `<configmap_namespace>/<configmap_prefix><node>`, with prefix defaulting to `mindx-dl-deviceinfo-`.<br/>DPU: `SeparateDPU` in `DpuInfoCfg`, mapped to L6. Object name `<configmap_namespace>/dpuinfo-<node>`, with prefix fixed to `dpuinfo-`. Both objects use the `configmap_namespace` namespace, which defaults to `kube-system`. Snapshots are saved separately and then merged; a missing DPU ConfigMap does not block NPU | K8s Watch API, one ResourceMonitor per Node, with one ConfigMap Watch each for NPU and DPU | `FaultInfo` → `NodeMetadata.hardware_fault_infos` |
| Node Watch | Node restart / NotReady | K8s Watch API | `NODE_REBOOT` (fault_code: `0x0000001`) → L6 |
| Software fault reporting | Engine DEAD/UNHEALTHY | Native inference engine `/fault_tolerance/status` → NodeManager EngineFtManager → HTTP | `FaultInfo` → `NodeMetadata.software_fault_infos` |

> [!NOTE] Note
> Native engine fault capability boundary: when EngineFtManager is enabled, the target engine version must provide `/fault_tolerance/status`. Process status, native health, request exceptions, and circuit breaking still form the general fault baseline through NodeManager/Coordinator.

#### Fault Level System

Faults are divided into 7 levels (L0 to L6) by severity, mapped from `OriginFaultLevel`:

| Level | Original Fault Type | Meaning | Recovery Policy | Policy Trigger Conditions |
|------|-------------|------|----------|-------------|
| **L0 HEALTHY** | — | No fault | — | — |
| **L1** | NotHandleFault/SubHealthFault | Notification/sub-health | No action | — |
| **L2** | RestartRequest | Engine software exception | Fast recovery / other recovery policies | FT and `enable_fast_recovery` enabled, all active DPs UNHEALTHY; policy selected by HBM 1801, Lingqu fault codes, or no dedicated code match; ordinary alarms do not block |
| **L3** | RestartBusiness | Cannot be automatically recovered | Manual intervention | — |
| **L4** | FreeRestartNPU | Requires NPU isolation | Scale P2D (reduce P, keep D) | `enable_scale_p2d` + Decode role |
| **L5** | RestartNPU | Requires NPU restart | Delegate to L4 policy | Same as L4 |
| **L6** | SeparateNPU/SeparateDPU/PreSeparateNPU/ManuallySeparateNPU | Requires NPU or DPU isolation/node restart | Delegate to L4 policy | Same as L4 |

**Instance fault level calculation logic** (_refresh_instance_fault_level())

1. Find the hardware faults and software faults of all physical nodes where the instance resides.
2. Take the highest `fault_level` value among all faults.
3. Special handling for `PreSeparateNPU`: if there are still active instances on the node → downgrade to L2 (business is still running, not isolated for now); if there are no instances on the node → keep L6 (safe isolation).
4. Decide isolation/recovery based on the result.
   - `fault_level > L2` → `separate_instance()` (forced isolation)
   - `fault_level ≤ L2` and already isolated → `recover_instance()`
   - `HEALTHY` → reset and recover

#### Policy Scheduling

The `_ft_strategy_center` background thread periodically scans the fault level of all instances and schedules recovery policies:

```text
Iterate over each instance:
  │
  ├─► Obtain the current fault level + fault code
  │
  ├─► Look up the strategy mapping table (level → policy factory function)
  │
  ├─► Policy switchover decision:
  │   ├─ New level > current level → UPGRADE: stop the old policy and start the new policy
  │   ├─ New level == current level → keep (avoid repeated switchover at the same level)
  │   └─ New level < current level → ignore (protect high-level recovery from interruption)
  │
  └─► Policy completed (is_finished):
      ├─ Clear all software faults of the instance
      └─ Re-evaluate the fault level
```

Policies are executed asynchronously (`ThreadPoolExecutor(max_workers=5)`) and do not block the main loop of the policy center.

#### Two Recovery Policies

**EngineFastRecoveryStrategy (general engine recovery orchestration)**

The common layer handles scheduling pause, full-DP real-time verification, unified request_id, concurrent delivery, and polling; the planner selects `HbmUceRecoveryStrategy`, `TokenReinferenceStrategy`, or `GenericFastRecoveryStrategy` based on hardware evidence. HBM has only one abort retry and clears codes even on failure; token_reinference and no-fault-code fast recovery fully reuse two-round recovery (no abort → abort after explicit failure) without clearing codes; on failure it falls back to relaunch, and if relaunch fails or recurrence occurs before stabilization, reconfiguration is performed.

A new `enable_fast_recovery` master switch (disabled by default) and three independent branch switches `enable_hbm_uce_recovery`, `enable_token_reinference`, and `enable_no_fault_code_recovery` are added. Classification follows severe-fault-first priority, HBM > Lingqu > no-fault-code fast recovery, ordinary alarms do not block fast recovery, and late-arriving hardware is re-verified during execution. The complete trigger and finish-up matrix is described in the [Fault Tolerance Design Document](../../../zh/design/fault_tolerance/overview.md).

**ScaleP2DStrategy (scale P2D / reduce P, keep D)**

- Trigger conditions: L4/L5/L6 fault + `enable_scale_p2d = true` + Decode role.
- Behavior: releases one Prefill node → uses the released node to start a new Decode instance → Coordinator automatically degrades to SINGLE_NODE mode → restores PD disaggregation after the new Decode is ready.
- Applicable scenario: Decode instance hardware fault with no redundant nodes in the cluster.

> [!NOTE] Note
> For the detailed design of the two policies, see the [Fault Tolerance Design Document](../../../zh/design/fault_tolerance/overview.md).

### Observability: Inventory and Alarms

#### Inventory Collection

`InventoryCollector` collects all instance information from `InstanceManager` and generates structured inventory data for consumption by the northbound management platform (CCAE):

- **Instance list**: classified by role (P/D/U) and status (RUNNING/ERROR/INIT).
- **DP grouping**: displays the P-D pairing relationship, including NPU information and Server information.
- **Model status**: HEALTHY (all required role instances are running) / SUB_HEALTHY (some instances are abnormal) / UNHEALTHY (all instances of a role are missing).

Inventory data is obtained through `GET /observability/inventory` (requires `observability_enable` to be enabled).

#### Alarm Management

Alarms flow through the `AlarmStore` in-memory storage and are grouped by `source_id` (the northbound management platform identifier):

| Alarm Type | Trigger Timing | Recoverable |
|----------|----------|--------|
| InstanceExceptionAlarm | When an instance becomes abnormal/recovers | ✅ Has a clear alarm (is_cleared) |
| CoordinatorExceptionAlarm | When all instances of a role are missing | ✅ Has a clear alarm |
| PrecisionIssueAlarm | Precision anomaly | Triggers auto-recovery (requires `precision_auto_recovery_enabled`) |

Alarms can be reported externally through `POST /observability/add_alarm` and queried through `GET /observability/alarms?source_id=xxx`.

> [!NOTE] Note
> `GET /observability/metrics` is deprecated and will be removed in a later version. Instead, directly access the Coordinator's `GET /metrics?type={type}&role={role}` interface. For the Coordinator's address and port, see [Metrics Interfaces](../../user_guide/api/metrics_interfaces.md#interface-format).

## Development Extension Guide

### Adding an Observer

Inherit the `Observer` abstract class to listen for instance lifecycle events:

```python
from motor.controller.core import Observer, ObserverEvent
from motor.common.resources import ReadOnlyInstance

class MyObserver(Observer):
    def update(self, instance: ReadOnlyInstance, event: ObserverEvent) -> None:
        if event == ObserverEvent.INSTANCE_READY:
            # Instance is ready; custom logic can be executed here.
            self._on_instance_ready(instance)
        elif event == ObserverEvent.INSTANCE_SEPARATED:
            # Instance is isolated.
            self._on_instance_separated(instance)
        elif event == ObserverEvent.INSTANCE_REMOVED:
            # Instance is deleted.
            self._on_instance_removed(instance)

    def _on_instance_ready(self, instance: ReadOnlyInstance) -> None:
        # Implement custom logic.
        pass
```

**Registration steps**

1. Add the module name to the `observers_list` collection in `motor/controller/main.py`.
2. Create the module instance in `init_all_modules()` and `attach` it to `InstanceManager`.
3. If independent thread and lifecycle management are required, implement the `start()`, `stop()`, `is_alive()`, and `update_config()` methods.

**Available events** (`ObserverEvent` enum)

| Event | Meaning | Trigger timing |
|------|------|----------|
| INSTANCE_INITIAL | The instance joins InstanceManager for the first time | Assembly completed, `add_instance()` |
| INSTANCE_READY | The instance is ready | INITIAL/INACTIVE → ACTIVE |
| INSTANCE_SEPARATED | The instance is isolated | ACTIVE → INACTIVE (abnormal/isolation) |
| INSTANCE_REMOVED | The instance is deleted | Heartbeat timeout persists, entering DELETED |
| INSTANCE_PAUSED | The instance is paused | PreStop / mixed PAUSED detection |
| INSTANCE_RESUMED | The instance is recovered | PAUSED → ACTIVE |

### Adding a Fault Recovery Policy

Inherit from `StrategyBase` and implement the core logic of the policy:

```python
from motor.controller.fault_tolerance.strategy import StrategyBase
from motor.config.controller import ControllerConfig

class MyRecoveryStrategy(StrategyBase):
    def __init__(self, instance_id: int, config: ControllerConfig):
        super().__init__()
        self.instance_id = instance_id
        self.config = config

    def execute(self, instance_id: int) -> None:
        """Execute the policy. FaultManager invokes it asynchronously through ThreadPoolExecutor."""
        # 1. Execute the recovery logic.
        # 2. Wait for recovery completion or timeout.
        # 3. Set _is_finished = True to notify policy completion.
        with self._lock:
            self._is_finished = True

    def stop(self) -> None:
        """Called when the policy is switched. Set the event to notify execute to exit."""
        self.event.set()
```

**Registration steps**

1. Implement the policy factory function in `motor/controller/fault_tolerance/strategy/strategy.py`.
2. Return your policy class in the factory function for the corresponding fault level.

```python
# Example: Register a new policy in level2_strategy
def level2_strategy(fault_code: int, instance_id: int, config: ControllerConfig) -> type[StrategyBase] | None:
    # Allowlist check
    if fault_code in YOUR_FAULT_CODES:
        from motor.controller.fault_tolerance.strategy import MyRecoveryStrategy
        return MyRecoveryStrategy

    # No-fault-code fast recovery is selected by recovery_planner based on the software status of all DPs.
    return None
```

**Policy lifecycle**

- **Creation**: FaultManager instantiates the policy in `_process_instance_strategy()` based on the fault level + fault code.
- **Execution**: Executed asynchronously through `ThreadPoolExecutor.submit()`.
- **Serial execution**: No preemption occurs before the current policy completes; new fault evidence is retained and re-planned after completion.
- **Completion**: `is_finished()` returns True → clear the software fault → re-evaluate the fault level.

### Implementing Module Hot Update

If a newly added module needs to respond to configuration changes, implement the `update_config()` method:

```python
def update_config(self, config: ControllerConfig) -> None:
    """Configuration hot update callback"""
    with self.config_lock:
        # Update the configuration fields that the module cares about
        self.my_interval = config.my_config.my_interval
        logger.info("MyModule configuration updated")
```

**Hot update chain**

```text
ConfigWatcher detects a configuration file change
      │
      ▼
main.on_config_updated()
      │
      ├─► Check whether the FaultManager enable/disable status has changed
      │   (enable_fault_tolerance switchover)
      │
      └─► Iterate over modules.items():
            └─ module.update_config(config)
```

> [!NOTE] Note
> The runtime configuration of `ControllerAPI` (port, TLS) does not support hot update and requires a Pod restart to take effect. All other modules support hot update.

### Adding API Routes

**Main API routes** (added in `ControllerAPI._create_app()`):

```python
app.add_api_route("/controller/my_endpoint", self._my_handler, methods=["POST"])

async def _my_handler(self, request: Request) -> dict:
    body = await request.json()
    # Implement the handler logic.
    return {"result": "success"}
```

**Observability API routes**

Added in `ControllerAPI._create_observability_app()`:

```python
app.add_api_route("/observability/my_metrics", self._my_metrics, methods=["GET"])

@observability_enabled_required  # Automatically check the observability_enable switch.
async def _my_metrics(self, request: Request):
    ...
```

**Probe interface conventions**

- `GET /startup`: startup probe, returns `{"message": "Controller startup"}`.
- `GET /readiness`: readiness probe, checks `is_alive()` of all modules + active-standby role.
- `GET /liveness`: liveness probe, checks the overall health status.

## Code Navigation

### Key Files

| File | Description |
|------|------|
| motor/controller/main.py | Entry point: module initialization, main loop, active-standby callbacks |
| motor/controller/core/instance_manager.py | Instance manager: state machine, heartbeat, isolation/recovery, persistence |
| motor/controller/core/instance_assembler.py | Instance assembler: registration, assembly, delivery of StartCmd |
| motor/controller/core/event_pusher.py | Event pusher: instance changes → Coordinator |
| motor/controller/core/observer.py | Observer abstract base class + ObserverEvent enumeration |
| motor/controller/core/recovery_service.py | Unified termination recovery helper functions |
| motor/controller/fault_tolerance/fault_manager.py | Fault manager: fault evaluation, policy scheduling |
| motor/controller/fault_tolerance/fault_types.py | Fault type definitions: level, classification, metadata model |
| motor/controller/fault_tolerance/strategy/strategy.py | StrategyBase + level-to-policy mapping |
| motor/controller/fault_tolerance/strategy/scale_p2d.py | Scale P2D (reduce P, keep D) policy |
| motor/controller/fault_tolerance/strategy/fast_recovery.py | Engine fast recovery common orchestration and three recovery branches |
| motor/controller/fault_tolerance/k8s/resource_monitor.py | K8s ConfigMap + Node dual Watch |
| motor/controller/observability/observability.py | Observability facade |
| motor/controller/observability/inventory/inventory_collector.py | Inventory collection |
| motor/controller/observability/alarm/alarm_store.py | Alarm storage |
| motor/controller/api_server/controller_api.py | HTTP API service |
| motor/common/standby/standby_manager.py | Active-standby management (common module) |
| motor/config/controller.py | ControllerConfig definition |

### Related Documents

- [MindIE Motor System Architecture](../../architecture.md)
- [Fault Tolerance Design Document](../../../zh/design/fault_tolerance/overview.md)
- [FaultManager Detailed Design](../../../zh/design/fault_tolerance/fault_manager.md)
- [Scale P2D Design Document](../../../zh/design/fault_tolerance/scale_p2d.md)
- [PD Disaggregation Feature Description](../../../zh/design/pd_disaggregation.md)
- [Configuration Reference: motor_controller_config](../../user_guide/configuration/config_reference.md)
