# NodeManager Module — Architecture & Implementation

## Architecture: Native Runtime Sidecar

One NodeManager process runs in each inference pod. It receives lifecycle commands from
Controller, starts one native vLLM or SGLang process per endpoint, supervises the complete
process group, probes the native `/health` endpoint, and reports endpoint status through
Controller heartbeats.

A non-empty `motor_deploy_config.service_discovery_config.probe_ips.controller` list enables
Controller probing. Candidates share `motor_controller_config.api_config.controller_api_port`
from the local JSON; without this list, the existing addressing path remains.

An engine-consuming NodeManager starts its process-owned monitor before NodeManagerAPI and
RegisterManager; KV-only deployments do not start it. Business calls read cached targets and use
the caller's management TLS. Heartbeat attempts resolve the target once and reuse the connection
until the target changes or a request fails.

Snapshot restoration restores local identity without replacing configured probe candidates
with the checkpoint's Controller address.

``` text
NodeManager (Application)
│
├── NodeManagerAPI (FastAPI thread)
│     POST /node-manager/start   — spawn engines with StartCmdMsg
│     POST /node-manager/stop    — accept shutdown + delayed SIGTERM self (exit -1 →
│                                  k8s pod restart) — the "suicide" instruction
│     POST /node-manager/engine-restart — relaunch engines in place, no pod restart
│                                  body {"action": "restart"|"abort", "instance_id"?}
│                                  (thin route: restart delegates the whole
│                                   relaunch to Daemon.restart_engine, maps
│                                   its errors to 400/409/500;
│                                   abort   = resume heartbeat arbitration)
│     POST /node-manager/pause   — pause endpoints (upgrade flow)
│     POST /node-manager/drain   — poll local engine /metrics until waiting+running == 0 or timeout
│     POST /node-manager/switch-role — freeze heartbeat, stop engines, switch ROLE/env & config in place with reused ports, re-register with Controller
│     POST /node-manager/resume  — resume endpoints
│     GET  /node-manager/drain-status — aggregate native waiting/running request metrics
│     GET  /node-manager/status  — strict readiness (relaxed=true permits model loading)
│     GET  /readiness            — k8s readiness probe
│     (TLS via mgmt_tls_config)
│
├── RegisterManager (ThreadSafeSingleton)
│     Registration protocol: POST /controller/register (with retry)
│     Physical device ids: reports the pod's launch-order NPU ids
│     Persists master_dp_ip/role/endpoints for engine relaunch (get_restart_params)
│
├── Daemon (ThreadSafeSingleton)
│     Service registry orchestration (core/services/registry.py):
│       "engine" services  → NativeEngineService (vllm serve / SGLang, device pinning)
│       "kv-store" backends → memcache/lifecycle services
│     Device pinning via ASCEND_RT_VISIBLE_DEVICES env var
│     SIGKILL on stop (no graceful shutdown — engines are stateless)
│     5s process monitor thread → svc.health_check() for every service
│       (PID death → report to Controller; freeze arbitration on acceptance if relaunch is enabled)
│     3s heartbeat arbitration thread:
│       consecutive ABNORMAL observations reach heartbeat_fault_report_threshold → report fault;
│       freeze window (deadline-based) suspends counting; only endpoints that
│       were NORMAL before are reported as dead (cold-start guard)
│     restart_engine(instance_id): owns the whole relaunch — serializes
│       (in-progress flag, EngineRestartInProgressError on overlap), resolves
│       launch params from RegisterManager (EngineRestartParamError on
│       missing/mismatch), freezes arbitration (unfreezes on failure), pauses the
│       EngineFtManager for the relaunch window and resumes after readiness;
│       successful readiness ends the old fault episode by unfreezing arbitration
│       and clearing endpoint-report dedup so a later failure is reported again
│     EngineFtManager (owned here, third monitoring source): started in
│       pull_engine only when explicitly enabled or the current role engine
│       advertises FT capability; stopped in stop(), (re)configured in update_config
│
├── NativeEngineService
│     builds LaunchContext, selects Native Engine Backend, delegates lifecycle to ProcessSupervisor
│     configures supervisor.health_check after a successful pull and applies DP scale-down leases and commits
│
├── ProcessSupervisor
│     subprocess.Popen(start_new_session=True)
│     owns RuntimeProcess records, process groups and native health probes
│
│     checks generation after READY and notifies health checks of process exits
│
├── VllmHealthCheck
│     NativeGenerationMonitor: GET /health_generate or VirtualInferenceWorker: POST /v1/completions + AI Cube
│     reaching max_failure_count only marks the endpoint abnormal — never kills the process
│
├── HeartbeatManager (ThreadSafeSingleton)
│     Two daemon threads:
│       _engine_status_thread     — poll ProcessSupervisor / native /health every 1s
│       _heartbeat_report_thread  — POST /controller/heartbeat every interval
│     Endpoint-state facts only (status polling + heartbeat reporting) —
│       arbitration lives in the Daemon, not here
│     No engine-readiness logic: status probing waits for the Daemon's
│       engine-ready handoff (native /health on business_port), injected at start()
│
└── EngineFtManager
      HTTP poll GET {business_port}/v1/fault_tolerance/status per engine (no legacy-path fallback)
      selects the entry matching Endpoint.id through query_engine_ft_entry; background reporting
      and Controller transaction queries share the same global-DP-rank identity contract
      uses only the current role normalized FT capability; never infers enablement
      from another engine section in the shared PD user config
      (vLLM FT REST API) → report_software_fault to Controller
      pause()/resume(): suspended by the Daemon across an engine relaunch —
      starts only after native engine readiness; resume() clears dedup/failure state
      guard/finalize callbacks are injected by the owning Daemon; validation and
      delegation do not introduce a reverse EngineFtManager → Daemon dependency
```

`motor/node_manager/core/services/native_engine/` is the native engine service boundary. Its
engine backends are stateless converters: they turn a validated `LaunchContext` into an immutable
`LaunchSpec` containing a `CommandSpec` and a `ProbeSpec`. The Coordinator and Controller do not
depend on these node-local runtime states.

