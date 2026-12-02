# max_tokens自适应

## 特性介绍

max_tokens 自适应特性通过 Coordinator 在请求路由前使用模型 tokenizer 计算实际输入 token 数，并在必要时缩小请求中的 `max_tokens` 或 `max_completion_tokens`，避免请求的输入 token 数与期望输出 token 数之和超过模型上下文窗口。

**收益**：从源头避免请求因超出上下文窗口被推理引擎拒绝或报错，减少无效请求与重试，提升推理服务可用性。

该功能具有以下特点：

- 对 `load_balance`、`round_robin` 和 `kv_cache_affinity` 三种调度策略均生效。
- 仅在客户端请求的输出 token 上限超出剩余上下文时进行裁剪，不会增大客户端指定的值。
- 默认关闭。关闭时 Coordinator 不修改请求，由后端推理引擎按自身规则校验上下文长度。
- 不依赖 KV Cache 亲和调度，也不要求部署 kv-conductor 服务。

### 工作原理

Coordinator 收到推理请求后，先完成 tokenization，再按以下规则计算实际输出上限：

```text
模型上下文上限 = min(p_max_seqlen, d_max_seqlen)
剩余上下文     = 模型上下文上限 - 输入 token 数
实际输出上限   = min(客户端请求的输出上限, 剩余上下文)
```

`p_max_seqlen` 或 `d_max_seqlen` 只有一个有效正整数时，使用有效值；两者均有效时取较小值，
确保请求同时满足 Prefill 和 Decode 实例的上下文约束。

例如，Prefill 和 Decode 的最大序列长度分别为 `131072` 和 `114688`，请求经 tokenizer 计算后
包含 `100000` 个输入 token，客户端指定 `max_tokens: 20000`：

```text
模型上下文上限 = min(131072, 114688) = 114688
剩余上下文     = 114688 - 100000 = 14688
实际 max_tokens = min(20000, 14688) = 14688
```

Coordinator 会将该请求的 `max_tokens` 修改为 `14688` 后再进行调度和转发。

**参数选择规则**

| 请求形式 | 参与裁剪的参数 |
|---------|---------------|
| Chat 请求包含有效的 max_completion_tokens | max_completion_tokens |
| Chat 请求未提供有效的 max_completion_tokens，但提供有效的 max_tokens | max_tokens |
| Completion 请求 | max_tokens |

当 Chat 请求同时携带 `max_completion_tokens` 和 `max_tokens` 时，只调整优先级更高的
`max_completion_tokens`，不修改 `max_tokens`。

**Token 计算**

- Chat 请求使用模型的 chat template 计算 token，并包含 `messages`、`tools`、
  `chat_template_kwargs`、`reasoning_effort` 等会影响引擎输入的字段。
- Completion 请求支持字符串 `prompt` 和 token ID 列表形式的 `prompt`。
- 同一个请求计算得到的 token ID 会被复用，避免在上下文裁剪与 KV Cache 亲和调度之间重复计算。

### 约束与限制

| 维度 | 约束说明 |
|------|---------|
| 硬件 | <ul><li>Atlas 800I A2推理服务器</li><li>Atlas 800I A3超节点服务器</li><li>Ascend 950PR&950DT系列产品<ul><li>950PR 机型，如 Atlas 850风冷超节点</li><li>Atlas 850E风冷超节点</li></ul></li></ul> |
| 部署场景 | 支持 PD 分离（Prefill 与 Decode 引擎分离）与 PD 混部（Union 引擎）部署。 |
| 引擎 | 仅支持vLLM |
| 特性互斥 | 无 |
| 软件依赖 | 各软件参考版本说明书的版本配套 |
| 其他限制 | <ul><li>Coordinator至少需要具备对该模型目录中tokenizer文件的读取权限。为确保与推理引擎使用相同版本的tokenizer，建议以只读方式挂载完整的模型目录。</li><li>该功能只调整有效的正整数 `max_tokens` 或 `max_completion_tokens`。请求未携带这些参数，或参数不是正整数时，Coordinator 不做调整。</li><li>请求中携带非正整数（如 0、负数、布尔、非 int 类型）的 `max_tokens` 或 `max_completion_tokens` 时，Coordinator 不会返回 400，而是移除该参数并记录 WARNING 日志，请求按未携带该参数处理（即按模型默认输出上限继续执行）。如需感知此类配置错误，请检查 Coordinator 日志中的 `Invalid max_tokens=` / `Invalid max_completion_tokens=` 告警。</li><li>当输入token数已经达到或超过模型上下文上限时，Coordinator 不修改输出上限，请求仍由后端推理引擎完成上下文校验并返回对应错误。</li><li>TokenizerManager 无法得到有效 token ID 时，Coordinator 不根据估算值裁剪请求，而是保留原始输出上限并交由后端推理引擎校验。</li><li>Prefill和Decode应使用兼容的tokenizer。两端 `max_model_len` 不一致时，功能始终按较小值裁剪。</li></ul> |

