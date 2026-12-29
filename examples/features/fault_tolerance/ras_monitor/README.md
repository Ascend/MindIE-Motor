# MindIE Motor ras_monitor 健康监控脚本部署指南

## 概述

**MindIE Motor** 提供参考脚本 **ras_monitor**，用于监控大 EP 服务的健康状态。脚本根据指标结果发起推理拨测，持续拨测失败达到重试上限后启动故障处理。本文档提供 **ras_monitor** 的部署示例。

适用范围说明：

- 适用机器：Atlas 800I A2推理服务器、Atlas 800I A3超节点服务器、Ascend 950PR&950DT系列产品
- 适用场景：大EP出现挂死等服务不可用且不可自恢复的场景
- 部署形态：Kubernetes 或 **Docker-only（无 K8s）**。Docker-only 不能依赖 `kubectl get pods`，需在启动命令中增加 `--coordinator-ip`；端口仍从 `user_config.json` 读取。

## 准备软件或数据

### 前提条件

- **硬件**：Atlas 800I A2推理服务器、Atlas 800I A3超节点服务器或Ascend 950PR&950DT系列产品
- **软件**：
  - NPU 驱动和固件已安装 (`npu-smi info` 可正常显示)
  - Python 3 及第三方库 `urllib3` 已安装（`examples/deployer/requirements.txt` 不包含 `urllib3`，可执行 `python3 -c "import urllib3"` 验证）
  - Kubernetes 部署场景：Kubernetes 集群就绪 (`kubectl get nodes`)，且已准备好 `examples/deployer/` 目录及其依赖与同目录脚本（`deploy.py`、`delete.sh`、`show_log.sh`），详见 [Deployer 部署说明](../../../deployer/README.md)
  - Docker-only 部署场景：Docker 已安装并运行 (`docker ps`)，MindIE Motor 服务容器已启动且 Coordinator 端口网络可达

### 获取ras_monitor脚本及其依赖文件

从仓库目录 [ras_monitor.py](./ras_monitor.py) 获取最新的 `ras_monitor.py` 脚本。

## 部署步骤

1. 登录部署节点，将 **准备软件或数据** 获取的 `ras_monitor.py` 复制或上传到 `examples/deployer/` 路径下并切换进入该目录：

    ```bash
    cp examples/features/fault_tolerance/ras_monitor/ras_monitor.py examples/deployer/
    cd examples/deployer
    ```

    Docker-only 场景不依赖 `examples/deployer/` 中的脚本，也可在任意可读取目标 `user_config.json` 的目录直接运行 `ras_monitor.py`。

2. 执行以下命令拉起 `ras_monitor` 脚本进行后台监控：

    Kubernetes部署场景：

    ```bash
    nohup python3 ras_monitor.py --config_dir ../../model_configs/vllm > ras_monitor_result.txt 2>&1 &
    ```

    同一命名空间部署多套带 `motor.mindie.io/service` 标签的服务时，通过 `--service` 指定要监控的 `serviceN`（未指定且存在多套服务时会报错退出；重拉时仅删除并重拉该套服务），详见 [同一 namespace 部署多套服务](../../../../docs/zh/user_guide/deployment/k8s/multi_service.md)：

    ```bash
    nohup python3 ras_monitor.py --config_dir ../../model_configs/vllm --service service1 > ras_monitor_result.txt 2>&1 &
    ```

    Docker only部署场景：

    ```bash
    nohup python3 ras_monitor.py --config_dir ../../model_configs/vllm --coordinator-ip <Coordinator IP> > ras_monitor_result.txt 2>&1 &
    ```

    `--config_dir` 必须指向原服务部署时使用的配置目录，由用户保证其中的配置文件正确且与原部署一致。

    `--coordinator-ip` 请填写部署 coordinator 容器的宿主机合法 IP（IPv4 或 IPv6）。非法地址会立即报错退出，不会进入探活等待。Docker 场景确认服务异常后，ras_monitor 会把观察结果写入日志并退出，不会调用 K8s 的 delete/deploy 重拉。

3. 查看监控日志确认脚本已进入周期监控，如需停止监控可通过进程号终止：

    ```bash
    tail -f ras_monitor_result.txt
    ```

    正常启动后，日志会依次出现 `Service <namespace 或 serviceN> is deployed!!!`（Kubernetes 模式）、`MindIE MS Coordinator is ready!!!` 与 `Start to monitor service, getting metrics with interval 300s...`。需要手动停止监控时执行：

    ```bash
    pgrep -af ras_monitor.py
    kill <PID>
    ```