The vLLM backend derives Mooncake transport DP/TP/PP/PCP metadata for both roles from
the deployment's parallel configuration, including inside `MultiConnector`. Child connectors
are classified by name in `motor/common/resources/kv_connector.py` while retaining engine order.
Dispatch and endpoint port allocation select the first recognized transport; store children
receive their own configuration and HiSparse or unknown children retain their supplied fields,
except child engine_id, which vLLM obtains from the outer configuration.
Model presets retain connector-specific metadata such as `pp_layer_partition` without duplicating PCP sizes.

### DP Scale-down Proxy Transaction

Controller is the sole orchestration owner and derives NodeManager's private
`enable_dp_scale_down_proxy` from the Controller FT/scale-down switches. Engine-native FT and EPLB configuration
remain independent; customers do not configure another NodeManager switch.

One scale-down attempt uses this NodeManager contract:

1. `guard {request_id, lease_sec}` reaches every NodeManager, including headless-only participants. One request owns
   the lease (maximum 300 seconds); the same id renews it and another id is rejected until finalize or expiry.
2. `status` and one `apply` target explicit local routable survivors. Missing, duplicate, unmanaged, retired, or
   response-id-mismatched endpoints fail closed; `engines[].id` must equal Motor's global `Endpoint.id`. There is no
   direct Controller-to-engine fallback. For `scale_down`, NodeManager consumes the internal `dp_master_rank` and
   forwards `dp_store_port = configured data-parallel-master-port + dp_master_rank`; the internal rank is not sent to
   the engine. The engine consumes this port only when the current master is removed; stable-master rounds do not
   recreate TCPStore. When the proxy is enabled, config validation reserves the full base-port through
   `base-port + dp_size - 1` interval. This keeps consecutive masters from reusing a still-bound store port.
3. Owner-matched `finalize {request_id, retired_endpoint_ids, commit, dp_master_rank}` prevents an old request releasing
   a new guard. `retired_endpoint_ids` is Pod-local and may be empty on commit when another Pod owns every retired rank.
   Commit retires local ids from heartbeat, status, fault and PID-death reporting. The Daemon passes the retired ids
   and DP master to `NativeEngineService.commit_scale_down()`. Abort only releases the guard.
4. Lease expiry restores heartbeat arbitration and native probes if finalize is lost. A fully drained committed Pod may keep
   reporting an empty heartbeat when Pod recycling is disabled.

The FT routes are internal state-mutating management APIs. Deployments must restrict them to Controller callers with
NetworkPolicy, a service mesh, or an equivalent control-plane ACL. `mgmt_tls_config` encrypts the server connection but
does not by itself authenticate a client. Engine query transport failures return `unknown`; only an engine-reported
`dead` status is an irreversible removal candidate. Periodic polling requires `max_poll_failures` consecutive transport
failures before reporting DEAD, and in-place relaunch keeps polling paused until native readiness succeeds.

### vLLM Startup Acceleration

`vllm_startup_acceleration_config` independently enables StartPlan and graph reuse for vLLM. NodeManager applies only
the settings required by an enabled feature: StartPlan sets `VLLM_ENABLE_STARTUP_PLAN=1`, graph reuse sets
`VLLM_DISABLE_COMPILE_CACHE=0` and the reusable full-graph engine overrides, and either enabled feature resolves
`VLLM_CACHE_ROOT`. A disabled feature never writes a negative/default value over the inherited environment or native
engine configuration. When both switches are disabled, the launch environment and engine configuration pass through
unchanged and no cache preflight runs.

### Virtual Inference (虚推)

Virtual inference probes engine liveness beyond `/health` (which can pass while the engine is unable to infer, e.g. NPU hang or driver fault). It is selected by `VllmHealthCheck._build_generation_spec()` and runs inside the NodeManager process — it never depends on `motor.engine_server`.

**Split by engine type:**

| Engine | Motor role | Health path |
|--------|------------|-------------|
| vLLM with both `enable_virtual_inference` and `use_native_health_generate` | One `NativeGenerationMonitor` per local non-headless DP rank, without HDK/log-level gates, AI Cube sampler or metrics requests | Independent `GET /health_generate` after readiness, with a 3s delay between probes. The supervisor keeps its original heartbeat. Each monitor starts a one-time grace period on its first timeout. Success resets failures but never renews grace. Sleeping breaks a failure streak. |
| vLLM with only `enable_virtual_inference` | Current-DP-master `VirtualInferenceWorker` (completions + AI Cube) | Motor probes `POST /v1/completions`; `ProcessSupervisor` still uses `GET /health` |
| SGLang | **Never** creates a Motor monitor/worker/requester | SGLang runs its own generative check inside `GET /health`; Motor only heartbeats `/health` |

| File | Role |
|------|------|
| `health_check/base.py` | `EngineHealthCheck` defines heartbeat path selection, heartbeat execution, generation status and optional lifecycle hooks. The factory registers each engine once with a shared backend and a health check class. NativeEngineService injects a fresh health check into each ProcessSupervisor. ProbeSpec carries snapshot mode, and each health check selects its REST path. |
| `supervisor.py` | Own process records, heartbeat scheduling, readiness gating, runtime state and process exit notifications. |
| `health_check/vllm/health_check.py` | `VllmHealthCheck` checks `/health` or snapshot readiness and independently selects a legacy or native generation monitor. |
| `health_check/sglang/health_check.py` | `SGLangBackend` pins generation on. `SGLangHealthCheck` uses one `/health` request for both checks. No standalone monitor. |
| `health_check/vllm/check_generation_methods/native_generation_monitor.py` | Native HTTP probe with its own cancellable task. Every request, including the first, uses `virtual_inference_timeout` for `timeout_s`. The HTTP client adds one second. On HTTP 404/405 the monitor logs one warning and stops probing that rank until the monitor is rebuilt. Heartbeats continue. Each monitor logs every 60th probe and every non-200 response or exception, with a warning when timeout grace starts. All attempts count, including timeouts and sleep. Unexpected probe exceptions count toward the consecutive failure limit. Native mode excludes this route from vLLM access logs by default. |
| `health_check/vllm/check_generation_methods/virtual_inference/capabilities.py` | `should_enable_vllm_virtual_inference(...)` — vLLM feature gate against the selected active master rank (default DP0); `is_error_ascend_global_log_level(raw)` — ERROR-level gate on final engine env |
| `health_check/vllm/check_generation_methods/virtual_inference/spec.py` | Immutable `TargetIdentity` (instance id / endpoint id / host / port / engine type) + immutable `VirtualInferenceSpec` (identity + role, model, dispatch profile, TLS, thresholds, timeout) — the only inputs the worker consumes |
| `health_check/vllm/check_generation_methods/virtual_inference/requesters.py` | `VllmCompletionsRequester` (POST `/v1/completions`, PD-aware), `VllmMetricsRequester` (GET `/metrics`) and strict `capacity` waiting-metric parsing; no requester Protocol / factory / SGLang requester |
| `health_check/vllm/check_generation_methods/virtual_inference/worker.py` | `VirtualInferenceWorker`: constructs the vLLM completion/metrics requesters directly; warmup + periodic loop, AI Cube sampling thread, capacity-aware consecutive failure counting, thread/HTTP-client cleanup |

