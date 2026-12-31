# Active/Standby Switchover Feature Design Document

## 1. Background and Purpose

Controller and Coordinator are both single instances in the default deployment. Once their Pod or process fails, the whole inference service becomes unavailable.

The active/standby switchover feature deploys two replicas (one active, one standby) for each component, using an ETCD distributed lock for automatic role election. When the active node fails, the standby grabs the lock automatically after the lock timeout and takes over without manual intervention, achieving high availability of the inference service.

## 2. Overall Architecture

### 2.1 ETCD Distributed Lock Election

The active/standby elections of Controller and Coordinator share the same ETCD distributed lock mechanism, implemented uniformly by `StandbyManager` (`motor/common/standby/standby_manager.py`).

**StandbyManager core design:**

- Singleton pattern (`ThreadSafeSingleton`), with the main loop running in a background thread
- The main loop runs with the period `master_standby_check_interval`:
  - **Currently Master**: calls `_renew_master_lock()` to renew the ETCD Lease; a renewal failure demotes it to Standby and invokes the `on_become_standby()` callback
  - **Currently Standby**: calls `_try_become_master()` to try to grab the lock; on success, promotes to Master and invokes the `on_become_master()` callback
- Lock grabbing uses a retry mechanism: only gives up this round after `master_lock_max_failures` consecutive failures
- On thread exit, releases the lock proactively if held (speeding up the switchover, not relying on the TTL timeout)

**Lock key isolation:**

Controller and Coordinator use independent ETCD lock keys (automatically prefixed with `/controller/` and `/coordinator/`); **the two components' elections are fully independent and do not interfere with each other**.

**Election flow:**

<p align="center">
  <img alt="Active/standby switchover architecture" src="../../../zh/imgs/standby.png" />
</p>

<p align="center"><b>Figure 1. Active/standby switchover architecture</b></p>

- **Normal case (left)**: the active component holds the ETCD lock and renews it periodically; the standby does not hold the lock and periodically tries to grab it. All business traffic is routed to the active component.
- **Active failure, standby promoted (right)**: after the active component fails, it stops renewing, and the ETCD Lease TTL timeout releases the lock automatically. The standby grabs the lock in the next check cycle, becomes the new active, and business traffic switches to it.

### 2.2 Controller Active/Standby Design

Controller's active/standby implementation is relatively simple: the StandbyManager's ETCD lock state directly determines the Controller's role, with module start/stop and HTTP middleware achieving traffic isolation.

**Roles and module lifecycle:**

```text
ETCD lock (StandbyManager)
    │
    ├─ on_become_master() -> start the business modules InstanceManager / EventPusher / FaultManager, etc.
    ├─ on_become_standby() -> stop all business modules except ControllerAPI
    │
    └─ ControllerAPI (always running)
           ├─ /readiness  ->  calls StandbyManager().is_master() directly
           ├─ /liveness   ->  always returns 200 (the process being alive is healthy)
           └─ middleware  ->  rejects all business requests as standby (returns an internal error)
```

**Design points:**

- **No middle layer for role determination**: `/readiness` queries `StandbyManager().is_master()` directly, without extra abstractions such as shared memory
- **Minimal operation as standby**: ControllerAPI keeps running to answer probes and configuration update requests, but all business modules (InstanceManager, EventPusher, FaultManager, etc.) do not start as standby, saving resources
- **Double traffic isolation**: both the `/readiness` returning 503 to have K8s remove the Service Endpoint and the HTTP middleware intercepting at the application layer — even if a request bypasses the Service and reaches the standby Pod, the middleware rejects it directly
- **Alarm reporting**: on promotion to master, reads the `should_report_event` key from ETCD to decide whether to report the `MasterToSlaveEvent`, then sets the key to `true` (ensuring a single report per fault)

### 2.3 Coordinator Active/Standby Design

The Coordinator's process model is more complex, containing the Daemon, Mgmt, and Infer process types. The active/standby design must handle cross-process role passing and health detection.

**Multiprocess architecture and role passing:**

```text
Daemon process (coordinator_daemon.py)
    │
    ├─ StandbyManager: holds the ETCD lock; role changes notify the Daemon through callbacks
    │
    └─ RoleShmHolder (role_shm_holder.py): manages the role shared memory
           byte0  : role flag (master/standby) <- written by the Daemon on role change
           byte1-8: heartbeat timestamp         <- written periodically by the heartbeat thread

Mgmt process (management_server.py)
    │
    ├─ ReadinessProbe  (probe.py): reads the shared memory -> combined judgment -> 200/503
    └─ LivenessProbe   (probe.py): reads the shared memory -> Daemon-alive judgment -> 200/503

Infer process: runs only as master, handling inference requests
```

