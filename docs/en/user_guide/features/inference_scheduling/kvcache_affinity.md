# KV Cache Affinity Scheduling

## Feature Introduction

KV cache affinity scheduling selects an inference Endpoint for a request by combining cache prefix hits with the current load. The KV Conductor maintains the cache index, and the Coordinator uses the index results to estimate the remaining prefill workload and select an inference Endpoint. The benefit mainly comes from reusing existing KV and reducing repeated prefill computation; the actual throughput and latency gains depend on the request distribution, the cache medium, and the load.

- **KV Conductor**: Subscribes to events, maintains the HBM prefix tree and the CPU/Disk contiguous-edge index, and returns the number of mutually exclusive local hit blocks of each DP and the global hits of the shared pool.
- **Coordinator**: Obtains the token IDs of the request, weights local/global hits by medium, and calculates the scheduling score together with the current load.
- **Engine and KV Cache Store**: Responsible for the actual KV reuse and data transfer. The KV Conductor only maintains the index and does not move KV data.

Affinity scheduling applies to the Prefill (P) role in PD disaggregation and the Union (U) role in PD aggregation. Enable `kv_cache_affinity` for P/U through `prefill_scheduler_type`; Decode (D) selects load balancing or round-robin through `decode_scheduler_type`. Both configuration items default to `load_balance`. When `render_config.enable` is not explicitly configured, enabling `kv_cache_affinity` in a vLLM deployment also enables Render by default to reuse consistent prompt token IDs; to disable it, explicitly set `render_config.enable=false`.

| Sub-strategy | Initial Endpoint Selection Behavior |
|--------|--------------|
| `unified` (default) | Fuses the weighted cache benefit and load of all available candidates, and selects the Endpoint with the lowest overall cost. |
| `load_gated` | First retains the N Endpoints with the lowest load, then selects the best one by weighted prefix match length; in a tie, the lower load wins. |

