# MindIE Motor 功能示例总览

`examples/features/` 汇总了 MindIE Motor 面向部署、运维和安全能力的可执行示例。建议先阅读对应目录的 README，再根据实际部署形态选择示例；涉及 Kubernetes、Docker 或昇腾 NPU 的示例，请在目标环境中验证后再用于生产。

## HTTP 与安全访问

- [API Key 生成与使用](http/api_key/README.md)：使用 `generate_api_key.py` 生成明文与加密 Key，并配置 Coordinator 的 API Key 校验。
- [HTTPS/TLS 加密通信](http/enable_tls/README.md)：生成 CA 与服务证书、配置 TLS 环境变量，并将证书路径接入服务配置。
- [HTTP 过载控制](http/overload_control/README.md)：通过 OLC 配置请求匹配、QPS 限流和并发保护。
- [服务限流配置](../../docs/zh/user_guide/features/fault_tolerance/rate_limiting.md)：查看 Coordinator 推理面的全局令牌桶和 OLC 配置。

## 可观测性与故障容错

- [Observability 一键栈](observability/stack/README.md)：使用 Prometheus、Grafana、Tempo 和 OTel Collector 完成指标、日志与链路观测；可从 `launch.sh --minimal` 开始。
- [Kubernetes 指标采集](observability/k8s/README.md)：通过 Prometheus Operator 的 ServiceMonitor 或采集注解接入指标，并查看 HPA 对接方式。
- [CCAE Reporter 对接与配置](../../docs/zh/user_guide/api/observability_interface.md#对接-ccae-前端平台)：配置 CCAE Reporter，将告警、日志、实例信息和 Metrics 上报到 CCAE。
- [RAS Monitor](fault_tolerance/ras_monitor/readme.md)：监控大 EP 服务健康状态，并在支持的 Kubernetes 部署中执行故障重拉；Docker-only 场景请按文档使用 `--coordinator-ip`。

## 权限与数据安全

- [Pod 权限与 seccomp](pod_permission_guide/README.md)：说明 `Unconfined`、`RuntimeDefault`、`Localhost` 三种 seccomp 配置，以及 `clone3` 兼容性排查方法。
- [Secure H2D](security/secure_h2d/README.md)：准备 KMS socket、驱动设备和安全加密依赖，启用安全的 H2D 数据通路。

## 推理与调度

- [Agentic 上下文并行](agentic/README.md)：配置、启动和验证单节点及跨节点的 Prefill Context Parallel，将长文本的预填充计算分配到多张 NPU 卡。

## 选择建议

1. 需要保护 HTTP 接口时，先阅读 API Key，再按部署环境补充 TLS。
2. 需要查看指标或链路时，先启动 Observability 一键栈，再结合 CCAE Reporter 或 Grafana 指南扩展。
3. 需要提升故障自愈能力时，先确认集群与 NPU 前置条件，再部署 RAS Monitor。
4. 遇到容器线程创建或 syscall 拦截问题时，先检查 Pod 权限文档中的 seccomp 配置。

各示例的命令、端口、配置字段和前置条件以对应目录中的 README 及仓库当前实现为准。
