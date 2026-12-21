# DP Domain Scale-Down

## Feature Introduction

DP Domain Scale-Down (card-reduction scale-down) is used in large-EP, multi-DP inference instances. When the NPU or engine process corresponding to some DP ranks becomes unrecoverable, Motor coordinates the surviving ranks to reduce the effective DP scale and continue serving **without restarting the entire instance**.

Motor is responsible for fault collection, the scale-down gate (FtGate), issuing FT commands to NodeManager, and updating the instance scheduling view. vLLM / vLLM-Ascend is responsible for executing rank removal, communication group reconstruction, and EPLB reallocation within the engine. The two collaborate through `/v1/fault_tolerance/apply` and `/v1/fault_tolerance/status`.

### Working Principle

1. NodeManager polls the native engine FT status and reports hardware/software faults in combination with the MindCluster ConfigMap and node status; the Controller FaultManager aggregates the evidence of each DP rank within the collection window.
2. When the DP scale-down conditions are met and FtGate passes, the FaultManager selects `DpScaleDownStrategy` and delivers the list of **original DP ranks** to be removed to each surviving NodeManager, and the engine completes the scale-down asynchronously.
3. After the scale-down is committed, Motor polls the surviving engines within `execution_deadline_sec` until the FT status recovers to HEALTHY; on failure or timeout, it falls back to existing recovery paths such as whole-instance reconfiguration or rescheduling.
4. On success, the instance enters the `SCALED_DOWN_RUNNING` phase, and the Coordinator continues scheduling according to the updated DP view.

### Constraints and Limitations

