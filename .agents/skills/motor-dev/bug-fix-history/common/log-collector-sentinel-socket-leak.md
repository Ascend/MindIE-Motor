# [2026-11-18] LogCollector 停止时哨兵发送异常泄漏临时 PUSH socket

- **现象 (Symptom)**：`LogCollector.stop()` 在临时 PUSH socket 的 `connect` 或 `send` 抛出 `zmq.ZMQError` 时，后续 handler/PULL 清理仍执行，但临时 PUSH 未调用 `close(linger=0)`。关联 Issue #867，由任务 #415 的 PR !1414 检视发现。
- **根因 (Root cause)**：`motor/common/logger/log_collector.py` 的 `stop()` 将 PUSH 的关闭放在正常发送路径；异常被捕获后跳过关闭。
- **为什么会写出 (Why)**：只检查接收 socket 和 handler 的收尾会遗漏局部创建的临时资源；“后续清理执行了”不等于“所有已创建资源均已释放”。
- **修复 (Fix)**：创建前将局部 socket 初始化为 `None`，在 `finally` 中仅关闭已经成功创建的 PUSH。在 finally 内单独捕获 PUSH `close` 的 `zmq.ZMQError` 并记录 debug，避免关闭失败中断 join/handler/PULL 后续清理，保留原 stop 的异常容错语义。继续保留共享 Context，不调用 `term()`。
- **测试拦截 (Test interception)**：`tests/common/logger/test_log_collector.py::test_stop_closes_created_push_and_continues_cleanup` 参数化正常、创建失败、连接失败、发送失败四种路径，同时检查 Event、join、handler、PULL 及共享 Context。原实现连接/发送两例失败，首次修复后四例通过。PR !1500 检视补充正常发送、connect 失败、send 失败后 PUSH close 再失败三种组合；裸 finally 在三例均抛异常，增加关闭异常保护后七例及日志模块通过。
- **场景 (Scenario)**：停止收集器时接收端不可用、连接失败，或非阻塞发送触发 `zmq.Again`。测试使用 mock 传输和线程，真实 Event，不依赖硬件或时间等待。close 异常时断言其被尝试一次且剩余清理继续，不声称抛异常的 socket 已成功释放。
- **关键词 (Keywords)**：LogCollector, PUSH socket, sentinel, ZMQError, resource cleanup

2026-11-26 SIG 评审要求将 !1500 整合至任务 PR !1414；七路径回归合并至既有测试文件，不保留重复测试文件。
