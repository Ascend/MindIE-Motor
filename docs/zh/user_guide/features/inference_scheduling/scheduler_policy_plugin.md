# 自定义调度策略插件快速接入

本文介绍如何编写、安装并启用一个自定义调度策略插件。API v3 插件可以分别覆盖新 pin 放置
`placement`、已有 pin 迁移 `migration` 和 endpoint 排序 `ranked`，也可以只实现其中一项；未覆盖的能力
继续由 Motor 内置策略执行。会话命中、父会话传播、epoch/stale 失效和 pin 清理始终由 Motor 根据权威状态
内部推导，插件不返回亲和状态。Motor 核心同时负责候选过滤、pin 表、共享内存、CAS 提交、迁移准入、最终
分配和负载释放。

## 环境准备

- Coordinator 已部署，并能连接可用的推理实例；Motor 版本支持调度策略 API v3。API v2 的
  `EndpointSelectionPolicy.rank()` 仍兼容，但只能覆盖 endpoint 排序。
- 已准备 `user_config.json`，以及 `pip`、`setuptools>=61` 和 `wheel`。
- 确认 Inference Worker 使用的 Python 解释器。本文的 `python` 命令均使用该解释器，插件也必须安装在同一环境。
- 未配置插件时，Motor 内置会话亲和、fresh 放置和软 pin 再平衡完整可用；插件是可选扩展，不是启用这些能力的前提。

插件只对 Router 已确定角色的候选池决策，不能切换混部或 PD 分离拓扑。受 `SchedulingConstraint` 钉扎的请求、
精度探针和 KV manage 请求保持硬约束。轮询、负载均衡、KV 缓存亲和和动态分桶仍通过原有 P/D 调度类型配置选择。

## 使用步骤