## 特性使用

### 环境准备

- Prefill（PD 分离）或 Union（PD 混部）引擎配置中的 `model` 必须指向 Coordinator
  可访问的模型目录，用于加载与推理引擎一致的 tokenizer。
- 使用 `examples/deployer/deploy.py` 部署时，`motor_deploy_config.weight_mount_path` 会以相同容器路径挂载到 P/D（或 Union）引擎和 Coordinator。将它配置为包含`engine_config.model` 的宿主机目录，例如模型路径为 `/data/weights/model-a` 时可配置`weight_mount_path: "/data/weights"`。Coordinator至少需要具备对该模型目录中tokenizer文件的读取权限。为确保与推理引擎使用相同版本的tokenizer，建议以只读方式挂载完整的模型目录。
- `weight_mount_path` 使用 Kubernetes `hostPath`。因此 Coordinator 可能被调度到的每一个节点上，都必须存在该宿主机路径及对应模型文件；若权重只存在于部分节点，应通过`coordinator_node_selector` 将 Coordinator 调度到可访问权重的节点。P/D（或 Union）引擎节点也需要满足同一条件。
- 使用自定义 YAML、旧版部署产物或其他部署工具时，需要在 Coordinator Pod 中显式添加与`engine_config.model` 一致的模型目录挂载；仅将权重挂载到 P/D（或 Union）引擎 Pod 不足以启用该功能。
- 必须提供有效的上下文上限。PD 分离配置会自动将 Prefill、Decode 引擎的 `max_model_len`分别填充为 `aigw.p_max_seqlen`、`aigw.d_max_seqlen`；无法自动填充时需要显式配置 `aigw`。
- 启用该功能时，每个 Coordinator Inference worker 会在启动阶段初始化进程内的`TokenizerManager` 单例，并从模型目录加载 tokenizer；不会创建独立的 tokenizer 服务进程。模型目录不可访问或 tokenizer 加载失败时，对应 Inference worker 将无法正常启动。

### 使用样例

在 user_config.json 的 `motor_coordinator_config` 字段中将`context_budget_mode`参数设置为 `on`。以下示例仅展示相关配置：

```json
{
  "motor_coordinator_config": {
    "context_budget_mode": "on",
    "scheduler_config": {
      "scheduler_type": "load_balance"
    }
  },
  "motor_engine_prefill_config": {
    "engine_type": "vllm",
    "engine_config": {
      "model": "/mnt/weight/your-model",
      "served_model_name": "your-model",
      "max_model_len": 131072
    }
  },
  "motor_engine_decode_config": {
    "engine_type": "vllm",
    "engine_config": {
      "model": "/mnt/weight/your-model",
      "served_model_name": "your-model",
      "max_model_len": 114688
    }
  }
}
```

>[!NOTE] 说明
>
>- 部署流程会从 Prefill（PD 分离）或 Union（PD 混部）引擎配置自动获取 tokenizer 的 `model_path`。
>- PD 分离场景还会从 Prefill、Decode 引擎配置获取上下文上限。无需为该功能启用 `kv-events-config` 或配置 `conductor_service`。
>- PD 混部或其他无法同时提取 Prefill、Decode 上下文上限的场景，需要在`motor_coordinator_config.aigw` 中显式配置。例如 Union 引擎的最大序列长度为 `114688`。
>
>   ```json
>   {
>     "motor_coordinator_config": {
>       "context_budget_mode": "on",
>       "aigw": {
>         "p_max_seqlen": 114688,
>         "d_max_seqlen": 114688
>       }
>     }
>   }
>   ```

