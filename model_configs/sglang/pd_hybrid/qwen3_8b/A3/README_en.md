# PD-Colocated Deployment Example

## Directory Description

This directory provides the SGLang PD-colocated deployment example configuration for Qwen3-8B on an Atlas 800I A3.

- `user_config.json`: a PD-colocated `user_config` example (using the `motor_engine_union_config` and `hybrid_*` fields)
- `env.json`: the deployment environment variable example. `motor_engine_union_env` contains the communication, memory, and stream configurations of SGLang on Ascend NPUs (such as `ASCEND_BUFFER_POOL`, `STREAMS_PER_DEVICE`, `HCCL_BUFFSIZE`, and `PYTORCH_NPU_ALLOC_CONF`).

This example uses a Kubernetes Deployment (`multi_deployment`) to deploy a single Union instance. The Union Pod requests 2 NPU resources, and SGLang uses a tensor parallelism of 2.

Place the Qwen3-8B weights at `/mnt/weight/qwen3_8B` on the worker node, and fill in an available A3 image in `image_name`.
For how to obtain the MindIE Motor 3.2.0 and SGLang 0.5.21 images, see the [SGLang image guide](../../../../../docs/zh/user_guide/deployment/k8s/pd_disaggregation_sglang.md).
For the generic `multi_deployment` and `deploy.py` deployment steps, see [PD-colocated service deployment](../../../../../docs/zh/user_guide/deployment/k8s/pd_aggregation_deployment.md). An SGLang deployment must keep the `multi_deployment` in this directory, `engine_type: "sglang"`, and the `motor_engine_union_config` and `motor_engine_union_env` field configurations.

## Usage

After completing the inference TLS and management-plane API key configuration, run the following commands from the repository root. For configuration fields, see the [configuration parameter description](../../../../../docs/zh/user_guide/configuration/config_reference.md).

```bash
cd examples/deployer

# Option 1: specify the configuration directory (recommended)
python deploy.py --config_dir ../../model_configs/sglang/pd_hybrid/qwen3_8b/A3

# Option 2: specify the configuration files individually
python deploy.py \
  --user_config_path ../../model_configs/sglang/pd_hybrid/qwen3_8b/A3/user_config.json \
  --env_config_path ../../model_configs/sglang/pd_hybrid/qwen3_8b/A3/env.json
```

Add `--dry-run` to check only the YAML generation (the pre-deployment security pre-check is also executed).

If the command reports that the security pre-check failed, see [pre-deployment security pre-check](../../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when reusing the existing configuration in an isolated test environment is required, append `--skip-check` to the end of the original command.
