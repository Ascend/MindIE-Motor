# Virtual Inference Health Probe

## Feature Introduction

Virtual inference periodically and proactively sends lightweight requests to the inference plane, and determines whether the inference engine is available by combining the NPU AI Cube utilization (scenarios where the engine process is alive and `/health` is normal but inference cannot actually be performed, such as silent failures like NPU hang and driver exception).

Under the Native Launch path, virtual inference is directly executed by NodeManager (motor/node_manager/core/services/native_engine/virtual_inference/), and no longer depends on the mgmt plane of Engine Server:

- Each NodeManager instance maintains a single virtual inference monitor (vLLM only), initially bound to DP0, and automatically migrates to the new DP Master after the DP scale-down is committed; it periodically probes the native engine GET /health, and idempotently starts the virtual inference loop after observing the current target READY for the first time.
- Virtual inference requests are sent directly to the vLLM engine inference plane POST /v1/completions.
- When virtual inference reaches the failure threshold, it only makes the endpoint present UNHEALTHY/ABNORMAL, without terminating the process or restarting the engine.
- HeartbeatManager maps the runtime `UNHEALTHY` to the heartbeat `ABNORMAL`; after Daemon observes abnormal for 5 consecutive times, it triggers Pod self-termination and rescheduling (k8s restarts the container). Virtual inference itself does not directly kill the process; if engine relaunch is enabled, Controller may also receive the abnormal report and trigger an in-place engine restart.

Advantages of using the virtual inference feature:

- Detect silent failures: covers scenarios where the engine process is alive and `/health` is normal but the NPU hangs or a driver exception occurs, promptly identifying the unavailable state of the inference engine.
- Reduce O&M overhead: automatically senses engine exceptions without manual intervention, and achieves node self-healing in conjunction with heartbeat reporting.
- Reduce the time to locate faults: shorten the fault detection time and prevent invalid traffic from being scheduled to faulty engines.

### Working Principle

The virtual inference loop starts after the native `/health` first becomes READY (`NativeEngineService.runtime_state()` merges the two). At startup, it also verifies whether the HDK supports AI Cube Usage through `npu-smi info watch -h`; if not supported, virtual inference is automatically disabled. Virtual inference requests distinguish two timeouts:

- Warmup (first time) request: uses `health_check_config.virtual_inference_warmup_timeout`, with a default of 300 seconds.
- Periodic request: uses `health_check_config.virtual_inference_timeout` (default 5 seconds), which takes effect only for vLLM and is user-configurable.

**vLLM engine**: sends `POST /v1/completions` to the inference plane, with the request body being `prompt: "1"`, `max_tokens: 1`, and `X-Request-Id` carrying the `{microsecond timestamp}_virtual` identifier (for example, `1693123456789123_virtual`). vLLM layerwise decode (`dispatch_profile=trigger`) additionally carries `kv_transfer_params.do_virtual: true` and PD-disaggregation-related fields; handoff decode and Prefill/Union roles send ordinary completion requests.

**SGLang engine**: when NodeManager launches SGLang, it explicitly writes the `SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION` environment variable into the startup command env and keeps it constantly `true` (unaffected by an environment variable of the same name outside the container, and also unaffected by `enable_virtual_inference`), so that SGLang's `/health` uses its own generative health check and automatically performs virtual inference request verification; Motor does not initiate any virtual inference requests to SGLang. SGLang heartbeat timeout uses `health_collector_timeout` / `health_collector_timeout_retry_attempts`, not `virtual_inference_timeout`.

**NPU load sampling**: uses `npu-smi info watch -s u` to collect AI Cube utilization (taking the peak within a 5-second sampling window).

Dynamic probing interval:

| AI Cube utilization peak (5-second sampling window) | Next interval       |
| --------------------------------------------------- | ------------------- |
| ≥ 80%                                               | 20 seconds          |
| <`npu_usage_threshold`                              | 5 seconds (default) |
| `[npu_usage_threshold, 80%)`                        | Keep current interval unchanged |

**Exception determination (vLLM)**:

* When the AI Cube usage peak is below `npu_usage_threshold` and the virtual inference request fails, the `/metrics` of the same engine is further read. Only when `vllm:num_requests_waiting_by_reason{reason="capacity"}` is available and the sum of all matching samples is 0, the consecutive failure count is accumulated; after reaching `max_failure_count`, the runtime state of this endpoint is downgraded from `READY` to `UNHEALTHY`, the heartbeat reports `ABNORMAL`, and the virtual inference loop stops.
* A `capacity` waiting count greater than 0 indicates that requests are queued due to insufficient scheduling capacity (including KV Cache capacity). In this case, virtual inference timeout does not mean the engine is inactive, and the failure count is not accumulated. When the metrics request fails, the metric is missing, or the value is invalid, the failure count is also not accumulated; in these cases the existing failure count is retained and is reset only when a subsequent probe succeeds or the AI Cube usage recovers above the threshold.
* An active probe failure with AI Cube ≥ threshold is regarded as the engine being busy, and the failure count is not accumulated; when AI Cube sampling is unavailable, the failure count is not accumulated. Virtual inference only changes the state reporting and does not trigger process restart or Pod-level recovery.
* When the monitoring loop itself encounters an unexpected exception, only the log is recorded and a backoff retry is performed; the engine is not determined to be abnormal based on this (the failure count is not accumulated and the state is not downgraded to `UNHEALTHY`).

