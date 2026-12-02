# [2026-12-02] Coordinator 就绪只看角色在池里，和真实能否路由不一致

- **现象 (Symptom)**：P 和 D 都已纳管但协议不兼容或已被熔断时，`GET /readiness` 仍可能就绪；降混布关闭时只有 Prefill 也会被 `is_run()` 当成可服务。推理面可用性用的是另一套判断。
- **根因 (Root cause)**：管理面就绪读 `InstanceReadiness.is_run()` / `is_ready()`，只看可用池角色。选路还看熔断和调度能力是否能配成一对，代码在 `select_router_class`。
- **为什么会写出 (Why)**：就绪被定义成「角色齐了」，选路被定义成「这一跳能不能发出去」，两套条件后来分叉。
- **修复 (Fix)**：`evaluate_routing_availability` 成为唯一可路由判断。`select_router_class`、`ReadinessProbe`、推理面 `_is_available` 都用它。管理面 Service 设置 `publishNotReadyAddresses: true`，Pod 未就绪时 Controller 仍能刷新实例。
- **测试拦截 (Test interception)**：`tests/coordinator/domain/test_scheduling_readiness.py` 覆盖降混布关闭时熔断的 P/D 不就绪且推理面不可用，兼容的 P/D 两边都可用，以及 Decode 共部署随降混布热更新。
- **场景 (Scenario)**：PD 分离，降混布关闭，唯一 Decode 熔断或和 Prefill 调度能力对不上。
- **关键词 (Keywords)**：Coordinator, /readiness, evaluate_routing_availability, 熔断, 降混布
