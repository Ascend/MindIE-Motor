# [2026-12-14] NodeManager 清理耗时可能导致 Controller 误判 stop 下发失败

- **现象 (Symptom)**：停止服务超过 HTTP 读取超时时间时，Controller 无法收到停止指令的确认。
- **根因 (Root cause)**：原 `node_manager_api.py:377` 在响应前等待 `Daemon.stop()`，随后 SIGTERM 触发的 Application 关闭流程还会再次停止 Daemon。
- **为什么会写出 (Why)**：将停止工作移到线程池仍然要等待结果，接口响应时间仍包含服务清理耗时。
- **修复 (Fix)**：两个 stop 入口共享退出调度状态。成功安排 SIGTERM 即返回 200，统一由 Application 关闭模块。调度失败允许重试。
- **测试拦截 (Test interception)**：`test_stop_accepts_once_without_waiting_for_cleanup` 验证请求不执行清理且跨入口仅安排一次退出，`test_stop_can_retry_after_scheduling_failure` 验证失败后可重试。
- **场景 (Scenario)**：Controller 下发 stop 时引擎退出较慢，或重复下发停止指令。
- **关键词 (Keywords)**：NodeManager, stop, SIGTERM, Application.shutdown
