# Coordinator 双活

## 特性介绍

开启双活特性后，两个 Coordinator 同时对外提供服务，**当其中一个 Coordinator 发生故障时，另一个仍可继续接收和处理新请求**，降低单点故障导致服务中断的风险，提升推理服务的可用性和可靠性。当前Coordinator也支持[主备倒换](./standby.md)，开启后仅主 Coordinator 对外提供服务，发生故障后由备 Coordinator 接管，**主备接管期间，无法接收新请求**，用户可根据自己的需求进行选择。

### 工作原理

1. 客户端连接推理 Service 时，Kubernetes 将每条新连接分配给其中一个就绪的 Coordinator 副本。
2. 两个副本通过`Headless Service`发现对方，同步各推理端点的预留负载；调度时，每个副本将本地预留负载与最新同步的对端预留负载相加，评估端点负载。
3. 双活默认开启错峰调度：两个副本各自将评分接近的候选端点按实例 ID 和端点 ID 排序，分别从前半组和后半组随机选取，降低同时选中同一端点的概率；候选端点数为奇数时，两组共享中间的端点。
4. 当一个副本发生故障时，Kubernetes 将其从推理 Service 的就绪后端移除，请求不会中断，由另一个副本继续接收。故障副本正在处理的请求不会自动迁移到存活副本，需要重新发送。

### 约束与限制

- 本特性适用于 Kubernetes 的 `infer_service_set` 和 `multi_deployment` 部署方式，支持PD分离及PD混部，两个Coordinator需要分布在不同节点。
- Coordinator 的[主备倒换](./standby.md)和双活同时开启时，主备模式优先；Controller 的主备配置独立生效。
- 每个 Coordinator 只在本副本内原子更新预留负载。两个副本异步交换负载，错峰调度可减少并发请求集中到同一端点的情况，但无法保证端点的全局并发上限。
- 当候选端点只有一个、多个请求命中相同的 KV 缓存或负载同步延迟时，两个副本仍可能选中同一端点。需要限制服务总并发时，请在入口统一限流。

## 特性使用

### 环境准备

