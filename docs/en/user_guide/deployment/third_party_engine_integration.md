# Third-Party Engine Integration (Controller RAS Management)

This document is intended for customers who **start inference engines on their own**: the creation, assembly, and start/stop of the engines are handled by the customer's orchestrator. The Motor Controller does not participate in starting them, and provides only RAS (Reliability / Availability / Serviceability) capabilities. Each inference node runs one node-level monitoring process (referred to as **agent** below, for example, patio), and the agent sends management registration and heartbeats to the Controller.

> Applicable version: a version where the Controller provides `POST /controller/adopt_instance`.
> The routing topology of the Coordinator can be synchronized automatically by the Controller's `EventPusher`, or manually specified by the user through a configuration file.
> The External Deployer protocol (`/instances/refresh`) is maintained separately; the instance IDs / endpoint IDs of both must be the same.

## Capability Boundary

| Item | Responsible Party |
|------|----------|
| Engine startup, model loading, and process supervision | Customer orchestrator / customer's own mechanism |
| Instance topology (DP rank, PCP group, node allocation) | Customer orchestrator |
| Management registration, heartbeat, and status reporting | Agent on each node |
| Instance state machine, heartbeat timeout, fault isolation, and Coordinator events | Controller |
| Hardware/software fault attribution, alarms, and recovery policies | Controller (executed according to the capabilities declared by the agent) |
| `stop` / `engine_restart` / engine FT commands | Controller delivers them only after the agent explicitly declares the capability |

**The Controller never delivers StartCmd to managed instances.** The management semantics are "the Controller obtains RAS observation and isolation rights", which does not mean obtaining ownership of the engine lifecycle. Lifecycle actions must be explicitly authorized through `agent_capabilities`.

## Integration Process

```mermaid
sequenceDiagram
    participant O as Customer orchestrator
    participant A as patio-A (node 1)
    participant B as patio-B (node 2)
    participant C as Controller
    participant R as Coordinator

    O->>A: Start the engine
    O->>B: Start the engine
    A->>C: POST /controller/adopt_instance
    C-->>A: 200 {instance_id, endpoints[].id, state=assembling}
    B->>C: POST /controller/adopt_instance
    C-->>B: 200 {instance_id, endpoints[].id, state=assembling}
    C->>C: Assembly complete, enters InstanceManager
    C->>R: EventPusher pushes ADD/SET
    A->>C: POST /controller/heartbeat (3s)
    B->>C: POST /controller/heartbeat (3s)
    C->>C: First all-NORMAL heartbeat → ACTIVE
    C->>R: EventPusher pushes READY
```

1. The customer orchestrator creates instances, determining the global `job_name`, `instance_id`, DP rank, and the endpoints of each node.
2. The agent on each node calls `POST /controller/adopt_instance` to register its node.
3. The Controller aggregates multiple nodes by `job_name`; after all of them are ready, it hands the instance to `InstanceManager` and notifies the Coordinator through `EventPusher`.
4. After receiving `state=assembled/active`, the agent sends `POST /controller/heartbeat` at a 3-second interval.
5. The first heartbeat with all endpoints `normal` sets the instance from `INITIAL` to `ACTIVE`.

## Management Registration Interface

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
| `job_name` | string | Yes | Logical instance name, the aggregation key for multi-node assembly; must be the same for all nodes of the same instance |
| `instance_id` | int | No | Global instance ID; when omitted, the Controller assigns it and returns it in the response |
| `model_name` | string | Yes | External model name |
| `engine_type` | string | No | `vllm` (default) or `sglang`; only `vllm` is supported when `agent_type=external` |
| `role` | string | Yes | `prefill` / `decode` / `union` / `encode` |
| `parallel_config` | object | Yes | `dp_size` is the only minimum requirement (must be ≥1); `world_size` is derived from `dp_size*pcp*tp*pp`, and `local_world_size` from `pcp*tp*pp` |
| `nnodes` | int | No | Number of nodes for cross-node PCP, default 1; keep 1 for multi-Pod DP |
| `enable_multi_endpoints` | bool | No | Multi-endpoint mode, default `true`; third-party instances are advised to keep `true` |
| `pod_ip` | string | Yes | IP of the Pod/node where the agent is located; the `ip` of heartbeats must be the same as it |
| `agent_port` | string | Yes | Agent management port (compatible with the old field name `nm_port`) |
| `agent_type` | string | No | The management interface accepts only `external`; `node_manager` is reserved for the `register/reregister` path of the native NodeManager |
| `agent_capabilities` | string[] | No | Callbacks the Controller can call: `status` / `stop` / `engine_restart` / `engine_ft`; when omitted, only `status` |
| `node_rank` | int | No | When `nnodes>1`, the rank within the PCP group, which must satisfy `0 <= node_rank < nnodes` (0 is primary, non-0 is headless); when `nnodes=1`, the Pod index |
| `device_num` | int | No | Number of NPUs visible in the container on this node; used to construct device ownership. Required and must be >0 when `enable_multi_endpoints=false` |
| `endpoints` | array | Yes | Engine endpoints managed by this node; `business_port` is the only minimum requirement; `ip` defaults to `pod_ip`. In the multi-endpoint mode with `nnodes=1`, the number of endpoints in this request cannot exceed `dp_size` |
| `dispatch_capabilities` | string[] | No | Coordinator scheduling plan; usually does not need to be configured, and an empty list is handled as handoff by default |
| `ft_capability` | object | No | Engine FT capability; not declaring it is equivalent to all `false`, with basic RAS only |

