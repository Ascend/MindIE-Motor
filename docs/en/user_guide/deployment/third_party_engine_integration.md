# Third-Party Engine Integration (Controller RAS Management)

This document is intended for customers who **start the inference engine themselves**: the creation, assembly, and start/stop of the engine are the customer orchestrator's responsibility, and the Motor Controller does not participate in starting the engine but only provides RAS (Reliability / Availability / Serviceability) capabilities. Each inference node runs a node-level monitoring process (hereinafter referred to as **agent**, for example patio), through which the agent sends adoption registration and heartbeats to the Controller.

> Applicable versions: versions where the Controller provides `POST /controller/adopt_instance`.
> The routing topology of the Coordinator can be synchronized automatically by the Controller's `EventPusher`, or by the user through.
> The External Deployer protocol (`/instances/refresh`) is maintained separately; the instance ID / endpoint ID of the two must be consistent.

## Capability Boundary

| Item | Responsible Party |
|------|----------|
| Engine startup, model loading, and process guarding | Customer orchestrator / customer's own mechanism |
| Instance topology (DP rank, PCP grouping, node assignment) | Customer orchestrator |
| Adoption registration, heartbeats, and status reporting | Per-node agent |
| Instance state machine, heartbeat timeout, fault isolation, Coordinator events | Controller |
| Hardware/software fault attribution, alarms, and recovery policies | Controller (executed according to the capabilities declared by the agent) |
| `stop` / `engine_restart` / engine FT commands | The Controller issues them only after the agent explicitly declares the capability |

**The Controller never issues StartCmd to managed instances.** The management semantics is "the Controller obtains the right of RAS observation and isolation", which is not equal to obtaining ownership of the engine lifecycle. Lifecycle actions must be explicitly authorized through `agent_capabilities`.

## Integration Process

```mermaid
sequenceDiagram
    participant O as Customer orchestrator
    participant A as patio-A (node 1)
    participant B as patio-B (node 2)
    participant C as Controller
    participant R as Coordinator

    O->>A: Start engine
    O->>B: Start engine
    A->>C: POST /controller/adopt_instance
    C-->>A: 200 {instance_id, endpoints[].id, state=assembling}
    B->>C: POST /controller/adopt_instance
    C-->>B: 200 {instance_id, endpoints[].id, state=assembling}
    C->>C: Assembly complete, enter InstanceManager
    C->>R: EventPusher pushes ADD/SET
    A->>C: POST /controller/heartbeat (3s)
    B->>C: POST /controller/heartbeat (3s)
    C->>C: First all-NORMAL heartbeat → ACTIVE
    C->>R: EventPusher pushes READY
```

1. The customer orchestrator creates the instance and determines the global `job_name`, `instance_id`, DP rank, and each node's endpoint.
2. The agent on each node calls `POST /controller/adopt_instance` to register the node.
3. The Controller aggregates multiple nodes by `job_name`; after all are ready, it hands the instance to `InstanceManager` and notifies the Coordinator through `EventPusher`.
4. After the agent receives `state=assembled/active`, it sends `POST /controller/heartbeat` every 3 seconds.
5. The first heartbeat with all endpoints `normal` moves the instance from `INITIAL` to `ACTIVE`.

## Adoption Registration Interface

### Request

```http
POST /controller/adopt_instance
Content-Type: application/json
```

Minimal request (single node, two endpoints):

```json
{
  "job_name": "pd-decode-0",
  "model_name": "qwen3-8b",
  "role": "decode",
  "parallel_config": {"dp_size": 2, "tp_size": 1},
  "pod_ip": "10.0.0.21",
  "agent_port": "1027",
  "agent_type": "external",
  "agent_capabilities": ["status"],
  "endpoints": [
    {"business_port": "8000"},
    {"business_port": "8001"}
  ]
}
```

```bash
curl -X POST http://<controller-host>:1026/controller/adopt_instance \
     -H 'Content-Type: application/json' \
     -d @adopt.json
```

Field description:

