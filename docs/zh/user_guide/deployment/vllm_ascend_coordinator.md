# 在 vLLM Ascend 镜像中启用 Coordinator

Coordinator 接收客户端请求，并将推理分发到 Prefill（P）和 Decode（D）实例。以下示例使用 2 个 Prefill 和 2 个 Decode（2P2D），四个实例分别部署在四台主机上，HTTP 推理端口均为 `7100`。Coordinator 的推理入口为 `192.0.2.10:8000`。

| 目标 | 需要准备 |
| --- | --- |
| [基础负载均衡](#基础负载均衡) | P、D 的 HTTP 推理地址 |

以下命令使用镜像中的独立包 `mindie-motor-coord`。该包不在公开 PyPI 发布，直接执行 `python3 -m pip install mindie-motor-coord` 会因找不到发行包而失败；其它环境请从内部索引或随版本提供的离线 wheel 安装，例如 `python3 -m pip install /path/to/mindie_motor_coord-*.whl`。示例使用模型服务名 `qwen`，部署时将 `192.0.2.10` 替换为 Coordinator 容器的本机 IP，并按实际环境填写模型名和各引擎的 IP、端口。

## 基础负载均衡

**1. 启动 P、D 实例。** 启动提供同一模型的两个 Prefill 和两个 Decode，确认 Coordinator 容器能访问四个实例的 HTTP 推理端口。引擎启动参数可参考社区教程中的 P、D 启动步骤，跳过其中的 Proxy 启动命令。[vLLM Ascend 引擎部署教程](https://docs.vllm.ai/projects/ascend/zh-cn/v0.30.0/tutorials/models/DeepSeek-V4.1-Flash.html#52-1p1d-pd)

**2. 启动 Coordinator。** 在 Coordinator 容器中执行以下命令。每个 `--prefill` 或 `--decode` 注册一个实例。

```bash
python3 -m coord \
  --host 192.0.2.10 \
  --port 8000 \
  --prefill '192.0.2.11:7100' \
  --prefill '192.0.2.12:7100' \
  --decode '192.0.2.21:7100' \
  --decode '192.0.2.22:7100'
```

> 如需调整请求超时时间或实例熔断策略，可参考[附录示例](#基础负载均衡配置参数)创建 `coordinator.json`，并在上述启动命令末尾追加 `--config ./coordinator.json`。

看到 `Coordinator ready with 4 registered instances` 表示四个实例均已注册。保持 Coordinator 进程运行。完整选项见附录中的[Coordinator 命令行参数](#coordinator-命令行参数)。

**3. 验证推理。** 在同一容器另开终端，将 `qwen` 替换为实际注册的模型名后执行以下命令。

```bash
curl 'http://192.0.2.10:8000/v1/completions' \
  --request POST \
  --connect-timeout 5 \
  --max-time 120 \
  --header 'Content-Type: application/json' \
  --data '{
    "model": "qwen",
    "prompt": "The capital of France is",
    "max_tokens": 16,
    "temperature": 0.7,
    "top_p": 1.0,
    "stream": false
  }'
```

响应中的 `choices[0].text` 包含生成文本，即表示推理成功。

## 附录

### 管理接口、Layerwise Connector 与服务启停

- 管理接口仅监听 `127.0.0.1`。
- 使用 **Layerwise Connector** 时，在启动命令中追加 `--dispatch-mode cdp`，将 `POD_IP` 或 `--host` 设为 Decode 能访问的 Coordinator 地址。各 worker 的回调端口从 `worker_metaserver_base_port` 起连续分配，需对 Decode 可达。
- 完整 Motor 包也提供 `python3 -m motor.coord`。在启动终端按 Ctrl+C 可停止服务，重新运行启动命令即可再次注册实例。

### Coordinator 命令行参数

`--prefill` 和 `--decode` 均支持地址组。同一实例在一台主机上的多个端口用逗号分隔，跨主机的地址用分号分隔。含分号的地址组需用引号括起。

| 参数 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--host HOST` | 否 | `0.0.0.0` | 推理服务监听的本机 IPv4 地址。 |
| `--port PORT` | 否 | `8000` | 推理服务监听的端口，取值为 1 至 65535。 |
| `--prefill GROUP` | 是 | 无 | 每次指定一个 Prefill 实例的 HTTP 地址组。注册多个实例时重复此参数。 |
| `--decode GROUP` | 是 | 无 | 每次指定一个 Decode 实例的 HTTP 地址组。注册多个实例时重复此参数。 |
| `--config FILE` | 否 | 使用内置配置 | 加载指定的 JSON 文件，例如 `./coordinator.json`。文件中显式设置的推理地址、端口优先于对应的命令行参数。 |
| `--dispatch-mode MODE` | 否 | `cpcd` | P、D 请求分发模式，可选 `cpcd` 或 `cdp`。使用 Layerwise Connector 时选 `cdp`。 |
| `--startup-timeout SECONDS` | 否 | 120 秒 | 提交实例拓扑后等待服务就绪的最长时间，单位为秒，须为正整数。 |
| `--component-startup-timeout SECONDS` | 否 | 600 秒 | 启用 Render 或 KV Conductor 时，等待组件通过启动健康检查的最长时间，单位为秒，须为正整数。 |
| `-h`、`--help` | 否 | — | 显示当前安装版本支持的参数并退出。 |

### `coordinator.json` 示例字段

以下以 Prefill KV 亲和为例。

**Render 分词服务（`render_config`）**

| 字段 | 配置说明 |
| --- | --- |
| `enable`、`backend` | `enable` 设为 `true` 启用 Render。选择 `rust` 时镜像需提供 `vllm-rs`。使用 vLLM Python Render 时填 `python`。 |
| `endpoint` | Coordinator 在本容器内调用 Render 的 HTTP 地址。省略此字段即可使用默认值 `127.0.0.1:8100`。若端口被占用，保留 `host` 为 `127.0.0.1`，只将 `port` 改为空闲端口。 |
| `launch_args` | `model` 填写容器内的模型目录，`served_model_name` 填写 P、D 对外提供的模型名，本例为 `qwen`。 |

**P、D 调度策略（`scheduler_config`）**

| 字段 | 配置说明 |
| --- | --- |
| `prefill_scheduler_type` | 基础负载均衡默认使用 `load_balance`。本例设为 `kv_cache_affinity`，选择 Prefill 时会结合前缀缓存命中情况和实例负载。 |
| `decode_scheduler_type` | 保持默认值 `load_balance`，按负载选择 Decode 实例。 |
| `kv_conductor_config` | 配置 KV Conductor 的服务地址和 KV 事件来源，供 Coordinator 查询各 Prefill 的缓存命中情况。各字段见下表。 |

**KV Conductor（`scheduler_config.kv_conductor_config`）**

| 字段 | 配置说明 |
| --- | --- |
| `conductor_service`、`http_server_port` | Coordinator 访问 KV Conductor 的 HTTP 地址。本例在同一容器内启动该服务，地址为 `127.0.0.1:13333`。 |
| `store_backend`、`engine_type` | 分别填写部署使用的 KV 缓存后端和推理引擎，本例为 `Mooncake` 和 `vLLM`。 |
| `model_path` | 填写与 Render 的 `launch_args.model` 相同的模型目录。 |
| `block_size` | 每个 KV 缓存块的 token 数。与 Prefill 发布的主注意力 KV 事件中的块大小保持一致，本例为 `128`。 |
| `npu_endpoint` | KV Conductor 订阅 Prefill 缓存事件的地址模板。保留 `*`，Coordinator 会填入各 Prefill 的 IP。端口填写 Prefill 的 `--kv-events-config` 中配置的发布端口。 |

本例中，两台 Prefill 都在本机的 `28557` 端口发布事件。因此只需配置一次 `tcp://*:28557`，KV Conductor 就会分别连接 `tcp://192.0.2.11:28557` 和 `tcp://192.0.2.12:28557`。

### 基础负载均衡配置参数

如需自定义配置，可在执行启动命令的目录中创建 `coordinator.json`。以下示例关闭实例熔断，其余字段使用内置默认值，可按需省略。

```json
{
  "inference_workers_config": {
    "num_workers": 4
  },
  "scheduler_config": {
    "prefill_scheduler_type": "load_balance",
    "decode_scheduler_type": "load_balance"
  },
  "render_config": {
    "enable": false
  },
  "exception_config": {
    "first_token_timeout": 600,
    "decode_first_token_timeout": 480,
    "infer_timeout": 3600,
    "connect_timeout": 5
  },
  "circuit_config": {
    "enable": false
  }
}
```

| 配置项 | 字段 | 类型与取值 | 内置默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `inference_workers_config` | `num_workers` | 正整数 | `4` | 处理推理请求的进程数。 |
| `scheduler_config` | `prefill_scheduler_type` | 字符串 | `load_balance` | 按负载选择 Prefill 实例。 |
| `scheduler_config` | `decode_scheduler_type` | 字符串 | `load_balance` | 按负载选择 Decode 实例。 |
| `render_config` | `enable` | 布尔值 | `false` | 是否启用 Render 分词服务。基础负载均衡可保持关闭。 |
| `exception_config` | `first_token_timeout` | 正整数，秒 | `600` | 等待 Prefill 返回结果的超时时间。 |
| `exception_config` | `decode_first_token_timeout` | 正整数，秒 | `480` | 默认 `cpcd` 模式下，从 Prefill 完成到收到 Decode 首个完整流式事件的最长时间。非流式请求不受此项限制。 |
| `exception_config` | `infer_timeout` | 正整数，秒 | `3600` | 整个推理请求的超时时间，覆盖 P、D 两个阶段。非流式 Decode 也使用该值。 |
| `exception_config` | `connect_timeout` | 非负数，秒 | `5` | 与实例建立 TCP 连接的超时时间。设为 `0` 时沿用当前阶段的超时时间。 |
| `circuit_config` | `enable` | 布尔值 | `true` | 是否开启实例熔断。本例设为 `false`。以下三个参数仅在开启熔断时生效。修改熔断配置后需重启 Coordinator。 |
| `circuit_config` | `failure_threshold` | 正整数 | `3` | 同一实例连续失败达到该次数时触发熔断，暂停向该实例分发请求。 |
| `circuit_config` | `probe_interval_s` | 正数，秒 | `30.0` | 正常实例按此周期主动探活。实例熔断或恢复探测失败后，等待该间隔再发起下一次恢复探测。 |
| `circuit_config` | `probe_timeout_s` | 正数，秒 | `20.0` | 主动探活和恢复探测时，等待引擎完成单次生成探测的超时时间。 |
