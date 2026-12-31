# Coordinator Module — Architecture & Implementation

## Multi-Process Architecture

The Coordinator is the **inference scheduling gateway** — it exposes an OpenAI- and Anthropic-compatible API, schedules requests across engine instances, and runs as a **multi-process system** with ZMQ-based IPC and POSIX shared memory for workload data.

``` text
CoordinatorDaemon (parent process, async main loop)
│
├── MgmtServer (1 process)               — Management HTTP + control plane
│     owns: InstanceManager master (TYPE_MGMT, KV register), CircuitBreakerManager,
│           precision tables, schema-7 WorkloadSharedMemoryOwner, ZMQ ROUTER + PUB
│     start order: 1st | stop order: last
│
├── ObsServer (1 process)                — Observability API
│     owns: MetricsCollector, external GET /instances, SchedulerConnectionManager (DEALER to Mgmt)
│     start order: 2nd
│
└── InferenceWorkers (N processes)        — OpenAI- & Anthropic-compatible API
      owns: RequestManager, SchedulerClient (ZMQ DEALER for control-plane RPC only),
            WorkloadSharedMemoryReader (Rust CAS allocate/release)
      start order: last | shared socket via SO_REUSEPORT
```

**Why spawn (not fork):** `multiprocessing.get_context("spawn")` starts each process from a clean Python interpreter. This avoids inherited file descriptors, lock states, and CUDA/NPU context corruption that plague `fork`.

**Process lifecycle:**

- Start invocation order: Mgmt → Obs → Inference. `_start_processes()` calls each manager's `start()` in turn;
  `BaseProcessManager.start()` starts child processes and checks liveness, without waiting for Mgmt socket binding,
  SHM creation, or readiness. Child initialization can overlap subsequent starts, so this is not an initialization
  completion order or a dependency-readiness barrier. A failed manager start is logged and the loop continues.
  Mgmt binds ROUTER/PUB and creates SHM during its own initialization; use component code, logs, and readiness
  checks to assess actual connection, waiting, retry, and failure behavior.
- Stop order: Inference → Obs → Mgmt (reverse, via `STOP_ORDER` constant)
- Termination: `terminate()` → `join(timeout=10s)` → `kill()` (three-stage, graceful first)
- Health supervision: `SubprocessSupervisor` monitors child PIDs, auto-restarts dead processes

The Kubernetes Coordinator preStop hook posts to the Pod-local `/connection-drain` management endpoint.
The management process writes the drain marker. Workers close their HTTP listeners and use Uvicorn connection
shutdown to let active responses finish. The hook polls GET on the same endpoint and returns on the first
confirmation that all expected Workers have fresh reports with no pending connections or tasks.
The hook budget is 570 seconds within a 600-second Pod grace period. The first 10 seconds allow routing updates to propagate before the drain request.
The readiness API preserves HTTP 200 with `ready=false` when only the routing topology is unavailable.
The Coordinator Kubernetes readiness probe requires HTTP 200 and `ready=true`; the upgrade script
synchronizes `probe.py` in the mounted ConfigMap before starting replacement Pods.

### vLLM Render Tokenization

Each inference worker tries the local vLLM Render sidecar before routing and stores the normalized token IDs in
`RequestInfo` when Render is enabled. An explicit `render_config.enable` value takes precedence; when it is omitted,
Prefill `kv_cache_affinity` scheduling enables Render by default only for vLLM deployments.
Render failures fall back to the local tokenizer;
validation errors are returned directly, and Render health does not gate Coordinator startup.
Deployer configuration and process generation are self-contained in `examples/deployer/lib/generator/render.py`;
copying examples to a deployment host requires no Motor installation. Motor owns its separate local configuration
in `motor/config/coordinator.py`; `examples/deployer/coordinator-only.sh` retains its embedded local Render launcher.
Complete deployments inherit compatible engine arguments. Model inputs live in `render_config.launch_args`:
`model` overrides the Render directory and is emitted as a positional argument; `served_model_name` must match
engine names in complete deployments. Coordinator-only requires both explicitly, ignoring engine sections.
Coordinator config preserves the launch-argument dictionary; model validation belongs to the deployment launcher.
Adapters own images, mounts, lifecycle and address policy:
K8s uses loopback endpoints with wildcard listeners for probes, Docker permits remote endpoints, standalone binds loopback.
`render_config.backend` defaults to `rust` (`vllm-rs render`); `python` selects `vllm launch render`.
Explicit launch arguments override inherited values. Command generation checks a backend-specific argument allowlist;
only supported engine arguments are inherited. The Python backend defaults to four workers and
`hf_overrides.quantization_config=null`; Rust rejects `hf_overrides` and worker arguments and needs no Python CPU bootstrap or Ascend driver mount.
Rust has no independent Derender: enabled Render plus `enable_token_only_decode=true` requires `backend=python`.
Rust startup checks for `vllm-rs` beside the current Python environment's `vllm/__init__.py`, then falls back
to the original PATH command. Discovery runs in the target runtime using package metadata without importing vLLM.
No extra binary-path configuration or automatic backend switch is introduced.
The standalone launcher uses the same argument contract, covered by deployment tests.
Generate request construction omits null numeric sampling defaults from older Rust Render; explicit numbers and
nullable fields such as seed/logprobs are preserved, with no backend/version branch.

Normal text Chat/Completion requests use Render token ids for PD Prefill. With
`render_config.enable_token_only_decode=false`, streaming and non-streaming requests both use native OpenAI Decode;
with the option set to `true`, both use token-only Decode plus Derender. Completion multi-prompt runs one Prefill and
Decode per prompt, then merges choices and usage. Union follows the same per-prompt rule. Data obfuscation requires
token-only Decode.
Messages registers Render only (no Derender payload contract). Text/thinking/tool-use and text tool-result
requests reuse successful Render tokens via native `/v1/messages` Decode, regardless of `enable_token_only_decode`.
KV handoff/metaserver parameters are constructed before `prompt_token_ids` is injected. Media, including images
nested inside tool results, and locally tokenized requests stay on native preprocessing. Messages does not create
Derender sessions; dispatch rejects both token and image obfuscation for this API. Prefill cache counts from native
Messages or Generate are merged into Anthropic usage (including streaming message_start/message_delta), adjusting
input_tokens to exclude cached tokens; absent Prefill counts preserve Decode usage. OpenAI fields are not injected.
Unified PD topologies and PDHybrid materialize these decisions in an attempt-scoped `RenderAttemptPlan`. The immutable
plan owns the selected mode, ordered original/replay Render tokens, per-prompt engine IDs, and protected
fallback flag; topology code owns only Handoff, Trigger, Bootstrap, or single-engine coordination timing. Native-full
requests do not create a plan and stay on the existing native path.
Trigger must keep its Prefill and Decode requests in the same vLLM API family because Mooncake layerwise transfer
correlates completion signals by the complete vLLM external request ID. With token-only Decode disabled, both legs use
the native OpenAI API and Prefill injects Render token IDs into that request; with it enabled, both legs use
`/inference/v1/generate`. Mixing a token-only Prefill with native Decode produces different `generate-tokens-` and
`chatcmpl-`/`cmpl-` prefixes and leaves Decode waiting for a completion signal it cannot match.
Internal prompt IDs use `<root>#a<attempt>#g<generation>#p<prompt>` so retry attempts and whole-batch capability
fallback generations cannot consume stale Trigger callbacks.
Chat `echo=true`, non-text Chat, unsupported APIs/engines, and
locally tokenized requests remain on the native path. Streaming Derender requires vLLM 0.27.0 or later.

Context-budget checks reuse Render IDs. KV affinity/Conductor still load the local tokenizer eagerly; other modes
load it only after Render fallback.

Render tokenization forwards valid printable ASCII request IDs in `X-Request-Id` without changing the JSON payload.
The fallback warning includes the HTTPX timeout class in `timeout_type`. Transport timeouts retain their existing
exception message, circuit-breaker behavior and Derender status mapping. Correlation with sidecar logs depends on the
receiving side recording this header.

