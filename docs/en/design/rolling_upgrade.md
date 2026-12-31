# Motor Rolling Upgrade

## 1. Feature Overview

Motor upgrades the Controller, Coordinator, Prefill, and Decode images in Kubernetes through a unified entry, supporting
`multi_deployment` and `infer_service_set` with a single InferService. The upgrade keeps the original production entry, and the
instance counts, deployment mode, and business configuration stay the same. P/D upgrades have traffic received by another role in colocation mode, and the Coordinator replacement needs one additionally schedulable replica.

The upgrade runs in the order **Controller -> Coordinator -> D -> P**, upgrading only the components whose images changed. Each phase must pass verification before the next.

In `infer_service_set` mode, the upgrader locates the InferServiceSet through the workload ownership chain
and updates images by role name and container name. The patch validates resource versions and waits for InstanceSet synchronization before replacing the workloads. Automatic scaling of the involved roles is disabled during the upgrade.
The upgrade involves the new control plane managing the original P/D and the new D coexisting with the original P; the target version should cover the compatibility of these combinations.

## 2. Usage

Initiate the full upgrade with `deploy.py --rolling-upgrade`, or upgrade a component alone with a component command. The target configuration's `job_id`, deployment mode, and instance counts must match the current cluster.
The user changes the P, D, Controller, or Coordinator images to upgrade in `user_config.json`. The upgrader compares the current and target images,
executes the components with changes, and skips components already on the target image.

Component commands apply only the selected component's target image. Engine commands process the roles with changed images in the order D -> P.

<!-- TODO: add the compatibility scope and verification for long-term mixed-version operation after component-wise upgrades. -->

```bash
python3 examples/deployer/deploy.py \
  --config_dir /path/to/new-config \
  --rolling-upgrade \
  --drain-timeout 600
```

| Parameter | Required | Description |
|---|---|---|
| `--config_dir` | Yes | The directory containing the target `user_config.json` and environment configuration |
| `--rolling-upgrade` | One of four | Initiates the full upgrade in the order Controller -> Coordinator -> D -> P |
| `--upgrade-controller` | One of four | Upgrades the Controller alone |
| `--upgrade-coordinator` | One of four | Upgrades the Coordinator alone |
| `--upgrade-engine` | One of four | Upgrades the P/D inference engines |
| `--drain-timeout` | No | The wait cap for draining each P/D batch, default 600 seconds |
| `--skip-check` | As needed | Explicitly accepts the deployment security pre-check warnings and continues |

The four upgrade options are mutually exclusive and must not be combined with `--dry-run`, `--update_config`, `--update_instance_num`, or
`--update_scaling_policy`.

Run the upgrade script inside the Kubernetes cluster, allowing it to access the target Pod IPs and the production Services. Management requests use the management port from the configuration,
and inference verification accesses the target Pods or the production Services per the scenario. With TLS or a management API Key enabled, the credential files must be readable from the script environment,
with relative paths resolved against the directory of `user_config.json`. The TLS certificates must cover the actually accessed Pod IPs or Service IPs, and the private key password file is plaintext.
The account running the upgrade needs the permissions to query Pods, manage the target workloads and Service routing, and read and update the Motor ConfigMap.

## 3. Component Upgrade Flow

### 3.1 Controller

The original Deployment is replaced with `Recreate`. During this, the Coordinator keeps the existing instance view and P/D keeps inferring.
Single-replica and ETCD active/standby both keep the original replica counts and configuration, and the active/standby group resumes the original leader election. The upgrader confirms the new Controller
manages the original P/D instances again and that the liveness probes of the new replica pass.
The InferServiceSet mode reuses the same Deployment replacement flow after the InstanceSet syncs the image.

### 3.2 Coordinator

When the template requires Coordinators on different nodes, the upgrade needs extra schedulable nodes. With node query permissions, the upgrader checks whether a ready node remains unoccupied by the same group's replicas.
The running Pods of the same service must share the same image, matching the Deployment template. The source Pods must have `preStop` and a termination grace period of at least 600 seconds.
The readiness probe scripts are synchronized before the upgrade. The probe uses `/readiness` returning HTTP 200 as the ready condition. The new version may join the production Service before finishing the P/D sync, in which case inference requests may fail. The management Service keeps
`publishNotReadyAddresses: true` so the Controller can sync instances before the new version is ready.

| Scenario | Handover |
| --- | --- |
| Single replica, resident dual-active | The original Deployment uses `RollingUpdate` with `maxSurge: 1` and `maxUnavailable: 0`. After the new version stays Ready for 15 seconds, Kubernetes progressively retires the old replica. |
| ETCD active/standby | The temporary replica disables the election, joins the production Service after finishing the instance sync, and the original group is removed after inference verification. The original group, after traffic removal, is updated in parallel on the original Deployment with one master and one standby using `maxSurge: 2` and `maxUnavailable: 2`. The new master is removed after inference verification through the production entry, and the temporary replica is deleted. |

The native update sequence of the single replica and dual-active is as follows. `minReadySeconds` determines the Deployment availability, while actual traffic is verified through the production entry.