1. 编写插件。

    创建一个最小工程：

    ```text
    my_motor_policy/
    ├── pyproject.toml
    └── src/
        └── my_motor_policy/
            └── __init__.py
    ```

    下面的 API v3 示例只覆盖 endpoint 排序，按候选负载从小到大排列；会话亲和状态与放置仍使用 Motor 内置能力：

    ```python
    from motor.coordinator.scheduler.policy.api import (
        RankedCandidate,
        SchedulingDecision,
        SchedulingPolicy,
        SelectionInput,
    )


    class LeastLoadPolicy(SchedulingPolicy):
        api_version = 3

        def decide(self, selection: SelectionInput) -> SchedulingDecision:
            weight = float(self.options.get("instance_weight", 0.05))
            ranked = [
                RankedCandidate(
                    id=candidate.id,
                    score=candidate.active_tokens + weight * candidate.instance_active_tokens,
                )
                for candidate in selection.candidates
                if candidate.id not in selection.excluded
            ]
            ranked.sort(key=lambda item: (item.score, item.id.instance_id, item.id.endpoint_id))
            return SchedulingDecision(ranked=tuple(ranked))
    ```

    `selection.candidates` 包含本次角色的可用候选快照，`active_tokens` 是 endpoint 负载，
    `instance_active_tokens` 是实例负载，`options` 来自后续配置。启用会话亲和时，`selection.affinity` 还会
    提供 `AffinityContext`，包含 own/parent pin、epoch、eligible 与 gated eligible 实例、pin 计数、实例
    active tokens、`request_active_tokens`、`route_enabled`、`migration_allowed` 与 `hard_pin`。revision 与
    `placement_seq` 是 Motor 内部乐观提交元数据，不暴露给插件。
    `hard_pin=true` 时 own pin 解析绕过负载门槛且禁止迁移，新 pin 放置仍遵循门控后的 eligible。

    接口要求：

    - 继承抽象基类 `SchedulingPolicy`，声明 `api_version = 3`，实现**同步** `decide(selection)`。返回
      `SchedulingDecision` 或 `None`；异步方法会在加载阶段被拒绝。
    - `SchedulingDecision.placement`、`migration`、`ranked` 均为可选，未设置的字段（`None`）由 Motor 使用
      内置策略补齐。只返回 `placement`/`migration` 时不会接管 endpoint 排序；只返回 `ranked` 时不会影响
      Motor 内置亲和与再平衡。
    - `placement` 使用 `PlacementDecision(instance_id, endpoint_id=None)`，只用于 fresh/stale/epoch 新 pin
      放置。`instance_id` 必须位于 gated eligible，`endpoint_id` 可为 `None`；插件不返回 `mode`。Motor 使用
      per-role pin revision 条件提交，revision 冲突时当前请求直接回退内置放置（`MOTOR_SESSION_AFFINITY_PLACEMENT`
      为 `balanced` 时走三元组均衡，否则走角色常规选点），不再循环重试；分配后按实际 pin 条件写回。
    - `migration` 使用 `MigrationDecision(instance_id, migration_cost, migration_benefit)`，仅在 Motor 已
      推导出 own pin 命中且 `selection.affinity.migration_allowed=true` 时生效。目标必须与 own pin 不同、
      位于完整 eligible，own pin 仍在 eligible 且 epoch 匹配；`migration_cost` 必须有限且不小于正数
      `request_active_tokens`，`migration_benefit` 必须有限且大于 0。通过 Motor 语义校验后，仍需经过
      `RebalanceGuard` 的会话冷却和角色预算准入；`session_affinity_rebalance` 的开关与角色白名单已体现在
      `migration_allowed` 中。
    - 插件不返回 `hit/parent/fresh/stale/epoch/migrate/none`、`drop_own` 或 `expected_own`。own/parent 命中、
      stale/epoch 失效判断、旧 pin 删除和新 pin 放置时机全部由 Motor 根据权威状态推导。
    - `ranked` 必须是非空 `RankedCandidate` 元组，ID 来自本次候选、不重复且不属于 `selection.excluded`，
      `score` 必须是有限数值。Motor 使用首项，并在 API v3 的 CAS 冲突后直接回退内置路径，不再次调用插件。
    - 不要修改 Motor 状态、执行长时间阻塞操作或依赖跨 Worker 共享的插件对象。每个启用插件的 Inference
      Worker 按角色拥有独立插件进程，同一配置项覆盖多个角色时也不会共享实例。

    API v2 插件继续使用以下兼容接口，但只能覆盖 endpoint 排序：

    ```python
    from motor.coordinator.scheduler.policy.api import EndpointSelectionPolicy, RankedCandidate


    class LegacyLeastLoadPolicy(EndpointSelectionPolicy):
        api_version = 2

        def rank(self, selection):
            return [
                RankedCandidate(candidate.id, candidate.active_tokens)
                for candidate in selection.candidates
                if candidate.id not in selection.excluded
            ]
    ```

    请求长度、模型、用户、会话和亲和快照的完整字段及校验规则见
    [设计文档的“客户插件接口”章节](../../../design/scheduler_policy_plugin.md#客户插件接口)。示例中的用户/会话元数据
    不是认证的租户身份。

2. 注册并安装插件。

    在工程根目录的 `pyproject.toml` 中注册 Entry Point：

    ```toml
    [build-system]
    requires = ["setuptools>=61"]
    build-backend = "setuptools.build_meta"

    [project]
    name = "my-motor-policy"
    version = "0.1.0"
    requires-python = ">=3.11"

    [project.entry-points."mindie_motor.scheduling_policies"]
    "mycompany.least_load" = "my_motor_policy:LeastLoadPolicy"
    "mycompany.prefill_load" = "my_motor_policy:LeastLoadPolicy"
    "mycompany.decode_load" = "my_motor_policy:LeastLoadPolicy"

    [tool.setuptools.packages.find]
    where = ["src"]
    ```

    等号左边的 `mycompany.least_load` 是配置中要填写的**插件名**；右边是 `Python 模块:类名`。同一 Python
    环境中每个插件名必须唯一。这里注册三个入口名指向同一示例类，P/D 可以按名称分别配置；也可以让不同入口
    指向不同实现。其他插件依赖应在包元数据中声明，并随部署环境准备好。

    进入 `my_motor_policy/` 工程目录，构建并安装：

    ```bash
    python -m pip wheel --no-deps --no-build-isolation . -w dist
    python -m pip install dist/my_motor_policy-0.1.0-py3-none-any.whl
    ```

    安装后可先检查 Entry Point 是否可被该解释器发现，并对策略做一次本地输入/输出验证：

    ```bash
    python - <<'PY'
    from importlib.metadata import entry_points
    from motor.coordinator.scheduler.policy.api import (
        CandidateId, CandidateSnapshot, RequestContext, SelectionInput,
    )

    matches = [ep for ep in entry_points(group="mindie_motor.scheduling_policies")
               if ep.name == "mycompany.least_load"]
    assert len(matches) == 1, f"期望一个插件入口，实际找到 {len(matches)} 个"
    policy = matches[0].load()(options={"instance_weight": 0.05})
    selection = SelectionInput(
        request=RequestContext("smoke-test", "prefill", "model", 10, 20),
        candidates=(
            CandidateSnapshot(CandidateId(1, 0), 20.0, 20.0, "10.0.0.1", "vllm"),
            CandidateSnapshot(CandidateId(2, 0), 5.0, 5.0, "10.0.0.2", "vllm"),
        ),
        excluded=frozenset(),
        attempt=0,
    )
    decision = policy.decide(selection)
    assert decision and decision.ranked
    assert decision.ranked[0].id == CandidateId(2, 0), decision
    print("Entry Point 加载成功；本地示例首选 instance=2, endpoint=0")
    PY
    ```

    该检查只验证包发现和策略输出；是否被运行中的 Worker 加载及实际决策，还需执行步骤 5。

3. 容器部署。

    对于 Docker/Kubernetes，将 wheel 及其依赖放入 **Coordinator 实际使用的镜像**，并安装到启动 Motor 的
    Python 环境。下面是构建镜像时的示意；`<motor-python>` 需替换为基础镜像中 Motor 使用的解释器路径：

    ```dockerfile
    FROM <现有的-motor-运行镜像>
    COPY dist/my_motor_policy-0.1.0-py3-none-any.whl /tmp/my_motor_policy.whl
    RUN <motor-python> -m pip install --no-deps /tmp/my_motor_policy.whl
    ```

    确认构建阶段有权限向该 Python 环境安装包，并让所有运行 Inference Worker 的 Coordinator 副本使用包含
    插件的镜像。不要只在本机或单个临时容器安装：容器替换后包可能丢失。镜像更新与重启按现有部署方式执行。

4. 配置并启用插件。

    将以下配置合并到现有 `user_config.json` 的 `motor_coordinator_config.scheduler_config` 中，保留文件中
    的其他配置：

    ```json
    {
      "motor_coordinator_config": {
        "scheduler_config": {
          "prefill_scheduler_type": "load_balance",
          "decode_scheduler_type": "load_balance",
          "policy_plugin": [
            {
              "role": ["prefill"],
              "name": "mycompany.prefill_load",
              "options": {"instance_weight": 0.05},
              "timeout_ms": 100,
              "startup_timeout_ms": 5000,
              "cooldown_seconds": 30
            },
            {
              "role": ["decode"],
              "name": "mycompany.decode_load",
              "options": {"instance_weight": 0.2},
              "timeout_ms": 50,
              "startup_timeout_ms": 5000,
              "cooldown_seconds": 10
            }
          ]
        }
      }
    }
    ```

    | 配置 | 作用 |
    |------|------|
    | `role` | 必填非空数组，可选 `prefill`、`decode`、`union`、`encode`；不接受字符串，项内重复或与其他项重叠均报错 |
    | `name` | 必填非空字符串，必须与 Entry Point 名称完全一致 |
    | `options` | 传给该项各角色插件的构造函数，默认 `{}`；插件参数统一从此处传入 |
    | `timeout_ms` | 单次 `decide()`/`rank()` 交换的等待预算，默认 50 毫秒，本例 P 为 100 毫秒 |
    | `startup_timeout_ms` | 插件启动握手等待预算，默认 5000 毫秒 |
    | `cooldown_seconds` | 该角色插件故障后后台恢复前的冷却时间，默认 30 秒 |

    上例 P/D 使用不同插件名、参数和预算。若使用同名插件且配置相同，可合并：

    ```json
    {
      "policy_plugin": [
        {"role": ["prefill", "decode"], "name": "mycompany.least_load", "options": {"instance_weight": 0.05}}
      ]
    }
    ```

    合并只复用配置；P/D 仍分别拥有插件实例、子进程、锁、冷却和指标。一方繁忙或失败不会占用另一方的插件
    执行通道。也可以分两项使用相同 `name` 和不同 `options`。Union 不继承 Prefill 的插件配置：混部场景需
    显式加入 `"union"`；Encode 同理。

    保留已有内置策略：`prefill_scheduler_type` 是 P/U/E 的默认和回退策略，`decode_scheduler_type` 是 D 的
    默认和回退策略。角色未配置、插件繁忙、故障、超时或决策被拒绝时，使用对应的 Motor 内置能力。删除
    `policy_plugin` 或设为 `[]` 可禁用全部插件，不创建子进程；内置会话亲和与软 pin 再平衡仍可独立启用。
    每个 Worker 最多四个插件子进程。

    API v3 的 `placement`/`migration` 需要设置 `MOTOR_SESSION_AFFINITY=1` 且请求携带会话或父会话标识；
    只返回 `ranked` 时不受此限制。插件可仅返回 `SchedulingDecision(placement=...)`、
    `SchedulingDecision(migration=...)`、`SchedulingDecision(ranked=...)`，或组合多个字段。成功返回
    `ranked` 时不会运行内置 KV 亲和查询或动态分桶，日志中的 `matched` 和 `hit_rate` 为 `None`；只覆盖
    放置/迁移时，endpoint 排序仍按角色内置策略执行。插件不返回会话亲和状态；`AffinityContext` 中的 own/parent
    pin 只作为输入，命中、失效、清理和新 pin 放置时机由 Motor 内部推导。

    实现分层上，`policy/affinity.py` 负责纯 `BuiltinAffinityPolicy` balanced 放置，`policy/rebalance.py`
    负责 `BuiltinRebalancePolicy`/`MigrationScore` 评分；`runtime/pin_rebalance.py` 只保留角色、冷却、预算
    sidecar 准入与指标，并通过 `create_rebalance_guard_from_config()` 组装。`SessionAffinityStore` Protocol
    位于 `affinity/store.py`，进程内表与共享表统一实现；`affinity/runtime.py` 直接按协议调用，不做
    `getattr` 探测且不导入 `scheduler/runtime/*`。`domain/request_workload.py` 通过注入的 tokenizer factory
    工作，不反向 import `policy.TokenizerManager`。

    如需启用软 pin 再平衡，在 `user_config.json` 的
    `motor_coordinator_config.scheduler_config.session_affinity_rebalance` 中配置。全部 9 项参数如下，
    均通过该配置段下发：

    ```json
    {
      "motor_coordinator_config": {
        "scheduler_config": {
          "session_affinity_rebalance": {
            "enabled": true,
            "roles": ["prefill", "union"],
            "budget": 200000,
            "budget_window_s": 10,
            "cooldown_s": 30,
            "load_weight": 1.0,
            "min_cost": 0,
            "skew_ratio": 0.3,
            "state_dir": "/dev/shm"
          }
        }
      }
    }
    ```

    | 配置项 | 默认值 | 说明 |
    |------|--------|------|
    | `enabled` | `false` | 再平衡总开关；开启时要求 `budget > 0`。 |
    | `roles` | `["prefill", "union"]` | 允许迁移的角色数组；非空、无重复，可选 `prefill`/`decode`/`union`/`encode`。 |
    | `budget` | `0.0` | 每角色、每预算窗口累计 `migration_cost` 上限；有限且 `>= 0`，关闭时为 `0`，开启时必须为正数。 |
    | `budget_window_s` | `10.0` | 预算窗口（秒）；有限且 `> 0`。 |
    | `cooldown_s` | `30.0` | 同一 `(session_id, role)` 两次迁移的最小间隔（秒）；有限且 `>= 0`，`0` 表示关闭冷却。 |
    | `load_weight` | `1.0` | 内置迁移评分的负载权重；有限且 `>= 0`。 |
    | `min_cost` | `0.0` | 内置迁移评分的最小成本；有限且 `>= 0`。 |
    | `skew_ratio` | `0.3` | 内置迁移评分的相对滞回比例；有限且 `>= 0`。 |
    | `state_dir` | `/dev/shm` | 跨 Worker 预算/冷却 sidecar 目录；必须是非空、无首尾空白、无 NUL 的绝对路径，目录需存在且可写，否则准入按 `degraded` 保持原 pin。 |

    未知字段、重复角色、空角色列表、bool/非有限数值或非法 `state_dir` 会在配置校验阶段报错。不配置插件时，
    `policy/rebalance.py` 的 `BuiltinRebalancePolicy` 使用 `load_weight`/`min_cost`/`skew_ratio` 计算候选；
    API v3 插件也可在 `selection.affinity.migration_allowed=true` 时返回 `MigrationDecision`，但插件迁移和
    内置迁移都受同一配置开关/角色白名单约束，并通过 `runtime/pin_rebalance.py::RebalanceGuard` 的冷却和
    预算准入。sidecar 文件名仍使用 `MOTOR_SESSION_AFFINITY_SHM_KEY` 作为 key。

    会话亲和本身仍由下列环境变量控制：`MOTOR_SESSION_AFFINITY=1`（总开关）、
    `MOTOR_SESSION_AFFINITY_SHARED=1`（共享表）、`MOTOR_SESSION_AFFINITY_PLACEMENT`
    （Motor 内置放置 `policy`/`balanced`）、`MOTOR_SESSION_AFFINITY_ROUTE`（是否按 pin 路由）和
    `MOTOR_SESSION_AFFINITY_SHM_KEY`（共享表与 sidecar key）。`session_affinity_rebalance` 的 9 项参数不在
    这些环境变量中配置。

    内置评分对当前 pinned 实例 `A` 与每个合法目标 `B` 计算：

    ```text
    effective_cost = max(request_active_tokens, min_cost)
    benefit(B)     = load_weight * (load(A) - load(B) - skew_ratio * load(A)) - effective_cost
    ```

    仅当最高 `benefit > 0` 时尝试迁移；并列目标按内部 `placement_seq` 轮转，缺失负载按 `0`、负负载钳制为
    `0`。`load_weight=0` 时正成本使收益不为正，实际不会发生内置迁移。`min_cost` 与 `skew_ratio` 越高，
    迁移门槛越保守。

    准入账本位于
    `<state_dir>/motor_session_affinity_rebalance_<MOTOR_SESSION_AFFINITY_SHM_KEY>_s65536_v2.bin`，通过
    `flock` 在多个 Worker 间原子维护每角色预算槽与每 `(session_id, role)` 冷却戳。损坏的负/NaN `used`、
    关闭的 fd 或 I/O 失败均按 `degraded` fail-closed 并保持原 pin；进入后续预算窗口后损坏预算槽会重置。

    调优时建议先设置较小 `budget`，确认迁移成本量纲后再放宽；`cooldown_s` 用于阻止同一会话连续抖动，
    `budget_window_s` 决定预算重置周期。插件自行定义 `migration_cost` 单位时，应保证其与 `budget` 使用同一
    量纲。

    插件的 `request_active_tokens` 由 `domain/request_workload.py` 统一计算，并通过 scheduler 层注入的
    tokenizer factory 获取真实 prompt token 数。该工作负载计算路径在 Render 关闭时才会按需加载本地
    tokenizer（优先使用 `kv_conductor_config.model_path`，否则使用唯一的 `engine_config.model`）；Render
    开启时使用入口缓存的 `token_ids`，缺失时回退非零启发值，不触发本地 tokenizer。该 domain 模块不反向
    import `TokenizerManager`。

    旧草案的单对象 `policy_plugin: {"name": ..., "roles": [...]}` 会明确报迁移错误，需改为外层列表，并把键
    `roles` 改成 `role` 数组。缺少 `role`/`name`、未知键、重复角色、空 `role` 数组或非法预算都是配置错误，
    不能依靠运行时回退忽略。完整迁移示例见[设计文档](../../../design/scheduler_policy_plugin.md#旧单对象配置迁移)。

    配置完成后，按现有部署方式重启所有相关 Inference Worker。修改插件包或配置后也需要重启，运行时不会自动
    发现新插件。

5. 验证插件。

   1. **检查加载日志：** 查看每个 Inference Worker 的日志，确认 `Scheduling plugin loaded` 包含
      `name=... role=... api_version=3`（API v2 插件显示 `api_version=2`）。子进程日志还会记录包名、版本和
      Entry Point 来源。
   2. **检查决策结果：** 向推理服务发送一条经过已启用角色的正常请求。返回 `ranked` 时，在处理请求的
      Worker 日志中查找 `scheduled`，确认 `policy` 显示对应插件名；返回 `placement` 或迁移被准入时，查看
      `session affinity` 与 `session affinity rebalance admitted` 日志中的 `placement`、`affinity_policy`、
      `cost` 与 `benefit`。
   3. **检查调用指标：** 将以下地址替换为可访问的 Worker metaserver 地址及端口，然后执行该命令。

      ```bash
      WORKER_METASERVER_URL="http://127.0.0.1:12000"
      curl -fsS "$WORKER_METASERVER_URL/metrics" | grep -E '^motor_policy_(loads|calls|errors|timeouts|fallbacks)_total'
      ```

      默认端口为 `inference_workers_config.worker_metaserver_base_port + worker_index`，起始值为 `12000`。
      监听地址优先使用 `POD_IP`，否则使用 Coordinator 的监听地址；`127.0.0.1` 只是示例，不保证在容器网络中
      可访问。设置 `worker_metaserver_base_port=0` 会关闭该抓取口。

      `motor_policy_loads_total` 增加表示加载成功；`motor_policy_calls_total` 增加表示插件参与了决策。
      使用 `errors`、`timeouts` 和 `fallbacks` 检查故障或回退；查询
      `motor_policy_fallbacks_by_reason_total` 可查看具体原因，例如 `busy` 表示该 Worker 的同角色插件正在
      执行另一次调用。

      返回与 Motor 状态冲突的 `placement`/`migration` 时，日志会提示决策被拒绝并改用内置能力，但不会回收
      插件进程。启用再平衡后，还可检查 `motor_session_affinity_rebalance_total`、
      `motor_session_affinity_rebalance_target_total` 和 `motor_session_affinity_rebalance_cost`。

      指标按 Worker 和角色分别统计，Obs 不自动汇总。单次请求不一定落到正在查看的 Worker，应检查所有相关
      Worker；未启用的角色不会调用插件。

## 常见问题

| 现象 | 检查和处理 |
|------|------------|
| 提示未找到入口或匹配多个入口 | 在实际 Worker 使用的 Python 环境运行步骤 2 的 Entry Point 检查；核对插件名和安装包，移除重复注册的包。 |
| 启动后只有内置策略 | 检查配置列表是否包含请求角色、`name` 是否注册、所有 Worker 是否安装了包，以及修改后是否已重启。API v2 遇到有效 pin 或显式目标时不会调用插件；API v3 在亲和/插件调度路径上会收到决策请求（启用会话亲和时附 `AffinityContext`），显式固定目标分配或禁用插件的内部重试不调用插件。 |
| 日志提示插件失败或 `fallbacks` 增长 | 按 role/name 查找 `Scheduling plugin failed`；检查构造参数、异常、候选 ID、重复 ID、空结果和非有限分数。 |
| 日志提示 placement/migration decision rejected | 检查 `PlacementDecision` 是否选择 gated eligible 实例；检查 `MigrationDecision` 是否仅在 `migration_allowed=true` 时返回，目标与 own pin 不同、own pin 仍 eligible、epoch 匹配，`migration_cost >= request_active_tokens > 0` 且 `migration_benefit > 0`。 |
| `timeouts` 增长 | 检查 `decide()`/`rank()` 是否阻塞、执行时间及 `timeout_ms`。Worker 在插件繁忙或冷却时也会回退；预算不是端到端请求的硬时限。 |
| 指标无法访问或 `calls` 为 0 | 检查对应 Worker 的 metaserver 是否启用、地址和端口是否可达；确认请求命中该 Worker 和启用的角色。 |

插件在与 Worker 相同权限的子进程中执行，进程隔离用于故障回收，不是安全沙箱。接口、生命周期和完整回退语义
见[调度策略插件设计](../../../design/scheduler_policy_plugin.md)。
