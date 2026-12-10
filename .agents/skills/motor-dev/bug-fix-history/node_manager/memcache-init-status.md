# 2026-11-24 Memcache 初始化失败后 worker 仍存活

- **现象**　独立 worker 的 `init(0)` 返回错误码后，进程仍进入永久等待。
- **根因**　原 `memcache/worker.py` 的 `main()` 丢弃了 `DistributedObjectStore().init(0)` 的返回值。
- **原因**　原生接口通过返回码报告建池失败。检查 Python 异常或进程是否存活会漏掉这种失败。
- **修复**　worker 持有 store，收到非零返回码时记录错误码并退出。初版 A5 独立池还在注册前核验 DRAM 容量。后续乐观启动沿用 worker 的返回码检查。
- **适用范围**　A5 standalone 和启用迁移的 A3 standalone 检查返回码。A3 关闭迁移时沿用原有行为。
- **测试拦截**　`test_worker_init_failure_exits_without_identity` 检查迁移身份发布前的失败处理，`test_worker_init_without_migration_uses_launch_policy` 用返回码 17 区分 A5 和 A3 关闭迁移时的行为。
- **场景**　NodeManager 通过子进程启动 Memcache LocalService。
- **关键词**　Memcache、init 返回码、独立进程、就绪检查。