Legacy vLLM enablement gates (all must hold, decided at `pull()` time before building desired spec):

1. `engine_type == "vllm"` with `use_native_health_generate == false`.
2. `should_enable_vllm_virtual_inference(...)` requires `enable_virtual_inference == true`, `headless == false` and `0 < npu_usage_threshold <= 100`. Each eligible rank has a candidate spec. Only the active DP master runs the worker.
3. Only for otherwise-eligible targets: final engine launch env `launch_spec.command.env["ASCEND_GLOBAL_LOG_LEVEL"]` is ERROR: unset / `None` / `""` / whitespace → treat as ERROR (allow); `str(...).strip() == "3"` allow; any other explicit value → desired `None`, warning, engine process kept, old monitor cleared on configuration. Uses final backend-prepared env, **not** NodeManager `os.environ` and **not** deploy rewriting `user_config`. SGLang generative `/health` is unaffected.

Legacy vLLM virtual request:

| Engine | Requester | Request | PD body |
|--------|-----------|---------|---------|
| vLLM | `VllmCompletionsRequester` | POST `/v1/completions` `{model, prompt:"1", max_tokens:1}`, `X-Request-Id: {ts}_virtual` | decode+trigger only (`kv_transfer_params.do_virtual`) |

`SGLangBackend.prepare()` always sets `SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION=true` in the command environment, independent of `enable_virtual_inference`. `ProcessSupervisor` calls only `GET /health` with the heartbeat timeout, retries and startup timeout. Motor creates no separate generation worker for SGLang.

Legacy vLLM request client timeout comes from `health_check_config.virtual_inference_timeout` (default 5.0, must be positive, vLLM only) and flows through `VirtualInferenceSpec.request_timeout_seconds` into `httpx.Timeout` per loop iteration. The first warmup request after READY uses `health_check_config.virtual_inference_warmup_timeout` (default 300s, must be positive), independent from `virtual_inference_timeout`. SGLang ignores `virtual_inference_timeout` and uses `health_collector_timeout` for `/health`.

The backend loads and validates the deploy config in `prepare()` and returns it on `LaunchSpec.deploy_config`; `VllmHealthCheck._build_generation_spec()` reads `health_check_config` from it — no second config load.

Lifecycle:

- `VllmHealthCheck` holds one native monitor per eligible local rank or **at most one** legacy monitor, initially bound to vLLM DP0 and moved to the committed DP master after scale-down. Identity/spec are read from the same `worker.spec` snapshot.
- Each successful pull and snapshot restore rebuilds the native monitors for all eligible local ranks. A committed DP retirement cancels only the affected ranks.
- A DP scale-down lease pauses new native probes and excludes in-flight timeouts from failure counts and timeout grace. Resume surviving ranks on commit, abort or lease expiry. Keep basic heartbeats running.
- Native probes continue after reaching the failure threshold so a surviving rank can recover on HTTP 200. A 503 with `currently scaling` in the error preserves the failure count for up to 30 seconds. A 200 resets that window independently of the first-timeout grace.
- The Daemon calls `set_scale_down_lease(lease_sec)` on the engine service and passes zero to release it. On commit the service holds `_pull_lock` while removing retired endpoints and applying the DP master change. Legacy virtual inference retains eligible candidates. A master change selects the worker on its owner and clears it on other nodes. Construct, start and stop monitors outside the health check lock. Recheck the spec before installation because PID collection can remove a rank.
- If native spec, monitor, thread or client initialization fails, log a warning and keep the basic heartbeat for that rank. The next engine launch retries initialization. Never switch to the legacy worker. Runtime probe failures still follow the configured threshold.
- The virtual loop is **not** started at pull time. After `ProcessSupervisor.runtime_state()` observes READY, `VllmHealthCheck.check_generation()` matches the probe against the instance, endpoint, host and port in `worker.spec`; on the first `READY` observation it calls `worker.start()` (idempotent), then re-checks identity under the lock so a replaced monitor cannot leak stale abnormal state.
- Legacy `worker.start()` verifies once (cached) that the HDK supports `npu-smi info watch -s u` (AI Cube Usage); unsupported HDK disables the worker.
- The legacy loop: first virtual request with its configured warmup timeout (default 300s), then 5s interval (20s when AI Cube peak >= 80%). Periodic requests use `health_check_config.virtual_inference_timeout` (default 5s, vLLM only) — the warmup timeout is independent from it. After a periodic request fails with available AI Cube usage below `npu_usage_threshold`, the worker reads the same engine's `/metrics`; a consecutive failure is counted only when all `vllm:num_requests_waiting_by_reason{reason="capacity"}` samples sum to zero. A positive sum means scheduler/KV capacity pressure and skips counting. A failed scrape, missing sample, malformed/non-finite/negative value also skips counting (fail open) while preserving the existing count. Request success or AI Cube recovery resets the count. Reaching `max_failure_count` sets the abnormal flag. Unexpected monitor-loop exceptions are logged and backed off only — they do **not** mark the engine abnormal.
- `runtime_state()` merges the worker: `READY + abnormal → UNHEALTHY`. The heartbeat layer maps `UNHEALTHY` to `ABNORMAL` as usual — virtual inference never kills or restarts the engine process (no `SIGTERM`/recovery from the worker).
- `stop()` and a pull with no eligible target reliably detach and stop the monitor (join threads, close the HTTP client on its event loop, clear the registration). A failed pull only detaches the monitor when its target endpoint was actually rolled back (its process stopped) this pull; if the target engine is still alive (e.g. start raised "different launch spec", or only a non-DP0 endpoint was rolled back) the monitor is kept. Stop and promotion are serialized with `pull()` via `_pull_lock`.
- Unexpected PID collection must not wait for the pull lock, worker construction or thread joins. `on_endpoint_removed()` cancels only the affected native probe on process exit or committed DP retirement, even when the API process survives. Aborted transactions leave probes unchanged. The legacy worker and candidates stay registered until explicit rollback, stop, promotion or reconfiguration, as in the original lifecycle.

