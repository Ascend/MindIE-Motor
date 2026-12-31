# Coordinator

This document introduces the Coordinator's process model and responsibilities, startup and shutdown order, process behavior in active/standby mode, the Obs process, Router strategy selection, and configuration and error logs. It is intended for developers and O&M personnel who need to deploy, configure, and troubleshoot the Coordinator.

## Feature Introduction

The Coordinator process entry is `motor/coordinator/main.py`: the asynchronous `main()` constructs `CoordinatorConfig.from_json()`, optionally calls `reconfigure_logging`, then creates and runs **`CoordinatorDaemon`** (`motor/coordinator/daemon/coordinator_daemon.py`).

### Process Model and Responsibilities

Historical versions split Scheduler, Mgmt, Inference, and Obs into four subprocess types; the current version has merged the scheduling control plane into Mgmt and moved the scheduling hot path to the Inference Worker's local policy computation and Rust shared-memory accounting. Therefore, when troubleshooting the current version, understand it as the **Daemon parent process + the three subprocess types Mgmt / Obs / Inference**; do not look for a separate Scheduler PID. There can be multiple Inference Workers, with a total process count of `3 + num_workers` (excluding external services like the Render sidecar); with `num_workers=1`, four processes.

`CoordinatorDaemon` uniformly manages the three subprocess types (key names in `motor/coordinator/process/constants.py`):

| Process dictionary key (constant / value) | Manager class | Description |
|--------|--------|------|
| PROCESS_KEY_MGMT ("MgmtProcess") | MgmtProcessManager | Manages HTTP + control plane (instance membership table, circuit breaking, precision global latch, schema-4 workload SHM, ZMQ ROUTER/PUB) |
| PROCESS_KEY_OBS ("ObsProcess") | ObsProcessManager | Independently collects, aggregates, and exposes metrics, querying instance state through the Mgmt control plane |
| PROCESS_KEY_INFERENCE ("InferenceWorkers") | InferenceProcessManager | Inference Workers: OpenAI/Anthropic HTTP; the scheduling hot path scores locally then does CAS accounting on the Rust POSIX SHM |

There is no separate Scheduler subprocess. The IPC path names remain `scheduler_frontend` / `scheduler_instance_pub` (bound by Mgmt; the historical naming is unchanged).

![Coordinator process model: Daemon manages Mgmt, Obs, and Inference Workers](../../../zh/imgs/coordinator_process_model.svg)

The Router in the figure runs inside the Inference Worker, not as a separate subprocess. `scheduler_frontend` / `scheduler_instance_pub` are historical IPC names; do not infer from them that a separate Scheduler still exists. The Controller's instance-table update path is management interface -> Mgmt updates instances and shared memory -> PUB notifies Workers to refresh local views.

### Startup and Shutdown Order

The start/stop constants come from `motor/coordinator/process/constants.py`:

- `START_ORDER = [MgmtProcess, ObsProcess, InferenceWorkers]`
- `STOP_ORDER = [InferenceWorkers, ObsProcess, MgmtProcess]`

`CoordinatorDaemon.run()` first creates the process managers, then `_start_processes()` sequentially calls each manager's `start()` for Mgmt -> Obs -> Inference, initiating subprocess startup.

`BaseProcessManager.start()` only checks whether the process is alive after launching it, without waiting for Mgmt's ZMQ socket binding, the workload shared-memory creation, or readiness. Therefore, **the startup call order neither guarantees dependencies are ready nor the completion order of component initialization**: subprocess initialization can proceed concurrently with later process launches; if a manager's start fails or raises, `_start_processes()` logs the error and still tries the later managers.

Each subprocess completes the following in its own initialization flow:

- Mgmt binds the ZMQ ROUTER/PUB and creates the workload shared memory for other processes to connect.
- Obs connects to the control plane and starts metric collection.
- Inference Workers connect to the control plane and shared memory, listening on the shared inference port; multiple Workers use `SO_REUSEPORT`.

Actual connection, waiting, retry, and failure behavior should be based on the corresponding component code and process logs, combined with the management port's `/readiness` to judge whether the service is ready; readiness of dependencies cannot be inferred from the startup call order or process liveness alone.

Normal exit stops Inference -> Obs -> Mgmt per `STOP_ORDER`, avoiding destroying the control plane and shared memory first. `BaseProcessManager` executes `terminate()` -> `join(timeout)` on the subprocess, then `kill()` if still alive; this is the process termination order and does not mean all in-flight requests have completed.

