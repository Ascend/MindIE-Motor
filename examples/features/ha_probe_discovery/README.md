# Docker-only 主备配置示例

[`user_config.json`](user_config.json) 演示 Controller、Coordinator 的候选 IP、主备开关和多节点 ETCD 配置。它是功能配置片段，不包含完整模型和引擎配置，不能单独用于启动推理服务。

使用时，将片段按字段合并到已有的完整 `user_config.json`，保留原有模型、引擎、镜像和资源配置，不要直接替换整个文件。将示例中的 Controller、Coordinator IP、ETCD 地址及端口替换为实际环境值。

示例未开启 ETCD TLS，无需配置证书或私钥。若环境要求 TLS，按部署指南补充配置。

- [部署指南](../../../docs/zh/user_guide/deployment/docker/ha.md)：配置分发、可选 TLS 配置、启动和主备倒换验证。
- [配置参考](../../../docs/zh/user_guide/configuration/config_reference.md#service-discovery-config)：候选 IP、端口及探测参数的默认值和约束；ETCD 字段见[ETCD 配置规则](../../../docs/zh/user_guide/configuration/config_reference.md#etcd-addresses)。
