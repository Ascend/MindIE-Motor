# Metrics 运维指南

本文档面向运维人员，介绍 MindIE Motor 监控指标（Metrics）的获取方式与日常运维操作：准备环境 → Prometheus 抓取 → Grafana 看板查看。指标语义与聚合算法的设计细节见[Metrics 可观测性设计](../../design/metrics.md)；接口参数的完整定义见[指标接口](../api/metrics_interfaces.md)。

## Metrics 在系统中的位置

MindIE Motor 的监控指标由 **Coordinator 的 Obs（Observability）进程**统一汇聚并对外提供：

```text
Engine 实例 /metrics ──> Coordinator MetricsCollector（后台线程，
                         按 reuse_time 周期拉取并聚合）
                              │
                              └──> GET /metrics（唯一推荐获取途径）
                                        │
                                        └──> Controller /observability/metrics
                                             （已弃用代理：内部转发上面的 /metrics，
                                              勿新接入）
```

- Obs 进程独立于 Mgmt / 推理进程，指标查询不会影响推理链路。
- **唯一推荐获取途径是 Coordinator Obs 端口上的 `GET /metrics`**；Controller 侧的 `/observability/metrics` 是已弃用的转发代理（内部调用 Coordinator `/metrics`），仅做兼容保留。
- **当前 `/metrics` 不校验 API Key**；NodePort（默认 `31017`）暴露在集群外时请做好网络访问控制（NetworkPolicy / 安全组），或按需为 Obs 端口启用 TLS（`mgmt_tls_config.enable_tls`）。
- 默认端口：K8s 集群内使用 `coordinator_obs_port`（默认 `1027`）；集群外使用 Service `mindie-motor-coordinator-obs` 的 `nodePort`（默认 `31017`）。协议由 `mgmt_tls_config.enable_tls` 控制（`true` 为 https）。

## 请求参数速查

`GET http(s)://{IP}:{Port}/metrics`

| 参数名 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| `type` | string | `full` | 聚合视图，取值 `full` / `instance` / `role` / `dp` / `node` / `motor`（在 `full` 视图输出上只保留 Motor 自产 `motor:` 指标族）。非法取值回退为 `full`。 |
| `role` | string | 无 | 仅当 `type=role` 生效，取值 `prefill` 或 `decode`；不传返回所有角色。PD 混合部署实例按 `union` / `both` / `hybrid` 角色参与 decode 侧聚合。 |
| `format` | string | `prometheus` | 返回格式：`prometheus`（文本）或 `opentelemetry`（JSON）。非法取值返回 HTTP `400`。 |

## 五种聚合视图

