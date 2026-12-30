# Qwen3.8-Flash-Next 典配

每个目录包含一对用于 PD 分离的 `user_config.json` 和 `env.json`。默认目录参考 vLLM Ascend v0.35.0rc 教程的[第 5.5 节（MemCache 池化）](https://docs.vllm.ai/projects/ascend/zh-cn/v0.35.0rc/tutorials/models/Qwen3.8-Flash-Next.html#55-memcache-kv-pd)，`long_context` 参考[第 5.4 节（长上下文）](https://docs.vllm.ai/projects/ascend/zh-cn/v0.35.0rc/tutorials/models/Qwen3.8-Flash-Next.html#54-pd)。教程使用 v0.35.0rc1。长上下文示例原本只使用 Mooncake，Motor 在此基础上保留 MemCache。

## 选择配置

A2、A3 分别对应 Atlas 800I A2推理服务器、Atlas 800I A3超节点服务器，A5 对应 Ascend 950PR&950DT系列产品。并行度按 TP × PP × DP 排列。最后一列依次为 `max-model-len`、`max-num-seqs`、`max-num-batched-tokens`，P 和 D 取值相同。

| 目录 | 权重（ModelScope ID） | Prefill / Decode | P / D 卡数 | 上下文 / 序列 / 批 token |
| --- | --- | --- | --- | --- |
| A2 | Eco-Tech/Qwen3.8-Flash-Next-w4a8 | 4×2×1 / 2×1×4 | 8 / 8 | 141312 / 32 / 8192 |
| A3 | Eco-Tech/Qwen3.8-Flash-Next-w4a8c8 | 2×4×1 / 2×1×4 | 8 / 8 | 143360 / 32 / 8192 |
| A5 | Eco-Tech/Qwen3.8-Flash-Next-w4a8c8-mxfp | 2×1×2 / 2×1×2 | 4 / 4 | 141312 / 128 / 8192 |
| long_context/A2 | Eco-Tech/Qwen3.8-Flash-Next-w4a8 | 2×4×1 / 2×1×4 | 8 / 8 | 1010000 / 32 / 8192 |
| long_context/A3 | Eco-Tech/Qwen3.8-Flash-Next-w4a8 | 2×4×1 / 2×1×4 | 8 / 8 | 1010000 / 32 / 8192 |
| long_context/A5 | Eco-Tech/Qwen3.8-Flash-Next-w4a8-mxfp | 2×1×2 / 2×1×2 | 4 / 4 | 1010000 / 64 / 4096 |

- 默认 A3 的前缀匹配粒度为 128。默认 A5 使用 MXFP8 KV 缓存、1792 token 的块大小，跳过第 48 层的 KV 量化，并使用 2 个 MTP 草稿 token。其余五套使用 3 个草稿 token。
- 切换到长上下文时，A3、A5 需要同时切换权重和配置文件。两侧都要保留 `VLLM_ALLOW_LONG_MAX_MODEL_LEN=1`、`max-model-len=1010000` 和完整的 YaRN 配置（原始长度 262144，倍率 4）。输入和最大输出 token 数之和不得超过 1010000。
- 所有配置均开启前缀缓存。v0.35.0rc1 根据前缀缓存设置推导 Mamba 缓存模式，启动后检查 `mamba_cache_mode=align`。不再传入已弃用的 `--mamba-cache-mode`。

## 部署前准备

1. 填写 `motor_deploy_config.image_name`、`weight_mount_path` 和两侧引擎的 `model`。P、D 必须加载同一份权重，服务名以所选配置的 `served_model_name` 为准。按需在两侧同时配置工具调用和推理解析器。
2. 镜像中需初始化 CANN、ATB、自定义算子和动态库路径。确认 `import vllm, vllm_ascend, mooncake, memcache_hybrid, memfabric_hybrid` 成功。MemCache 与 MemFabric 均需兼容的 1.3.0 或更高版本，资源池内保持一致。
3. A2 的 Prefill 池化需要 HDK 25.5.1 或以上版本。A3 HCCS 需要灵衢计算网络 1.5 或以上版本。A5 准备 URMA 环境，在服务 shell 设置 `ulimit -l unlimited` 和 `ulimit -s 65536`。
4. 清除外部环境中冲突的设置。A2、A3 不设置 `VLLM_PP_LAYER_PARTITION`。A2 清除 Fabric 相关变量。A3、A5 清除 `HCCL_INTRA_ROCE_ENABLE` 和 `ASCEND_GLOBAL_RESOURCE_CONFIG`，仅 A3 默认 Prefill 设置 `HCCL_BUFFSIZE_EP`。A3 清除 `ASCEND_LOCAL_COMM_RES`，A5 两套配置均为 MemCache 保留 `ASCEND_LOCAL_COMM_RES={"version":"1.3"}`。使用 ModelScope 时不设置 `VLLM_USE_FASTOKENS`。
5. 主机 IP、网卡、设备可见性、服务及 DP RPC 端口由 Motor 管理，代理绕过规则按实际网络设置。典配不启用教程调试用的 `VLLM_SERVER_DEV_MODE`。

## Motor 缓存池适配

- 六套配置的 Prefill 和 Decode 均使用 `MultiConnector`。第一个子连接器 `MooncakeConnectorV2` 负责 P 到 D 的传输，第二个子连接器 `AscendStoreConnector` 对接 MemCache。
- 使用 vLLM Ascend v0.35.0rc1 时，A2、A3 的 Decode 节点启用 MemCache 需要 [HDK 26.1.0 或以上版本](https://github.com/vllm-project/vllm-ascend/blob/v0.35.0rc1/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L462-L471)。可在 Decode 容器中检查 `/usr/local/Ascend/driver/version.info` 的 `Version` 字段。
- 默认 A3、A5 在两侧为 Mooncake 启用逐层传输，AscendStore 仅在 Prefill 开启逐层写入。默认 A2 和全部长上下文配置使用非逐层传输。修改并行度时，同步修改两侧 Mooncake 的 `prefill`、`decode` 声明及部署卡数。
- Motor 启动 MetaService，RPC 和 ConfigStore 端口分别为 50088、50089。启动脚本将 LocalService 配置中的 `mindie-motor-kvs-master` 替换为实际地址。无需另起教程中的代理或 MetaService。淘汰策略由 Motor 的 MetaService 配置管理。
- 通过 deployer 的 [inprocess 模板](../../../../examples/deployer/startup/roles/kv_store_backends/memcache/mmc-local-inprocess.conf) 和 [standalone 模板](../../../../examples/deployer/startup/roles/kv_store_backends/memcache/mmc-local-standalone.conf) 设置协议和 DRAM 容量。部署时模板同步到容器内的 `/usr/local/Ascend/Motor/conf/`。默认关闭 SSD，保持 `ock.mmc.local_service.storage.enabled=false`，`ubsio.disk.path` 留空。详见 [Motor MemCache 指导](../../../../docs/zh/user_guide/features/inference_scheduling/kv_cache_store/memcache.md)。

| 机型 | LocalService 模式 | 协议 | DRAM 容量 |
| --- | --- | --- | --- |
| Atlas 800I A2推理服务器 | inprocess | device_rdma | 每个 worker 单独预算，10GB 为示例起点 |
| Atlas 800I A3超节点服务器 | standalone | device_sdma | NodeManager 拉起独立服务，容量设在 standalone 模板，worker 的 inprocess 模板保持 0GB |
| Ascend 950PR&950DT系列产品 | inprocess | device_urma | 每个 worker 单独预算，10GB 为示例起点 |

A5 若使用 Device UB 独立池，切换到 standalone 模式，由独立 LocalService 提供 DRAM，各 worker 贡献 0GB。主机内存预算还需包括 Engram CPU 卸载、vLLM、操作系统和共享内存。A2、A3 的 `dshm_size` 为 128Gi，A5 为 500Gi。

## 部署后验证

核对 P/D 启动日志中的并行度、模型长度和缓存模式。检查两侧的 MemCache 是否均已成功初始化。用重复前缀及多前缀请求检查首次写入、外部 DRAM 命中和跨 P/D 生成。长上下文还要验证超出原始 256K 窗口的请求和 `usage.prompt_tokens`。更改 LocalService 模式或配置文件后重新部署引擎，仅执行 `--update_config` 无法生效。