**Role passing path:**

ETCD lock state (the StandbyManager thread in Daemon) -> callback notification -> Daemon writes shared memory byte0 -> the Mgmt process's ReadinessProbe reads the shared memory -> the `/readiness` response. **The lock holder (the StandbyManager thread in Daemon) and the probe responder (the Mgmt process) are not in the same process**; the shared memory is the bridge between them.

**The multi-dimensional `/readiness` judgment:**

The Coordinator's `/readiness` is not just "am I the master"; it jointly checks the following conditions:

| Check item | Detection | When unsatisfied |
|---|---|---|
| Is the Daemon alive | Checks in the shared memory whether the parent process is the Daemon (orphan detection) | 503 `DAEMON_EXITED` |
| Is the Daemon heartbeat fresh | Whether the shared memory byte1-8 timestamp is within the threshold | 503 `HEARTBEAT_STALE` |
| Is the role master | The role flag in shared memory byte0 | 503 `NOT_MASTER` |
| Are the required instances ready | `InstanceManager.get_required_instances_status()` | The ready field is `false` |

**`/liveness` Daemon-alive detection:**

- Detects Daemon orphans: if the Mgmt process's parent is not the Daemon, the Daemon has exited -> returns 503 -> **triggers a Pod restart**
- Detects stale Daemon heartbeats: shares the same heartbeat data with readiness
- Note: `/liveness` does not care about the Master/Standby role — a standby Coordinator returns 200 for liveness as long as the Daemon is alive, **not** triggering unnecessary Pod restarts

## 3. Active/Standby Switchover Sequence

<p align="center">
  <img alt="Active/standby switchover sequence" src="../../../zh/imgs/standby-seq.jpg" />
</p>

<p align="center"><b>Figure 2. Active/standby switchover sequence</b></p>

Sequence notes:

1. **Initial election**: Pods A and B grab the ETCD lock simultaneously; Pod B wins and becomes Master, while Pod A stays Standby.
2. **Readiness probing**: the K8s Readiness Probe periodically probes both Pods' `/readiness`. Pod B (Master) returns 200 and Pod A (Standby) returns 503. kube-proxy routes business traffic to Pod B only.
3. **Master failure**: Pod B fails and its HTTP service becomes unreachable; the K8s Readiness Probe times out or gets connection refused, removing Pod B from the Service Endpoints.
4. **Standby promotion**: after the ETCD Lease TTL timeout, the lock is released automatically. Pod A grabs the lock in the next cycle, becomes the new Master, and `/readiness` returns 200.
5. **Traffic switchover**: once the K8s Readiness Probe finds Pod A ready, it adds Pod A to the Service Endpoints; kube-proxy switches business traffic to Pod A and the service recovers.
6. **Original master recovery**: Pod B restarts after rescheduling, runs as Standby, fails to grab the lock (the new Master holds it), and waits for the next switchover as the new standby.

## 4. Key Design Decisions

**Why an ETCD distributed lock instead of K8s Leader Election?**

The project already depends on ETCD as the infrastructure for service discovery and configuration storage; the active/standby election reuses the same ETCD cluster, avoiding an extra dependency. In addition, the ETCD Lease TTL and the lock-grab interval are independently configurable, the switchover time is predictable, and the trade-off between failover speed and ETCD pressure is flexible. By contrast, K8s native Leader Election is based on annotation updates of ConfigMap/Lease resources, with coarser parameter granularity and less flexibility than operating ETCD directly.

**Why does the standby's `/readiness` return 503 instead of 404?**

The semantics of 503 Service Unavailable precisely express "temporarily unavailable" — the node is running but currently not ready to take traffic. 404 Not Found implies the endpoint does not exist, misleading O&M troubleshooting (mistaking it for a routing misconfiguration or unregistered endpoint). Both have the same K8s effect (removing the Pod from the Endpoints), but 503 expresses the standby state more accurately.

**Why does the Coordinator need Daemon + shared-memory role passing but the Controller does not?**

The Coordinator's multiprocess architecture (Daemon / Mgmt / Infer) requires decoupling the ETCD lock holder (the StandbyManager thread in Daemon) from the HTTP probe responder (the Mgmt process). The shared memory serves as the inter-process role passing channel and doubles as the Daemon heartbeat — the Mgmt process uses the heartbeat to judge whether the Daemon is alive, and can return 503 proactively to trigger a Pod restart once the Daemon crashes. The Controller is a single-process model; StandbyManager and the HTTP service are in the same process, so a direct function call gets the role, with no extra inter-process communication.
