# [2026-11-28] 旧配置中的子连接器编号导致 vLLM 冷启动失败

- **现象**　A5 MemCache standalone 部署中，vLLM 0.32 创建子连接器时收到重复的 `engine_id` 关键字参数。
- **根因**　`motor/node_manager/core/services/native_engine/backends/vllm/config.py` 的 `_process_multi_connector()` 已将外层编号设为当前实例 ID，但旧子项中的同名字段仍进入了 `--kv-transfer-config`。vLLM 展开该子项时还会显式传入外层编号。
- **为什么会写出**　`add_engine_id=False` 只控制 Motor 是否写入新值。复用单连接器配置时，原有字段会随子项保留下来。
- **修复**　在生成 Prefill 和 Decode 的 MultiConnector 配置时，移除每个直接子项自己的 `engine_id`，外层继续使用当前实例编号。
- **测试拦截**　`test_vllm_multi_connector_emits_engine_id_only_on_parent` 检查两个角色生成的实际启动参数，覆盖传输子项、存储子项和两者都带编号，以及子项值与实例编号相同和不同的情况。
- **场景**　把带有 `engine_id` 的单连接器配置放入 `kv_connector_extra_config.connectors`，再通过 NodeManager 拉起 Prefill 或 Decode。
- **关键词**　NodeManager、MultiConnector、engine_id、vLLM、旧配置