> The management interface accepts only `agent_type=external`, and does not provide the default capability set of `node_manager`.
> Third-party agents that need stop / restart / FT must explicitly declare them in `agent_capabilities`.
> When declaring `engine_ft`, you must also provide `ft_capability.enabled=true`, and explicitly specify `id` for each endpoint (FT/DP scale-down requires the endpoint id to be consistent with the real DP rank of the engine).

Values of `dispatch_capabilities`:

| Value | Meaning |
|----|------|
| `prefill_handoff_decode` | P→D KV handoff (default; an empty list falls back to this) |
| `concurrent_engine_sync` | trigger / layerwise synchronization |
| `decode_colocation` | Decode can execute bare requests locally |

`ft_capability` fields (must be explicitly configured with `enabled=true` when `engine_ft` is enabled):

| Field | Description | DP scale-down Gating |
|------|------|--------------------|
| `enabled` | Whether engine FT is enabled | Must be true |
| `scale_down_supported` | Whether the engine supports scale_down apply | Must be true |
| `external_lb` | vLLM external LB mode | Must be true |

> The mainline has converged `FtCapabilitySnapshot` to the preceding three items; old fields such as `auto_recovery` / EPLB / redundant experts
> are no longer accepted, and no longer need to be reported.

### Endpoint Fields

| Field | Type | Required | Description |
|------|------|------|------|
| `id` | int | No | Global endpoint number; when omitted, the Controller assigns it and returns it in the response |
| `ip` | string | No | Engine service IP; `pod_ip` in the request is used when omitted. Needs to be overridden only in special scenarios such as hostNetwork/proxy/multiple NICs |
| `business_port` | string | Yes | Engine HTTP service port |
| `bootstrap_port` | int | No | SGLang PD bootstrap port |
| `kv_events_port` | int | No | KV events port |
| `kv_replay_port` | int | No | KV replay port |
| `device_infos` | array | No | Usually does not need to be filled in; override only when the NPUs visible in the container are not consecutive. `device_id` can be a string or an integer; `rank_id` is optional and is recalculated by the Controller |
| `headless` | bool | No | Compatibility field; the Controller derives it only from `nnodes/node_rank`, and it is always `false` when `nnodes=1` or in single-endpoint mode |

#### endpoint id Assignment

- If `id` is given in the request: the Controller uses it directly, and validates that it is unique within the same instance.
- If `id` is omitted: the Controller assigns numbers in order of the free numbers within the `job_name` (starting from 0), returns them in `endpoints[].id` of the response, and the agent must use them to send heartbeats.
- When `engine_ft` is enabled or `enable_multi_endpoints=false`, **the `id` must be explicitly provided**:
  - FT/DP scale-down requires the endpoint id to be consistent with the real DP rank of the engine.
  - The single-endpoint mode treats only `id=0` as the entry. Therefore, the request must contain **exactly one** endpoint with `id=0`; other ids are rejected by the Controller.

#### Automatic Construction of device_infos

The Controller constructs the runtime `device_infos` according to the following rules, and the client usually does not need to fill it in:

```text
E = number of endpoints on this node
D = device_num // E            # requires exact division, and must equal local_world_size (that is, device_num = local_world_size * E); when device_num is omitted, D = local_world_size

For the k-th endpoint (order within the request), with final id = endpoint.id:
  device_id = k * D + j        # local index in the container
  rank_id   = endpoint.id * D + j
  j = 0..D-1
```

When `D` is inconsistent with `local_world_size`, the Controller rejects the management registration and returns 400 (`invalid_topology`).

