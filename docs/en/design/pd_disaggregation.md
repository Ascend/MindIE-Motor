# PD Disaggregation (Feature Description)

**Prefill / Decode disaggregation** means scheduling the prefill and decode phases to different instances that complete them jointly. For deployment configuration and KV transfer parameters, see [PD-disaggregated service deployment](../../zh/user_guide/deployment/README.md#k8s-pd-disaggregation).

For the Coordinator's process responsibilities, Obs observability interfaces, active/standby start/stop, and Router selection, see
[Coordinator component description](../developer_guide/components/coordinator.md#router-strategy-selection).

## Automatic Topology Identification

The Coordinator no longer reads `motor_coordinator_config.scheduler_config.deploy_mode`. After a request enters `motor/coordinator/router/dispatch.py`, the Router is selected automatically from the currently available instance roles:

| Available roles | Router |
|----------|--------|
| A compatible, non-circuit-broken `prefill` / `decode` pair exists | `UnifiedPDRouter` |
| `union` exists | `PDHybridRouter` |
| Only `prefill` exists | `PDHybridRouter`, for PD downgrade |
| Only supported vLLM `decode` exists | `PDHybridRouter`, completing Prefill+Decode locally on Decode with a bare request |
| Other combinations | Returns 503 |

`motor_deploy_config.deploy_mode` is retained, used only to select deployment forms such as `infer_service_set`, `multi_deployment`, or `single_container`, and does not participate in inference behavior selection.

The downgrades above are controlled uniformly by `scheduler_config.enable_pd_separation_fallback_to_hybrid`, with the fixed candidate priority
`union -> prefill -> decode`. The Decode fallback accepts only `engine_type=vllm` instances that report the `decode_colocation` capability and are not
circuit-broken; SGLang bootstrap, unknown Connectors, and standalone store/pool Connectors are all fail-closed. When forwarding Decode fallback
requests, the ordinary request body of `PDHybridRouter` is reused, without injecting `kv_transfer_params`, `do_remote_prefill`, or
`metaserver`, so the Layerwise Connector completes the full inference locally without waiting for the remote Prefill.

## Connector-Driven Execution Plan

The cooperative behavior of P/D instances is determined by the `dispatch_capabilities` derived from the engine Connector:

| Connector capability | Dispatch plan |
|----------------|---------------|
| `concurrent_engine_sync` | P/D execute concurrently, with the engine synchronizing KV |
| `prefill_handoff_decode` | Prefill hands the result to Decode after completion |
| `decode_colocation` | Decode can complete Prefill locally when the request carries no KV transfer metadata; derived only from recognized connectors |

The NodeManager derives the capability from vLLM's `kv_transfer_config.kv_connector` or an explicit `dispatch_profile`; SGLang reports `concurrent_engine_sync` automatically. The Coordinator selects the native protocol adapter by the instance's `engine_type` and uses the compatible metadata of both P/D ends for protective validation.

### vLLM Connector Recognition Allowlist

The vLLM engine derives the capability from the `kv_connector` name (case-insensitive) and the related configuration of the transfer connector:

| `kv_connector` | Derived capability |
|----------------|---------------------|
| `MooncakeConnectorV1` | `prefill_handoff_decode` |
| `MooncakeConnectorV2` | `concurrent_engine_sync` when `kv_connector_extra_config.use_layerwise: true`; `prefill_handoff_decode` when off or unset |
| `MooncakeHybridConnector` | `prefill_handoff_decode` |
| `NixlConnector` | `prefill_handoff_decode` |
| `MooncakeLayerwiseConnector` | `concurrent_engine_sync` |
| `MultiConnector` / `AscendMultiConnector` | Looks up the first recognized transfer connector by name within `kv_connector_extra_config.connectors` (at least 2 required) and judges accordingly |

> `MooncakeConnectorV1` and `MooncakeConnectorV2` both apply to standard-attention models only; hybrid-attention models (the V4 series) must use `MooncakeHybridConnector`. See [KV pooling Connector selection](../../zh/user_guide/features/inference_scheduling/kv_cache_store/README.md#table_Connector).

- Multi-connectors look up the transfer connector by type, preserving the user-configured order. KV pool/storage connectors and HiSparseConnector do not participate in the capability determination. Motor handles the transfer and storage configurations by Connector type; HiSparseConnector's proprietary configuration is passed through as-is, and the sub-item `engine_id` is provided uniformly by the outer layer.
- When no recognized transfer connector is found, the dispatch mode is `unknown` and no automatically derived capability is produced.
- The recognized vLLM Connectors in the table above also generate `decode_colocation`. Explicitly filling in `dispatch_profile` can only declare the P/D coordination mode and does not grant the Decode colocation capability.

> ⚠️ **fail-closed**: native vLLM P/D startup accepts only `handoff` or `trigger` semantics; unknown or incompatible Connectors fail when the NodeManager constructs the startup command, avoiding deferring errors to the KV transfer phase.

`dispatch_capabilities` is compatibility metadata reported by the NodeManager and cannot be filled in directly in the user configuration. To use a **non-recognized connector** for P/D transfer, explicitly declare `dispatch_profile` at the **top level** of `motor_engine_prefill_config` / `motor_engine_decode_config` (at the same level as `engine_type`, **not** inside `engine_config`):

| `dispatch_profile` | Derived capability | Cooperative behavior |
|--------------------|---------------------|----------|
| `handoff` | `prefill_handoff_decode` | Prefill hands over to Decode after completion |
| `trigger` | `concurrent_engine_sync` | Decode starts first and triggers Prefill through the Worker metaserver; the engine synchronizes KV layerwise |

Native vLLM P/D supports both `handoff` and `trigger` (`MooncakeLayerwiseConnector` derives as `trigger`). **handoff and trigger instances must not be mixed** within the same cluster; the Coordinator returns 503. SGLang still uses its own bootstrap protocol.

**Layerwise / trigger:** `motor_coordinator_config.inference_workers_config.worker_metaserver_base_port` defaults to `12000`. Each Inference Worker listens for `POST /v1/metaserver` on the separate port `base+worker_index` (not sharing `SO_REUSEPORT` with the inference port). Setting it to `0` disables it. The Decode engine calls back to that address without an API Key and without the inference-plane TLS. The metaserver listen address matches the callback advertisement address: `POD_IP` first, otherwise `coordinator_api_host` (not bound to loopback, so cross-node Decode can call back). `0.0.0.0`/`::` can start as the inference port's listen address; with Trigger, the request returns 503 if no reachable advertisement address exists. A metaserver port conflict or startup failure only disables that Worker's Trigger (requests get 503), without dragging down the inference port. Cluster detection reads the Worker's local instance cache (including `dispatch_capabilities`), without calling `GET_AVAILABLE_INSTANCES` on every request. If it is determined to be Trigger but the current attempt has no Decode instance, 503 is returned.

**Configuration example** (when the custom connector is not in the allowlist):

```json
"motor_engine_prefill_config": {
  "engine_type": "vllm",
  "dispatch_profile": "handoff",
  "engine_config": {
    "kv_transfer_config": {
      "kv_connector": "YourCustomConnector",
      "kv_role": "kv_producer"
    }
  }
},
"motor_engine_decode_config": {
  "engine_type": "vllm",
  "dispatch_profile": "handoff",
  "engine_config": {
    "kv_transfer_config": {
      "kv_connector": "YourCustomConnector",
      "kv_role": "kv_consumer"
    }
  }
}
```

> The `dispatch_profile` of the Prefill and Decode ends must be identical, and the value must match the Connector's actual cooperative semantics. For the field description, see [complete parameter description of user_config.json](../../zh/user_guide/configuration/config_reference.md#dispatch_profile).

### SGLang Bootstrap Metadata

SGLang uses the native bootstrap protocol and does not reuse vLLM's `kv_transfer_params`. The NodeManager derives each Pod's
`bootstrap_port` from the selected engine configuration's `engine_config.disaggregation_bootstrap_port` (compatible with
`disaggregation-bootstrap-port`) and reports it in the endpoint metadata of the registration message. The Coordinator's
SGLang Adapter injects the Prefill endpoint's `bootstrap_host`, `bootstrap_port`, and the stable `bootstrap_room`
into the Prefill/Decode requests; `business_port` remains the inference HTTP service port.

## Data Flow

```mermaid
flowchart LR
    Client[Client] --> Coord[Coordinator]
    Coord --> Roles[Inspect instance roles]
    Roles -->|Compatible unblocked P + D pair| Unified[UnifiedPDRouter]
    Roles -->|Fallback enabled: Union, P, or supported vLLM D| Hybrid[PDHybridRouter]
    Unified --> Adapter[Select adapter by engine_type]
    Adapter --> EngineP[Prefill instance]
    Adapter --> EngineD[Decode instance]
    Hybrid --> EngineU[Union, fallback Prefill, or fallback Decode instance]
```

vLLM **handoff**: the Coordinator schedules Prefill first, then Decode after completion.

vLLM **trigger / layerwise** (`MooncakeLayerwiseConnector`):

```mermaid
sequenceDiagram
    participant C as Client
    participant W as Inference Worker
    participant D as Decode
    participant P as Prefill
    C->>W: POST /v1/chat/completions
    W->>D: decode (do_remote_prefill, metaserver)
    D->>W: POST /v1/metaserver?attempt=N
    W->>P: prefill (remote_block_ids/host/port)
    P-->>D: layerwise KV
    D-->>C: tokens
```
