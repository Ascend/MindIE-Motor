# Qwen3.8-Flash-Next Example Configurations

Each directory contains a pair of `user_config.json` and `env.json` for PD disaggregation. The default directory follows section 5.5 (MemCache pooling) of the vLLM Ascend v0.35.0rc tutorial, and `long_context` follows section 5.4 (long context). The tutorial uses v0.35.0rc1. The long-context example originally used Mooncake only; Motor keeps MemCache on top of it.

## Selecting a Configuration

A2 and A3 correspond to the Atlas 800I A2 inference server and the Atlas 800I A3 SuperPoD server respectively, and A5 corresponds to the Ascend 950PR&950DT products. Parallelism is arranged as TP x PP x DP. The last column lists `max-model-len`, `max-num-seqs`, and `max-num-batched-tokens` in order, with the same values for P and D.

| Directory | Weights (ModelScope ID) | Prefill / Decode | P / D card count | Context / sequences / batch tokens |
| --- | --- | --- | --- | --- |
| A2 | Eco-Tech/Qwen3.8-Flash-Next-w4a8 | 4x2x1 / 2x1x4 | 8 / 8 | 141312 / 32 / 8192 |
| A3 | Eco-Tech/Qwen3.8-Flash-Next-w4a8c8 | 2x4x1 / 2x1x4 | 8 / 8 | 143360 / 32 / 8192 |
| A5 | Eco-Tech/Qwen3.8-Flash-Next-w4a8c8-mxfp | 2x1x2 / 2x1x2 | 4 / 4 | 141312 / 128 / 8192 |
| long_context/A2 | Eco-Tech/Qwen3.8-Flash-Next-w4a8 | 2x4x1 / 2x1x4 | 8 / 8 | 1010000 / 32 / 8192 |
| long_context/A3 | Eco-Tech/Qwen3.8-Flash-Next-w4a8 | 2x4x1 / 2x1x4 | 8 / 8 | 1010000 / 32 / 8192 |
| long_context/A5 | Eco-Tech/Qwen3.8-Flash-Next-w4a8-mxfp | 2x1x2 / 2x1x2 | 4 / 4 | 1010000 / 64 / 4096 |

- The default A3 uses a prefix matching granularity of 128. The default A5 uses MXFP8 KV caching with a block size of 1792 tokens, skips KV quantization for layer 48, and uses 2 MTP draft tokens. The other five configurations use 3 draft tokens.
- When switching to long context, A3 and A5 require switching both the weights and the configuration files. Both sides must keep `VLLM_ALLOW_LONG_MAX_MODEL_LEN=1`, `max-model-len=1010000`, and the complete YaRN configuration (original length 262144, factor 4). The sum of the input and maximum output token counts must not exceed 1010000.
- All configurations enable prefix caching. v0.35.0rc1 derives the Mamba cache mode from the prefix caching settings; after startup, check `mamba_cache_mode=align`. The deprecated `--mamba-cache-mode` is no longer passed.

## Pre-Deployment Preparation

1. Fill in `motor_deploy_config.image_name`, `weight_mount_path`, and the `model` of the engines on both sides. P and D must load the same weights, and the service name follows the `served_model_name` of the selected configuration. Configure tool calling and inference parsers on both sides as needed.
2. The image must initialize CANN, ATB, custom operators, and dynamic library paths. Confirm that `import vllm, vllm_ascend, mooncake, memcache_hybrid, memfabric_hybrid` succeeds. MemCache and MemFabric both require a compatible version 1.3.0 or later, consistent within the resource pool.
3. The A2 Prefill pooling requires HDK 25.5.1 or later. A3 HCCS requires the Lingqu computing network 1.5 or later. A5 requires a URMA environment; set `ulimit -l unlimited` and `ulimit -s 65536` in the service shell.
4. Clear conflicting settings in the external environment. A2 and A3 do not set `VLLM_PP_LAYER_PARTITION`. A2 clears Fabric-related variables. A3 and A5 clear `HCCL_INTRA_ROCE_ENABLE` and `ASCEND_GLOBAL_RESOURCE_CONFIG`; only the default A3 Prefill sets `HCCL_BUFFSIZE_EP`. A3 clears `ASCEND_LOCAL_COMM_RES`; both A5 configurations keep `ASCEND_LOCAL_COMM_RES={"version":"1.3"}` for MemCache. Do not set `VLLM_USE_FASTOKENS` when using ModelScope.
5. The host IP, NICs, device visibility, and the service and DP RPC ports are managed by Motor; set the proxy bypass rules according to the actual network. These configurations do not enable the tutorial's `VLLM_SERVER_DEV_MODE` debugging.

