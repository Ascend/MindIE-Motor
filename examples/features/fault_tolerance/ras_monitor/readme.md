# ras_monitor MindIE Motor 中的部署指南

## 概述

**MindIE Motor** 提供参考脚本 **ras_monitor**，用于监控大 EP 服务的健康状态。脚本根据指标结果发起推理拨测，持续拨测失败达到重试上限后启动故障处理。本文档提供 **ras_monitor** 的部署示例。

适用范围说明：

- 适用机器：Atlas 800I A2推理服务器、Atlas 800I A3超节点服务器、Ascend 950PR&950DT系列产品
- 适用场景：大EP出现挂死等服务不可用且不可自恢复的场景
- 部署形态：Kubernetes 或 **Docker-only（无 K8s）**。Docker-only 不能依赖 `kubectl get pods`，需在启动命令中增加 `--coordinator-ip`；端口仍从 `user_config.json` 读取。

## 准备软件或数据

### 前提条件

- **硬件**：Atlas 800I A3推理服务器
- **软件**:
  - NPU 驱动和固件已安装 (`npu-smi info` 可正常显示)
  - Kubernetes 集群就绪 (`kubectl get Node -A`)
  - Docker 已安装并运行 (`docker ps`)

### 获取ras_monitor脚本及其依赖文件

从[链接](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/fault_tolerance/ras_monitor/ras_monitor.py)获取最新的ras_monitor脚本

## 部署步骤

2.1 登录master节点，将 **准备软件或数据** 下载的 "ras_monitor.py" 脚本上传到 “examples/deployer” 路径下。

2.2 执行以下命令拉起ras_monitor脚本进行后台监控：

Kubernetes部署场景：

```bash
nohup python3 ras_monitor.py --config_dir ../../model_configs/vllm > ras_monitor_result.txt 2>&1 &
```

Docker only部署场景：

```bash
nohup python3 ras_monitor.py --config_dir ../../model_configs/vllm --coordinator-ip <Coordinator IP> > ras_monitor_result.txt 2>&1 &
```

`--config_dir` 必须指向原服务部署时使用的配置目录，由用户保证其中的配置文件正确且与原部署一致。

`--coordinator-ip` 请填写部署 coordinator 容器的宿主机合法 IP（IPv4 或 IPv6）。非法地址会立即报错退出，不会进入探活等待。Docker 场景确认服务异常后，ras_monitor 会把观察结果写入日志并退出，不会调用 K8s 的 delete/deploy 重拉。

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

由于故障发生一段时间后，ras_monitor 执行服务重拉时将调用 deploy.py，上述2.2中 ras_monitor 的输入参数建议与服务拉起时执行 deploy.py 脚本的输入参数保持一致，否则可能导致重拉失败。
具体 deploy.py 的参数介绍见[链接](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/README.md) 。

自动重拉时，ras_monitor 会检查 `deploy.py` 是否支持 `--skip-check`，并在支持时自动追加该参数。首次手动启动仍应按[部署前安全预检](../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck)准备配置。

### 其他

1、由于 ras_monitor 的定位为大 EP 的健康伴侣，与大 EP 的启动执行脚本 deploy.py 解耦。若 ras_monitor 先启动，用户需在 `examples/deployer` 目录下手动执行 `python3 deploy.py --config_dir ../../model_configs/vllm`（或使用 `--user_config_path` 与 `--env_config_path` 指定配置文件）拉起服务后，ras_monitor 才进入监控流程，否则将一直等待服务拉起并 ready。

首次启动时若遇到安全预检提示，请参考[部署前安全预检](../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck)。仅在隔离测试环境需要沿用现有配置时，可在手动执行的 `deploy.py` 命令末尾追加 `--skip-check`。

2、若在 ras_monitor 监控过程中客户有修改配置的诉求，若在执行 `bash delete` 删除服务后，客户未终止ras_monitor 进程，ras_monitor 作为自动化脚本可能会误判认为服务异常，执行重拉。因此，建议在 `bash delete` 执行后，手动停止ras_monitor 进程以防止误重启。

3、首次拉起服务时如果出现 NodePort 端口冲突，ras_monitor 在后台静默运行，重拉时会直接卡死或挂掉，无法拉起服务。请手动修改 `user_config.json` 里 `motor_deploy_config` 的 `coordinator_infer_node_port`、`coordinator_obs_node_port`、`controller_observability_node_port`，改成集群中未被占用的端口（范围 `30000-32767`）后再部署。

### 服务就绪状态监测

`ras_monitor` 在指标观测窗口（默认 300 秒）内调用 Coordinator 管理端口的 `GET /readiness`。
HTTP 连接和读取超时为 5 秒，在窗口内每次探测结束后最多等待 10 秒。端口取自
`motor_coordinator_config.api_config.coordinator_api_mgmt_port`，默认 `1026`。
运行脚本的节点需能访问该端口。Kubernetes 部署通过集群内网络访问管理端口，Docker-only 部署通过可信管理网络访问。
探测复用脚本现有的 HTTP 或 HTTPS 连接，`/readiness` 无需管理 API Key。

脚本根据 HTTP 200 响应正文的布尔字段 `ready` 直接判定当次状态。`true` 表示服务可用，
`false` 表示服务未就绪。请求失败、非 200 响应或字段格式异常时记录状态未知。

就绪探测用于报告业务状态。观测窗口结束后，脚本按指标结果执行推理拨测和故障处理。如果成功和失败计数均无增量，
且指标显示仍有运行中的请求，脚本继续观测。持续拨测失败达到重试上限时，Kubernetes 部署重拉服务，
Docker-only 部署记录故障后退出。