The construction of `device_id` assumes that **the NPUs visible in the container are consecutive (0..N-1, device-plugin remap)**. For passthrough physical numbers (for example, `0,1,12,13`) or the single-container `device_offset` scenario, hardware faults may be attributed to wrong instances. In that case, explicitly provide `device_id` in `endpoints[].device_infos` (as a string or an integer); even if the request carries `rank_id`, the Controller ignores it and recalculates according to the preceding formula.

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
| `state` | `assembling` (waiting for other nodes) / `assembled` (has entered instance management; heartbeat can start) / `active` / `inactive` / `paused` |
| `already_managed` | `true` indicates an idempotent hit; the instance was already managed |
| `endpoints[].id` | Final endpoint number; the agent heartbeat must use this value |
| `expected_endpoints` | Expected number of endpoints when `nnodes=1`; 0 for cross-node PCP |
| `expected_nodes` | Has a value only when `nnodes>1` (`dp_size * nnodes`) |

Recommended agent startup handshake:

1. Send adopt, and read `state`.
2. `assembling`: resend adopt every 2-5 seconds (idempotent) until `state=assembled|active`.
3. `assembled|active`: start 3-second periodic heartbeats.
4. Heartbeat returns 503: the Controller restarted or the instance does not exist; go back to step 1.
5. adopt returns 409: stop retrying and report to the orchestrator (ID/topology conflict; manual correction required).

### Error Codes

| HTTP | Scenario | Agent Action |
|------|------|------------|
| 400 | Invalid fields, `dp_size<1`, number of endpoints exceeding `dp_size`, `node_rank>=nnodes`, single-endpoint mode not `id=0`, missing `device_num`, not exactly divided or mismatched with `local_world_size`, `engine_ft` without endpoint id, and so on | Correct the request and retry |
| 409 | `instance_id` / `job_name` / `pod_ip` / endpoint id conflict, or topology (including `nnodes`, headless, ports, `device_infos`) inconsistent with the first management registration | Stop retrying and report to the orchestrator |
| 500 | Internal Controller error | Retry with backoff and raise an alarm |
| 503 | The management-plane interfaces (adopt/heartbeat) do not verify the master role, and do not return this code when not the master; only `GET /readiness` returns 503 when not the master (or overall unhealthy), and a heartbeat returning 503 means the instance does not exist | Before management registration, use `GET /readiness` to confirm the target is the master; when the heartbeat returns 503, adopt again as if the instance did not exist |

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
- `ip` must equal the `pod_ip` during management registration.
- The keys of `status` are the endpoint id set of this Pod and must **exactly match**; re-adopt before adding or deleting endpoints.
- The heartbeat interval is 3 seconds; the timeout in ACTIVE state is 10 seconds, and the timeout in non-ACTIVE states is 300 seconds.
- 503 is returned for unknown instances; 500 is returned when the endpoint sets are inconsistent (this heartbeat is not partially updated).

## Controller Callback Capabilities

The agent declares which Controller callbacks it implements through `agent_capabilities`. Recovery actions corresponding to undeclared capabilities are skipped by the Controller with an alarm.

| Capability | Controller Call | Purpose | Management Default | Native NodeManager Default |
|------|------------------|------|----------|------------------------|
| `status` | `GET /node-manager/status` | Liveness probing during assembly; heartbeat timeout pre-check; EngineRelaunch polling | ✓ | ✓ |
| `stop` | `POST /node-manager/stop` | Interlock shutdown when some nodes are lost; A2 isolation | ✗ | ✓ |
| `engine_restart` | `POST /node-manager/engine-restart` | EngineRelaunch recovery | ✗ | ✓ |
| `engine_ft` | `/node-manager/fault-tolerance/*` | DP scale-down / fast recovery | ✗ | ✓ |

> The "native NodeManager default" applies only to `/controller/register` and `/controller/reregister`.
> The management interface always works in `external` mode, and capabilities that are not explicitly declared are never enabled.

**`status` is the only mandatory capability**: the agent must have the HTTP service ready before sending adopt, and be able to respond to:

```http
GET /node-manager/status
200 {"status": true}
```

- Strict mode: returns true only when all endpoints are `normal`.
- `?relaxed=true`: true as long as there is no `abnormal` (`initial` of newly started instances with models loading is treated as recovering).
- The HTTP/HTTPS between the Controller and the agent must be consistent with the Controller's `mgmt_tls_config`; if the agent provides only gRPC/message bus, a local HTTP shim is needed to adapt to the preceding paths.

## Multi-Node and Cross-Node PCP