Subprocesses are monitored by `SubprocessSupervisor`; the Daemon main loop handles signals and exits (see the latter half of `CoordinatorDaemon.run`).

### Process Behavior in Active/Standby Mode

With `standby_config.enable_master_standby` enabled, the active and standby nodes each have their own Daemon, Mgmt, Obs, and Workers.

The current implementation **starts all three subprocess types before the leader election**, including the Inference Workers on the standby node; the initial role shared memory is written as standby, and only the node that acquires the master role should report the service ready. Therefore, "Worker PID exists" does not mean "this node has become the master".

| Phase / callback | Mgmt / Obs | Inference Workers | Role and service behavior |
|---|---|---|---|
| Initial startup, master lock not yet acquired | Both sides started | Pre-started on both sides | Initial role is standby; the standby node does not become ready due to pre-start. |
| _on_become_master() | Keeps running | Calls `start()`; keeps running if already | Writes the master role first, then ensures the inference processes are started. |
| _on_become_standby() | Keeps running | Stops in the stop order, excluding Mgmt / Obs | Writes the standby role, revoking the master node's service eligibility. |
| _on_master_lock_unhealthy() | Keeps running | Not stopped in this callback | Writes the isolated role, making readiness fail first. |
| _on_master_lock_healthy() | Keeps running | Not rebuilt in this callback | Writes back the master role. |
| Daemon exit | Stops Obs then Mgmt in order | Stops first | Stops StandbyManager, then finally cleans the role shared memory. |

`_get_supervised_keys()` includes all three process types on both the active and standby sides; process monitoring and the master-role readiness are different mechanisms. Determine traffic ownership by combining the management port's `/readiness`, the role state, and process logs; do not check only Obs `/health`.

For the inference-plane OpenAI-compatible paths, see [service interfaces](../../../zh/user_guide/api/service_interfaces.md). For vLLM layerwise metaserver behavior, see [PD disaggregation](../../design/pd_disaggregation.md). For the scheduling hot path (Rust SHM CAS, removal of the Scheduler process), see the [Coordinator scheduling hot path Rust refactor](../../design/coordinator_scheduler_rust.md).

### Pre-Routing Token Processing

With Render enabled, the Coordinator preferentially uses the configured vLLM Render service to process Chat Completions and Completions before routing, and reuses the token IDs for context budget, KV Cache affinity scheduling, and P/D routing. When the user explicitly configures `render_config.enable`, that value prevails; when unconfigured, a vLLM-deployed Prefill using `kv_cache_affinity` scheduling enables Render by default. With only Render and context budget enabled, the local tokenizer is loaded lazily at Render fallback; if KV affinity, dynamic bucketing, or a Conductor service is also enabled, the local tokenizer is still loaded at initialization. An unavailable or invalid Render response falls back automatically, without affecting Coordinator startup. For configuration and operations, see [Render tokenization capability deployment](../../../zh/user_guide/features/inference_scheduling/render.md).

Plain-text requests reuse Render token IDs in both streaming and non-streaming scenarios. With `enable_token_only_decode=false`, Handoff's Prefill uses the token-only interface and Decode uses vLLM's native OpenAI response; Trigger's P/D both use the native OpenAI API, with Prefill injecting the Render token IDs into the request, avoiding the two ends' request ID prefixes differing and failing to match completion notifications. Union also injects the token IDs into native OpenAI requests. Set to `true`, both streaming and non-streaming Decode switch to token-only + Derender. Data obfuscation requires token-only Decode. Streaming Derender requires vLLM >= 0.27.0.

With `context_budget_mode=on`, the final output budget is synchronized into the Render parameters. For configuration and boundary notes, see the [complete parameter description of user_config.json](../../../zh/user_guide/configuration/config_reference.md), [max_tokens adaptation](../../../zh/user_guide/features/inference_scheduling/max_tokens_adaptation.md), and
[KV Cache affinity scheduling](../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md).

### Responses PD Request Parameters

In the vLLM native PD handoff path, the Coordinator sets the Responses request sent to the P instance to `max_output_tokens=1`, `min_tokens=1`, `stream=false`, `background=false`. `min_tokens=1` aligns with Chat/Completion's Prefill behavior, aiming to prevent P's first token from directly outputting EOS. The request sent to the D instance keeps the client's output budget, `min_tokens`, and streaming and background settings; the P rewrite does not modify the original request. Motor is responsible for constructing and forwarding these parameters; the target engine must support Responses' `min_tokens` and use it in sampling.

## Obs Process