With `token_obfuscation_config.enable=true`, each Worker initializes one `ai-asset-obfuscate` data permutation.
Render token IDs remain the semantic IDs used by Derender, while `engine_prompt_token_ids` are the physical IDs sent
to vLLM and KV Conductor. GenerateResponse token IDs are deobfuscated immediately before Derender. The protected path
is fail-closed: it accepts Render token-only requests and disables native OpenAI fallback. Streaming output token IDs
are deobfuscated before each Derender call, and replay prompts are obfuscated again before engine rescheduling. The
permutation seed has no default and must be supplied through controlled configuration when obfuscation is enabled;
store it with the same access controls as the obfuscated weights and never commit or log it. Every obfuscation
parameter is model-specific (`vocab_size` / `token_white_list` for tokens; `patch_size` / `merge_size` /
`longest_edge` / `shortest_edge` / `temporal_patch_size` for vision), so none of them has a built-in default: an
unset value is `0` / `[]` / `""`. `resolve_token_obfuscation_config` reads an unset `vocab_size` from
`<model dir>/config.json` (`text_config.vocab_size`, falling back to the top-level key) and
`resolve_image_obfuscation_config` reads unset vision geometry from `<model dir>/preprocessor_config.json`; an
explicitly configured value always wins and `model_path` on either config pins the directory (default: the engine
sections' `engine_config.model`). `token_white_list` and `seed_content` can never be derived and are always
required — validation fails closed when a parameter is unset and no unambiguous model directory is available.

With `token_obfuscation_config.image_config.enable=true`, the Coordinator additionally obfuscates the Render
payload: `TokenizationService._obfuscate_images` walks every `TokenizedRequest.metadata["features"]["kwargs_data"]`
modality and calls `ImageObfuscationService.obfuscate_render_features`, which delegates to the SDK's
`ImageDataAssetObfuscation.image_render_obf` (the SDK owns the Render payload format and the patch layout, so the
Coordinator needs neither the msgpack codec nor the model flatten order). `null` entries are Render cache hits and
stay untouched; every modality is validated (same length, nulls preserved, non-empty strings) and only committed
after all modalities pass, so a partially obfuscated payload can never reach the engine. Any SDK failure or shape
violation fails the request closed. The mode requires `render_config.enable=true` and shares `seed_content` with
token obfuscation. Geometry (`patch_size`/`merge_size`/`longest_edge`/`shortest_edge`/`temporal_patch_size`) is
resolved at startup by `resolve_image_obfuscation_config`: an explicitly configured value always wins, every field
left at `0` is read from the served weights directory (`preprocessor_config.json`, both the current
`size.{shortest,longest}_edge` and the legacy `min_pixels`/`max_pixels` layouts). The directory comes from
`image_config.model_path` when set, otherwise from `CoordinatorConfig.engine_model_paths` (collected by
`resolve_engine_model_paths` from `motor_engine_{prefill,decode,encode,union}_config.engine_config.model`). Without
either source the unset fields must be configured explicitly, otherwise startup fails closed.
Derender failures are response-layer errors: request validation preserves HTTP 400/422 and its detail, timeout maps
to 504, unsupported capability maps to 501, and other availability or response failures map to 502. They do not retry
Prefill/Decode or count against an engine circuit breaker.

The deployer adds the sidecar to Coordinator Pods in all supported deployment modes. `render_config.image_name`
selects a CPU image; otherwise the service image and read-only Ascend driver libraries are reused without requesting
NPU resources. Optional `render_config.launch_args` entries are converted from snake_case JSON keys to
`vllm launch render` CLI arguments; Motor keeps ownership of model identity, endpoint and access-log arguments.

### EPD metadata routing

`epd_config.enabled` opts in to EC metadata routing for fixed vLLM Handoff.
The encoder publishes embeddings through the engine connector. Native Prefill
receives metadata-only media and EC handles. Native P/D legs strip client EC
handles when sending original media, including on fallback and token replay.
Render token-only paths are bypassed for metadata requests, and
layerwise/Trigger is rejected before E. With metadata routing enabled, hybrid
routes skip E and strip client EC handles before forwarding original media.
With metadata routing disabled, hybrid routes keep the legacy policy.
Unified PD allocates Prefill before encoding metadata. When Prefill exposes one
HTTP endpoint per rank, the allocated endpoint's rank determines the EC port
and Prefill uses that HTTP endpoint without a rank header. With a shared HTTP
endpoint, the request ID determines the rank. Native metadata requests to that
shared endpoint send the same rank in `X-data-parallel-rank` when DP > 1.
A fresh attempt regenerates EC metadata for its Prefill allocation. Streaming
retry plans use original media without the EC rank header. The fixed
configuration names one P instance and its EC address. Set explicit DP/TP
sizes for a multi-rank P. An explicit `consumer_zmq` URL requires one P DP rank.
Derived TCP addresses enclose IPv6 literals in brackets. Media cache keys use
the URL when it is a non-empty string or canonical JSON for other media forms.

Text bypasses E. Strict mode returns HTTP 503 for unavailable or failed E;
non-strict mode can send original media to P. Encoder transport retries keep
the request cancel scopes active during backoff. Multimodal responses with more
than one requested item require transfer IDs to match each item. Response
items also require an object for `metadata`. The `PD_Encode` span records
preparation duration even when preparation fails, plus round trip and rewrite
durations for completed stages.
Run `bash tests/run_tests.sh tests/coordinator/router/epd/` for routing regressions.

### HA: Master/Standby

- `StandbyManager` controls which node is master via external coordination (e.g., etcd lease)
- `RoleShmHolder` creates `coordinator_standby_role` shared memory (9 bytes: 1B role + 8B heartbeat ns)
- Daemon writes heartbeat every `ROLE_HEARTBEAT_INTERVAL_SEC` (2s); Mgmt process checks staleness (>5s = unhealthy)
- **InferenceWorkers are prestarted on both master and standby** — Mgmt, Obs, and Inference are started before role election so a promoted standby can serve without starting workers during the handover. Standby readiness remains `0/1`; only the master is service-ready.
- On role change: `on_become_master` retains/starts Inference workers; `on_become_standby` writes the standby role and stops Inference workers while keeping Mgmt and Obs alive.

A non-empty `motor_deploy_config.service_discovery_config.probe_ips.controller` list enables
Controller probing. Candidates share `motor_controller_config.api_config.controller_api_port`
from the caller's local JSON; without this list, the existing addressing path remains.

The HA Daemon starts its process-owned monitor before election callbacks; each Inference Worker
starts its own monitor during lifespan initialization. Mgmt/Obs do not start Controller monitors.
Alarm reporting reads the cached Controller API address and uses the caller's management TLS.

### HA: Dual Active

With standby off, `dual_active_config.enable_dual_active=true` runs two independent K8s Coordinators without election. Standby takes precedence.

- **Deployment.** Both Pods serve inference through one Service and discover peers through a Headless Service. Inject `COORDINATOR_PEER_SERVICE`, `INFER_SERVICE_NAME`, `POD_IP` and `POD_UID`.
  For two-node rollouts use `maxSurge: 0` and `maxUnavailable: 1`. InferServiceSet instead appends required anti-affinity scoped to a fresh `motor.mindie.io/coordinator-revision` per render, preserving user terms.
- **Membership.** Controller fans out to Pod IPs and retries a current SET for unconfirmed replicas using Pod UID, restart count and acknowledgements. Keep the existing KV Conductor lookup.
- **Local ledger.** Each Mgmt owns schema-7 workload SHM. Workers CAS only local reservations and releases. Score local tokens plus the latest peer view received via Pod-local PUB. Reapply both after ADD or a full instance refresh, even at the same peer revision.
  If peers report different physical endpoints for the same instance and endpoint IDs, Mgmt keeps only the local identity match, omitting the pair if none matches. Periodic refresh rechecks conflicts and advances the Worker view revision when the selected identity changes.
- **Publication.** Workers notify Mgmt via nonblocking Unix datagrams. At `sync_window_ms` (10 ms), check for at least `sync_change_threshold` (8) notifications. Otherwise wait until `quiet_window_ms` (40 ms), measured from the same first notification.
  Reset before sending. Publish only changed absolute endpoint values, including zeroes. Disabling `enable_incremental_sync` suppresses notifications and deltas in both directions.
- **Recovery.** Send full snapshots on startup and every 500 ms by default. Skip failed SHM reads and force a full snapshot on recovery. Require a full snapshot after a sequence gap, incarnation change or expiry (two periods without an update).
  Retry DNS failures. Drop removed peers on successful discovery. Upgrade both Pods together for ZMQ PUB/SUB v2. Restrict unauthenticated IPv4/IPv6 TCP 1030 to trusted peers.
- **Selection.** `enable_staggered_scheduling` defaults to true and only affects unpinned built-in P/D/U allocations with one live peer. Disabling it retains combined scoring.
  Use all load-balance scores, the selected dynamic bucket or the eligible KV pool. Load-gated affinity prioritizes maximum weighted hits. Unified affinity retains minimum prefill cost within the score window.
  Sort near-best endpoints (default tolerance 8) by instance and endpoint IDs. Peers sample opposite halves, each giving a shared median half weight.
- **Metrics.** Single and standby retain v2. Dual v3 keeps `active_tokens` local, adds `remote_active_tokens` and computes `fresh_load` from combined tokens. `motor:coordinator_peer_sync_up` is 1 only with exactly one valid peer view, including an idle peer.

## IPC: ZMQ Protocol + Shared Memory

### ZMQ (Mgmt control plane ↔ Workers/Obs)

**Transport:** `zmq.asyncio` ROUTER/DEALER over Unix IPC sockets (`ipc://<tmpdir>/scheduler_frontend`). Mgmt binds; Infer/Obs connect. Path names are historical (P3 did not rename IPC).

**Serialization:** `msgspec.msgpack` (not pickle) with zero-copy optimization — payloads >1024 bytes go in separate ZMQ frames to avoid msgpack decoding overhead on the receiver side.

**Request types** (defined in `zmq_protocol.py: SchedulerRequestType`). Data-plane allocate/release is **not** an RPC — Workers CAS on schema-7 SHM.

| Request | Direction | Purpose |
|---------|-----------|---------|
| `GET_AVAILABLE_INSTANCES` | Worker/Obs → Mgmt | Cold start / PUB loss / stale heartbeat: instance list and workload SHM name |
| `GET_INSTANCE_STATUS` | Obs → Mgmt | Authoritative available/unavailable/paused instance health and circuit-breaker snapshot for external `GET /instances` |
| `CONFIRM_SAMPLE` | Worker → Mgmt | Compatibility wire value for cross-worker, per-D entry-side sampling admission |
| `RECORD_PRECISION_RESULT` | Worker → Mgmt | Records global consecutive failures + probing state |
| `FINISH_PRECISION_ACTION` | Worker → Mgmt | Clears probing after a probe/alarm cycle |
| `DISMISS_PRECISION_ALARM_STATE` | Worker → Mgmt | External recovery cleared the alarm |
| `CIRCUIT_BREAKER_REPORT` | Worker → Mgmt | Worker reports instance failure/success to the circuit breaker |

There is no `ALLOCATE_ONLY`, `UPDATE_WORKLOAD`, or `REFRESH_INSTANCES` RPC.

**Instance change broadcast:**

- Mgmt publishes multipart `[INSTANCE_CHANGE_TOPIC, version_bytes]` via ZMQ PUB (`ipc://<tmpdir>/scheduler_instance_pub`)
- For ADD/DEL events an extra msgpack frame carries an incremental **delta** of the instance list change; workers patch their cache with it. SET (full-replace) events skip the delta.
- An endpoint leaving the available snapshot stops receiving new allocations. HTTP pool refresh retains clients with registered in-flight requests until a later refresh can close them idle. A successfully applied explicit DEL delta identifies endpoints to cancel immediately.
- Each worker subscribes to the PUB socket; on notification, invalidates or patches its cached instance list
- Workers also detect `instance_version` bumps in the workload SHM header as a backup signal
- Circuit-breaker state changes are published on `CIRCUIT_BREAKER_TOPIC` (multipart `[topic, msgpack_payload]`)
- Trip writes SHM `flags.BLOCKED` first; `CIRCUIT_BREAKER_TOPIC` PUB follows only after that write succeeds (heartbeat retries both)

### Workload Shared Memory

**Purpose:** Infer Workers read per-endpoint workload and commit allocation/release via per-slot Rust CAS. Mgmt owns the membership transaction, publishes blocked flags and updates heartbeat. Worker attach uses Rust POSIX SHM.

**Layout:** Schema 7 uses a 128-byte header and 64-byte aligned slots, with a fixed product capacity of 10240 slots. Creation, attach validation, and Python ctypes allocation reject zero or over-capacity values before mapping or allocating. The header contains the membership seqlock, published slot span (including holes), capacity, instance version, heartbeat, three role counters and a 128-bit mapping epoch. Each slot contains atomic identity and role/generation fields, a 128-bit ledger (valid/blocked, 30-bit slot tag, in-flight count, token load), and a second 128-bit word for the tag and cumulative allocations. See [Coordinator 调度热路径 Rust 设计文档](../../../../docs/zh/design/coordinator_scheduler_rust.md) for offsets and FFI status codes.

**Membership and scoring:** Begin and staged writes affect only process-local state. Mgmt raises the seqlock after validating the complete plan. Existing endpoints keep their physical slots and workload; replacement invalidates the old tag before publishing a new one. The writer lock protects process-local staging and cached header state. Slot and header reads and Worker CAS operate on atomics. The Worker brackets batch scoring with seqlock checks, bounds `entry_count` before ctypes allocation, and rejects a stable sample when the returned row count differs from the header count; a failed sample retries and exhaustion preserves the previous cache/meta and heartbeat decision. The native score reader also rechecks validity and tag after loading identity, so a direct read can discard a slot replaced mid-read. Same-tag workload updates leave the identity valid.

**Allocation and recovery:** Commit and release use the original epoch, slot and tag. Release never re-locates the current endpoint when a ticket has gone stale. Workers trigger a full `GET_AVAILABLE_INSTANCES` refresh when heartbeat is stale for 5 seconds. Creation and attach require lock-free 128-bit atomics. The Python loader checks ABI 6 and schema 7 exactly. Rebuild the native library and run Mgmt and Workers from the same build.

### Role Shared Memory (HA)

``` yaml
Name: coordinator_standby_role
Size: 9 bytes
  [0]:     role byte (ROLE_SHM_MASTER=1 / ROLE_SHM_STANDBY=0)
  [1..8]:  heartbeat timestamp (nanoseconds, 8B unsigned)
```

Role byte is 0 (standby/unknown) by default; the daemon writes 1 only after acquiring the master lock (e.g., etcd lease). Initial role is always standby when master/standby is enabled, so Mgmt does not report master before the lock is acquired.

Mgmt process checks this SHM for liveness probe: `getppid() != daemon_pid OR role_shm_heartbeat stale >5s → unhealthy`.

## Scheduling & Routing

Dedicated Decode streaming forwards keep `infer_timeout` as the HTTP transport timeout and apply
`exception_config.decode_first_token_timeout` (default `480` seconds) as a separate absolute deadline until the
first complete response frame. The deadline is removed after that frame, so later token gaps retain the existing
transport behavior. BOOTSTRAP/TRIGGER arm the deadline when Prefill completes rather than when the concurrent Decode
request is dispatched. HANDOFF subtracts time already spent after Prefill completion; multi-prompt HANDOFF tracks
that timestamp per prompt. Prefill/Hybrid first-token handling continues to use `first_token_timeout`, non-streaming
Decode forwards use `infer_timeout`, and the client-facing streaming response keeps `infer_timeout` as its overall
wall-clock deadline.

### Scheduling Policies (pluggable)

Located in `scheduler/policy/`, each policy implements `BaseSchedulingPolicy`:

| Policy | Algorithm | When to Use |
|--------|-----------|-------------|
| `RoundRobinPolicy` | Simple atomic counter, mod endpoint count | Uniform workload, no KV cache locality |
| `LoadBalancePolicy` | Reads workload SHM, picks endpoint with minimum active tokens | Heterogeneous workloads, varying request lengths |
| `KvCacheAffinityPolicy` | Queries KV Conductor (via `ConductorApiClient`) for prefix match; prefers endpoints with cached blocks | High prefix reuse, PD disaggregation |
| `DynamicBucketPolicy` | Splits instances into deterministic length buckets (two by default, N when boundaries are configured), then combines request length affinity with adjacent bucket active-token loads | Mixed short/long Prefill, Union, or Decode workloads |

**Conductor `/query` wire encoding** (`ConductorApiClient.query_conductor`):
`kv_conductor_config.query_encoding` (default `"msgpack"`) selects the wire
format. MessagePack requests are sent via `SafeHTTPSClient.post_bytes()`
(msgspec-encoded, `Content-Type: application/msgpack`) and responses are
decoded by Content-Type (msgpack via `msgspec`, otherwise JSON — legacy
JSON responses can still be decoded). Request encoding does not automatically downgrade:
set `query_encoding: "json"` explicitly for JSON-only conductor binaries.

**Conductor cache identity** (`motor/coordinator/models/cache_identity.py`, `motor/config/coordinator.py`, `motor/config/config_utils.py`):
`identity_mode` defaults to `legacy`; `v1` enables identity isolation without a group-number setting.
Top-level and nested Conductor identity modes must agree. In v1, config loading derives
`CoordinatorConfig.request_model_map` from vLLM P/D/Union `served_model_name` aliases (falling back
to `model`) and enabled `lora_modules`; this internal map is not a second user-maintained mapping.
The config helper intentionally does not import Coordinator models to avoid package import cycles.
Ingress saves a validated `RequestInfo.cache_identity` (schema_version 1, Base/LoRA adapter, nullable
nonempty UTF-8 cache_salt). Unknown/missing model names remain unresolved and do not get Base scores.
Original inference model/salt stay in the request for native P/D, Render, token-only and retries.
The affinity client sends `cache_identity` in either JSON or MessagePack only in v1 and accepts
scores only when the response carries `X-KV-Identity-Protocol: 1`, including zero-hit responses.
Missing or invalid confirmation returns an empty result for scheduling fallback and leaves the query failure
count unchanged. Sub-block prompts still skip Conductor. Legacy requests retain their previous wire fields
and response handling.

**Factory registration** (`factory.py`): `SchedulingPolicyFactory` maps policy name → class. New policies register here.

The policy is selected per role by `SchedulerConfig.type_for_role()`: `prefill_scheduler_type` serves Prefill, Encode and Union; `decode_scheduler_type` serves Decode. Both default to `LOAD_BALANCE`; Decode supports load balance / round robin / dynamic bucket, while KV affinity applies only to P/U. Deprecated `scheduler_type` migrates only to role fields that are not explicitly configured. When a role uses `kv_cache_affinity`, a sub-mode is chosen by `kv_affinity.mode`:

- `unified` (default) — single score fusing affinity and live load; pick the minimum
- `load_gated` — keep the N least-loaded endpoints, then pick the longest cached prefix

Tunables live under `CoordinatorConfig.scheduler_config.kv_affinity`: `mode`, `load_weight`, `overlap_credit`, `prefill_load_scale`, `load_gate_topn`, `w_npu`, `w_cpu`, `w_disk`, `w_cpu_remote`, `w_disk_remote`, `hit_rate_threshold`. The remote weights default to `0.0` and score the pool-global blocks beyond local coverage; `kv_conductor_config.global_hit` (default `false`) controls whether the conductor computes those fields at all. When `w_cpu_remote > 0` or `w_disk_remote > 0`, `KvCacheAffinityPolicy._tier_hit_tokens()` incorporates `cpu_global_hit` / `disk_global_hit` into the logged tier coverage. `ConductorApiClient` registers P, D, and U instances uniformly (`_KVA_ROLES = {ROLE_P, ROLE_D, ROLE_U}`, with Decode IDs formatted as `{engine}-decode-{id}`), falls back to instance `model_name` when `model_path` is empty during central pool registration, and reconciles missing central `<backend>-pool` workers in `re_register_kv_instances()`. Standalone `motor.coordinator.register` accepts `--kv-events-port` / `--kv-replay-port` for either Prefill-only groups or combined Prefill+Decode groups.

Dynamic-bucket tunables live directly under `scheduler_config`: `dynamic_bucket_boundaries` (inclusive upper bounds in tokens; the bucket count is boundaries plus one, default `[32768]`), `dynamic_bucket_medians`, `dynamic_bucket_counts` (per-bucket instance counts or ratio weights; every endpoint of one instance shares that instance's bucket; isolation is by instance count, not DP rank), and the per-bucket scales `dynamic_bucket_length_scales` / `dynamic_bucket_load_scales` (empty lists broadcast `1.0` / `4.0` to every bucket; explicit lists must contain one positive finite value per bucket). Deprecated two-bucket scalars (`dynamic_bucket_border`, `*_median`, `*_scale`, `*_bucket_count`) are migrated by `CoordinatorConfig.from_json` into the list layout with a warning; any list-based field present wins and the scalars are ignored. An internal `dynamic_bucket_legacy_layout` marker is forwarded through the connection manager and client: migrated medians retain independent `short > 0` / `long > border` validation, and a single positive legacy count fixes that side while the other gets the remainder (clamped to keep both nonempty). New list counts use whole-pool proportional quotas and largest remainders before repairing empty buckets; they do not reserve one slot per bucket before applying weights. `AsyncSchedulerClient` always builds `MultiBucketSelector`; a single boundary yields the classic short/long split. Prefill and Union use the bucket selector when `prefill_scheduler_type=dynamic_bucket`; Decode enables it independently with `decode_scheduler_type=dynamic_bucket`. Encode falls back to load balance and retains multimodal workload accounting when its shared prefill policy selects dynamic buckets. Either role setting enables tokenizer metadata extraction and eager tokenizer loading even without KV events or a Conductor service. Workers send every endpoint in the selected bucket so the CAS slow path can reselect the lightest member from its fresh workload view.

Configuration loading validates non-empty integer boundaries in strictly increasing order, aligned `medians`/`counts`/`scales` lengths and ranges, and one positive finite value per scale entry. Dynamic-bucket selection and allocation both use tokenized prompt length from `get_request_token_length` (cached token IDs or tokenizer output). `make_dynamic_bucket_allocation_workload` commits this token count, unlike the existing Decode load-balance policy which commits request-body length (`req_info.req_len`). Selection details and candidate loads are logged at DEBUG level. The load-affinity sigmoid uses the destination bucket's `load_scales[j]` for its slope and a separate `load_threshold` for its midpoint (`1 / load_scales[j]` when moving to a longer bucket, `1` when moving to a shorter bucket). Multi-bucket selection evaluates only the two adjacent buckets; its length affinity is `sigmoid_down(length_scales[i] * ((L - lower) / (median - lower) - 1))`. Empty target buckets fall back to the nearest non-empty bucket. This is bidirectional soft isolation: a request below its initial bucket median can move to a shorter bucket even at equal load; Prefill short-bucket capacity is not reserved.

`hit_rate_threshold` (default `0`, range `[0, 1]`) is a pre-ranking gate: `0` disables only
this gate, not other fallback paths. Positive values require the best weighted, prompt-capped
prefix hit rate to be **strictly greater**; equality returns `[]` and falls back to load balance
without treating it as a conductor failure. `1` always declines affinity. The gate runs over all
collected candidates before load-gated filtering, not over the final selected endpoint alone.

**Candidate and fallback contract:** Conductor responses are sparse. When at least one current
candidate instance is reported, `_collect_load_candidates` includes every available candidate,
treating missing instances/DPs as zero-match. With remote weights enabled, a missing DP/instance
inherits the instance-level (or tenant-level) pool-root hit, but only for media whose remote
weight is positive; the fallback gate is per medium, so a non-zero global field for a zero-weight
medium does not keep affinity alive. No current instance data (and no enabled tenant-root hit)
returns `None` for load-balance fallback. Prompts shorter than a known block size (including
empty tokenization results) skip the query and synthesize all-zero matches; the threshold still
applies. Three consecutive query failures open a process-local circuit for 30 seconds.

**Allocation contract:** Initial affinity scoring uses endpoint SHM workload. The Worker then
CAS-commits locally. On CAS CHANGED or invalid candidates, `allocate_arbitration.py` re-picks:
unified reuses every candidate's prefill cost with fresh composite load (endpoint +
`endpoint_instance_score_weight` × instance mean; default weight `0.05`). Load-gated re-picks
by fresh composite load among up to three retained affinity candidates inside the original
gate; it does not rebuild the global N-lowest-load set or preserve longest-prefix order.
`scheduled.score` on the fast path is the candidate-validation load score, not the unified score.
P/U affinity commits `max(0, isl - weighted_matched_tokens)`; `overlap_credit`, `prefill_load_scale`
and `load_weight` affect ranking, not that delta. Release uses the committed workload.

**Session affinity / Agent Hint KVC:** session stickiness is opt-in via
`MOTOR_SESSION_AFFINITY=1`; multi-worker coordinators must also set
`MOTOR_SESSION_AFFINITY_SHARED=1` so the pin table lives in shared memory.
`MOTOR_SESSION_AFFINITY_PLACEMENT=balanced` spreads new pins by pinned-session
count instead of falling through to the policy; epoch mismatches invalidate the
pin and parent pins propagate to child sessions. `MOTOR_SESSION_AFFINITY_ROUTE=0`
keeps the pin as a location ledger only (KVC manage requests use it, routing
does not). The normalized protocol is body-only: canonical nested blocks in request-body
`agent_hint` take precedence field by field over legacy flat fields in the same object;
unknown extensions are preserved. `X-Agent-Hint` is not decoded. Lifecycle state travels
in body `agent_hint.session.state`; dispatch maps it into session-targeted
`context_management` (`pause`→offload, `resume`→prefetch, `stop`/`compact`→evict,
`start`/`append` no edit) so resume/control reaches the engine in the same request. A valid
session-targeted explicit `context_management` manage request wins and drops
the `session_control` fallback; otherwise an existing context-management block
is merged without overwriting unrelated edits or extensions. Only
`manage_request=true` with non-empty `edits` counts as an explicit manage
request; `manage_request=false` is treated as no intent and does not suppress
the fallback. The lifecycle hook runs only after dispatch succeeds with a
non-error response, so routing uses the old pin and failed requests do not
commit lifecycle state. It drives the KVC lifecycle (`kvc_lifecycle_config`)
with four canonical states: `pause` records pause, `resume` prefetches an
offloaded session, plain `running` never prefetches, and `finalize` evicts and
releases pins. There are no server-side idle timers. Terminal `stop`/`finalize`
requests may use an existing pin for placement but never write a new one. It
also mirrors the request's actual session-targeted `context_management` edits
into the local `offloaded` / `evicted` ledger under the same session lock,
without waiting for an engine response; once finalized, only explicit `evict`
intent is accepted. This ledger records Motor's accepted local residency
intent, not confirmed physical engine KV state. `tool`/`suspend` are deprecated
aliases for `pause`, and only a `running` event with a newer epoch may reuse a
finalized `session_id` as a fresh context generation. A status event without an
epoch does not compare against or overwrite the recorded epoch; it acts on the
current session epoch. Actions are serialized through a bounded queue; the removed
`offload_kv_usage_high_water` capacity gate is no longer applied. Per-worker counters are exported as
`motor:kvc_*_total{worker="N"}` (`agent_hint_metrics.py`).
Session affinity, placement, and endpoint ranking share the existing
`scheduler_config.policy_plugin` socket and `mindie_motor.scheduling_policies`
Entry Point group; there is no separate `session_affinity_policy` config or
affinity plugin socket. API v2 `EndpointSelectionPolicy.rank()` remains
supported, while API v3 `SchedulingPolicy.decide(selection)` returns an optional
`SchedulingDecision(pin, placement, ranked)`. Each field may be `None`, in which
case Motor runs its built-in capability; returning `None` or an all-`None`
decision uses the full built-in path. `pin` is a `ResolveDecision` validated
against Motor-owned pin state (`stale` needs an ineligible own pin, `epoch`
needs changed non-null epochs, `migrate` requires `migration_allowed=True` and a
positive finite benefit). `placement` is `fallback`, `balanced`, or `candidate`
(candidate requires an eligible instance and may carry an optional endpoint;
`fallback`/`balanced` must not carry IDs). `ranked` is a nonempty,
duplicate-free subset of live candidates with finite scores. Policies must not
set `expected_own`; Motor owns all pin
mutations. API v3 is invoked once per allocation attempt and does not retry the
plugin after a CAS conflict; it falls back to the built-in path. Candidate pin
placement uses per-role revision-checked commits and `place()` returns the
committed/reused pin snapshot for conditional endpoint writeback.
`AffinityContext.hard_pin=True` marks `SchedulingConstraint` and KV manage
requests: the own pin bypasses the load gate while migration stays disabled;
new pin placement still uses the gated placement-eligible set.

Soft pin rebalancing is built into Motor and does not require a plugin.
`MOTOR_SESSION_AFFINITY_REBALANCE=1` is effective only with finite
`MOTOR_SESSION_AFFINITY_REBALANCE_BUDGET > 0`.
Unset/`0`/negative/invalid budget disables migration; roles default to
`prefill,union`; window defaults to `10s` (invalid/`<=0` warns and uses 10s);
cooldown defaults to `30s` (`0` disables per-session cooldown; invalid/negative
warns and uses 30s); built-in scoring uses `load_weight=1.0`,
`min_cost=0.0`, and `skew_ratio=0.3` by default (all overridable through
`MOTOR_SESSION_AFFINITY_REBALANCE_{LOAD_WEIGHT,MIN_COST,SKEW_RATIO}`);
state dir defaults to `/dev/shm`. The built-in score computes
`effective_cost=max(request_active_tokens, min_cost)` and
`benefit=load_weight*(pinned_load-candidate_load-skew_ratio*pinned_load)-effective_cost`,
choosing the maximum positive benefit with `placement_seq` tie rotation. An API
v3 policy may instead return `ResolveDecision(outcome="migrate", ...)` only
when `affinity.migration_allowed=true`; Motor validates cost/benefit and sends
all migrations through the same role/cooldown/budget sidecar. `pin_rebalance_state.py`
keeps a flock-protected sidecar `motor_session_affinity_rebalance_<key>_s65536_v2.bin`
(magic `MSRBL2`, v2): each role budget slot stores
`(window_start_s, window_s, used)`, so changing the window across restart resets
the window; per-session cooldown stamps are hashed by `(session_id, role)`.
Corrupt `used` returns `degraded` (with a warning and failure count) for the
current window, then resets and recovers in a later window; closed fd or I/O
failure returns `degraded` and holds the pin.
Own-pin migration lookup uses the unfiltered eligible pool; built-in fallback
and new `place()` use gated eligible. Target failure uses the bounded
`migrate -> own pin -> policy` path;
`drop_session_if_instance()` reports whether affinity resolution should be
skipped (true for absent/just-dropped/still-failed pins, false for a concurrent
repin to another instance). A fresh/balanced placement's pin snapshot guards the
post-allocation endpoint write so a concurrent epoch update or finalize cannot
be overwritten. `request_active_tokens` is computed only on demand and reused
for the request; final workload demand is calculated after selection, while
`round_robin` keeps zero demand.

The shared table uses `MSAFF8` with four per-role revisions in the header and
144-byte slots. Revisions advance only when a role's pin counts actually change
(new key, rebind, drop, cross-instance eviction); same-instance hit/re-record is
stable, and P/D mutations do not invalidate each other's candidate commit.
Worker metaserver `/metrics` exposes `motor_policy_*` for the shared policy
runner and `motor_session_affinity_rebalance_*` for Motor-owned admission;
rebalance cost is a standard cumulative histogram (`_bucket{role,le}` / `_sum` / `_count`, buckets
256/1024/4096/16384/65536/+Inf) recorded for admitted `migrate` targets with
their estimated cost; target/cost samples describe admission, not later
allocation success. Built-in cost uses request active tokens (or `min_cost`);
an external policy defines its own `migration_cost` unit, which must remain in
the same unit as the configured budget.

**Registration config:** Runtime fields live in `scheduler_config.kv_conductor_config`.
Deployer requires top-level `user_config.kv_conductor_config.http_server_port` to enable its service.
Endpoint/model derivation selects Prefill before Union, never Decode. Legacy
`prefill_kv_event_config` migrates only its old field list; `query_encoding` must use the new path.
YuanRong registers HBM per DP (port + rank), CPU/Disk once per `(IP, model)` (base port), and
periodic re-registration reconciles missing P/D/U DPs, YuanRong node pools, and Mooncake/Memcache
central pools (`get_registered_services(raise_on_error=True)` aborts cleanly on outage). The timer
defaults to off; `InstanceManager._apply_set_diff()` also unregisters removed instances on `SET`
snapshots, and `ConductorApiClient` guards co-located legacy Decode against hijacking Prefill's ZMQ
ports on a shared IP.
Standalone registration may attach `kv_events_port` and `kv_replay_port` to each endpoint through repeatable
`--kv-events-port` and `--kv-replay-port` values (one per Prefill group, or all Prefill groups followed by all Decode groups). This per-instance base overrides
the global NPU/replay endpoint ports independently; the corresponding endpoint patterns must remain configured.
Multi-DP groups and expanded single-HTTP endpoints retain `base + rank`.

Worker-local successful SHM CAS allocations feed `DpStatsLogger` for every scheduling policy.
`scheduler_config.dp_stats_window` is the emit interval (default 60 seconds; 0 disables).
Every inference worker emits its local request counts, tagged with `worker=<index>`:
`dp_stats instance=%s dp_rank=%s requests=%d active_tokens=%s worker=%s`.
Sum `requests` across all worker logs and windows for each DP. These are successful
allocation counts, not completed HTTP requests; PD stages/retries can allocate separately.
`active_tokens` is a current shared-memory snapshot and must not be summed across workers.
Nonzero request windows are always printed, including identical consecutive windows.
Only unchanged idle snapshots are omitted (implicit baseline `(0, 0)`); drain-to-zero
is logged once. Graceful disconnect flushes the final partial window before SHM detach;
forced process termination can still lose unflushed counts.
`record()` never logs by itself. Failed CAS attempts are not counted.
Obs/standby (`worker_index is None`) do not dump. The implementation is
`scheduler/runtime/dp_stats.py`.

### Router Strategies (dynamic, by live topology)

There is **no DeployMode → router class map**. `select_router_class()` (`router/dispatch.py`) decides the router per request from the live instance topology (roles currently online + dispatch compatibility):

``` text
P and D roles both online AND a compatible dispatch pair exists
  (both roles have instances neither circuit-broken nor recovery-paused) → UnifiedPDRouter
otherwise, degrade (fallback to hybrid enabled or
  hybrid deployment) with an unblocked U/P instance, or a supported
  vLLM D instance with decode_colocation capability     → PDHybridRouter
no routable topology at all                         → HTTP 503
```

- `UnifiedPDRouter` (strategies/unified_pd.py): routes to P/D pairs sharing a dispatch capability (e.g., common kv_connector or explicit `dispatch_profile`).
- `PDHybridRouter` (strategies/pd_hybrid.py): single instance runs prefill+decode together; also the degradation target when PD separation is unavailable (e.g., P/D instances circuit-broken or advertising no shared dispatch). Candidate priority is U → P → D. Decode is fail-closed to unblocked vLLM instances advertising the connector-derived `decode_colocation` capability; Scheduler filters by engine type and capability before applying the configured load-balancing policy, so mixed D pools stay safe without pinning all traffic to one instance. Its request remains bare (no `kv_transfer_params`/metaserver injection).
- Both subclass `BaseRouter` (strategies/base.py). Fallback is `scheduler_config.enable_pd_separation_fallback_to_hybrid` (default true). `CoordinatorConfig.from_json()` (including reload) forces fallback off when either P/D side has PP > 1 or Decode enables recompute; PP uses `ConfigResolver`, and recompute accepts flat/nested `additional_config`. Standalone configs without engine sections require manual disabling; Union sections do not trigger this guard. Native hybrid deploy is `deploy_config.hybrid_instances_num is not None`.
- `evaluate_routing_availability` (`domain/routing_availability.py`) is the single routability decision. `select_router_class`, inference `_is_available`, and management `ReadinessProbe` all use it. A compatible unblocked P/D pair is routable. Otherwise hybrid fallback or a native hybrid deploy can serve an unblocked union, prefill, or vLLM decode instance that advertises `decode_colocation`. With fallback disabled on a PD deployment, partial or incompatible topologies are not routable. `InstanceReadiness.is_run()` is not the readiness gate. The management Service sets `publishNotReadyAddresses: true` so Controller can still `POST /instances/refresh` while the Pod is NotReady.

**vLLM P/D coordination modes** (`UnifiedPDRouter`):

| Instance `dispatch_capabilities` | Mode | Order |
|---|---|---|
| homogeneous `prefill_handoff_decode` | HANDOFF | allocate P → prefill → allocate D → decode |
| homogeneous `concurrent_engine_sync` (vLLM layerwise / `dispatch_profile=trigger`) | TRIGGER | allocate D first → decode with `do_remote_prefill` + `metaserver` → D POSTs Worker `/v1/metaserver` → same Worker allocates P and forwards prefill |
| mixed handoff + trigger in one cluster | — | HTTP 503 |

Mode selection uses allocated-instance `dispatch_capabilities` **and** cluster detection from the Worker-local instance cache (`get_local_instances`). That cache already holds `dispatch_capabilities`; SHM only has workload numbers. `GET_AVAILABLE_INSTANCES` remains a force-refresh RPC and must not run on every request. Instance payloads (GET / PUB) use `_instance_to_dict` (`Instance.model_dump`), which includes `dispatch_capabilities`. There is no ALLOCATE-era `_serialize_instance_minimal` path. If caps were dropped, Worker rebuilds empty caps and falls back to adapter HANDOFF while still allocating Decode first. If the selected mode is TRIGGER but the attempt has no decode resource (handoff-style P-first / D-deferred), fail closed with HTTP 503 — do not return TRIGGER and then `RuntimeError` into retry→500.

SGLang stays on native bootstrap (`CoordinationMode.BOOTSTRAP`); that path is unchanged.

For native vLLM HANDOFF on `/v1/messages`, a Prefill response with missing or
`null` `kv_transfer_params` raises `MissingMessagesPrefillKVError` (HTTP 502).
`_process_response_error` stops the attempt and marks the request EXCEPTION, then
raises this error directly before retry sleep or the caller's hybrid fallback.
Decode is neither allocated nor dispatched. Stream failures use the pre-commit
error response because Prefill never marks the commit barrier ready. Other APIs
and other invalid ticket shapes retain the existing protocol-error policy.
This guard does not apply to TRIGGER, which dispatches Decode before Prefill.

**Trigger metaserver (per Worker, not on the infer port):**

- `RequestInfo` is process-local. Infer workers share `coordinator_api_infer_port` via `SO_REUSEPORT`, so Decode's metaserver callback cannot land on the infer socket.
- `inference_workers_config.worker_metaserver_base_port` default **12000**. Worker `i` listens on `base+i`; set to `0` to disable.
- Dedicated uvicorn app (`InferenceServer.create_metaserver_app()`) exposes only `POST /v1/metaserver` — no API key, no infer TLS (`lifespan=off`). Default API-key / rate-limit skip sets include `/v1/metaserver`. Decode engine callbacks have no API key; do not require one on this socket. Infer is the primary uvicorn; metaserver is a sidecar. Bind/init/`serve()` failure logs ERROR, clears this process's `worker_metaserver_port`, and leaves the infer port running. Trigger requests then 503 via `_ensure_trigger_metaserver`. Infer exit sets `should_exit` and cancels the sidecar.
- The metaserver listen host prefers `POD_IP` when set, otherwise `api_config.coordinator_api_host` (same fallback as the advertised callback URL). Do not bind loopback: Decode may run on another node. Infer uvicorn still listens on `coordinator_api_host`.
- The callback URL advertises `POD_IP` when available, otherwise `api_config.coordinator_api_host`; IPv6 literals are RFC 3986 bracketed. `0.0.0.0`/`::` remain valid listen hosts at startup (including default `worker_metaserver_base_port=12000`). Trigger rejects them as advertised callback addresses when `POD_IP` is absent (HTTP 503 + error log), because wildcard listen addresses are not routable Decode callback destinations.
- Callback `request_id` is trimmed (`chatcmpl-` / `cmpl-…-0`) then looked up in that Worker's `RequestManager`. Query `?attempt=` must match the bound attempt (404 unknown request, 409 stale attempt).
- Each trigger attempt serializes callbacks with `AttemptContext.trigger_lock`. The active callback is registered as the attempt's Prefill task so disconnect/Decode failure during TTFT cancels it; a retry after Prefill completion returns idempotent success without allocating P again.
- If SHM CAS allocation succeeds but Worker-local attempt workload registration fails (including `CancelledError`), the allocation is rolled back with `cas_sub_floor0` using the same demand delta. `add_req_workload` / `add_req_attempt_workload` store `(instance_id, endpoint_id)` so teardown can reclaim.
- Request teardown (`BaseRouter._manage_request_context`) drains in-flight releases, then `RequestManager.pop_residual_workloads` and `cas_sub_floor0` any leftover ledger commits. `del_req_info` must not be the only owner of residual records (that path only logs a leak).
- Runtime field `CoordinatorConfig.worker_metaserver_port` is per-process (`base+worker_index`) and is in the hot-reload skip-set.

**Request lifecycle:**

1. `prepare_resource(plan)` — scheduling policy scores locally → Worker `cas_add` on schema-7 SHM (stale expected → reload + same Python scorer, not blind retry)
2. `forward_request(plan)` — HTTP POST to engine's infer endpoint (streaming or non-streaming)
3. `release_all(plan)` — Worker `cas_sub_floor0` on the same SHM slot (no UPDATE ZMQ)
4. Teardown — drain pending releases, reclaim residual SHM tokens, then `del_req_info`

**T_sched→P logs** (full INFO, never `_should_log_scheduling_sample`):

- Start: `Scheduling metric stage=request_arrive req_id=… unix_ts=…` in `__create_request_info` immediately after `RequestInfo` construction. `unix_ts` is `ReqState.ARRIVE` (`time.time()`).
- End: `Scheduling metric stage=dispatch_to_p … elapsed_ms=…` in `BaseRouter.forward_request` / `forward_stream_request`, immediately before the first httpx POST to a **P or U** instance. Decode/Encode and later retries of the same request are skipped. `elapsed_ms` is \(T_{\mathrm{sched}\rightarrow P}\). Use `time.time()` (not `perf_counter`) so the line pairs with `kubectl logs --timestamps`.

P99 acceptance greps `stage=dispatch_to_p` and takes `elapsed_ms` on successful-to-P requests; do not use `stage=select_and_allocate`.

### Native Anthropic Count Tokens

`POST /v1/messages/count_tokens` calls the worker-local `api_server/count_tokens.py` proxy directly.
It uses the registered vLLM model's P pool, or U if no matching P pool exists, and rotates over normal
non-headless endpoints of active instances that are neither circuit-broken nor paused for recovery.
It performs no inference allocation, Render, or handoff. Missing instance or circuit-breaker views return 503.
Token or image obfuscation rejects plaintext counting. The per-worker concurrency and request deadline
come from `count_tokens_config`. Deadline cancellation lets HTTPcore finish shielded connection cleanup.
The proxy requires identity encoding and caps successful responses at 64 KiB. The request uses the shared W3C
trace propagator.
Route regressions use `tests/coordinator/api_server/test_count_tokens.py`.

### Native Responses Create Route

`POST /v1/responses` forwards the native Responses request body and path to the
engine. Its array input is a Responses input-item union, not a Chat Completions
message array. The HTTP boundary validates message-shaped items, including the
`developer` role, but defers schema validation for other explicitly typed items
to the native engine. For scheduling tokenization, `responses_input.py` maps
`developer` to `system` without changing the request body sent to the engine.
Non-message and other unsupported scheduling shapes fall back instead of
claiming an incorrect KV prefix match.

For native vLLM PD handoff, `VllmProtocolAdapter.build_prefill_request` sets
`max_output_tokens=1`, `min_tokens=1`, `stream=false`, and `background=false` on the
Responses Prefill leg, matching the Chat/Completion Prefill request contract.
Decode retains the client's output budget, minimum-token field, and lifecycle
fields; Prefill overrides never mutate the original request. Motor constructs and
forwards these parameters; the target engine must support Responses `min_tokens`
and apply it to sampling.

### Hot-Reload

Hot-reload is driven by a process-local `ConfigWatcher` in the **Inference Worker, Scheduler, Mgmt, and Obs processes** (not the daemon's loop). Each watcher calls `CoordinatorConfig.reload()` against that process's config object; the Worker skip-set includes the runtime-only `worker_index`. If no valid config path exists, hot-reload is disabled. Reloading the config object does not rebuild lifespan-scoped objects: in particular, `SampleController`, its interval, checker, reporter, and enabled/disabled wiring are assembled during Worker startup, so changes under `precision_detection_config` require a Worker restart for reliable effect.

## Key Files

| File | Lines | Role |
|------|-------|------|
| `motor/coordinator/main.py` | | Entry point: loads config, creates CoordinatorDaemon |
| `motor/coordinator/daemon/coordinator_daemon.py` | | Process orchestration, start/stop order, HA role management |
| `motor/coordinator/daemon/subprocess_supervisor.py` | | Health-check loop: monitors child PIDs, auto-restarts dead processes |
| `motor/coordinator/daemon/role_shm_holder.py` | | Creates/owns role shared memory + heartbeat thread for HA |
| `motor/coordinator/process/base.py` | | `BaseProcessManager` ABC: start/stop/health check/termination |
| `motor/coordinator/process/mgmt_manager.py` | | `MgmtProcessManager` + `run_mgmt_server_proc` |
| `motor/coordinator/process/obs_manager.py` | | `ObsProcessManager` + `run_obs_server_proc` |
| `motor/coordinator/process/inference_manager.py` | | `InferenceProcessManager` + shared socket + `run_inference_worker_proc` |
| `motor/coordinator/process/constants.py` | | Process keys, start/stop order |
| `motor/coordinator/scheduler/scheduler.py` | | `Scheduler`: Mgmt precision sampling/alarm state (not SchedulingFacade) |
| `motor/coordinator/scheduler/policy/factory.py` | | `SchedulingPolicyFactory` registry |
| `motor/coordinator/scheduler/runtime/scheduler_server.py` | | `AsyncSchedulerServer`: Mgmt control plane (ROUTER+PUB, CB, precision, SHM owner) |
| `motor/coordinator/scheduler/runtime/scheduler_client.py` | | `AsyncSchedulerClient`: control-plane DEALER + instance cache + SHM CAS |
| `motor/coordinator/scheduler/affinity/` | | Motor-owned pin resolution/placement runtime plus compatibility DTO aliases; built-in semantics live here, not in a separate plugin socket |
| `motor/coordinator/scheduler/policy/{api,plugin_runner,plugin_worker}.py` | | API v2/v3 policy contracts, isolated plugin process, validation, timeout/cooldown, and shared metrics |
| `motor/coordinator/scheduler/runtime/session_affinity.py` / `session_affinity_shared.py` | | In-process/shared pin tables, MSAFF8 per-role revisions, O(1) pin counters and retention metadata |
| `motor/coordinator/scheduler/runtime/pin_rebalance.py` | | Built-in migration scoring, env guard, role/cooldown/budget admission, migration metrics |
| `motor/coordinator/scheduler/runtime/pin_rebalance_state.py` | | Flock-protected `/dev/shm` sidecar ledger (`MSRBL2`, layout v2) |
| `motor/coordinator/scheduler/runtime/dp_stats.py` | | Per-worker timer: per-DP request counts + shared SHM `active_tokens`; preserve nonzero windows, skip unchanged idle snapshots, flush on disconnect |
| `motor/coordinator/scheduler/runtime/zmq_protocol.py` | | Request/response types, msgpack framing, topic constants |
| `motor/coordinator/scheduler/allocate_arbitration.py` | | Shared LB/KVA/RR reselect (R4; no ZMQ) |
| `motor/coordinator/scheduler/runtime/workload_shm/` | | schema-7 layout + Reader/Owner + `native.py` ctypes |
| `motor/coordinator/workload_shm_rs/` | | Rust cdylib: POSIX SHM create/attach, seqlock snapshot, per-slot CAS |
| `motor/coordinator/domain/instance_manager.py` | | Central instance pool (available/unavailable/paused); `snapshot_instances()` for mgmt list |
| `motor/coordinator/domain/request_manager.py` | | Request ID generation, per-request workload records + residual reclaim owners |
| `motor/coordinator/domain/routing_availability.py` | | `evaluate_routing_availability`: one routability decision for routing, `/readiness`, and inference `_is_available` |
| `motor/coordinator/router/dispatch.py` | | `select_router_class` applies that decision, then logs and metrics; also `handle_request` + `handle_metaserver_request` |
| `motor/coordinator/router/strategies/` | | `BaseRouter` + `PDHybridRouter` + `UnifiedPDRouter` implementations |
| `motor/coordinator/router/dispatch_session.py` | | Dispatch attempt session/state tracking |
| `motor/coordinator/router/rescheduler/` | | `Rescheduler` (retry plans for failed requests) |
| `motor/coordinator/api_client/` | | `ConductorApiClient` / `ControllerApiClient` / `NativeEngineApiClient` (HTTP clients to kv-conductor, controller, engine) |
| `motor/coordinator/api_server/management_server.py` | | Mgmt: `/liveness`, `/readiness`, `GET /instances`（`status`/`pool`/`healthy` + 熔断快照）, `/instances/refresh`, `/precision/alarm_cleared` |
| `motor/coordinator/api_server/observability_server.py` | | Obs: `/metrics`, `/health`, `/profiling/start`、`/profiling/stop` (`/instance/metrics` deprecated → `GET /metrics?type=instance`) |
| `motor/coordinator/profiling/` | | Unified profiling: `models.py` (selector/result wire models), `targets.py` (service/role/instance/DP → engine endpoint resolution + dimensioned `profile_prefix`), `service.py` (bounded parallel calls to engine `/start_profile`/`/stop_profile`) |
| `motor/coordinator/api_server/inference_server.py` | | Infer: `/v1/completions`, `/v1/chat/completions`, `/v1/responses`, `/v1/models`, `/v1/messages` + `/v1/messages/count_tokens` (Anthropic); dedicated metaserver app `POST /v1/metaserver` |
| `motor/coordinator/domain/responses_input.py` | | Text-only scheduling view for native Responses input; maps `developer` to `system` without rewriting the engine request |
| `motor/coordinator/scheduler/runtime/scheduler_connection_manager.py` | | Shared ZMQ DEALER to Mgmt control plane (used by Obs/Infer) |
| `motor/coordinator/domain/circuit_breaker.py` | | Per-instance circuit breaker state (closed/open) |
| `motor/coordinator/domain/scheduling_pin.py` | | Pinned-instance resolution, endpoint selection for an instance |
| `motor/coordinator/domain/workload_calculator.py` | | Workload demand calculation per role |
| `motor/coordinator/domain/scheduling_constraint.py` | | Scheduling constraints (incl. precision-probe targeting) |
| `motor/coordinator/fault_tolerance/` | | Precision sampling / alarm / probe (see Fault Tolerance section) |
| `motor/coordinator/middleware/` | | `SimpleRateLimitMiddleware` (token bucket) etc. |
| `motor/coordinator/tracer/` | | `TracerManager` (OpenTelemetry-style tracing of requests) |
| `motor/config/coordinator.py` | | `CoordinatorConfig` dataclass with all coordinator ports |

## Event Flow: Controller → Mgmt → Workers

``` text
Controller detects instance change
  → POST /instances/refresh (InsEventMsg: ADD/DEL/SET + instance list)
    → Mgmt refresh lock: duplicate IDs / role mapping / identity conflicts
      fail closed (400 / 409) before any pool mutation
      → apply_refresh: InstanceManager + schema-7 SHM membership snapshot
        (stable slots; do not store over in-flight tokens)
      → PUB socket: INSTANCE_CHANGE_TOPIC (+ delta frame for ADD/DEL)
        → Workers: patch/invalidate caches; CAS uses the new generation/slots

Controller clears a handled precision alarm
  → POST /precision/alarm_cleared
    → Mgmt in-process dismiss_precision_alarm_state (no extra ZMQ hop)
```

`InstanceManager` treats instance IDs as globally unique across all roles and the available, unavailable, and paused
pools. ADD is idempotent only when ID, role, job name, and endpoint structure match; otherwise it is a conflict. SET
rejects duplicate request IDs before building its ID-keyed diff while preserving same-ID structural updates. The
endpoint structure includes `kv_events_port` and `kv_replay_port`, so changing either port refreshes the same
logical instance and re-registers its KV event subscriber; both ports remain excluded from standalone instance-ID derivation and DEL
identity. An
endpoint-based DEL validates the role plus the order-independent physical endpoint multiset (`ip`, business/bootstrap
ports, and `headless`) while ignoring order-derived endpoint IDs and endpoint map keys. An explicit ID-only DEL remains
available for administrative removal.

Endpoint-only SET preserves live instance and survivor endpoint objects. After replacing `endpoints`,
invalidate the Instance endpoint cache before KV re-registration and clear the manager's endpoint-ID cache.

ADD, SET and RESUME resolve every submitted `role` to a `PDRole` in `_validate_refresh_instances`, i.e. **before** the
list is applied. Role resolution otherwise happens while inserting into the role pool (`_add_instance_to_available_pool`
→ `_role_to_pdrole`), so a single unmappable role would leave the earlier entries of the same request registered while
the caller only received a bare 400 — the client cannot tell whether it is registered or not. RESUME belongs to the same
class because it re-inserts the instance into a role pool. A request is therefore all-or-nothing with respect to role
validity, matching the External Deployer protocol, which resolves roles earlier still
(`ExternalInsEventMsg.to_internal()`). The rejection names the offending `instance.id` and the rejected value, so a
batch caller can fix the right entry. Role validity is not checked for DEL or PAUSE, which write no role pool (the role
only participates in the DEL identity comparison). `_resume_instances` also restores the entry to the paused pool when
the re-insert fails, so a failed RESUME never leaves an instance in none of the pools.

Recovery pause always blocks new scheduling. `cancel_inflight=False` preserves existing
HTTP attempts during collection and non-abort retry; the default True keeps destructive
recovery cancellation. Policy-only ADD/SET changes propagate without resetting workload.
Scheduler cancels only paused instances whose policy allows cancellation, without closing
the reusable client. Resume preserves retained requests; endpoint removal still closes clients.
PUB and SHM membership refresh both apply this policy. Existing Controller timeouts drive fallback.

The foreground standalone entry point `python3 -m motor.coord` accepts one instance per repeated
`--prefill` / `--decode` flag, formatted as `IPv4:PORT[,PORT...][;IPv4:PORT...]`. The launcher
hands its bound management listener to Mgmt and runs a bounded registration worker. It probes all
engines, submits a single SET via the existing register module, and checks membership and readiness
before announcing success. Without configured AIGW metadata, its inference API advertises the
model shared by the registered engines.

Standalone vLLM registrations can declare an engine dispatch mode with `--dispatch-capability` on
`set` or `add`, including automatic registration by `coordinator-only.sh`. The CLI writes a one-element
`dispatch_capabilities` list on each P/D instance. Initial registration without the option uses the default payload. A repeat
`set` without the option preserves capabilities reported for the matching vLLM instance by
`GET /instances`. A duplicate `add` preserves the registered mode.

Standalone `motor.coordinator.register` IDs occupy signed-int32 range `0x40000000..0x7fffffff` and hash the role plus
the sorted complete endpoint group. The same normalization also determines job names and endpoint IDs, so CLI input
order does not change registration identity. This namespace separates them from ordinary low sequential Controller
IDs but does not make CRC32 collision-free. The CLI checks `GET /instances`, and the management server remains the
authoritative collision boundary. Endpoint-based deletion resolves the registered ID from `GET /instances` by role
plus an order-independent network endpoint signature instead of deleting a recomputed ID. ID-only deletion also
looks up the registered instance first and submits its actual role, job name, model name, and engine type.
Duplicate IDs in one request return 400; identity conflicts return 409. Membership write is in-process
(`apply_refresh`); there is no separate Scheduler ACK.

Standalone External Deployer events are selected by `_is_standalone_instance_refresh()` in Mgmt: top-level
`model_name` / `dispatch_capabilities` / `engine_type`, or `instances[].endpoints` as an address array without
`job_name`. Each External endpoint carries an explicit `id` (DP rank, unique in the instance) plus `address`. Controller InsEventMsg uses per-instance `job_name` and dict-shaped endpoints. When all standalone
top-level fields are omitted, the endpoint-array instance shape is the discriminator. Mixed shapes in one request
are rejected. With `model_name` absent, Mgmt queries `/v1/models` through `NativeEngineApiClient` in instance/endpoint
order until it finds exactly one model ID. That call uses the blocking `requests` client (`timeout=2` per endpoint) and
is offloaded with `asyncio.to_thread` so `/liveness`, `/readiness`, and `GET /instances` stay responsive while engines
are still starting. An empty or multi-model response requires an explicit `model_name`. The configured AIGW model, when
present, remains the final case-insensitive consistency check. External `dispatch_capabilities` accepts only
`prefill_handoff_decode` (default) and `concurrent_engine_sync`; `decode_colocation` is connector-derived Decode-only
and is rejected at parse time so it cannot be stamped onto every P/D instance.

`ControllerApiClient.report_alarms` skips Controller loading when `has_motor_controller_config()` is false: missing
`USER_CONFIG_PATH`, missing file, empty/invalid JSON, or a dict without `motor_controller_config`. Do not treat a
missing config as Controller-present; that would POST defaults to `127.0.0.1:1026` (same as Coordinator mgmt).

`motor.coordinator.domain` keeps its package-level compatibility exports (for example `InstanceReadiness` and
`RequestManager`) behind module `__getattr__` lazy loading. Domain submodules are imported directly by Coordinator models,
so `domain/__init__.py` must not eagerly import modules that depend on `models.request`; doing so creates a
`models.request → domain package → request_manager/scheduling → models.request` cycle in a fresh process.

### Management API Authentication

`mgmt_api_key_config.enable_api_key` enables a dedicated shared-secret boundary for privileged management APIs.
The secret is read from `api_key_file` and supplied in `X-Motor-Management-Key`. It protects `GET /instances`,
`POST /instances/refresh`, and `POST /precision/alarm_cleared`; `/startup`, `/liveness`, and `/readiness` remain
unauthenticated so Kubernetes probes continue to work. Controller and standalone `motor.coordinator.register` clients
load the same secret from a mounted/local file. This authentication is independent from inference `api_key_config`
and from `mgmt_tls_config`; use TLS as well when management traffic crosses an untrusted network.

`GET /instances` provides instance status to external tools. It is served on the Obs port
(`coordinator_obs_port`, default `1027`; Kubernetes NodePort `31017`) and obtains its authoritative snapshot from Mgmt
through `GET_INSTANCE_STATUS`. The original Mgmt-port route (`coordinator_api_mgmt_port`, default `1026`) remains for
internal compatibility; the Obs route applies the same management API-key check. Each item keeps Controller-pushed `status`,
adds Coordinator pool membership (`available` / `unavailable` / `paused`; `unknown` when membership is missing), overlays the circuit-breaker snapshot
(`state` / `trip_count` / `failure_count` / `current_timeout`), and derives `healthy` (`true` only when
`pool=available`, `status=active`, the breaker is `closed`, and `recovery_paused` is false).

## Unified Profiling Trigger

Profiling is **coordinator-triggered**, not per-node: vLLM-Ascend engines launched with
`engine_config.profiler-config` expose `/start_profile` / `/stop_profile`; the Obs process
resolves user-selected targets from its scheduler-client instance view and fans the calls out.

**API** (Obs port, `coordinator_obs_port`, default 1027 / NodePort 31017; gated by
`profiling_config.enable`, master role, and the management API key when enabled):

- `POST /profiling/start` — selector `service` (instance `model_name`), `roles`
  (`prefill|decode|union|encode`, aliases `both` and `hybrid` match `union`), `instances` (instance ids), `dps`
  (rank list for all selected instances, or `{instance_id: [ranks]}` = exactly those pairs),
  plus optional `profiler_options` forwarded to the engine.
- `POST /profiling/stop` accepts the same selector and stops the profiler currently
  active on each matching live target. Both endpoints resolve the topology per request
  and return the results of that request. Coordinator does not retain profiling state.

**Dimension contract** — targets/results reuse the metrics dimensions:
`service` = instance `model_name`, `instance_id` = `Instance.id`, `role` = instance role,
`dp_rank` = `Endpoint.id`, `pod_ip` = endpoint pod IP. Each started target gets
`profile_prefix = motor_profile_svc-<service>_ins-<id>_role-<role>_dp-<rank>` (non
`[0-9A-Za-z_.-]` service chars → `_`) so engine-side trace files can be mapped back to
dimensions. Engines that ignore dynamic prefixes are mapped via the returned target metadata.

**Rules**:

- Coordinator serializes start and stop requests. Within one request, up to eight
  workers call engines in parallel. The response preserves target selection order.
  If the request task is cancelled, in-flight calls drain before the lock is released
  and the remaining targets are skipped.
- An engine call failure is reported as `failed` with its error message in `detail`;
  the remaining calls still run. A start timeout may have taken effect on the engine,
  so the operator can issue a stop using the same selector.
- Selectors resolving multiple targets to the same engine address return 400. Raw
  instance and DP selectors are capped at 4096 entries, including aggregate rank
  count across a DP mapping. Unknown ID errors show a bounded sample.
- Target resolution failures return 400; unavailable topology returns 503.
  Engine requests use inference TLS and a per-target `request_timeout_seconds`.

## Fault Tolerance: Circuit Breaker & Precision Detection

**Circuit breaker** (`domain/circuit_breaker.py`): per-instance state machine tracking consecutive failures. Each instance is `"closed"` (normal, schedulable) or `"open"` (tripped, blocked from scheduling). Workers report instance outcomes via `CIRCUIT_BREAKER_REPORT`; Mgmt's `CircuitBreakerManager` (inside `AsyncSchedulerServer`) is constructed from `circuit_config` (default: trip after 3 consecutive failures, 30s CLOSED probe period and 30s cooldown after each failed OPEN probe; `enable=false` disarms counting). Config is snapshotted at Coordinator startup. The dispatcher alone updates the breaker and publishes changes. The prober owns timers and HTTP probes. Business-triggered trips can recover early on success until a recovery probe fails. PAUSE and recovery_paused stop probes and freeze breaker state and counters. On resume, OPEN probes immediately and CLOSED keeps its regular cycle. SGLang uses `/health`. For vLLM only a 404/405 from `/health_generate` switches that endpoint to `/health` for both active and recovery probes. Target changes invalidate this choice. State changes are mirrored onto SHM `flags.BLOCKED` first; `CIRCUIT_BREAKER_TOPIC` PUB is sent only after that write succeeds (heartbeat retries both). Allocate CAS is the final gate for workers that miss the PUB. `select_router_class()` consults the Worker-local breaker cache: a P/D pair is only "compatible" if both roles have non-blocked instances, and 503 is returned when all instances are circuit-broken. Controller **DEL** and **SET** clear CB state only for instance IDs **removed from the Controller snapshot** (SHM unblock + PUB `closed`, same helper as DEL). Same-id SET refresh (structural update, unavailable/paused → available) and no-op SET do not mutate breaker state; **ADD** clears the old ID on same-job replacement. Pauses, including recovery_paused, suspend probes without closing the circuit.

**Precision detection** (`fault_tolerance/precision/` + `fault_tolerance/probe/`): after selecting D, a Worker uses `CONFIRM_SAMPLE` as a compatibility wire value to atomically claim one sampling request per D per interval. Only the winner injects sampling fields. The completed user response is projected back to the client's requested logprobs width, while the full sample is queued for background checking. Final streak/alarm attribution remains per `(P,D)` group. The other precision request types are `RECORD_PRECISION_RESULT` (global consecutive failures + probing state), `FINISH_PRECISION_ACTION` (clear probing after probe/alarm), and `DISMISS_PRECISION_ALARM_STATE` (external recovery cleared the alarm). Alarm publishing lives in `fault_tolerance/alarm/` (`precision_alarm.py`); probes (`chat_probe.py`, `router_probe.py`) route identically to user traffic through `select_router_class()`. Sampling still forces `return_tokens_as_token_ids=true`; representation compatibility for clients that explicitly request logprobs is a known deferred decision.

## Development Rules

- **New scheduling policies**: subclass `BaseSchedulingPolicy`, implement `select_instance()`, register in `factory.py`.
- **New router strategies**: subclass `BaseRouter`, implement `prepare_resource`/`forward_request`/`release_all`, place in `router/strategies/`, and wire the class into `select_router_class()` in `dispatch.py` (there is no static router map).
- **New ZMQ request types**: add to `SchedulerRequestType` enum in `zmq_protocol.py`; add handler method in `scheduler_server.py`; add client method in `scheduler_client.py`.
- **New process types**: subclass `BaseProcessManager`, implement `start()`/`stop()`/`health_check()`; add key to `PROCESS_KEY_*` constants; add to start/stop order in `process/constants.py`.
- **Observability endpoints**: `/metrics`, the external `GET /instances`, and the profiling
  API (`/profiling/start`、`/profiling/stop`) are served by ObsServer (port `coordinator_obs_port`,
  default 1027). The latter uses `GET_INSTANCE_STATUS` to read Mgmt-owned state. Controller
  and ccae_reporter connect to the obs port. Profiling target resolution reads the scheduler
  client's available-instance cache instead, so its results carry the same
  `service`/`instance_id`/`role`/`dp_rank` labels as metrics.
- **HA**: StandbyManager is shm-agnostic — role byte is written by Daemon's `on_role_changed` callback, not by StandbyManager itself.

## Testing

```bash
bash tests/run_tests.sh tests/coordinator/
```

Targeted session-affinity/rebalance regression:

```bash
bash tests/run_tests.sh --serial \
  tests/coordinator/scheduler/affinity/ \
  tests/coordinator/scheduler/runtime/test_pin_rebalance.py \
  tests/coordinator/scheduler/runtime/test_session_affinity.py \
  tests/coordinator/scheduler/runtime/test_session_affinity_shared.py \
  tests/coordinator/scheduler/test_policy_plugin.py \
  tests/coordinator/scheduler/test_policy_plugin_v3.py \
  tests/coordinator/scheduler/test_scheduler_client.py
```

For metrics-specific development, read `references/metrics.md`.

Dynamic-bucket Worker integration is implemented in `motor/coordinator/scheduler/runtime/builtin_endpoint_policy.py`: ranking, same-bucket allocation candidates, and role-specific workload calculation are delegated by `AsyncSchedulerClient`. `MultiBucketSelector` (`policy/dynamic_bucket.py`) owns the bucket layout: boundaries define the buckets and a single boundary yields the classic short/long split. It exposes `bucket_count`, `resolve_bucket_counts`, `update_loads_from_candidates`, and `select_bucket`, so the Worker path is layout-agnostic. Encode retains its existing workload calculation.
