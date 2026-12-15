# 在 vLLM Ascend 镜像中启用 Coordinator

Coordinator 接收客户端请求，并将推理分发到 Prefill（P）和 Decode（D）实例。以下两种启动方式均使用 2 个 Prefill 和 2 个 Decode（2P2D），四个实例分别部署在四台主机上，HTTP 推理端口均为 `7100`。Coordinator 的推理入口为 `192.0.2.10:8000`。

| 目标 | 需要准备 |
| --- | --- |
| [基础负载均衡](#基础负载均衡) | P、D 的 HTTP 推理地址 |
| [启用 Prefill KV 亲和](#启用-prefill-kv-亲和) | P、D 的 HTTP 推理地址、Prefill 的 KV 事件端口和 `coordinator.json` |

以下命令使用镜像中的独立包 `mindie-motor-coord`。该包不在公开 PyPI 发布，直接执行 `python3 -m pip install mindie-motor-coord` 会因找不到发行包而失败；其它环境请从内部索引或随版本提供的离线 wheel 安装，例如 `python3 -m pip install /path/to/mindie_motor_coord-*.whl`。示例使用模型服务名 `qwen`，部署时将 `192.0.2.10` 替换为 Coordinator 容器的本机 IP，并按实际环境填写模型名和各引擎的 IP、端口。

## 基础负载均衡

**1. 启动 P、D 实例。** 启动提供同一模型的两个 Prefill 和两个 Decode，确认 Coordinator 容器能访问四个实例的 HTTP 推理端口。引擎启动参数可参考社区教程中的 P、D 启动步骤，跳过其中的 Proxy 启动命令。[vLLM Ascend 引擎部署教程](https://docs.vllm.ai/projects/ascend/zh-cn/v0.30.0/tutorials/models/DeepSeek-V4.1-Flash.html#52-1p1d-pd)

**2. 启动 Coordinator。** 在 Coordinator 容器中执行以下命令。每个 `--prefill` 或 `--decode` 注册一个实例。

```bash
python3 -m motor.coord \
  --host 192.0.2.10 \
  --port 8000 \
  --prefill '192.0.2.11:7100' \
  --prefill '192.0.2.12:7100' \
  --decode '192.0.2.21:7100' \
  --decode '192.0.2.22:7100'
```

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

## 启用 Prefill KV 亲和

当多个 Prefill 提供同一模型时，Coordinator 可以优先把请求发给已缓存相同前缀的 Prefill。Render 负责分词，KV Conductor 跟踪各 Prefill 的缓存，Decode 继续使用负载均衡。

**1. 检查 Coordinator 版本。** 在 Coordinator 容器中执行 `python3 -m motor.coord --help`，确认输出包含 `--config FILE`。如果缺少该选项，先更新到支持该选项的独立包或镜像。

**2. 在两个 Prefill 上启用 KV 事件。** 将以下参数追加到每个 Prefill 原有的 `vllm serve` 命令，再启动引擎。确认 KV Conductor 能访问两台 Prefill 主机的 `28557` 端口。两个 Decode 均按原有方式启动。

```bash
  --block-size 128 \
  --enable-prefix-caching \
  --kv-events-config '{
    "enable_kv_cache_events": true,
    "publisher": "zmq",
    "endpoint": "tcp://*:28557",
    "topic": "kv-events"
  }'
```

**3. 准备 `coordinator.json`。** 可以在 Coordinator 容器的当前目录新建 `coordinator.json`，粘贴下方的完整示例，也可以直接编辑随包提供的同名文件。随包文件的路径见 `python3 -m motor.coord --help` 中的 `--config FILE` 说明。

```json
{
  "render_config": {
    "enable": true,
    "backend": "rust",
    "endpoint": {
      "host": "127.0.0.1",
      "port": 8100
    },
    "launch_args": {
      "model": "/models/Qwen",
      "served_model_name": "qwen"
    }
  },
  "scheduler_config": {
    "prefill_scheduler_type": "kv_cache_affinity",
    "decode_scheduler_type": "load_balance",
    "kv_conductor_config": {
      "conductor_service": "127.0.0.1",
      "http_server_port": 13333,
      "store_backend": "Mooncake",
      "engine_type": "vLLM",
      "model_path": "/models/Qwen",
      "block_size": 128,
      "npu_endpoint": "tcp://*:28557"
    }
  }
}
```

各字段的用途见附录中的[`coordinator.json` 示例字段](#coordinatorjson-示例字段)。

> 示例中的 Rust Render 仅支持纯文本输入，使用默认启用多模态的 GLM 模型典配时，请将 `render_config.backend` 设为 `python`。[vLLM v0.34.0 Rust Render 说明](https://github.com/vllm-project/vllm/blob/v0.34.0/rust/README.md#engine-free-renderer)

**4. 加载配置并注册实例。** 在步骤 3 保存的 `coordinator.json` 所在目录执行以下命令。

```bash
python3 -m motor.coord \
  --host 192.0.2.10 \
  --port 8000 \
  --config ./coordinator.json \
  --prefill '192.0.2.11:7100' \
  --prefill '192.0.2.12:7100' \
  --decode '192.0.2.21:7100' \
  --decode '192.0.2.22:7100'
```

**5. 验证 KV 亲和。** 看到 `Coordinator ready with 4 registered instances` 后，在同一容器另开终端，向 `http://192.0.2.10:8000/v1/completions` 发送两次具有相同长前缀的请求。

- 第一次使用尚未缓存的前缀，长度至少覆盖两个缓存块（本例为 256 个 token）。请求完成后，在 Coordinator 的 Prefill 调度日志中记下选中的 `instance` 和 `endpoint`。
- 第二次保留相同前缀。查看该请求的 Prefill 调度日志，`policy=kv_cache_affinity` 表示已使用亲和策略。`matched` 大于零，且 `instance` 和 `endpoint` 与第一次相同，表示本次选中了持有该前缀缓存的 Prefill。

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
