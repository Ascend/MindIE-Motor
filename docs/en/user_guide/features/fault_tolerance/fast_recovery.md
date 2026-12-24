# Engine Fast Recovery

## Feature Introduction

Engine fast recovery recovers the inference engine in place when a hardware-related fault occurs, while keeping the engine process and Pod alive, through the collaboration of Motor with the engine fault tolerance (FT) framework, avoiding the time spent on Pod restart and model loading. This document introduces two types of fast recovery capabilities that carry dedicated fault codes:

- **HBM UCE fast recovery**: Handles HBM multi-bit uncorrectable errors (`0x80E01801`). The engine process does not exit; Motor and the engine recover the devices and communication groups in place, clear the KV blocks contaminated by the fault, and then restore inference service.
- **Token reinference for Lingqu network faults**: Handles Lingqu network faults (`0x00F1FEF5` / `0x08520003`). The engine saves the input of in-flight requests and the tokens confirmed as generated, and after the devices and communication recover, rebuilds the KV cache to continue generation on the original connection.

Software faults that do not match the dedicated fault codes above are controlled by `enable_no_fault_code_recovery` (enabled by default), which reuses the two-round recovery flow of Token reinference without depending on a specific fault code.

For the detailed design, see [Engine Fast Recovery Strategy Design](../../../../zh/design/fault_tolerance/fast_recovery_strategy.md), [HBM UCE In-Place Fast Recovery Design](../../../../zh/design/fault_tolerance/hbm_uce_recover.md), and [Token Reinference Fast Recovery Design](../../../../zh/design/fault_tolerance/token_reinference.md).

### Working Principle

1. NodeManager polls the native engine FT status; Controller FaultManager combines the hardware fault codes in the MindCluster ConfigMap with the software status of each DP to aggregate fault evidence within the fault collection window.
2. When the first software UNHEALTHY is reported, Motor pauses new scheduling for the instance and retains in-flight connections; after all active DPs are UNHEALTHY, it selects a strategy based on the fault code: when `0x80E01801` is present, HBM UCE fast recovery is selected; when a Lingqu fault code is present, Token reinference is selected; when neither matches, it enters no-fault-code fast recovery.
3. Motor issues the recovery command to all NodeManagers of the instance (sharing one `request_id` in the same round), and the engine recovers devices, communication groups, and inference state in place: the HBM branch terminates in-flight requests and clears the contaminated KV blocks; the Token reinference branch saves the request context, and after recovery rebuilds the KV and continues generation.
4. After all DPs recover to HEALTHY, the instance re-enters scheduling; the HBM branch also waits for `0x80E01801` to be cleared on all devices of the nodes where the instance resides. When fast recovery fails, it falls back to existing paths such as [faulty engine relaunch](./engine_relaunch.md) and instance reconfiguration.

During fast recovery, the engine process does not exit and the Pod remains alive; the HBM branch terminates in-flight requests, while the Token reinference branch retains the request connections.

### Constraints and Limitations

