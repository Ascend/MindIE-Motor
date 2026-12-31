# MindIE Motor 3.3.0 Release Notes

## Product information

**Table 1** Product information

| Item | Value |
| --- | --- |
| Product | MindIE Motor |
| Version | 3.3.0 |
| Release type | Release |
| Maintenance period | Three months |

## Component versions

**Table 2** Component versions

| Product | Version |
| --- | --- |
| MindIE Motor | 3.3.0 |
| MindCluster | 26.3.0 |
| vLLM | v0.34.0 |
| vLLM Ascend | releases/v0.34.0 |
| MemCache | 1.5.0 |
| Mooncake | 0.3.14.post1 |

## Version compatibility

Use MindIE Motor with matching component versions. Do not mix components from different releases.

> [!NOTE] Note
> In the tables below, “/” indicates an unsupported combination and “Y” indicates a supported combination.

**Table 3** MindIE Motor and MindCluster compatibility

| MindIE Motor | 26.0.X | 26.1.X | 26.2.X | 26.3.X |
| --- | --- | --- | --- | --- |
| 3.0.0 | Y | / | / | / |
| 3.1.0 | Y | Y | / | / |
| 3.2.0 | Y | Y | Y | / |
| 3.3.0 | Y | Y | Y | Y |

**Table 4** MindIE Motor and vLLM Ascend compatibility

| MindIE Motor | releases/v0.18.0 | releases/v0.23.0 | releases/v0.30.0 | releases/v0.34.0 |
| --- | --- | --- | --- | --- |
| 3.0.0 | Y | / | / | / |
| 3.1.0 | Y | Y | / | / |
| 3.2.0 | Y | Y | Y | / |
| 3.3.0 | Y | Y | Y | Y |

## Usage notes

None.

## Changes in 3.3.0

Links to the user guide open in Chinese.

### New features

- Kubernetes deployments now support [RoleBasedGroup (RBG)](user_guide/deployment/k8s/README.md) with manual scaling and autoscaling through the Horizontal Pod Autoscaler (HPA).
- Configure [custom scheduling algorithm plugins](user_guide/features/inference_scheduling/scheduler_policy_plugin.md) separately for each inference role to rank its candidate endpoints. If a plugin fails, times out, or is busy, Motor automatically falls back to the built-in scheduling policy for that role.
- Motor now supports [KV cache migration](user_guide/features/inference_scheduling/kv_cache_store/kv_migration.md) in MemCache before planned scale-in or failure-triggered reconfiguration so that subsequent requests can reuse the cached data.
- [Fast engine recovery](user_guide/features/fault_tolerance/fast_recovery.md) supports in-place recovery from uncorrectable HBM errors and token replay after a Unified Bus network failure.
- Support [adopting third-party vLLM inference instances](user_guide/deployment/third_party_engine_integration.md) through the Controller, providing fault detection, alarm, and fault isolation capabilities.
- Support [standalone Coordinator](user_guide/deployment/standalone.md) access to the SGLang inference engine and forwarding requests to existing Prefill and Decode instances.
- Enhance KV Conductor [shared pool awareness](user_guide/features/inference_scheduling/kvcache_affinity.md) to query global cache hits in shared pools and include remote hits in scheduling scores based on the configured weight.
- Support configuring [multi-bucket dynamic scheduling](user_guide/features/inference_scheduling/dynamic_bucket.md) per instance to dynamically select the target bucket based on the number of input tokens in the request and the load of each bucket.
- Support deploying [MemCache standalone DRAM pools](user_guide/features/inference_scheduling/kv_cache_store/memcache.md) in Device UB scenarios for Ascend 950PR series products.

### Changed features

- [Render](user_guide/features/inference_scheduling/render.md) now uses the Rust backend by default. In vLLM deployments, enabling KV cache affinity scheduling automatically enables Render unless `render_config.enable` is explicitly set.
- vLLM [virtual inference health check](user_guide/configuration/config_reference.md) supports configuring the first warmup timeout separately (`health_check_config.virtual_inference_warmup_timeout`), default 300 seconds. The periodic virtual inference timeout (`virtual_inference_timeout`) still defaults to 5 seconds.
- The Coordinator [readiness probe](user_guide/api/management_interfaces.md) (`GET /readiness`) uses the same routing decision logic as inference requests. In PD-disaggregated deployment, if only one side has available instances, the probe returns not ready.

### Removed features

- MindIE Motor no longer generates or manages its own RankTable. The Controller now uses physical device IDs reported by NodeManager to determine device assignments.
- Remove the [MemCache](user_guide/features/inference_scheduling/kv_cache_store/memcache.md) client configuration item `kv_cache_store_config.local_config_path`. Migrate custom paths to the environment variable `MMC_LOCAL_CONFIG_PATH`; the default path is used when it is not set.

### API changes

- **New [profiling endpoints](user_guide/api/profiling_interface.md)**. Operators can call `POST /profiling/start` on the Coordinator’s observability port to start profiling and `POST /profiling/stop` to stop it. Both endpoints let operators select targets by service, instance, DP rank, or inference role (Prefill or Decode).
- **Standard HTTP error format**. For public inference APIs and Controller queries for inventory, metrics, and alarms, Motor now returns HTTP 4xx and 5xx errors in an `error` object with a message (`message`), error type (`type`), affected parameter (`param`), and error code (`code`). Motor still forwards complete, nonempty error response bodies from upstream inference engines unchanged.
- **New [third-party instance adoption interface](user_guide/deployment/third_party_engine_integration.md)**. The node agent can register externally started inference instances with the Controller through `POST /controller/adopt_instance`. `agent_type=external` supports only vLLM.
- **New [KV Conductor metrics query interface](user_guide/features/maintenance_testing_security/scheduling_observability.md)**. Through `GET /metrics`, Prometheus metrics such as cache query counts, stage durations, indexes, and event sequence numbers can be collected.

### Resolved issues

- Multimodal requests could read files on the server by specifying a local path in `image_url.url`. Motor now rejects local paths.
- Fixed an issue where MooncakeConnectorV2 could misjudge the PD scheduling mode when layerwise transmission (`use_layerwise=true`) was enabled.
- Fixed an issue where KV Conductor could mistakenly delete valid cache block records on other storage media when evicting cache.
- Fixed an issue where KV Conductor could retain invalid records after cache blocks were repeatedly unloaded in multi-DP scenarios.
- Fixed an issue where KV Conductor could fail to match nodes correctly during IPv6 deployment.
- Fixed an issue where DP rank changes after Pod fault reconstruction caused instance registration failure.
- Fixed an issue where in-flight requests could be interrupted prematurely during fault information collection or token replay that does not require aborting requests.

### Known issues

None.

## Upgrade impact

### During the upgrade

- Impact on applications

  Service may be interrupted. Schedule a maintenance window.

- Impact on network communication

  Network communication is unaffected.

### After the upgrade

- Impact on applications

  Clients and alert rules that rely on the previous HTTP error format may no longer extract error messages correctly. Update the parsing logic as described in “API changes”.

  Multimodal requests that reference images by local paths on the server may fail. Before upgrading, update those requests to send images as Base64 data URIs.

- Impact on network communication

  Network communication is unaffected.

## Virus scan and vulnerability fixes

### Virus scan results

The virus scan passed. No viruses were detected.

### Vulnerability fixes

None.

## Revision history

| Revision | Release date | Description |
| --- | --- | --- |
| 01 | 2026-12-31 | Release of version 3.3.0 |
