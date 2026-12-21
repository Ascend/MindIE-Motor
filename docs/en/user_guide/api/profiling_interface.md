# Profiling Interface

This document describes the interface for profiling triggered uniformly by the Coordinator. It applies to users who need to perform in-depth performance analysis on specified services, instances, DPs, or P/D roles.

## Interface Overview

If the inference engine (vLLM Ascend) of MindIE Motor is configured with `profiler-config` at startup, it exposes the `/start_profile` and `/stop_profile` interfaces. If you log in to each node individually and call the engine interfaces, you cannot select targets uniformly by service/instance/DP/P/D role, nor record the trigger results uniformly.

The Coordinator's profiling interface provides a unified entry point on the Observability port:

1. Select profiling targets by `service` (model service name, i.e., the instance `model_name`), `instances` (instance ID), `dps` (DP rank within the instance), and `roles` (P/D role).
2. Resolve the specific engine endpoint of each target from the real-time instance view on the scheduling side.
3. Call `/start_profile` or `/stop_profile` of the target engines in parallel, invoking at most 8 engines at a time per batch.
4. Return the profiling result of each target using the same dimensions as metrics (`service` / `instance_id` / `role` / `dp_rank` / `pod_ip`), and generate a `profile_prefix` with dimension identifiers for each target.

Profiling chain:

```text
Client
  -> Coordinator Observability port POST /profiling/start|stop
  -> Target resolution (service/instance/dp/role -> engine endpoint)
  -> POST /start_profile | /stop_profile on each target engine
  -> Per-target results (with metrics dimension identifiers + profile_prefix)
```

>[!NOTE] NOTE
>
> - The profiling interface is disabled by default. You must explicitly enable it in `motor_coordinator_config.profiling_config.enable`; otherwise, the interface returns HTTP `404`.
> - In active/standby deployment, only the primary Coordinator accepts profiling requests; the standby Coordinator returns HTTP `503`.
> - When `mgmt_api_key_config.enable_api_key` is enabled, the profiling interface and the instance query/refresh interfaces use the same management-plane API Key (the `X-Motor-Management-Key` request header).
> - The performance data files are written by each engine to its own `profiler-config.torch_profiler_dir` directory. The Coordinator does not aggregate or forward the collected files.

## Prerequisite Configuration for Profiling

### Enabling the Coordinator Profiling Interface

Add the following to `motor_coordinator_config` in `user_config.json`:

```json
{
  "motor_coordinator_config": {
    "profiling_config": {
      "enable": true,
      "request_timeout_seconds": 10.0,
      "max_targets": 1024
    }
  }
}
```