## Complete Lifecycle

### Phase 1: Startup and Registration

``` text

1. main.py is a thin wrapper (41 lines): load config → port setup → NodeManager(config).run()

   The real orchestration lives in NodeManager(Application) (motor/node_manager/node_manager.py)
   and the Application base class (motor/common/app/application.py): signal handlers,
   daemon tick loop, module init/start, graceful shutdown.

2. NodeManager.init_modules() — registration order:
   Daemon → NodeManagerAPI → [RegisterManager → HeartbeatManager]

   RegisterManager/HeartbeatManager are registered ONLY when daemon.has_engine
   is True. A KV-only pod (kv_cache_store_config mode="separated") registers
   just Daemon + NodeManagerAPI.

3. RegisterManager._register() [background thread]

   Loop:
     wait_until_api_ready(timeout=30.0)      # NodeManagerAPI must be serving
     POST /controller/register (with instance metadata, capabilities)

   For vLLM, `NodeManagerConfig` normalizes a deployment-level `FtCapabilitySnapshot` from the selected native
   engine section and registration/re-registration carries it to Controller. The snapshot contains FT/apply support
   and the external-LB flag. EPLB, redundant experts and MC2 execution prerequisites are validated by the engine;
   NodeManager does not parse or report them as Motor capabilities. Controller rejects inconsistent protocol/routing
   snapshots from Pods belonging to the same instance.
     → 200: registration accepted, break
     → failure: retry indefinitely with exponential backoff (2, 4, 8, 16, 32s cap)
     (registration failure never terminates NodeManager)

4. Main loop (Application.run()) blocks until stop_event
   - SIGTERM/SIGINT → cleanup and exit
   - stdin EOF → cleanup and exit

```

`RegisterManager` and `HeartbeatManager` are initialized only when the active service registry
contains an engine. A KV-only pod (`kv_cache_store_config.mode="separated"`) starts the KV service
and NodeManager API without native engine registration or endpoint heartbeats.

`RegisterManager` registers the pod with Controller in a background loop. It waits for the API-ready
event, posts `/controller/register`, and retries indefinitely with exponential backoff starting at
2 seconds and capped at 32 seconds. Registration failure does not terminate NodeManager; normal
shutdown and heartbeat-triggered recovery remain controlled by the application lifecycle.

#### Device ownership

`RegisterMsg.physical_device_ids` reports the pod's NPU ids in the exact order native engine launch
uses and feeds Controller's endpoint `DeviceInfo` list, which hardware-fault isolation matches
against `Ascend910-N` / `npu-N`. Ranktable has been removed; device ownership never depends on
HCCL data.

- Source order: `MOTOR_START_DEVICES` (host `--start --devices`, user order) →
  `ASCEND_ALLOCATED_DEVICES` → `/dev/davinci*` / `ASCEND[_RT]_VISIBLE_DEVICES`
  (`core/services/native_engine/ascend_device_ids.py`).
- Without an A5 Docker mapping, single-container mode ignores discovered nodes and reports
  `device_offset + 0..device_num-1`.
- The id count must equal the **configured** `device_num` and be distinct; otherwise the field is
  omitted (warning only) and registration proceeds — never block registration on device discovery.
- On A5 Docker, the deployer records the sorted physical mounts in `MOTOR_A5_DOCKER_PHYSICAL_IDS`.
  Registration and launch use the same role allocation. They take the first `device_num` cards in
  `MOTOR_START_DEVICES` order when explicitly set. Otherwise they take `device_num` mounted cards
  starting at the role's `device_offset`. The start defaults to zero when the offset is unset or in
  a dedicated container. The selected cards keep their endpoint assignment and are sorted within
  each endpoint to match CANN's ascending logical device order.
  Additional devices remain mounted for communication and stay outside the compute selection.
- `NativeEngineService` slices the allocation per endpoint. On A5 Docker, it translates the
  selected physical IDs to container-local indices in `ASCEND_RT_VISIBLE_DEVICES`. When multi-endpoint
  mode is disabled, the one worker receives the whole role allocation. An invalid A5 allocation
  omits the physical IDs during registration and prevents native engine launch.

### Phase 2: Start Command and Native Launch

Controller sends `POST /node-manager/start` with `StartCmdMsg`:

``` text
{
  instance_id, job_name, role,
  endpoints: [{id, ip, business_port, bootstrap_port, dp_rank, headless, ...}],
  master_dp_ip, node_rank, d2d_peer_ips
}
```

The API parses and validates the message, then `Daemon.pull_engine()` runs preparable KV-store
services before asking `NativeEngineService.pull()` to launch each endpoint.

For each endpoint, `NativeEngineService`:

1. Builds an immutable `LaunchContext` with role, rank, host, ports, distributed setup, D2D peers,
   environment, and the endpoint's `headless` flag.