以 [Kubernetes 平台的 PD 分离服务部署（vLLM）](../../deployment/README.md#k8s-pd-disaggregation)为例，完成前置准备。

### 配置说明

在 `/examples/config/user_config.json` 中关闭 Coordinator 主备（`enable_master_standby` 设为 `false`）、开启双活（`enable_dual_active` 设为 `true`）。以下示例中的其他双活参数可按需调整，未配置时使用默认值，其余未列出的配置建议保持默认即可。

```json
{
  "motor_coordinator_config": {
    "standby_config": {
      "enable_master_standby": false
    },
    "dual_active_config": {
      "enable_dual_active": true,
      "full_sync_interval_ms": 500,
      "peer_port": 1030,
      "enable_incremental_sync": true,
      "sync_window_ms": 10,
      "sync_change_threshold": 8,
      "quiet_window_ms": 40,
      "enable_staggered_scheduling": true,
      "stagger_score_tolerance": 8.0
    }
  }
}
```

#### 负载视图同步相关配置说明

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `peer_port` | `int` | 两个 Coordinator 同步负载的端口，须避开本 Pod 内其他监听端口，默认值：`1030`。 |
| `full_sync_interval_ms` | `int` | 负载视图全量同步间隔，单位为毫秒，默认值：`500`。 |
| `enable_incremental_sync` | `bool` | 在全量同步的基础上，周期性地进行增量同步，默认值：`bool`。 |
| `sync_window_ms` | `int` | 忙时检查窗口。窗口结束时若判定为忙时，则立即执行增量同步，单位为毫秒，默认值：`10`。|
| `sync_change_threshold` | `int` | 忙时检查阈值。窗口内负载变化通知次数达到该阈值时，判定为忙时，单位为次，默认值：`8`。 |
| `quiet_window_ms` | `int` | 增量同步最长等待时间。若未达到忙时阈值，从首次通知开始计时，等待该时长后执行增量同步，单位为毫秒，默认值：`40`。 |

以默认配置为例，收到首次负载变化通知后开始计时；若前 10 毫秒内累计收到至少 8 次通知，则在第 10 毫秒同步负载，否则等到第 40 毫秒再同步负载视图。

#### 错峰调度相关配置说明

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `enable_staggered_scheduling` | `true` | 是否让两个副本分组选点，减少同时选中同一端点的情况。|
| `stagger_score_tolerance` | `8.0` 分 | 允许候选端点评分与所有端点最低分的最大差值 |

部署工具会自动创建两个 Coordinator 副本和用于发现对端的`Headless Service`，无需填写 Pod IP。

> [!NOTE]说明
已有服务切换模式时，请先保存原配置，再按[部署工具说明](../../../../../examples/deployer/README.md)重新部署。仅执行 `--update_config` 不会改变副本数或创建同步服务。

### 验证特性

**1. 启动服务**

在集群的 Master 节点执行以下命令，下文的 `<namespace>` 均需替换为 `motor_deploy_config.job_id` 的实际值。

```bash
# 创建命名空间：<namespace>必须与user_config.json中job_id一致，默认为mindie-motor
kubectl create namespace <namespace>

# 进入部署脚本并启动服务
cd /examples/deployer
python3 deploy.py --config_dir ../config/
```

**2. 检查就绪状态**

查看 Pod 和 Service，确认两个 Coordinator Pod 均已就绪且位于不同节点，并记下两个Coordinator Pod 的 IP。

```bash
kubectl get pods -n <namespace> -o wide
kubectl get svc -n <namespace>
```

查看推理 Service（默认端口 `1025`）的后端地址，确认推理 Service 的 `Endpoints` 包含两个 Pod IP。以下以默认服务名 `mindie-motor-coordinator-infer` 为例，请按实际名称替换。

```bash
kubectl describe service mindie-motor-coordinator-infer -n <namespace>
```

**3. 验证双活接流**

在Master节点执行以下命令，每秒刷新两个 Coordinator 副本的[累计接收请求数](../../api/metrics_interfaces.md)。请将示例中的两个 IP 地址替换为步骤2的 Coordinator Pod IP；若观测接口启用了 TLS，请使用 HTTPS 并配置相应证书。

```bash
watch -n 1 '
for ip in 10.244.233.213 10.244.102.190; do
    echo "Coordinator $ip"
    curl -fsS "http://$ip:1027/metrics?type=motor" |
        grep "^motor:coordinator_requests_received_total"
done'
```

记下两个副本的初始计数，并在另一个终端通过多条独立连接向同一个推理 Service 持续发送[推理请求](../../api/service_interfaces.md)。

**通过标准**：推理请求正常返回，且两个Coordinator副本的 `motor:coordinator_requests_received_total` 均比初始值有所增加。

## 常见问题

### 为什么第二个 Coordinator Pod 一直处于 Pending 状态？

**问题描述**

开启双活后，第一个 Coordinator Pod 已就绪，第二个 Pod 长时间处于 `Pending` 状态。

**原因分析**

两个 Coordinator Pod 必须部署在不同节点上。如果其余节点的可用资源不足、标签不符合调度要求或已被禁止调度，Kubernetes 就无法为第二个 Pod 分配节点。

**解决步骤**

1. 查看第二个 Pod 的 `Events`。如果出现 `FailedScheduling`，根据事件中的提示确认哪些调度条件未满足。

    ```bash
    kubectl describe pod <Pod名称> -n <namespace>
    ```

2. 查看节点状态和标签，确认除第一个 Pod 所在节点外，还有其他可用节点满足调度要求。

    ```bash
    kubectl get nodes --show-labels
    ```

3. 根据调度事件处理资源不足或标签不匹配的问题。若目标节点已禁止调度，请选择其他符合要求的节点。
4. 执行以下命令，确认两个 Coordinator Pod 的 `NODE` 不同，`STATUS` 均为 `Running`，且 `READY` 列显示所有容器均已就绪。

    ```bash
    kubectl get pods -n <namespace> -o wide
    ```

### 为什么只有一个 Coordinator 副本收到请求？

**问题描述**

两个 Coordinator Pod 都在运行，但持续发送推理请求时，只有一个副本的请求计数增加。

**原因分析**

- Coordinator 仍处于主备模式，只有主副本接收请求。
- 推理 Service 只有一个就绪后端，所有新连接都被分配给这个副本。
- 客户端复用同一条长连接，连接上的请求会持续发往同一个副本。

**解决步骤**

1. 检查部署时使用的 `user_config.json`，确认已关闭 Coordinator 主备并开启双活。若需修改这两个开关，请先备份配置，修改后按[部署工具说明](../../../../../examples/deployer/README.md)重新部署。以下仅列出需要核对的配置项。

    ```json
    {
      "motor_coordinator_config": {
        "standby_config": {
          "enable_master_standby": false
        },
        "dual_active_config": {
          "enable_dual_active": true
        }
      }
    }
    ```

2. 查看推理 Service 的 `Endpoints`，确认其中包含两个 Coordinator Pod 的 IP 地址。若只有一个，请按上文“检查就绪状态”核对另一个 Pod 是否就绪，并检查 Service 的 `Selector` 是否匹配两个 Pod 的标签。

    ```bash
    kubectl describe service <推理Service名称> -n <namespace>
    ```

3. 按上文“验证双活接流”中的命令记录两个副本的 `motor:coordinator_requests_received_total` 初始值，再通过多条独立连接向同一个推理 Service 持续发送推理请求。
4. 确认推理请求正常返回，且两个副本的计数都比初始值有所增加。两个副本接收的请求数无需相等。

### 如何将 Coordinator 从双活模式恢复为单副本模式？

**问题描述**

已部署双活服务，需要将 Coordinator 副本数从两个调整为一个。

**原因分析**

开启双活后，部署工具将 Coordinator 的期望副本数设为两个。手动删除一个 Pod 后，Kubernetes 会重新创建该 Pod。仅执行 `--update_config` 也不会改变副本数。

**解决步骤**

1. 备份 `user_config.json`，将 Coordinator 的主备和双活开关都设为 `false`，保留其他配置。

    ```json
    {
      "motor_coordinator_config": {
        "standby_config": {
          "enable_master_standby": false
        },
        "dual_active_config": {
          "enable_dual_active": false
        }
      }
    }
    ```

2. 按照[部署工具说明](../../../../../examples/deployer/README.md)，使用修改后的配置重新部署服务。
3. 执行以下命令，确认只有一个 Coordinator Pod 在运行且已就绪，推理 Service 的 `Endpoints` 仅包含该 Pod 的 IP 地址。

    ```bash
    kubectl get pods -n <namespace> -o wide
    kubectl describe service <推理Service名称> -n <namespace>
    ```

4. 向推理 Service 发送[推理请求](../../api/service_interfaces.md)，确认服务正常返回推理结果。
