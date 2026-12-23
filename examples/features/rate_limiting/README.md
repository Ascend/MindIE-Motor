# MindIE Motor 限流配置示例

本示例展示 Coordinator 推理接口的两种限流方式：**simple**（全局令牌桶）与 **olc**（按路径的配额/并发控制），并附带配置自检脚本。

## 两种方式对比

| 维度 | simple | olc |
|------|--------|-----|
| 粒度 | 全局（`scope=global`），**每个 inference worker 进程各有一只令牌桶**（`run_inference_worker_proc` 内各自构造 `SimpleRateLimiter`） | 按路径/标签维度分别限流 |
| 限流语义 | 令牌桶：`max_requests` / `window_size`，**服务总通过量约为 `max_requests × num_workers`**（`num_workers` 默认 4，与官方文档 `docs/zh/user_guide/features/fault_tolerance/rate_limiting.md` 口径一致），容量规划时勿按单桶数值估算 | `quota`（时间窗口配额）+ `concurrent`（并发上限） |
| 配置位置 | `user_config.json` 的 `rate_limit_config` 段 | 独立规则目录（`olc_config_path` 指向**目录**，目录内须含 `overload-config.properties` 与其指定的规则 JSON） |
| 额外依赖 | 无 | 需要安装 `olc` 包（未安装时自动回退 simple） |
| 适用场景 | 简单的整体过载保护 | 不同接口需要不同限流策略（如 completions 与 /v1/models 分开） |

## simple：全局限流

`config/simple_user_config.json`：

```json
{
  "motor_coordinator_config": {
    "rate_limit_config": {
      "enable_rate_limit": true,
      "provider": "simple",
      "max_requests": 1000,
      "window_size": 60,
      ...
    }
  }
}
```

**参数说明：**

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `enable_rate_limit` | 限流总开关 | `false` |
| `provider` | `simple` 或 `olc` | `simple` |
| `max_requests` | 时间窗口内最大请求数（即桶容量）；**每 Worker 一只桶，总通过量约为 `max_requests × num_workers`** | `1000` |
| `window_size` | 时间窗口大小（秒），补充速率 = `max_requests / window_size` | `60` |
| `scope` | 限流范围（当前实现为 `global`） | `global` |
| `skip_paths` | 不参与限流的路径，**前缀匹配**；显式配置会整体替换默认列表（需自行保留探针路径） | `/liveness`、`/readiness`、`/metrics` 等 |
| `error_message` | 触发限流时拒绝响应 JSON 中的 `message` 字段内容 | `too many requests, please try again later` |
| `error_status_code` | 触发限流时的 HTTP 状态码，服务启动校验范围为 `[100, 599]`（通常用 429） | `429` |
| `max_request_body_size` | 请求体大小上限（MB），`<=0` 表示不限 | `0` |
| `priority_reserve_ratio` | 为高优先级请求（Agent Hint `priority >= priority_admission_level`）保留的桶容量比例，取值 `[0, 0.9]`（与服务启动校验一致，`> 0.9` 会被 `CoordinatorConfig.validate_config()` 拒绝），`0` 表示不保留 | `0.0` |

## olc：按路径限流

`config/olc/` 包含两个文件：

- `overload-config.properties` —— OLC 中间件初始化入口：`olc.sdk.domain=coordinator`、`olc.sdk.switch=on`、`olc.stub.jsonfile.name=olc.json`（OLC 只加载 properties 指定的规则文件，**不是目录内所有 `.json`**）；
- `olc.json` —— 三条规则：completions/chat 配额（1000 次/60 秒）、completions/chat 并发上限（50）、models/responses 配额（200 次/60 秒）。

> [!NOTE] 说明
> `/v1/metaserver` 由独立的 metaserver app（`create_metaserver_app()`）提供，限流中间件只挂在推理 app 上，**对 metaserver 路径不生效**，因此示例规则选用推理面真实路径（`/v1/models`、`/v1/responses`）。

在 `user_config.json` 中指向**规则文件所在目录**：

```json
{
  "version": "v2.0",
  "motor_coordinator_config": {
    "rate_limit_config": {
      "enable_rate_limit": true,
      "provider": "olc",
      "olc_config_path": "examples/features/rate_limiting/config/olc"
    }
  }
}
```

> [!NOTE] 说明
>
> - `olc_config_path` 必须是已存在的**目录**，目录内须包含 `overload-config.properties` 与其 `olc.stub.jsonfile.name` 指定的规则 JSON，缺任一文件 OLC 初始化会失败并回退 simple（三条路径规则将不生效）。
> - `olc_config_path` 按服务**启动目录**解析相对路径，建议直接使用绝对路径，或从仓库根目录启动。
> - `provider` 选 `olc` 但 `olc_config_path` 为空或不存在时，配置校验会直接报错（见 `motor/config/coordinator.py` 的校验逻辑）。
> - `olc` 依赖包缺失时，服务会自动回退到 simple 限流并记录告警日志。
> - 规则通过 `group.tags` 匹配请求（`URL`/`Method`/`IP` 等标签），`flowControlMode` 支持 `quota`（需 `timeUnit`/`timeInterval`）、`concurrent`、`qps`、`response_quota`。
> - 同一 URL 命中多条规则时（如示例中 completions/chat 同时配了 `quota` 与 `concurrent` 两条），多条规则之间的裁决方式由 `olc` 包自身实现决定。本仓库只负责把规则文件交给 `olc`，**不含 `olc` 源码，无法在此验证是「叠加」还是「择一」**；示例因此把同一 URL 的各条规则设为**同一 `priority`**，避开「优先级不同则低优先级被遮蔽」这一确定会丢规则的情形。上线前请以实际压测的拒绝阈值为准，不要据本文档推断多规则的组合行为。

## 验证配置

不启动服务，对配置做静态预检（`--simple-json` 校验 simple 配置的结构/取值与令牌桶推导，`--olc-dir` 校验 olc 规则文件的结构/取值；后者不解析 olc 场景的 `user_config`）：

```bash
python verify_config.py
# 或指定自定义路径
python verify_config.py --simple-json /path/to/user_config.json --olc-dir /path/to/olc_dir
```

脚本执行两类检查：

1. **simple**：JSON 能加载为 `RateLimitConfig`；参数范围合法（状态码、优先级保留比例等）；令牌桶参数推导正确（`capacity == max_requests`、`refill_rate == max_requests / window_size`）；裸 `TokenBucket` 行为验证——桶预算耗尽后拒绝、随时间补充恢复放行。
2. **olc**：`olc_config_path` 是目录且包含 `overload-config.properties`；`olc.stub.jsonfile.name` 指向的规则文件存在；`olc.sdk.domain` 与规则文件 `domain` 一致；每条规则的 group/flow 结构、标签、`flowControlMode` 取值、配额参数均合法；同 URL 跨规则优先级一致。**这些是静态结构校验**，不等价于验证 `olc` 运行时的实际裁决结果。

两套配置的路径都可用 `--simple-json` / `--olc-dir` 替换，便于对你自己的配置复检。

## 与 overload_control 示例的关系

`examples/features/http/overload_control/` 是 olc 方式的最小样例；本示例在其基础上补充了 simple 方式的完整参数说明、双方式对比与配置自检脚本。两者配置格式相同，可互相参考。
