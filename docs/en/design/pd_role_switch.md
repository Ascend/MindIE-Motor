# In-Place PD Role Switching Design Document

For the Docker-only multi-container deployment scenario, MindIE Motor provides a control-plane-based **in-place PD role switch** capability: with the **total Pod count unchanged** (unequal P/D per-instance Pod counts allowed, satisfying `Delta P x p_pod_num + Delta D x d_pod_num = 0`), **without restarting `NodeManager`**, and **without rebuilding or restarting containers**, the Prefill/Decode instance ratio of the cluster is manually adjusted through the synchronous O&M interface `POST /controller/pd_switch` (for example, `2P2D -> 1P3D` or `1P3D -> 2P2D`).

This document explains the feature's applicability boundaries, overall interaction sequence, key architecture decisions, and interface contracts.

---

## 1. Background and Design Goals

In the Docker-only multi-container deployment mode (each instance consists of one or more standalone inference containers, with a resident `NodeManager` inside), there is no Kubernetes Pod orchestration or rebuild controller. When the online business request characteristics change significantly (for example, long-input-dominated becoming long-output-dominated), O&M personnel need to convert some surplus-role instances in place into the other role, to rebalance the Prefill/Decode compute ratio.

**Core design goals:**

1. **Zero container intrusion**: no Docker container restart/rebuild, no restart of the in-container resident `NodeManager` process; only the engine subprocesses and control-plane state are managed.
2. **Precise, controllable ratio**: after the operator submits the target `(p_instances_num, d_instances_num)`, it converges deterministically to the target ratio under the total-instance-equality and topology-symmetry constraints.
3. **Smooth switchover, avoiding traffic/state contamination**: stop dispatching new requests to the instances to switch before the switch and briefly wait for in-flight requests to drain; block misre-registration and misrestarts during the switch; strictly isolate the old and new instances.
4. **Simple O&M semantics**: synchronous invocation + method-level mutex + multi-instance parallel advancement; on a single-instance failure, no complex automatic rollback is attempted — the per-instance success/failure details are returned faithfully for troubleshooting or re-submission.

---

## 2. Scope and Precondition Constraints

The feature runs explicit fail-fast validation at the control-plane entry, allowing the switch only when all the following constraints are satisfied:

| Dimension | Constraint | Rationale |
|---|---|---|
| Deployment mode | `deploy_mode != "single_container"` and `motor_deploy_config.container_restart_managed != true` | The `single_container` mode has multiple instances sharing an in-process offset system with ports divided by static index, which does not support in-place mixed switching; `container_restart_managed=true` means the container is rebuilt by an external supervisor on exit, conflicting with the "in-place switch, no rollback on failure" semantics |
| Complete role configuration | `user_config.json` contains both `motor_engine_prefill_config` and `motor_engine_decode_config` | The `NodeManager` needs to read the target role's engine and parallelism parameters when reloading the configuration in place |
| Instance spec and Pod conservation | `p_pod_npu_num == d_pod_npu_num > 0`; `single_p_instance_pod_num != single_d_instance_pod_num` is allowed, but the total Pod count conservation $\Delta P \times p\_pod\_num + \Delta D \times d\_pod\_num = 0$ must hold, and both target P/D instance counts must be $\ge 1$ | Equal per-Pod card counts allow container reuse; with unequal Pod counts, the source instances' Pod pools are released and regrouped per the target instances' Pod counts, assigning new `target_job_name` for many-to-one merges or one-to-many splits |
| Cluster health | The P/D instances counted toward the ratio must be `ACTIVE` (non-`ACTIVE` instances are not counted); an unreachable target `NodeManager` makes that instance fail and return an error | Non-`ACTIVE` instances do not participate in the ratio computation; unreachable nodes fail at the RPC stage rather than the pre-check |

> [!NOTE]
>
> This feature is designed for **Docker-only multi-container deployment**; in K8s environments, the upper-layer orchestrator should adjust replicas. However, the control-plane entry **no longer** blocks based on the `KUBERNETES_SERVICE_HOST` / `POD_NAMESPACE` environment variables (measured to be unreliable in some environments); whether a switch is allowed is decided solely by the criteria from `user_config.json` in the table above.

---

## 3. Architecture Interaction and State Sequence

The whole switch is orchestrated synchronously by the Controller's `PDSwitchManager`, executing concurrently over all instances to switch through a `ThreadPoolExecutor`, with the in-instance node operations also issued concurrently.

