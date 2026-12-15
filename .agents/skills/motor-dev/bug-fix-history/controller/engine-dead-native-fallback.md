# [2026-12-14] L2 软件故障的基础兜底错误依赖 planner 配置组合

- **现象 (Symptom)**：取消 NodeManager 自主退出后，关闭引擎重拉时 L2 策略映射对 `ENGINE_DEAD` 返回空；后续补丁通过 planner 的配置组合特判补上重配置。
- **根因 (Root cause)**：`strategy/strategy.py::level2_strategy` 在重拉关闭或不支持 `ENGINE_RESTART` 时返回 `None`。`0062eff5` 针对 grace 补特判，`1bdcd809` 又扩大为 planner 的 or 条件，没有在 L2 软件故障码映射处统一兜底。
- **为什么会写出 (Why)**：把故障码基础处置缺失当成可选恢复流程的准入问题，不断增加配置组合，而没有在故障码映射处补齐兜底。
- **修复 (Fix)**：撤除两次 planner 补丁，恢复原有编排；为 `ENGINE_DEAD` 和 `ENGINE_UNHEALTHY` 统一提供原生重配置兜底，重拉开启且支持时仍选重拉，失败沿用 `FailurePolicy.RELAUNCH` 转重配置。保留硬件码原有映射。
- **测试拦截 (Test interception)**：L2 策略矩阵覆盖两个软件故障码、快恢、缩容与重拉开关，以及重拉能力缺失；旧实现有 5 项失败。规划测试覆盖原生策略传递、grace 与默认标签、重拉失败交接；FaultManager 测试验证实际策略提交及不进入快恢暂停。
- **场景 (Scenario)**：NodeManager 引擎心跳异常达到仲裁阈值或检测到 PID 死亡，上报 `engine_status=1`，Controller 映射为 L2 `0x1000001`；引擎 FT 上报 `engine_status=2` 则映射为 L2 `0x1000002`。
- **关键词 (Keywords)**：ENGINE_DEAD, level2_strategy, engine relaunch, native fallback
