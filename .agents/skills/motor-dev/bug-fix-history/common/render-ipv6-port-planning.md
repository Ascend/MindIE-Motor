# [2026-12-09] 单容器 Render 端口规划遗漏 IPv6 监听冲突

- **现象 (Symptom)**。配置 `endpoint.host=::1` 时，Render 可能因 `Address already in use` 启动失败。
- **根因 (Root cause)**。`motor/common/utils/single_container_ports.py` 使用 IPv4 通配地址探测 Render 端口，IPv6 Render 启动时绑定 `::`。
- **为什么会写出 (Why)**。端口号相同的 IPv4 监听和 IPv6 专用监听可以同时存在。端口探测需要使用进程实际绑定的地址族。
- **修复 (Fix)**。按 Render endpoint 选用对应的通配地址探测，并将分配结果写入 Coordinator 配置和 Render 启动环境。
- **测试拦截 (Test interception)**。使用真实 IPv6 TCP 监听占用配置端口，调用端口规划器，确认分配的端口可供 Render 绑定。
- **场景 (Scenario)**。Docker 单容器启动 Render，配置的端口已被同地址族的监听占用。
- **关键词 (Keywords)**。Render、IPv6、single_container_ports、EADDRINUSE。