```mermaid
sequenceDiagram
    autonumber
    actor Operator as O&M caller
    participant Ctrl as "Controller (PDSwitchManager)"
    participant IM as "Controller (InstanceManager / InstanceAssembler)"
    participant Coord as Coordinator
    participant NM as "NodeManager (Daemon / Heartbeat)"

    Operator->>Ctrl: "POST /controller/pd_switch {p_instances_num, d_instances_num, drain_timeout_sec}"
    Ctrl->>Ctrl: "Acquire the method mutex + validate Docker-only / per-Pod NPU equality / Pod conservation (ACTIVE base)"

    rect rgb(245, 248, 255)
        Note over Ctrl,NM: Phase 1: traffic isolation and in-flight request draining
        Ctrl->>NM: "POST /node-manager/pause"
        NM-->>Ctrl: "200 OK (endpoints set to PAUSED)"
        Ctrl->>IM: "pause_instance(old_id) -> INSTANCE_PAUSED"
        IM->>Coord: "POST /instances/refresh (PAUSE)"
        opt drain_timeout_sec > 0
            Ctrl->>NM: "POST /node-manager/drain {timeout_sec}"
            NM->>NM: "Poll the local /metrics (waiting+running == 0 or timeout)"
            NM-->>Ctrl: "200 OK {drained, remaining_requests}"
        end
    end

    rect rgb(255, 248, 240)
        Note over Ctrl,NM: Phase 2: remove the old instance, freeze the heartbeat, stop the old processes, reload in place and re-register
        Ctrl->>IM: "remove_instance(old_id) -> INSTANCE_REMOVED"
        IM->>Coord: "POST /instances/refresh (DEL)"
        Ctrl->>NM: "POST /node-manager/switch-role {target_role}"
        NM->>NM: "1. freeze_heartbeat + pause EngineFt"
        NM->>NM: "2. NativeEngineService.stop() stops the old engine process group"
        NM->>NM: "3. Refresh ROLE/env in memory only, rebuild the role config from the in-memory user_config and reuse the original ports"
        NM->>NM: "4. Refresh Daemon/EngineFt/RegisterManager/HeartbeatManager"
        NM->>IM: "5. POST /controller/register (native registration reused)"
        NM-->>Ctrl: "200 OK {status, role}"
    end

    Ctrl-->>Operator: "200 / 500 returns each new instance {job_name, old_instance_ids, from_role, to_role, success, error}"

    rect rgb(240, 255, 245)
        Note over IM,NM: Phase 3 (asynchronous background): the native InstanceAssembler assembles the new instance, issues start and restores the heartbeat
        IM->>IM: "InstanceAssembler gathers the nodes, assigns a new id, add_instance(INITIAL)"
        IM->>NM: "POST /node-manager/start (StartCmdMsg)"
        NM->>NM: "pull_engine(new role) + update_endpoint + unfreeze_heartbeat"
        NM-->>IM: "200 OK {}"
    end

    Note over NM,Coord: Asynchronous background loading: INITIAL heartbeat -> NORMAL when ready -> ACTIVE -> Coordinator ADD
```

---

## 4. Key Architecture Decisions and Design Trade-offs

### 4.1 Why the NodeManager Must Freeze the Heartbeat and State Probing

If only the Controller removed the old instance without freezing the `NodeManager` heartbeat, during the window of stopping the old processes and reloading the configuration:

- The old `instance_id` heartbeat reported by `HeartbeatManager` would be rejected by the Controller with `503`, triggering the `NodeManager`'s automatic `_reregister()`, which would reassemble the instance into the cluster with the **old role** (ghost revival).
- State probing while the engine processes are stopped would produce invalid `ABNORMAL` counts, triggering false heartbeat-arbitration reports or false faults from `EngineFtManager`.

Therefore, the first step of `switch_role` simultaneously freezes the heartbeat reporting/probing (`_heartbeat_frozen`) and pauses the old `EngineFtManager` polling: during the freeze, state probing returns directly, `HeartbeatManager` produces no `ABNORMAL` status, and the heartbeat arbitration sees no abnormal endpoints; `apply_role_switch_config` then clears the old endpoints and increments `_endpoints_generation`, resetting the arbitration counts. Only after Phase 3 receives the new instance's `StartCmdMsg` and calls `update_endpoint(start_msg)` does it execute `unfreeze_heartbeat()` within `/node-manager/start`.

In addition, when `HeartbeatManager` receives a 503, if the heartbeat is frozen or all endpoints are `PAUSED`, it only logs and no longer triggers `_reregister()`: during the switch flow, the Controller removes the old instance first and issues `switch-role` second, and this judgment eliminates the ghost-revival path of the old role being reassembled within the "after removal, before freeze" window.

