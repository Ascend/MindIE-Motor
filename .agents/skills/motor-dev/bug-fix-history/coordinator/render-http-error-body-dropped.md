# [2026-09-18] Render HTTP 错误只留下状态码，400 原因不可见

- **现象 (Symptom)**：sidecar 返回 HTTP 400 时，Coordinator 只打 `reason=Render returned HTTP 400`，看不到 pydantic / model 校验的 body。
- **根因 (Root cause)**：`VLLMRenderClient._post_json_unchecked` 在非 2xx 时只把 `status_code` 放进异常。
- **为什么会写出 (Why)**：把 sidecar 当不透明上游，假设状态码足够分流 fallback；实际 400 的判别信息全在响应体。
- **修复 (Fix)**：异常文案改成 `f"{operation} returned HTTP {status}: {response.text}"`，现有 `reason=%s` 会带出 body。
- **测试拦截 (Test interception)**：`test_render_http_error_includes_sidecar_body`。
- **场景 (Scenario)**：Render/Derender 返回 4xx/5xx 且带 JSON/text 错误体。
- **关键词 (Keywords)**：render, HTTP 400, sidecar body, VLLMRenderClient, reason

## 2026-12-11 · Render 超时阶段丢失

- **现象 (Symptom)**。连接池等待、连接、写入和读取超时在回退日志里都显示为 `Render request timed out`。
- **根因 (Root cause)**。`VLLMRenderClient._post_json_unchecked` 将 `httpx.TimeoutException` 转换为固定错误文案，回退日志只记录该文案。
- **为什么会写出 (Why)**。统一错误类型有助于保持回退和状态码稳定，但没有单独保留诊断信息。
- **修复 (Fix)**。在错误对象中保存 HTTPX 异常类型，回退日志输出 `timeout_type`。将可用的请求 ID 作为 `X-Request-Id` 发送给 Render。
- **测试拦截 (Test interception)**。`test_render_converts_timeout_without_retrying` 检查请求头、超时类型、异常链和熔断。`test_render_failure_falls_back_to_local_chat_tokenizer` 检查回退日志和本地 tokenizer 回退。
- **场景 (Scenario)**。Render HTTP 请求在不同传输阶段超时。
- **关键词 (Keywords)**。Render, HTTPX, PoolTimeout, X-Request-Id