| Field | Type | Required | Description |
|------|------|------|------|
| `job_name` | string | Yes | Logical instance name, the aggregation key for multi-node assembly; all nodes of the same instance must be consistent |
| `instance_id` | int | No | Global instance ID; when omitted, the Controller assigns it and returns it in the response |
| `model_name` | string | Yes | External model name |
| `engine_type` | string | No | `vllm` (default) or `sglang`; only `vllm` is supported when `agent_type=external` |
| `role` | string | Yes | `prefill` / `decode` / `union` / `encode` |
| `parallel_config` | object | Yes | Only `dp_size` is minimally required (must be ≥1); `world_size` / `local_world_size` are derived from `pcp*tp*pp` |
| `nnodes` | int | No | Number of nodes of a cross-node PCP, default 1; keep 1 for DP multi-Pod |
| `enable_multi_endpoints` | bool | No | Multi-endpoint mode, default `true`; it is recommended to keep `true` for third-party instances |
| `pod_ip` | string | Yes | IP of the Pod/node where the agent resides; the `ip` in heartbeats must be consistent with it |
| `agent_port` | string | Yes | Agent management port (compatible with the old field name `nm_port`) |
| `agent_type` | string | No | The adoption interface only accepts `external`; `node_manager` is reserved for the `register/reregister` path of the native NodeManager |
| `agent_capabilities` | string[] | No | Callbacks the Controller can invoke: `status` / `stop` / `engine_restart` / `engine_ft`; only `status` when omitted |
| `node_rank` | int | No | When `nnodes>1`, the rank within the PCP group, which must satisfy `0 <= node_rank < nnodes` (0 is primary, non-0 is headless); when `nnodes=1`, it is the Pod sequence number |
| `device_num` | int | No | Number of NPUs visible in the container on this node, used to construct device ownership. Required and must be >0 when `enable_multi_endpoints=false` |
| `endpoints` | array | Yes | Engine endpoints managed by this node, minimally requiring only `business_port`; `ip` defaults to `pod_ip`. In multi-endpoint mode with `nnodes=1`, the number of endpoints in this request cannot exceed `dp_size` |
| `dispatch_capabilities` | string[] | No | Coordinator scheduling plan; generally no configuration is needed, and an empty list is handled by the handoff default |
| `ft_capability` | object | No | Engine FT capability; not declaring it is equivalent to all `false`, i.e., only basic RAS |