### Core Functions

Virtual inference health probe provides the following core functions:

- **Proactive health probe**: Sends a lightweight `POST /v1/completions` request to the inference plane during low business load, and determines whether the inference engine is available based on NPU AI Cube usage.
- **Silent failure detection**: Covers failure scenarios that cannot be detected by conventional health checks, such as the engine process being alive and `/health` returning normal while the NPU hangs, or driver exceptions.
- **Dynamic probe interval**: Automatically adjusts the probe frequency based on the AI Cube utilization peak, reducing the probe frequency under high load and increasing it under low load.
- **Abnormal status reporting**: After the failure threshold is reached, downgrades the endpoint runtime status to `UNHEALTHY`, reports `ABNORMAL` in the heartbeat, and works with `HeartbeatManager` to implement node self-healing.
- **SGLang generative health check**: For the SGLang engine, enables its own generative health check through the environment variable `SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION`, and Motor does not initiate virtual inference requests.

### Constraints and Limitations

| Dimension | Description                                                                       |
| -------- | ------------------------------------------------------------------------------ |
| Hardware     | <ul><li>Atlas 800I A2</li><li>Atlas 800I A3 super-node server</li><li>Ascend 950PR&950DT products</li></ul>               |
| Deployment scenario | <ul><li>PD-disaggregated service deployment</li><li>PD-aggregated service deployment</li></ul>                                               |
| Engine     | Supports vLLM and SGLang engines                                                         |
| Feature mutual exclusion | None                                                                             |
| Software dependency | HDK 26.0.RC1 and later versions, depending on `npu-smi info watch -s u` to provide the AI Cube Usage metric. |
| Other limitations | The `ASCEND_GLOBAL_LOG_LEVEL` log level must be set to ERROR.                           |

## Feature Usage

### Usage Scenarios

Virtual inference health probe is applicable to the following scenarios:

- PD-disaggregated deployment and PD-aggregated deployment scenarios: Enable virtual inference in the Prefill, Decode, and Union engine configurations to detect NPU silent failures.
- Low business load periods: Proactively send lightweight requests during low business load to avoid affecting normal inference requests.
- High business load periods: Increase the interval for sending requests during high business load to reduce the impact on service performance.
- High availability deployment scenarios: Quickly detect engine exceptions and coordinate with heartbeat reporting to implement node self-healing.

### Usage Example

