# Coordinator

This document introduces the process model and responsibilities of Coordinator, its startup and shutdown sequence, process behavior in master-standby mode, the Obs process, Router policy selection, and configuration and error logs. It is intended for developers and O&M personnel who need to deploy, configure, and troubleshoot Coordinator.

## Feature Introduction

The Coordinator process entry point is `motor/coordinator/main.py`: in the asynchronous `main()`, it constructs `CoordinatorConfig.from_json()`, calls `reconfigure_logging` as needed, and then creates and runs **`CoordinatorDaemon`** (`motor/coordinator/daemon/coordinator_daemon.py`).

### Process Model and Responsibilities

Historical versions split Scheduler, Mgmt, Inference, and Obs into four types of subprocesses. The current version has merged the scheduling control plane into Mgmt and moved the scheduling hot path to local policy computation and Rust shared-memory accounting in the Inference Worker. Therefore, when troubleshooting the current version, understand it as a **Daemon parent process plus three types of subprocesses: Mgmt / Obs / Inference**; do not look for a separate Scheduler PID. Inference can have multiple Workers, so the total number of processes is `3 + num_workers` (excluding external services such as the Render Sidecar); when `num_workers=1`, there are four processes.

`CoordinatorDaemon` is responsible for uniformly managing the three types of subprocesses (key names are defined in `motor/coordinator/process/constants.py`):

| Process Dictionary Key (Constant Name / Value) | Management Class | Description |
|--------|--------|------|
| PROCESS_KEY_MGMT (`"MgmtProcess"`) | MgmtProcessManager | Manages HTTP and the control plane (instance membership table, circuit breaker, global precision latch, schema-4 workload SHM, and ZMQ ROUTER/PUB). |
| PROCESS_KEY_OBS (`"ObsProcess"`) | ObsProcessManager | Independently collects, aggregates, and exposes metrics, and queries instance status through the Mgmt control plane. |
| PROCESS_KEY_INFERENCE (`"InferenceWorkers"`) | InferenceProcessManager | Inference Workers: OpenAI/Anthropic HTTP; the scheduling hot path scores locally and then performs CAS accounting on the Rust POSIX SHM. |

There is no independent Scheduler subprocess. The IPC path names are still `scheduler_frontend` / `scheduler_instance_pub` (bound by Mgmt; the historical names are unchanged).

![Coordinator process model: Daemon manages Mgmt, Obs, and Inference Workers](../../imgs/coordinator_process_model.svg)

The Router in the figure runs inside the Inference Worker, not as a separate subprocess. `scheduler_frontend` / `scheduler_instance_pub` are historically used IPC names and cannot be taken as evidence that a separate Scheduler still exists. The path through which Controller updates the instance table is: management interface → Mgmt updates instances and shared memory → PUB notifies Workers to refresh their local views.

### Startup and Shutdown Sequence

The startup and shutdown constants come from `motor/coordinator/process/constants.py`:

- `START_ORDER = [MgmtProcess, ObsProcess, InferenceWorkers]`
- `STOP_ORDER = [InferenceWorkers, ObsProcess, MgmtProcess]`

`CoordinatorDaemon.run()` first creates the process managers, and then `_start_processes()` calls the `start()` of each manager in the order Mgmt → Obs → Inference to initiate subprocess startup.

`BaseProcessManager.start()` only checks whether the process is alive after starting the subprocess; it does not wait for the Mgmt ZMQ socket to be bound, the workload shared memory to be created, or readiness to succeed. Therefore, **the startup call order does not guarantee that dependencies are ready, nor does it guarantee the order in which component initialization completes**: subprocess initialization can proceed concurrently with the startup of subsequent processes; when a manager fails to start or throws an exception, `_start_processes()` logs the error and still continues to attempt the subsequent managers.

Each subprocess completes the following work in its own initialization flow:

- Mgmt binds the ZMQ ROUTER/PUB and creates the workload shared memory for other processes to connect to.
- Obs connects to the control plane and starts metric collection.
- Inference Workers connect to the control plane and shared memory, and listen on the shared inference port; multiple Workers use `SO_REUSEPORT`.

Actual connection, waiting, retry, and failure behavior should be determined by the corresponding component code and process logs, combined with the management port `/readiness` to judge whether the service is ready; dependency availability cannot be inferred solely from the startup call order or process liveness.

A normal exit stops Inference → Obs → Mgmt in `STOP_ORDER`, avoiding destroying the control plane and shared memory first. `BaseProcessManager` performs `terminate()` → `join(timeout)` on the subprocess, and then `kill()` if it is still alive; this is the process termination order and does not mean that all in-flight requests are necessarily completed.