`ObsProcessManager` starts an independent `ObservabilityServer`, avoiding the metric collection sharing the same HTTP event loop as inference requests. Obs connects to Mgmt through `SchedulerConnectionManager` and subscribes to instance changes; `MetricsCollector` collects and aggregates metrics from that instance view. The workload shared memory is created by Mgmt; Obs is not the owner of the scheduling control plane.

The three HTTP ports are configured by `api_config`, with the following defaults; the actual configuration and Service mapping prevail at deployment.

| Process | Configuration field | Default port | Main use |
|---|---|---|---|
| Inference | coordinator_api_infer_port | 1025 | Inference interfaces like /v1/chat/completions |
| Mgmt | coordinator_api_mgmt_port | 1026 | Control interfaces like /startup, /liveness, /readiness, instance refresh |
| Obs | coordinator_obs_port | 1027 | /metrics, /instances, /health |

Obs endpoints and check scope:

| Request | Meaning and notes |
|---|---|
| GET /metrics | Returns the full Prometheus metrics by default; the query parameters `type`, `role`, `format` are validated by the collector. |
| GET /metrics?type=instance | Gets instance metrics, replacing the old `/instance/metrics`. |
| GET /instances | Queries the authoritative instance state from Mgmt through the control plane; returns 503 when the control plane is unavailable; carries `X-Motor-Management-Key` when the management API Key is enabled. |
| GET /health | Returns the Obs HTTP service health, not representing the master role being ready or inference being end-to-end available. |
| GET /instance/metrics | Deprecated, returning 410 with an alternative endpoint hint. |

At lifecycle startup, Obs connects to the control plane and starts `MetricsCollector`; at exit, it stops collection, detaches the scheduler-metrics shared-memory Reader, then disconnects from the control plane. If inference is normal but metrics are abnormal, first check the Obs process, the actual Obs port, the IPC connection to Mgmt, and the engine metric collection logs — do not just restart the Inference Workers.

## Router Strategy Selection

The Router decides whether a request goes through "P/D disaggregated cooperation" or "single-instance inference"; the scheduling policy decides which candidate instance is chosen. Do not conflate the two: `select_router_class()` selects the Router by the real-time roles, compatibility, and circuit-breaking state, not by fixing a Python class via configuration. Precision probes and user traffic share the same entry.

### Selecting the Router by the Online Topology

| Real-time available topology / condition | Selection | Use case |
|---|---|---|
| A protocol-compatible, non-circuit-broken P/D pair exists | `UnifiedPDRouter` | Disaggregated deployment, coordinating Prefill, KV transfer, and Decode by the engine's native protocol |
| No available P/D pair, fallback allowed, non-circuit-broken U/P candidates exist | `PDHybridRouter` | Colocation or disaggregated service fallback, one instance completing prefill+decode |
| No available P/D pair, fallback allowed, only supported vLLM D candidates exist | `PDHybridRouter` | D must report the connector-derived `decode_colocation`, completing the full inference locally |
| All candidates unavailable / circuit-broken, or the fallback conditions unmet | HTTP 503 | Check instance registration, circuit breaking, engine, and capability compatibility |

The judgment order first finds a compatible P/D pair, then evaluates the fallback gate. The fallback candidate priority is **U -> P -> D**. `scheduler_config.enable_pd_separation_fallback_to_hybrid` defaults to `true`; when reading the engine configuration, if either P/D side has PP > 1 or Decode enables recalculation, this switch is force-disabled. Once disabled, a disaggregated deployment returns 503 when no P/D pair is available. Colocated deployment is identified by the presence of `deploy_config.hybrid_instances_num` and can go through the U/P colocated path. Decode colocation still requires the fallback switch on and is validated by the engine type and `decode_colocation`. Do not equate "only Decode role present" directly with "can fall back".

### Selecting the P/D Coordination Method by Engine Capability

| Engine and instance capability | Coordination | Request order |
|---|---|---|
| vLLM, both ends compatible with `prefill_handoff_decode` | Handoff | Allocate P first and execute Prefill, then allocate D for Decode |
| vLLM, both ends compatible with `concurrent_engine_sync`, e.g. layerwise / trigger | Trigger | Allocate D first; D calls back its Worker's metaserver, and the Worker then allocates P |
| SGLang, compatible bootstrap capability | Bootstrap | Coordinates P/D using SGLang's native bootstrap protocol |

