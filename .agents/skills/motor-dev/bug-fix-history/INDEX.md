# Bug Fix History — 索引

> motor-dev skill 的**持续学习沉淀库**。调试前**先读本索引**（轻量，每条一行），命中关键词后
> 再按需读取对应案例文件（渐进式披露，避免长上下文）。**既有缺陷**修复完成后按模板新增案例；
> feature 开发过程中自引入的 bug 不记录（见下文「防噪音规则」）。

## 使用规则

### 记录时机（什么时候写）

- **修复既有缺陷**：缺陷已存在于合入代码（历史 commit/PR 引入或上线后暴露），修复循环闭环（写测试 → 修复 → 重跑通过）后记录
- **日志定位确认**：用户给出日志 → 定位出真实问题 → 先按「缺陷存在于哪个提交」判断归属（日志只是发现渠道，不改变归属），属于既有缺陷才记录 → 修复 + 测试拦截验证通过后
- 必须是**已验证**的结论（测试通过或用户确认），禁止固化猜测

### 防噪音规则（什么时候不写）

- **feature 开发自引入的 bug**：本次 feature 新代码引入、且在 feature PR 合入前修复的问题——属于正常开发迭代，不写案例、不进索引、不提 ISSUE；拦截测试仍随 feature PR 合入
- 简单 typo / 变量拼写错误 / 一次性环境问题
- 无法复现、未验证的假设
- 与已有案例关键词重合 → 更新原案例而非新增
- 无测试拦截也无复现场景的孤立修复（无法验证，无学习价值）

> 边界判断：以「缺陷存在于哪个提交」为准，不看发现时间、也不看修复随哪个 PR 交付（独立 `[fix]` 优先，就地随 feature PR 修复不影响记录）。既有代码里的缺陷（哪怕是 feature 开发中顺带发现）要记录；feature 自己新代码引入并当场修掉的，不记录。

### 案例上限

每个模块目录最多保留 **10 个**案例，超出时删除最旧/价值最低的（保留有测试拦截的），并同步更新本索引。

## 新增案例流程

1. 按模块放入 `bug-fix-history/<module>/<short-name>.md`（命名用 kebab-case，如 `negative-workload.md`）
2. 案例文件使用模板（见下），**只含案例正文**
3. 在本索引追加一行（格式见索引表）
4. 若 `INDEX.md` 或 `SKILL.md` 中有引用，同步更新

## 模板

```markdown
# [YYYY-MM-DD] <一句话标题（问题现象）>

- **现象 (Symptom)**：日志/报错/可观察行为。贴关键日志行。
- **根因 (Root cause)**：代码层面的根本原因（含文件:行号）。
- **为什么会写出 (Why)**：认知层面的教训——错误的假设？遗漏的边界？对 API/协议的误解？
- **修复 (Fix)**：改了什么（文件、关键 diff）。
- **测试拦截 (Test interception)**：新增/修改的测试用例，它如何防止回归。
- **场景 (Scenario)**：什么条件下会再次触发（输入、配置、拓扑）。
- **关键词 (Keywords)**：3-5 个检索词（模块、组件、错误特征）。
```

## 案例索引