### 4.2 Why the Isolation-Drain Order Is `NM.pause` -> `IM.pause_instance` -> `NM.drain`

1. **`NM.pause` before `IM.pause_instance`**: the Controller state machine has the `(PAUSED, INSTANCE_NORMAL) -> ACTIVE` transition. Setting all endpoints to `PAUSED` on the `NodeManager` side first, then having the Controller mark the instance `PAUSED` and push `PAUSE` to the Coordinator, ensures the transitional heartbeats still carry `PAUSED` and do not accidentally switch the instance back to `ACTIVE`.
2. **Reusing `/metrics` for the local short-duration drain**: Docker-only deployment has no Kubernetes `PreStop` hooks. The `NodeManager` directly reuses the existing local `metrics_target` and the engine probe `tls_config`, polling the same Prometheus metric names as `prestop.py` (for vLLM, `vllm:num_requests_waiting + vllm:num_requests_running`; for SGLang, `sglang:num_waiting_reqs + sglang:num_running_reqs`) to wait for in-flight requests to complete or pass through on timeout — no engine TLS/metric parsing logic is introduced into the Controller, and the caller can pass `drain_timeout_sec=0` to skip the wait.

### 4.3 Why `remove_instance(old_id)` First, Then the NodeManager Re-registers

Before calling the `NodeManager`'s `/node-manager/switch-role`, the Controller first executes `InstanceManager.remove_instance(old_id)` and pushes the Coordinator `DEL`:

- After the `NodeManager` stops the old engine and reloads the new role configuration, it directly reuses the native `RegisterManager.post_register_msg()` to send `POST /controller/register` to the Controller;
- Since the old instance was removed from `InstanceManager`, `InstanceAssembler._eval_register_status(job_name)` returns `NOT_REGISTERED`, directly reusing the cold-start assembly pipeline (assigning a new `instance_id`, waiting for all multi-node nodes, issuing the `StartCmdMsg`), without maintaining a second switch-assembly logic.

### 4.4 Why Assign a New Incrementing `instance_id` and Reassign `job_name`

The switch does not rebuild the containers, but the control plane **reassigns the `job_name`** for the switched instances (`<role>-sw-<8-digit random hexadecimal>`), and the `InstanceAssembler` assigns **new incrementing `instance_id`s**, executing **`DEL` of the old ID first, then `ADD` of the new ID**:

- **Unified naming for many-to-one merges and one-to-many splits**: with unequal Pod counts, regrouping across old instances means a new instance may consist of Pods from multiple old instances with no naturally inheritable name; uniformly assigning new names lets the symmetric and asymmetric scenarios share the same registration flow.
- **Avoiding name collisions**: the random suffix never collides with historical instance names, assembly temporaries, or concurrent registrations; after the switch, the old names disappear from the Controller / Coordinator, with no "same-name overwrite".
- **Avoiding `409` and role conflicts**: the Coordinator rejects duplicate registrations with the same ID, and the `EventPusher`'s protection for `live_id > removed_id` depends on the new instance having a larger `instance_id` to prevent a late `DEL` from mistakenly deleting the new instance.
- **Isolating shared state tables**: the Coordinator's scheduling hot path (`kv_usage`, DP statistics, circuit breakers, session affinity maps, etc.) is keyed by `instance_id`; reissuing a new ID guarantees the new role builds state from zero after the switch, with zero residual crosstalk.

> [!NOTE]
> The `job_name` changes on every switch with a random suffix; O&M scripts, log searches, and monitoring integrations should key on the `instance_id` or the latest `job_name` returned by the interface, and must not assume the name is stable across switches.

### 4.5 Why Reuse the Original Container Ports and Do Not Rewrite the On-Disk `env.json`

- **Port reuse (avoidance among multi-engine containers on the same host)**: when deploying multiple containers on the host network sharing an IP, the deployment tool injects conflict-staggered `node_manager_port`, `base_port`, `kv_port`, and `dp_rpc_port` only for the container's initial role configuration section (via `--base-port`, `--kv-port`, `--data-parallel-rpc-port`); the other role's section may keep the defaults. `Daemon.switch_role` captures the container's currently effective ports before reloading the new role's `NodeManagerConfig` and restores them after the reload (also passing through `kv_port` and `dp_rpc_port` via `NativeEngineService.reconfigure()`), mechanically avoiding port collisions after a same-host switch.

