# 2026-12-07 A5 standalone 拒绝共享池的双协议配置

- **现象**　worker 和 provider 均配置 `host_shm:device_urma` 时，启动检查报 `A5 standalone requires device_urma in both configs`，vLLM 尚未启动。
- **根因**　`motor/node_manager/core/services/memcache/standalone.py` 的 `validate_provider_config()` 将每份协议值独立与 `device_urma` 比较，只接受单一字符串。
- **原因**　校验逻辑只覆盖旧的单协议配置。A5 Device UB 的 standalone 共享池也可由 worker 和 provider 同时使用原生双协议。
- **修复**　NodeManager 同时校验两份 conf 的协议一致性和原生部署模式。旧单协议允许省略原生部署模式。标准部署脚本目前写入 `device_urma` 和 `deployment_mode=standalone`。
- **测试拦截**　`test_a5_prepare_accepts_only_matching_device_urma_transports` 覆盖新旧协议与两端不一致的情况。`test_a5_mixed_transport_requires_native_standalone_mode` 检查两个角色的原生部署模式。`test_render_memcache_pool_ownership` 核验部署器渲染结果。
- **场景**　A5 Device UB、MemCache standalone。该问题发生在 Motor 启动校验阶段，设备写入错误需另行查看数据面日志。
- **关键词**　A5、MemCache、Device UB、host_shm、协议校验。

## 2026-12-18 P/D 启用 UBoE 时独立池启动失败

- **现象**　P/D 配置 `uboe:device` 后，`prepare()` 和 `pull()` 都会在创建子进程前报 `A5 standalone requires the local Device UB profile`。
- **根因**　`motor/node_manager/core/services/memcache/standalone.py` 的 `validate_provider_config()` 拒绝任何非空的 `ASCEND_GLOBAL_RESOURCE_CONFIG`。
- **原因**　P/D 和池化共享进程环境。仅凭 P/D 的全局通信配置无法判断 MemFabric 实际使用的协议。
- **修复**　移除这一项检查，保留本地通信资源、协议和容量约束，原样传递池化开关。
- **测试拦截**　`test_a5_pd_uboe_does_not_override_memcache_transport` 校验池化开关未设置和设为 `1` 时的启动及子进程环境。`test_a5_unsupported_fabric_fails_before_spawn` 保证外部端点路径仍被拒绝。
- **场景**　A5 MemCache standalone 与 P/D 分离同时启用。启动校验通过后仍需单独验证实际建链和跨节点读写。
- **关键词**　UBoE、ASCEND_GLOBAL_RESOURCE_CONFIG、MF_DEVICE_URMA_ENABLE_UBOE。