For the parameter description, see [profiling_config fields](../configuration/config_reference.md#motor_coordinator_config).

### Enabling the Profiler on the Engine

Add `profiler-config` to the engine configuration (`engine_config` of `motor_engine_prefill_config` / `motor_engine_decode_config` / `motor_engine_union_config`):

```json
{
  "profiler-config": {
    "profiler": "torch",
    "torch_profiler_dir": "./vllm_profile",
    "torch_profiler_with_stack": false
  }
}
```

If an engine does not provide the profiling interface and returns HTTP `404`, the Coordinator marks that target as `failed`, returns the error in `detail`, and continues processing other targets.

## Interface Format

**Request type**: `POST`

| Interface | Method | Purpose |
|------|------|------|
| /profiling/start | POST | Starts profiling on the selected targets and returns per-target results |
| /profiling/stop | POST | Stops the current profiling on the matched targets and returns per-target results |

**IP/Port**: Same as `GET /metrics`; uses the Coordinator Observability port:

- Service address: `api_config.coordinator_api_host`. Pod IP is used by default, and `127.0.0.1` is used when it cannot be obtained.
- Port: `api_config.coordinator_obs_port`, defaulting to `1027`; in Kubernetes deployment, the `nodePort` of `mindie-motor-coordinator-obs` is used, defaulting to `31017`.
- Protocol: `https` is used when `mgmt_tls_config.enable_tls=true`; otherwise, `http` is used.

### Target Selection Parameters

`POST /profiling/start` and `POST /profiling/stop` use the same set of target selection parameters, and multiple conditions are combined with **AND**:

| Parameter Name | Type | Required | Description |
|--------|------|------|------|
| service | string | No | Model service name, corresponding to the instance `model_name`. When omitted, all services are matched. |
| roles | array[string] | No | P/D role filter: `prefill` / `decode` / `union` / `encode`. During filtering, `both`, `hybrid`, and `union` are equivalent, and the response retains the original role label of the instance. When omitted, all roles are matched. |
| instances | array[int] | No | List of instance IDs, i.e., `instance_id` in metrics. When omitted, all instances after service/role filtering are matched. |
| dps | array[int] \| object | No | DP rank filter, i.e., `dp_rank` in metrics (`Endpoint.id`).<br>Array form: applies the same set of DP ranks to each selected instance;<br>Object form: `{"instance ID": [DP rank, ...]}`, profiling only the instance/DP combinations listed in the object. |
| profiler_options | object | No | Supported only by `POST /profiling/start`. JSON parameters passed through to the engine `/start_profile`, such as `profile_prefix`. The Coordinator appends target dimension suffixes to the prefix. |

Target resolution rules:

- By default (when no selection parameters are passed), all routable DPs of all available instances are profiled; `headless` endpoints do not participate.
- HTTP `400` is returned when `instances` contains unknown instance IDs or conflicts with the `service`/`roles` filter.
- The `dps` array form requires every selected instance to have all the listed DP ranks; otherwise, HTTP `400` is returned. HTTP `400` is also returned when the object form lists unknown instances or instances that are not selected. The object form means "profile only the instance/DP combinations listed in the mapping"; selected instances not listed in the mapping do not participate.
- HTTP `400` is returned when the number of resolved targets exceeds `profiling_config.max_targets`; you need to narrow the selection.
- Before deduplication, the `instances` and `dps` arrays each accept at most 4096 entries. If `dps` is an object, the number of instance keys and the total number of DP ranks in each list are also each at most 4096.
- HTTP `400` is returned when no target matches.

### POST /profiling/start

**Usage Example**

```bash
# Profile all DPs of all Prefill instances
curl -X POST "http://{IP}:{Port}/profiling/start" \
  -H "Content-Type: application/json" \
  -d '{"roles": ["prefill"]}'

# Profile DP 0/1 of instance 0 and DP 2 of instance 1
curl -X POST "http://{IP}:{Port}/profiling/start" \
  -H "Content-Type: application/json" \
  -d '{"service": "deepseek_v3", "instances": [0, 1], "dps": {"0": [0, 1], "1": [2]}}'

# Profile DP 0 of all instances and specify the profiling file prefix
curl -X POST "http://{IP}:{Port}/profiling/start" \
  -H "Content-Type: application/json" \
  -d '{"dps": [0], "profiler_options": {"profile_prefix": "manual_run"}}'
```

**Response Example**

```json
{
  "action": "start",
  "service": "deepseek_v3",
  "succeeded": 2,
  "failed": 0,
  "targets": [
    {
      "service": "deepseek_v3",
      "instance_id": 0,
      "role": "prefill",
      "dp_rank": 0,
      "pod_ip": "xxx.xxx.xxx.xxx",
      "address": "xxx.xxx.xxx.xxx:8000",
      "status": "started",
      "detail": "",
      "profile_prefix": "motor_profile_svc-deepseek_v3_ins-0_role-prefill_dp-0"
    },
    {
      "service": "deepseek_v3",
      "instance_id": 0,
      "role": "prefill",
      "dp_rank": 1,
      "pod_ip": "xxx.xxx.xxx.xxx",
      "address": "xxx.xxx.xxx.xxx:8000",
      "status": "started",
      "detail": "",
      "profile_prefix": "motor_profile_svc-deepseek_v3_ins-0_role-prefill_dp-1"
    }
  ]
}
```

**Output Description**

| Parameter | Type | Description |
|------|------|------|
| action | string | Operation of this request: `start` / `stop`. |
| service | string | Service name selected for this request; an empty string when the selection spans services. |
| succeeded | integer | `start` counts `started`, and `stop` counts `stopped`. |
| failed | integer | Number of targets for which engine confirmation was not successfully received. |
| targets[].service | string | Model service name, consistent with the `model_name` in metrics. |
| targets[].instance_id | integer | Instance ID, consistent with the `instance_id` label of `GET /metrics?type=instance`. |
| targets[].role | string | P/D role, consistent with the `role` label in metrics. |
| targets[].dp_rank | integer | DP rank, consistent with the `dp_rank` label of `GET /metrics?type=dp`. |
| targets[].pod_ip | string | Pod IP where the DP resides, consistent with the `pod_ip` label of `GET /metrics?type=dp`. |
| targets[].address | string | Engine inference endpoint (`host:port`). |
| targets[].status | string | Per-target result: `started` / `stopped` / `failed`. |
| targets[].detail | string | Reason for engine call failure, truncated when too long. An empty string on success. |
| targets[].profile_prefix | string | Profiling prefix delivered to the engine for start requests; an empty string is returned for stop requests. |

### POST /profiling/stop

Uses the same [target selection parameters](#target-selection-parameters) as the start operation. The stop request resolves targets according to the currently available topology and stops the ongoing profiling on the matched engines. An empty object `{}` matches all available targets.

>[!NOTE] NOTE
>The Coordinator processes different start/stop requests serially. Within a single request, at most 8 engines are invoked concurrently, and the next target is processed as soon as any invocation finishes. A failed engine is recorded in the results. If the server-side task is canceled, the Coordinator releases the lock after the already-dispatched invocations return or time out, and skips the remaining targets.

```bash
# Stop the profiling of all current Prefill targets
curl -X POST "http://{IP}:{Port}/profiling/stop" \
  -H "Content-Type: application/json" \
  -d '{"roles":["prefill"]}'
```

The response structure is the same as the start operation, with `action` set to `stop`. Check `targets` to confirm the result of each target; you can narrow the selection and retry targets that did not stop successfully.

## Result Identification

The Coordinator generates a `profile_prefix` for each target in the following format:

```text
motor_profile_svc-<service>_ins-<instance_id>_role-<role>_dp-<dp_rank>
```

Characters in `service` other than `[0-9A-Za-z_.-]` are replaced with `_`. This prefix has a one-to-one correspondence with the metrics dimensions, making it easy to map the collected files under each node's `torch_profiler_dir` back to service/instance/role/DP:

- The automatically generated prefix truncates the service name to reserve space for the instance, role, and DP suffixes. After the caller-provided prefix is appended with dimension suffixes, it must be 1–128 ASCII characters, start with a letter or digit, and contain only letters, digits, dots, underscores, or hyphens. Otherwise, HTTP `400` is returned and no start is dispatched to the engine.
- When the engine supports a dynamic profiling prefix, it uses this `profile_prefix` as the file name prefix of this trace, so the collected files can be retrieved directly by dimension.
- When the engine does not support a dynamic prefix, the collected files are still determined by the engine `profiler-config`; in this case, use the `targets[]` dimensions and `address`/`pod_ip` in the response as the basis for file ownership.

>[!NOTE] NOTE
>
> - Profiling introduces significant runtime overhead. It is recommended to enable it only for the necessary targets for a short time when locating performance issues.
> - HTTP `400` is returned when a single selection contains multiple targets sharing the same engine address; narrow the selection.

## Error Handling

| Scenario | HTTP Status Code |
|------|-------------|
| The profiling interface is disabled (`profiling_config.enable=false`) | 404 |
| Empty request body, invalid JSON, parameter validation failure, or target cannot be resolved | 400 |
| The request contains unknown fields (for example, `roles` misspelled as `role`, or `dps` misspelled as `dp`) | 400 |
| The request body exceeds 1 MiB | 413; the request is rejected as soon as the limit is exceeded during reading |
| Management-plane API Key missing/incorrect (when authentication is enabled) | 401/403 |
| The standby Coordinator receives the request | 503 |
| The instance view on the scheduling side is unavailable or no instance is available | 503 |
| The engine returns an error or the call times out | The target is marked `failed` in the response, with the reason in `detail`. The whole batch still returns HTTP `200`. |

## Monitoring and Follow-up Operations

- Check the per-target results in the start response, then send stress-test or business requests to trigger representative load.
- When reading the response of a start request times out, the engine may have already started profiling. You can send a stop using the original selector.
- Call `POST /profiling/stop` after profiling ends; engines that do not receive a stop command may continue profiling.
- The collected files are located in the `profiler-config.torch_profiler_dir` directory of each engine Pod and can be analyzed with tools such as MindStudio Insight.