> [!NOTE]
> When the target role's per-container `endpoint_num` is less than or equal to the original role's, the reused `base_port` range falls entirely within the originally allocated range; if the target role's `endpoint_num` is strictly larger and same-host containers have adjacent port layouts, ensure the newly added high ports are not occupied by neighboring containers.

- **Environment variables take effect in memory only**: the `Daemon` read-only reads `env.json` (when it exists) to remove the old role's specific variables and inject the target role's `motor_engine_{target_role}_env` into the current process's `os.environ` (newly started engine subprocesses inherit this environment), **without rewriting the on-disk `env.json`**, to avoid mutual overwriting and contamination when multiple containers share the same host configuration mount directory.

### 4.6 Why Synchronous Calls, a Simple Method Lock, and No Rollback

`POST /controller/pd_switch` is positioned as a low-frequency O&M management interface:

- **Synchronous structured results**: it executes synchronously until all target `NodeManager`s have stopped the old engines, reloaded the configurations, and successfully triggered the native `/controller/register` to the Controller (the subsequent `InstanceAssembler` assembles asynchronously and issues `/node-manager/start`; engine model loading and readiness complete `INITIAL -> ACTIVE` through normal heartbeats and push the Coordinator `ADD`, observed through the existing `GET /instances`), avoiding an asynchronous task state machine and polling interface.
- **Method-level mutual exclusion**: `PDSwitchManager` uses a non-blocking mutex against concurrent re-entry; a conflict returns HTTP `409` directly. `Daemon.switch_role` only checks whether an engine restart is in progress and likewise returns `409` on conflict.
- **Parallel execution, fail-fast without rollback**: when multiple instances must be switched, they switch concurrently through the thread pool; any instance failure is caught directly and faithfully marked `success: false` with the specific `error` in the response, without complex automatic rollback, keeping the failure scene clear and troubleshooting direct.

---

## 5. Interface Contracts

### 5.1 Controller: `POST /controller/pd_switch`

- **Request body (`PDSwitchMsg`)**:

  ```json
  {
    "p_instances_num": 1,
    "d_instances_num": 3,
    "drain_timeout_sec": 15.0
  }
  ```

  - `p_instances_num` / `d_instances_num`: `int >= 1`; both must satisfy the total Pod conservation `Delta P x p_pod_num + Delta D x d_pod_num = 0` (the original instance counts use the `ACTIVE` instances as the base).
  - `drain_timeout_sec`: `float`, range `[0.0, 300.0]`, default `15.0`; pass `0` to skip draining in-flight requests and stop the processes directly.

- **HTTP status codes and response semantics**:

  - `200 OK`: all target instances successfully stopped the old engines, reloaded the roles, and triggered the native registration (or the target ratio is already satisfied), returning `data.status = "succeeded"` and the `data.instances` list (one entry per new instance: `job_name`, `old_instance_ids`, `from_role`, `to_role`, `success`, `error`).
  - `400 Bad Request`: invalid request parameters, or the environment/topology violates the Docker-only, per-Pod NPU equality, or total Pod conservation constraints.
  - `409 Conflict`: a switch task is already running, or a target instance has no registered `NodeManager`.
  - `500 Internal Server Error`: some or all instances failed in the execution phase; `data.status` is `"partial_failed"` or `"failed"`, and `data.instances[]` keeps each instance's `old_instance_ids`, `success`, and `error`; surplus Pods that cannot form a complete target instance are returned as failed entries with an empty `job_name`.
  - `503 Service Unavailable`: active/standby mode is on and the current Controller is standby.

### 5.2 NodeManager Internal Interfaces

- `POST /node-manager/drain`: request body `{ "timeout_sec": 15.0 }` (empty body supported, defaulting to 15s), returning `{ "drained": bool, "remaining_requests": int | null }`.
- `POST /node-manager/switch-role`: request body `{ "target_role": "prefill" | "decode", "target_job_name": "<*optional, the instance name after the switch*>", "target_dp_rpc_port": <optional, the group-aligned DP RPC port> }`; without `target_job_name`, the current `job_name` is kept, and when passed, the process environment `ROLE` / `JOB_NAME` is updated along with the reloaded configuration; for multi-Pod target instances, the Controller first switches the group's first node to retrieve its `dp_rpc_port`, then aligns the rest of the group's nodes uniformly through `target_dp_rpc_port`, avoiding inconsistent cross-Pod DP connection ports. It stops the old engine, reloads the role configuration in place, and triggers the native registration, returning `{ "status": "ok", "role": "...", "job_name": "...", "dp_rpc_port": int | null }` on success; an invalid target role returns `400`, and a conflict with a concurrent engine restart returns `409`.
