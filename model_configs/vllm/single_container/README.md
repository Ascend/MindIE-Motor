# 单容器PD分离部署指南

## 特性介绍

MindIE Motor支持单个容器内启动PD分离服务:Coordinator/controller/PD实例。

## 部署流程

MindIE Motor修改user_config.json配置文件后，通过deploy.py脚本即可完成服务部署，具体流程如下。

1. 配置user_config.json文件。

    以[MindIE Motor快速开始](../../../docs/zh/user_guide/quick_start.md)中示例 `user_config.json` 为参考基线，相关适配点如下：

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

    >[!NOTE] 说明
    >
    >- 不支持RAS特性，需将enable_fault_tolerance设置为false。
    >- 各组件端口需确保互不重叠：
    >   - node_manager_port/dp_rpc_port需确保每个实例不重叠，实际部署时会自动按照先P后D的顺序，依次偏移1，取值范围\[基础端口, 基础端口 + 总实例数\)，其中dp_rpc_port基础端口以prefill配置为准。lookup_rpc_port 由引擎按 instance_id 写入，单容器不读取、不偏移。
    >   - kv_port需确保每个dp组不重叠，实际部署时会自动按照先P后D的顺序，依次偏移dp组卡数，取值范围\[kv_port, kv_port + 总卡数\)。
    >   - 上述端口在子进程启动前会再探测一次。被占用时，在从该端口起的100个端口内另选，容器内各进程使用同一结果。

2. 部署服务。

    当前目录提供了 user_config 模板——`user_config.json`，在 `examples/deployer` 目录下执行以下命令即可完成服务部署：

    ```bash
    cd examples/deployer
    # 方式一：指定配置目录（推荐）
    python deploy.py --config_dir ../../model_configs/vllm/single_container

    # 方式二：单独指定配置文件
    python deploy.py --user_config_path ../../model_configs/vllm/single_container/user_config.json --env_config_path ../../model_configs/vllm/single_container/env.json
    ```

    若命令提示Inference TLS、API Key安全预检未通过，请参见[部署前安全预检](../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck)完成安全配置。仅在隔离测试环境需要沿用现有配置时，可在原命令末尾追加 `--skip-check`。

    部署命令执行完成时，日志出现`all deploy end.`和`Deploy complete.`。
