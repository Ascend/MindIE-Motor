# Token 重推快恢设计

## 概述

Token 重推的核心不是保存 KV cache，而是保存请求的 token 序列。故障发生时，引擎把在途请求从运行队列抢占回等待队列，释放 KV block、计算进度和在途输出等派生状态，只保留请求对象中的输入 token 与已确认输出 token；设备与通信恢复后，调度器以这些 token 重新 prefill，重建 KV cache，并从原上下文的最后一个 token 继续采样。整个过程中引擎进程、请求对象和 HTTP 连接均保持存活，客户端无需重新提交请求，也不会收到重复 token。

Token 重推与 [HBM UCE 快恢](hbm_uce_recover.md)共用故障感知、恢复编排和跨 DP 投票机制。Token 重推由 Motor 首轮省略 `abort` 的恢复命令触发引擎保留并重算在途请求；HBM UCE 快恢因 KV 污染在恢复命令中携带 `abort=true`，终止在途请求，清理故障数据后恢复服务。策略选择与失败回退见[引擎快恢执行策略](fast_recovery_strategy.md)。

## 模块说明

| 模块 | 说明 |
|------|------|
| Controller / FaultManager | 汇总软硬件故障，暂停实例准入，按轮次下发恢复命令并判定结果；首轮不设置 `abort`，仅当全部 DP 明确失败时发起带 `abort=true` 的第二轮 |
| Coordinator | 暂停向故障实例分配新请求，保持在途 HTTP 连接，恢复后重新开放调度 |
| NodeManager | 轮询引擎 `/v1/fault_tolerance/status`，上报各 DP 健康状态与 `ft_state`；通过 `/v1/fault_tolerance/apply` 向本地引擎转发恢复命令 |
| EngineCore / EngineCoreSentinel | 捕获推理循环异常，抢占并保留在途请求，重建 EngineCore DP 通信组，排空旧 batch，组织 Worker 恢复与跨 DP 投票，恢复后唤醒推理循环 |
| Scheduler / Request | 持有请求对象（输入与已确认输出 token）；故障时释放 KV/encoder cache 并把请求移回等待队列；恢复后按 `num_computed_tokens=0` 重算上下文 KV 并续推 |
| Worker / WorkerSentinel | 清理请求级运行态，重建 DP/TP CPU 通信组；Ascend 上停止并重启设备、重建进程组；释放故障前的 KV 传输资源 |

## 故障恢复流程

```mermaid
sequenceDiagram
    participant Q as 客户端 / Coordinator
    participant C as Controller
    participant N as NodeManager
    participant E as EngineCore / Scheduler
    participant W as Worker
    Q->>E: 长连接推理请求，持续输出 token
    W-->>E: 通信异常（灵衢链路故障）
    E->>E: on_fault：清除 resumed，驱逐故障步骤 KV，running 请求抢占回 waiting
    E-->>N: UNHEALTHY（/v1/fault_tolerance/status）
    N-->>C: 上报各 DP 状态
    C->>Q: 暂停新请求准入，保留在途连接
    Note over C: 汇总故障码，等待全部活动 DP UNHEALTHY
    C->>N: retry，同轮统一 request_id，首轮不带 abort
    N->>E: POST /v1/fault_tolerance/apply
    E->>E: _prepare_round：轮次命名、全 DP 会合，重建 DP Gloo
    E->>W: handle_ft_command → WorkerSentinel.retry
    W->>W: 停止并重启设备，清理请求运行态，重建 DP/TP 通信组
    W-->>E: WorkerRecoveryResult
    E->>E: 排空旧 batch，作废旧 KV 传输，MIN 投票
    E->>E: HEALTHY，resumed.set()
    E->>E: 重新调度 waiting 请求，重算 P+已确认输出 token 的 KV
    E-->>Q: 原连接继续输出后续 token
    E-->>N: HEALTHY
    N-->>C: 全部 DP HEALTHY
    C->>Q: 恢复新请求准入
```

