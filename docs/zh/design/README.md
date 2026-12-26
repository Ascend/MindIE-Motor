# 设计文档

面向 **需要深入理解特性原理的读者**，涵盖特性的设计思路、架构决策与概念说明。

## 内容侧重

- 特性要解决什么问题、怎么设计的
- 架构层面的取舍与决策依据
- 特性间的关联与整体视图

## 与开发者指南的区别

| 设计文档 | 开发者指南 |
|---------|-----------|
| 特性原理与设计说明 | 软件实现细节 |
| 面向深度用户、架构师 | 面向代码贡献者 |
| 侧重 "为什么这么设计" | 侧重 "代码怎么写出来的" |

如果你需要查看组件类图、数据流、内部实现细节，请查看 [开发者指南](../developer_guide/README.md)。

Coordinator 调度热路径（Rust POSIX SHM 多进程原子记账、无独立 Scheduler 进程）见 [Coordinator 调度热路径 Rust 重构](coordinator_scheduler_rust.md)。

Docker-only 多容器场景下的原地 PD 角色配比切换（心跳冻结、`/metrics` 排空、端口复用及新旧 `instance_id` 切换策略）见 [原地 PD 角色切换](pd_role_switch.md)。

Agent Hint 推理侧支持（会话亲和、优先级准入、带内 `session.state` 生命周期与 cache_control 声明生命周期）见 [Agent Hint 推理侧支持：会话亲和与调度控制链路](agent_hint.md)，验证记录见 [Agent Hint 验证记录](agent_hint_verification.md)。