> The adoption interface only accepts `agent_type=external` and does not provide the default capability set of `node_manager`.
> Third-party agents that need stop / restart / FT must explicitly declare them in `agent_capabilities`.
> When declaring `engine_ft`, you must also provide `ft_capability.enabled=true` and explicitly specify `id` for each endpoint (FT/DP scale-down requires the endpoint id to be consistent with the engine's real DP rank).

`dispatch_capabilities` values:

| Value | Meaning |
|----|------|
| `prefill_handoff_decode` | P→D KV handoff (default; an empty list falls back to this) |
| `concurrent_engine_sync` | trigger / layerwise synchronization |
| `decode_colocation` | Decode can execute bare requests locally |

`ft_capability` fields (when enabling `engine_ft`, they must be explicitly configured with `enabled=true`):

| Field | Description | DP Scale-Down Gate |
|------|------|--------------------|
| `enabled` | Whether engine FT is enabled | Must be true |
| `scale_down_supported` | The engine supports scale_down apply | Must be true |
| `external_lb` | vLLM external LB mode | Must be true |

> The mainline has converged `FtCapabilitySnapshot` to the three items above; old fields such as `auto_recovery` / EPLB / redundant experts
> are no longer accepted and no longer need to be reported.

### Endpoint Fields

| Field | Type | Required | Description |
|------|------|------|------|
| `id` | int | No | Global endpoint number; when omitted, the Controller assigns it and returns it in the response |
| `ip` | string | No | Engine business IP; when omitted, the `pod_ip` in the request is used. Only special scenarios such as hostNetwork/proxy/multiple NICs need to override it |
| `business_port` | string | Yes | Engine HTTP business port |
| `bootstrap_port` | int | No | SGLang PD bootstrap port |
| `kv_events_port` | int | No | KV events port |
| `kv_replay_port` | int | No | KV replay port |
| `device_infos` | array | No | Generally no need to fill in; override only when the visible NPU numbers in the container are non-contiguous. `device_id` can be a string or integer; `rank_id` is optional and is recomputed by the Controller |
| `headless` | bool | No | Compatibility field; the Controller only derives it from `nnodes/node_rank`, and it is always `false` when `nnodes=1` or in single-endpoint mode |

#### Endpoint ID Assignment

- `id` provided in the request: the Controller adopts it directly and validates uniqueness within the same instance.
- `id` omitted: the Controller assigns it in order of free numbers within `job_name` (starting from 0), returns it in `endpoints[].id` in the response, and the agent must use it to send heartbeats.
- When `engine_ft` is enabled or `enable_multi_endpoints=false`, **the `id` must be provided explicitly**:
  - FT/DP scale-down requires the endpoint id to be consistent with the engine's real DP rank.
  - single-endpoint mode only treats `id=0` as the entry point, so the request must contain **exactly one** endpoint with `id=0`; other ids are rejected by the Controller.

#### Automatic Construction of device_infos

The Controller constructs the runtime `device_infos` according to the following rules; clients usually do not need to fill it in:

```text
E = number of endpoints on this node
D = device_num // E            # must be divisible; when device_num is omitted, D = local_world_size

For the k-th endpoint (in request order), final id = endpoint.id:
  device_id = k * D + j        # local sequence number inside the container
  rank_id   = endpoint.id * D + j
  j = 0..D-1
```

The premise for constructing `device_id` is that the visible NPU numbers in the container are continuous (0..N-1, device-plugin remap). In pass-through physical number scenarios (for example, `0,1,12,13`) or single-container `device_offset` scenarios, hardware faults may be attributed to the wrong instance; in this case, explicitly provide `device_id` in `endpoints[].device_infos` (string or integer are both acceptable); even if `rank_id` is provided in the request, the Controller ignores it and recomputes it using the formula above.

### Response

```json
{
  "result": 0,
  "job_name": "pd-decode-0",
  "instance_id": 7,
  "state": "assembling",
  "already_managed": false,
  "expected_nodes": null,
  "registered_nodes": 1,
  "expected_endpoints": 2,
  "registered_endpoints": 2,
  "endpoints": [
    {"id": 0, "ip": "10.0.0.21", "business_port": "8000"},
    {"id": 1, "ip": "10.0.0.21", "business_port": "8001"}
  ],
  "heartbeat_interval_seconds": 3,
  "heartbeat_timeout_seconds": 10
}
```

| Field | Description |
|------|------|
| `state` | `assembling` (waiting for other nodes) / `assembled` (entered instance management, heartbeats can start) / `active` / `inactive` / `paused` |
| `already_managed` | `true` indicates an idempotent hit, meaning the instance was already managed before |
| `endpoints[].id` | Final endpoint number; the agent must use this value in heartbeats |
| `expected_endpoints` | Expected number of endpoints when `nnodes=1`; 0 for cross-node PCP |
| `expected_nodes` | Has a value only when `nnodes>1` (`dp_size * nnodes`) |

Recommended agent startup handshake:

1. Send adopt and read `state`.
2. `assembling`: resend adopt every 2–5 seconds (idempotent) until `state=assembled|active`.
3. `assembled|active`: start the 3-second periodic heartbeat.
4. Heartbeat returns 503: the Controller has restarted or the instance does not exist; return to step 1.
5. adopt returns 409: stop retrying and report to the orchestrator (ID/topology conflict, requiring manual correction).

### Error Codes

| HTTP | Scenario | Agent Action |
|------|------|------------|
| 400 | Illegal field, `dp_size<1`, endpoint count exceeding `dp_size`, `node_rank>=nnodes`, single-endpoint mode not `id=0`, missing or indivisible `device_num`, `engine_ft` without endpoint id, etc. | Correct the request and retry |
| 409 | `instance_id` / `job_name` / `pod_ip` / endpoint id conflict, or the topology (including `nnodes`, headless, ports, `device_infos`) is inconsistent with the first adoption | Stop retrying and report to the orchestrator |
| 500 | Controller internal error | Back off, retry, and alarm |
| 503 | Controller is not the master / is switching between active and standby | Retry after exponential backoff |

Error response format:

```json
{
  "detail": {
    "code": 409,
    "message": "instance_id 7 already belongs to job pd-prefill-0",
    "data": {"error": "instance_id_conflict"}
  }
}
```

## Heartbeat

```http
POST /controller/heartbeat
Content-Type: application/json
```

```json
{
  "job_name": "pd-decode-0",
  "ins_id": 7,
  "ip": "10.0.0.21",
  "status": {"0": "normal", "1": "normal"}
}
```

```bash
curl -X POST http://<controller-host>:1026/controller/heartbeat \
     -H 'Content-Type: application/json' \
     -d @heartbeat.json
```

- `ins_id` uses the `instance_id` returned by adopt.
- `ip` must equal the `pod_ip` at adoption time.
- The keys of `status` are the endpoint id set of this Pod and must **match exactly**; re-adopt before adding or removing an endpoint.
- The heartbeat period is 3 seconds; the ACTIVE state times out in 10 seconds, and the non-ACTIVE state times out in 300 seconds.
- Unknown instances return 503; an inconsistent endpoint set returns 500 (this heartbeat is not partially updated).

## Controller Callback Capabilities

The agent declares which Controller callbacks it has implemented through `agent_capabilities`. The recovery action corresponding to an undeclared capability is skipped by the Controller and an alarm is raised.

| Capability | Controller Call | Purpose | Adoption Default | Native NodeManager Default |
|------|------------------|------|----------|------------------------|
| `status` | `GET /node-manager/status` | Liveness check during assembly; heartbeat timeout precheck; EngineRelaunch polling | ✓ | ✓ |
| `stop` | `POST /node-manager/stop` | Interlock shutdown when some nodes are lost; A2 isolation | ✗ | ✓ |
| `engine_restart` | `POST /node-manager/engine-restart` | EngineRelaunch recovery | ✗ | ✓ |
| `engine_ft` | `/node-manager/fault-tolerance/*` | DP scale-down / fast recovery | ✗ | ✓ |

> "Native NodeManager default" applies only to `/controller/register` and `/controller/reregister`.
> The adoption interface always handles `external`, and any capability that is not explicitly declared is not enabled.

**`status` is the only mandatory capability**: the agent must have the HTTP service ready before sending adopt and be able to respond:

```http
GET /node-manager/status
200 {"status": true}
```

- Strict mode: return true only when all endpoints are `normal`.
- `?relaxed=true`: true when there is no `abnormal` (`initial` during new startup or model loading is treated as recovering).
- The HTTP/HTTPS between the Controller and the agent must be consistent with the Controller's `mgmt_tls_config`; if the agent only provides gRPC/message bus, a local HTTP shim is needed to adapt the paths above.

## Multi-Node and Cross-Node PCP

- **Ordinary DP multi-Pod**: `nnodes=1`, each Pod reports its own endpoint, and endpoint ids are globally unique; the sum of all endpoint counts must equal `dp_size`. The number of endpoints reported in a single request cannot exceed `dp_size`, and the cross-Pod total exceeding `dp_size` is rejected (400).
- **Cross-node PCP**: `nnodes>1`, the expected number of nodes is `dp_size * nnodes`; `node_rank` is the rank within the PCP group and must satisfy `0 <= node_rank < nnodes`; the endpoints of nodes with `node_rank != 0` are marked as headless (non-routable). Each group must have at least one node with `node_rank=0`; if all endpoints are headless after aggregation, the Controller aborts the assembly and records an error, and does not hand the instance without an entry point to InstanceManager.
- All nodes of the same `job_name` must use consistent `model_name`/`role`/`engine_type`/`parallel_config`/`nnodes`/`enable_multi_endpoints`/`dispatch_capabilities`/`ft_capability`; inconsistency returns 409.
- An accepted repeated adopt refreshes the assembly timeout; therefore, when a Pod starts slowly, as long as other agents keep resending adopt every 2–5 seconds, the instance is not cleaned up early by `instance_assemble_timeout`.

## Controller Restart and Idempotency

- After the Controller restarts, the agent resends adopt; the recovered instance returns `already_managed=true`.
- The agent must persist the `instance_id` and `endpoints[].id` assigned by the Controller on the first adopt, and return them on re-adoption to avoid identity/heartbeat key drift.
- When the instance is already `ACTIVE`, resending with the same pod_ip + same topology is an idempotent success: the Controller keeps the existing endpoints' `status` / heartbeat time / workload, and does not reset the running state back to `INITIAL`; the `bootstrap_port` / KV ports / `device_infos` / `device_num` omitted in the request keep the learned values.
- A topology change of an ACTIVE instance (endpoint set, `nnodes`, headless attribute, business/bootstrap/ports, or `device_infos` change) returns 409; hot topology changes are not supported during the adoption phase.
- When the instance is already `INACTIVE` (or still `assembling`), reusing the existing instance and replacing that node's endpoint is allowed; when the replacement Pod explicitly reports endpoint ids that overlap with the replaced Pod, the Controller cleans up the old Pod records. After the heartbeat recovers, the instance returns to `ACTIVE`.

## Limitations and Notes

1. **Does not take over the lifecycle**: managed instances are not started by the Controller; `agent_type=external` is also not stopped/restarted by default unless the corresponding capability is explicitly declared.
2. **ACTIVE instances do not support node replacement**: an ACTIVE instance does not accept adding Pods or topology changes; you need to recycle the old Pod first to move the instance to INACTIVE, and then re-adopt. Pods can be replaced during the assembly phase or in the INACTIVE state, but the replacement Pod should explicitly report the endpoint ids of the replaced Pod so that the Controller can recognize and clean up the old records. In single-endpoint mode, all Pods have endpoint id 0, so the replacement Pod cannot be identified from it, and that mode does not support automatic replacement.
3. **Hardware fault RAS depends on K8s**: the Controller's hardware fault detection comes from the K8s Node / Device Plugin ConfigMap; non-K8s deployments can only use heartbeat, software fault reporting, and alarm capabilities.
4. **Precision detection**: depends on whether the customer reports precision alarms; the capability is unavailable when not integrated.
5. **Authentication**: the current management plane has no token authentication and relies on `mgmt_tls_config` and network isolation; open it only within a trusted network.
6. **Non-contiguous NPU numbers**: if the visible NPU numbers in the container are not `0..N-1`, you must explicitly provide `device_infos`; otherwise, hardware faults may be attributed to the wrong instance.

## Minimal Integration Checklist

- [ ] The agent can access the Controller API port (default `1026`) with consistent TLS configuration.
- [ ] Each node sends `POST /controller/adopt_instance` with `job_name`, `model_name`, `role`, `parallel_config`, `pod_ip`, `agent_port`, and `endpoints[{ip,business_port}]`.
- [ ] The global fields of each node of the same instance are consistent; `node_rank` satisfies `0 <= node_rank < nnodes` when `nnodes>1`.
- [ ] Single-endpoint mode provides a unique `id=0` endpoint and fills in `device_num>0`.
- [ ] Persist the `instance_id` and `endpoints[].id` returned by adopt.
- [ ] Implement `GET /node-manager/status`.
- [ ] Send `POST /controller/heartbeat` every 3 seconds, with the `status` id set consistent with the registration.
- [ ] Handle adopt's 400/409/503 and heartbeat's 503 (re-adopt).
- [ ] Declare `stop` / `engine_restart` / `engine_ft` as needed.
