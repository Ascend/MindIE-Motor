# Motor 滚动升级

## 1. 特性总览

Motor 通过统一入口升级 Kubernetes 中的 Controller、Coordinator、Prefill 和 Decode 镜像，支持
`multi_deployment` 和采用单个 InferService 的 `infer_service_set`。升级保持原生产入口，实例数、
部署模式及业务配置保持一致。P/D 升级由另一角色以混部模式接流，Coordinator 更换需要可额外调度一个副本。

按 **Controller → Coordinator → D → P** 执行，只升级镜像有变化的组件。每个阶段验证通过后才进入下一阶段。

`infer_service_set` 模式下，升级器沿工作负载的属主关系定位 InferServiceSet，
按角色名和容器名更新镜像。补丁校验资源版本，等 InstanceSet 同步后再替换工作负载。升级期间关闭相关角色的自动扩缩容。
升级涉及新版控制面管理原 P/D，以及新版 D 与原 P 共存，目标版本应覆盖这些组合的兼容性。

## 2. 使用方法

通过 `deploy.py --rolling-upgrade` 发起整套升级，也可通过组件命令单独升级。目标配置的 `job_id`、部署模式和实例数量须与当前集群一致。
用户在 `user_config.json` 中修改要升级的 P、D、Controller 或 Coordinator 镜像。升级器比较当前与目标镜像，
执行有变更的组件，跳过已使用目标镜像的组件。

组件命令只应用所选组件的目标镜像。引擎命令按 D → P 的顺序处理镜像有变更的角色。

<!-- TODO：补充独立升级后长期混合版本运行的兼容范围及验证。 -->

```bash
python3 examples/deployer/deploy.py \
  --config_dir /path/to/new-config \
  --rolling-upgrade \
  --drain-timeout 600
```

| 参数 | 是否必需 | 说明 |
|---|---|---|
| `--config_dir` | 是 | 包含目标 `user_config.json` 和环境配置的目录 |
| `--rolling-upgrade` | 四选一 | 按 Controller → Coordinator → D → P 发起整套升级 |
| `--upgrade-controller` | 四选一 | 单独升级 Controller |
| `--upgrade-coordinator` | 四选一 | 单独升级 Coordinator |
| `--upgrade-engine` | 四选一 | 升级 P/D 推理引擎 |
| `--drain-timeout` | 否 | P/D 每批排空的等待上限，默认 600 秒 |
| `--skip-check` | 按需 | 明确接受部署安全预检告警并继续执行 |

四个升级选项互斥，且不能与 `--dry-run`、`--update_config`、`--update_instance_num` 或
`--update_scaling_policy` 同时使用。

在 Kubernetes 集群内运行升级脚本，并允许脚本访问目标 Pod IP 和生产 Service。管理请求使用配置中的管理端口，
推理验证按场景访问目标 Pod 或生产 Service。启用 TLS 或管理 API Key 时，凭据文件须能从脚本环境读取，
相对路径以 `user_config.json` 所在目录为准。TLS 证书须覆盖实际访问的 Pod IP 或 Service IP，私钥密码文件使用明文。
执行升级的账号需具备查询 Pod、管理目标工作负载和 Service 路由，以及读取和更新 Motor ConfigMap 的权限。

## 3. 组件升级流程

### 3.1 Controller

原 Deployment 使用 `Recreate` 替换。期间 Coordinator 沿用已有实例视图，P/D 继续推理。
单副本和 ETCD 主备均保留原副本数与配置，主备组恢复原有选主流程。升级器确认新版 Controller
重新管理原 P/D 实例，并确认新版副本的存活探针通过。
InferServiceSet 模式在 InstanceSet 同步镜像后复用同一 Deployment 替换流程。

### 3.2 Coordinator

当模板要求 Coordinator 分布在不同节点时，升级需要额外可调度节点。若有节点查询权限，升级器会检查是否还有未被同组副本占用的就绪节点。
同一服务的运行 Pod 镜像须一致并与 Deployment 模板匹配。源 Pod 须具备 `preStop` 和至少 600 秒终止宽限期。
新版完成 P/D 同步且具备可路由的推理拓扑后才能就绪并加入生产 Service。升级前同步就绪探针脚本，探针同时检查 `/readiness` 的 HTTP 状态及 `ready` 字段。管理 Service 保留
`publishNotReadyAddresses: true`，让 Controller 在新版就绪前同步实例。

| 场景 | 交接方式 |
| --- | --- |
| 单副本、常驻双活 | 原 Deployment 使用 `RollingUpdate`，`maxSurge: 1`、`maxUnavailable: 0`。新版持续 Ready 满 15 秒后，Kubernetes 逐步退出旧副本。 |
| ETCD 主备 | 临时副本关闭选举，完成实例同步后加入生产 Service，通过推理验证后摘除原组。原主备组摘流后在原 Deployment 上并行更新，一主一备使用 `maxSurge: 2`、`maxUnavailable: 2`。新版主通过生产入口推理验证后摘除并删除临时副本。 |

