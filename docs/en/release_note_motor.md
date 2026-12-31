# MindIE Motor 3.3.0 Release Notes

[English](https://gitcode.com/Ascend/MindIE-Motor/blob/v3.3.0/docs/en/release_note_motor_en.md)

## Product Version Information

**Table 1** Product version information

| Item | Content |
| --- | --- |
| Product name | MindIE Motor |
| Product version | 3.3.0 |
| Version type | Release |
| Maintenance period | Three months |

## Related Product Version Compatibility

**Table 2** Version compatibility table

| Product name | Version |
| --- | --- |
| MindIE Motor | 3.3.0 |
| MindCluster | 26.3.0 |
| vLLM | v0.34.0 |
| vLLM Ascend | releases/v0.34.0 |
| MemCache | 1.5.0 |
| Mooncake | 0.3.14.post1 |

## Version Compatibility Notes

MindIE Motor must be used with the matching versions of each component. Do not mix components across versions.

> [!NOTE] Note
> "/" in the tables below means incompatible and "Y" means compatible.

**Table 3** MindIE Motor and MindCluster version compatibility

| MindIE Motor | 26.0.X | 26.1.X | 26.2.X | 26.3.X |
| --- | --- | --- | --- | --- |
| 3.0.0 | Y | / | / | / |
| 3.1.0 | Y | Y | / | / |
| 3.2.0 | Y | Y | Y | / |
| 3.3.0 | Y | Y | Y | Y |

**Table 4** MindIE Motor and vLLM Ascend version compatibility

| MindIE Motor | releases/v0.18.0 | releases/v0.23.0 | releases/v0.30.0 | releases/v0.34.0 |
| --- | --- | --- | --- | --- |
| 3.0.0 | Y | / | / | / |
| 3.1.0 | Y | Y | / | / |
| 3.2.0 | Y | Y | Y | / |
| 3.3.0 | Y | Y | Y | Y |

## Version Usage Notes

None

## 3.3.0 Update Description

### New Features

- Added the Kubernetes [RoleBasedGroup (RBG) deployment mode](../zh/user_guide/deployment/k8s/README.md), supporting manual scaling and HPA-based automatic scaling.
- Supported configuring [custom scheduler algorithm plugins](../zh/user_guide/features/inference_scheduling/scheduler_policy_plugin.md) per inference role to rank that role's candidate inference endpoints. On plugin exception, timeout, or busy, Motor automatically falls back to the role's built-in scheduling policy.
- Added the [KV migration](../zh/user_guide/features/inference_scheduling/kv_cache_store/kv_migration.md) feature, supporting migrating KV cache in MemCache before instance proactive scale-in or fault reconfiguration, for reuse by subsequent requests.
- Added [engine fast recovery](../zh/user_guide/features/fault_tolerance/fast_recovery.md), supporting HBM UCE in-place recovery and token re-inference after Lingqu network faults.
- Supported [managing third-party vLLM inference instances](../zh/user_guide/deployment/third_party_engine_integration.md) through the Controller, providing fault awareness, alarms, and fault isolation.
- Supported a [standalone Coordinator](../zh/user_guide/deployment/standalone.md) integrating the SGLang inference engine, forwarding requests to existing Prefill and Decode instances.
- Enhanced the KV Conductor's [shared-pool awareness](../zh/user_guide/features/inference_scheduling/kvcache_affinity.md), supporting querying the shared pool's global cache hit situation and counting remote hits into the scheduling score per the configured weights.
- Supported per-instance [multi-bucket dynamic scheduling](../zh/user_guide/features/inference_scheduling/dynamic_bucket.md), dynamically selecting the target bucket by the request's input token count and each bucket's load.
- Supported deploying a [MemCache standalone DRAM pool](../zh/user_guide/features/inference_scheduling/kv_cache_store/memcache.md) in the Device UB scenario of the Ascend 950PR products.

### Modified Features

- [Render](../zh/user_guide/features/inference_scheduling/render.md) now uses the Rust backend by default. In vLLM deployments, when KV Cache affinity scheduling is on and `render_config.enable` is not explicitly set, Motor enables Render automatically.
- vLLM [simulated-inference health probing](../zh/user_guide/configuration/config_reference.md) now supports a separately configured first warm-up timeout (`health_check_config.virtual_inference_warmup_timeout`), default 300 seconds. The periodic simulated-inference timeout (`virtual_inference_timeout`) still defaults to 5 seconds.
- The Coordinator's [readiness probe](../zh/user_guide/api/management_interfaces.md) (`GET /readiness`) now uses the same routing judgment logic as inference requests. In PD-disaggregated deployment, when only one side's instances are available, the probe returns not ready.

### Removed Features

- Removed MindIE Motor's original RankTable generation and management mechanism. The Controller now uses the physical device IDs reported by NodeManagers to determine device ownership.
- Removed the [MemCache](../zh/user_guide/features/inference_scheduling/kv_cache_store/memcache.md) client configuration item `kv_cache_store_config.local_config_path`. Migrate custom paths to the environment variable `MMC_LOCAL_CONFIG_PATH`; the default path is used when unset.

### Interface Change Notes

- **Added the [profiling interface](../zh/user_guide/api/profiling_interface.md)**. O&M personnel can call `POST /profiling/start` to start collection and `POST /profiling/stop` to stop it through the Coordinator's observability port. Both interfaces support selecting the profiling target by service, instance, DP rank, or inference role (Prefill, Decode).
- **Unified HTTP error response format**. For the public inference interfaces and the Controller's resource inventory, metrics, and alarm query interfaces, Motor's HTTP 4xx and 5xx error responses uniformly return the error message (`message`), error type (`type`), related parameters (`param`), and error code (`code`) in an `error` object. Complete non-empty error response bodies returned by the upstream inference engine are still passed through as-is.
- **Added the [third-party instance adoption interface](../zh/user_guide/deployment/third_party_engine_integration.md)**. A node agent can register externally started inference instances to the Controller via `POST /controller/adopt_instance`. `agent_type=external` supports vLLM only.
- **Added the [KV Conductor metrics query interface](../zh/user_guide/features/maintenance_testing_security/scheduling_observability.md)**. `GET /metrics` can collect Prometheus metrics such as cache query counts, per-stage durations, index and event sequence numbers.

### Resolved Issues

- Fixed a possible server-side file read when a multimodal request specifies a local file via `image_url.url`. Local paths are now rejected.
- Fixed a possible misjudgment of the PD scheduling mode when MooncakeConnectorV2 enables layer-wise transfer (`use_layerwise=true`).
- Fixed a possible erroneous deletion of valid cache block records on other storage media when KV Conductor evicts cache.
- Fixed a possible residual invalid record in KV Conductor after repeated cache block offload in multi-DP scenarios.
- Fixed a possible node-matching failure of KV Conductor in IPv6 deployments.
- Fixed an instance registration failure caused by DP rank changes after Pod fault rebuild.
- Fixed a possible premature interruption of in-flight requests during fault information collection or token re-inference that does not require abort.

### Known Issues

None

## Upgrade Impact

### Impact of the Upgrade Process on the Current System

- Impact on services

  Services may be interrupted during the upgrade; reserve a maintenance window.

- Impact on network communication

  No impact on network communication.

### Impact After the Upgrade on the Current System

- Impact on services

  After the upgrade, clients and alerting rules that depend on the original HTTP error response format may fail to extract error information. Adjust the parsing logic per "Interface Change Notes".

  Multimodal requests that pass images via server-local paths may fail. Change the images to Base64 data URIs before upgrading.

- Impact on network communication

  No impact on network communication.

- Additional impact when upgrading to the master branch

  Complete the following client adaptations before upgrading.

  - Removed the `X-Agent-Hint` request-header entry; lifecycle state now passes through the request body's `agent_hint.session.state`.
  - Removed the public `/agent-status` route.
  - Removed the `agent_status_config.require_infer_auth`, `kvc_lifecycle_config.idle_offload_s`, `kvc_lifecycle_config.idle_evict_s`, and `kvc_lifecycle_config.offload_kv_usage_high_water` configuration items; these keys in existing configurations are ignored with a deprecation warning, and lifecycle actions are now driven by the in-request session state.
  - `cache_control.type=pin` has been removed: requests from legacy clients still sending `pin` do not fail — the `pin` semantics are silently dropped and the KV may be evicted early. Before upgrading, run
    `kubectl logs -n <namespace> <coordinator-pod> | grep -cE "Invalid cache_control\.type=.*dropping cache_control|cache_control\.type=.*not engine-representable"`
    to count the existing `pin` traffic, and change it to `ephemeral` before upgrading.

## Virus Scanning and Vulnerability Patch List

### Virus Scanning Results

Passed virus scanning; no viruses found.

### Vulnerability Patch List

None

## Revision History

| Document version | Release date | Change description |
| --- | --- | --- |
| 01 | 2026-12-31 | 3.3.0 version released |