引擎在本地投票通过后立即置 HEALTHY 并唤醒推理循环，开始重建 KV；Controller 确认全部 DP 健康后才恢复新请求准入。两者分别控制请求续推和实例调度。

## 引擎内 Token 重推原理

### 核心思路

Token 重推依赖生成结果的可重放性：给定 prompt 和已生成的 token 序列，模型可以重新计算上下文每一位置的 KV，并从最后一个 token 的下一个位置继续采样。因此引擎不需要保存 KV cache，只需要保存 token 序列和请求语义；KV、计算进度和在途输出都是可由 token 重新计算的派生状态。

从实现上看，Token 重推复用了调度器已有的请求抢占与重新调度路径：故障时按正常 preemption 把请求放回 waiting 队列，恢复后按正常 prefill 重新计算。Token 重推新增的是故障时刻的 `recompute` 策略、恢复命令编排和 Worker 通信恢复。

引擎侧的完整调用链如下：

```text
EngineCoreSentinel.on_fault()            # 故障时刻
├── _clear_contaminated_blocks()         # 驱逐故障步骤可能写入的 KV block
├── Scheduler._preempt_request()         # 释放 KV/encoder cache，num_computed_tokens=0，移回 waiting
└── 状态上报 DIAGNOSING → UNHEALTHY      # NodeManager 轮询可见

EngineCoreSentinel.retry()               # Motor 下发的恢复命令
├── _prepare_round()                     # 本轮 request_id、DP 会合、recovery store 端口
├── [abort=true] finish_requests()       # 第二轮才终止请求并返回 abort 输出
├── _reinit_groups()                     # 重建 EngineCore DP Gloo 通信组
├── collective_rpc(handle_ft_command)    # Worker：停/启设备、清理运行态、重建 DP/TP 通信组
├── _drain_batch_queue()                 # 丢弃旧 token 输出，补收 KV 传输结果
├── all_reduce(MIN)                      # 全 DP 投票，任一失败则本轮失败
└── _mark_healthy()                      # HEALTHY，resumed.set()

busy_loop 恢复
└── Scheduler.schedule()                 # 重新 prefill P+已确认输出，采样下一个 token
```

这四段分别对应故障时刻的上下文保存、恢复命令的通信重建、旧状态清理和恢复后的重算续推。

### 保存上下文与重置计算进度

推理循环由 `fault_tolerant_wrapper` 包裹 `EngineCoreProc.busy_loop`。Ascend Worker 的设备调用由 `fault_barrier_wrapper` 保护，首次异常时把 Worker 置为 faulted 并丢弃固定设备张量的异常栈帧，随后异常继续抛到 busy loop。wrapper 捕获异常并调用 `EngineCoreSentinel.on_fault()`；`on_fault()` 首先清除 `resumed` 事件，使 busy loop 停在恢复等待点，最长等待 `engine_recovery_timeout_sec`。

随后引擎抢占并保留在途请求，Scheduler 对 `running` 队列中的每个请求调用 `_preempt_request()`：

- 释放请求持有的 KV block 与 encoder cache。
- 请求状态置为 `PREEMPTED`，`num_computed_tokens` 置 0，清空 `spec_token_ids`。
- 清空输出占位 `num_output_placeholders`，把尚未确认的在途输出记为 stale。
- 把请求插回 waiting 队列队首。

`on_fault()` 还会把所有请求的 `num_in_flight_tokens` 与 `num_stale_output_tokens` 清零。故障步骤的在途输出已经随恢复丢弃，清零后调度器不会等待这些永远不会返回的输出。

抢占之前，`_clear_contaminated_blocks()` 会按请求在故障步骤中可能写入的 token 区间（`num_computed_tokens - num_in_flight_tokens` 到 `num_computed_tokens - 1`）反查 KV block，并从前缀缓存中驱逐。恢复后重算不会命中未写完或被故障污染的 block，更早的完整前缀仍可按正常规则复用。