2. Selects `VllmBackend` or `SGLangBackend` from the configured engine type.
3. Rebuilds and validates the role-specific `EndpointConfig` and native engine configuration.
4. Creates a `CommandSpec` and a `ProbeSpec`.
5. Calls `ProcessSupervisor.start()`.

The native commands are:

``` text
vllm serve <native vLLM arguments>
python3 -m sglang.launch_server <native SGLang arguments>
```

No `engine_server` process is inserted by the Native Runtime path.

Device pinning is applied by `NativeEngineService` when `enable_multi_endpoints` is enabled
and in A5 Docker with a deployer-provided device mapping. `ASCEND_RT_VISIBLE_DEVICES` contains
the selected runtime device IDs. `POD_IP` is
used as the default `VLLM_HOST_IP` when it is not already set. When the Mooncake IPv6 experiment is
enabled, `MC_USE_IPV6=1` is supplied unless the environment already defines it.

### Native Engine Backend Contract

| Type | Responsibility |
|------|----------------|
| `LaunchContext` | Immutable normalized input for one endpoint launch |
| `CommandSpec` | Immutable argv, environment and optional working directory |
| `ProbeSpec` | Native health path, request timeout, startup timeout, retry limit, TLS and headless mode |
| `LaunchSpec` | Pair of `CommandSpec` and `ProbeSpec` |
| `VllmBackend` | Builds `vllm serve`; Native P/D accepts HANDOFF and TRIGGER; MooncakeConnectorV2 uses TRIGGER when the transport child enables `use_layerwise` |
| `SGLangBackend` | Builds `python3 -m sglang.launch_server`; encode role is rejected |

The backend configuration adapters initialize and flatten engine-specific JSON into native CLI
arguments. Final argument validation is delegated to the native engine process; NodeManager does
not run the engine's CLI parser. `None` values are omitted from CLI arguments. SGLang
receives `enable-metrics=true` because Coordinator metrics and PreStop drain depend on the native
metrics endpoint.

For SGLang P/D roles, the backend sets `disaggregation-mode=prefill|decode`; union uses
`disaggregation-mode=null`. Multi-node configurations validate `nnodes` and require
`master_dp_ip`, which is formatted with the shared IPv4/IPv6 address helper.

### Native log paths

Startup initializes the compute unit's `SERVICE_ENGINE_LOG_PATH` as an absolute path without `..`.
`NativeEngineService` appends `endpoint-<id>` in per-endpoint environment copies when the path exists and isolation is needed.
`BaseNativeEngineBackend.prepare()` applies log paths before generating argv: `VllmBackend` uses
`backends/vllm/log_cli_config.py:apply_log_cli_paths()` with version gates based on installed package metadata.
Supported CLI paths preserve valid explicit values and warn when they differ from the defaults; missing paths
use the final engine root. Watchdog's missing or empty dump directory keeps its native disabled semantics.
`SGLangBackend` preserves an explicit `SGLANG_TORCH_PROFILER_DIR`, otherwise defaults to
`<final engine path>/profile` in its environment copy. Explicit paths do not receive an endpoint suffix.
If `SERVICE_ENGINE_LOG_PATH` is missing or empty, the backend preserves existing engine log configuration;
non-empty invalid paths are rejected. Path configuration does not enable diagnostics.
Directory layout, version rules and persistence:
[Log directories](../../../../docs/zh/user_guide/maintenance/log_directory.md).

### Probe and Runtime State

`ProbeSpec.max_attempts` is the configured
`health_check_config.health_collector_timeout_retry_attempts` value. It counts the first request
and retries only `requests` timeout failures (including exceptions wrapped by `SafeHTTPSClient`).
HTTP status failures, TLS errors, connection errors and other exceptions are not retried.

`ProcessSupervisor.state()` follows this state model:

``` text
start → STARTING
  ├─ headless process alive → RUNNING
  ├─ /health success         → READY
  ├─ /snapshot/health 200    → READY
  ├─ /snapshot/health 202    → RUNNING
  ├─ process exits           → STOPPED
  └─ startup timeout expires while probe fails → UNHEALTHY
```

During `startup_timeout` a failed probe keeps `STARTING`; this prevents slow model loading from
being reported as a fault. A headless process is only proven alive, not independently ready. The
heartbeat layer maps `RUNNING` to `WAIT2START` and `READY` to `NORMAL`.

Related Daemon / Heartbeat arbitration context:

``` text
Grace period: starts when endpoints are set and ends after the first endpoint
  reaches NORMAL (the per-endpoint NORMAL-history guard continues to protect
  other endpoints that are still loading)

Daemon heartbeat arbitration (loop paced by heartbeat_interval_seconds,
threshold 5 ≈ 15s of continuous ABNORMAL with the default 3s interval):
  - endpoint generation change → counter reset (endpoints were (re)set)
  - freeze window (engine relaunch / successful death report) → counting
    suspended; deadline-based freeze, so a lost abort message still expires
  - has_abnormal_endpoints → counter += 1; else reset + clear report dedup
  - counter >= heartbeat_fault_report_threshold (default 5) → report eligible abnormal endpoints to Controller

Engine death detection (two signal sources, both report to Controller via
report_software_fault and freeze arbitration ONLY on a successful report —
dedup by PID / endpoint id):
  1. process monitor (5s): engine PID death (EngineDeadError)
  2. arbitration: ABNORMAL endpoint that was NORMAL before — covers
     native engine process alive but /health failed (e.g. vLLM EngineCore crash)
  Cold-start guard: an endpoint never NORMAL yet is still loading — no report.
  Report failure (Controller unreachable) → NO freeze: the arbitration keeps
  counting and can retry reporting.

Controller-dispatched suicide — POST /node-manager/stop:
  Both stop routes share one delayed SIGTERM per app. HTTP 200 acknowledges
  acceptance before cleanup. Application.shutdown() calls Daemon.stop() →
  exit -1 → k8s restarts the pod. Used for instance teardown and for
  partial-loss coordination (a surviving NodeManager exits so the whole
  cross-machine instance restarts together).

HTTP 503 from Controller:
  → Controller no longer knows the heartbeat's instance (not proof of a restart)
  → cold start: HeartbeatManager._reregister(), unchanged
  → snapshot restore: only heartbeats sampled after restore start completed may
    trigger _reregister(); delayed pre-start/pre-restore 503 responses are ignored
  → POST /controller/reregister (ReregisterMsg) — single attempt, no backoff;
    a later heartbeat exception triggers the next retry
```