| Constraint Dimension | Description |
| -------- | ---- |
| Hardware | HBM UCE fast recovery supports **Atlas 800I A3** and **Ascend 950PR&950DT products** (for example, Atlas 850 air-cooled SuperPoD, Atlas 850E air-cooled SuperPoD, Atlas 950 SuperPoD liquid-cooled SuperPoD, and Atlas 950 SuperPoD Flex liquid-cooled SuperPoD). Fast recovery for Lingqu network faults does not yet support **A5 Server 128P/96P networking**. |
| Deployment and Role | HBM UCE fast recovery can occur on Prefill or Decode, and the engine of the corresponding role must have FT enabled. Fast recovery for Lingqu network faults requires **Decode cross-machine deployment**: a Decode instance consists of two Pods distributed on different nodes; only Token reinference for Decode network faults is supported. |
| Inference Engine | Only **vLLM** (including vLLM-Ascend) is supported; SGLang is not supported. The engine side must enable `enable_fault_tolerance`; the request retention and recomputation of Token reinference are triggered by the Motor recovery command that omits `abort` in the first round. For vLLM 0.34.0, you must apply the Deployer recompute patch and set `request_failure_policy="recompute"`. |
| Motor Switch | In `motor_controller_config.fault_tolerance_config`, `enable_fault_tolerance` and `enable_fast_recovery` must both be `true`, and the branch switches `enable_hbm_uce_recovery` and `enable_token_reinference` must be kept according to the fault type (both default to `true`); software faults that do not match the dedicated fault codes are controlled by `enable_no_fault_code_recovery` (default `true`). When `enable_fast_recovery` is disabled, the regular recovery path is used directly. |
| Deployment Mode | K8s deployment is required: the HBM and Lingqu fault codes are written into the ConfigMap by DevicePlugin, which cannot be obtained in Docker deployment, so HBM UCE fast recovery and Token reinference are unavailable. After fast recovery is enabled, the Deployer generates `fault-scheduling: external-force-pod-failed` for the inference Pods, so hardware faults do not trigger automatic cluster eviction, and Motor completes the in-place recovery. |
| Feature Mutual Exclusion | Token reinference conflicts with [request rescheduling](./request_rescheduler.md) and cannot be enabled at the same time; HBM UCE fast recovery is not subject to this restriction. |
| Service Continuity | The instance is briefly removed from scheduling during recovery. HBM UCE fast recovery terminates in-flight requests; Token reinference retains the request connections and continues generation after recovery, with no client awareness. |

#### RAS Capability Boundaries (Feature Stacking)

| Granularity | Capability | Stacked with HBM UCE Fast Recovery | Stacked with Token Reinference |
| ---- | ---- | ------------------- | ----------------- |
| Service-level | RAS-Monitor | Supported | Supported |
| Instance-level | [Virtual inference health probe](./sim_inference.md) | Supported | Supported |
| Instance-level | [Faulty engine relaunch](./engine_relaunch.md) | Supported | Supported |
| Instance-level | [Instance rescheduling](./instance_rescheduling.md) | Supported | Supported |
| Instance-level | [ScaleP2D fault recovery](./scale_p2d.md) | Supported | Supported |
| Instance-level | [Active/standby switchover](./standby.md) | Supported | Supported |
| Instance-level | [D2D weight loading](../scaling_deployment/startup_acceleration.md) | Supported | Supported |
| Instance-level | [Container snapshot](../scaling_deployment/container_snapshot.md) | **Not supported** | **Not supported** |
| Request-level | [Request rescheduling](./request_rescheduler.md) | Supported | **Conflict** |
| Request-level | Circuit breaker for faulty instances | Supported | Supported |
| Advanced RAS | [Precision detection](../maintenance_testing_security/precision_detection.md) | Supported | Supported |

## Feature Usage

### Configuration Example

The fast recovery switches are concentrated in `motor_controller_config.fault_tolerance_config`: `enable_fast_recovery` is the master switch and is disabled by default; once enabled, the branch switches `enable_hbm_uce_recovery`, `enable_token_reinference`, and `enable_no_fault_code_recovery` determine the allowed fast recovery types (the branch switches are enabled by default). On the engine side, vLLM native FT must be enabled in the `engine_config` of the corresponding role; `enable_fault_tolerance` of vLLM defaults to `false` and must be explicitly configured as `true`.

**Both Prefill and Decode roles must be configured**: HBM UCE can occur on either the Prefill or Decode role; Token reinference acts only on Decode faults, but the same PD configuration usually also handles HBM UCE fast recovery. On the engine side, `engine_config.fault_tolerance_config.engine_recovery_timeout_sec` is automatically injected by Motor according to the fast recovery budget (about 990 seconds by default, covering fault collection, two rounds of recovery, and engine re-launch), and usually does not need to be configured manually; a larger manually configured value is retained as the user value. For vLLM 0.34.0, the Deployer startup script applies `patch/0.34.0/vllm_recompute.patch`, and versions with a local version suffix (such as `0.34.0+empty`) are also covered. To enable continuation, you must explicitly set `fault_tolerance_config.request_failure_policy="recompute"` on the engine; the default `fail` terminates the request early when a fault occurs. For other versions, confirm that the field is supported first; Motor does not inject the request policy automatically.

