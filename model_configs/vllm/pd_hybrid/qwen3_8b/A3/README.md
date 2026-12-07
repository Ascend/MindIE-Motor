# PD混部部署示例

## 目录说明

本目录提供 vLLM PD 混部部署示例配置：

- `user_config.json`：PD 混部 `user_config` 示例（使用 `motor_engine_union_config` 与 `hybrid_*` 字段）
- `env.json`：部署环境变量示例（包含 `motor_engine_union_env`）

完整部署流程、配置项说明和故障排查请参考 [PD 混部服务部署](../../../../../docs/zh/user_guide/deployment/k8s/pd_aggregation_deployment.md)。如需启用 KV Cache 亲和调度，在同一 `user_config.json` 中按 [KV Cache 亲和部署](../../../../../docs/zh/user_guide/features/inference_scheduling/kvcache_affinity.md) 的 PD 混部说明修改配置即可。

## 使用方式

在 `examples/deployer` 目录执行：

```bash
cd examples/deployer

# 方式一：指定配置目录（推荐）
python deploy.py --config_dir ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3

# 方式二：单独指定配置文件
python deploy.py --user_config_path ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3/user_config.json --env_config_path ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3/env.json
```

如需仅检查 YAML 生成，可加 `--dry-run`。

若命令提示Inference TLS、API Key安全预检未通过，请参见[部署前安全预检](../../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck)完成安全配置。仅在隔离测试环境需要沿用现有配置时，可在原命令末尾追加 `--skip-check`。

部署命令执行完成时，日志出现`all deploy end.`和`Deploy complete.`。
