# MindIE Motor Configuration Auto-Generation Guide

The one-click deployment tool of MindIE Motor can "convert deployment scripts from the vllm-ascend community into Motor deployment configurations", reducing operation costs and keeping the configuration consistent with the downstream inference engine.

**Configuration examples for commonly deployed models are prepared in the sibling directories**, for example: [DeepSeek-V4-Flash model configuration example](./deepseek_v4_flash).

## Directory Introduction

The configuration generation scripts are stored under [examples/deployer/config_tool/](../../../examples/deployer/config_tool/). The functions of the files are as follows.

```text
examples/deployer/config_tool/
├── vllm_to_motor.py                    # Configuration conversion script
├── run_dp_template_hybrid.sh           # User pastes: vLLM-ascend colocated startup script
├── run_dp_template_prefill.sh          # User pastes: vLLM-ascend P instance startup script
├── run_dp_template_decode.sh           # User pastes: vLLM-ascend D instance startup script
└── output_config/                      # Generated Motor configuration content
    ├── user_config.json
    └── env.json
```

## Notes

1. When performing step 2 of the usage instructions, [finding the deployment script in the vllm-ascend community], make sure the vllm-ascend version in the deployment image matches the community version, **to avoid applying new configurations to old code**.
2. The generated Motor configuration provides only one feasible model-splitting example. **Users can adjust the number of servers occupied by the service and the model partitioning strategy according to the number of cluster servers. When adjusting the model-splitting strategy, focus on the following parameters**.

      | Configuration item | Value type | Value range | Description |
      | --- | --- | --- | --- |
      | p_instances_num | int | >=1 | Number of Prefill instances. |
      | d_instances_num | int | >=1 | Number of Decode instances. |
      | single_p_instance_pod_num | int | >=1 | Number of Pods a P instance is split into.|
      | single_d_instance_pod_num | int | >=1 | Number of Pods a D instance is split into. |
      | p_pod_npu_num | int | >=1, max 16 cards per Pod | Number of NPU cards used by each P Pod. |
      | d_pod_npu_num | int | >=1, max 16 cards per Pod | Number of NPU cards used by each D Pod. |
      | data_parallel_size | int | >=1 | Data parallelism (DP). |
      | tensor_parallel_size | int | >=1 | Tensor parallelism (TP). |
      | pipeline_parallel_size | int | >=1 | Pipeline parallelism (PP). |

      - **NPU cards requested by a single P instance** = `single_p_instance_pod_num` x `p_pod_npu_num`
      - **NPU cards required to run a single P instance** = `data_parallel_size` x `tensor_parallel_size` x `pipeline_parallel_size`

      The NPU cards required to run a single D instance are computed with the same formula, with the parameters taken from that D instance's configuration. The NPU cards requested by each P instance or D instance must be greater than or equal to the cards required to run that instance.