`ProcessSupervisor` protects state updates with a lock and calls the injected `EngineHealthCheck.check_heartbeat()` outside the lock.
Each launch uses `start_new_session=True` on POSIX, caches the process-group ID, and treats the
process group as the lifecycle unit. A stopped or dead record is removed exactly once; dead
launchers trigger cleanup of the cached group so workers are not leaked.

### Phase 3: Heartbeat and Status Reporting

`HeartbeatManager` copies endpoint records under `_endpoint_lock`, probes each native endpoint
through `Daemon.get_engine_runtime_state()`, then commits status updates only if the endpoint generation
has not changed. Pause and resume advance the generation so a probe cannot overwrite their status.
HTTP probing is therefore not performed while holding the endpoint lock.

Status mapping:

| Native runtime state | Controller endpoint status |
|----------------------|----------------------------|
| `STARTING` / `STOPPING` | Preserve `INITIAL` or the last status |
| `RUNNING` | `WAIT2START` |
| `READY` | `NORMAL` |
| `UNHEALTHY` / `STOPPED` | `ABNORMAL` |
| manual `PAUSED` | Preserve `PAUSED` |

The heartbeat body is `HeartbeatMsg(job_name, ins_id, ip, status)` where `status` is keyed by
endpoint ID. Controller readiness requires routable endpoints to be `NORMAL`; headless members
must at least be alive and reported as `WAIT2START`.

`POST /node-manager/pause` marks all endpoints `PAUSED` and returns native metrics URLs for
non-headless endpoints. `GET /node-manager/drain-status` queries every local native `/metrics` endpoint with the
same TLS settings as its health probe and returns aggregate plus per-engine waiting/running counts. vLLM uses
`vllm:num_requests_waiting` / `vllm:num_requests_running`; SGLang uses `sglang:num_waiting_reqs` /
`sglang:num_running_reqs`. Missing metrics, an unreachable engine, or an empty endpoint list fails closed. `resume`
changes only `PAUSED` records back to `NORMAL`.
The native service, Daemon drain and preStop share `motor.common.utils.drain_metrics.parse_drain_metrics`.
Malformed or missing counters are unavailable, and each caller retains its own polling policy.

### Phase 4: Fault Detection and Recovery

`Daemon` calls each service's `health_check()` every 5 seconds. `NativeEngineService` surfaces dead
PIDs (`(pid, endpoint_id)`). The Daemon reports deaths to the Controller. With in-place relaunch enabled,
an accepted report freezes heartbeat arbitration for `engine_restart_wait_timeout_sec`. A restart command
freezes arbitration for `engine_restart_freeze_sec`. Readiness clears the freeze and endpoint report dedup.
Heartbeat arbitration reports eligible abnormal endpoints after `heartbeat_fault_report_threshold` consecutive rounds.

Controller HTTP 503 triggers the existing re-registration path. Heartbeat HTTP requests use a
shared long-lived client with bounded retry behavior in `ControllerApiClient`.

### Phase 5: Shutdown

``` text
NodeManager.shutdown() — stop modules in reverse registration order:
  HeartbeatManager.stop()  → join threads
  RegisterManager.stop()     → stop registration thread
  NodeManagerAPI.stop()    → shutdown FastAPI
  Daemon.stop()            → stop 5s monitor thread, then stop each service
                             in reverse registration order (SIGKILL engine PIDs)
  (there is no NodeManagerConfig.stop() — the config object has no lifecycle)
```

### Container Snapshot

When `snapshot_config.enable_snapshot=true`, Native Runtime supports snapshot only for vLLM. The
resolved metadata path is forwarded in `vllm serve --snapshot-config` together with
`enable_auto_checkpoint=true`; routable endpoints use `/snapshot/health` instead of `/health` for
NodeManager readiness probes.

The vLLM snapshot-aware contract is:

| Response | Runtime state | Meaning |
|----------|---------------|---------|
| `200` | `READY` | engine health and the current suspend/resume phase are complete |
| `202` | `RUNNING` | engine is healthy but suspend/resume is still in progress |
| request failure / non-2xx | `STARTING` or `UNHEALTHY` | still within `startup_timeout` → keep `STARTING`; otherwise `UNHEALTHY` |

Suspend / resume lifecycle stays inside vLLM. NodeManager still owns the Motor-side glue:

1. Forward snapshot metadata into the native `vllm serve` CLI and select `/snapshot/health` probes.
2. Prepare / refresh snapshot metadata and framework state around restore (`job_name`, `pod_ip`,
   Controller DNS, model save/load paths, `data_parallel_master_ip`).
3. Before restored heartbeats resume, use the supervisor's old-to-new rank mapping to refresh
   generation targets. Refresh instance ID, IP and business port even if endpoint IDs did not change.
4. Gate cold-start heartbeat until checkpoint is done, and gate restore readiness until
   `start_cmd` has completed (`started_after_restore`).
   Native status probing checks this flag before and after each probe, so missing restore
   metadata cannot cause probes against an old endpoint while both IPs still match.
5. Start heartbeat arbitration only after `HeartbeatManager` is bound.

The vLLM sentinel continues to use the engine-only `/health` route internally. During cold start,
`/snapshot/health` READY means suspend has completed; the `checkpoint` field in snapshot metadata
barriers heartbeat until the container checkpoint is done. During container snapshot restore,
`/snapshot/health` READY means resume has completed and the engine is ready.

## Key Files