Subprocesses are monitored by `SubprocessSupervisor`; the Daemon main loop handles signals and exits (see the latter part of `CoordinatorDaemon.run`).

### Process Behavior in Master-Standby Mode

After `standby_config.enable_master_standby` is enabled, the master and standby nodes each have their own Daemon, Mgmt, Obs, and Workers.

The current implementation **starts the three types of subprocesses before leader election**, including the Inference Workers on the standby node; the initial role is written to shared memory as standby, and only the node that obtains the master role should report ready to the service. Therefore, "a Worker PID exists" does not mean "that node has become the master node".

| Phase / Callback | Mgmt / Obs | Inference Workers | Role and Service Behavior |
|---|---|---|---|
| Initial startup, before acquiring the master lock | Both sides started | Both sides pre-started | The initial role is standby; the standby node does not become ready due to pre-starting. |
| _on_become_master() | Keep running | Call `start()`; if already running, keep it | Write the master role first, then ensure the inference processes are started. |
| _on_become_standby() | Keep running | Stop in shutdown order, excluding Mgmt / Obs | Write the standby role first, revoking the master node's service eligibility. |
| _on_master_lock_unhealthy() | Keep running | Not stopped in this callback | Write the isolated role, causing readiness to fail first. |
| _on_master_lock_healthy() | Keep running | Not rebuilt in this callback | Write the master role back. |
| Daemon exit | Stop Obs, then Mgmt in order | Stopped first | Stop StandbyManager, and finally clean up the role shared memory. |

`_get_supervised_keys()` includes all three types of processes on both the master and standby sides; process monitoring and master-role readiness are different mechanisms. Traffic ownership should be judged by combining the management port's `/readiness`, role status, and process logs; checking only the Obs `/health` is insufficient.

For the OpenAI-compatible inference path, see [Service Interfaces](../../user_guide/api/service_interfaces.md). For vLLM layerwise metaserver behavior, see [PD Disaggregation](../../../zh/design/pd_disaggregation.md). For the scheduling hot path (Rust SHM CAS, removal of the Scheduler process), see [Coordinator Scheduling Hot Path Rust Refactoring](../../../zh/design/coordinator_scheduler_rust.md).

### Pre-Routing Token Processing

When Render is enabled, Coordinator preferentially uses the configured vLLM Render service to process Chat Completions and Completions before routing, and reuses the token IDs for the context budget, KV Cache affinity scheduling, and P/D routing. When the user explicitly configures `render_config.enable`, that value takes precedence; when it is not configured, Prefill deployments using `kv_cache_affinity` scheduling enable Render by default. When only Render and the context budget are enabled, the local tokenizer is deferred until Render fallback; if KV affinity, dynamic bucket scheduling, or a Conductor service is also enabled or configured, the local tokenizer is still loaded during initialization. When Render is unavailable or the response is invalid, it automatically falls back without affecting Coordinator startup. For configuration and operations, see [Render Tokenization Deployment](../../user_guide/features/inference_scheduling/render.md).

For plain text requests, the Render token IDs are reused in both streaming and non-streaming scenarios. When `enable_token_only_decode=false`, Prefill in Handoff uses the token-only interface and Decode uses the native vLLM OpenAI response; both the P and D sides of Trigger use the native OpenAI API, and Prefill injects the Render token IDs into the request, to avoid the two sides having different request ID prefixes and failing to match completion notifications. Union also injects the token IDs into the native OpenAI request. After it is set to `true`, both streaming and non-streaming Decode switch to token-only + Derender. Data obfuscation requires token-only Decode to be enabled. Streaming Derender requires vLLM >= 0.27.0.

When `context_budget_mode=on`, the final output budget is synchronized to the Render parameters. For configuration and boundary descriptions, see [user_config.json Full Parameter Reference](../../user_guide/configuration/config_reference.md), [max_tokens Adaptation](../../user_guide/features/inference_scheduling/max_tokens_adaptation.md), and
[KV Cache Affinity Scheduling](../../user_guide/features/inference_scheduling/kvcache_affinity.md).

### PD Request Parameters for Responses

In the vLLM native PD handoff path, the Coordinator sets the Responses request sent to the P instance to `max_output_tokens=1`, `min_tokens=1`, `stream=false`, and `background=false`. Among them, `min_tokens=1` aligns with the Prefill behavior of Chat/Completion, with the goal of preventing the first token from P from directly outputting EOS. The request sent to the D instance still retains the client's output budget, `min_tokens`, and the streaming and background execution configuration; the P rewrite does not modify the original request. Motor is responsible for constructing and forwarding the above parameters; the target engine must support the `min_tokens` of Responses and use it for sampling.

## Obs Process

