# [2026-12-09] 单容器端口规划遗漏高位 DP rank 的 KV 事件端口

- **现象 (Symptom)**。在 Docker 单容器部署中，高位 DP rank 的 KV 事件或回放发布器可能报 `Address already in use`。
- **根因 (Root cause)**。`collect_node_manager_ports()` 只预留 NodeManager 解析出的基础端口，vLLM 发布器在基础端口上增加 DP rank。
- **为什么会写出 (Why)**。端口规划需要考虑引擎按 rank 派生的监听地址。配置中的基础端口只表示 DP rank 0 的监听端口。
- **修复 (Fix)**。用各实例的 DP 数量展开事件与回放端口，在其他组件分配端口前预留完整范围。
- **场景 (Scenario)**。Docker 单容器运行多 DP vLLM 实例，其他组件请求的 TCP 端口落入事件或回放范围。
- **关键词 (Keywords)**。KV events、replay、DP rank、single_container_ports。