五种视图对应五个聚合粒度，标签注入与用途如下（设计细节见[设计文档·五种指标视图](../../design/metrics.md#五种指标视图)）。参数表中的 `motor` 取值**不是第六种聚合粒度，而是输出过滤器**：实现上先生成 `full` 视图（聚合范围与标签注入同 `full`，即服务级、不额外注入标签），再按 `motor:` 前缀整族过滤，引擎侧 `vllm:` 序列被丢弃；因此它不计入下列聚合视图：

| 视图 | 请求示例 | 聚合范围 | 注入标签 | 典型用途 |
|------|----------|----------|----------|----------|
| `full` | `GET /metrics` | SERVICE（集群级） | — | Prometheus 抓取（默认 job 即此视图） |
| `instance` | `GET /metrics?type=instance` | INSTANCE | `instance_id`、`role` | 单实例排障：定位某个实例吞吐异常 |
| `role` | `GET /metrics?type=role&role=prefill` | ROLE | `role` | Prefill 与 Decode 对比、配比评估 |
| `dp` | `GET /metrics?type=dp` | 无聚合（per-endpoint） | `dp_rank`、`role`、`instance_id`、`pod_ip` | 数据并行 rank 级细粒度排障 |
| `node` | `GET /metrics?type=node` | NODE | `pod_ip`、`role` | 节点级监控：热点节点发现 |

使用示例：

```bash
# 1. full：全量聚合指标（默认，与不带参数一致）
curl -s "http://127.0.0.1:1027/metrics" | head

# 2. instance：实例级指标，输出中带 instance_id / role 标签
curl -s "http://127.0.0.1:1027/metrics?type=instance" | grep motor:generation_tokens_per_second

# 3. role：只看 Decode 侧吞吐
curl -s "http://127.0.0.1:1027/metrics?type=role&role=decode" | grep generation_tokens_per_second

# 4. dp：按 endpoint 展示，带 dp_rank / pod_ip
curl -s "http://127.0.0.1:1027/metrics?type=dp" | grep vllm:kv_cache_usage_perc

# 5. node：按节点（pod_ip）聚合
curl -s "http://127.0.0.1:1027/metrics?type=node" | head
```

>[!NOTE]说明
>
> - `type=role` 不带 `role` 参数时，所有角色的聚合文本按角色拼接返回。
> - 「注入标签」作用于该视图聚合的样本上。各视图样本由引擎采集指标与采集侧派生速率族（如 `motor:generation_tokens_per_second`，由 Motor 从 `vllm:generation_tokens_total` 计数器差分得到，采集时注入端点样本）共同组成；注入 `instance_id` 等标签不代表该视图会输出端点级状态族。
> - Motor 端点级附加指标族（如 `motor:endpoint_state`）仅在 `full` 视图（含非法 `type` 回退）与 `type=motor` 视图输出；`instance` / `dp` / `node` 视图只含引擎采集指标与上述派生速率族的聚合。
> - `role` 视图在角色聚合之外，额外输出 CapacityPlanner 的角色利用率族 `motor:prefill_utilization` / `motor:decode_utilization`（带 `role` 标签）；`motor:active_prefill_workers`、`motor:pd_ratio_current` 等服务级派生族仅在 `full` 视图输出。

## 运维场景

### 场景一：准备环境

推荐直接使用仓库内的一键可观测性栈（Prometheus + Grafana 等），位于 `examples/features/observability/stack/`：

1. **前提条件**：运行环境、业务侧就绪、配置文件与镜像准备，见 [SERVICE_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/SERVICE_GUIDE.md) §1~§2；
2. **一键拉起**（minimal 模式包含 Prometheus + Grafana + Tempo + Loki + OTel Collector；node-exporter / cAdvisor 属于 `full` profile，用 `--full` 追加）：

   ```bash
   cd examples/features/observability/stack
   MOTOR_NAMESPACE=<namespace> ./launch.sh --minimal
   ```

3. **访问 Grafana**：<http://localhost:3000>（默认账号 `motor` / `motor`）；
4. **停止**：`./stop.sh`（切换 namespace 时先停止再重新拉起，避免复用旧的发现结果）。

不使用一键栈时，只需保证：Coordinator Obs 端口（默认 `1027`）网络可达，且 Prometheus 能访问该端口。

### 场景二：Prometheus 抓取配置

抓取配置约定见 [`examples/features/observability/stack/prometheus/prometheus.yml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/prometheus/prometheus.yml)。关键点：

- Coordinator 指标：`metrics_path: /metrics`，不同视图用不同 job 区分（`/metrics?type=instance`、`/metrics?type=role&role=prefill` 等），并打 `motor_component` / `motor_metric_scope` 标签；
- Engine 指标：直接抓 Engine 的 `/metrics`，**务必开启 `honor_labels: true`**：Engine 暴露的样本自带 `model_name`、`engine` 等应用标签，开启后 Prometheus 抓取冲突时保留应用侧标签而非改名（`exported_*`）；`instance_id` / `pd_role` 等抓取目标标签由 `static_configs` 注入；
- 抓取间隔建议 `5s`（Motor 计算指标如 TPS 依赖计数器增量，间隔过大会放大抖动）。

手动接入时，在 Prometheus 配置中添加：

```yaml
scrape_configs:
  - job_name: motor-coordinator
    metrics_path: /metrics
    static_configs:
      - targets: ["<coordinator-ip>:1027"]
        labels:
          motor_component: coordinator
          motor_metric_scope: full

  - job_name: motor-coordinator-role-prefill
    metrics_path: /metrics?type=role&role=prefill
    static_configs:
      - targets: ["<coordinator-ip>:1027"]
        labels:
          motor_component: coordinator
          motor_metric_scope: role
          role: prefill

  - job_name: motor-coordinator-role-decode
    metrics_path: /metrics?type=role&role=decode
    static_configs:
      - targets: ["<coordinator-ip>:1027"]
        labels:
          motor_component: coordinator
          motor_metric_scope: role
          role: decode

  # 可选：直接抓 Engine 原始指标（与 Coordinator 聚合序列并存，注意 PromQL 去重）
  - job_name: motor-engine
    metrics_path: /metrics
    honor_labels: true
    static_configs:
      - targets: ["<engine-ip>:<engine-port>"]
        labels:
          motor_component: engine
```

抓取是否正常，可在 Prometheus 侧验证：

```bash
# 抓取目标是否 UP
curl -s http://<prometheus>:9090/api/v1/targets | grep -o '"health":"[a-z]*"'

# 确认指标名已被采集
curl -s http://<prometheus>:9090/api/v1/label/__name__/values | tr ',' '\n' | grep motor:
```

### 场景三：Grafana 看板查看

一键栈已预置数据源与看板，使用细节见 [GRAFANA_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/GRAFANA_GUIDE.md)：

1. **数据源**：Grafana 启动时自动注入 Prometheus 数据源（Stack 内部地址）；
2. **看板**：内置看板覆盖服务总览、引擎指标与性能剖析；看板变量（`$cluster` / `$motor_metric_scope` / `$role` / `$pd_role` 等）在下拉框选择，变量取值由看板 query 自动填充；
3. **新增面板**：优先用 UI 编辑后写回 JSON（可纳入版本库），步骤见 GRAFANA_GUIDE.md §4。

## 常用 PromQL 示例

以下指标名均为接口真实输出（完整指标清单见[指标接口·主要指标](../api/metrics_interfaces.md)）。**注意**：按[场景二](#场景二prometheus-抓取配置)同时抓取 Coordinator 与 Engine 时，`vllm:*` 指标会同时存在于 Coordinator 聚合序列与 Engine 原始序列，直接 `sum()` 会重复计数——因此下列查询统一用 `{job="motor-coordinator"}` 只取聚合序列（若部署为"仅抓 Coordinator"，可去掉该过滤）：

```promql
# 1. 集群 Output TPS：对计数器求速率后按集群求和（只取 Coordinator full 视图聚合序列）
sum(rate(vllm:generation_tokens_total{job="motor-coordinator"}[1m]))

# 2. Prefill 侧 Prompt TPS（type=role 视图的 job）
sum(rate(vllm:prompt_tokens_total{job="motor-coordinator-role-prefill"}[1m]))

# 3. 排队深度：当前排队等待的请求总数（仅 Coordinator 聚合序列）
sum(vllm:num_requests_waiting{job="motor-coordinator"})

# 4. 实例可用性：UP 的 Engine 实例数
#    （up 序列按抓取 job 计数；motor-.* 会把 full/role 等 Coordinator job 也算进去，
#      统计的是抓取目标数而非实例数，故只取 motor-engine）
count(up{job="motor-engine"} == 1)

# 5. KV Cache 平均使用率（仅 Coordinator 聚合序列）
avg(vllm:kv_cache_usage_perc{job="motor-coordinator"})

# 6. P99 端到端时延（时间窗口分位数，官方看板同款口径）：
#    对累计直方图 bucket 先 rate 再分位数；直接用 max(..._p99) 得到的是
#    进程生命周期累计分位数，不反映近期窗口，二者口径不同勿混用
histogram_quantile(
  0.99,
  sum(rate(vllm:e2e_request_latency_seconds_bucket{job="motor-coordinator"}[5m])) by (le)
)
```

>[!IMPORTANT]说明
>
>`vllm:*_total` 系列为 Engine 进程启动以来的累计值，跨实例求和无直接含义，计算速率请使用 `rate()` / `irate()`，不要对原始值做减法。

## 交叉链接

| 文档 | 内容 |
|------|------|
| [指标接口](../api/metrics_interfaces.md) | `GET /metrics` 参数、聚合规则、完整指标清单 |
| [服务运行状态观测接口](../api/observability_interface.md) | `/observability/inventory`、`/observability/alarms` 及已弃用的 `/observability/metrics` |
| [管理接口](../api/management_interfaces.md) | `/startup` / `/liveness` / `/readiness` / `/health` / `/instances` 等管理面接口 |
| [Metrics 可观测性设计](../../design/metrics.md) | 四层架构、五种视图、Motor 计算指标设计 |
| 可观测性一键栈（`examples/features/observability/stack/`） | [SERVICE_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/SERVICE_GUIDE.md)（拉起与停止）、[GRAFANA_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/GRAFANA_GUIDE.md)（数据源与看板） |
