# 2026-12-07 A5 standalone 拒绝共享池的双协议配置

- **现象**　worker 和 provider 均配置 `host_shm:device_urma` 时，启动检查报 `A5 standalone requires device_urma in both configs`，vLLM 尚未启动。
- **根因**　`motor/node_manager/core/services/memcache/standalone.py` 的 `validate_provider_config()` 将每份协议值独立与 `device_urma` 比较，只接受单一字符串。
- **原因**　校验逻辑只覆盖旧的单协议配置。A5 Device UB 的 standalone 共享池也可由 worker 和 provider 同时使用原生双协议。
- **修复**　部署器为 A5 standalone 渲染双协议，NodeManager 同时校验两份 conf 的协议一致性和原生部署模式。旧单协议允许省略原生部署模式。
- **测试拦截**　`test_a5_prepare_accepts_only_matching_device_urma_transports` 覆盖新旧协议与两端不一致的情况。`test_a5_mixed_transport_requires_native_standalone_mode` 检查两个角色的原生部署模式。`test_render_memcache_pool_ownership` 核验部署器渲染结果。
- **场景**　A5 Device UB、MemCache standalone。该问题发生在 Motor 启动校验阶段，设备写入错误需另行查看数据面日志。
- **关键词**　A5、MemCache、Device UB、host_shm、协议校验。
