# Faulty Engine Relaunch

## Feature Introduction

Faulty engine relaunch (`engine_relaunch`) automatically relaunches the inference engine in the original container when the engine process exits or a health check fails, restoring the instance's inference capability. This feature is enabled by default and reuses the existing instance resources and startup configuration, without reallocating nodes or creating Pods.

Compared with [instance rescheduling](./instance_rescheduling.md), faulty engine relaunch prioritizes restoring the original instance, whereas instance rescheduling restores service by reclaiming the faulty Pod and reallocating resources. For failures such as node disconnection or hardware unavailability that cannot be recovered within the original container, combine with instance rescheduling.

The two features can be distinguished by the identifier changes before and after recovery:

| Identifier change | Corresponding feature |
| --- | --- |
| `job_name` unchanged, `instance_id` unchanged | Faulty engine relaunch (this feature) |
| `instance_id` changed | [Instance rescheduling](./instance_rescheduling.md) |

### Working Principle

1. NodeManager continuously monitors the engine process and health status, and reports anomalies to Controller. After confirming that the instance is abnormal, Controller marks it as INACTIVE and notifies Coordinator to remove the instance so that new requests are no longer scheduled to it. During relaunch and model loading, the instance remains INACTIVE; after the engine recovers, it automatically returns to ACTIVE and rejoins the scheduling pool.
2. Controller selects a recovery strategy based on the fault type. After entering the faulty engine relaunch process, it first confirms that all NodeManagers in the instance are reachable, then sends the engine relaunch command to all NodeManagers and coordinates recovery by instance.
3. NodeManager uses the saved startup parameters to stop and relaunch the engine in the original container. While waiting for the engine to restart and the model to load, it postpones the container exit triggered by the engine anomaly.
4. After the engine is ready again, NodeManager resumes normal heartbeats; once the instance meets the health conditions, it returns to `ACTIVE` and is republished by Controller to Coordinator to resume request scheduling.
5. If the engine relaunch command fails to be delivered, waiting times out, or NodeManager loses contact, the subsequent recovery strategy is entered. Container-level recovery depends on external restart management; when resources need to be reallocated, Kubernetes and MindCluster handle the instance rescheduling.

> [!NOTE] Note
> Completion of the engine relaunch strategy does not mean that model loading is complete. Use the instance returning to `ACTIVE`, rejoining the scheduling pool, and inference requests succeeding as the criteria for completed recovery.

### Constraints and Limitations

- The original container and its NodeManager must be reachable, and the model weights, startup configuration, and compute resources must still be available. Persistent configuration errors, insufficient resources, or hardware faults cannot be resolved by engine relaunch alone.
- For multi-node instances, engine relaunch is coordinated by instance, and the recovery time depends on fault detection, command delivery, and model loading; no fixed recovery duration is guaranteed.
- Engine relaunch interrupts the requests being processed by the faulty engine. To transfer the affected requests to other healthy instances, combine with [request rescheduling](./request_rescheduler.md) and reserve healthy instances of the same role.
- Both Docker and Kubernetes deployments support faulty engine relaunch. In Kubernetes environments, external container restart management is enabled by default. In standalone Docker deployments it is disabled by default; after engine relaunch fails, Pod re-creation cannot be relied on as a fallback, so external restart management or manual recovery must be configured.

## Feature Usage

### Configuration

After the service is deployed using the deployment method provided by Motor, this feature takes effect with the default configuration and requires no additional enabling. For custom configuration, check whether the following parameters are overridden:

| Component | Parameter | Default | Description |
| --- | --- | --- | --- |
| Controller | `fault_tolerance_config.enable_fault_tolerance` | `true` | Enables fault handling |
| Controller | `fault_tolerance_config.enable_engine_relaunch` | `true` | Allows the fault strategy to select faulty engine relaunch |
| Controller | `fault_tolerance_config.engine_relaunch_complete_timeout_sec` | `600` | Waiting budget for the faulty engine relaunch strategy, in seconds; does not represent a service recovery time commitment |
| NodeManager | `fault_tolerance_config.enable_engine_relaunch` | `true` | Works with faulty engine relaunch to postpone container exit while waiting for recovery |
| NodeManager | `fault_tolerance_config.container_restart_managed` | Auto-detected | When unspecified, external container restart management is enabled in Kubernetes Pods and disabled in standalone Docker deployments |

Controller parameters are in `motor_controller_config` of `user_config.json`. NodeManager parameters are in `motor_nodemanger_config` of the corresponding engine configuration; defaults are used when not configured. For other parameters, see [configuration parameter reference](../../configuration/config_reference.md).

### Verifying the Feature

Verification is recommended in a test environment with redundant instances to avoid affecting business requests.

1. Confirm that the instance is `ACTIVE`, inference requests are normal, and record `job_name`, `instance_id`, and the container or Pod where the instance is located.
2. In the test environment, simulate the inference engine process exiting while keeping NodeManager running, and observe the fault reporting and faulty engine relaunch process in the Controller and NodeManager logs.
3. Confirm that the engine process restarts in the original container and that both `job_name` and `instance_id` remain unchanged; in Kubernetes deployments, also check the Pod UID and container restart count to distinguish faulty engine relaunch from container re-creation.
4. Wait for model loading to complete, confirm that the instance returns to `ACTIVE` and rejoins the scheduling pool, and verify service recovery through inference requests.

If it does not recover, first check NodeManager connectivity, engine startup logs, and model and resource availability, and then confirm the deployment conditions for external restart management and [instance rescheduling](./instance_rescheduling.md).
