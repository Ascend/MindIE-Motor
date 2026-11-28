# [2026-11-28] Conductor 日志混入 ANSI 转义字节，show_log 采集文件看似非 UTF-8

- **现象 (Symptom)**：`show_log.sh` / `log_monitor.py` 采集到的 kv-conductor 日志每行带 `\x1b[2m…\x1b[0m \x1b[32m INFO\x1b[0m`，日志文件被识别为带转义序列的文本，阅读和检索基本不可读，被反馈为「编码不是 UTF-8」。
- **根因 (Root cause)**：`src/main.rs` 的 `tracing_subscriber::fmt()` 没有显式设置 ANSI；tracing-subscriber 默认 `with_ansi(true)`，即使 stdout 是 pipe / 文件（容器 stdout 场景）也照样写出 ESC 控制字节。
- **为什么会写出 (Why)**：默认值只在交互终端里「看起来正常」，忽略了 conductor stdout 会被 `kubectl logs -f` 原样落盘；先前只在采集端 `log_monitor.py` 打 `_strip_ansi` 补丁（e63b00dc），源头仍持续产出转义字节，一旦换采集链路或旧采集脚本就复发。
- **修复 (Fix)**：`src/main.rs` 新增 `log_ansi_enabled(stdout().is_terminal(), NO_COLOR 是否设置)`，用 `.with_ansi(ansi)` 初始化 tracing；非终端 stdout 只输出纯 UTF-8 文本，终端下仍保留颜色。
- **测试拦截 (Test interception)**：`tests/log_output_test.rs::stdout_is_plain_utf8_when_not_a_terminal` 用管道启动真实二进制，断言首行是合法 UTF-8 且不含 ESC 字节（旧代码直接失败）；`src/main.rs::tests::log_ansi_only_on_interactive_terminal_without_no_color` 覆盖 TTY / `NO_COLOR` 真值表。
- **场景 (Scenario)**：任何非 TTY 运行——K8s / Docker 容器、`kubectl logs`、重定向到文件；`RUST_LOG=info` 及以上所有级别。
- **关键词 (Keywords)**：kv_conductor, tracing-subscriber, ANSI, UTF-8, show_log, 日志乱码。