| Constraint Dimension | Description |
| -------- | ---- |
| Hardware | Only **Atlas 800I A3 is supported**; typical scenarios are large-EP, multi-Pod multi-DP deployments. Scale-down relies on MC2 / MegaMoE Mask fault tolerance, which is currently validated only on the A3 form factor. |
| Inference Engine | Only **vLLM** has the DP domain scale-down execution capability when the engine-side `enable_fault_tolerance` is enabled; SGLang is not supported. The **Prefill role does not support** this feature. For detailed constraints on the engine-side `user_config` / `env.json` and version combinations, see [Engine Usage Constraints](#engine-usage-constraints). |
| Motor Switch | `motor_controller_config.fault_tolerance_config.enable_fault_tolerance` and `enable_dp_scale_down` must both be true; when the overall FT switch is disabled, DP scale-down is not executed. |
| Deployment Mode | K8s + Infer Operator / InferServiceSet is recommended. When DP scale-down is enabled and the Decode/Union engine FT is enabled, the Deployer generates `fault-scheduling: external-force-pod-failed` and `pod-rescheduling: on` for the inference Pod. For details, see [Instance Rescheduling](./instance_rescheduling.md). |
| Feature Mutual Exclusion | It cannot be combined with [Container Snapshot](../scaling_deployment/container_snapshot.md). |
| Service Continuity | During scale-down execution, the instance is briefly taken out of traffic; after success, it continues serving at a smaller DP scale. The acceptable minimum DP count and expert redundancy must be evaluated. |

#### Engine Usage Constraints

The EPLB, redundant expert, and communication operator conditions below are validated by the engine according to the effective configuration and runtime state. Motor does not parse or report these internal configurations as admission conditions. Motor only checks the fault tolerance switches, the FT/scale-down protocol capability, and the external LB routing conditions, and is responsible for fault collection and task orchestration.

The following table lists the conditions that the Decode / Union engines and the accompanying `env.json` must satisfy.

| Sequence Number | Usage Constraint | Related Configuration / Environment | Supplementary Notes |
| ---- | -------- | --------------- | -------- |
| 1 | **Motor and engine FT switches** | Controller: `enable_fault_tolerance` and `enable_dp_scale_down` are true; `engine_config.enable_fault_tolerance` of **Decode or Union** is true | Prefill does not support DP domain scale-down |
| 2 | **Weight loading and quantization** | Only the vLLM default `DefaultModelLoader`; | The test example can use DSV4-Flash-W8A8; custom loaders (such as runai_streamer) are not supported yet |
| 3 | **PCP not supported** | `prefill_context_parallel_size` = 1, `enable_dsa_cp` = false | — |
| 4 | **Deployment role and CUDA Graph** | **Decode / Union** only; `max_num_batched_tokens` ≤ the maximum value of `cudagraph_capture_sizes` | Example: `max_num_batched_tokens`: 32, `cudagraph_capture_sizes`: [4,8,12,16,20,24,28,32] |
| 5 | **External load balancing** | `data_parallel_external_lb` = true, `data_parallel_size_local` = 1 | Only one Engine per API Server |
| 6 | **Redundant experts** | `enable_eplb` = true, `eplb_config.num_redundant_experts` is sufficiently large | It can be estimated as "number of expert slots per DP rank × expected number of removals" |
| 7 | **Local communication resource version** | Configure `"ASCEND_LOCAL_COMM_RES": "{\"version\":\"1.2\"}"` in **`motor_common_env`** of `env.json` | The common environment injected by the Deployer into the Pods of each component; a missing or mismatched version may cause communication resource anomalies during the scale-down phase |
| 8 | **Mutually exclusive with TASK_QUEUE** | `TASK_QUEUE_ENABLE` = 0 in `motor_engine_decode_env` of `env.json` (`motor_engine_union_env` for PD aggregation) | An abnormal exit of TASK_QUEUE causes subsequent Device operations to hang |
| 9 | **Mutually exclusive with HCCL asynchronous error handling** | Same as above, `HCCL_ASYNC_ERROR_HANDLING` = 0 | The HCCL watchdog may directly kill the process when collective communication is abnormal |
| 10 | **DP synchronization over the CPU communication group** | Automatically set by the framework after fault tolerance is enabled | DP synchronization uses only Gloo (CPU) and cannot rely on HCCL |
| 11 | **Hardware timeout response** | Approximately 23s by default on the Atlas 800I A3 super-node server | Motor scale-down may occasionally time out and then fall back to [Instance Rescheduling](./instance_rescheduling.md) |
| 12 | **Fault awareness and timeout balancing** | `cpu_distributed_timeout_seconds`, the FT communication timeout in `additional_config`; `HCCL_EXEC_TIMEOUT` in `motor_engine_*_env` (example: 29) | Fault awareness is slow when an idle DP has no traffic. **Normal scale-down recovery takes less than 30s**; when awareness takes too long, rescheduling is triggered after up to about **1 minute**; `execution_deadline_sec` must be evaluated in sync |
| 13 | **Supported operator Mask** | `additional-config.enable_fused_mc2` | By default, the MC2 operator is used when this is not configured. To configure the MegaMOE operator, set this value to `2`. For more information about the MegaMOE operator, see the relevant vLLM-Ascend documentation. |

#### RAS Capability Boundary (Feature Stacking)

| Granularity | Capability | Stacked with DP Domain Scale-Down |
| ---- | ---- | ---------------- |
| Service-Level | RAS-Monitor | Supported |
| Instance-Level | [Virtual Inference Health Probe](sim_inference.md) | Supported |
| Instance-Level | Engine Relaunch | Supported |
| Instance-Level | [Instance Rescheduling](./instance_rescheduling.md) | Supported |
| Instance-Level | PD Disaggregation Degraded to Aggregation | Supported |
| Instance-Level | [ScaleP2D Fault Recovery](./scale_p2d.md) | Supported |
| Instance-Level | [Active-Standby Switchover](./standby.md) | Supported |
| Instance-Level | [D2D Weight Loading](../scaling_deployment/startup_acceleration.md) | Supported |
| Instance-Level | [Container Snapshot](../scaling_deployment/container_snapshot.md) | **Not Supported** |
| Request-Level | [Request Rescheduling](./request_rescheduler.md) | Supported |
| Request-Level | Faulty Instance Circuit Breaking | Supported |
| Advanced RAS | [Precision Detection](../maintenance_testing_security/precision_detection.md) | Supported |

## Feature Usage

### Environment Preparation

- The Motor service has been deployed following [PD disaggregation service deployment (based on the vLLM inference engine)](../../deployment/k8s/pd_disaggregation_deployment.md) or **Decode/Union** PD-aggregated deployment. The cluster nodes are **Atlas 800I A3 super-node servers**, and the Controller, Coordinator, and each inference Pod are registered normally.
- The target instance is started with the Motor image, and the engine has configured `user_config` and `env.json` according to the [Engine Usage Constraints](#engine-usage-constraints) (see [Configuration Example](#configuration-example)).
- In `env.json`, `ASCEND_LOCAL_COMM_RES` is configured under **`motor_common_env`** (see Engine Constraint item 7). `TASK_QUEUE_ENABLE`, `HCCL_ASYNC_ERROR_HANDLING`, `HCCL_EXEC_TIMEOUT`, and others are written into **`motor_engine_decode_env`** or **`motor_engine_union_env`** (see items 8–12).
- If the MindIE-Motor v3.2.0 matching image is used, the engine in the image does not yet include the DP scale-down related implementation. The fault tolerance patch provided by the v3.2.0 Motor Deployer must be applied **before** `engine.sh` is executed during container startup. The paths after the patch is merged are:

    ```bash
    # In deployer/startup/boot.sh, insert before source engine.sh
    bash /path/to/deployer/patch/0.30.0/apply_patches.sh \
        /path/to/deployer/patch/0.30.0/fault_tolerance/vllm_v0.30.0_ft.patch \
        /path/to/deployer/patch/0.30.0/fault_tolerance/vllm_ascend_v0.30.0_ft.patch
    ```

    Replace `/path/to/deployer` with the actual mount path of `examples/deployer` in the container. The interpreter used by `pip show` to locate the installation directory can be specified through the environment variable `PYTHON`, which defaults to `python3`. If the container snapshot patch is also used, the fault tolerance patch must be applied **first**, followed by the snapshot patch.

    After MindIE-Motor >= v3.3.0 and the matching version of vLLM >= 0.34, no manual patch application is required.

- The cluster has MindCluster fault management and (optionally) Infer Operator external scheduling capabilities.

### Configuration Example

The Controller switches for DP domain scale-down are centralized in `motor_controller_config.fault_tolerance_config`; it is **not necessary** to repeat the Motor feature switches at the top level of `motor_engine_prefill_config` / `motor_engine_decode_config`. On the engine side, the vLLM native FT and scale-down dependencies must be enabled in the `engine_config` of **Decode or Union**; **Prefill does not support** this feature.

**Controller Side**

```json
"motor_controller_config": {
  "fault_tolerance_config": {
    "enable_fault_tolerance": true,
    "enable_dp_scale_down": true,
    "dp_scale_down_config": {
      "request_timeout_sec": 10.0,
      "poll_interval_sec": 1.0,
      "execution_deadline_sec": 60
    }
  }
}
```

**Engine Side (Decode example; field names may use kebab-case)**

```json
"motor_engine_decode_config": {
  "engine_type": "vllm",
  "engine_config": {
    "enable_fault_tolerance": true,
    "data_parallel_external_lb": true,
    "data_parallel_size_local": 1,
    "prefill_context_parallel_size": 1,
    "enable_dsa_cp": false,
    "max_num_batched_tokens": 32,
    "cudagraph_capture_sizes": [4, 8, 12, 16, 20, 24, 28, 32],
    "enable_eplb": true,
    "eplb_config": {
      "num_redundant_experts": 128
    },
    "cpu_distributed_timeout_seconds": 30,
    "additional_config": {
      "ft_communication_abort_timeout": 30
    }
  }
}
```

Note: for the `ft_communication_abort_timeout` parameter, it is renamed to `npu_op_timeout_seconds` after vLLM >= 0.34. If it is not configured, the engine default value is 60.

**env.json (excerpt)**

Submit it to the Deployer together with `user_config.json`. `ASCEND_LOCAL_COMM_RES` must be written in **`motor_common_env`**; role-related variables must be written in **`motor_engine_decode_env`** (**`motor_engine_union_env`** for PD aggregation).

```json
{
  "motor_common_env": {
    "ASCEND_LOCAL_COMM_RES": "{\"version\":\"1.2\"}"
  },
  "motor_engine_decode_env": {
    "TASK_QUEUE_ENABLE": 0,
    "HCCL_ASYNC_ERROR_HANDLING": 0,
    "HCCL_EXEC_TIMEOUT": 29
  }
}
```

`num_redundant_experts` must be planned according to the model and the expected number of consecutive scale-downs. `data_parallel_size` must be greater than 1 for scale-down to be meaningful. For the field descriptions of `env.json`, see the respective [deployment guides](../../deployment/README.md) and the `model_configs` reference configurations. For more parameters, see [user_config.json Configuration Reference](../../configuration/config_reference.md#motor_controller_config) and [motor_engine_prefill_config / motor_engine_decode_config](../../configuration/config_reference.md#motor_engine_prefill_configmotor_engine_decode_config).

| Parameter | Description |
| ---- | ---- |
| `enable_dp_scale_down` | The Controller uniformly controls DP scale-down. Default: false. |
| `dp_scale_down_config.request_timeout_sec` | Timeout for the Controller to call the NodeManager FT interface. It must leave margin for the default 5-second request from NodeManager to the engine. |
| `dp_scale_down_config.poll_interval_sec` | Polling interval for waiting for the engine to complete scale-down. |
| `dp_scale_down_config.execution_deadline_sec` | Maximum time for the Motor side to wait for the engine to recover from scale-down. On timeout, the original fault recovery process is entered. |

After deployment, the inference Pod labels can be confirmed with the following command (generated only when Controller DP scale-down and the corresponding role's engine FT are both enabled):

```bash
kubectl get pod -n {namespace} \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.labels.fault-scheduling}{"\t"}{.metadata.labels.pod-rescheduling}{"\n"}{end}'
```

### Verifying the Feature

> [!WARNING] WARNING
> Fault injection and DP scale-down verification will interrupt requests on the target instance. Perform them in a test environment and ensure that sufficient surviving DP capacity remains.

1. Record the target instance ID and the DP layout of each Pod (which can be confirmed through Controller instance query or deployment configuration).
2. Inject a `pkill -9 VLLM::Worker_DP` process into the Decode instance.
3. Query the Controller DP scale-down runtime state (management plane port `controller_api_port`, default `1026`):

    ```bash
    curl "http://{controller-ip}:{port}/controller/fault_tolerance/status"
    curl "http://{controller-ip}:{port}/controller/fault_tolerance/status?instance_id={id}"
    ```

    The `phase` is `WAITING_ENGINE_FAULT`, `SCALING_DOWN`, and `SCALED_DOWN_RUNNING` in the preparation, execution, and success stages respectively. On failure, the original phase is retained, and the result is expressed through `stage=failed` and `last_error`. After the old task and cleanup exit, it uniformly enters the common fallback, and whether it can serve is determined by `can_serve`. When the overall switch `enable_fault_tolerance=false`, `DISABLED` is returned; disabling only the scale-down does not disable the query.

4. Observe the records related to `DpScaleDownStrategy` and `scale-down` in the Controller / NodeManager logs, and confirm that `removed_dp_ranks` and the surviving ranks meet expectations.
5. After scale-down completes, send inference requests to the Coordinator to confirm that the instance can still serve at a smaller DP scale; if [virtual inference health probe](sim_inference.md) is enabled, NodeManager migrates the virtual inference monitor after the DP master changes.

## FAQ

### FtGate Rejects Scale-Down

If `scale-down gate rejected` appears in the logs or in the runtime `last_error`, the common `reason_codes` are as follows:

| reason_code | Meaning | Handling Suggestion |
| ----------- | ---- | -------- |
| `FEATURE_DISABLED` | The Controller has not enabled `enable_dp_scale_down`, or the overall FT is disabled. | Check `motor_controller_config.fault_tolerance_config`. |
| `ENGINE_FT_REQUIRED` | The instance has not declared the engine FT capability. | Enable `enable_fault_tolerance` in the `engine_config` of the corresponding role and redeploy. |
| `EXTERNAL_LB_REQUIRED` | external-lb is not enabled. | Set `data_parallel_external_lb` / `data-parallel-external-lb` to true. |
| `ENGINE_SCALE_DOWN_UNSUPPORTED` | The engine is not vLLM, or FT is not enabled. | Confirm that `engine_type` is vLLM and that FT is enabled. |

### Scale-Down Timeout or Fallback to Full-Instance Recovery

If the engine FT status does not return to HEALTHY within `execution_deadline_sec`, Motor retains the actual phase and records `stage=failed`, and after the old task and cleanup exit, hands over to the common fallback decision. **The normal scale-down recovery time is less than 30 seconds**. If the Atlas 800I A3 super-node server times out (approximately 23s by default), the fault perception is delayed because an idle DP has no traffic, or the operator timeout is not balanced properly, an occasional timeout may occur and trigger instance relaunch / rescheduling. You can appropriately increase `execution_deadline_sec` (upper limit 600) and evaluate it together with `cpu_distributed_timeout_seconds`, `ft-communication-abort-timeout` / `npu_op_timeout_seconds`, and `HCCL_EXEC_TIMEOUT`.

### Differences from Manual/Automatic Instance Scaling

- **Manual/HPA scaling**: Modifying `p_instances_num` / `d_instances_num` or HPA replicas increases or decreases the **number of Prefill/Decode instance Pods**.
- **DP Domain Scale-Down**: Reduces the **DP rank** within the same instance; InferServiceSet replicas remain unchanged, unless `enable_dp_scale_up` is enabled and the cluster reclaims empty Pods.

### Enabling Simultaneously with Container Snapshot

Container Snapshot is mutually exclusive with DP domain scale-down. If the service requires snapshot-accelerated rescheduling, do not enable `enable_dp_scale_down` on the same service; see the constraint table in [Container Snapshot](../scaling_deployment/container_snapshot.md).