单副本与双活的原生更新时序如下。`minReadySeconds` 判定 Deployment 可用性，实际接流由生产入口验证。

```text
更新 Deployment → 新 Pod 同步 P/D 并 Ready
  ├─ 生产 Service 加入新版后端
  └─ 新 Pod 持续 Ready 满 15 秒 → 旧 Pod 开始终止
     ├─ EndpointSlice 摘除旧端点
     └─ kubelet 执行 preStop → 收尾后发送 SIGTERM
```

Kubernetes 终止 Pod 时触发 `preStop`。钩子调用本 Pod 管理端口的 `POST /connection-drain` 后，
管理进程写入排空标记，通知各 Worker 收尾旧连接。钩子轮询 `GET /connection-drain`，
首次确认所有 Worker 均已收尾后返回。查询失败或 Worker 上报缺失时继续等待。
钩子先等待 10 秒给路由更新留出时间，再发起排空。钩子最多等待 570 秒，包含在总宽限期 600 秒内，超时记录最后状态并继续终止。
主备组升级失败时，恢复原组镜像及 Service 路由，原组恢复后删除临时副本。InferServiceSet 模式沿用上述交接逻辑，使用该资源对应的生产 Service。

### 3.3 P/D

升级前检查 P/D 注册数量、`ACTIVE/available` 状态、同角色镜像一致性及所有待升级角色的承接侧混部能力。镜像由 Kubernetes 在替换过程中拉取。
Coordinator 阶段完成后，按 D、P 的顺序对每个待升级角色执行：

1. 检查承接侧混部能力，通过 Controller 整批摘流，确认各接流 Coordinator 停止向目标角色派发新请求，并验证生产入口推理。
2. 目标实例处于 `PAUSED` 后，通过 `GET /node-manager/drain-status` 等待各接流引擎的等待数和运行数连续三次为零。指标缺失或失败视为未排空；仅有 `headless` 端点的节点由组内接流端点提供指标。排空超时后记录告警并继续替换，未完成的请求可能中断。
3. 按部署模式替换工作负载。确认旧 Pod UID 全部消失后调用 Controller 的实例释放接口，清理旧登记。整批恢复 `ACTIVE/available` 并通过生产入口推理验证后进入下一阶段。

| 部署模式 | 替换方式 |
| --- | --- |
| `multi_deployment` | 对同角色 Deployment 依次下发 `Recreate` 和目标镜像，由 Kubernetes 并行重建。 |
| `infer_service_set` | InstanceSet 同步后，按 UID 删除每个 StatefulSet 中序号最小的 Pod，由 Operator 重建。确认 StatefulSet UID 变化、目标镜像生效且所有副本就绪。 |

重建后确认目标镜像及 Pod 就绪状态。

Controller 等待实例暂停和 Coordinator 确认摘流共用一个确认预算。实际排空单独计时，每次指标查询前检查剩余时间并限制 HTTP 请求超时。两者均使用
`--drain-timeout`。同一批重建及恢复接流共用 1200 秒。

## 4. 编排接口与失败恢复

```text
RollingUpgradeOrchestrator
├─ ControllerUpgrade       原地替换并验证实例管理恢复
├─ CoordinatorUpgrade      替换副本、验证接流并切回
└─ EngineUpgrade           按 D → P 分批摘流、排空和替换
```

升级实现位于 `examples/deployer/upgrade/`。三个组件共用 Kubernetes 操作层，
`InferServiceSetClient` 在该层同步 CR 并等待 Operator 重建。

| 接口 | 契约 |
| --- | --- |
| `controller_workload()`、`discover_workload(instance)` | 返回含原镜像和 Pod 的 `EngineWorkload` 快照。InferServiceSet 模式还记录角色及 InstanceSet 身份。 |
| `start_replace(workload, image)`、`wait_replaced(workload, timeout)` | 提交替换并等待收敛。资源或状态不一致时报错，超时返回等待失败。 |

主流程串行推进。P/D 批次依次下发替换，工作负载随后并行重建。
阶段镜像验证后写入对应服务的 ConfigMap，仅更新 `data["user_config.json"]`。整套升级成功后写入目标配置，
组件升级成功后写入所选组件的目标镜像。

```text
预检失败 → 退出
组件升级失败 → 停止后续升级 → 回滚失败组件
                              ├─ 验证恢复 → 保存各组件的实际镜像
                              └─ 回滚失败或超时 → 报告失败
```

仅摘流的实例恢复接流。已替换的实例恢复原镜像，并验证实例注册与服务状态。InferServiceSet 回滚还须同步原角色镜像。回滚过程中可能出现请求中断。
Controller 和 Coordinator 各自回滚。P/D 共用一个回滚单元，P 升级失败时先恢复 P，再回退本次已升级的 D。
如果 P 恢复或接流验证失败，停止回滚并保留当前 D。先前升级成功的其他组件保留已验证的镜像。
回滚总预算为 1800 秒，由 `SIGALRM` 控制。Controller 的单次实例恢复任务另有 1800 秒上限，超时可重新发起恢复。
