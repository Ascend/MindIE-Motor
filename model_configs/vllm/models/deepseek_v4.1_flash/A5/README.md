# DeepSeek-V4.1-Flash 950 系列 EPD 固定配比部署

| 典配 | Encode | Prefill | Decode |
| --- | --- | --- | --- |
| [DT 同构 Pod](epd_dt_pod/) | 950DT | 950DT | 950DT |
| PR+DT [Server](epd_pr_dt_server/) / [Pod](epd_pr_dt_pod/) | 950PR | 950PR | 950DT |

三套典配通过 Deployer 和 MindCluster InferOperator 部署 InferServiceSet，每角色一个实例、每实例一个 Pod，起始卡数为 E1/P4/D8。典配使用单图 FP8，Encode、Prefill 和 Decode 的上下文长度均为 8K，Decode 关闭重算。两套异构典配共用候选默认值，按现场 Server 或 Pod 组网填写。[普通 PD 典配](user_config.json)

1. 复制目标配置目录，填写 `<MOTOR_IMAGE>`、`<ENCODE_IMAGE>`、`<WEIGHT_MOUNT_PATH>` 和各角色的 `<MODEL_PATH>`。部署前确认 Motor 镜像包含 [v3.3.0 路由 PR #1853](https://gitcode.com/Ascend/MindIE-Motor/pull/1853) 的严格 EPD 路由。早期镜像会忽略 `epd_config`。E 镜像需支持 encoder-only，E/P 需兼容 `ECMooncakeConnector` 和编码元数据协议，P/D 需兼容 `MooncakeHybridConnector`。NodeManager 按实例生成 KV `engine_id`。
2. 核对节点标签、PR/DT 可调度卡数、推理 TLS 与管理 API Key。缺省使用 `ASCEND_LOCAL_COMM_RES` 1.3，按现场选择 UB、UBoE 或 RoCE。UBoE 可按需设置 `ASCEND_GLOBAL_RESOURCE_CONFIG`。使用 RoCE 时，按现场要求在 Prefill、Decode 中设置 `HCCL_INTRA_ROCE_ENABLE=1`，使用文件端点时核对 `/etc/hixlep/` 的挂载和环境变量。典配的 `MOTOR_ENABLE_IPC_HOST=0` 使各引擎 Pod 使用独立的 512Gi `/dev/shm`。现场要求宿主 IPC 时可设为 `1`，由容器运行时提供共享内存。
3. 每个 namespace 部署一套 InferServiceSet，保持 `enable_multi_service=false`。变更 `job_id` 或 DNS 后缀时，同步修改 Prefill 的 `ec_ip` 与 Coordinator 的 `consumer_ec_ip`。核对 `epd-prefill-ec-vllm-0-prefill` 的端口、选择器和唯一 P 端点。Prefill、Decode 的 KV 起始端口为 36010、36020。多 P 需要 [实例级 EC 注册](https://gitcode.com/Ascend/MindIE-Motor/pull/1537)。

在 `examples/deployer` 下执行。先渲染并核对角色、镜像、卡位约束和 EC Service。仅离线渲染可加 `--skip-check`。

```bash
CFG=/path/to/site-config/epd_dt_pod
python deploy.py --config_dir "$CFG" --dry-run
```

现场核对通过后，用 `python deploy.py --config_dir "$CFG" --nostep` 部署。验证实际落卡、Coordinator 就绪、单图请求的 E→P EC 和 P→D KV 交接，以及纯文本绕过 E。