- **Ordinary DP multi-Pod**: `nnodes=1`; each Pod reports its own endpoints, with endpoint ids globally unique; the sum of all endpoint counts must equal `dp_size`. The number of endpoints reported by a single request cannot exceed `dp_size`, and a cross-Pod aggregate exceeding `dp_size` is rejected (400).
- **Cross-node PCP**: `nnodes>1`; the expected number of nodes is `dp_size * nnodes`; `node_rank` is the rank within the PCP group and must satisfy `0 <= node_rank < nnodes`; endpoints of nodes with `node_rank != 0` are marked as headless (unroutable). Each group must have at least one node with `node_rank=0`; if all endpoints are headless after aggregation, the Controller aborts the assembly and records an error, and does not hand an instance without an entry to InstanceManager.
- All nodes of the same `job_name` must use consistent `model_name`/`role`/`engine_type`/`parallel_config`/`nnodes`/`enable_multi_endpoints`/`dispatch_capabilities`/`ft_capability`; inconsistency returns 409.
- An accepted repeated adopt refreshes the assembly timeout; therefore, when one Pod starts slowly, as long as the other agents still resend adopt every 2-5 seconds, the instance is not cleaned up early by `instance_assemble_timeout`.

## Controller Restart and Idempotency

- After the Controller restarts, the agent resends adopt; restored instances return `already_managed=true`.
- The `instance_id` and `endpoints[].id` assigned by the Controller during the first adopt must be persisted by the agent and passed back during re-management, to avoid identity/heartbeat key drift.
- When an instance is already `ACTIVE`, a resend with the same pod_ip + same topology is an idempotent success: the Controller retains the `status` / heartbeat time / workload of the existing endpoints, and does not reset the running state back to `INITIAL`; the `bootstrap_port` / KV ports / `device_infos` / `device_num` omitted in the request reuse the learned values.
- A topology change of an ACTIVE instance (endpoint set, `nnodes`, headless attribute, service/bootstrap/port, or `device_infos` changes) returns 409; hot topology changes are not supported during the management phase.
- When an instance is already `INACTIVE` (or still `assembling`), reusing the existing instance and replacing the endpoints of that node is allowed; when the replacing Pod explicitly reports an endpoint id overlapping with the replaced Pod, the Controller cleans up the old Pod record. After the heartbeat recovers, the instance returns to `ACTIVE`.

## Restrictions and Precautions

1. **No lifecycle takeover**: managed instances are not started by the Controller; `agent_type=external` is not stopped/restarted by default either, unless the corresponding capability is explicitly declared.
2. **ACTIVE instances do not support node replacement**: an ACTIVE instance does not accept new Pods or topology changes; the old Pod needs to be reclaimed first so that the instance enters INACTIVE, and then be managed again. During assembly or in the INACTIVE state, Pods can be replaced, but the replacing Pod should explicitly report the endpoint id of the replaced Pod so that the Controller can identify and clean up the old record. In single-endpoint mode, the endpoint id of all Pods is 0, so the replacing Pod cannot be identified thereby, and this mode does not support automatic replacement.
3. **Hardware fault RAS depends on K8s**: the Controller's hardware fault detection comes from the K8s Node / Device Plugin ConfigMap; non-K8s deployments can use only heartbeat, software fault reporting, and alarm capabilities.
4. **Precision detection**: depends on whether the customer reports precision alarms; when not connected, this capability is unavailable.
5. **Authentication**: the current management plane has no token authentication and relies on `mgmt_tls_config` and network isolation; open it only within a trusted network.
6. **Non-consecutive NPU numbers**: if the NPUs visible in the container are not `0..N-1`, you must explicitly provide `device_infos`; otherwise, hardware faults may be attributed to wrong instances.

## Minimal Integration Checklist

- [ ] The agent can access the Controller API port (default `1026`), with consistent TLS configuration.
- [ ] Each node sends `POST /controller/adopt_instance`, carrying `job_name`, `model_name`, `role`, `parallel_config`, `pod_ip`, `agent_port`, and `endpoints[{ip,business_port}]`.
- [ ] The global fields of all nodes of the same instance are consistent; `node_rank` satisfies `0 <= node_rank < nnodes` when `nnodes>1`.
- [ ] The single-endpoint mode provides the unique `id=0` endpoint and fills in `device_num>0`.
- [ ] Persist the `instance_id` and `endpoints[].id` returned by adopt.
- [ ] Implement `GET /node-manager/status`.
- [ ] Send `POST /controller/heartbeat` at a 3-second interval, with the id set of `status` consistent with the registration.
- [ ] Handle 400/409 of adopt and 503 of heartbeat (adopt again); use `GET /readiness` before management registration to confirm that the Controller is the master.
- [ ] Declare `stop` / `engine_restart` / `engine_ft` as needed.
