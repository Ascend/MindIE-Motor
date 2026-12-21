# Qwen3.8-Flash-Next 典配

配置参考 [Qwen3.8-Flash-Next 模型教程](https://docs.vllm.ai/projects/ascend/zh-cn/v0.32.0rc/tutorials/models/Qwen3.8-Flash-Next.html)，按 Motor 部署约定适配服务地址、端口和 LocalService 模式。

本目录提供Atlas 800I A2推理服务器/Atlas 800I A3超节点服务器/Ascend 950PR&950DT系列产品的 Qwen3.8-Flash-Next 模型典配，每个机型包含 PD 分离部署使用的 `user_config.json` 和 `env.json`。

| 目录 | 权重（ModelScope ID） | Prefill / Decode（TP×PP×DP） | P / D 卡数 | 最大上下文 / 序列数 / 批 token 数 |
| --- | --- | --- | --- | --- |
| A2 | `Eco-Tech/Qwen3.8-Flash-Next-w4a8` | 4×2×1 / 2×1×4 | 8 / 8 | 141312 / 32 / 8192 |
| A3 | `Eco-Tech/Qwen3.8-Flash-Next-w4a8` | 2×2×2 / 2×1×4 | 8 / 8 | 262144 / 32 / 8192 |
| A5（Ascend 950DT） | `Eco-Tech/Qwen3.8-Flash-Next-w4a8-mxfp` | 2×1×2 / 2×1×2 | 4 / 4 | 262144 / 64 / 4096 |

Atlas 800I A3超节点服务器使用教程中的 128K/1K 多前缀部署拓扑。Ascend 950PR&950DT系列产品的工具调用解析器为 `qwen3_coder`，P/D 的 `HCCL_BUFFSIZE` 均为 512。三个机型均保留教程的 Engram CPU offload、MTP 和图模式设置。

## 运行时要求

- MemCache 与 MemFabric 均要求兼容的 `>=1.3.0` 版本，资源池内的软件版本需一致。
- 在镜像中初始化 CANN/ATB、自定义算子以及 Mooncake、MemCache、MemFabric 和 Python 的动态库路径，确认 `import vllm, vllm_ascend, mooncake, memcache_hybrid, memfabric_hybrid` 成功。`env.json` 不固化依赖包的安装位置。
- 教程的Atlas 800I A2推理服务器池化环境使用 HDK 25.5.1 或以上版本；Atlas 800I A3超节点服务器 HCCS 需要灵衢计算网络 1.5 或以上版本。Ascend 950PR&950DT系列产品按教程准备 URMA 通信环境，在服务 shell 设置 `ulimit -l unlimited`、`ulimit -s 65536`。
- 启动前清理教程列出的冲突环境变量：Atlas 800I A2推理服务器/Atlas 800I A3超节点服务器不设置 `VLLM_PP_LAYER_PARTITION`；Atlas 800I A2推理服务器清理 Fabric 相关变量，Atlas 800I A3超节点服务器清理 `HCCL_INTRA_ROCE_ENABLE`、`ASCEND_GLOBAL_RESOURCE_CONFIG`、`ASCEND_LOCAL_COMM_RES`；Ascend 950PR&950DT系列产品清理 `HCCL_INTRA_ROCE_ENABLE`、`ASCEND_ENABLE_USE_FABRIC_MEM`、`ASCEND_GLOBAL_RESOURCE_CONFIG`，并保留本典配的 `ASCEND_LOCAL_COMM_RES={"version":"1.3"}`。代理绕过规则按实际服务网络设置。

## Motor 部署适配

1. 下载表中权重，填写 `motor_deploy_config.image_name`、`weight_mount_path` 和 P/D 引擎的 `model`。P/D 必须加载相同权重。
2. P/D 使用 `MultiConnector`，组合 `MooncakeConnectorV2` 传输和 `AscendStoreConnector` 缓存，`use_layerwise=false`。`kv_cache_store_config` 显式启用 `memcache`。Atlas 800I A2推理服务器设置 `local_service_mode=inprocess`。Atlas 800I A3超节点服务器和 Ascend 950PR&950DT 系列产品的典配均显式设置 `local_service_mode=standalone`，由 NodeManager 拉起独立 LocalService。Ascend 950PR&950DT 系列产品的常规和长上下文典配均使用 Device UB 纯 DRAM 池，每个计算节点最多运行一个独立 LocalService。
3. MetaService 由 Motor 拉起，使用 Motor 的 RPC/ConfigStore 端口 50088/50089，LocalService 配置中的 `mindie-motor-kvs-master` 由部署启动脚本替换为实际服务地址。无需再启动教程中的手工 MetaService 或 Proxy。MetaService 的淘汰策略由 Motor 的 MetaService 启动配置管理，教程的 `mmc-meta.conf` 不会自动生效。
4. LocalService 使用 deployer 的 [inprocess 模板](../../../../examples/deployer/startup/roles/kv_store_backends/memcache/mmc-local-inprocess.conf) 和 [standalone 模板](../../../../examples/deployer/startup/roles/kv_store_backends/memcache/mmc-local-standalone.conf)。Atlas 800I A2推理服务器在 inprocess 模板中配置协议及每个 worker 的 DRAM 容量。使用独立 LocalService 时，worker 使用 inprocess 模板作为客户端，保持 `dram.size=0GB`，独立进程的 DRAM 容量在 standalone 模板中设置。Motor 会将两份模板同步到容器内 `/usr/local/Ascend/Motor/conf/`。
5. 本典配关闭 SSD，无需准备缓存块设备、块设备 PVC 或 `volumeDevices`。MemCache 部署方式参见 [Motor MemCache 指导](../../../../docs/zh/user_guide/features/inference_scheduling/kv_cache_store/memcache.md)。

服务端口、设备可见性、主机 IP、通信网卡和 DP RPC 由 Motor 管理。保留了 Mooncake 子 connector 的 `prefill/decode` 并行声明；调整切分时需同步修改引擎、connector 和部署卡数。

## DRAM 参数

| 机型 | 模式 / DRAM 配置文件 | protocol | DRAM 配置 |
| --- | --- | --- | --- |
| Atlas 800I A2推理服务器 | inprocess / mmc-local-inprocess.conf | device_rdma | 按每个 worker 预算，10GB 为示例起点 |
| Atlas 800I A3超节点服务器 | standalone / mmc-local-standalone.conf | device_sdma | 按独立 LocalService 的容量需求及主机预算设置 |
| Ascend 950PR&950DT系列产品（典配） | standalone / mmc-local-standalone.conf | device_urma | 独立 LocalService 提供 DRAM，各 worker 贡献 0GB |
| Ascend 950PR&950DT系列产品（显式选择进程内模式） | inprocess / mmc-local-inprocess.conf | device_urma | 按每个 worker 的 DRAM 容量设置 `MMC_A5_INPROCESS_DRAM_SIZE` |

部署前，请在 `mmc-local-standalone.conf` 中将 `ock.mmc.local_service.dram.size` 设为正数容量。Ascend 950PR&950DT 系列产品使用 `standalone` 时，若该字段缺失或仍为 `0GB`，NodeManager 会在引擎启动前报错。若显式选择 `local_service_mode=inprocess`，可在 `env.json` 的 `motor_common_env` 中设置 `MMC_A5_INPROCESS_DRAM_SIZE`。

模板中的 `ock.mmc.local_service.storage.enabled` 保持 `false`，`ubsio.disk.path` 保持为空，以关闭 SSD。

主机内存预算应包括 DRAM 缓存、Engram、vLLM、操作系统和 `/dev/shm`。进程内模式按各 worker 的容量求和，独立模式按本机独立 LocalService 的容量计算。Atlas 800I A2推理服务器/Atlas 800I A3超节点服务器的 `dshm_size=128Gi`，Ascend 950PR&950DT系列产品为 `500Gi`。

## 验证

本典配完成了静态检查，尚未执行Atlas 800I A2推理服务器/Atlas 800I A3超节点服务器/Ascend 950PR&950DT系列产品硬件推理。部署后需确认 P/D 拓扑、MemCache DRAM 初始化成功，再执行重复前缀和多前缀请求，验证 DRAM 缓存复用；API 就绪不能证明缓存命中生效。修改 LocalService 模式或 conf 后需重新部署引擎，不能仅使用 `--update_config`。