需要终止请求的分支（例如 HBM UCE）由 Motor 在恢复命令中携带 `abort=true`；引擎在 `retry()` 时调用 `finish_requests(None, FINISHED_ABORTED)` 并向客户端发送 abort 输出，不保留请求。

请求对象本身不会被销毁，故障时刻只重置由计算产生的派生状态：

| 请求状态项 | 故障时刻处理 | 目的 |
|------------|--------------|------|
| 请求 ID、client_index、sampling_params | 保留 | 保持请求语义与前端连接 |
| `prompt_token_ids`、`output_token_ids`（`all_token_ids`） | 保留 | 作为恢复后重算 KV 的完整上下文 |
| KV block、encoder cache | 释放 | KV 是派生态，可由 token 重新计算 |
| `num_computed_tokens` | 置 0 | 调度器按完整上下文重新 prefill |
| `spec_token_ids`、`num_output_placeholders` | 清空 | 丢弃未验证的推测 token 和未返回的输出占位 |
| `num_in_flight_tokens`、`num_stale_output_tokens` | 清零 | 丢弃故障步骤的在途输出，避免阻塞重新调度 |
| 请求状态与队列位置 | `PREEMPTED`，插回 waiting 队首 | 恢复后优先重新调度 |

状态处理完成后，引擎先把自身状态置为 DIAGNOSING 并查询 Worker 的 all2all mask，再置为 UNHEALTHY 上报。NodeManager 轮询 `/v1/fault_tolerance/status` 看到 UNHEALTHY 后上报 Controller。若 Worker 执行器已经不可用，状态直接置 DEAD，不进入重推。

### 请求上下文的保留边界

请求对象中的 token 历史由 `Request.append_output_token_ids()` 维护。只有被 Scheduler 接收的采样 token 才会追加到 `output_token_ids`，并随 `EngineCoreOutputs.new_token_ids` 发往客户端。因此恢复边界是明确的：

- 已确认 token 是 prompt 加上已经追加到请求对象的输出 token，恢复后按 `all_token_ids` 完整重算。
- 未确认状态包括故障步骤尚未返回的采样、推测解码 draft token、异步调度占位和在途计数，全部丢弃。

恢复期间 `_drain_batch_queue()` 会逐个消费故障前遗留的异步 batch：丢弃其中的模型 token 输出，只保留 `kv_connector_output` 并回灌 Scheduler，同时清空 `deferred_step`。旧步骤的采样 token 不会在恢复后混入新输出。

由于请求对象、EngineCore 进程和前端请求都没有被终止，API Server 侧继续持有该请求及其 HTTP 输出流；恢复后只需要向同一个请求追加新 token，客户端不会感知到请求被重建。

### 恢复执行环境

Motor 在全部活动 DP 为 UNHEALTHY 后，通过 NodeManager 向实例全部引擎下发 `instruction=retry`，同一轮共用一个 `request_id`。EngineCore 的 `handle_command()` 只接受处于 UNHEALTHY 的引擎，避免在错误状态重复恢复。

`retry()` 的处理顺序如下：

1. `_prepare_round()` 以 `request_id` 作为本轮恢复标识，填充 `dp_group_rank`、`dp_group_size`、`dp_master_ip` 与本轮 `recovery_store_port`；各 DP 通过 `dp_store` 会合，超时直接判定本轮失败。
2. 若本轮带 `abort=true`，先调用 `finish_requests(None, FINISHED_ABORTED)` 并向客户端发送 abort 输出，然后继续恢复；请求不再重推。
3. `_recover_and_vote()` 重建 EngineCore DP Gloo 通信组，重置调度步计数，再通过 `collective_rpc("handle_ft_command")` 进入每个 Worker 的 `WorkerSentinel.retry()`。

Worker 侧按以下顺序恢复：

