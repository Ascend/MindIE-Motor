# Render 分词能力部署

Render 为 Coordinator 提供分词、Chat Template 应用和多模态输入预处理，返回的 token ID 用于上下文预算检查、[KV Cache 亲和性调度](kvcache_affinity.md)和 P/D 路由。使用 Python 后端并开启 token-only Decode 时，还通过 Derender 将输出 token 解析为响应。

## 选择后端并准备环境

Render 使用 CPU，无需分配 NPU。通过 `render_config.backend` 选择后端：

| 后端 | 启动命令 | 运行环境 | 使用范围 |
|---|---|---|---|
| `rust`（默认） | `vllm-rs render` | 提供 `python3` 和支持 `render` 子命令的 `vllm-rs` | vLLM 0.34.0 仅支持文本请求预处理，不支持多模态，不提供独立 Derender, 详细能力与限制请参见[上游说明](https://github.com/vllm-project/vllm/blob/v0.34.0/rust/README.md#engine-free-renderer)。 |
| `python` | `vllm launch render` | 安装支持该命令的 vLLM | 请求预处理，以及 token-only Decode 所需的 Derender |

Rust 启动时先查找 vLLM 包内的 `vllm-rs`，找不到时使用 `PATH` 中的命令。构建方法见 [vLLM Rust 说明](https://github.com/vllm-project/vllm/blob/main/rust/README.md)。

两种后端都需要在 Render 所在环境准备可访问的模型配置、tokenizer 和模板。启动使用离线模式，不会自动下载文件；tokenizer、模板、预处理参数和服务模型名须与推理引擎配套。

`enable_token_only_decode` 默认 `false`，仅启用分词能力时无需开启。需要使用 token-only Decode 或[数据混淆](../maintenance_testing_security/data_obfuscation.md)时，选择 `backend=python` 并设置 `enable_token_only_decode=true`；流式 Derender 要求 vLLM >= 0.27.0，当前仅 Python 后端支持，Rust 后端开启此选项会在配置校验时报错。

## 按部署方式启用

### K8s / Docker 完整部署

在已有 `user_config.json` 中合入以下配置，保留其余部署及引擎配置：

```json
{
  "motor_coordinator_config": {
    "render_config": {
      "enable": true,
      "backend": "rust",
      "endpoint": {"host": "127.0.0.1", "port": 8100}
    }
  }
}
```

`image_name` 为空时复用 `motor_deploy_config.image_name`；支持独立 CPU vLLM 镜像的部署方式可在 `render_config.image_name` 中填写镜像名，并确保镜像支持所选后端。

Docker PD 分离和混部使用 `--role management`（兼容 `--role coordinator,controller`）时，Render 与管理面共用镜像，`render_config.image_name` 须留空或与 `motor_deploy_config.image_name` 一致。启用 Render 时若两者不一致，部署器会报错，不会另建 Render 容器。

模型目录和服务名默认从引擎配置获取，无需重复填写。需要使用不同的 Render 本地目录时，在 `render_config.launch_args.model` 中指定；显式填写 `launch_args.served_model_name` 时，须与引擎服务名一致，支持字符串或字符串数组。

| 部署方式 | 启动与生命周期 | 地址和文件准备 |
|---|---|---|
| [K8s](../../deployment/k8s/pd_disaggregation_deployment.md) | 随 Coordinator Pod 启动 Render sidecar | `endpoint.host` 仅允许 `127.0.0.1`、`localhost`、`::1`；Render 监听对应地址族的通配地址，以便 Pod IP 健康探针访问。优先复用 Coordinator 已有卷，保留原有 `/mnt` 和权重目录默认挂载 |
| [Docker 宿主机](../../deployment/docker/host/pd_disaggregation_deployment.md) | 由管理容器内的 `management.py` 启停 Render | 沿用既有 `/mnt` 和权重目录挂载 |
| [Docker 云平台](../../deployment/docker/container/pd_disaggregation_deployment.md) | 由管理容器内的 `management.py` 启停 Render | 无需指定 `--render-ip`，请确保模型和分词器文件在管理容器内可访问 |
| [Docker 单容器](../../deployment/docker/single_container.md) | 由容器内启动流程拉起 Render | 文件须在容器内可访问 |

`endpoint` 是 **Coordinator 连接 Render 的地址**，默认 `127.0.0.1:8100`。Docker 独立 Render 容器允许远程 endpoint，监听地址按其地址族生成。模型、tokenizer 和模板路径须在 Render 镜像或已有挂载中可访问。

### Coordinator 独立部署

coordinator-only 使用本机或当前容器中的环境，不从 Prefill/Decode/Union 配置补齐 Render 参数。开启 Render 时，必须在 `coordinator.json` 的 `render_config.launch_args` 中显式填写本地模型目录和服务名等参数：

```json
{
  "render_config": {
    "enable": true,
    "backend": "rust",
    "endpoint": {"host": "127.0.0.1", "port": 8100},
    "launch_args": {
      "model": "/data/models/Qwen",
      "served_model_name": "qwen",
      "max_model_len": 32768
    }
  }
}
```

- `model`：本机或当前容器内可访问的模型目录。
- `served_model_name`：引擎实际提供的服务名，也是客户端请求 `model` 字段使用的值。
- `max_model_len`：与引擎保持一致；使用自定义 tokenizer、模板或解析器时，也在 `launch_args` 中显式填写配套参数。
- `endpoint.host`：仅允许 `127.0.0.1`、`localhost`、`::1`；进程按该地址监听，`localhost` 视为 `127.0.0.1`。

```bash
./examples/deployer/coordinator-only.sh --config /opt/motor-coord/coordinator.json
```

安装、引擎注册和其余启动步骤见 [Coordinator 独立部署](../../deployment/standalone.md)。Render 日志默认位于 `/tmp/motor-coord/render.log`。

## 配置启动参数

配置分为两层：

- `render_config`：控制启用、后端、镜像、连接地址、超时和 token-only Decode。建议显式设置 `enable`；省略时，vLLM 部署的 Prefill 使用 KV 亲和调度会默认启用 Render，显式 `false` 优先关闭。
- `render_config.launch_args`：填写模型目录、服务名等分词相关参数，以及所选后端特殊支持的启动参数。`model` 由启动适配层转换为位置参数；地址和端口使用 `endpoint` 配置，不放入 `launch_args`。

完整部署的参数按“Motor 默认值 → 引擎继承值 → 显式 `launch_args`”合并；coordinator-only 不继承引擎参数，需手动配置分词相关参数，且与引擎侧保持一致。显式配置不支持的参数会报错。

下表列出 Motor 接受的参数；具体取值参考对应版本的 `vllm-rs render --help` 或 `vllm launch render --help`。

| `launch_args` 参数 | Rust | Python | 完整部署的来源与约束 |
|---|---|---|---|
| `model`、`served_model_name` | 支持 | 支持 | 默认继承 Prefill/Union 的目录和引擎服务名；模型目录可覆盖，显式服务名须与引擎一致 |
| `tokenizer`、`tokenizer_mode`、`tokenizer_revision`、`chat_template`、`chat_template_content_format`、`default_chat_template_kwargs` | 支持 | 支持 | 继承 P/D 一致的值；`tokenizer_mode` 的可选值按各自后端帮助选择 |
| `max_model_len` | 支持 | 支持 | 跟随 Prefill/Union，建议与引擎一致 |
| `tool_call_parser`、`reasoning_parser` | 支持 | 支持 | 跟随 Decode/Union；Rust 默认自动识别，可显式设置 `none` 禁用 |
| `dtype`、`language_model_only`、`limit_mm_per_prompt`、`mm_processor_kwargs` | 接受参数；0.34.0 rust 版 render 仅支持文本 | 支持 | 继承 P/D 一致的值；参数实现具体以对应版本上游说明为准 |
| `revision`、`hf_config_path`、`max_logprobs`、`trust_request_chat_template`、`exclude_tools_when_tool_choice_none`、`lora_modules`、`skip_tokenizer_init` | 支持 | 支持 | 按需显式配置，不自动继承 |
| `hf_overrides` | 不支持 | 支持 | Python 默认合并 `quantization_config=null`；切换到 Rust 时须删除整个参数 |
| `renderer_num_workers` | 不支持 | 支持 | Python 默认 `4`，须为正整数；线程配置见下文 |
| `enable_auto_tool_choice`、`trust_remote_code` | 不支持 | 支持 | 仅 Python 自动继承；Rust 不继承，显式配置则报错 |
| `allowed_media_domains`、`allowed_local_media_path`、`mm_processor_cache_gb`、`disable_mm_preprocessor_cache` | 不支持 | 支持 | 按需显式配置 |
| `reasoning_effort_map`、`tool_strict_level` | 支持 | 本接入未开放 | 按需显式配置 |

例如，在完整部署的 `motor_coordinator_config.render_config` 中选择 Python 后端并配置工具解析：

```json
{
  "backend": "python",
  "launch_args": {
    "renderer_num_workers": 4,
    "enable_auto_tool_choice": true,
    "tool_call_parser": "hermes"
  }
}
```

切换后端时检查镜像和 `launch_args` 是否匹配。完整字段、类型和默认值见 [配置参考](../../configuration/config_reference.md)。

## 验证部署

1. 从 Coordinator 所在网络环境访问 Render。下面使用默认回环地址；远程部署或自定义端口时替换为实际 endpoint：

   ```bash
   curl --fail http://127.0.0.1:8100/health
   curl --fail http://127.0.0.1:8100/v1/models
   ```

   健康检查应返回 HTTP 200，模型列表应包含配置的服务名。

2. 检查 Coordinator 管理端口的 `/readiness`，确认返回 HTTP 200 且 `ready=true`，再向 Coordinator **推理端口**发送实际 Chat/Completion 请求。使用流式业务时，同时验证流式请求。

3. 结合 Coordinator 和 Render 日志确认本次请求调用 Render 成功。普通请求在 Render 不可用时可能回退本地 tokenizer，因此仅有推理响应不能证明 Render 已生效。

   若 Coordinator 记录 Render 或 Derender 超时，可查看 Render 回退日志或 Derender 告警日志中的 `request_id` 和 `timeout_type`。常见类型为 `PoolTimeout`（等待连接池）、`ConnectTimeout`（建立连接）、`WriteTimeout`（发送请求）和 `ReadTimeout`（读取响应）。Render 和 Derender 请求会通过 `X-Request-Id` 转发仅由可打印、非空白 ASCII 字符组成的请求 ID。对端记录该请求头时，可以用同一 ID 关联日志。默认 Rust Render 访问日志可能不包含此字段。

## 可选：调整线程数

默认配置即可启动，无需手动设置线程数。只有需要控制 CPU 占用或调优时，再区分后端调整：

| 后端 | 配置位置 | 默认行为 |
|---|---|---|
| Rust | Render 进程的环境变量 `TOKIO_WORKER_THREADS` | 自动选择 Tokio 运行时工作线程数；vLLM >= 0.30.0 取可用 CPU 并行度与 `32` 的较小值 |
| Python | `render_config.launch_args.renderer_num_workers` | Motor 默认设为 `4`，控制渲染线程池 |

Rust 的 Tokio 工作线程数不等价于 Python 的渲染线程池大小，也不是进程线程总上限。默认值实现见 [vLLM Rust 启动源码](https://github.com/vllm-project/vllm/blob/v0.30.0/rust/src/cmd/src/main.rs#L19-L43)。

手动将 Rust 工作线程数设为 `8` 时，按部署方式修改 Render 的运行环境，**不要写入 `launch_args`**：

- **K8s**：部署前在生成 YAML 的 `vllm-render` 容器已有 `env` 列表中追加以下条目，保留其他环境变量。重新生成 YAML 时需保留此项手动调整。

  ```yaml
  - name: TOKIO_WORKER_THREADS
    value: "8"
  ```

- **Docker 独立 Render 容器**：创建容器时，在 `docker run` 参数中添加 `-e TOKIO_WORKER_THREADS=8`。
- **coordinator-only**：Render 子进程继承启动脚本的环境：

  ```bash
  TOKIO_WORKER_THREADS=8 ./examples/deployer/coordinator-only.sh \
      --config /opt/motor-coord/coordinator.json
  ```

线程数不等于 CPU 核数或资源配额，调整时结合 Render 容器的 CPU request/limit 或宿主机可用 CPU。
