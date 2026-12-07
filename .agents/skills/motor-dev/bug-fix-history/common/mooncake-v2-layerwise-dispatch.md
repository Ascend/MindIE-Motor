# [2026-12-07] MooncakeConnectorV2 的逐层传输被误判为 Handoff

- **现象 (Symptom)**：开启 PD 逐层传输却推导出 `prefill_handoff_decode`；先发 P 会缺少由 D 回调携带的 `remote_num_external_tokens`。
- **根因 (Root cause)**：`motor/common/resources/dispatch.py` 只按连接器类名识别协议，没有检查 V2 传输连接器的 `use_layerwise`。
- **为什么会写出 (Why)**：旧版 pull/push 使用不同类名，V2 的同一个类名却可以对应两套时序。
- **修复 (Fix)**：V2 开启逐层传输时推导 TRIGGER；关闭或缺省仍为 HANDOFF。多连接器只读传输子项 `connectors[0]`。
- **测试拦截 (Test interception)**：dispatch 分类覆盖直配、包装和池化开关隔离；NodeManager 验证上报 `concurrent_engine_sync` 与 `decode_colocation`。
- **场景 (Scenario)**：vLLM Ascend P/D 分离，使用 V2 直接连接或多连接器包装。
- **关键词 (Keywords)**：MooncakeConnectorV2, use_layerwise, TRIGGER, remote_num_external_tokens