| File | Role |
|------|------|
| `motor/node_manager/main.py` | Thin process entrypoint: config, port allocation and `NodeManager.run()` |
| `motor/node_manager/node_manager.py` | Application lifecycle, module initialization, shutdown |
| `motor/node_manager/api_server/node_manager_api.py` | FastAPI start/stop/drain/switch-role/pause/resume/status/readiness APIs |
| `motor/node_manager/core/daemon.py` | Service discovery, preparable-service ordering, process monitor, `drain_engines` and `switch_role` |
| `motor/node_manager/core/services/native_engine/service.py` | LaunchContext creation, device pinning, native launch and recovery request |
| `motor/node_manager/core/services/native_engine/startup_acceleration.py` | Feature-gated vLLM StartPlan/graph-reuse environment, engine overrides and cache preflight |
| `motor/node_manager/core/services/native_engine/backends/base.py` | Shared launch-spec construction, final engine path validation and default log CLI hook |
| `motor/node_manager/core/services/native_engine/backends/vllm/log_cli_config.py` | Package version rules and native log CLI path configuration |
| `motor/node_manager/core/services/native_engine/models.py` | LaunchContext, CommandSpec, ProbeSpec, LaunchSpec and RuntimeState |
| `motor/node_manager/core/services/native_engine/factory.py` | Registers backend and health check classes by engine type. Each getter creates a new instance. |
| `motor/node_manager/core/services/native_engine/config_factory.py` | Lazily loads engine-specific CLI configuration adapters |
| `motor/node_manager/core/services/native_engine/backends/` | vLLM/SGLang command construction, configuration conversion and validation |
| `motor/node_manager/core/services/native_engine/supervisor.py` | Process groups, bounded native health probes and runtime state ownership |
| `motor/node_manager/core/services/native_engine/health_check/vllm/check_generation_methods/virtual_inference/` | Legacy vLLM virtual inference worker, requests and sampling; SGLang uses generative GET /health instead |
| `motor/common/utils/ai_cube.py` | `npu-smi info watch -s u` AI Cube usage sampling (shared, no engine_server dependency) |
| `motor/node_manager/core/services/registry.py` | Service registration and backend discovery |
| `motor/node_manager/core/services/memcache/` | Standalone Memcache process lifecycle and rank identity. The client config path comes from `MMC_LOCAL_CONFIG_PATH` and defaults to `/usr/local/Ascend/Motor/conf/mmc-local-inprocess.conf`. The standalone subprocess uses `mmc-local-standalone.conf` in the same directory. `migration.py` owns directed drain submission, receipt reuse, status and cancellation. The Pod UID and per-launch standalone rank directory identify the journal. Each new worker gets its own journal, and earlier records remain available for reconciliation. PreStop reports `drain_not_started` only after rechecking the source journal under the submission lock. A rejected exit is journaled before replying, preventing later recovery from submitting for the retiring source. Unknown submissions retain the exit budget. PreStop and whole-instance recovery share deadline-bounded terminal polling; a receipt alone does not release the source Pod. Only an enabled NodeManager mounts the migration API router. Ordinary pause and stop use the standard handlers. |
| Cross-node headless scale-in | A provider with only paused headless endpoints may request the source instance's ingress acknowledgement within its exit budget. With a confirmed plan it submits its own storage label through the standard directed drain. |
| `motor/node_manager/core/services/mooncake/` | Mooncake standalone store service (`store_mode="standalone"`: prepare phase writes the store config; the official `mooncake_store_service` subprocess is launched after engines and restarted in place on death). `kv_cache_store_config.master_server_address`, when set, is written verbatim (supports `etcd://h1:2379;h2:2379` HA forms) and takes precedence over `service` + `port` |
| `motor/node_manager/core/heartbeat_manager.py` | Native state polling, status mapping, heartbeat reporting |
| `motor/node_manager/core/engine_ft_manager.py` | Engine FT polling/reporting, active-endpoint validation and NodeManager-owned vLLM FT proxy |
| `motor/node_manager/core/register_manager.py` | Controller registration, StartCmdMsg validation, physical device ids and snapshot metadata/restore helpers |
| `motor/node_manager/core/services/native_engine/ascend_device_ids.py` | Device id discovery (`MOTOR_START_DEVICES`/allocation/`/dev/davinci*`) and per-endpoint `ASCEND_RT_VISIBLE_DEVICES` slicing |
| `motor/node_manager/api_client/controller_api_client.py` | Controller register, reregister and heartbeat HTTP client |
| `motor/config/node_manager.py` | NodeManager schema, endpoint derivation, ports and vLLM-only snapshot validation |

## Port and Address Rules

- Inference service ports and management ports are allocated from the NodeManager port allocator;
  native runtime health probes use the endpoint's `business_port`.
- Ports are validated before launch. The shared address helpers bracket IPv6 literals when building
  URLs and distributed addresses.
- `master_dp_ip`, D2D peer addresses and endpoint hosts are passed through the common address
  formatting utilities; do not concatenate IPv6 host and port strings manually.
- In multi-endpoint mode, device visibility is calculated from `local_world_size`; single-container
  offsets are applied after local device selection.

## Development Rules

- Keep native process lifecycle behind `Daemon` → `NativeEngineService` → `ProcessSupervisor`; do not call
  `subprocess.Popen` from API handlers or native engine backends.
- Native engine backends remain stateless and return immutable launch specifications.
- Add a regression test for every new state transition, CLI mapping, probe policy or cleanup path.
- Keep health probing outside endpoint locks; commit results under lock with generation checks.
- Health retries must remain bounded and timeout-only. Do not retry explicit HTTP rejection, TLS or
  configuration errors.
- Preserve the distinction between process liveness (`RUNNING`/`WAIT2START`) and service readiness
  (`READY`/`NORMAL`).
- New engine backends should add a backend/config package and tests without coupling `Daemon` to the
  engine-specific CLI.
- Keep the snapshot lifecycle (suspend/resume) inside vLLM. NodeManager forwards metadata, consumes
  the `/snapshot/health` readiness contract, prepares restore metadata, rebinds endpoint ids after
  restore, and gates heartbeat/readiness around checkpoint and restore `start_cmd`.