The following examples keep only the fast recovery related configuration; `...` means that the existing deployment configuration is retained; `additional-config.npu_op_timeout_seconds` and `cpu_distributed_timeout_seconds` are generally configured to 30 seconds.

#### Token Reinference for Lingqu Network Faults

Decode requires cross-machine deployment: a Decode instance consists of two Pods distributed on different nodes (`single_d_instance_pod_num` configured as 2). Fill in the parallel parameters according to the model's typical configuration (the verified topology is DP=2, TP=2, PP=1, with EP enabled).

Token reinference acts only on Lingqu network faults on Decode, but the example provides both Prefill and Decode configurations: Prefill must also have engine FT enabled; otherwise, when an HBM UCE occurs on the Prefill side, in-place fast recovery cannot be performed.

```json
{
  "version": "v2.0",
  "motor_deploy_config": {
    "...": "...",
    "single_d_instance_pod_num": 2
  },
  "motor_controller_config": {
    "fault_tolerance_config": {
      "enable_fault_tolerance": true,
      "enable_fast_recovery": true,
      "enable_token_reinference": true
    }
  },
  "motor_engine_prefill_config": {
    "engine_type": "vllm",
    "engine_config": {
      "...": "...",
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "additional-config": {
        "...": "...",
        "npu_op_timeout_seconds": 30
      }
    },
    "additional_labels": {
      "fault-scheduling": "external-force-pod-failed"
    }
  },
  "motor_engine_decode_config": {
    "engine_type": "vllm",
    "engine_config": {
      "...": "...",
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "additional-config": {
        "...": "...",
        "npu_op_timeout_seconds": 30
      }
    },
    "additional_labels": {
      "fault-scheduling": "external-force-pod-failed"
    }
  }
}
```

#### HBM UCE Fast Recovery

Simply turn on the fast recovery switches; no additional engine policy configuration is required. HBM UCE can occur on Decode or Prefill, and both roles must have the engine-side `enable_fault_tolerance` enabled; the following provides both Prefill and Decode configurations.

```json
{
  "version": "v2.0",
  "motor_controller_config": {
    "fault_tolerance_config": {
      "enable_fault_tolerance": true,
      "enable_fast_recovery": true,
      "enable_hbm_uce_recovery": true
    }
  },
  "motor_engine_prefill_config": {
    "engine_type": "vllm",
    "engine_config": {
      "...": "...",
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "additional-config": {
        "...": "...",
        "npu_op_timeout_seconds": 30
      }
    },
    "additional_labels": {
      "fault-scheduling": "external-force-pod-failed"
    }
  },
  "motor_engine_decode_config": {
    "engine_type": "vllm",
    "engine_config": {
      "...": "...",
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "additional-config": {
        "...": "...",
        "npu_op_timeout_seconds": 30
      }
    },
    "additional_labels": {
      "fault-scheduling": "external-force-pod-failed"
    }
  }
}
```

On the engine side, `engine_config.fault_tolerance_config.engine_recovery_timeout_sec` is automatically injected by Motor according to the fast recovery budget and does not need to be configured manually. The continuation behavior is controlled by the recovery command issued by Motor: in the first round of Token reinference, `abort` is omitted, and the engine retains and recomputes in-flight requests; the HBM UCE branch and the second round of recovery carry `abort=true`, and the engine terminates in-flight requests. The currently matched vLLM no longer supports `request_failure_policy`, and configuring this field causes the engine to fail validation of an unknown configuration item.

The `additional_labels` in the examples is used to customize the deployment manifest; when the Deployer is used, after fast recovery is enabled, this label is automatically added to the Pods of roles that have engine FT enabled.