## Motor Cache Pool Adaptation

- The Prefill and Decode of all six configurations use `MultiConnector`. The first sub-connector, `MooncakeConnectorV2`, handles P-to-D transfer, and the second sub-connector, `AscendStoreConnector`, integrates MemCache.
- With vLLM Ascend v0.35.0rc1, enabling MemCache on the A2 and A3 Decode nodes requires [HDK 26.1.0 or later](https://github.com/vllm-project/vllm-ascend/blob/v0.35.0rc1/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L462-L471). Check the `Version` field of `/usr/local/Ascend/driver/version.info` in the Decode container.
- By default, A3 and A5 enable per-layer transfer for Mooncake on both sides, and AscendStore enables per-layer writes only on Prefill. The default A2 and all long-context configurations use non-per-layer transfer. When changing the parallelism, update the `prefill` and `decode` declarations of Mooncake on both sides and the deployed card counts accordingly.
- Motor starts MetaService, with the RPC and ConfigStore ports at 50088 and 50089. The startup script replaces `mindie-motor-kvs-master` in the LocalService configuration with the actual address. No extra proxy or MetaService from the tutorial is needed. The eviction policy is managed by the MetaService configuration of Motor.
- Set the protocol and DRAM capacity through the deployer's [inprocess template](../../../../examples/deployer/startup/roles/kv_store_backends/memcache/mmc-local-inprocess.conf) and [standalone template](../../../../examples/deployer/startup/roles/kv_store_backends/memcache/mmc-local-standalone.conf). During deployment, the templates are synchronized to `/usr/local/Ascend/Motor/conf/` in the container. SSD is disabled by default; keep `ock.mmc.local_service.storage.enabled=false` and leave `ubsio.disk.path` empty. For details, see the [Motor MemCache guide](../../../../docs/zh/user_guide/features/inference_scheduling/kv_cache_store/memcache.md).

| Machine model | LocalService mode | Protocol | DRAM capacity |
| --- | --- | --- | --- |
| Atlas 800I A2 inference server | inprocess | device_rdma | A separate budget per worker; 10GB is an example starting point |
| Atlas 800I A3 SuperPoD server | standalone | device_sdma | NodeManager starts an independent service; the capacity is set in the standalone template, and the worker's inprocess template stays at 0GB |
| Ascend 950PR&950DT products | inprocess | device_urma | A separate budget per worker; 10GB is an example starting point |

If A5 uses a dedicated Device UB pool, switch to standalone mode, where an independent LocalService provides the DRAM and each worker contributes 0GB. The host memory budget must also cover Engram CPU offloading, vLLM, the operating system, and shared memory. The `dshm_size` of A2 and A3 is 128Gi, and that of A5 is 500Gi.

## Post-Deployment Verification

Verify the parallelism, model length, and cache mode in the P/D startup logs. Check that MemCache is successfully initialized on both sides. Use repeated-prefix and multi-prefix requests to check first-time writes, external DRAM hits, and cross-P/D generation. For long context, also verify requests beyond the original 256K window and `usage.prompt_tokens`. After changing the LocalService mode or configuration files, redeploy the engines; running `--update_config` alone does not take effect.