`ObsProcessManager` starts an independent `ObservabilityServer` to avoid metric collection sharing the same HTTP event loop as inference requests. Obs connects to Mgmt through `SchedulerConnectionManager` and subscribes to instance changes; `MetricsCollector` collects and aggregates metrics based on that instance view. The workload shared memory is created by Mgmt; Obs is not the owner of the scheduling control plane.

The three types of HTTP ports are configured through `api_config`, with the following default values; at deployment time, the actual configuration and Service mapping prevail.

| Owning Process | Configuration Field | Default Port | Primary Purpose |
|---|---|---|---|
| Inference | coordinator_api_infer_port | 1025 | Inference interfaces such as /v1/chat/completions |
| Mgmt | coordinator_api_mgmt_port | 1026 | Control interfaces such as /startup, /liveness, /readiness, and instance refresh |
| Obs | coordinator_obs_port | 1027 | /metrics, /instances, /health |

Obs endpoints and check scope:

| Request | Meaning and Notes |
|---|---|
| GET /metrics | By default returns the complete Prometheus metrics; query parameters `type`, `role`, and `format` are validated by the collector. |
| GET /metrics?type=instance | Obtains instance metrics, replacing the old `/instance/metrics`. |
| GET /instances | Queries the authoritative instance status from Mgmt through the control plane; returns 503 when the control plane is unavailable; requires `X-Motor-Management-Key` when the management API Key is enabled. |
| GET /health | Returns the health information of the Obs HTTP service; does not indicate that the master role is ready or that inference is available end-to-end. |
| GET /instance/metrics | Deprecated; returns 410 and a pointer to the replacement interface. |

At Obs lifecycle startup, it connects to the control plane and starts `MetricsCollector`; on exit, it stops collection, detaches the scheduling metrics shared-memory Reader, and then disconnects from the control plane. If inference is normal but metrics are abnormal, first check the Obs process, the actual Obs port, the IPC connection to Mgmt, and the engine metric collection logs; do not merely restart the Inference Worker.

## Router Policy Selection

The Router decides whether a request follows "PD-disaggregated collaboration" or "a single instance completes inference"; the scheduling policy decides which candidate instance to select. The two should not be confused: `select_router_class()` selects the Router based on real-time roles, compatibility, and circuit-breaker status, rather than fixing a Python class through configuration. Precision probes and user traffic reuse the same entry point.

### Selecting the Router Based on Online Topology

| Real-time Available Topology / Condition | Selection Result | Usage Scenario |
|---|---|---|
| A protocol-compatible, non-circuit-broken P/D pair exists | `UnifiedPDRouter` | Disaggregated deployment; coordinates Prefill, KV transfer, and Decode according to the engine's native protocol |
| No available P/D pair, fallback allowed, and a non-circuit-broken U/P candidate exists | `PDHybridRouter` | Co-located or degraded disaggregated deployment; one instance completes prefill+decode |
| No available P/D pair, fallback allowed, and only a supported vLLM D candidate exists | `PDHybridRouter` | D must report the connector-derived `decode_colocation` and complete full inference locally |
| All candidates unavailable / circuit-broken, or fallback conditions not met | HTTP 503 | Check instance registration, circuit breaker, engine, and capability compatibility |

The judgment order is to first look for a compatible P/D pair, and then evaluate the fallback gate. The fallback candidate priority is **U → P → D**. `scheduler_config.enable_pd_separation_fallback_to_hybrid` defaults to `true`; when reading the engine configuration, if either P/D side has PP > 1 or Decode has recomputation enabled, this switch is forcibly disabled. Once disabled, a disaggregated deployment returns 503 when no available P/D pair exists. A co-located deployment is identified by the presence of `deploy_config.hybrid_instances_num` and can take the U/P aggregation path. Decode aggregation still requires the fallback switch to be enabled and validation through the engine type and `decode_colocation`. Do not directly equate "only the Decode role" with "fallback is possible".

### Selecting the P/D Coordination Method Based on Engine Capabilities

| Engine and Instance Capability | Coordination Method | Request Order |
|---|---|---|
| vLLM, both sides compatible with `prefill_handoff_decode` | Handoff | Allocate P and execute Prefill first, then allocate D for Decode |
| vLLM, both sides compatible with `concurrent_engine_sync`, such as layerwise / trigger | Trigger | Allocate D first; D calls back to the metaserver of its owning Worker, and the Worker then allocates P |
| SGLang, compatible bootstrap capability | Bootstrap | Uses the SGLang native bootstrap protocol to coordinate P/D |