- Ascend 专有前置：停止设备，复核故障地址是否属于 HBM KV UCE，释放旧 KV 传输资源；确认所有参与者完成 teardown 后，重启设备并 `reinit_process_group`。
- 通用恢复：同步设备，清理 Worker 侧请求运行态（`execute_model_state` 和每个请求的 model runner 状态），重置 EPLB 异步状态，清理 EP all2all 通信缓冲。
- 重建 DP/TP CPU 通信组，端口通过本轮 recovery store 协商；若此前执行过 DP 缩容，重放累计 dead rank 的 all2all mask。
- 恢复 KV 传输资源；若复核出 HBM KV UCE，再按 HBM 分支恢复 ACL 图，处理方式见 [HBM UCE 原地快恢设计](hbm_uce_recover.md)。

Worker 在恢复期间处于 `worker_faulted` 隔离态，设备操作直接失败，只有完整恢复成功后才解除。恢复中途失败会置 `_requires_restart`，之后只能走引擎重启。

Worker 返回后，EngineCore 排空旧 batch 并做 KV 传输收尾：

- `_drain_batch_queue()` 丢弃旧 token 输出，把仍在途的 `kv_connector_output` 交给 Scheduler。
- 刷新 KV Connector 握手元数据，作废故障前的 PD/池化传输引用，包括保存事件、请求跟踪和完成计数。
- 处于 `WAITING_FOR_REMOTE_KVS` 的 PD 请求，其旧传输已经随故障失效：`num_computed_tokens` 置 0 并标记传输结束，恢复后按本地重算处理。
- 释放故障步骤遗留的 deferred free fence，避免旧 block 一直占住。

Token 重推不主动清空前缀缓存。只有 Worker 明确要求清理（例如复核出 HBM KV UCE）时，才在 `abort=true` 的轮次清空本 DP 的前缀缓存。

最后各 DP 对本地恢复结果做 MIN all-reduce：任一 EngineCore 失败则整轮失败，全部成功才进入 `_mark_healthy()`。`_mark_healthy()` 把状态置 HEALTHY、设置 `resumed` 事件并上报，busy loop 从 `resumed.wait()` 返回并重新进入推理循环。单轮投票失败时引擎保持 UNHEALTHY，等待 Motor 下发下一轮命令；若等待超过 `engine_recovery_timeout_sec` 仍未恢复，busy loop 重新抛出原异常，引擎进程退出，由 Motor 按失败回退。

### 重建 KV 与续推

`resumed.set()` 后 busy loop 回到 `Scheduler.schedule()`。故障时被抢占的请求已经在 waiting 队列中，并且满足重新调度的条件：状态为 `PREEMPTED`，`num_computed_tokens=0`，stale/in-flight 计数为 0，`spec_token_ids` 为空。Scheduler 因此把它们当作需要完整 prefill 的请求。

以输入 P、故障前已确认输出 `[t1, t2, t3]` 为例，`request.all_token_ids` 为 `P + [t1, t2, t3]`。恢复后：

1. 调度器按 `all_token_ids` 做前缀缓存查询，健康前缀直接复用；未命中部分（至少包含最后一个 token）按正常 chunked prefill 重算 KV。故障步骤涉及的 block 已被驱逐，不会命中脏数据。
2. prefill 到序列末尾后采样下一个 token `t4`，`append_output_token_ids(t4)` 把 `t4` 追加到请求对象，`EngineCoreOutputs` 只携带 `t4`。
3. 前端在原请求、原 HTTP 连接上收到 `t4`，继续接收 `t5...`；`t1` 到 `t3` 已存在于请求历史，不会重复发送。

这就是 Token 重推名称的来源：引擎没有恢复 KV，而是把 token 序列重新推过一遍模型，重建与故障前一致的上下文 KV，再从原上下文的下一个位置继续生成。

若某个请求在故障前已经被正常抢占（例如显存不足），它本来就在 waiting 队列且 `num_computed_tokens=0`，恢复后按同样规则重算。

