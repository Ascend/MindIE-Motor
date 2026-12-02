# Render 分词能力部署

Render 为 Coordinator 提供分词、Chat Template 应用和多模态输入预处理，返回的 token ID 可用于上下文预算检查、[KV Cache 亲和性调度](kvcache_affinity.md)和 P/D 路由。开启 token-only Decode 时，还通过 Derender 将输出 token 解析为响应。

本文介绍 Python `vllm launch render` 的部署。Render 使用 CPU，无需分配 NPU。

## 部署前准备

- Render 使用的镜像或本地环境须已安装支持 `vllm launch render` 的 vLLM。
- 在 Render 所在环境准备可访问的模型配置、tokenizer、模板及所需的多模态处理文件。启动使用离线模式，不会自动下载文件。
- Render 的 tokenizer、模板、预处理参数及服务模型名须与推理引擎配套。

## K8s / Docker-only 部署

在已有 `user_config.json` 中合入以下配置，保留其余部署及引擎配置：

```json
{
  "motor_coordinator_config": {
    "render_config": {
      "enable": true,
      "endpoint": {"host": "127.0.0.1", "port": 8100}
    }
  }
}
```

模型目录和服务名默认从引擎配置获取，无需重复填写。`render_config.image_name` 为空时复用 Motor 部署镜像；如需独立 CPU vLLM 镜像，填写该字段。

| 场景 | 如何启动 Render | 地址与文件准备 |
|---|---|---|
| K8s | 随 Coordinator Pod 启动 sidecar | `endpoint.host` 使用回环地址；优先复用 Coordinator 已有卷，保留原有 `/mnt` 和权重目录默认挂载 |
| Docker 宿主机部署 | 部署管理面时创建配套 Render 容器 | 沿用既有 `/mnt` 和权重目录挂载 |
| Docker 云平台部署 | 按部署脚本回显单独创建容器，以 `--role render` 启动 | 管理面指定 `--render-ip <Render 所在服务器 IP>`；管理面启停不代替 Render 容器启停 |
| Docker 单容器部署 | 由容器内启动流程拉起 Render | 文件须在容器内可访问 |

按对应部署指南完成启动：[K8s](../../deployment/k8s/pd_disaggregation_deployment.md)、[Docker 宿主机](../../deployment/docker/host/pd_disaggregation_deployment.md)、[Docker 云平台](../../deployment/docker/container/pd_disaggregation_deployment.md)、[Docker 单容器](../../deployment/docker/single_container.md)。Render 参数中的路径须在其镜像或已有挂载中可访问，不根据路径自动创建额外挂载；挂载不会复制远端引擎机器上的文件。

## Coordinator 独立部署

在 `coordinator.json` 中显式填写 Render 配置：

```json
{
  "render_config": {
    "enable": true,
    "model": "/data/models/Qwen",
    "served_model_name": "qwen",
    "endpoint": {"host": "127.0.0.1", "port": 8100},
    "launch_args": {"max_model_len": 32768}
  }
}
```

将 `model` 替换为本机或当前容器内可访问的模型目录，`served_model_name` 替换为引擎实际提供的服务名，`max_model_len` 与引擎保持一致。模型目录与服务名含义不同，客户端请求的 `model` 应使用服务名。

独立部署不从 Prefill/Decode/Union 配置补齐 Render 参数。使用自定义 tokenizer、模板或解析器时，在 `launch_args` 中显式填写配套参数。

```bash
# 启动 Coordinator 及已开启的配套进程
./examples/deployer/coordinator-only.sh --config /opt/motor-coord/coordinator.json
```

其余安装、注册和启动步骤见 [Coordinator 独立部署](../../deployment/standalone.md)。Render 日志默认位于 `/tmp/motor-coord/render.log`。

## 验证是否生效

从 Coordinator 所在网络环境访问 Render；远程 Render 请替换下方地址：

```bash
curl --fail http://127.0.0.1:8100/health
curl --fail http://127.0.0.1:8100/v1/models
```

健康检查应返回 HTTP 200，模型列表应包含配置的服务名。随后向 Coordinator 发送实际 Chat/Completion 请求，结合 Coordinator 和 Render 日志确认调用成功。普通请求在 Render 不可用时可能回退本地 tokenizer，仅收到推理响应不足以证明 Render 已生效。

## 配置说明

- **启用开关**：建议显式设置 `enable`。未填写时，完整 vLLM 部署开启 KV 亲和调度会默认启用 Render；显式 `false` 可关闭。
- **参数继承**：完整部署的模型、`max_model_len` 跟随 Prefill/Union；Tool Call 和 Reasoning 参数跟随 Decode/Union；tokenizer、模板等共享参数须一致。`launch_args` 可覆盖继承值，TP、DP、KV 连接器等推理参数不会自动传给 Render。
- **地址**：`endpoint` 是 Coordinator 的连接地址，默认 `127.0.0.1:8100`。K8s 和独立部署仅允许 `127.0.0.1`、`localhost`、`::1`；Docker 独立容器支持远程 Render 地址。
- **Token-only Decode**：`enable_token_only_decode` 默认 `false`，启用分词能力无需开启。设为 `true` 后，流式与非流式 Decode 均使用 token-only Generate 和 Derender；流式 Derender 要求 vLLM >= 0.27.0。[数据混淆](../maintenance_testing_security/data_obfuscation.md)要求开启该选项。

完整字段及默认值见 [配置参考](../../configuration/config_reference.md)。
