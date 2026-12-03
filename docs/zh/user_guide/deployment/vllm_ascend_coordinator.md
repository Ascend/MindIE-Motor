# 在 vLLM Ascend 镜像中启用 Coordinator

如果 vLLM Ascend 镜像已预装 `mindie-motor-coord`，可以用一条命令启动 Coordinator 并注册已有的 Prefill（P）和 Decode（D）实例。客户端向 Coordinator 的推理端口发送请求。

镜像中也可以通过 `python3 -m pip install mindie-motor-coord` 安装独立包。独立包提供 `python3 -m coord`，完整 Motor 包提供 `python3 -m motor.coord`。两者可以安装在同一个 Python 环境中。

## 准备推理实例

先启动提供同一模型的 P、D 实例，确认 Coordinator 所在容器能访问各实例的 HTTP 推理端口。如果按社区教程部署，完成 P、D 引擎启动后即可执行下一步，跳过教程中的 Proxy 启动命令。[vLLM Ascend 的 1P1D 部署示例](https://docs.vllm.ai/projects/ascend/zh-cn/v0.30.0/tutorials/models/DeepSeek-V4.1-Flash.html#52-1p1d-pd)

## 启动 Coordinator

在预装 Coordinator 的容器中执行以下命令。示例中有一个 P 实例和一个 D 实例，请将地址和端口替换为引擎实际监听的值。

```bash
python3 -m coord --host 0.0.0.0 --port 8000 \
  --prefill '192.0.2.11:7100,7101,7102,7103' \
  --decode '192.0.2.21:7100,7101,7102,7103,7104,7105,7106,7107'
```

- `--host` 和 `--port` 指定推理入口，省略时分别使用 `0.0.0.0` 和 `8000`。这两个值以独立启动命令为准。独立启动时，管理接口只监听 `127.0.0.1`。
- 使用 Layerwise Connector 时追加 `--dispatch-mode cdp`。将 `POD_IP` 或 `--host` 设为 Decode 能访问的 Coordinator 地址，并确保各 worker 的回调端口可达。端口从 `worker_metaserver_base_port` 开始连续分配，每个 worker 使用一个。
- 每个 `--prefill` 或 `--decode` 指定一个实例。同一主机的多个 HTTP 推理端口用逗号分隔。一个实例跨多台主机时，用分号连接各主机地址，并将整个参数值用引号括起，例如 `--prefill '192.0.2.11:7100,7101;192.0.2.12:7100,7101'`。
- 注册第二个同角色实例时，追加一个 `--prefill` 或 `--decode` 参数。

看到 `Coordinator ready with 2 registered instances` 表示两个实例已注册，推理入口已就绪。保持该命令在前台运行。如果管理进程异常退出，前台命令会以非零状态退出。重新执行原命令即可重新注册实例。

## 发送推理请求

在同一容器另开终端，向 Coordinator 发送请求。将 `dsv41` 替换为启动日志中 `Selected model for registration` 显示的模型名。

```bash
curl -fsS http://127.0.0.1:8000/v1/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"dsv41","prompt":"The capital of France is","max_tokens":16}'
```

响应中 `choices[0].text` 包含生成的文本，表示请求已通过 Coordinator 完成推理。测试结束后，在启动 Coordinator 的终端按 Ctrl+C 停止服务。