配置参数说明如下：

| 参数 | 类型 | 默认值 | 必填 | 取值范围 | 说明 |
|-----|------|-------|------|---------|------|
| motor_coordinator_config.context_budget_mode | string | off | 否 | `off`、`on` | <ul><li>off：不修改请求中的输出token上限；</li><li>on：按模型剩余上下文裁剪输出token上限。</li></ul> |
| Prefill或Union的engine_config.model | string | 无 | 是 | 模型目录 | Inference worker 中 TokenizerManager 加载 tokenizer 的路径 |
| motor_engine_prefill_config.engine_config.max_model_len | int | 无 | 是 | 正整数 | Prefill 端最大序列长度 |
| motor_engine_decode_config.engine_config.max_model_len | int | 无 | 是 | 正整数 | Decode 端最大序列长度 |

完整配置字段请参考[user_config.json配置文件全量参数说明](../../configuration/config_reference.md)。

### 验证功能

发送一个输出上限大于模型剩余上下文的请求：

```bash
curl -X POST http://{coordinator-ip}:1025/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "your-model",
    "messages": [{"role": "user", "content": "your-long-prompt"}],
    "max_tokens": 20000
  }'
```

发生裁剪时，Coordinator 会输出如下 INFO 日志：

```output
Context budget clamped req_id=<request-id> parameter=max_tokens requested=20000 effective=14688 prompt_tokens=100000 max_model_len=114688
```

各字段含义如下：

| 字段 | 说明 |
|------|------|
| parameter | 本次调整的请求参数。 |
| requested | 客户端请求的输出 token 上限。 |
| effective | Coordinator 实际转发给引擎的输出 token 上限。 |
| prompt_tokens | Coordinator 使用模型 tokenizer 计算的输入 token 数。 |
| max_model_len | Prefill、Decode 上下文上限中的较小值。 |

如果请求的输出上限未超过剩余上下文，则不会打印裁剪日志，请求参数保持不变。

## 常见问题

### 开启后Coordinator启动失败

**问题描述**

开启 `max_tokens` 自适应后，Coordinator Inference worker 启动失败。

**原因分析**

Prefill 引擎配置缺少有效的 `model` 或 `max_model_len`，Decode 引擎配置缺少有效的 `max_model_len`，或 Coordinator 容器无法访问模型目录。启动配置校验要求能够获得 tokenizer 路径，以及至少一个有效的 `p_max_seqlen` 或 `d_max_seqlen`。

**解决步骤**

1. 检查 Prefill 引擎配置是否包含有效的 `model` 和 `max_model_len`。
2. 检查 Decode 引擎配置是否包含有效的 `max_model_len`。
3. 确认 Coordinator 容器能够访问模型目录。
4. 对于 `hostPath` 挂载，检查 Coordinator 实际所在节点是否存在 `weight_mount_path`。

### 请求没有发生裁剪

**问题描述**

已配置 `context_budget_mode` 为 `on`，但请求的 `max_tokens` 或 `max_completion_tokens` 未被裁剪。

**原因分析**

可能未正确开启功能、请求未携带有效的正整数参数、输出上限未超过剩余上下文，或 TokenizerManager 未完成初始化。

**解决步骤**

1. 检查 `motor_coordinator_config.context_budget_mode` 是否为 `on`。
2. 确认请求是否携带有效的正整数 `max_tokens` 或 `max_completion_tokens`。
3. 确认客户端指定的输出上限是否确实大于“模型上下文上限减去输入token数”。
4. 检查 Inference worker 日志中 TokenizerManager 是否完成初始化，以及 Coordinator 是否能够使用模型tokenizer处理当前请求。

### 为什么没有将超长输入的 max_tokens 改为1

**问题描述**

当输入本身已经用完模型上下文时，Coordinator 没有将 `max_tokens` 强制设为 `1`，而是保留原请求。

**原因分析**

当输入本身已经用完模型上下文时，不存在可用的正数输出预算。Coordinator 不会通过把 `max_tokens` 强制设为 `1` 来掩盖超长输入。

**解决步骤**

保留原请求由后端推理引擎返回上下文长度错误，据此排查输入超长问题。
