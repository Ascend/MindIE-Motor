# PD-Colocated Deployment Example

## Directory Description

This directory provides the vLLM PD-colocated deployment example configuration:

- `user_config.json`: a PD-colocated `user_config` example (using the `motor_engine_union_config` and `hybrid_*` fields)
- `env.json`: the deployment environment variable example (including `motor_engine_union_env`)

For the complete deployment process, configuration descriptions, and troubleshooting, see [PD-colocated service deployment](../../../../../docs/zh/user_guide/deployment/k8s/pd_aggregation_deployment.md). To enable KV Cache affinity scheduling, modify the configuration in the same `user_config.json` following the PD-colocated instructions of [KV Cache affinity deployment](../../../../../docs/zh/user_guide/features/inference_scheduling/kvcache_affinity.md).

## Usage

Run in the `examples/deployer` directory:

```bash
cd examples/deployer

# Option 1: specify the configuration directory (recommended)
python deploy.py --config_dir ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3

# Option 2: specify the configuration files individually
python deploy.py --user_config_path ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3/user_config.json --env_config_path ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3/env.json
```

Add `--dry-run` to check only the YAML generation.

If the command reports that the inference TLS or API key security pre-check failed, see [pre-deployment security pre-check](../../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when reusing the existing configuration in an isolated test environment is required, append `--skip-check` to the end of the original command.

When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the logs.
