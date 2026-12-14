# [2026-12-14] 收集故障时取消了原地 token 重推的在途请求

- **现象 (Symptom)**：实例进入恢复暂停时，Coordinator 对所有在途请求发出 Node fault 取消；非 abort retry 因此无法保持原 HTTP 请求续推。
- **根因 (Root cause)**：`scheduler_client._notify_instance_refreshed` 把 `recovery_paused` 同时用作禁止新调度和取消旧请求的条件。公共恢复 owner 在选择 token 重推策略前就发布暂停，策略内部再保护连接已经太晚。
- **为什么会写出 (Why)**：混淆服务准入和在途请求生命周期；只验证暂停后新请求降级，没有验证原连接能存活到非 abort retry 完成。ADD/SET 原先只传播暂停布尔值，也会漏掉保持暂停期间的处理策略变化。
- **修复 (Fix)**：增加 `cancel_inflight`，心跳暂停、任务排队、故障收集、非 abort retry 保留连接；HBM/abort、失败重拉、缩容取消。复用 ServingOverlay 下发和既有 owner 校验，ADD/SET 同步策略变化；超时继续由已有恢复流程处理。
- **测试拦截 (Test interception)**：Scheduler 测试验证暂停时不取消旧连接且不接新请求、成功解除暂停及 abort 取消；策略测试验证下发 retry 前的取消决策，准备阶段测试防止 runner 启动前误取消；ServingOverlay 和实例管理测试覆盖 copy、过期 owner 和仅策略变化的同步。
- **场景 (Scenario)**：引擎 UNHEALTHY 后先收集 DP 故障，再执行非 abort 的 token 重推；或恢复失败转入 abort/重拉。
- **关键词 (Keywords)**：recovery_paused, token 重推, Node fault, cancel_inflight