```text
Update Deployment -> new Pod syncs P/D and becomes Ready
  ├─ The production Service adds the new version's backend
  └─ New Pod stays Ready for 15 seconds -> old Pods start terminating
     ├─ EndpointSlice removes the old endpoints
     └─ kubelet runs preStop -> sends SIGTERM after the wrap-up
```

Kubernetes triggers `preStop` when terminating a Pod. The hook calls `POST /connection-drain` on this Pod's management port;
the management process writes the drain flag and notifies the Workers to wrap up old connections. The hook polls `GET /connection-drain`
and returns after first confirming all Workers have wrapped up. Query failures or missing Worker reports keep waiting.
The hook waits 10 seconds first to allow route updates, then initiates the drain. The hook waits at most 570 seconds, within the total grace period of 600 seconds; on timeout it records the last state and continues terminating.
On an active/standby group upgrade failure, the original group's images and Service routing are restored, and the temporary replica is deleted after the original group recovers. The InferServiceSet mode reuses the handover logic above with the production Service of that resource.

### 3.3 P/D

Before the upgrade, check the P/D registration counts, `ACTIVE/available` status, per-role image consistency, and the receiving-side colocation capability of all roles to upgrade. Kubernetes pulls the images during replacement.
After the Coordinator phase completes, for each role to upgrade, in the order D, P:

1. Check the receiving-side colocation capability, remove traffic from the whole batch through the Controller, confirm each receiving Coordinator stopped dispatching new requests to the target role, and verify inference through the production entry.
2. After the target instances are `PAUSED`, wait via `GET /node-manager/drain-status` for each receiving engine's waiting and running counts to be zero three times in a row. Missing or failed metrics count as not drained; nodes with only `headless` endpoints get their metrics from the receiving endpoints in the group. On a drain timeout, a warning is logged and the replacement continues; unfinished requests may be interrupted.
3. Replace the workloads per the deployment mode. After confirming all old Pod UIDs are gone, call the Controller's instance release interface to clean up the old registrations. After the whole batch is restored to `ACTIVE/available` and verified through the production entry, move to the next phase.

| Deployment mode | Replacement |
| --- | --- |
| `multi_deployment` | Issue `Recreate` and the target image to each same-role Deployment in turn; Kubernetes rebuilds in parallel. |
| `infer_service_set` | After the InstanceSet syncs, delete the lowest-numbered Pod of each StatefulSet by UID; the Operator rebuilds it. Confirm the StatefulSet UID changed, the target image took effect, and all replicas are ready. |

After the rebuild, confirm the target image and the Pod readiness.

Controller's waiting for the instance pause and the Coordinator's traffic-removal confirmation share one confirmation budget. The actual drain is timed separately, checking the remaining time and bounding the HTTP request timeout before each metric query. Both use
`--drain-timeout`. Each batch's rebuild and traffic restoration share 1200 seconds.

## 4. Orchestration Interfaces and Failure Recovery

```text
RollingUpgradeOrchestrator
├─ ControllerUpgrade       in-place replacement and instance-management recovery verification
├─ CoordinatorUpgrade      replica replacement, traffic verification, and switch-back
└─ EngineUpgrade           batched traffic removal, draining, and replacement in the order D -> P
```

The upgrade implementation is in `examples/deployer/upgrade/`. The three components share the Kubernetes operations layer,
and `InferServiceSetClient` synchronizes the CR and waits for the Operator rebuild on that layer.

| Interface | Contract |
| --- | --- |
| `controller_workload()`, `discover_workload(instance)` | Returns an `EngineWorkload` snapshot with the original image and Pods. The InferServiceSet mode also records the role and InstanceSet identity. |
| `start_replace(workload, image)`, `wait_replaced(workload, timeout)` | Submits the replacement and waits for convergence. Errors on resource or state inconsistency; a timeout returns a wait failure. |

The main flow advances serially. P/D batches issue replacements in turn, and the workloads rebuild in parallel afterwards.
After a phase's images are verified, they are written into the corresponding service's ConfigMap, updating only `data["user_config.json"]`. On a full upgrade success, the target configuration is written;
on a component upgrade success, the selected component's target image is written.

```text
Pre-check failure -> exit
Component upgrade failure -> stop subsequent upgrades -> roll back the failed component
                              ├─ verify recovery -> save each component's actual images
                              └─ rollback failure or timeout -> report failure
```

Only the traffic-removed instances have traffic restored. Replaced instances restore their original images, and the instance registration and service status are verified. An InferServiceSet rollback must also sync the original role images. Request interruptions may occur during the rollback.
The Controller and Coordinator roll back separately. P/D share one rollback unit; on a P upgrade failure, P is restored first, then the D upgraded in this round is rolled back.
If the P recovery or traffic verification fails, stop the rollback and keep the current D. Other previously upgraded components keep their verified images.
The total rollback budget is 1800 seconds, controlled by `SIGALRM`. The Controller's single instance-recovery task has its own 1800-second cap, and recovery can be re-initiated on timeout.
