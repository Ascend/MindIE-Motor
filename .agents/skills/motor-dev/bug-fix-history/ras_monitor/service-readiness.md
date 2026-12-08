# [2026-12-07] ras_monitor 全实例不健康判定遗漏服务未就绪

- **现象 (Symptom)**：关闭降级混部的 1P1D 部署中，D 不可用时 Coordinator 可以返回 HTTP 200 和 `"ready":false`。只要 P 仍健康，`ras_monitor` 的全实例不健康条件就无法命中。
- **根因 (Root cause)**：`ras_monitor.py` 中的原函数 `instances_are_all_unhealthy()` 聚合 `GET /instances` 中各实例的 `healthy`，只检测所有实例同时不健康。
- **为什么会写出 (Why)**：PD 分离的业务可用性取决于可调度的 P 和 D 组合。单个实例健康无法说明组合能否接流。
- **修复 (Fix)**：改用 Coordinator 管理端口 `GET /readiness` 的布尔 `ready` 字段判定业务状态，再按原指标与推理拨测流程处理。
- **测试拦截 (Test interception)**：`tests/examples/fault_tolerance/test_ras_monitor.py` 覆盖 HTTP 200 正文的布尔就绪状态、无效或失败响应，以及连续未就绪时仍完成指标观测窗口。
- **场景 (Scenario)**：关闭降级混部的 1P1D 部署中，唯一 D 不可用。
- **关键词 (Keywords)**：ras_monitor, /readiness, /instances, healthy, 1P1D
