# MindIE Motor通信矩阵

本表依据MindIE Motor 3.3.0版本实现编写，以Kubernetes部署为例记录Motor组件发起的网络连接和对外监听端口。表中的“源设备”是建立连接的一方；消息或事件的数据流向可能与建立连接方向相反。源端口由操作系统分配，不承诺固定的临时端口范围。

Kubernetes中，组件内部访问使用Pod IP或Service地址；对外访问使用节点IP和NodePort。默认映射为推理`31015 → 1025`、Coordinator观测`31017 → 1027`、Controller观测`31027 → 1027`。NodePort可由部署配置修改，冲突时部署器也可能重映射；实际端口以生成的Service YAML和运行配置为准。Docker、独立部署等场景没有这些Kubernetes NodePort，应使用对应容器或进程的实际监听地址。

>[!NOTE] 说明
>
>- datadist、HCCL、LCCL和ATB相关通信矩阵请参考[CANN 通信矩阵](https://www.hiascend.com/document/detail/zh/CANNCommunityEdition/latest/maintenref/refdoc/refer001.html)。
>- 原生vLLM/SGLang的KV传输、分布式通信及PD bootstrap等端口还取决于引擎配置，不能统一套用Motor业务端口规则,配置字段见[全量配置说明](configuration/config_reference.md)。

|源设备|源IP地址|源端口|目的设备|目的IP地址|目的端口（侦听）|协议|端口说明|侦听端口是否可更改|认证方式|加密方式|所属平面|首次引入版本|特殊场景|备注|
|--|--|--|--|--|--|--|--|--|--|--|--|--|--|--|
|MindIE集群服务调度器（内部NodeManager）|MindIE集群服务调度器Pod IP|随机端口（由操作系统自动分配）|MindIE集群服务调度器（内部Controller）|MindIE集群服务调度器Pod IP|默认1026|TCP|实例注册、重注册、心跳上报|是|证书认证，可配置，默认关闭|TLS1.3|内部接口|MindIE Motor 3.0.0|无|无|
|MindIE集群服务调度器（内部Coordinator）|MindIE集群服务调度器Pod IP|随机端口（由操作系统自动分配）|MindIE集群服务调度器（内部Controller）|MindIE集群服务调度器Pod IP|默认1026|TCP|告警上报|是|证书认证，可配置，默认关闭|TLS1.3|内部接口|MindIE Motor 3.0.0|无|无|
|MindIE集群服务调度器（内部Controller）|MindIE集群服务调度器Pod IP|随机端口（由操作系统自动分配）|MindIE集群服务调度器（内部Coordinator）|MindIE集群服务调度器Pod IP|默认1026|TCP|实例推送、心跳探活|是|证书认证，可配置，默认关闭|TLS1.3|内部接口|MindIE Motor 3.0.0|无|无|
|MindIE集群服务调度器（内部Controller）|MindIE集群服务调度器Pod IP|随机端口（由操作系统自动分配）|MindIE集群服务调度器（内部Coordinator obs）|MindIE集群服务调度器Pod IP|默认1027|TCP|拉取Metrics指标数据|是|证书认证，可配置，默认关闭|TLS1.3|内部接口|MindIE Motor 3.0.0|无|无|
|MindIE集群服务调度器（内部Coordinator、Controller）|MindIE集群服务调度器Pod IP|随机端口（由操作系统自动分配）|MindIE集群服务调度器（内部ETCD）|MindIE集群服务调度器Pod IP|默认2379|TCP|主备选举、租约管理、实例状态等|是|证书认证，可配置，默认关闭|TLS1.3|数据面|MindIE Motor 3.0.0|无|无|
|MindIE集群服务调度器（内部Coordinator）|MindIE集群服务调度器Pod IP|随机端口（由操作系统自动分配）|MindIE集群服务调度器（Conductor）|MindIE集群服务调度器Pod IP|默认13333|TCP|开启亲和性调度特性后提供注册、注销、查询等服务|是|无|无|数据面|MindIE Motor 3.0.0|无|无|
|用户客户端|客户端通信IP地址|随机端口（由操作系统自动分配），默认范围：32768~60999|MindIE Motor服务端|Host IP|默认端口31015，用户可配置。如果存在冲突，在部署界面输入`y`后，端口自动+100选择一个空闲端口，如果再冲突会继续+1，也可直接输入新的端口号|TCP|推理端口|是|证书认证，可配置，默认关闭|TLS1.3|数据面|MindIE Motor 3.0.0|无|无|
|用户客户端|客户端通信IP地址|随机端口（由操作系统自动分配），默认范围：32768~60999|MindIE Motor服务端|Host IP|默认端口31017，用户可配置。如果存在冲突，在部署界面输入`y`后，端口自动+100选择一个空闲端口，如果再冲突会继续+1，也可直接输入新的端口号|TCP|Coordinator侧的原始引擎指标和健康检查|是|证书认证，可配置，默认关闭|TLS1.3|数据面|MindIE Motor 3.1.0|无|无|
|用户客户端|客户端通信IP地址|随机端口（由操作系统自动分配），默认范围：32768~60999|MindIE Motor服务端|Host IP|默认端口31027，用户可配置。如果存在冲突，在部署界面输入`y`后，端口自动+100选择一个空闲端口，如果再冲突会继续+1，也可直接输入新的端口号|TCP|Coordinator侧汇聚后的运维观测数据（清单+指标+告警），供外部监控平台（如：Prometheus、CCAE Reporter）使用|是|证书认证，可配置，默认关闭|TLS1.3|数据面|MindIE Motor 3.1.0|无|无|
|用户客户端|客户端通信IP地址|随机端口（由操作系统自动分配），默认范围：32768~60999|MindIE Motor服务端（KV-Conductor）|MindIE集群服务调度器Pod IP|默认端口13333，用户可配置|TCP|供KV-Conductor的HTTP Server使用，对外部（Coordinator或者客户私有业务）提供/query、/workers等亲和性匹配相关接口|是|证书认证，可配置，默认关闭|TLS1.3|数据面|MindIE Motor 3.3.0|无|无|
|MindIE集群服务调度器（内部vLLM引擎）|MindIE集群服务调度器Pod IP|由用户自行在启动vLLM时传入参数进行配置，推荐配置5557端口（每个DP一个端口，Motor以传入端口为起始端口，往后+1递增）|MindIE Motor服务端（KV-Conductor）|Host IP|zmq订阅端口，操作系统随机分配|TCP|vLLM通过zmq广播KV-Event的端口，Conductor对这个端口进行订阅，端口不只一个，每个DP一个端口，Motor以传入的端口为起始端口，往后+1递增|是|无|无|数据面|MindIE Motor 3.3.0|无|无|
|用户客户端|客户端通信IP地址|随机端口（由操作系统自动分配）|MindIE Motor服务端（Coordinator）|Host IP|默认端口8000，用户可配置|TCP|独立motor.coord/coord部署场景下接收用户推理请求|是|无|无|数据面|MindIE Motor 3.3.0|无|无|
|MindIE集群服务调度器（内部Controller）|MindIE集群服务调度器Pod IP|随机端口（由操作系统自动分配）|MindIE集群服务调度器（内部KV-Conductor）|MindIE集群服务调度器Pod IP|默认端口13333，用户可配置|TCP|拉取Metrics指标数据|是|证书认证，可配置，默认关闭|TLS1.3|数据面|MindIE Motor 3.3.0|无|无|
|运维客户端|客户端通信IP地址|随机端口（由操作系统自动分配）|MindIE集群服务调度器（内部Controller）|Controller服务IP地址|默认端口1026|TCP|通过POST/controller/fault_tolerance/recover手动触发DP缩容后的扩容恢复|是|默认无，可选TLS服务端证书校验|默认无，可选TLS|管理面|MindIE Motor 3.3.0|已开启故障自愈、DP缩容和DP扩容，且实例已缩容|复用Controller管理端口，端口由api_config.controller_api_port配置|
