# [2026-12-25] MemCache 定向迁移误判正常跳过，且非法计数可被当成成功

- **现象**　`status=done` 时，全部跳过会被判为迁移失败，`failed_keys=false` 却能被当成零失败。
- **根因**　`motor/node_manager/core/services/memcache/migration.py` 的 `query_drain` 原先把 `skipped_keys` 计入失败，并用 `int(value or 0)` 转换计数。`any` 遇到非零值还会跳过后续校验。
- **原因**　MemCache 按每个 key 的最严重副本结果汇总。快照后源副本消失或不再可读会跳过，已搬迁的 key 也可能在 OOM 重试时被 LRU 淘汰。两种情况均允许源端完成排空。
- **修复**　`_has_drain_failures` 逐项校验 `failed_keys`、`oom_keys` 和 `cancelled_keys`。任一项大于零时将 `done` 映射到 `migration_failed`，非法计数抛出 `RuntimeError`。
- **测试拦截**　`tests/node_manager/core/services/memcache/test_lifecycle.py` 的 `test_done_*` 覆盖部分和全部跳过、重试淘汰、并存失败及后续计数非法。
- **场景**　PreStop 或整实例恢复轮询定向迁移终态。
- **关键词**　NodeManager、MemCache、skipped_keys、evicted_keys、failed_keys。