1. Configure the user_config.json file.
   Enable virtual inference in the `health_check_config` submodule of the corresponding engine configuration: use `motor_engine_prefill_config` / `motor_engine_decode_config` for the PD-disaggregated scenario, and `motor_engine_union_config` for the PD-aggregated scenario. Set `enable_virtual_inference` to `true` and adjust the other parameters according to business requirements. An example is as follows.

   ```json
   "health_check_config": {
     "enable_virtual_inference": true,
     "npu_usage_threshold": 3,
     "max_failure_count": 6,
     "virtual_inference_warmup_timeout": 300.0,
     "virtual_inference_timeout": 5.0,
     "health_collector_timeout": 5,
     "health_collector_timeout_retry_attempts": 3
   }
   ```

   **Configuration Parameter Description**

   | Configuration Item                      | Type  | Value Range  | Required/Optional | Default | Description                                                                                                                                                                                                                                                                                    |
   | --------------------------------------- | ----- | ------------ | ----------------- | ------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
   | enable_virtual_inference                | bool  | true / false | Optional          | false   | Switch for Motor proactive virtual inference. Only disables/enables Motor virtual inference for vLLM; false does not disable the SGLang native generative `/health` (the env is always true at launch). Takes effect only for vLLM endpoints with DP rank 0 and non-headless. Additionally, the final engine environment `ASCEND_GLOBAL_LOG_LEVEL` must be ERROR (default ERROR if not set); if explicitly non-ERROR, NodeManager does not create the monitor and issues a warning |
   | npu_usage_threshold                     | int   | 1–100       | Optional          | 3      | AI Cube usage threshold (%); used only by vLLM Motor virtual inference                                                                                                                                                                                                                        |
   | max_failure_count                       | int   | ≥ 1         | Optional          | 6      | Maximum number of consecutive virtual inference failures; used only by vLLM Motor virtual inference                                                                                                                                                                                           |
   | virtual_inference_warmup_timeout        | float | > 0         | Optional          | 300.0  | Client timeout (seconds) for the first virtual inference request of vLLM Motor.                                                                                                                                                                                                                |
   | virtual_inference_timeout               | float | > 0          | Optional          | 5.0    | Client timeout (seconds) for periodic proactive virtual inference requests; must be a positive number and takes effect only for vLLM Motor virtual inference. The configuration is retained for compatibility; SGLang ignores this field                                                                                          |
   | health_collector_timeout                | int   | > 0          | Optional          | 5      | Timeout (seconds) for the inference-side `GET /health` probe; used by both vLLM and SGLang heartbeats                                                                                                                                                                                         |
   | health_collector_timeout_retry_attempts | int   | ≥ 1         | Optional          | 3      | Number of `GET /health` timeout retries on the inference side (including the first attempt, triggered only on timeout); used by both vLLM and SGLang heartbeats                                                                                                                               |

   For the complete field description, see [Full Parameter Description of the user_config.json Configuration File](../../configuration/config_reference.md#health_check_config).
2. Under the Native Launch path, virtual inference is executed and started by NodeManager.
   After the configuration is enabled, NodeManager idempotently starts the virtual inference loop after detecting that the vLLM engine `/health` is READY for the first time.
   In the NodeManager container/Pod log, the appearance of the following keywords indicates that virtual inference has started normally.

   ```output
   AI Cube usage check thread started for endpoint 0
   Virtual inference started for endpoint 0, first virtual request warmup timeout is 300.0s, ...
   Virtual inference warmup in progress for endpoint 0, request timeout is 180 seconds
   Virtual inference warmup completed successfully for endpoint 0
   ```

   When the engine is determined to be abnormal, the following log can be observed.

   ```output
   WARNING: Reach maximum failure count for endpoint 0, set abnormal status
   WARNING: Virtual inference marked endpoint 0 abnormal
   INFO: Native engine rank 0, status change from normal to abnormal
   ERROR: Reached 5 consecutive abnormal endpoint observations, setting suicide flag for main to handle (k8s pod restart)
   ```

### Verifying the Feature

#### Verification Method 1: Check AI Cube Usage

Use the `npu-smi` command to view AI Cube usage and confirm that the HDK version supports the virtual inference feature:

```bash
npu-smi info watch -s u
```

The expected output is in table form, with the last column being the AI Cube usage percentage (corresponding to `u - AI Cube Usage` in `npu-smi info watch -h`). After virtual inference starts, the usage may exhibit periodic fluctuations.

#### Verification Method 2: Check the Virtual Inference Request Log

Check the NodeManager container/Pod log to confirm that the virtual inference loop is running normally:

```bash
kubectl logs <node-manager-pod> | grep -E "Virtual inference|AI Cube usage|marked endpoint.*abnormal|status change from"
```

Output example:

```output
INFO: AI Cube usage rate: 2%, virtual request: successful (endpoint 0)
INFO: AI Cube usage is below 3%, virtual inference sleeps default 5s for endpoint 0
WARNING: AI Cube usage (2%) < threshold (3%), virtual request failed, and no request is waiting for capacity on endpoint 0
WARNING: Current failure count: 1/6 for endpoint 0
```

Virtual inference HTTP request details (including `X-Request-Id`) are output only at the DEBUG level; when needed, temporarily raise the NodeManager log level and then search for `_virtual`.

## FAQ

### Virtual Inference Not Taking Effect After Being Enabled

**Problem Description**

After configuring `enable_virtual_inference: true`, virtual inference does not start normally.

**Cause Analysis**

1. The engine type is not vLLM (virtual inference supports only vLLM; SGLang uses its own generative health check).
2. It is not DP rank 0 or a headless endpoint.
3. `ASCEND_GLOBAL_LOG_LEVEL` is explicitly set to a value other than ERROR.
4. `npu-smi` does not support the AI Cube Usage metric (HDK version earlier than 26.0.RC1).
5. The engine `/health` has not yet returned READY.

**Resolution Steps**

1. Confirm that the engine type is vLLM.
2. Confirm that the endpoint is DP rank 0 and is not headless.
3. Check the `ASCEND_GLOBAL_LOG_LEVEL` environment variable to ensure it is set to ERROR or is not set.
4. Use `npu-smi info watch -h` to check whether the HDK supports AI Cube Usage.
5. Check the engine log to confirm that `/health` has returned READY.

### Excessive Engine Logs Caused by Virtual Inference

**Problem Description**

After virtual inference is enabled, a large number of virtual inference request records appear in the engine logs.

**Cause Analysis**

Virtual inference requests carry the `X-Request-Id: {microsecond timestamp}_virtual` identifier, and the vLLM engine records logs for these requests.

**Resolution Steps**

You can reduce log output by adjusting the engine log level, or ignore requests with the `_virtual` identifier through log filtering rules.