Both strategies support `hit_rate_threshold`; for the configuration method, see [Parameter Description](#note001). For the implementation principles of scheduling scoring, fallback, and concurrent allocation, see [KV Conductor Design](../../../../zh/design/kv_conductor.md).

## Using the Feature

### Environment Preparation

- Complete the [PD disaggregation deployment](../../deployment/README.md#k8s-pd-disaggregation) or the [PD aggregation deployment](../../deployment/k8s/pd_aggregation_deployment.md) first, and confirm that basic inference works normally. If the Controller / Node Manager is not deployed, use the [Coordinator standalone deployment](../../deployment/standalone.md).
- The configuration examples in this document target vLLM; for the SGLang baseline and cache switches, see [PD disaggregation service deployment (based on the SGLang inference engine)](../../deployment/README.md#k8s-pd-disaggregation-sglang).
- The engine must publish usable KV events and provide the corresponding cache reuse capability. The P/U event ports must be reachable from the network where the KV Conductor resides.
- The Coordinator must be able to obtain token IDs consistent with those of the engine. `model_path` is derived from the engine configuration by default, the local tokenizer must be able to access the corresponding model directory, and the token IDs produced by Render can be reused; for the configuration, see [Render Tokenization Deployment](render.md). Inconsistent tokenizers, chat templates, or tool calling templates all affect prefix matching.
- The image must be able to start the KV Conductor; see the component check method below.

### Usage Example

<a id="build"></a>

1. Confirm whether the KV Conductor component is available in the actually running image.

    ```bash
    python -m motor.kv_conductor --help
    ```

    It is sufficient if the startup parameter description is printed normally. If the component is missing, prepare an image that contains the component according to [KV Conductor Build and Installation](../../../../../motor/kv_conductor/README.md).

2. Configure the `user_config.json` file.

     - The following configuration parameters are increments merged into an existing configuration and cannot be used directly as a complete deployment configuration.
     - `block_size: 128` assumes that the event granularity of the main attention group is 128; for hybrid KV models, change it according to the [actual event granularity](#deepseek-v4).
     - The PD disaggregation and PD aggregation examples below enable **HBM affinity**; for CPU/Disk, continue to configure [pooling affinity configuration](#pool-affinity) on top of them.

    Merge the increments field by field into the existing `user_config.json`, and keep the model, image, resource, and basic transfer configurations.

    **PD disaggregation configuration**

    Baseline file: [`model_configs/vllm/user_config.json`](../../../../../model_configs/vllm/user_config.json).

    ```json
    {
      "motor_coordinator_config": {
        "scheduler_config": {
          "prefill_scheduler_type": "kv_cache_affinity"
        }
      },
      "motor_engine_prefill_config": {
        "engine_config": {
          "kv-events-config": {
            "publisher": "zmq",
            "enable_kv_cache_events": true,
            "endpoint": "tcp://*:5557",
            "topic": "kv-events"
          }
        }
      },
      "kv_conductor_config": {
        "block_size": 128,
        "http_server_port": 13333
      }
    }
    ```

    `kv_transfer_config` belongs to the basic transfer configuration of PD disaggregation; keep the existing deployment settings.

    **PD aggregation configuration**

    Baseline file: [`model_configs/vllm/pd_hybrid/user_config.json`](../../../../../model_configs/vllm/pd_hybrid/user_config.json). Place the event configuration in `motor_engine_union_config`.

    ```json
    {
      "motor_coordinator_config": {
        "scheduler_config": {
          "prefill_scheduler_type": "kv_cache_affinity"
        }
      },
      "motor_engine_union_config": {
        "engine_config": {
          "kv-events-config": {
            "publisher": "zmq",
            "enable_kv_cache_events": true,
            "endpoint": "tcp://*:5557",
            "topic": "kv-events"
          }
        }
      },
      "kv_conductor_config": {
        "block_size": 128,
        "http_server_port": 13333
      }
    }
    ```

    <a id="note001"></a>
    **Parameter Description**

    The following uses the **K8s Deployer + vLLM** deployment in this document as an example, and the configuration is merged into the existing `user_config.json`. `scheduler_config` is located under `motor_coordinator_config`, and `kv_conductor_config` is written at the top level.

    When using LoRA or `cache_salt` identity isolation, add the following fields to the same top-level object:

    ```json
    {
      "kv_conductor_config": {
        "http_server_port": 13333,
        "identity_mode": "v1"
      }
    }
    ```

    `identity_mode` can be `legacy` or `v1`, and defaults to `legacy` when not specified. Identity isolation does not depend on the group number, does not require configuring a main group, and does not automatically select a group. The Coordinator and the Conductor should use the same configuration; after switching modes, restart the Conductor to rebuild the in-memory index. A `v1` query adopts the cache result only when it receives `X-KV-Identity-Protocol: 1`.

    This version supports the verified normal text events; HBM still validates the supported attention types (FullAttention, MlaAttention, SinkFullAttention), identity information, and event `block_size` consistent with the registration of the corresponding worker. The consistency of the registered and queried `block_size` is guaranteed by the existing deployment and callers, and the identity mode does not establish a global layout binding. When CPU offload does not carry a group, it applies only to models with a confirmed single attention group. Formats lacking complete tokens or a complete engine hash, and such CPU events with multiple groups or mixed attention, are out of scope.

    For multiple instances, continue to follow the existing index requirement for a consistent engine hash: all engines use the same hash algorithm and explicitly set the same `PYTHONHASHSEED` (for example, `0`) in the startup environment; Motor inherits the environment but does not set this value automatically. LoRA names must match the actually loaded names, and adapters with the same name must correspond to the same weights; use a new name when updating weights.

    K8s standalone Deployments, InferServiceSets, RoleBasedGroups (RBG), and Slurm deployments pass the identity mode to `KV_CONDUCTOR_IDENTITY_MODE`. The startup script appends `--identity-mode v1` only when `v1` is enabled; for the default or explicitly configured `legacy`, the original startup parameters are used. To start `v1` directly, use:

    ```bash
    python -m motor.kv_conductor --identity-mode v1
    ```

    **Table 1** Parameters that must be configured or checked

    | Parameter | Description |
    |--------|----------|
    | scheduler_config.prefill_scheduler_type | Explicitly set to `kv_cache_affinity` to enable affinity scheduling for P/U. |
    | engine_config.kv-events-config of P/U | Set `publisher: zmq`, `enable_kv_cache_events: true`, and the event address as shown in the example; for PD disaggregation, configure it in the Prefill section, and for PD aggregation, in the Union section. |
    | kv_conductor_config.http_server_port | Specify it explicitly at the top level, for example `13333`; the Deployer relies on this item to enable the KV Conductor, so do not rely only on the runtime default value. |
    | kv_conductor_config.block_size | You must check the actual event granularity of the main attention group, and it is recommended to specify it explicitly as in the example. If it is not specified, it is derived from the engine `block-size` and defaults to `128`; for hybrid KV models, override it according to the [actual event granularity](#deepseek-v4). |

    >[!NOTE]NOTE
    >The event ports must be reachable from the network where the KV Conductor resides; with multiple DPs, check each port obtained by adding the DP rank to the base event port.

    **Table 2** Parameters that require no additional configuration

    | Parameter | Description |
    |--------|----------|
    | scheduler_config.kv_affinity | You can omit the entire object and use the default `unified` strategy and weights first.<br>By default, `hit_rate_threshold=0`, so no additional hit rate threshold is set; `w_disk=0` means the Disk affinity benefit is not counted; `w_cpu_remote=0` / `w_disk_remote=0` means cross-node hits from the shared pool are not counted. After hit verification passes, adjust it according to [Tuning Suggestions](#tuning-suggestions). |
    | scheduler_config.decode_scheduler_type<br>kv_conductor_config.query_encoding | New configurations can keep the default `load_balance` and `msgpack` respectively. |
    | conductor_service<br>model_path<br>Endpoint on the KV Conductor side | The deployment process in this document injects the service address and reads the model path and event address from the P/U engine configuration, so there is usually no need to fill them in again; the Coordinator must still be able to access the model directory. |

    **Table 3** Configuration for specific scenarios

    | Scenario | Description |
    |------|----------|
    | Standalone deployment or external KV Conductor | Configure a reachable `conductor_service` and the actual HTTP port; if they cannot be read from the engine configuration, add `model_path` and `endpoint`. |
    | Using SGLang | Set `kv_conductor_config.engine_type` to `sglang`, and configure the engine according to the [PD disaggregation service deployment (based on the SGLang inference engine)](../../deployment/README.md#k8s-pd-disaggregation-sglang). |
    | Using CPU/Disk pooling | Connect the events on both sides as described in [Pooling affinity configuration](#pool-affinity), and configure the subscription address of the corresponding backend. |
    | Shared-pool cross-node reuse | After confirming that all nodes of the same service can access the same pooling backend, configure `w_cpu_remote` / `w_disk_remote` as described in [Global Pool Hits and Remote Weights](#global-pool-hit); the default 0 means scoring is based only on local hits. |
    | Re-registration or historical event replay required | For periodic re-registration, set a positive `re_register_interval_sec` (disabled by default); for historical replay, configure `kv-events-config.replay_endpoint` of the engine. Confirm the [recovery capability boundary](../../../../zh/design/kv_conductor.md#registration-lifecycle) before enabling it. |
    | Interworking with an old KV Conductor that supports only JSON | Set `kv_conductor_config.query_encoding` to `json`; see [Query exception troubleshooting](#coordinator-cannot-query-the-kv-conductor). |

    For the complete parameter definitions, see [Configuration Reference](../../configuration/config_reference.md#motor_coordinator_config); for automatic derivation and migration of old configurations, see [Automatic Derivation and Compatibility](../../configuration/config_reference.md#automatic-derivation-and-compatibility-of-kv_conductor_config).

    <a id="model-block-size"></a>
    **Table 4** Reference `kv_conductor_config.block_size` for common models

    >[!NOTE]NOTE
    >The Conductor aligns only the `BlockStored.block_size` of the **main attention group** (`mla_attention` / `full_attention`). The values in the table are derived results of Motor's typical configurations (`model_configs/vllm/models/`) under the corresponding vLLM-Ascend version. After upgrading the engine, changing DCP, enabling `--kv-cache-dtype mxfp8`, or switching the hybrid KV alignment method, you must re-check according to the rules below the table.

    | Model / Deployment Form | Engine `--block-size` | Recommended `block_size` | Description |
    |------|------|------|------|
    | DeepSeek-V3.1 | 128 (when not explicitly configured) | 128 | Standard MLA; the main attention group is 128. |
    | DeepSeek-V4-Flash (A2/A3/A5 typical configurations) | 32 | 128 | The main attention group is C4: `4 × 32 = 128`; the C128 group event granularity is `128 × 32`, and events inconsistent with the registered value are dropped, which is expected. |
    | DeepSeek-V4-Pro A3 | 128 | 512 | The main attention group is C4: `4 × 128 = 512`. |
    | DeepSeek-V4-Pro A5 | 32 | 128 | Same as V4-Flash. |
    | DeepSeek-V4-Pro A2 | Not fixed (typical Prefill configuration does not specify it explicitly, following the image's vLLM default) | Fix the engine value first, then configure at `4 ×` | Derived as 256 based on the current vLLM default of 64; different images may have different defaults, so it is recommended to explicitly fix `--block-size` in the engine first. |
    | DeepSeek-V4.1-Flash (A2/A3/A5) | 128 | 128 | spec directly uses `cache_config.block_size`, and `tokens_per_state` does not participate in scaling. |
    | GLM-5 / 5.1 / 5.2 / 5.3 | 128 (when not explicitly configured) | 128 | Standard MLA. |
    | GLM-5.3-Flash (GLM-Next hybrid sparse + linear) | 1152 | 1152 | The Prefill main group is 1152 after hybrid alignment, the Conductor is configured with 1152 accordingly, and 128 cannot be reused; Decode may differ, and affinity aligns with Prefill. After changing TP / DCP / engine, re-check according to the [confirmation steps](#confirm-block-size). |
    | Qwen3.8-Flash-Next (GDN+QSA hybrid) | Determined by hybrid alignment | Follow the actual event granularity of the engine ([confirmation steps](#confirm-block-size)) | The typical configuration enables `mamba-cache-mode=align`; the official description states that block size is scaled up, so 128 cannot be reused. |
    | Qwen3-235B | 128 (when not explicitly configured) | 128 | Standard GQA. |
    | Other hybrid KV / new models | Follow the engine | Follow the [confirmation steps](#confirm-block-size) | If the table does not cover the model, or DCP / mxfp8 / engine version was changed, you must check on site. |

    **Conversion and check rules**

    - The Conductor aligns the event field, not `hash_block_size`: `hash_block_size` takes `prefix_match_unit` or the "gcd of the prefix-cacheable group", while `BlockStored.block_size` takes the "main attention group block size × DCP". They are equal under normal configurations but may differ when `prefix_match_unit` is configured or a finer-grained group exists; in that case, the event field prevails.
    - The main group of DeepSeek-V4 (not V4.1) is C4, with `block_size = 4 × engine --block-size`; the C128 group events are `128 × engine --block-size` (32 times the main group) and are dropped due to `block_size_mismatch`, without affecting the main group index.
    - The `tokens_per_state` of DeepSeek-V4.1 only changes physical page compression, not the event token granularity.
    - With only DCP scaling (`--decode-context-parallel-size N`), all media and event granularities are scaled by `N`; PCP (`--prefill-context-parallel-size`) does not participate.
    - When Ascend 950PR&950DT products enable `--kv-cache-dtype mxfp8`, `refresh_block_size` aligns the block size to a multiple of 512 (512 by default when not configured), and the Conductor is configured accordingly.
    - For hybrid attention + linear/Mamba models (GLM-5.3-Flash, Qwen3.8-Flash-Next, and others), the effective block size is determined by the hybrid cache manager after aligning mamba pages and may be much larger than `--block-size`; do not directly reuse 128.
    - When `kv_conductor_config.block_size` is not configured, Motor derives it from the engine `block-size` (128 by default), which may be incorrect for hybrid models, so explicit configuration is recommended.

    **Confirmation method**: When Table 4 already has a fixed recommended value and DCP / `--kv-cache-dtype mxfp8` / the engine version has not changed, use the table value directly. For models not covered by the table, hybrid KV models that still require on-site confirmation such as Qwen3.8-Flash-Next, and after any of the above conditions change, use the engine logs and the Conductor `event_parsed` to check the main attention group according to the [confirmation steps for models not covered by the table](#confirm-block-size).

    <a id="confirm-block-size"></a>
    **Confirmation steps for models not covered by the table**

    The Conductor aligns only the `BlockStored.block_size` of the **Prefill** (Union in PD aggregation) main attention group (`mla_attention` / `full_attention`). Decode may obtain a different value due to TP / hybrid alignment; do not overwrite the Conductor with Decode logs. The engine `--block-size`, `hash_block_size`, and the event field may differ from one another and cannot substitute for each other. Dropped events from mamba, KDA, and the C128 group of DeepSeek-V4 are expected.

    **Step 1: Fix the engine `--block-size` (recommended).** Specify it explicitly in the `engine_config` of Prefill / Union to avoid changes to the image default; a single-attention model usually ends up equal to this value, while a hybrid model treats it only as the alignment starting point:

    ```json
    {
      "motor_engine_prefill_config": {
        "engine_config": {
          "block-size": 128
        }
      }
    }
    ```

    **Step 2: Read the Prefill (or Union) engine logs to find the main group granularity.**

    ```bash
    # K8s: replace <prefill-pod> with the actual Prefill / Union Pod name
    kubectl -n <namespace> logs <prefill-pod> --tail=300000 | \
      grep -E "Setting kv cache block size to|Setting attention block size to|kv cache group sizes|kv lcm block sizes"

    # Bare metal / single container
    grep -E "Setting kv cache block size to|Setting attention block size to|kv cache group sizes|kv lcm block sizes" <vllm.log>
    ```

    | Log | Meaning | Written to Conductor |
    |------|------|--------------------|
    | `Setting kv cache block size to X` | Backend preferred page size, commonly 128 by default | No; only a starting point |
    | `Setting attention block size to N tokens` | Effective attention block after hybrid alignment | Candidate value for hybrid models |
    | `kv cache group sizes` | Block size of each KV group | Take the `mla_attention` / `full_attention` main group |
    | `kv lcm block sizes` | Inter-group LCM for scheduling | No; do not write the LCM or a non-main group into the Conductor |

    For a single attention type (standard MLA / GQA / SFA), the main group is usually equal to `--block-size`. Hybrid attention + linear/Mamba is scaled up by the hybrid cache manager according to mamba pages and may be much larger than 128, so the main group log must prevail.

    **Step 3: Use the Conductor `event_parsed` for final confirmation.** After briefly enabling trace, send a request clearly longer than the candidate block:

    ```bash
    # Enable only for troubleshooting; under K8s, change the RUST_LOG environment variable of the KV Conductor container and restart the Pod
    RUST_LOG=info,kv_conductor=trace python -m motor.kv_conductor
    ```

    ```bash
    kubectl -n <namespace> logs <kv-conductor-pod> --tail=300000 | \
      grep -E "event_parsed|block_size_mismatch" | tail -50
    ```

    Take the `block_size` whose `spec_kind` is the main attention group. A small number of non-main-group `block_size_mismatch` events is allowed; a persistent mismatch of the same main group indicates an incorrect value, so return to Step 2.

    **Step 4: Write the top-level configuration and re-verify.** `kv_conductor_config` is at the **top level** of `user_config.json`, not inside `scheduler_config`. The `512` below is only a placeholder and must be replaced with the main group value read in Step 3:

    ```json
    {
      "kv_conductor_config": {
        "block_size": 512
      }
    }
    ```

    After restarting the Coordinator / KV Conductor, send the same long prefix twice consecutively; the second `scheduled` should show `policy=kv_cache_affinity` and `matched > 0`, and the main group `block_size_mismatch` no longer increases.

3. Deploy the service.

    ```bash
    cd examples/deployer
    # PD disaggregation
    python deploy.py --config_dir ../../model_configs/vllm

    # PD aggregation uses its own configuration directory
    python deploy.py --config_dir ../../model_configs/vllm/pd_hybrid
    ```

    If the command reports that the Inference TLS or API Key security precheck fails, see [Deployment Security Precheck](../../deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when the existing configuration needs to be retained in an isolated test environment can you append `--skip-check` to the end of the original command.

    When the deployment command is executed, the logs show `all deploy end.` and `Deploy complete.`.

    After deployment, check registration, cache hits, and the actual Endpoint selection as described in [Verifying the Feature](#verifying-the-feature).

### Verifying the Feature

Run the following commands in an environment that can access the service, and replace the namespace and address with actual values:

```bash
NAMESPACE=mindie-motor
CONDUCTOR_URL=http://kv-conductor:13333
kubectl -n "$NAMESPACE" get pods,services -o wide
curl --fail "$CONDUCTOR_URL/health"
curl --fail "$CONDUCTOR_URL/workers"
```

Perform the acceptance check in the following order:

1. **Registration**: `/workers` should contain every target P/U DP; in pooling scenarios, the corresponding pool should also be present. The actual Coordinator logs include `HBM DP registered`, `Pool registered`, and `YuanRong node pool registered`; the KV Conductor log is `worker registered`.
2. **Events**: After sending inference requests, check event reception and parsing, and confirm that there is no persistent `block_size_mismatch`, subscription connection, or parsing error. CPU/Disk hits also require the two-stage events of engine offload and backend storage confirmation.
3. **Hits**: Repeatedly send requests that use the same model and the same template and whose prefix is longer than one block; after the cache events become visible, check the coverage of each DP in `conductor query response`. Do not use requests shorter than one block for hit acceptance.
4. **Final endpoint selection**: Correlate the `scheduled` log of the request, and check `policy`, `matched`, `hbm/cpu/disk`, `instance/endpoint`, and `repicked`. When `policy=load_balance`, interpret the result together with the threshold and the fallback reason.
5. **Performance and recovery**: After the hit check passes, compare throughput and TTFT/tail latency under the same load; if recovery capability is required, separately verify the registration of each DP / pool and the hit recovery after a KV Conductor restart in a test environment.

<a id="pool-affinity"></a>

### Advanced Configuration: Pooling Affinity (CPU/Disk)

First complete the storage pool and Store Connector configuration according to the [KV pooling deployment guide](kv_cache_store/README.md) of the selected backend, and confirm that the KV can be written and read, then apply the configuration in this section. After `kv_cache_store_config` is enabled, you must also connect both **engine offload events** and **storage backend confirmation events** so that the KV Conductor can build the CPU/Disk index. Keep the HBM event configuration and the affinity scheduling switch described above.

#### MemCache: Enabling CPU Affinity on a vLLM PD Disaggregation Deployment

<a id="memcache-l2-checklist"></a>

##### Minimal Configuration Checklist for PD Disaggregation + MemCache Shared-Pool L2 Affinity

To enable PD disaggregation + MemCache shared-pool L2 affinity scheduling, **all of the following three files must be checked together** (missing any one of them results in empty pool writes or `cpu_blocks=0`). Before that, confirm that the basic pooling configuration of `kv_cache_store_config` and `MultiConnector` (including `AscendStoreConnector`) has been completed according to [MemCache Backend Feature](kv_cache_store/memcache.md), and that `kv-events-config` is retained in the `engine_config` of Prefill (and also of Decode when multiple rounds of Decode offload need to be captured):

1. **`user_config.json` (incrementally merged into the existing configuration)**

    ```json
    {
      "motor_coordinator_config": {
        "scheduler_config": {
          "prefill_scheduler_type": "kv_cache_affinity",
          "kv_affinity": {
            "w_cpu_remote": 0.5
          }
        }
      },
      "kv_conductor_config": {
        "http_server_port": 13333,
        "store_backend": "Memcache",
        "pool_endpoint": "tcp://*:5557",
        "block_size": 128,
        "global_hit": true
      }
    }
    ```

    >[!WARNING] Note
    >- `kv_conductor_config.store_backend` and `pool_endpoint` **must be explicitly filled in at the same time**: when `store_backend` is left empty, the Coordinator defaults to `Mooncake`; if only `pool_endpoint` is configured, it is registered as `mooncake-pool` (`backend=Mooncake`), which makes the backend identifier in `/workers` and the logs inconsistent and affects observability and troubleshooting. If `pool_endpoint` is also missing (or `KVS_MASTER_SERVICE` is not injected), `No pool_endpoint for Mooncake, skipping pool registration` is printed and central pool registration is skipped, so `cpu_blocks` stays `0`.
    >- `5557` is an example broadcast port and must be consistent with `kv_events_endpoint` of the MetaService and the port exposed by the K8s Service; `*` is automatically replaced by `KVS_MASTER_SERVICE` during deployment (for an external storage pool, enter the domain name or IP that the KV Conductor can access). Do not enter the read/write port of the storage service.
    >- `block_size: 128` applies to common 128-granularity models; for DeepSeek-V4 and hybrid KV models, first check [Table 4](#model-block-size).

2. **`examples/deployer/startup/roles/kv_store_backends/memcache/memcache_meta_service.py` (enable MetaService KV event broadcast)**

    Uncomment the four lines of `kv_events_*` configuration in the script (the `memcache_hybrid` used must be ≥ v1.2.0), and fill in the model name and block granularity according to the actual service:

    ```python
    config.kv_events_enable = True
    config.kv_events_endpoint = f"tcp://{_format_address(pod_ip, 5557)}"
    config.kv_events_model_name = "<served_model_name>"
    config.kv_events_block_size = 128
    ```

    >[!IMPORTANT] Important
    >`config.kv_events_model_name` **must exactly match the `served_model_name` (model service name) registered by the engine**; do not fill in the weight directory path (`engine_config.model` / `kv_conductor_config.model_path`). `config.kv_events_block_size` must be consistent with `kv_conductor_config.block_size`. For details, see [KV events configuration of MemCache](kv_cache_store/memcache.md#kv-events-affinity).

3. **`examples/deployer/startup/roles/kv_store_backends/memcache/mmc-local-standalone.conf` (configure the actual DRAM capacity and communication protocol)**

    In the repository template, `ock.mmc.local_service.dram.size` defaults to `0GB`; if it is not modified, the LocalService does not allocate DRAM and no prefix can be pooled. Change it to the actual available DRAM capacity of the node (for example, `64GB`), and set `ock.mmc.local_service.protocol` according to the hardware platform (Atlas 800I A3 super-node server: `device_sdma`; Atlas 800I A2 inference server: `device_rdma`; Ascend 950PR series Device UB: `device_urma`):

    ```ini
    ## Select the protocol by hardware platform: Atlas 800I A3 = device_sdma, Atlas 800I A2 = device_rdma, Ascend 950PR series Device UB = device_urma
    ock.mmc.local_service.protocol = device_sdma
    ## The template default of 0GB does not allocate DRAM; change it to the actual available capacity (comments must be on their own lines, never at the end of a value line)
    ock.mmc.local_service.dram.size = 64GB
    ```

    >[!NOTE] Note
    >- The above is the `standalone` mode configuration (in this case `mmc-local-inprocess.conf` keeps `dram.size = 0GB`); if you use `inprocess` mode, adjust `dram.size` and `protocol` in `mmc-local-inprocess.conf` instead. See [MemCache Backend Feature](kv_cache_store/memcache.md) for details.
    >- `ock.mmc.local_service.backend_id` is automatically replaced with the Pod IP of this node by the startup script during deployment, so no manual modification is required. The currently matched official vLLM-Ascend (0.30.0 / 0.32.0+) supports event forwarding of sub-Connectors under MultiConnector (`vllm_ascend 0.30.0` + DeepSeek-V4 special limitations, see [MemCache FAQ](kv_cache_store/memcache.md#vllm-ascend-030-deepseek-v4-cpu-zero)).
    >- After modifying `memcache_meta_service.py` / `mmc-local-*.conf` of an existing service, run `python3 deploy.py --config_dir <config directory> --update_config` to synchronize the ConfigMap and restart the `kv_store` and engine Pods, then verify according to [3-step quick self-check and log interpretation after deployment](#pool-affinity-self-check) below.

#### Mooncake / YuanRong: Motor Configuration When Event Sources Already Exist

The following describes the Motor access configuration; before applying it, confirm that the backend and the engine already provide events on both sides that are compatible with the KV Conductor. The installation and startup methods of the event publishing service of each backend are subject to the version actually in use.

| Backend | Configuration merged into the top-level `kv_conductor_config` | To confirm before deployment |
|------|-----------------------------------------|--------------|
| Mooncake | `store_backend: "Mooncake"`; `pool_endpoint` takes the actual ZMQ event broadcast address of the central pool | The [Mooncake deployment document](kv_cache_store/mooncake.md) currently covers mainly the storage service and does not yet provide complete steps for enabling event publishing; confirm the event publishing capability, the address, and the model/block granularity first |
| YuanRong | `store_backend: "YuanRong"`; `cpu_endpoint` / `disk_endpoint` take `tcp://*:<corresponding medium event port>` respectively | Node-level event addresses use the node IP and the base port, without adding the DP rank. Explicitly configure the actual event addresses to avoid falling back to the HBM port; the [backend deployment document](kv_cache_store/yuanrong.md) is still to be completed |

The above configuration subscribes to existing event sources and does not enable broadcast on behalf of the backend. For the detailed conventions on access and event formats, see [KV Conductor Design](../../../../zh/design/kv_conductor.md).

#### Optional Configuration When Disk Participates in Scoring

Adjust `w_disk` only after Disk storage is actually enabled, Disk events are available, and query hits have been verified. By default, `w_disk=0`, so Disk hits are not counted in the affinity score; if they need to be counted, merge the following into `motor_coordinator_config.scheduler_config`, for example:

```json
{
  "motor_coordinator_config": {
    "scheduler_config": {
      "kv_affinity": {
        "w_disk": 1.0
      }
    }
  }
}
```

`1.0` is used only to demonstrate how to enable Disk scoring; adjust the actual value based on the read cost and performance verification. Changing the weights does not enable Disk storage or supply missing events.

<a id="global-pool-hit"></a>

#### Global Pool Hits and Remote Weights

In a shared-pool deployment, the engine can pull a prefix from any node in the pool, and the Conductor returns two kinds of results at the same time:

- **Local hits**: `cpu_blocks` / `disk_blocks`. When `global_hit=false`, it indicates the number of blocks that this node holds contiguously starting from block 0 (or from the breakpoint of the upper tier). When `global_hit=true`, it indicates the actual number of blocks really stored on this node within the valid contiguous prefix of the shared pool `[npu_end, cpu_global_end)` (and the Disk-corresponding `[max(npu_end, cpu_global_end), disk_global_end)`, while retaining the locally contiguous Disk blocks of this node that are located before `cpu_global_end`) (even under multi-node `random` allocation, the non-contiguous blocks actually stored on this node can be counted, and it is strictly truncated at the break of the whole pool). When the remote weight of a medium is `0` (`w_cpu_remote=0` or `w_disk_remote=0`), the Coordinator scoring automatically converges the local block count of that medium back to the strict local contiguous form (`min(cpu_blocks, max(0, cpu_end - npu_end))` / `min(disk_blocks, max(0, disk_end - max(npu_end, cpu_end)))`), ensuring that node-isolated storage (such as local SSD) or pure observation mode is not affected by scattered blocks.
- **Global hits**: instance-level and per-DP `cpu_global_hit` / `disk_global_hit`, indicating the range that the entire shared pool can cover contiguously (which can be stitched across nodes). When deriving the remote block count, the Coordinator is constrained by both the local farthest contiguous endpoint `local_end = max(npu_end, cpu_end, disk_end)` and the already-counted local blocks, avoiding double counting and avoiding the local contiguous Disk blocks located before `cpu_global_end` incorrectly offsetting the remote Disk blocks:

```text
cpu_global_end      = npu_end + cpu_global_hit
disk_global_end     = max(npu_end, cpu_global_end) + disk_global_hit
local_disk_below_cg = min(disk_blocks, max(0, min(disk_end, cpu_global_end) - max(npu_end, cpu_end)))
cpu_remote  = min(max(0, cpu_global_end - local_end),
                  max(0, cpu_global_hit - cpu_blocks),
                  max(0, cpu_global_end - (npu_end + cpu_blocks + local_disk_below_cg)))
disk_remote = min(max(0, disk_global_end - max(local_end, cpu_global_end)),
                  max(0, disk_global_end - (npu_end + cpu_blocks + disk_blocks + cpu_remote)))
```

Global hits are disabled by default (`kv_conductor_config.global_hit=false`), and the default query does not perform a global walk. To use shared-pool remote scoring, explicitly set `global_hit=true` and configure positive `w_cpu_remote` / `w_disk_remote` at the same time; the global fields in the response then take effect. If `global_hit=false` appears together with any positive remote weight, configuration validation reports an error to avoid silently degrading to pure local scoring.

By default, `w_cpu_remote=0` and `w_disk_remote=0`, and global hits appear only in `conductor query response` and do not participate in scoring. After confirming that all nodes of the same service can access the same pooling backend, enable cross-node hits by medium as follows:

```json
{
  "motor_coordinator_config": {
    "scheduler_config": {
      "kv_affinity": {
        "w_cpu_remote": 0.5,
        "w_disk_remote": 0.0
      }
    }
  }
}
```

- The weight is a discount relative to local reuse: `1.0` means remote pulling is equivalent to local reuse, and `0` means it is not counted; it is recommended to verify with around `0.5` first, then adjust based on cross-node bandwidth and tail latency.
- Remote weights also participate in `hit_rate_threshold` and the `matched` of the final `scheduled`; when positive `w_cpu_remote` / `w_disk_remote` are configured, the `cpu/disk` hit coverage in the `scheduled` log also reflects `cpu_global_hit` / `disk_global_hit`, making it easy to observe the cross-node shared-pool gains.
- For large-scale PD clusters (512~2,048 DP) that register P/D/U uniformly, each ZMQ SUB subscription consumes about ~3 file descriptors; it is recommended to set `ulimit -n` to `>= 16384` in the `kv-conductor` container or systemd environment.
- Enable it only after confirming that the shared pool is reachable from all nodes. Node-isolated pools (for example, a local SSD that cannot be read across nodes) should keep remote weights at 0, or enable only the CPU remote weight and keep `w_disk_remote=0`.
- Global hits come from the event index and do not query the real-time reachability of the pool; leases, evictions, and network faults can still cause deviations.
- **Rolling upgrade order**: with the default `global_hit=false`, Coordinator and KV Conductor can be upgraded independently in any order; if `global_hit=true` is already enabled, upgrade (or synchronize the upgrade of) Coordinator before KV Conductor, to avoid the old Coordinator temporarily double-counting the scattered local blocks and remote blocks returned by the new Conductor.

<a id="pool-affinity-validation"></a>

#### Pooling Acceptance

<a id="pool-affinity-self-check"></a>

##### 3-Step Quick Self-Check and Log Interpretation After Deployment

1. **Check the Coordinator registration logs**
   - In the Coordinator logs, confirm that `Pool registered: backend=Memcache` and the `HBM DP registered` of each P/D/U instance appear at the same time (in the YuanRong scenario, `YuanRong node pool registered`), and that `GET /workers` shows `memcache-pool` and all P/D/U DPs.
   - If `re_register_interval_sec` is enabled (for example, `30`), the Coordinator prints `re_register_kv_instances started.` every 30 seconds, which is a **normal periodic reconciliation check**, not a disconnection or error.
   - If `No pool_endpoint for Mooncake, skipping pool registration` appears, it means `pool_endpoint` is not configured (or `KVS_MASTER_SERVICE` is not injected) while `kv_conductor_config.store_backend` is left empty and logged as the default `Mooncake`; if only `Pool registered: backend=Mooncake` appears instead of `backend=Memcache`, it means `store_backend: "Memcache"` is missing.

2. **Interpret the `conductor query response` logs (`local_first` vs. multi-node `random`)**
   - Construct a request whose **prefix is not covered by HBM (or has been evicted) but is still retained in the DRAM pool**, and check `cpu_blocks` and `cpu_global_hit` of `conductor query response` in the Coordinator logs (when the hit comes entirely from HBM, `cpu_blocks` being 0 is an expected mutually exclusive split and cannot be used to judge pooling failure):
     - **`local_first` allocation mode**: new prefixes are written to a single node in a concentrated manner; the writing node usually shows `cpu_blocks == cpu_global_hit`, while other nodes without the data show `cpu_blocks == 0` and `cpu_global_hit > 0`.
     - **Multi-node `random` allocation mode**: after `global_hit=true` is enabled, within the valid contiguous prefix `[npu_end, cpu_global_end)` of the whole pool, the KV Conductor counts the **actual number of blocks really stored on each node** and fills it into `cpu_blocks` (even if block 0 falls on another node and leads to `cpu_end == 0`, it is not truncated to 0). When a single replica is spread out and all nodes have the same `npu_end` (for example, `npu_end=0`), the local proportion of each node satisfies **`sum(cpu_blocks of all nodes) == cpu_global_hit`** (with multiple replicas the sum may be greater than `cpu_global_hit`), and the Coordinator preferentially routes to the node with the higher local DRAM proportion.

3. **Verify pool ingestion and index metrics with two `curl` commands**
   - Check the MemCache MetaService pool capacity (default `metrics_port` is `50090`), and after sending a long-prefix request, confirm `used_bytes > 0` (if it is 0, focus on whether `dram.size` in `mmc-local-*.conf` is still `0GB`):

     ```bash
     curl --fail "http://<kv-store-service>:50090/api/v1/capacity/segment_remaining"
     ```

   - Check the KV Conductor Prometheus `/metrics` (default port `13333`) and confirm that both `kv_conductor_events_total{source="zmq_pool",status="applied"}` and `kv_conductor_index_blocks{tier="cpu"}` are greater than `0`:

     ```bash
     curl -s --fail "http://<kv-conductor-service>:13333/metrics" | \
       grep -E 'kv_conductor_events_total\{source="zmq_pool"|kv_conductor_index_blocks\{tier="cpu"'
     ```

   - If `source="zmq_pool"` increases but `tier="cpu"` always stays `0`, it indicates that engine offload events are missing or the model names/block granularity on both sides are inconsistent; troubleshoot according to [FAQ](#cpu-disk-zero) and [MemCache FAQ](kv_cache_store/memcache.md#faq).

Finally, correlate the `scheduled` log of the related request, and check `policy`, `matched`, `hbm/cpu/disk`, and the selected Endpoint; an index hit still needs to be confirmed as actual KV reuse through engine-side metrics.

## Tuning Suggestions

| Goal | Adjustment Direction and Boundary |
|------|----------------|
| Initial configuration | Use the default `unified` and the default weights, and first confirm that the index, tokenization, and registration are correct. |
| Strengthen the load influence | Increase `load_weight` while monitoring cache reuse, throughput, and tail latency. |
| Strengthen the affinity preference | Decrease `load_weight`; a value of 0 makes the overall score ignore the load, which may concentrate hot spots and cannot guarantee optimal throughput. |
| Fall back at low hit rates | Set a positive `hit_rate_threshold`; choose the threshold based on the weighted hit rate, and verify the boundary case where the value equals the threshold. |
| Limit the load range of the initial selection | Use `load_gated` with an appropriate N, and take its concurrent re-selection behavior into account. |
| Distinguish cache media | Adjust the medium weights; with the default `w_disk=0`, Disk coverage still appears in the raw query results. |
| Shared-pool cross-node reuse | After confirming that all nodes can access the same pool, increase `w_cpu_remote` / `w_disk_remote`; `1.0` means remote is equivalent to local, and an excessively high value weakens local affinity, so verify it together with cross-node bandwidth. |

## FAQs

<a id="deepseek-v4"></a>

### block_size Mismatch Between DeepSeek-V4 and Hybrid KV Cache Models

**Symptom**

When `kv_conductor_config.block_size` is inconsistent with the event granularity of the main attention group, the received `BlockStored` events are dropped for the reason `block_size_mismatch`, resulting in an incomplete cache index or requests failing to obtain affinity hits.

**Solution**

1. First check whether [Table 4](#model-block-size) already has a recommended value for the corresponding model; for models not covered by the table or hybrid KV models, follow the [confirmation steps for models not covered by the table](#confirm-block-size), and use the engine logs and `event_parsed` under `RUST_LOG=info,kv_conductor=trace` to check the main group `block_size` / `spec_kind`.
2. Use the event granularity of the main attention group (such as `mla_attention` / `full_attention`) as the reference to confirm the actual `block_size`; it is not necessarily equal to the engine `--block-size`. Hybrid attention + linear/Mamba models are also aligned and scaled up by the hybrid cache manager, so it cannot be derived only from `--block-size`.
3. Modify the configuration according to the actual event granularity of the main group. For example, when the actual granularity is 512, merge the following increment into the existing configuration; 512 is not a fixed value for all deployments.

    ```json
    {
      "kv_conductor_config": {
        "block_size": 512
      }
    }
    ```

4. After applying the configuration as described in [Usage Example](#usage-example), check event reception and affinity hits as described in [Verifying the Feature](#verifying-the-feature).
5. After DCP, PCP, `--kv-cache-dtype mxfp8`, or the engine version changes, re-check the event granularity: DCP and mxfp8 change the main group granularity, while PCP does not; do not rely only on automatic derivation from the engine page size.

### The Service Is Normal but There Is Never an Affinity Hit

**Symptom**

Basic inference requests can be completed, but after repeatedly sending long-prefix requests, no cache hit or affinity scheduling is observed.

**Solution**

1. Check whether `prefill_scheduler_type` is `kv_cache_affinity`, whether P/U event publishing is enabled, and whether `kv_conductor_config.conductor_service` points to a reachable KV Conductor.
2. Check whether the Coordinator can load the tokenizer in the model directory and whether the template is consistent with that of the engine, and confirm that the actual number of tokens in the request is not less than one `block_size`.
3. Confirm in `/workers` that the target instances and DPs are registered, and check the event ports, the event granularity of the main attention group, and whether the model ID in the query is consistent with the registered value.
4. If the KV Conductor already returns raw hits but the actual result is `policy=load_balance`, check the medium weights and `hit_rate_threshold`. With the default `w_disk=0`, the threshold comparison requires the weighted hit rate to be strictly greater than the threshold.

If basic inference itself or the P/D transfer is abnormal, first troubleshoot according to the corresponding [vLLM PD deployment](../../deployment/README.md#k8s-pd-disaggregation) or [SGLang PD deployment](../../deployment/README.md#k8s-pd-disaggregation-sglang) guide. For the vLLM PD Connector that uses `kv_transfer_config`, check whether `kv_role` is consistent with the P/D role and the Connector requirements, and check the allocation and connectivity of `kv_port`.

### Coordinator Cannot Query the KV Conductor

**Symptom**

KV Conductor connection or query errors appear in the Coordinator log, and requests fall back to load balancing.

**Solution**

1. Check `conductor_service`, `http_server_port`, and the service status, and confirm that the Coordinator can access `/health` of the KV Conductor.
2. When a new Coordinator interworks with an old KV Conductor that supports only JSON, set `kv_conductor_config.query_encoding` to `json`. Do not write this field under the old `prefill_kv_event_config`.
3. If the log shows that the query circuit breaker is triggered, fix the connection or query error, wait for the 30-second cooldown window to end, and then check whether subsequent queries recover.

<a id="cpu-disk-zero"></a>

### HBM Hits Are Normal but CPU/Disk Is Always Zero

**Symptom**

The KV Conductor query already has HBM hits, but in requests expected to use the CPU/Disk cache, no hits on the corresponding medium are observed.

**Solution**

1. Check `store_backend` and the pool / medium event port configuration, and confirm that the corresponding service has started and completed registration.
2. Confirm that both engine offload events and backend storage confirmation events have reached the KV Conductor.
3. YuanRong CPU/Disk uses the node base port without adding `dp_rank`; check the node IP, the model ID, and the target DP.
4. If local `cpu_blocks` / `disk_blocks` are zero but instance-level or DP-level `cpu_global_hit` / `disk_global_hit` are non-zero, the prefix exists only on other nodes of the shared pool; after confirming that all nodes can access the same pool, enable `w_cpu_remote` / `w_disk_remote` as described in [Global Pool Hits and Remote Weights](#global-pool-hit).
5. If all events are present but there are still no hits, refer to the [cross-medium matching description](../../../../zh/design/kv_conductor.md) to check whether the prefix is contiguous, whether the continued lookup belongs to the same `(instance_id, dp_rank)`, and whether the global walk is truncated by a missing edge.