| 日期 | 模块 | 案例 | 文件 | 关键词 |
|------|------|------|------|--------|
| 2026-12-17 | node_manager | 原生探测线程启动异常中断健康检查 | [native-probe-init.md](node_manager/native-probe-init.md) | health_generate, initialization, DP rank |
| 2026-12-15 | kv_conductor | PD 共享 L2 池场景 Decode 节点事件被 no_target_worker 丢弃且重启后中心池不补注 | [decode-node-pool-events-dropped.md](kv_conductor/decode-node-pool-events-dropped.md) | ROLE_D, hbm_ip_index, no_target_worker, memcache-pool, re_register_interval_sec |
| 2026-12-15 | kv_conductor | ZMQ 订阅 DONTWAIT 空转、Tokio 512 死锁、LINGER 泄漏与写锁护航 | [zmq-subscriber-scaling-and-linger.md](kv_conductor/zmq-subscriber-scaling-and-linger.md) | DONTWAIT, spawn_blocking, zmq::Context, ZMQ_LINGER, replay_semaphore |
| 2026-12-15 | kv_conductor | evict_pending_blocks 导致 HBM 淘汰误杀在途 offload 及多 DP 幽灵 CPU 块 | [evict-pending-blocks-ghost.md](kv_conductor/evict-pending-blocks-ghost.md) | evict_pending_blocks, offload_pool_state, ghost block, HBM eviction, multi-DP |
| 2026-12-14 | controller | 故障收集暂停误取消 token 重推连接 | [recovery-pause-cancelled-token-continuation.md](controller/recovery-pause-cancelled-token-continuation.md) | recovery_paused, token 重推, Node fault, cancel_inflight |
| 2026-12-14 | common | NodeManager 同步清理可能导致 stop 响应超时 | [nodemanager-stop-ack.md](common/nodemanager-stop-ack.md) | NodeManager, stop, SIGTERM, Application.shutdown |
| 2026-12-14 | controller | L2 软件故障基础兜底错误依赖 planner 配置组合 | [engine-dead-native-fallback.md](controller/engine-dead-native-fallback.md) | ENGINE_DEAD, level2_strategy, engine relaunch, native fallback |
| 2026-12-08 | testing | 固定延时导致 Agent Hint 驱逐单测偶发失败 | [agent-hint-idle-evict-timing.md](testing/agent-hint-idle-evict-timing.md) | Agent Hint, asyncio.Event, idle evict, fixed sleep |
| 2026-12-07 | common | Mooncake V2 逐层传输被误判为 Handoff | [mooncake-v2-layerwise-dispatch.md](common/mooncake-v2-layerwise-dispatch.md) | MooncakeConnectorV2, use_layerwise, TRIGGER |
| 2026-12-18 | node_manager | A5 standalone 误拒双协议或 P/D UBoE 配置 | [a5-standalone-mixed-transport.md](node_manager/a5-standalone-mixed-transport.md) | A5, MemCache, Device UB, host_shm, UBoE, ASCEND_GLOBAL_RESOURCE_CONFIG |
| 2026-11-28 | node_manager | 旧配置中的子连接器编号导致 vLLM 冷启动失败 | [multi-connector-child-engine-id.md](node_manager/multi-connector-child-engine-id.md) | MultiConnector, engine_id, vLLM, 旧配置 |
| 2026-11-28 | kv_conductor | ANSI 转义字节混入 conductor 日志导致采集文件不可读 | [log-ansi-escape-encoding.md](kv_conductor/log-ansi-escape-encoding.md) | tracing-subscriber, ANSI, UTF-8, show_log, 日志乱码 |
| 2026-11-25 | deployer | TUI 内部署触发 NodePort 冲突时按键无响应、界面卡死 | [tui-nodeport-prompt-raw-mode.md](deployer/tui-nodeport-prompt-raw-mode.md) | TUI, NodePort, input(), raw mode, setraw, 卡死 |
| 2026-12-25 | memcache | 定向迁移误判正常跳过，且非法计数可被当成成功 | [drain-counters.md](memcache/drain-counters.md) | NodeManager, skipped_keys, evicted_keys, failed_keys |
| 2026-11-24 | node_manager | Memcache 初始化失败后 worker 仍存活 | [memcache-init-status.md](node_manager/memcache-init-status.md) | Memcache, init, LocalService, readiness |
| 2026-12-12 | node_manager | Ascend 950 Docker 设备映射与 A5 启动脚本的 RT 卡号校验和排序 | [a5-docker-logical-device-ids.md](node_manager/a5-docker-logical-device-ids.md) | Ascend 950, Docker, ACL 107001, ASCEND_RT_VISIBLE_DEVICES, device_offset |
| 2026-11-20 | controller | 重调度后 rank 正确但 master_dp_ip 指向 rank 1 | [dp-master-rank-order.md](controller/dp-master-rank-order.md) | DP master, master_dp_ip, node_rank, reschedule |
| 2026-11-19 | controller | Pod 故障重建后 DP rank 从 0/1 漂移到 1/2 | [endpoint-rank-shift-after-pod-recreate.md](controller/endpoint-rank-shift-after-pod-recreate.md) | DP rank, endpoint id, register, pod recreate, rank slot |
| 2026-11-19 | deployer | Docker 创建前预检误拒可自动创建的目录和兼容驱动路径 | [docker-host-bind-output-dirs.md](deployer/docker-host-bind-output-dirs.md) | Docker bind, hostPath, /driver, KV Store |
| 2026-11-17 | node_manager | 恢复元数据未到齐时误探测旧 endpoint | [snapshot-prestart-probe.md](node_manager/snapshot-prestart-probe.md) | snapshot, restore, stale pod IP, probe, started_after_restore |
| 2026-11-17 | tooling | 完整 Mulan 许可头未识别外部贡献者版权 | [external-contributor-license.md](tooling/external-contributor-license.md) | check-header, copyright, Mulan, external contributor |
| 2026-11-10 | testing | Router 边缘测试未锁住失败输出与精确边界 | [router-edge-assertions.md](testing/router-edge-assertions.md) | router, terminal frame, SSE, UTF-8, abort_request |
| 2026-11-10 | deployer | Helm 策略更新脚本未通过提交检查 | [helm-policy-ci-checks.md](deployer/helm-policy-ci-checks.md) | Helm, scalingPolicy, kubeconfig, Bandit, pre-commit |
| 2026-09-29 | node_manager | Relaunch 后同一 endpoint 再次异常未触发恢复 | [relaunch-fault-episode-dedup.md](node_manager/relaunch-fault-episode-dedup.md) | NodeManager, engine relaunch, suicide freeze, abnormal dedup, repeated recovery |
| 2026-09-29 | node_manager | Prefill KV容量耗尽导致虚推误判异常 | [virtual-inference-capacity-waiting.md](node_manager/virtual-inference-capacity-waiting.md) | NodeManager, virtual inference, KV Cache, capacity waiting, false positive |
| 2026-09-28 | deployer | 快照 YAML 误删共享内存挂载 | [snapshot-shm-mount.md](deployer/snapshot-shm-mount.md) | snapshot, dshm, emptyDir, InferServiceSet |
| 2026-10-08 | deployer | 模型所需宿主 IPC 未传入 Docker/K8s | [container-host-ipc.md](deployer/container-host-ipc.md) | Docker, Kubernetes, IPC, env.json |
| 2026-10-08 | deployer | 模型目录上移后文档链接门禁失败 | [model-directory-doc-links.md](deployer/model-directory-doc-links.md) | model_configs, link-validity-check, MkDocs, CRLF, 特性文档迁移 |
| 2026-09-28 | node_manager | 恢复前旧心跳 503 误触发新实例重注册 | [snapshot-stale-heartbeat-503.md](node_manager/snapshot-stale-heartbeat-503.md) | snapshot, heartbeat, 503, reregister, start race |
| 2026-09-28 | deployer | 同机 Pod 的 IPv6 地址重复 | [a5-ipv6-same-node-address.md](deployer/a5-ipv6-same-node-address.md) | A5, IPv6, hostNetwork, 同机地址重复 |
| 2026-12-09 | common | 单容器 Render 端口规划遗漏 IPv6 监听冲突 | [render-ipv6-port-planning.md](common/render-ipv6-port-planning.md) | Render, IPv6, single_container_ports, EADDRINUSE |
| 2026-09-20 | deployer | Slurm 禁用服务泄漏占位环境变量 | [slurm-disabled-service-env-leak.md](deployer/slurm-disabled-service-env-leak.md) | Slurm, Apptainer, cleanenv, KV_CONDUCTOR_SERVICE, placeholder |
| 2026-09-16 | kv_conductor | 节点 pool replay 身份和格式分流不一致导致事件丢失 | [node-pool-replay-identity.md](kv_conductor/node-pool-replay-identity.md) | YuanRong, replay, backend_id, IpOnly, EventSource |
| 2026-09-08 | deployer | Slurm 各容器生成不同 service_id | [slurm-service-id-per-task.md](deployer/slurm-service-id-per-task.md) | Slurm, service_id, set_env_docker, tzdata, Apptainer |
| 2026-08-21 | kv_conductor | MultiConnector 顶层配置下引擎 offload 事件被静默丢弃 | `kv_conductor/multi-connector-kv-events-dropped.md` | MultiConnector、offload 事件丢失、两阶段匹配、kv_transfer_config |
| 2026-08-24 | coordinator | 实例注册接受 ID 碰撞和不完整引擎就绪 | [instance-registration-validation.md](coordinator/instance-registration-validation.md) | CRC32 collision, instance ID, Endpoint extra fields, empty models, CDP, dispatch_capabilities |
| 2026-08-24 | coordinator | Coordinator models 与 domain 包循环导入 | [domain-model-circular-import.md](coordinator/domain-model-circular-import.md) | circular import, domain __init__, models.request, lazy exports |
| 2026-08-25 | controller | 增量实例刷新失败后未及时收敛 | [incremental-refresh-set-fallback.md](controller/incremental-refresh-set-fallback.md) | EventPusher, incremental refresh, SET reconciliation, fingerprint |
| 2026-09-02 | controller | A2 linkdown 被降成 L2 无法自杀 | [a2-linkdown-nm-suicide.md](controller/a2-linkdown-nm-suicide.md) | A2, linkdown, 0x81078603, NmSuicide, PreSeparateNPU |
| 2026-09-03 | coordinator | Responses input items were rejected by Chat message validation | [responses-developer-role-rejected.md](coordinator/responses-developer-role-rejected.md) | coordinator, responses, input-item, developer-role, function-call-output, validation, HTTP-400 |
| 2026-09-04 | coordinator | SHM CAS 分配成功后被取消，active_tokens 永久泄漏 | [workload-ledger-orphan-leak.md](coordinator/workload-ledger-orphan-leak.md) | active_tokens leak, CancelledError, cas_add rollback, pop_residual_workloads |
| 2026-09-07 | alarm | Precision 告警测试补齐 raise/clear 的稳定 moi 契约 | [precision-alarm-moi-test-contract.md](alarm/precision-alarm-moi-test-contract.md) | precision alarm, moi, POD_IP, raise clear, PD instance |
| 2026-09-09 | kv_conductor | map 格式 BlockStored 无法解析 | `kv_conductor/map-block-stored.md` | BlockStored, msgspec, map, deserialize_any |
| 2026-09-09 | kv_conductor | CPU/Disk 订阅器误按 vLLM 事件解析 | `kv_conductor/event-source-routing.md` | ZmqSubscriber, EventSource, PoolEvent, CPU, Disk |
| 2026-09-16 | kv_conductor | HBM→CPU 续查未按 (instance_id, dp_rank) 对齐导致跨 DP 虚高 cpu_blocks | `kv_conductor/hbm-cpu-continuation-same-dp.md` | lower_tier_lookup, continuation, instance_id, dp_rank, IpOnly, cpu_blocks |
| 2026-09-23 | controller | DP 缩容恢复竞态导致路由冻结、误缩容或跳过 ScaleP2D | [dp-scale-down-state-safety.md](controller/dp-scale-down-state-safety.md) | DP scale-down, ScaleP2D, node reboot, reconfiguration, INITIAL, WAITING_ENGINE_FAULT |
| 2026-09-23 | node_manager | NodeManager FT 代理契约漂移导致请求失败、端口冲突或虚推未迁移 | [ft-proxy-contract-drift.md](node_manager/ft-proxy-contract-drift.md) | NodeManager, FT proxy, finalize empty list, DP master, EADDRINUSE, virtual inference migration |
| 2026-09-09 | coordinator | PD 分离请求在 Decode 才因 Prefill 改写字段被拒绝 | [pd-stream-options-late-rejection.md](coordinator/pd-stream-options-late-rejection.md) | coordinator, PD separation, stream_options, min_tokens, Decode HTTP-400, KV cache expiry |
| 2026-10-14 | observability | CCAE Reporter 非法日志级别静默回退 | [ccae-invalid-log-level.md](observability/ccae-invalid-log-level.md) | CCAE Reporter, CCAE_REPORTER_LOG_LEVEL, warning, identity, rotation |
| 2026-11-24 | common | Resource message test used a field removed on master | [resource-message-merge-contract.md](common/resource-message-merge-contract.md) | resources, RegisterMsg, ranktable, pre-merge, schema drift |
| 2026-09-17 | deployer | 容器快照部署进度条停在 90% | [snapshot-progress-wait2start.md](deployer/snapshot-progress-wait2start.md) | deployer, container snapshot, progress, WAIT2START, 90% |
| 2026-09-18 | coordinator | Render HTTP 诊断丢失响应错误原因或超时阶段 | [render-http-error-body-dropped.md](coordinator/render-http-error-body-dropped.md) | render, HTTP 400, VLLMRenderClient, HTTPX, PoolTimeout |
| 2026-09-19 | coordinator | DP 统计遗漏非零 worker、相同窗口及退出尾部计数 | [dp-stats-worker-window-loss.md](coordinator/dp-stats-worker-window-loss.md) | dp_stats, worker-local Counter, repeated window, graceful disconnect |
| 2026-09-20 | deployer | 引擎补丁入口跳过及 CPU 事件跨 TP 分片误报 | [pr1008-review-fixes.md](deployer/pr1008-review-fixes.md) | apply_patches, AscendStore, TP sharding, BlockStored, CPU grain |
| 2026-09-21 | node_manager | 关闭 vLLM 启动加速仍覆盖原生引擎配置 | [disabled-startup-acceleration-overrides.md](node_manager/disabled-startup-acceleration-overrides.md) | NodeManager, vLLM startup acceleration, disabled feature, engine override |
| 2026-09-30 | coordinator | Kubernetes 主备倒换时 Coordinator Daemon 退出导致 Pod 重启 | [kubernetes-standby-no-daemon-exit.md](coordinator/kubernetes-standby-no-daemon-exit.md) | Coordinator, Kubernetes, standby, os._exit, failover |
| 2026-10-09 | coordinator | Decode 高负载拉取已超时释放的 Prefill KV 导致精度问题 | [decode-kv-fetch-timeout-mismatch.md](coordinator/decode-kv-fetch-timeout-mismatch.md) | Coordinator, Decode high load, Mooncake abort timeout, KV release, accuracy |
| 2026-10-27 | coordinator | Responses Prefill 未发送最小生成 token 约束 | [responses-prefill-min-tokens.md](coordinator/responses-prefill-min-tokens.md) | coordinator, Responses, Prefill, min_tokens, EOS |