RBG 部署场景（`deploy_mode: rbg`）下，ras_monitor 判定故障后的重拉仍执行旧 `delete.sh`，再调用
`deploy.py`。旧脚本按本地 YAML 删除资源，依赖本地部署产物；它不使用 RBG 专用清理流程，也不具有
该流程的清理顺序和数据 PVC 保留语义，因此不作为 RBG 的推荐恢复入口。

RBG 整组重新部署应先通过 TUI 删除，或执行
`MOTOR_DEPLOY_MODE=rbg bash examples/cloud_native_deploy/cleanup.sh <namespace>` 完成清理，再按原配置
部署，见 [RBG 配置更新与清理](../../../deployer/lib/rbg/README.md#配置更新与清理)。
`kubectl delete pod` 只删除并补建目标 Pod，不能保证重启整个多 Pod 引擎实例；若需整实例重建，应针对
对应的 `RoleInstance` 操作。默认 `RecreateRoleInstanceOnPodRestart` 用于 Pod 失败或容器异常重启时的
实例联动重建，满足 DP 降级条件的 Decode/Union 默认使用 `None`。

## 说明

### 参数说明

由于故障发生一段时间后，ras_monitor 执行服务重拉时将调用 `deploy.py`，上述步骤 2 中 ras_monitor 的输入参数建议与服务拉起时执行 `deploy.py` 脚本的输入参数保持一致，否则可能导致重拉失败。Kubernetes 场景下未提供 `--config_dir` 时，需同时指定 `--user_config_path` 与 `--env_config_path`。
具体 `deploy.py` 的参数介绍见 [Deployer 部署说明](../../../deployer/README.md)。

自动重拉时，ras_monitor 会检查 `deploy.py` 是否支持 `--skip-check`，并在支持时自动追加该参数。首次手动启动仍应按[部署前安全预检](../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck)准备配置。

### 其他

1、由于 ras_monitor 的定位为大 EP 的健康伴侣，与大 EP 的启动执行脚本 deploy.py 解耦。若 ras_monitor 先启动，用户需在 `examples/deployer` 目录下手动执行 `python3 deploy.py --config_dir ../../model_configs/vllm`（或使用 `--user_config_path` 与 `--env_config_path` 指定配置文件）拉起服务后，ras_monitor 才进入监控流程，否则将一直等待服务拉起并 ready。

首次启动时若遇到安全预检提示，请参考[部署前安全预检](../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck)。仅在隔离测试环境需要沿用现有配置时，可在手动执行的 `deploy.py` 命令末尾追加 `--skip-check`。

2、若在 ras_monitor 监控过程中客户有修改配置的诉求，若在执行 `bash delete.sh` 删除服务后，客户未终止ras_monitor 进程，ras_monitor 作为自动化脚本可能会误判认为服务异常，执行重拉。因此，建议在 `bash delete.sh` 执行前先手动停止 ras_monitor 进程以防止误重启。

3、首次拉起服务时如果出现 NodePort 端口冲突，ras_monitor 在后台静默运行，重拉时会直接卡死或挂掉，无法拉起服务。请手动修改 `user_config.json` 里 `motor_deploy_config` 的 `coordinator_infer_node_port`、`coordinator_obs_node_port`、`controller_observability_node_port`，改成集群中未被占用的端口（范围 `30000-32767`）后再部署。

4、启用 HTTPS/TLS 时，`ras_monitor.py` 会读取当前工作目录 `./security/` 下的 `ca.pem`、`cert.pem` 和 `cert.key.pem`（权限不超过 `600`），并在启动时交互式要求输入证书口令，请勿直接使用非交互的 `nohup ... &` 启动；同时该 TLS 开关统一作用于推理端口（`infer_tls_config`）以及管理与观测端口（`mgmt_tls_config`），两类端口的 TLS 状态需保持一致。

## 相关文档

- [MindIE Motor 项目首页](../../../../README.md)
- [功能示例总览](../../README.md)
- [可靠性能力设计总览](../../../../docs/zh/design/fault_tolerance/overview.md)
- [Deployer 部署说明](../../../deployer/README.md)
- [同一 namespace 部署多套服务](../../../../docs/zh/user_guide/deployment/k8s/multi_service.md)
- [RBG 配置更新与清理](../../../deployer/lib/rbg/README.md#配置更新与清理)
