# 观测接口

本文档介绍Controller汇聚的运维观测查询接口，包括模型服务清单、告警查询与CCAE对接配置，适用于需要查询或对接MindIE Motor观测数据的运维人员。

## 接口说明

Observability 接口用于查询 Controller 汇聚的运维观测数据，包括模型服务清单和告警信息。接口默认关闭，需要配置 `observability_config.observability_enable=true` 后生效。

Observability 查询接口使用独立端口：

- 服务地址：`api_config.controller_api_host`，默认使用 Pod IP，未获取到时为 `127.0.0.1`。
- Observability 端口：`api_config.observability_api_port`，默认 `1027`。
- 安全协议：`observability_tls_config.enable_tls=true` 时使用 `https`，否则使用 `http`。

>[!NOTE] 说明
>
>- `{IP}`：Controller 服务部署机器的 IP 或域名。
>- `{Port}`：配置项 `api_config.observability_api_port`。
>- 主备模式下，仅主 Controller 对外提供 Observability 查询能力；备 Controller 收到查询请求时返回内部错误。
>- 当 `observability_config.observability_enable=false` 时，查询类接口返回内部错误，错误信息为 `Observability is not enabled.`。

## 模型服务清单查询接口

**接口功能**

查询当前模型服务的运行清单，返回模型基础信息、P/D 实例列表、DP 分组、Pod 与 NPU 关联信息等。清单数据由 Controller 内部的 active、initial、inactive 实例列表汇总得到。

**接口格式**

请求类型：**GET**
> URL：`http(s)://{IP}:{Port}/observability/inventory`