These are protocols and execution plans inside `UnifiedPDRouter`, not three separate Router subprocesses. `dispatch_capabilities` come from instance reporting; the NodeManager derives capabilities from the connector or an explicit `dispatch_profile` — capability must not be freely filled in user configuration to bypass compatibility checks. For the connector allowlist, mixed-capability restrictions, and deployment configuration, see [PD disaggregation: Connector-driven execution plans](../../design/pd_disaggregation.md#connector-driven-execution-plan).

The Trigger callback uses the per-Worker independent metaserver port: default `12000 + worker_index`. It is different from the inference port shared by multiple Workers — the callback must not be sent to the ordinary inference port. `worker_metaserver_base_port=0` disables the metaserver; on bind failure or an unavailable callback address, Trigger requests return 503 while the ordinary inference port keeps running. For the configuration method, see [PD disaggregation](../../design/pd_disaggregation.md).

### Selecting the Scheduling Policy Among Candidate Instances

`scheduler_config.prefill_scheduler_type` is for Prefill / Encode / Union, and `decode_scheduler_type` for Decode; both default to `load_balance`.

For example, adjusting the load balancing policy does not force `PDHybridRouter` to become `UnifiedPDRouter`. The legacy `scheduler_type` is a compatibility field; new configurations should use the P/D fields separately; for KV affinity and Decode dynamic bucketing restrictions, see the [complete parameter description of user_config.json](../../../zh/user_guide/configuration/config_reference.md).

When troubleshooting "wrong Router selected", check in order the roles and health returned by `GET /instances`, the instance capabilities, circuit-breaking state, and the fallback switch, then the P/D scheduling policies. Do not try to pin the Router through the legacy `deploy_mode` field.

## Environment Preparation

- Configuration source: `CoordinatorConfig.from_json()`, usually the merged result of **`motor_coordinator_config`** etc. from the mounted `user_config.json`; the field definitions are in `motor/config/coordinator.py`. For standalone deployment, the entry reads only the environment variable `USER_CONFIG_PATH`.
- For deployment and port conventions, see the [complete parameter description of user_config.json](../../../zh/user_guide/configuration/config_reference.md) and [interface descriptions](../../../zh/user_guide/api/README.md).
- The workload SHM needs `libmindie_workload_shm.so`. `bash build.sh` skips cargo when `lib/*.so` already exists, compiling only when missing and **packing into the wheel** (a missing library forbids producing a package). After changing `.rs`, set `SKIP_WORKLOAD_SHM_BUILD=0`. With cargo + libzmq and a missing `bin/kv-conductor`, kv-conductor is packed too; without libzmq it is automatically skipped (or `SKIP_KV_CONDUCTOR_BUILD=1 bash build.sh`). A missing `.so` makes startup fail loudly, without falling back to the Python ledger.
- For bring-up without depending on the Controller / NodeManager, see [standalone Coordinator deployment](../../../zh/user_guide/deployment/standalone.md).

## Configuration Description

The authoritative field description is the **`motor_coordinator_config`** section of the [complete parameter description of user_config.json](../../../zh/user_guide/configuration/config_reference.md). The Daemon-strongly-related ones in the code include:

- `standby_config.enable_master_standby`: whether to use the active/standby and Infer start/stop branches.
- `scheduler_config`: `prefill_scheduler_type`, `decode_scheduler_type`, and the fallback switch, etc. The inference Router is dynamically selected from the current instance roles and `dispatch_capabilities`, no longer reading `deploy_mode` (see [Router strategy selection](#router-strategy-selection)).
- `inference_workers_config.worker_metaserver_base_port`: the per-Worker independent metaserver port for vLLM layerwise/trigger; default `12000`, `0` disables it. The listen address prefers `POD_IP`, otherwise `coordinator_api_host`. On a port conflict the inference port continues and Trigger returns 503.
- `api_config`: inference port, management port, etc. (per the [interface descriptions](../../../zh/user_guide/api/README.md)).

## Usage Example

```bash
python -m motor.coordinator.main
```

The entry has no extra argparse; the configuration path is decided by `CoordinatorConfig`'s internal resolution logic (if a `config_path` exists, it is printed in the logs).

## Errors and Logs

- `main.py` logs `Server startup failed` with a traceback on startup failure and exits with code `1`.
- Subprocess crashes, restarts, and similar behavior are logged by `SubprocessSupervisor` and the various `ProcessManager` classes; troubleshoot with the in-Pod logs.
- When Worker logs show the native workload SHM failing to attach, check whether Mgmt has created the SHM and whether the image carries `libmindie_workload_shm.so`.

## Related Designs

For the scheduling hot path implementation, see the [Coordinator scheduling hot path Rust refactor](../../design/coordinator_scheduler_rust.md).