`NativeEngineService.wait_ready()` filters headless endpoints from its local HTTP target
list before calculating the timeout; non-headless endpoints still require `READY`.
An empty HTTP target list succeeds without asserting process liveness. Engine FT background
polling also excludes headless endpoints locally. Original endpoint lists, process monitoring,
heartbeat runtime states and instance-wide readiness checks remain unchanged.

## Testing

```bash
# Focused backend and supervisor tests
bash tests/run_tests.sh --serial tests/node_manager/core/services/native_engine/

# NodeManager module tests
bash tests/run_tests.sh tests/node_manager/
```

Important test areas:

- `tests/node_manager/core/services/native_engine/test_supervisor.py`: process-group ownership, state races, bounded
  timeout retries, headless liveness and cleanup.
- `tests/node_manager/core/services/native_engine/test_backends.py`: vLLM/SGLang command construction and ProbeSpec
  mapping and log-path integration;
  SGLang always pins `SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION=true` and keeps probe `GET /health`.
- `tests/node_manager/core/services/native_engine/backends/vllm/test_log_capabilities.py`: package version gates.
- `tests/node_manager/core/services/native_engine/backends/vllm/test_log_config.py`: log-path CLI configuration.
- `tests/node_manager/core/test_heartbeat_manager.py`: generation-safe status mapping and heartbeat
  behavior.
- `tests/node_manager/core/services/native_engine/test_service.py`: recovery latch, process-death handling, vLLM virtual worker registration gates (SGLang never creates a Motor monitor), runtime-state merge, monitor replacement, pull/stop serialization and rollback identity rules.
- `tests/node_manager/core/services/native_engine/health_check/vllm/check_generation_methods/test_native_generation_monitor.py`: probe deadlines, failure streaks, sleep, no fallback and cancellation.
- `tests/node_manager/core/services/native_engine/health_check/vllm/check_generation_methods/virtual_inference/test_requesters.py`: vLLM completion/metrics HTTP contracts and capacity-waiting parser.
- `tests/node_manager/core/services/native_engine/health_check/vllm/check_generation_methods/virtual_inference/test_worker.py`: warmup, loop intervals, capacity-aware failure threshold, abnormal flag, idempotent start and thread/client cleanup.
- `tests/node_manager/core/services/native_engine/health_check/vllm/check_generation_methods/virtual_inference/test_capabilities.py`: `should_enable_vllm_virtual_inference` gates (config / DP0 / headless / threshold).
- `tests/common/utils/test_ai_cube.py`: npu-smi watch support detection and usage parsing.

## A5 MemCache 独立 DRAM 池

显式 A5 standalone 支持 combined、vLLM 和每个引擎 Pod 一个 NodeManager。冷启动时，NodeManager 先向 Controller 注册。收到 `/node-manager/start` 后，`Daemon.pull_engine()` 调用 `LocalService.prepare()` 校验本地通信资源、两份 conf 和 Pod 的 DRAM 预算，随后用客户端 inprocess conf 启动引擎。两份 conf 的协议必须一致。使用 `host_shm:device_urma` 时，两份都须显式配置 `deployment_mode=standalone`。旧 `device_urma` 配置可省略该字段。

P/D 可通过 `ASCEND_GLOBAL_RESOURCE_CONFIG` 选择传输协议。NodeManager 不据此限制独立池启动或改写池化开关。在支持 UBoE 的机型上，MemFabric 1.5 可通过 `MF_DEVICE_URMA_ENABLE_UBOE=1` 为 `device_urma` 启用 UBoE。启动检查仍要求 `ASCEND_LOCAL_COMM_RES={"version":"1.3"}`、`ASCEND_LOCAL_COMM_RES_PATH` 为空且 `MF_HYBM_RDMA_USE_HCOMM` 不为 `1`。

A5 standalone 按计算节点管理 LocalService。同机引擎 Pod 共享宿主机目录 `/run/mindie-motor/memcache`。在 P/D 部署中，P 的 NodeManager 初始化时按命名空间及池的两组端点持有节点上的共享登记锁，启动前会再次校验并登记。同节点新建 provider 时优先选择已登记的 P；只有没有同池 P 时，D 才能取得独占 provider 锁。已有 D provider 继续持有池段，直到正常退出或重建；下一代重新选主。多个同角色 Pod 仍由节点锁选出一个，跨机各自选主。启动定向 KV 迁移要求本 Pod 持有本地 provider 的 PID 和 rank，无法取得节点锁时在引擎启动前报错。模型加载与建池可以重叠。仅重启引擎时，存活的独立进程继续持有缓存池。

A5 的 `LocalService.pull()` 在同一 NodeManager 内串行检查和启动子进程。子进程创建失败或立即退出时，启动请求走失败清理路径。子进程存活时，启动请求无需等待身份文件或 MetaService 的 DRAM 容量。停止等待超过 5 秒时，NodeManager 保留子进程记录、迁移身份目录和节点锁，后台回收完成后才允许重新启动。A5 worker 的 `init(0)` 返回非零时，记录状态码并退出。主动停止时撤销 P 的候选登记。健康检查发现 A5 子进程退出时记录 PID 和退出码。

冷启动时若 KV 服务启动失败，Daemon 回滚本次新拉起的引擎端点，保留进程监控和自杀仲裁。Controller 重试成功后，引擎就绪会启动 FT 上报。A5 持池 P 关闭自愈时，健康检查确认子进程退出后会释放 provider 锁和 P 登记锁；同池没有其他 P 登记时，待命的 D 可在健康检查中接管。

A3 standalone 延续原有启停行为。开启 KV 迁移时，启动仍使用迁移提交锁，在锁内复查进程，并由 worker 检查 `init(0)` 返回码后写入 PID 和存储 rank。关闭迁移时，worker 沿用原生初始化后的等待行为。停止等待超过 5 秒时，A3 清理本地记录和身份目录，后续启动可以继续。

启用定向迁移时，worker 将 PID 和原生存储 rank 原子写入身份文件。NodeManager 读取后复核进程和身份目录，读取期间发生进程替换时终止本次源端识别。