IP与端口请参见[观测接口的IP/端口与配置](./README.md#观测接口的ip端口与配置)。

**请求参数**

无

**使用样例**

```bash
curl -X GET "http://{IP}:{Port}/observability/inventory"
```

**响应示例**

以下示例参考 `tests/controller/observability/inventory/test_inventory_collector.py` 中的正常用例：2 个 Prefill 实例、1 个 Decode 实例，模型名为 `qwen3-8B`，模型 ID 为 `model_123`。

```json
{
  "code": 200,
  "message": "Success",
  "data": {
    "inventories": {
      "PInstanceList": [
        {
          "ID": "mindie-motor-p0-123456",
          "Name": "mindie-motor-p0-123456",
          "InstanceStatus": "running",
          "podInfoList": [
            {
              "podID": "xxx.xxx.xxx.xxx",
              "podName": "",
              "podAssociatedInfoList": [
                { "NPUID": "0", "NPUIP": "10.0.245.10" },
                { "NPUID": "1", "NPUIP": "10.0.245.11" }
              ]
            },
            {
              "podID": "xxx.xxx.xxx.xxx",
              "podName": "",
              "podAssociatedInfoList": [
                { "NPUID": "0", "NPUIP": "10.0.245.10" },
                { "NPUID": "1", "NPUIP": "10.0.245.11" }
              ]
            }
          ],
          "serverIPList": [],
          "serverList": []
        }
      ],
      "DInstanceList": [
        {
          "ID": "mindie-motor-d0-123456",
          "Name": "mindie-motor-d0-123456",
          "InstanceStatus": "running",
          "podInfoList": [
            {
              "podID": "xxx.xxx.xxx.xxx",
              "podName": "",
              "podAssociatedInfoList": [
                { "NPUID": "0", "NPUIP": "10.0.245.10" },
                { "NPUID": "1", "NPUIP": "10.0.245.11" }
              ]
            }
          ],
          "serverIPList": [],
          "serverList": []
        }
      ],
      "DPGroupList": [
        {
          "DPGroupID": 0,
          "DPGroupName": 0,
          "DPList": [
            {
              "DPID": 0,
              "DPName": "",
              "DPRole": "Central",
              "PDInstID": "mindie-motor-p0-123456",
              "podInfoList": [
                {
                  "podID": "xxx.xxx.xxx.xxx",
                  "podName": "",
                  "podAssociatedInfoList": [
                    { "NPUID": "0", "NPUIP": "10.0.245.10" },
                    { "NPUID": "1", "NPUIP": "10.0.245.11" }
                  ]
                }
              ],
              "serverList": [
                {
                  "serverID": "",
                  "serverIP": "xxx.xxx.xxx.xxx",
                  "serverName": "",
                  "NPUInfoList": [
                    { "NPUID": "0", "NPUIP": "10.0.245.10" },
                    { "NPUID": "1", "NPUIP": "10.0.245.11" }
                  ]
                }
              ]
            }
          ]
        }
      ],
      "PDHybridList": [],
      "backupServerList": [
        {
          "backupInfoList": [
            {
              "backupRole": "",
              "serverIp": ""
            }
          ]
        }
      ],
      "expertList": [
        {
          "DPIP": "",
          "ID": "",
          "Name": "",
          "podInfoList": [
            {
              "podID": "",
              "podName": "",
              "podAssociatedInfoList": [
                { "NPUID": "", "NPUIP": "" }
              ]
            }
          ],
          "serverIP": ""
        }
      ],
      "serverIPList": [],
      "serverOfCoordinator": [],
      "serverOfManagerMaster": [],
      "serverOfManagerSlave": []
    },
    "inferenceFrameworkType": "motor-vllm",
    "modelID": "model_123",
    "modelName": "qwen3-8B",
    "modelState": 1,
    "modelType": "qwen3-8B",
    "timestamp": 1698765432123
  }
}
```

**输出说明**

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| code | integer | 响应码。 |
| message | string | 响应消息。 |
| data | object | 模型服务清单数据。 |
| data.inferenceFrameworkType | string | 推理框架类型，格式为 `motor-{ENGINE_TYPE}`，其中 `ENGINE_TYPE` 来自环境变量并转为小写。 |
| data.modelID | string | 模型标识，来自环境变量 `sys_id`。 |
| data.modelName | string | 模型名称，来自当前实例信息。 |
| data.modelState | integer | 模型状态：`1` 表示健康，`2` 表示亚健康，`3` 表示异常。 |
| data.modelType | string | 模型类型，当前与 `modelName` 保持一致。 |
| data.timestamp | integer | 本次采集时间，单位为毫秒。 |
| data.inventories.PInstanceList | array | Prefill 实例列表。 |
| data.inventories.DInstanceList | array | Decode 实例列表。 |
| data.inventories.DPGroupList | array | DP 分组列表，包含 DP、Pod、NPU 关联关系。 |
| data.inventories.PDHybridList | array | PD 混合实例列表，当前默认为空数组。 |
| data.inventories.backupServerList | array | 备份服务信息列表。 |
| data.inventories.expertList | array | Expert 信息列表。 |
| data.inventories.serverIPList | array | 服务涉及的服务器 IP 列表。 |
| data.inventories.serverOfCoordinator | array | Coordinator 所在服务器信息，当前默认为空数组。 |
| data.inventories.serverOfManagerMaster | array | Controller 主节点服务器信息，当前默认为空数组。 |
| data.inventories.serverOfManagerSlave | array | Controller 备节点服务器信息，当前默认为空数组。 |
| data.inventories.PInstanceList[].InstanceStatus / data.inventories.DInstanceList[].InstanceStatus | string | 实例状态：`running` 表示运行中，`init` 表示初始化中，`error` 表示异常。 |
| podAssociatedInfoList[].NPUID | string | NPU 设备 ID。 |
| podAssociatedInfoList[].NPUIP | string | NPU 设备 IP。 |

**状态判断说明**

| 场景 | modelState | 说明 |
| --- | --- | --- |
| active 实例中同时存在 Prefill 和 Decode，且 initial/inactive 中没有新的实例名 | 1 | 健康 |
| active 实例中同时存在 Prefill 和 Decode，但 initial/inactive 中存在 active 未覆盖的实例名 | 2 | 亚健康 |
| active 实例中缺少 Prefill 或 Decode | 3 | 异常 |

>[!NOTE] 说明
>响应示例仅展示部分 Pod、NPU 与 DPGroup 内容。实际返回数量以运行时实例数、Pod 数、Endpoint 数和设备数为准。

## 监控指标查询接口（已弃用）

> [!NOTE] 说明
> `GET /observability/metrics` 接口已弃用，该接口是转发到 Coordinator `/metrics` 的代理，仅作兼容保留（支持 `type` / `role` 参数，直接返回 Prometheus 文本）。获取指标请直接使用 Coordinator Observability 端口的 [指标接口（GET /metrics）](./metrics_interfaces.md#接口格式) 接口，支持更丰富的聚合视图（`full` / `instance` / `role` / `dp` / `node`）与返回格式（Prometheus / OpenTelemetry）。

## 告警查询接口

**接口功能**

查询并返回指定来源尚未消费的告警、清除和事件记录。查询成功后，本次返回的记录会从对应来源的内存队列中移除。

**接口格式**

请求类型：**GET**
> URL：`http(s)://{IP}:{Port}/observability/alarms`

IP与端口请参见[观测接口的IP/端口与配置](./README.md#观测接口的ip端口与配置)。

**请求参数**

| 参数名 | 类型 | 说明 |
| --- | --- | --- |
| source_id | string | 可选；告警来源标识。未传入时查询 `None` 对应的告警列表。 |

**使用样例**

```bash
curl -X GET "http://{IP}:{Port}/observability/alarms?source_id={source_id}"
```

**响应示例**

```json
{
  "code": 200,
  "message": "Success",
  "data": {
    "total": 1,
    "alarms": [
      [
        {
          "category": 1,
          "cleared": 0,
          "clearCategory": 1,
          "occurUtc": 1698765432123,
          "occurTime": 1698765432123,
          "nativeMeDn": "service-001",
          "originSystem": "vllm",
          "originSystemName": "vllm",
          "originSystemType": "vllm",
          "location": "servicename = controller,inst_type=p_inst_type or d_inst_type,inst_id=mindie-motor-d0-123456, service ip=xxx.xxx.xxx.xxx",
          "moi": "servicename = controller,inst_type=p_inst_type or d_inst_type,inst_id=mindie-motor-d0-123456, service ip=xxx.xxx.xxx.xxx",
          "eventType": 15,
          "alarmId": "0xFC001002",
          "alarmName": "Model Instance Exception Alarm",
          "severity": 1,
          "probableCause": "1:Hardware and software failures caused instance anomalies",
          "reasonId": 1,
          "serviceAffectedType": 1,
          "additionalInformation": "servicename = controller,inst_type=p_inst_type or d_inst_type,inst_id=mindie-motor-d0-123456, service ip=xxx.xxx.xxx.xxx, pod id=service-001",
          "instanceId": "mindie-motor-d0-123456",
          "pInstanceId": ""
        }
      ]
    ]
  }
}
```

**成功响应（HTTP 200）**

表中的 `data.alarms.<字段>` 表示内层数组中每条记录的字段，例如第一条记录的类别为 `data.alarms[0][0].category`。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `code` | integer | 成功时为 `200`。 |
| `message` | string | 成功时为 `Success`。 |
| `data.total` | integer | `data.alarms` 的外层数组长度，表示本次返回的记录组数。每组的记录数取该组内层数组的长度。<ul><li>`0`：本次未返回指定 `source_id` 下待消费的告警、清除或事件等记录。</li><li>`1`：本次返回一组上述记录。</li></ul> |
| `data.alarms` | array | 指定来源待消费的记录。当前一次查询最多返回一组，空队列返回 `[]`。 |
| `data.alarms.category` | integer | 告警类别。<ul><li>`1`：告警。</li><li>`2`：清除。</li><li>`3`：事件。</li><li>`4`：级别变化。</li><li>`5`：确认。</li><li>`6`：取消确认。</li><li>`7`：其他变化。</li></ul> |
| `data.alarms.cleared` | integer | 清除状态。<ul><li>`0`：未清除。</li><li>`1`：已清除。</li></ul> |
| `data.alarms.clearCategory` | integer | 清除类型。<ul><li>`1`：自动清除。</li><li>`2`：手动清除。</li></ul> |
| `data.alarms.occurUtc` | integer | 记录发生时间，Unix 时间戳，单位为毫秒。 |
| `data.alarms.occurTime` | integer | 同样是以 UTC 纪元计算的毫秒时间戳。两字段分别取样，转为本地时间时由消费方应用时区。 |
| `data.alarms.nativeMeDn` | string | 本地管理对象标识。通常取 `SERVICE_ID`，变量未设置时为 `Unknown`。精度告警另有取值规则，见对应告警说明。 |
| `data.alarms.originSystem` | string | 告警源系统，默认来自环境变量 `ENGINE_TYPE`。 |
| `data.alarms.originSystemName` | string | 告警源系统名称，默认来自环境变量 `ENGINE_TYPE`。 |
| `data.alarms.originSystemType` | string | 告警源系统类型，默认来自环境变量 `ENGINE_TYPE`。 |
| `data.alarms.location` | string | 告警位置。 |
| `data.alarms.moi` | string | 管理对象实例标识。各记录的拼接字段见下文。精度告警以此关联产生与清除记录。 |
| `data.alarms.eventType` | integer | 本页记录使用的事件类型。<ul><li>`3`：处理错误。</li><li>`4`：业务质量。</li><li>`15`：状态改变。</li></ul> |
| `data.alarms.alarmId` | string | 告警 ID。 |
| `data.alarms.alarmName` | string | 告警名称。 |
| `data.alarms.severity` | integer | 告警级别。<ul><li>`1`：紧急。</li><li>`2`：重要。</li><li>`3`：次要。</li><li>`4`：警告。</li></ul> |
| `data.alarms.probableCause` | string | 记录类型预置的可能原因文本，可列出多个候选原因。 |
| `data.alarms.reasonId` | integer | 本次记录使用的原因码，按 `alarmId` 查下文对应含义。部分类型保留默认值 `0`。 |
| `data.alarms.serviceAffectedType` | integer | 服务影响状态。<ul><li>`0`：不影响。</li><li>`1`：影响。</li></ul> |
| `data.alarms.additionalInformation` | string | 附加信息，输出时会追加 `pod id={nativeMeDn}`。 |
| `data.alarms.instanceId` | string | 告警关联的实例 ID；不关联具体实例时为空字符串。 |
| `data.alarms.pInstanceId` | string | 精度异常告警关联的 Prefill 实例 ID；无 Prefill 实例或非精度异常告警时为空字符串。 |

**失败响应（HTTP 500）**

观测开关关闭或查询接口处理异常时，返回以下字段。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `detail.code` | integer | 内部错误码 `500`。 |
| `detail.message` | string | 失败原因。<ul><li>观测开关关闭时为 `Observability is not enabled.`。</li><li>查询接口处理异常时以 `Internal server error:` 开头，后接一个空格和错误详情。</li></ul> |
| `detail.data` | object | 空对象 `{}`。 |

查询结果为空时仍返回 HTTP `200`，`data.total` 为 `0`，`data.alarms` 为 `[]`。

### 告警参考

Controller 和 Coordinator 产生告警或事件记录后，将记录汇聚到 Controller Observability 的内存队列；部署 CCAE Reporter 时，由 Reporter 查询该接口，并将记录上报到 CCAE 北向告警接口。

```text
Controller / Coordinator
  -> Controller Observability
  -> GET /observability/alarms
  -> CCAE Reporter（可选）
  -> CCAE
```

>[!NOTE] 说明
>
> - 查询成功后，接口会移除对应 `source_id` 队列中本次返回的记录。该操作仅表示记录已被消费，不表示故障已经恢复，也不会生成告警清除记录。
> - 告警恢复时，MindIE Motor 根据具体告警的清除机制生成 `category=2`、`cleared=1` 的清除记录。告警产生记录通常为 `category=1`、`cleared=0`。
> - 事件记录为 `category=3`、`cleared=1`，用于通知已经发生的状态变化，不维护活动告警状态。其中 `cleared=1` 不表示清除了另一条告警。
> - `0xFC001001` 当前仅保留数据模型，`0xFC001006` 当前保留数据模型和接收解析能力；MindIE Motor 主流程不主动生成这两类记录。

以下按记录分别说明其解释、属性、参数、系统影响、可能原因、处理步骤和清除方式。告警名称、属性和触发条件均以当前实现为准。

下表给出每个 ID 的上报属性。清除记录的 `category` 和 `cleared` 见各节的清除说明。预留类型列出模型默认值。

| ID | `category` | `cleared` | `eventType` | `severity` | `serviceAffectedType` | 定义 |
| --- | --- | --- | --- | --- | --- | --- |
| `0xFC001000` | 3 | 1 | 15 | 4 | 0 | [主备切换事件](../../../../motor/common/alarm/master_to_slave_event.py) |
| `0xFC001001` | 4 | 0 | 15 | 2 | 1 | [服务降级记录](../../../../motor/common/alarm/service_level_degradation.py) |
| `0xFC001002` | 1 | 0 | 15 | 1 | 1 | [实例异常告警](../../../../motor/common/alarm/instance_exception_alarm.py) |
| `0xFC001003` | 3 | 1 | 15 | 2 | 1 | [Endpoint 异常事件](../../../../motor/common/alarm/server_exception_event.py) |
| `0xFC001004` | 1 | 0 | 4 | 1 | 1 | [Coordinator 异常告警](../../../../motor/common/alarm/coordinator_exception_alarm.py) |
| `0xFC001005` | 3 | 1 | 15 | 2 | 1 | [请求拥塞事件](../../../../motor/common/alarm/req_congestion_event.py) |
| `0xFC001006` | 1 | 0 | 15 | 1 | 1 | [集群连接异常告警](../../../../motor/common/alarm/cluster_connection_alarm.py) |
| `0xFC001007` | 3 | 1 | 15 | 4 | 0 | [ScaleP2D 恢复事件](../../../../motor/common/alarm/scale_p2d_event.py) |
| `0xFC001008` | 3 | 1 | 15 | 4 | 0 | [主备切换事件](../../../../motor/common/alarm/master_to_slave_event.py) |
| `0xFC001009` | 1 | 0 | 3 | 2 | 1 | [精度异常告警](../../../../motor/common/alarm/precision_issue_alarm.py) |

#### 0xFC001000 Controller Master To Slave Alarm

**事件解释**

Controller主备模式发生主备切换，备Controller获取主角色并启动业务模块时，上报此事件。当前`alarmName`为`Controller Master To Slave Alarm`，实际触发语义为备Controller升为主Controller。

**事件属性**

| 事件 ID | 事件级别 | 事件类型 |
| --- | --- | --- |
| 0xFC001000 | 警告 | 状态改变 |

**事件参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 定位信息、MOI、附加信息 | service name | 组件名称 `Controller`。 |
| 定位信息、MOI、附加信息 | service ip | Controller 所在 Pod 的 `POD_IP`。 |
| 附加信息 | pod id | 环境变量 `SERVICE_ID`，未配置时为 `Unknown`。 |
| 原因 | reasonId=1 | 原主 Controller 因故障不可用。 |

**对系统的影响**

该记录的 `serviceAffectedType=0`。新主 Controller 接替原主 Controller 启动业务模块，用于通知发生了主备切换。

**可能原因**

原主 Controller 所在节点、进程或主锁续租异常，触发 Controller 主备切换。

**处理步骤**

1. 检查原主 Controller 所在节点和进程状态。
2. 查看原主 Controller 日志及主备选举相关日志，确认切换原因。
3. 确认新主 Controller 的业务模块均已正常启动。

**事件清除**

该记录是单次状态变化事件，无需清除，不生成 `CLEAR` 记录。

#### 0xFC001001 Service Level Degradation Alarm

**告警解释**

用于描述硬件或软件故障导致可用实例数量减少、服务能力下降的场景。MindIE Motor 当前仅保留该记录的数据模型，主流程没有主动上报点。

**告警属性**

| 告警 ID | 告警级别 | 告警类型 |
| --- | --- | --- |
| 0xFC001001 | 重要 | 状态改变 |

**告警参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 原因 | reasonId=0 | 当前数据模型默认值。 |
| 原因 | probableCause | 预留原因为硬件或软件故障导致实例数量减少。 |
| 定位信息、MOI、附加信息 | - | 模型的 `location`、`moi` 和原始附加信息均为空字符串。序列化时仍追加通用 `pod id`。 |

**对系统的影响**

如果后续流程产生该记录，表示服务可用实例数量减少，最大吞吐能力可能下降。

**可能原因**

硬件或软件故障导致 Prefill、Decode 或混合实例数量减少。

**处理步骤**

1. 先确认记录产生方和 MindIE Motor 版本；当前主流程不会主动产生该记录。
2. 检查 Controller 中的实例状态以及对应 NodeManager、推理实例日志。

**告警清除**

MindIE Motor 当前没有该记录的主动上报和清除流程；如由其他兼容组件产生，清除行为由记录产生方决定。

#### 0xFC001002 Model Instance Exception Alarm

**告警解释**

- **告警上报**：模型实例因状态异常、心跳超时并经 NodeManager 探测确认异常，或者实例进入暂停状态时，Controller 上报此告警。
- **告警恢复**：对应实例重新进入 `ACTIVE` 状态时，Controller 生成清除记录。

Endpoint 心跳超时或状态异常时还可能伴随 `0xFC001003` 事件。

**告警属性**

| 告警 ID | 告警级别 | 告警类型 |
| --- | --- | --- |
| 0xFC001002 | 紧急 | 状态改变 |

**告警参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 定位信息、MOI、附加信息 | servicename | 组件名称 `controller`。 |
| 定位信息、MOI、附加信息 | inst_type | 当前固定输出 `p_inst_type or d_inst_type`。 |
| 定位信息、MOI、附加信息 | inst_id | 异常实例的 `job_name`。 |
| 定位信息、MOI、附加信息 | service ip | Controller 所在 Pod 的 `POD_IP`。 |
| 附加信息 | pod id | 环境变量 `SERVICE_ID`。 |
| 响应字段 | instanceId | 异常实例的 `job_name`。 |
| 原因 | reasonId=1 | 硬件或软件故障导致模型实例异常。 |

**对系统的影响**

异常实例会退出可调度状态。剩余实例容量不足时，服务吞吐能力下降或推理服务不可用。

**可能原因**

1. 实例 Endpoint 心跳超时或上报异常状态。
2. 实例所在节点、NodeManager 或推理进程发生软硬件故障。
3. 实例被暂停。

**处理步骤**

1. 根据 `inst_id` 定位异常实例，检查实例所在节点和 NodeManager 状态。
2. 查看 Controller、NodeManager 和对应推理实例日志，确认心跳超时或异常原因。
3. 修复故障后确认实例重新注册并进入 `ACTIVE` 状态。

**告警清除**

实例重新进入 `ACTIVE` 状态时自动生成 `category=2`、`cleared=1` 的清除记录，无需手工清除。

#### 0xFC001003 Server Exception Alarm

**事件解释**

Controller 检测到实例 Endpoint 心跳超时或 Endpoint 状态异常时，上报此事件。

**事件属性**

| 事件 ID | 事件级别 | 事件类型 |
| --- | --- | --- |
| 0xFC001003 | 重要 | 状态改变 |

**事件参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 定位信息、MOI、附加信息 | service name | 组件名称 `Controller`。 |
| 定位信息、MOI、附加信息 | endpoint ip | 异常 Endpoint 的 IP 地址。 |
| 定位信息、MOI、附加信息 | endpoint ids | 同一 IP 下检测到异常的 Endpoint ID 列表。 |
| 附加信息 | pod id | 环境变量 `SERVICE_ID`。 |
| 原因 | reasonId=1 | Endpoint 心跳超时。 |
| 原因 | reasonId=2 | Endpoint 状态异常。 |

**对系统的影响**

该记录的 `serviceAffectedType=1`。异常 Endpoint 所属实例可能随后退出可调度状态，并触发 `0xFC001002` 告警。

**可能原因**

1. Endpoint 无响应或心跳链路异常。
2. Endpoint 主动上报异常状态。
3. 推理进程、NodeManager、网络或节点硬件异常。

**处理步骤**

1. 根据 `reasonId` 区分心跳超时和 Endpoint 状态异常。
2. 根据 `endpoint ip` 和 `endpoint ids` 定位推理进程，检查节点、网络和进程状态。
3. 查看对应推理实例、NodeManager 和 Controller 日志。

**事件清除**

该记录是单次异常事件，无需清除，不生成 `CLEAR` 记录。实例级告警的恢复情况通过 `0xFC001002` 清除记录体现。

#### 0xFC001004 Coordinator Service Exception Alarm

**告警解释**

- **告警上报**：Controller 检测到当前没有可用的 Prefill 实例或没有可用的 Decode 实例时，上报此告警。
- **告警恢复**：Prefill 和 Decode 两类角色均重新具备可用实例时，Controller 生成清除记录。

当前主流程使用 `reasonId=1`。`reasonId=2` 为 Coordinator 自身状态异常的预留原因，当前没有主动上报点。

**告警属性**

| 告警 ID | 告警级别 | 告警类型 |
| --- | --- | --- |
| 0xFC001004 | 紧急 | 业务质量告警 |

**告警参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 定位信息、MOI、附加信息 | service name | 组件名称 `Coordinator`。 |
| 定位信息、MOI、附加信息 | service ip | Coordinator 所在 Pod 的 `POD_IP`。 |
| 附加信息 | pod id | 环境变量 `SERVICE_ID`。 |
| 原因 | reasonId=1 | 没有可用的 Prefill 实例或 Decode 实例。 |
| 原因 | reasonId=2 | Coordinator 自身状态异常，当前主流程未使用。 |

**对系统的影响**

该记录的 `serviceAffectedType=1`。缺少可用的 Prefill 或 Decode 角色时，PD 分离推理请求无法正常调度。

**可能原因**

1. 某一角色的实例全部异常、暂停或被移除。
2. 实例所在节点、NodeManager 或推理进程发生故障。

**处理步骤**

1. 查询 Controller 中的实例状态，确认缺少可用实例的角色。
2. 根据同时出现的 `0xFC001002`、`0xFC001003` 记录定位异常实例和 Endpoint。
3. 修复故障并确认 Prefill、Decode 两类实例均恢复为 `ACTIVE`。

**告警清除**

Prefill 和 Decode 两类角色均重新具备可用实例时自动生成 `category=2`、`cleared=1` 的清除记录。

#### 0xFC001005 Coordinator Request Congestion Alarm

**事件解释**

- Coordinator 当前处理的推理请求数达到 `max_requests` 的 85% 时，上报拥塞状态事件。
- 已上报拥塞状态后，请求数下降到 `max_requests` 的 75% 以下时，上报恢复状态事件。

两次上报均为 `EVENT` 记录，是否为拥塞或恢复状态通过 `additionalInformation` 中的请求数及阈值描述区分。

**事件属性**

| 事件 ID | 事件级别 | 事件类型 |
| --- | --- | --- |
| 0xFC001005 | 重要 | 状态改变 |

**事件参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 定位信息、MOI | service name | 组件名称 `Coordinator`。 |
| 定位信息、MOI | service ip | Coordinator 所在 Pod 的 `POD_IP`。 |
| 附加信息 | 当前请求数 | 上报文案中的数量为已用令牌容量，即 `max_requests - 可用令牌数`。 |
| 附加信息 | max_requests | 限流器的配置容量，用于计算拥塞和恢复阈值。 |
| 附加信息 | 85% 或 75% | 已用容量达到 `int(max_requests * 0.85)` 时上报拥塞，低于 `int(max_requests * 0.75)` 时上报恢复。 |
| 附加信息 | pod id | 环境变量 `SERVICE_ID`。 |
| 原因 | reasonId=1 | 拥塞和恢复事件都使用此原因码，通过 `additionalInformation` 的阈值文案区分。 |

**对系统的影响**

该记录的 `serviceAffectedType=1`。请求接近并发上限时，新请求可能受到限流，业务时延也可能升高。

**可能原因**

当前并发请求数接近配置的 `max_requests`，或者下游实例处理能力不足导致请求积压。

**处理步骤**

1. 检查当前请求量、推理时延以及各实例负载。
2. 确认 `max_requests` 配置是否符合部署规模和容量规划。
3. 请求持续拥塞时，排查异常实例或按实际容量扩容。

**事件清除**

请求数下降到 `max_requests` 的 75% 以下时上报恢复状态事件，不生成 `CLEAR` 记录。

#### 0xFC001006 Cluster Connection Exception Alarm

**告警解释**

用于描述 Controller 与集群服务之间注册、故障消息订阅或连接中断等异常。MindIE Motor 当前保留该告警的数据模型和接收解析能力，主流程没有主动上报点。

**告警属性**

| 告警 ID | 告警级别 | 告警类型 |
| --- | --- | --- |
| 0xFC001006 | 紧急 | 状态改变 |

**告警参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 定位信息、MOI、附加信息 | service name | 组件名称 `Controller`。 |
| 定位信息、MOI、附加信息 | service ip | Controller 所在 Pod 的 `POD_IP`。 |
| 定位信息、MOI、附加信息 | cluster ip | 环境变量 `MINDX_SERVER_IP`；未配置时不输出。 |
| 附加信息 | pod id | 环境变量 `SERVICE_ID`。 |
| 原因 | reasonId=1 | 集群服务注册失败。 |
| 原因 | reasonId=3 | 故障消息订阅失败。 |
| 原因 | reasonId=4 | 连接中断。 |

**对系统的影响**

如果兼容组件产生该记录，表示 Controller 无法正常获取相应集群数据，依赖这些数据的业务流程可能受影响。

**可能原因**

1. 集群服务地址配置错误或服务不可用。
2. Controller 与集群服务之间网络异常。
3. 注册或故障消息订阅失败。

**处理步骤**

1. 先确认记录产生方和 MindIE Motor 版本；当前主流程不会主动产生该记录。
2. 根据 `reasonId` 检查对应的注册、订阅或连接链路。
3. 检查集群服务状态、地址配置、网络连通性和相关日志。

**告警清除**

MindIE Motor 当前不主动产生该告警，清除行为由记录产生方决定；Controller 可以接收并转存对应的 `CLEAR` 记录。

#### 0xFC001007 Scale P To D Recovery Event

**事件解释**

ScaleP2D 故障恢复策略成功恢复 Decode 实例后，Controller 上报此事件。

**事件属性**

| 事件 ID | 事件级别 | 事件类型 |
| --- | --- | --- |
| 0xFC001007 | 警告 | 状态改变 |

**事件参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 定位信息、MOI、附加信息 | service name | 组件名称 `Controller`。 |
| 定位信息、MOI、附加信息 | d instance id | 已恢复的 Decode 实例 ID。 |
| 定位信息、MOI、附加信息 | d instance job name | 已恢复的 Decode 实例 Job 名称。 |
| 定位信息、MOI、附加信息 | killed p instance ids | 恢复过程中终止的 Prefill 实例 ID 列表。 |
| 附加信息 | pod id | 发出恢复事件的 Controller 的 `SERVICE_ID`，未配置时为 `Unknown`。 |
| 响应字段 | instanceId | 已恢复的 Decode 实例 ID。 |
| 原因 | reasonId=1 | Decode 实例已由 ScaleP2D 策略恢复。 |

**对系统的影响**

该记录的 `serviceAffectedType=0`，表示 ScaleP2D 恢复流程已经成功完成。

**可能原因**

Decode 实例发生可由 ScaleP2D 策略处理的故障，Controller 通过调整 Prefill/Decode 资源完成恢复。

**处理步骤**

1. 根据 `d instance id` 和 `d instance job name` 确认恢复后的 Decode 实例状态。
2. 根据 `killed p instance ids` 确认被终止的 Prefill 实例已按预期处理。
3. 若恢复后业务仍异常，查看 Controller 故障恢复日志及相关实例日志。

**事件清除**

该记录是单次恢复事件，无需清除，不生成 `CLEAR` 记录。

#### 0xFC001008 Coordinator Master To Slave Alarm

**事件解释**

Coordinator主备模式发生主备切换，备Coordinator获取主角色并启动推理进程时，上报此事件。当前`alarmName`为`Coordinator Master To Slave Alarm`，实际触发语义为备Coordinator升为主Coordinator。

**事件属性**

| 事件 ID | 事件级别 | 事件类型 |
| --- | --- | --- |
| 0xFC001008 | 警告 | 状态改变 |

**事件参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 定位信息、MOI、附加信息 | service name | 组件名称 `Coordinator`。 |
| 定位信息、MOI、附加信息 | service ip | Coordinator 所在 Pod 的 `POD_IP`。 |
| 附加信息 | pod id | 环境变量 `SERVICE_ID`。 |
| 原因 | reasonId=1 | 原主 Coordinator 因故障不可用。 |

**对系统的影响**

该记录的 `serviceAffectedType=0`。新主 Coordinator 启动推理进程，用于通知发生了主备切换。

**可能原因**

原主 Coordinator 所在节点、进程或主锁续租异常，触发 Coordinator 主备切换。

**处理步骤**

1. 检查原主 Coordinator 所在节点和进程状态。
2. 查看原主 Coordinator 日志及主备选举相关日志，确认切换原因。
3. 确认新主 Coordinator 的推理进程已正常启动并可处理请求。

**事件清除**

该记录是单次状态变化事件，无需清除，不生成 `CLEAR` 记录。

#### 0xFC001009 Precision Anomaly Alarm

**告警解释**

- **告警上报**：Coordinator 集成 Decode 侧 Runtime Guard 计数。计数增加后透传上报精度异常告警。附加信息包含本轮增量、拨测失败次数和 `abnormal_ports`。
- **告警恢复**：Controller 自动恢复成功，或该 Decode 连续无新增达到 `precision_clear_threshold` 时，生成清除记录。

**告警属性**

| 告警 ID | 告警级别 | 告警类型 |
| --- | --- | --- |
| 0xFC001009 | 重要 | 处理错误 |

**告警参数**

| 类别 | 参数名称 | 参数含义 |
| --- | --- | --- |
| 定位信息、MOI | service name | 组件名称 `Coordinator`。 |
| 定位信息、MOI | service ip | 定位信息取生成记录的 Coordinator Pod 的 `POD_IP`。Controller 生成的清除记录保留原定位信息，所有清除记录均复用原 MOI。 |
| MOI | instanceId | Decode 实例 ID。告警与清除记录必须使用完全相同的 MOI。本告警不带 Prefill。 |
| 附加信息 | precision_issue_count | 本轮 Runtime Guard 计数增量。 |
| 附加信息 | probe_failure_count | 本轮拨测失败次数。 |
| 附加信息 | abnormal_ports | 本轮出现新增的 Decode endpoint 业务端口。 |
| 附加信息 | p_instance_id | 本链路不携带 Prefill，序列化后输出 `p_instance_id=`。 |
| 附加信息 | d_instance_id | Decode 实例 ID。 |
| 附加信息 | pod id | 依次取非空的 `SERVICE_ID`、`sys_id` 或模型 ID。 |
| 响应字段 | instanceId | Decode 实例 ID。 |
| 响应字段 | pInstanceId | 本链路不携带 Prefill，此字段为空字符串。 |
| 原因 | reasonId=0 | 当前实现保留 `Record` 的默认值。 |

**对系统的影响**

该记录的 `serviceAffectedType=1`。对应 Decode 的 Runtime Guard 计数出现新增。开启自动恢复后，Controller 终止该 Decode 实例。

**可能原因**

Decode endpoint 上的 Runtime Guard 计数相对上次已确认值增加。

**处理步骤**

1. 根据 `instanceId`、MOI 和 `abnormal_ports` 定位 Decode 实例与 endpoint。
2. 检查 `precision_issue_count`、`probe_failure_count`。
3. 检查该 Decode 引擎的 Runtime Guard 检测器配置和运行日志。
4. 确认 Controller 自动恢复结果。

**告警清除**

清除记录必须复用原告警的 MOI。自动恢复、外部精度恢复及连续无新增计数的清除路径详见[精度检测故障恢复特性](../../design/fault_tolerance/precision_detection.md#告警与清除)。

如需将上述记录上报到 CCAE，可部署 CCAE Reporter。Reporter 的配置、启动方式和北向接口关系请参见下文“对接 CCAE 前端平台”。

## 对接 CCAE 前端平台

CCAE（Cluster Computing Autonomous Engine）是集群自智引擎系统。Motor 可通过 `examples/features/observability/ccae_reporter` 中的 CCAE Reporter 对接 CCAE，由 Reporter 采集 Motor 的告警、实例清单和 metrics 信息并上报到 CCAE。CCAE Reporter 是可选的独立服务：默认不部署，也不随 Controller / Coordinator 启动；仅当 `north_config.name` 配置为 `ccae_reporter` 时，部署器才会创建 Reporter 独立容器。

### 配置 CCAE 信息

在 `user_config.json` 中开启 Observability，并添加 CCAE 北向平台配置：

```json
{
  "motor_controller_config": {
    "observability_config": {
      "observability_enable": true
    }
  },
  "motor_deploy_config": {
    "tls_config": {
      "north_tls_config": {
        "enable_tls": false,
        "ca_file": "",
        "cert_file": "",
        "key_file": "",
        "passwd_file": ""
      }
    }
  },
  "north_config": {
    "name": "ccae_reporter",
    "ip": "xxx.xxx.xxx.xxx",
    "port": 31948
  }
}
```

配置说明如下：

| 参数 | 说明 |
| --- | --- |
| `motor_controller_config.observability_config.observability_enable` | 开启 Controller Observability 查询接口，CCAE Reporter 依赖该接口获取清单和告警；指标由 Reporter 直接从 Coordinator 的 `/metrics` 获取。 |
| `motor_controller_config.api_config.observability_api_port` | Controller Observability 查询接口端口，默认 `1027`。部署器通过 `CONTROLLER_OBS_PORT` 注入实际端口；手工启动且未设置环境变量时，Reporter 回落该配置值，再回落默认值。 |
| `motor_controller_config.api_config.controller_api_port` | Controller 管理/probe 端口，默认 `1026`。部署器通过 `CONTROLLER_API_PORT` 注入实际端口；手工启动且未设置环境变量时，Reporter 回落该配置值，再回落默认值。 |
| `motor_coordinator_config.api_config.coordinator_obs_port` | Coordinator `/metrics` 端口，默认 `1027`。部署器通过 `COORDINATOR_OBS_PORT` 注入实际端口；手工启动且未设置环境变量时，Reporter 回落该配置值，再回落默认值。 |
| `motor_deploy_config.tls_config.north_tls_config` | Reporter 访问 CCAE 北向接口时使用的 TLS 配置；省略该节时按未开启 TLS 处理，不再参与 Reporter 启动门禁。 |
| `north_config.name` | 北向 Reporter 名称。仅当配置为 `ccae_reporter` 时部署器才会创建 Reporter 工作负载；未配置或配置为其他值时不部署 Reporter。 |
| `north_config.ip` | CCAE 平台 IP。 |
| `north_config.port` | CCAE 平台北向 HTTP 端口。 |

部署器为 Reporter 注入下列地址连接、身份和日志开关变量（Kubernetes 写入 Deployment 的 `env`，Docker 写入容器启动脚本）；其余变量可在 `env.json` 的 `motor_common_env` 中配置。手工启动容器时需自行设置这些变量。地址类变量未设置时回退 `POD_IP` 和 `user_config.json` 中的端口配置：

| 环境变量 | 说明 |
| --- | --- |
| `CCAE_REPORTER_IDENTITY` | Reporter 身份，可选 `Controller` / `Coordinator` / `Both`（大小写不敏感）。部署器固定注入 `Both`，即同一个进程内启动两个 Reporter 实例，分别对接 Controller 和 Coordinator。 |
| `CONTROLLER_SERVICE_HOST` | Controller 地址。K8s 场景为 Reporter 专用 ClusterIP Service 的域名，Docker 场景由启动命令传入 `--controller-ip`。 |
| `CONTROLLER_API_PORT` | Controller 管理/probe 端口，部署器按实际端口注入。 |
| `CONTROLLER_OBS_PORT` | Controller Observability 端口，部署器按实际端口注入。 |
| `COORDINATOR_SERVICE_HOST` | Coordinator 地址，来源同上（K8s 使用 Reporter 专用 Service 域名，Docker 使用 `--coordinator-ip`）。 |
| `COORDINATOR_OBS_PORT` | Coordinator `/metrics` 端口，部署器按实际端口注入。 |
| `CCAE_REPORTER_LOG_UPLOAD` | 是否启用本地日志采集与 Kafka 转储。取值为 `0` / `false` / `no` / `off`（不区分大小写）时关闭；未设置时开启。独立部署脚本默认注入 `0`，部署侧可显式覆盖，详见下文日志说明。 |
| `CCAE_REPORTER_LOG_LEVEL` | Reporter 自身日志级别。可选 `DEBUG` / `INFO` / `WARN` / `ERROR` / `CRITICAL` / `NULL`（关闭文件日志）。未设置或为空时为 `INFO`。非法非空值会输出 warning 并回退到 `INFO`。`WARNING` 视为 `WARN`。 |
| `MOTOR_LOG_PATH` | Reporter 自身日志目录与采集根目录。未设置时默认 `/root/ascend/log`。标准部署脚本会从 `MOTOR_LOG_ROOT_PATH` 推导并注入该变量。独立部署关闭日志采集后，该变量只影响 Reporter 自身日志目录。 |

`env.json` 中 `motor_common_env` 的公共变量（例如 `SERVICE_ID`、`MODEL_NAME`）仍由容器内 `boot.sh` 注入，Reporter 与 Controller / Coordinator 使用同一份公共配置。

修改配置后，可在 `examples/deployer` 目录按以下任一种方式更新配置。两种方式均会执行[部署前安全预检](../deployment/k8s/README.md#deployment-security-precheck)。仅在隔离测试环境需要沿用现有配置时，可在原命令末尾追加 `--skip-check`。

```bash
cd examples/deployer
python deploy.py --config_dir ../../model_configs/vllm --update_config
```

也可以单独指定配置文件：

```bash
python deploy.py --user_config_path ../../model_configs/vllm/user_config.json --env_config_path ../../model_configs/vllm/env.json --update_config
```

>[!NOTE] 说明
>CCAE 北向配置（`north_config`、`north_tls_config`）只在 Reporter 启动时读取：Reporter 进程启动后会等待 `north_config.name` 变为 `ccae_reporter`；启动成功后不会重新加载 CCAE 地址、证书等配置，修改这些配置后需重启 Reporter。`--update_config` 只刷新 ConfigMap，不负责创建或删除 Reporter 工作负载，部署动作见下文“部署与启动 CCAE Reporter”。

### 部署与启动 CCAE Reporter

Reporter 不作为 Controller / Coordinator 的子进程启动：`examples/deployer/startup/roles/controller.sh`、`coordinator.sh`、`coordinator_controller.sh` 和 `all_combine_in_single_container.sh` 中均不再包含 Reporter 启动命令。部署器在 `north_config.name=ccae_reporter` 时创建 Reporter 独立容器：

- **Kubernetes（多 Deployment / InferServiceSet 模式）**：`python deploy.py --config_dir <配置目录>` 额外生成并应用 `mindie_motor_ccae_reporter.yaml`，其中包含一个 `mindie-motor-ccae-reporter` Deployment（单副本、独立 Pod）和两个 Reporter 专用 ClusterIP Service（`mindie-motor-ccae-reporter-controller`、`mindie-motor-ccae-reporter-coordinator`）。两个 Service 把 Controller / Coordinator 的端口聚合为单个服务名，Reporter 通过它们访问控制面。未配置该名称时不会生成该文件，也不会创建 Reporter 工作负载。
- **Kubernetes（单容器 `deploy_mode=single_container`）**：单容器 YAML 会内嵌同样的 Reporter Deployment 和 Service；Reporter 仍运行在独立 Pod 中，不与 Controller / Coordinator 共用容器。
- **Docker**：`docker_deploy.py --show-commands` 在启用时额外输出一个 `motor-ccae-reporter` 容器的启动命令（`--role ccae_reporter --controller-ip ... --coordinator-ip ...`）；未启用时不输出该命令，直接指定 `--role ccae_reporter` 也会被拒绝。

Docker 部署时，进入 Reporter 容器的 `/home/examples/deployer` 目录，执行 `python3 management.py logs ccae-reporter -f` 查看日志，执行 `python3 management.py restart ccae-reporter` 重启进程。Kubernetes 仍由角色脚本直接启动 Reporter。

两种部署方式都只运行一个 CCAE Reporter 进程，通过 `CCAE_REPORTER_IDENTITY=Both` 在同一个进程内创建两个 Reporter 实例：对接 Controller 的实例负责心跳、告警、实例清单（含 metrics）和精度控制；对接 Coordinator 的实例负责心跳，不上报告警与实例清单。两个实例各自独立连接，任一实例初始化失败时进程退出。

>[!NOTE] 说明
>
> - `north_config.name` 是部署开关：`--update_config` 只刷新 ConfigMap，不会创建或删除 Reporter 工作负载。首次启用需执行一次完整部署；关闭时需删除 Reporter Deployment（Docker 场景停止并删除 `motor-ccae-reporter` 容器），仅从 `north_config` 移除该名称不会回收已部署的 Reporter。
> - Reporter 依赖 `observability_config.observability_enable=true` 获取清单和告警；未开启时 Controller 的 Observability 查询接口返回错误，Reporter 无法完成清单与告警上报。

Reporter 的主要交互流程如下：

| 数据类型 | Reporter 访问 Motor 的接口 | Reporter 上报 CCAE 的接口 |
| --- | --- | --- |
| 心跳 | `/readiness` | `/rest/ccaeommgmt/v1/managers/mindie/register` |
| 告警 | `/observability/alarms?source_id={NORTH_PLATFORM}` | `/rest/ccaeommgmt/v1/managers/mindie/events` |
| 实例清单 | `/observability/inventory` | `/rest/ccaeommgmt/v1/managers/mindie/inventory` |
| 指标 | Coordinator `/metrics`（参见[指标接口（GET /metrics）](./metrics_interfaces.md#接口格式)） | 随实例清单以 Base64 编码写入 `metrics.metric` 字段 |
| 精度控制 | `/controller/check_instance`、`/controller/terminate_instance` | `/rest/ccaeommgmt/v1/managers/mindie/precisioncontrol` |
| 日志 | 本地日志采集（独立部署下不可用） | CCAE 返回的 Kafka topic（独立部署下不启用） |

独立部署时 Reporter 与 Controller / Coordinator 可能不在同一台服务器，无法读取其日志文件，因此暂不向 Kafka 转储日志（后续需求支持）：Reporter 角色脚本默认 `CCAE_REPORTER_LOG_UPLOAD=0`（可被部署侧显式覆盖），不创建本地日志采集器、不初始化 Kafka producer、不启动日志上报线程。日志采集与 Kafka 相关代码保留在仓库中；此时 `MOTOR_LOG_PATH` 只影响 Reporter 自身日志目录。

Reporter 的 Controller 身份（`CCAE_REPORTER_IDENTITY=Both` 中对接 Controller 的实例）处理 precision control 时复用 `/controller/terminate_instance`。请求体除必填 `instance_id`、`reason` 外，可携带 `p_instance_id` 和 `precision_alarm_clear=true`：`instance_id` 对应告警中的 D 实例，`p_instance_id` 对应告警中的 P 实例；Controller 在终止 P/D 实例组后附加清除该实例组的精度告警。`precision_alarm_clear` 为可选字段，普通实例终止请求无需携带。
