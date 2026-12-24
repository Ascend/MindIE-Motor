# Interface Description

MindIE Motor provides the inference [Service Interface](#service-interface), [Management Interface](#management-interface), [Metrics Interface](#metrics-interface), [Performance Collection Interface](#performance-collection-interface), and [Observation Interface](#observation-interface).

## Service Interface

MindIE Motor provides the following inference service interfaces:

- [OpenAI Chat Completion Interface](./service_interfaces.md#openai-chat-completion-interface): `/v1/chat/completions`
- [OpenAI Responses Interface](./service_interfaces.md#openai-responses-interface): `/v1/responses`
- [OpenAI Completion Interface](./service_interfaces.md#openai-completion-interface): `/v1/completions`
- [Anthropic Messages Interface](./service_interfaces.md#anthropic-messages-interface): `/v1/messages`
- [Anthropic Count Tokens Interface](./service_interfaces.md#anthropic-count-tokens-interface): `/v1/messages/count_tokens`
- [Model List Query Interface](./service_interfaces.md#model-list-query-interface): `/v1/models`

### IP/Port and Configuration of the Service Interface

**Inference Service Interface IP**

- When deployed with Kubernetes, the inference service interface IP uses the host IP or domain name.
- In the Kubernetes cluster, the inference service interface IP uses the IP of the `Coordinator` service.
  - The value comes from the `coordinator_api_host` configuration item in the [user_config.json Configuration File Full Parameters](../configuration/config_reference.md#motor_coordinator_config) configuration file.
  - When this configuration item is absent from the configuration file, the environment variable `POD_IP` of the `Coordinator` service deployment is used.
  - When the environment variable `POD_IP` does not exist or is empty, the default value `127.0.0.1` is used.

**Inference Service Interface Port**

- When deployed with Kubernetes, the inference service interface port uses the `nodePort` defined in the `mindie-motor-coordinator-infer` metadata in the `yaml` file, with a default value of `31015`.
  - When deployed in CRD mode, refer to [`examples/deployer/yaml_template/infer_service_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/infer_service_template.yaml) for the `yaml` file.
  - When deployed in Multi mode, refer to [`examples/deployer/yaml_template/coordinator_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/coordinator_template.yaml) for the `yaml` file.
- In a Kubernetes cluster, the inference service interface port uses the port defined by `coordinator_api_infer_port` in the [user_config.json Configuration File Full Parameters](../configuration/config_reference.md#motor_coordinator_config) configuration file.
  - When this configuration item is absent from the configuration file, the default port `1025` is used.

## Management Interface

MindIE Motor provides the following management interfaces:

- [Startup Probe Interface](./management_interfaces.md#startup-probe-interface): `/startup`
- [Liveness Probe Interface](./management_interfaces.md#liveness-probe-interface): `/liveness`
- [Readiness Probe Interface](./management_interfaces.md#readiness-probe-interface): `/readiness`, used by ras_monitor to query service readiness status.
- [Instance Query Interface](./management_interfaces.md#instance-query-interface): `/instances`
- [Instance Refresh Interface](./management_interfaces.md#instance-refresh-interface): `/instances/refresh`
- [Precision Alarm Status Clearing Interface](./management_interfaces.md#precision-alarm-status-clearing-interface): `/precision/alarm_cleared`
- [DP Scale-Out Recovery Interface](./management_interfaces.md#dp-scale-out-recovery-interface): `POST /controller/fault_tolerance/recover`
- [Third-Party Engine Adoption Interface](../deployment/third_party_engine_integration.md#adoption-registration-interface): `POST /controller/adopt_instance`
- [Root Path Service Information Interface](./management_interfaces.md#root-path-service-information-interface): `/`
- [Health Status Query Interface](./management_interfaces.md#health-status-query-interface): `/health`

>[!NOTE] Note
>
> - Except for instance queries, management interfaces are available only within the Kubernetes cluster and are not exposed outside the cluster.
> - `/instances` is also retained on the internal management port `1026` and exposed externally as a read-only query through the Coordinator Observability port `1027` (K8s nodePort `31017`).
> - `/health` and `/metrics` are mounted on the Coordinator Observability port (`coordinator_obs_port`, default `1027`), **not** on the management interface port (`coordinator_api_mgmt_port`, default `1026`). For details, see [Health Status Query Interface](./management_interfaces.md#health-status-query-interface).
> - `POST /controller/fault_tolerance/recover` is mounted on the Controller API port (`controller_api_port`, default `1026`). The interface is available only when both the scale-out switch `enable_dp_scale_up` and the scale-in switch `enable_dp_scale_down` are enabled.

### Management Interface IP/Port and Configuration

**Management Interface IP**

- In a Kubernetes cluster, the management interface IP uses the IP of the `Coordinator` service.
  - The value comes from the `coordinator_api_host` configuration item in the [user_config.json Configuration File Full Parameters](../configuration/config_reference.md#motor_coordinator_config) configuration file.
  - When this configuration item is absent from the configuration file, the environment variable `POD_IP` of the `Coordinator` service deployment is used.
  - When the environment variable `POD_IP` also does not exist or is empty, the default value `127.0.0.1` is used.

**Management Interface Port**

- In a Kubernetes cluster, the management interface port uses the port defined by `coordinator_api_mgmt_port` in the [user_config.json Configuration File Full Parameters](../configuration/config_reference.md#motor_coordinator_config) configuration file.
  - When this configuration item is absent from the configuration file, the default port `1026` is used.

## Metrics Interface

The monitoring metrics of MindIE Motor are uniformly collected and aggregated by the Coordinator and exposed externally through the Coordinator Observability port. The Metrics Interface is **the only recommended way to obtain metrics**:

- [Metrics Query Interface](./metrics_interfaces.md#interface-format): `/metrics`, supporting aggregated views (`full`/`instance`/`role`/`dp`/`node`) and return formats (Prometheus / OpenTelemetry)
- [Instance Query Interface](./management_interfaces.md#instance-query-interface): `/instances`, used by O&M tools to query instance health status.

>[!NOTE] Note
>
> - Metrics are collected by the Coordinator from each Engine periodically (default 3 seconds) and semantically aggregated. For details, see [Metrics Interface](./metrics_interfaces.md).
> - The `/observability/metrics` endpoint on the Controller side is a deprecated forwarding interface. **For new integrations, use this port directly.** For details, see [Observation Interface](#observation-interface).

### IP/Port and Configuration of the Metrics Interface

**Metrics Interface IP**

- When deployed with Kubernetes, the Metrics Interface IP uses the host IP or domain name.
- Within the Kubernetes cluster, the Metrics Interface IP uses the IP of the `Coordinator` service.
  - The value comes from the `coordinator_api_host` configuration item in the [user_config.json Configuration File Full Parameters](../configuration/config_reference.md#motor_coordinator_config) configuration file.
  - When this configuration item is absent from the configuration file, the environment variable `POD_IP` of the `Coordinator` service deployment is used.
  - When the environment variable `POD_IP` also does not exist or is empty, the default value `127.0.0.1` is used.

**Metrics Interface Port**

- When deployed with Kubernetes, the Metrics Interface port uses the `nodePort` defined in the `mindie-motor-coordinator-obs` metadata in the `yaml` file, with a default value of `31017`.
  - When deployed in CRD mode, refer to [`examples/deployer/yaml_template/infer_service_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/infer_service_template.yaml) for the `yaml` file.
  - When deployed in Multi mode, refer to [`examples/deployer/yaml_template/coordinator_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/coordinator_template.yaml) for the `yaml` file.
- Within a Kubernetes cluster, the Metrics Interface port uses the port defined by `coordinator_obs_port` in the [user_config.json Configuration File Full Parameters](../configuration/config_reference.md#motor_coordinator_config) configuration file.
  - When this configuration item is absent from the configuration file, the default port `1027` is used.
- The TLS of the Metrics Interface is controlled by `mgmt_tls_config.enable_tls`.

>[!NOTE] Note
>The Metrics Interface port (`coordinator_obs_port`, default `1027`) and the Controller Observation Interface port (`observability_api_port`, default `1027`) share the same default value, but they belong to different components and different services: the Metrics Interface is located on the Coordinator (nodePort `31017`), while the Observation Interface is located on the `Controller` (nodePort `31027`). Take care to distinguish them when using them.

## Performance Collection Interface

Profiling (performance collection) is triggered uniformly by the Coordinator. It supports selecting collection targets by service, instance, DP within an instance, and P/D role, and the collection configuration and results use the same dimension identifiers as metrics:

- [Start Collection Interface](./profiling_interface.md#post-profilingstart): `POST /profiling/start`
- [Stop Collection Interface](./profiling_interface.md#post-profilingstop): `POST /profiling/stop`

>[!NOTE] Note
>
> - The Performance Collection Interface is located on the Coordinator Observability port (`coordinator_obs_port`, default `1027`; K8s nodePort default `31017`). It is disabled by default and takes effect only after `motor_coordinator_config.profiling_config.enable=true` is configured.
> - The engine must configure `profiler-config` in `engine_config` (vLLM Ascend PyTorch Profiler). When an engine call fails, the target returns `failed`, and the reason is given in `detail`.
> - Collection result files are written by each engine to its own `profiler-config.torch_profiler_dir`. The interface returns the `service` / `instance_id` / `role` / `dp_rank` and `profile_prefix` of each target for result attribution.

### IP/Port and Configuration of the Performance Collection Interface

**IP**: Same as the [IP of the Metrics Interface](#ipport-and-configuration-of-the-metrics-interface).

**Port**: Uses the Coordinator Observability port, namely `coordinator_obs_port` (default `1027`) or the `nodePort` of `mindie-motor-coordinator-obs` in K8s (default `31017`).

**TLS and Authentication**: TLS is controlled by `mgmt_tls_config.enable_tls`; when `mgmt_api_key_config.enable_api_key` is enabled, `X-Motor-Management-Key` must be carried.

## Observation Interface

The Controller observation interface provides O&M observation data such as the model service inventory and alarms (**excluding metrics**; for metrics, use the [Metrics Interface](#metrics-interface)):

- [Model Service Inventory Query Interface](./observability_interface.md#model-service-inventory-query-interface): `/observability/inventory`
- [Alarm Query Interface](./observability_interface.md#alarm-query-interface): `/observability/alarms`
- [Connecting to the CCAE Frontend Platform](./observability_interface.md#connecting-to-the-ccae-frontend-platform)

>[!NOTE] Note
>
> - `/observability/metrics` is deprecated: this interface is a proxy that forwards to the Coordinator `/metrics` and is retained only for compatibility. For new integrations, use the [Metrics Interface](#metrics-interface) directly.
> - The observation interface is disabled by default and takes effect only after `observability_config.observability_enable=true` is configured. In active/standby mode, only the primary Controller provides query capabilities externally.

### IP/Port and Configuration of the Observation Interface

**Observation Interface IP**

- When deployed with Kubernetes, the Observation Interface IP uses the host IP or domain name.
- Within the Kubernetes cluster, the Observation Interface IP uses the IP of the `Controller` service.
  - The value comes from the `controller_api_host` configuration item in the [user_config.json Configuration File Full Parameters](../configuration/config_reference.md#motor_controller_config) configuration file.
  - When this configuration item is absent from the configuration file, the environment variable `POD_IP` of the `Controller` service deployment is used.
  - When the environment variable `POD_IP` also does not exist or is empty, the default value `127.0.0.1` is used.

**Observation Interface Port**

- When deployed with Kubernetes, the Observation Interface port uses the `nodePort` defined in the `mindie-motor-observability` metadata in the `yaml` file, with a default value of `31027`.
  - When deployed in CRD mode, refer to [`examples/deployer/yaml_template/infer_service_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/infer_service_template.yaml) for the `yaml` file.
  - When deployed in Multi mode, refer to [`examples/deployer/yaml_template/controller_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/controller_template.yaml) for the `yaml` file.
- In the Kubernetes cluster, the Observation Interface port uses the port defined by `observability_api_port` in the [user_config.json Configuration File Full Parameters](../configuration/config_reference.md#motor_controller_config) configuration file.
  - When this configuration item is absent from the configuration file, the default port `1027` is used.

## Security, Authentication, and Rate Limiting

- Security protocol: When `infer_tls_config.enable_tls` / `mgmt_tls_config.enable_tls` is `true`, the inference/management interface ports use `https`.
- Management plane authentication: When `mgmt_api_key_config.enable_api_key=true`, the instance query, instance refresh, precision alarm status clearing, and performance collection interfaces must carry `X-Motor-Management-Key`; the probe interfaces are exempt from authentication. The key is provided by the file specified by `api_key_file`.
- Request headers:
  - Required: `Content-Type: application/json`
  - Optional: API Key
    - Takes effect on `/v1/completions`, `/v1/chat/completions`, `/v1/responses`, `/v1/messages`, and `/v1/messages/count_tokens`
    - Header name: `api_key_config.header_name` (default `Authorization`)
    - Prefix: `api_key_config.key_prefix` (default `Bearer`)
- Rate limiting (optional): Enabled when `rate_limit_config.enable_rate_limit=true`; returns `429` when the limit is exceeded. For the mechanism and configuration, see [Service Rate Limiting](../features/fault_tolerance/rate_limiting.md).

## HTTP Error Response

When the inference interfaces and the Controller's inventory, metrics, and alarms query interfaces return HTTP `4xx/5xx`, the response body is handled as follows:

- **Upstream inference engine error**: When an inference interface receives a complete non-empty HTTP `4xx/5xx` response body from the upstream inference engine, Motor passes through the status code and raw response body as-is, without wrapping or modifying fields, and retains key response headers (`Content-Type`, `Retry-After`, `Request-Id`, `X-Request-Id`).
- **Motor internal errors and Controller observation interface errors**: Errors intercepted or generated by Motor itself (such as pre-request parameter validation, authentication, method mismatch, request body size exceeded, rate limiting, no available instances, transmission timeout, truncation fallback, and errors from the Controller's inventory, metrics, and alarms query interfaces) uniformly return the following four-field JSON structure:

```json
{
  "error": {
    "message": "Service is not available",
    "type": "Service Unavailable",
    "param": null,
    "code": 503
  }
}
```

| Field | Description |
| --- | --- |
| message | Error description. |
| type | Error type. Motor internal errors use the corresponding HTTP status phrase (for example, `Bad Request`, `Unauthorized`, `Too Many Requests`, `Service Unavailable`); engine errors unwrapped by the Render sidecar retain the original `type`. |
| param | Name of the parameter where the error occurred, or `null` if there is no corresponding parameter. |
| code | Error code. Motor internal errors are integer HTTP status codes; engine errors unwrapped by the Render sidecar retain the original `code` (falling back to an integer HTTP status code when empty). |

The above rules apply consistently to all six public inference interfaces (`/v1/chat/completions`, `/v1/completions`, `/v1/responses`, `/v1/models`, `/v1/messages`, `/v1/messages/count_tokens`). Both the inference interfaces and the Controller observation query interfaces retain the `Allow` response header when a method mismatch returns `405`, and `HEAD` and `OPTIONS` responses are passed through directly. In addition, when an SSE stream has already returned HTTP `200`, a complete JSON object error returned by the upstream engine is passed through as a single-line `data:` event (compressed to a single line when it contains line breaks); errors synthesized by Motor mid-stream also use the four-field structure above.

Normalization buffers at most 64 KiB of the error response body by default; the Coordinator inference interface also links `exception_config.upstream_error_body_max_bytes` (not less than 64 KiB). When the error response body exceeds the buffer limit, an alarm is recorded and `message` falls back to the HTTP status phrase (for example, `Bad Request`). When the inference engine response body exceeds `upstream_error_body_max_bytes`, the forwarding layer first generates a JSON error response with a brief preview of the original text and returns it in the internal error format above.

> [!NOTE] Note
> Older versions of the Motor internal error response body contained fields such as `detail`, and rate limiting responses contained `details`, which are no longer returned in the current version. Rate limiting information can be obtained from the response header `X-RateLimit-*`. To temporarily retain the old format, set `inference_workers_config.normalize_http_errors` or `observability_config.normalize_http_errors` to `false` and restart the corresponding component.
