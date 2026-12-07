# PD混部部署示例

## 目录说明

本目录提供 Atlas 800I A3 上 Qwen3-8B 的 SGLang PD 混部部署示例配置。

- `user_config.json`：PD 混部 `user_config` 示例（使用 `motor_engine_union_config` 与 `hybrid_*` 字段）
- `env.json`：部署环境变量示例，`motor_engine_union_env` 包含 SGLang 在昇腾 NPU 上的通信、显存与流配置（如 `ASCEND_BUFFER_POOL`、`STREAMS_PER_DEVICE`、`HCCL_BUFFSIZE`、`PYTORCH_NPU_ALLOC_CONF` 等）。

本示例使用 Kubernetes Deployment（`multi_deployment`）部署单个 Union 实例。Union Pod 申请 2 个 NPU 资源，SGLang 使用张量并行度 2。

将 Qwen3-8B 权重放到工作节点的 `/mnt/weight/qwen3_8B`，并在 `image_name` 中填写可用的 A3 镜像。
MindIE Motor 3.2.0 与 SGLang 0.5.21 的镜像获取方式见 [SGLang 镜像说明](../../../../../docs/zh/user_guide/deployment/k8s/pd_disaggregation_sglang.md#获取镜像)。
通用的 `multi_deployment` 与 `deploy.py` 部署步骤可参考 [PD 混部服务部署](../../../../../docs/zh/user_guide/deployment/k8s/pd_aggregation_deployment.md)；SGLang 部署需保留本目录中的 `multi_deployment`、`engine_type: "sglang"` 以及 `motor_engine_union_config`、`motor_engine_union_env` 字段配置。

## 使用方式

完成推理 TLS 和管理面 API Key 配置后，从仓库根目录执行以下命令。配置字段见[配置参数说明](../../../../../docs/zh/user_guide/configuration/config_reference.md)。

```bash
cd examples/deployer

# 方式一：指定配置目录（推荐）
python deploy.py --config_dir ../../model_configs/sglang/pd_hybrid/qwen3_8b/A3

# 方式二：单独指定配置文件
python deploy.py \
  --user_config_path ../../model_configs/sglang/pd_hybrid/qwen3_8b/A3/user_config.json \
  --env_config_path ../../model_configs/sglang/pd_hybrid/qwen3_8b/A3/env.json
```

如需仅检查 YAML 生成，可加 `--dry-run`（同样会执行部署前安全预检）。

若命令提示安全预检未通过，请参见[部署前安全预检](../../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck)完成安全配置。仅在隔离测试环境需要沿用现有配置时，可在原命令末尾追加 `--skip-check`。