## 触发条件与配置

| 条件 | 要求 |
|------|------|
| Motor 开关 | 开启 `enable_fault_tolerance`、`enable_fast_recovery`，以及对应的 `enable_token_reinference` 或 `enable_no_fault_code_recovery` |
| vLLM 引擎配置 | 在 Prefill 与 Decode 的 `engine_config` 中设置 `enable_fault_tolerance=true`，并配置 `cpu_distributed_timeout_seconds` 与 `additional-config.npu_op_timeout_seconds`，完整层级见下例 |
| 执行状态 | 全部活动 DP 为 UNHEALTHY，引擎进程与控制通道可用，且无 L4 及以上硬件故障 |
| 通信环境 | 底层链路及后端通信具备恢复条件 |
| 连接超时 | 客户端、代理及 Coordinator 的超时覆盖故障检测与恢复窗口 |
| 集群调度 | 恢复期间保持业务 Pod 存活，可通过 `fault-scheduling: external-force-pod-failed` 协调恢复顺序 |

在 `user_config.json` 中，将以下配置合并到 Prefill 与 Decode 的现有引擎配置中。Token 重推只作用于 Decode 的灵衢网络故障，但 Prefill 也必须开启引擎 FT，否则 Prefill 侧发生 HBM UCE 时无法原地快恢。

```json
{
  "motor_engine_prefill_config": {
    "engine_type": "vllm",
    "engine_config": {
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "fault_tolerance_config": {"request_failure_policy": "recompute"},
      "additional-config": {
        "npu_op_timeout_seconds": 30
      }
    }
  },
  "motor_engine_decode_config": {
    "engine_type": "vllm",
    "engine_config": {
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "fault_tolerance_config": {"request_failure_policy": "recompute"},
      "additional-config": {
        "npu_op_timeout_seconds": 30
      }
    }
  }
}
```

`engine_config` 映射 vLLM 原生启动参数，上例对应 `--enable-fault-tolerance --cpu-distributed-timeout-seconds 30 --additional-config '{"npu_op_timeout_seconds":30}'`。续推行为由 Motor 下发的恢复命令控制：首轮 `retry` 省略 `abort`，引擎保留并重算在途请求。Controller 的同名 `fault_tolerance_config` 控制 Motor 恢复策略，NodeManager 的同名配置段控制引擎状态轮询。配置命名空间见[配置参考](../../user_guide/configuration/config_reference.md)。

Motor 在部署时会把引擎的 `fault_tolerance_config.engine_recovery_timeout_sec` 自动提升到不低于整体保护预算（默认 990 秒），保证故障收集与两轮恢复期间 busy loop 不会提前退出；vLLM 0.34.0 须应用 Deployer 的 recompute 补丁并显式配置 `fault_tolerance_config.request_failure_policy="recompute"`，否则默认 `fail` 会提前终止请求。其他引擎版本须确认字段支持情况。预算构成见[引擎快恢执行策略](fast_recovery_strategy.md)。

PD 场景还依赖 vLLM-Ascend 在传输重建后清理旧 KV 传输状态，并把保留的 `WAITING_FOR_REMOTE_KVS` 请求转为本地重算；vLLM 的请求保留补丁本身不提供这部分后端恢复能力。

Controller 根据灵衢故障码 `0x00F1FEF5` / `0x08520003` 选择 Token 重推策略。Ascend 950PR&950DT系列产品自验环境中，DevicePlugin 无法感知灵衢故障码，因此根据引擎 UNHEALTHY 进入 `GenericFastRecoveryStrategy`，使用相同的请求恢复机制完成重推。

跨机链路故障验证采用一个 Decode 实例跨两机部署：两个 Pod 分别位于不同节点，DP=2、TP=2、PP=1，并开启 EP，使推理通信覆盖待注入故障的链路。

## 恢复轮次与失败处理