| 2026-10-12 | deployer | vLLM 可选服务名被 Render 强制要求 | [vllm-service-name-fallback.md](deployer/vllm-service-name-fallback.md) | vLLM, served_model_name, Render, resolver, model fallback |
| 2026-10-12 | deployer | 启动脚本强制预加载 jemalloc 导致自定义算子不兼容 | [forced-jemalloc-preload.md](deployer/forced-jemalloc-preload.md) | deployer, jemalloc, LD_PRELOAD, CANN, tiling |
| 2026-10-16 | coordinator | 实例刷新遇到非法 role 时部分实例已注册 | [refresh-role-validation-partial-apply.md](coordinator/refresh-role-validation-partial-apply.md) | /instances/refresh, role validation, PDRole, partial apply, atomicity, HTTP-400, add/set/resume |
| 2026-11-18 | common | LogCollector 哨兵发送异常泄漏临时 PUSH socket | [log-collector-sentinel-socket-leak.md](common/log-collector-sentinel-socket-leak.md) | LogCollector, PUSH socket, sentinel, ZMQError, resource cleanup |
| 2026-11-04 | coordinator | Messages 空 KV 参数未终止重试与混部兜底 | [messages-null-kv-terminal.md](coordinator/messages-null-kv-terminal.md) | coordinator, messages, kv_transfer_params, terminal, hybrid fallback |
| 2026-11-04 | coordinator | Count Tokens 被误送进 PD Handoff | [anthropic-count-tokens-handoff.md](coordinator/anthropic-count-tokens-handoff.md) | count_tokens, KV handoff, recovery_paused, deadline, HTTPX |
| 2026-11-14 | coordinator | 单例实例级 monkeypatch 残留遮蔽类级 patch 致跨文件闪挂 | [pool-singleton-monkeypatch-residue.md](coordinator/pool-singleton-monkeypatch-residue.md) | HTTPClientPool, monkeypatch, singleton 残留, 测试隔离, xdist |
| 2026-12-02 | coordinator | Coordinator 就绪只看角色在池里，和真实能否路由不一致 | [routing-availability-readiness.md](coordinator/routing-availability-readiness.md) | Coordinator, /readiness, evaluate_routing_availability, 熔断, 降混布 |
| 2026-12-07 | ras_monitor | 全实例不健康判定遗漏服务未就绪 | [service-readiness.md](ras_monitor/service-readiness.md) | ras_monitor, /readiness, /instances, healthy, 1P1D |
| 2026-12-09 | common | 单容器端口规划遗漏高位 DP rank 的 KV 事件端口 | [single-container-kv-dp-ports.md](common/single-container-kv-dp-ports.md) | KV events, replay, DP rank, single_container_ports |