**Parameter Description**

| Parameter | Description |
| ---- | ---- |
| enable_fault_tolerance | On the Controller side, this is the master switch of Motor FT, defaulting to `true`; on the engine side, it is the vLLM native FT switch, defaulting to `false`, and must be explicitly configured as `true` in fast recovery scenarios. |
| enable_fast_recovery | The master switch of fast recovery, defaulting to `false`; once enabled, the branch switches determine the strategy, and when disabled, the regular recovery path is used directly. |
| enable_hbm_uce_recovery | The HBM branch switch, defaulting to `true`; corresponds to the `0x80E01801` fault. |
| enable_token_reinference | The Token reinference branch switch, defaulting to `true`; corresponds to the Lingqu `0x00F1FEF5` / `0x08520003` faults. |
| enable_no_fault_code_recovery | The no-fault-code branch switch, defaulting to `true`; software UNHEALTHY that does not match the dedicated HBM/Lingqu codes and has no severe hardware blocking reuses the two-round recovery flow of Token reinference. |
| engine_config.fault_tolerance_config.engine_recovery_timeout_sec | The timeout (in seconds) for the engine side (vLLM) to wait for the Motor recovery command. After fast recovery is enabled, it is automatically injected by Motor according to the budget for fault collection, two rounds of recovery, and engine re-launch (about 990 seconds by default); a larger manually configured value is retained as the user value. There is no need to configure `request_failure_policy` or other fields that the currently matched vLLM does not support. |
| cpu_distributed_timeout_seconds | The timeout (in seconds) for the engine CPU distributed communication group; 30 is recommended in fast recovery scenarios. |
| additional-config.npu_op_timeout_seconds | The timeout (in seconds) for NPU operator execution, which also derives `HCCL_EXEC_TIMEOUT` / `HCCL_EVENT_TIMEOUT`; it takes effect only when engine FT is enabled, and 30 is recommended in fast recovery scenarios. |
| additional_labels | Attaches labels to the engine Pods; `fault-scheduling: external-force-pod-failed` makes hardware faults not trigger automatic cluster eviction. Both Prefill and Decode are configured per role; it is added automatically when the Deployer is used. |

For more parameters, see [user_config.json Configuration Reference](../../configuration/config_reference.md#fault_tolerance_config) and [motor_engine_prefill_config / motor_engine_decode_config](../../configuration/config_reference.md#motor_engine_prefill_configmotor_engine_decode_config).

## Fast Recovery Performance Metrics

The following table lists the reference duration from when the fast recovery command is issued to when all DPs of the engine recover to HEALTHY, excluding the fault perception and fault collection window (120 seconds by default, see `fault_collection_timeout_seconds`).

| Feature | Deployment Condition | Recovery Duration |
| ---- | -------- | -------- |
| HBM UCE fast recovery | Full Graph enabled; no pooling or using the pooling standalone deployment mode | < 30 seconds |
| HBM UCE fast recovery | Pooling inprocess deployment mode | > 1 minute |
| Fast recovery for Lingqu network faults (Token reinference) | No pooling or using the pooling standalone deployment mode | < 15 seconds |
| Fast recovery for Lingqu network faults (Token reinference) | Pooling inprocess deployment mode | > 1 minute |

After the engine becomes HEALTHY, HBM UCE fast recovery still needs to wait for `0x80E01801` to be cleared on all devices of the nodes where the instance resides; this code-clearing wait is timed separately (60 seconds at most by default) and is not included in the table above.

In the pooling inprocess deployment mode, the pooling backend runs in the same process as the engine (for example, MemCache `local_service_mode=inprocess`), and engine recovery needs to synchronously rebuild the in-process pooled memory, so the recovery duration of both fast recovery types is greater than 1 minute and is positively correlated with the amount of memory requested for pooling. Therefore, the pooling standalone deployment mode is recommended. For the description of pooling deployment modes, see [KV Pooling Capability](../inference_scheduling/kv_cache_store/README.md).