第一轮恢复命令省略 `abort`，引擎保留并重算在途请求。只有全部 DP 对同一 `request_id` 明确报告 `ft_state=failed`，才发起第二轮恢复并设置 `abort=true`。第二轮先终止全部在途请求并向客户端返回 abort 输出，再执行设备与通信恢复，以恢复服务为目标。

出现 DEAD、下发失败、失联或超时时，直接按配置转入引擎重拉起或实例重配置。执行期间若新增 L4 及以上硬件故障，框架在下发命令前及本轮结束时重新校验故障状态，判定快恢失败并转实例重配置。

Token 重推与无故障码快恢以全部 DP HEALTHY 为引擎恢复成功条件，无需等待灵衢故障码清除。软件故障收集窗口默认 120 秒，单轮恢复等待默认 120 秒；连接超时需结合故障检测及恢复总耗时配置。

## 验证方法

向跨机 Decode 实例发送长请求，在持续生成期间注入链路故障：Atlas 800I A3超节点服务器关闭 L1 交换机对应的 400G 端口；Ascend 950PR&950DT系列产品关闭 NPU 对应 1213 设备的一个出框口。

按业务请求 ID 和恢复 `request_id` 检查以下结果：

1. 全部参与 DP 上报 UNHEALTHY，Controller 发起第一轮恢复，命令未设置 `abort`。
2. Worker 恢复完成，全部 DP 投票通过，Controller 确认引擎恢复成功。
3. 引擎进程、请求及连接保持存活，原请求短暂停顿后继续输出并正常完成。
4. 故障前后输出 token 连续且不重复，恢复后的 KV 不复用故障步骤涉及的 block。
5. 恢复后新请求推理正常，重复故障及部分 DP 恢复失败时按预定策略回退。

## 代码入口

- Motor `motor/controller/fault_tolerance/engine_recovery/planner.py`：按故障码选择快恢策略。
- Motor `motor/controller/fault_tolerance/strategy/engine_ft/fast_recovery.py`：恢复编排、轮次控制（`abort_rounds`）、全 DP 失败判定与结果回退。
- Motor `motor/controller/fault_tolerance/engine_recovery/serving.py`：实例调度状态与在途连接管理。
- Motor `motor/node_manager/core/engine_ft_manager.py`：引擎 FT 状态轮询、`ft_state` 上报与恢复命令转发。
- Motor `motor/common/http/engine_ft_client.py`：`/v1/fault_tolerance/status` 与 `/v1/fault_tolerance/apply` 客户端。
- vLLM `vllm/v1/fault_tolerance/engine_core_sentinel.py`：`on_fault()`、`retry()`、`_prepare_round()`、`_reinit_groups()`、`_recover_and_vote()`、`_drain_batch_queue()`、`_mark_healthy()`。
- vLLM `vllm/v1/core/sched/scheduler.py`：`_preempt_request()`、`update_from_output()`、`finish_requests()`。
- vLLM `vllm/v1/request.py`：输入与已确认输出 token 的存储、在途输出计数。
- vLLM `vllm/v1/worker/sentinel/gpu_worker_sentinel.py`：Worker 侧 `retry()`、`_clean_worker_state()` 与 DP/TP 通信组重建。
- vLLM `vllm/config/fault_tolerance.py`：`engine_recovery_timeout_sec` 配置（由 Motor 自动注入）。
- vLLM-Ascend `vllm_ascend/worker/sentinel/npu_worker_sentinel.py`：Ascend 设备停止/重启、进程组重建与恢复隔离。
- vLLM-Ascend `vllm_ascend/patch/platform/patch_engine_core_sentinel.py`：KV 传输收尾、deferred free fence 释放与前缀缓存清理条件。

## 相关设计

- [引擎快恢执行策略](fast_recovery_strategy.md)
- [HBM UCE 原地快恢设计](hbm_uce_recover.md)
- [可靠性能力概览](overview.md)
- [FaultManager 设计](fault_manager.md)
- [缩 P 保 D](scale_p2d.md)