3. The generated Motor configuration supports only a successful basic inference deployment. **Motor feature adjustments (for example: active/standby switchover, KV affinity scheduling, and service rate limiting) require manual configuration changes by the user**.
4. Single-container PD disaggregation and single-container PD colocation scenarios are not supported currently.
5. When deploying with Docker or Kubernetes, if the model configuration requires `--ipc=host` (for example, DeepSeek-V4.1-Flash A3), add `"MOTOR_ENABLE_IPC_HOST": 1` to `motor_common_env` in the generated `env.json`; it is disabled by default when not configured, and the configuration generator does not add this field automatically. No such switch is needed for Slurm deployment. For details, see the [deployer environment variable configuration](../../../examples/deployer/README_en.md#envjson).

6. The GLM-5.2/GLM-5.3 A5 configurations set `PROMETHEUS_MULTIPROC_DIR=/dev/shm/vllm_metrics`.
   Create the directory in the initialization phase of every P/D container, before the engine starts, and make sure it is writable by the engine runtime user:

    ```bash
    mkdir -p /dev/shm/vllm_metrics
    test -w /dev/shm/vllm_metrics
    ```

## GLM 1M Context Configuration

The `long_context/A3` and `long_context/A5` directories of GLM-5.2 and GLM-5.3 provide 1M-context configurations (`user_config.json` and `env.json`),
corresponding to the upstream [1M context deployment example](https://github.com/vllm-project/vllm-ascend/blob/main/docs/source/tutorials/models/GLM5.2.md#52-1m-context-configuration).
The context upper limit on both sides is 1048576; the example uses ordinary PD without MemCache pooling. There is no corresponding upstream 1M example for A2 yet.

When using `--config_dir`, point it directly to the corresponding `long_context` subdirectory (for example, `model_configs/vllm/models/glm_5.3/long_context/A3`).

## Usage

1. Go to the main directory of the configuration scripts.

    ```bash
    cd examples/deployer/
    ```

2. Find the deployment script in the vllm-ascend community.

    Go to the [vllm-ascend model deployment guide](https://github.com/vllm-project/vllm-ascend/tree/main/docs/source/tutorials/models), select the document for your model, and find the model deployment script (usually named `run_dp_template.sh`) in the "Online Service Deployment" section (usually section 5). Focus on the **PD-colocated deployment script** (with the subtitle `Single-Node Online Deployment`) and the **PD-disaggregated deployment script** (with the subtitle `Multi-Node PD Separation Deployment`).

    **An example**

    On the [DeepSeek-V4-Flash deployment guide](https://github.com/vllm-project/vllm-ascend/blob/main/docs/source/tutorials/models/DeepSeek-V4-Flash.md#51-single-node-online-deployment) page:

    - Under the "A3 series" subtitle of section 5.1 is the **PD-colocated deployment script**, with the following content:

      ```bash
      export OMP_PROC_BIND=false
      export OMP_NUM_THREADS=10
      ...

      vllm serve /root/.cache/modelscope/hub/models/vllm-ascend/DeepSeek-V4-Flash-w8a8-mtp \
          --max-model-len 1048576 \
          --max-num-batched-tokens 10240 \
          ...
      ```

    - The "run_dp_template.sh" script content in section 5.2.1 is the **PD-disaggregated deployment script**. Taking the P instance script as an example:

      ```bash
      nic_name="xxxx" # change to your own nic name
      local_ip=xx.xx.xx.1 # change to your own ip

      export HCCL_IF_IP=$local_ip
      export GLOO_SOCKET_IFNAME=$nic_name
      ...

      vllm serve /root/.cache/modelscope/hub/models/vllm-ascend/DeepSeek-V4-Flash-w8a8-mtp \
          --host 0.0.0.0 \
          --port $2 \
          ...
      ```

    >[!NOTE] Note
    >When one instance spans multiple servers, the vllm-ascend community may provide multiple scripts for one instance (one per server). These deployment scripts have no obvious configuration differences; you only need to look at one of them.
    >
    >For example, section 5.2 of the [qwen3-235B model deployment guide](https://github.com/vllm-project/vllm-ascend/blob/main/docs/source/tutorials/models/Qwen3-235B-A22B.md#52-multi-node-pd-separation-deployment) contains both Decode node 0 and Decode node 1; use either one as the D instance deployment script.

3. Copy the vllm-ascend model deployment script to the examples/deployer/config_tool/ directory.

    The run_dp_template_prefill.sh, run_dp_template_decode.sh, and run_dp_template_hybrid.sh files are used to store the vllm-ascend deployment scripts, and all reside under examples/deployer/config_tool/.

    - **Scenario 1**: deploy a PD-disaggregated service through Motor.

       Copy the PD-disaggregated deployment script from the URL above directly into run_dp_template_prefill.sh (P node) and run_dp_template_decode.sh (D node), without additional changes.

    - **Scenario 2**: deploy a PD-colocated service through Motor.

       Copy the PD-colocated deployment script from the URL above directly into run_dp_template_hybrid.sh, without additional changes.

4. Generate the Motor configuration.

    Run the following command for your scenario to generate the Motor configuration directly:

    ```bash
    # PD disaggregation, Atlas 800I A2 inference server
    python3 deploy.py --mode general_config  --deploy-scenario separate --hardware-type A2
    # PD colocation, Atlas 800I A2 inference server
    python3 deploy.py --mode general_config  --deploy-scenario hybrid --hardware-type A2
    # PD disaggregation, Atlas 800I A3 SuperPoD server
    python3 deploy.py --mode general_config --deploy-scenario separate --hardware-type A3
    # PD colocation, Atlas 800I A3 SuperPoD server
    python3 deploy.py --mode general_config --deploy-scenario hybrid --hardware-type A3
    # PD disaggregation, Ascend 950PR products
    python3 deploy.py --mode general_config --deploy-scenario separate --hardware-type A5
    # PD colocation, Ascend 950PR products
    python3 deploy.py --mode general_config --deploy-scenario hybrid --hardware-type A5
    ```

5. View the results and fine-tune.

   Go to the output_config directory to view the generated user_config.json and env.json files.

    ```bash
    cd examples/deployer/config_tool/output_config && ls
    ```

    The following parts of user_config.json must be filled in manually according to the actual situation:

    ```json
    {
      "version": "v2.0",
      "motor_deploy_config": {
        ...
        "image_name": "<*fill in the image name manually*>",
        ...
        "weight_mount_path": "<*fill in the access path of the model weight files as appropriate*>"
      },
      ...
      "motor_engine_prefill_config": {
        ...
        "engine_config": {
          ...
          "model": "<*fill in the access path of the model weight files as appropriate*>",
          ...
        }
      },
      "motor_engine_decode_config": {
        ...
        "engine_config": {
          ...
          "model": "<*fill in the access path of the model weight files as appropriate*>",
          ...
        }
      }
    }
    ```

    The env.json file needs no changes. The configuration generation is now complete.
