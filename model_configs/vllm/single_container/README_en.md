# Single-Container PD-Disaggregated Deployment Guide

## Feature Introduction

MindIE Motor supports starting a PD-disaggregated service within a single container: Coordinator/controller/P and D instances.

## Deployment Process

After modifying the user_config.json configuration file, MindIE Motor completes the service deployment through the deploy.py script. The process is as follows.

1. Configure the user_config.json file.

    Use the example `user_config.json` in [MindIE Motor quick start](../../../docs/zh/user_guide/quick_start.md) as the reference baseline. The adaptation points are as follows:

    ```json
      "motor_deploy_config": {
        ...
        "deploy_mode": "single_container"
      },
      "motor_controller_config": {
        ...
        "fault_tolerance_config": {
          "enable_fault_tolerance": false,
          "enable_scale_p2d": true,
          "enable_fast_recovery": false,
          "enable_hbm_uce_recovery": true,
          "enable_token_reinference": true,
          "enable_no_fault_code_recovery": true
        },
        "api_config": {
          "controller_api_port": 2026
        }
      },
      "motor_coordinator_config": {
        ...
        "api_config": {
          "coordinator_api_infer_port": 1025,
          "coordinator_api_mgmt_port": 1026,
          "coordinator_obs_port": 1027
        }
      },
      "motor_engine_prefill_config": {
        ...
        "motor_nodemanger_config": {
          "api_config": {
            "node_manager_port": 3026
          }
        },
        "model_config": {
          ...
          "prefill_parallel_config": {
            ...
            "dp_rpc_port": 9000
          }
        },
        "engine_config": {
          ...
          "kv_transfer_config": {
            ...
            "kv_port": "20001",
            ...
          }
        }
      },
      ...
    }
    ```

    >[!NOTE] Note
    >
    >- RAS is not supported; set enable_fault_tolerance to false.
    >- The ports of the components must not overlap:
    >   - node_manager_port/dp_rpc_port must not overlap across instances. During actual deployment, they are automatically offset by 1 in P-first-then-D order, within the range [base port, base port + total instances), where the dp_rpc_port base port follows the Prefill configuration. lookup_rpc_port is written by the engine per instance_id and is neither read nor offset in a single container.
    >   - kv_port must not overlap across DP groups. During actual deployment, it is automatically offset by the number of DP-group cards in P-first-then-D order, within the range [kv_port, kv_port + total cards).
    >   - These ports are probed once more before the subprocesses start. When occupied, another port is selected within 100 ports from that port, and all processes in the container use the same result.

2. Deploy the service.

    The current directory provides the user_config template, `user_config.json`. Run the following commands in the `examples/deployer` directory to complete the service deployment:

    ```bash
    cd examples/deployer
    # Option 1: specify the configuration directory (recommended)
    python deploy.py --config_dir ../../model_configs/vllm/single_container

    # Option 2: specify the configuration files individually
    python deploy.py --user_config_path ../../model_configs/vllm/single_container/user_config.json --env_config_path ../../model_configs/vllm/single_container/env.json
    ```

    If the command reports that the inference TLS or API key security pre-check failed, see [pre-deployment security pre-check](../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when reusing the existing configuration in an isolated test environment is required, append `--skip-check` to the end of the original command.

    When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the logs.