These are protocols and execution plans within `UnifiedPDRouter`, not three independent Router subprocesses. `dispatch_capabilities` comes from instance reports; NodeManager derives capabilities from the connector or an explicit `dispatch_profile`, and capabilities cannot be filled in arbitrarily in the user configuration to bypass compatibility checks. For the connector allowlist, mixed-capability restrictions, and deployment configuration, see [PD Disaggregation: Connector-Driven Execution Plan](../../../zh/design/pd_disaggregation.md).

The Trigger callback uses an independent metaserver port per Worker: the default is `12000 + worker_index`. It differs from the inference port shared by multiple Workers; the callback must not be sent to the ordinary inference port. `worker_metaserver_base_port=0` disables the metaserver; when binding fails or the callback address is unavailable, the Trigger request returns 503, while the ordinary inference port can remain running. For configuration, see [PD Disaggregation](../../../zh/design/pd_disaggregation.md).

### Selecting the Scheduling Policy Among Candidate Instances

`scheduler_config.prefill_scheduler_type` is used for Prefill / Encode / Union, and `decode_scheduler_type` is used for Decode; both default to `load_balance`.

For example, adjusting the load-balance policy does not forcibly change `PDHybridRouter` into `UnifiedPDRouter`. The old `scheduler_type` is a compatibility field; new configurations should use the P/D fields separately. For the limitations of KV affinity and Decode dynamic bucket scheduling, see [user_config.json Full Parameter Reference](../../user_guide/configuration/config_reference.md).

When troubleshooting "wrong Router selected", check in order the roles and health status returned by `GET /instances`, instance capabilities, circuit-breaker status, and the fallback switch, and then check the P/D scheduling policies respectively. Do not try to fix the Router through the old `deploy_mode` field.

## Environment Preparation

- Configuration source: `CoordinatorConfig.from_json()`, usually from the merged result such as **`motor_coordinator_config`** in the mounted `user_config.json`; for field definitions, see `motor/config/coordinator.py`. In standalone deployment, the entry point reads only the `USER_CONFIG_PATH` environment variable.
- For deployment and port conventions, see [user_config.json Full Parameter Reference](../../user_guide/configuration/config_reference.md) and [Interface Description](../../user_guide/api/README.md).
- The workload SHM requires `libmindie_workload_shm.so`. By default, `bash build.sh` skips cargo if `lib/*.so` already exists, and compiles it only when it is missing and then **packs it into the wheel** (packaging is prohibited when the library is missing). After modifying a `.rs` file, set `SKIP_WORKLOAD_SHM_BUILD=0`. When cargo and libzmq are available and `bin/kv-conductor` is missing, kv-conductor is packed at the same time; when libzmq is missing, it is skipped automatically (you can also run `SKIP_KV_CONDUCTOR_BUILD=1 bash build.sh`). When the `.so` is missing, the startup fails loudly and does not fall back to the Python ledger.
- For the startup procedure that does not depend on Controller / NodeManager, see [Coordinator Standalone Deployment](../../user_guide/deployment/standalone.md).

## Configuration

Use the **`motor_coordinator_config`** section in [user_config.json Full Parameter Reference](../../user_guide/configuration/config_reference.md) as the authoritative field description. The fields strongly related to the Daemon in the code include:

- `standby_config.enable_master_standby`: whether to use the master-standby and Infer start/stop branches.
- `scheduler_config`: `prefill_scheduler_type`, `decode_scheduler_type`, the fallback switch, and so on. The inference Router is dynamically selected according to the current instance role and `dispatch_capabilities` and no longer reads `deploy_mode` (see [Router Policy Selection](#router-policy-selection)).
- `inference_workers_config.worker_metaserver_base_port`: an independent metaserver port for each Worker in vLLM layerwise/trigger mode; the default value is `12000`, and `0` disables it. The listening address preferentially uses `POD_IP`, and otherwise uses `coordinator_api_host`. In case of a port conflict, the inference port continues to work, and Trigger returns 503.
- `api_config`: inference ports, management ports, and so on (subject to [Interface Description](../../user_guide/api/README.md)).

## Usage Examples

```bash
python -m motor.coordinator.main
```

The entry point has no additional argparse; the configuration path is determined by the internal parsing logic of `CoordinatorConfig` (if `config_path` exists, it is printed in the log).

## Errors and Logs

- When startup fails, `main.py` records `Server startup failed` and the traceback, and exits with code `1`.
- Behaviors such as subprocess crashes and restarts are logged by `SubprocessSupervisor` and the various `ProcessManager` classes, and must be investigated together with the logs inside the Pod.
- When the Worker logs show that the native workload SHM cannot be attached, check whether Mgmt has created the SHM and whether the image contains `libmindie_workload_shm.so`.

## Related Design

For the scheduling hot path implementation, see [Coordinator Scheduling Hot Path Rust Refactoring](../../../zh/design/coordinator_scheduler_rust.md).
