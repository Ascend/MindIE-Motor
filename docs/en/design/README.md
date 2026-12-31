# Design Documents

For **readers who need a deep understanding of feature principles**, covering the design rationale, architecture decisions, and concept explanations of features.

## Content Focus

- What problem a feature solves and how it is designed
- Architecture-level trade-offs and decision basis
- Relationships among features and the overall view

## Difference from the Developer Guide

| Design documents | Developer guide |
|---------|-----------|
| Feature principles and design descriptions | Software implementation details |
| For advanced users and architects | For code contributors |
| Focuses on "why it is designed this way" | Focuses on "how the code is written" |

If you need class diagrams, data flows, or internal implementation details, see the [Developer Guide](../developer_guide/README.md).

For the Coordinator scheduling hot path (Rust POSIX SHM multiprocess atomic accounting, no separate Scheduler process), see [Coordinator Scheduling Hot Path Rust Refactor](coordinator_scheduler_rust.md).

For in-place PD role ratio switching in Docker-only multi-container scenarios (heartbeat freezing, `/metrics` draining, port reuse, and old/new `instance_id` switching strategy), see [In-Place PD Role Switching](pd_role_switch.md).

For Agent Hint inference-side support (session affinity, priority admission, in-band `session.state` lifecycle, and cache_control declaration lifecycle), see [Agent Hint Inference-Side Support: Session Affinity and Scheduling Control Links](agent_hint.md); for the verification records, see [Agent Hint Verification Records](agent_hint_verification.md).
