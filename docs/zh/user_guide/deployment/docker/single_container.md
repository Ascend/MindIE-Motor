# 基于Docker的单容器服务部署

本文档介绍基于Docker的单容器服务部署方法，涵盖镜像准备、部署脚本准备、服务化参数配置、启动服务与推理验证等操作步骤，适用于在单台服务器上部署MindIE Motor推理服务的用户。

>[!NOTE] 说明
>单容器部署中，Prefill与Decode在同1个容器、同1台机器上，不支持Ascend 950PR系列产品与Ascend 950DT系列产品混合组网。混合组网请使用[基于Docker的多容器PD分离服务部署](./host/pd_disaggregation_deployment.md#启动服务)，Prefill命令放到Ascend 950PR系列产品上，Decode命令放到Ascend 950DT系列产品上。

## 部署流程示意图

![部署流程示意图](../../../imgs/docker_deploy_flow.png)

**首次部署**

- 部署前需要准备部署脚本和配置文件。
- 执行“容器创建命令”，系统会自动创建容器并进入容器内部。
- 组件在后台独立运行。启动后终端显示各组件的 PID、进程状态和日志路径。关闭终端或在 Shell 中按 Ctrl+C 不会停止后台服务。
- 单个组件退出后，管理脚本不会联动停止其余组件，也不会自动重启已退出的组件。

**重复部署**

- 沿用原来的配置时，可用 `management.py restart` 重启全部组件，也可以指定一个组件或实例。
- 修改配置后，请先停止全部组件，再在容器内重新部署，以便统一规划端口。详见[组件管理与重复部署](#组件管理与重复部署)。

## 镜像准备

通过以下方式获取镜像，并加载到部署服务器：

- 方式一：下载官方完整的MindIE Motor镜像

  进入[昇腾官方镜像仓库](https://www.hiascend.com/developer/ascendhub)，在搜索框输入`motor`，单击“mindie-motor”卡片，在“镜像下载”页签根据设备型号下载对应的MindIE Motor镜像。
- 方式二：在已有镜像中安装MindIE Motor

  基础镜像已安装CANN、vLLM、vLLM Ascend等组件，请参考[基于vllm-ascend/sglang镜像安装MindIE Motor](../../maintenance/build_motor_image_from_vllm_ascend.md#自行制作mindie-motor镜像) 额外安装MindIE Motor。

获取镜像后，请使用以下命令将镜像加载至服务器：

   ```bash
   docker load -i xxxx.tar
   ```

待镜像导入后，请使用以下命令查看Docker镜像是否存在：

   ```bash
   docker images
   ```

## 准备服务部署脚本

获取服务部署脚本`examples`目录：

- 方式一：下载官方完整的MindIE Motor镜像

     镜像内路径为`/tmp/motor/examples`，可执行以下命令获取：

     ```bash
     # 自定义一个存放镜像名或镜像ID的变量IMAGE
     IMAGE="<镜像名或镜像ID>"
     # 创建一个未启动的临时容器，并记录容器ID
     cid=$(docker create "$IMAGE")
     # 把容器中/tmp/motor/examples目录复制到/home/examples
     docker cp "$cid:/tmp/motor/examples" /home/examples
     # 删除以上创建的临时容器$cid，清理资源，避免残留无用容器
     docker rm "$cid"
     ```

- 方式二：在已有镜像中安装MindIE Motor

     git clone代码仓后，部署脚本位于`MindIE-Motor/examples`。请将该目录移动或软链接到`/home/examples`：

     ```bash
     mv MindIE-Motor/examples /home/examples
     # 或软链接
     ln -s "$(pwd)/MindIE-Motor/examples" /home/examples
     ```

## 配置服务化参数

1. 准备配置文件。

    MindIE Motor已在[常用模型](../../../../../README.md#常用模型)中提供配置示例，用户修改少量配置后可直接使用。

    对于未提供典型配置的模型，请参考[MindIE Motor配置自动生成指导](../../../../../model_configs/vllm/models/README.md)，自动生成user_config.json与env.json配置文件。

2. 配置端口与部署模式。

   单容器里管理面和推理进程共用host网络，需要改部署模式并错开端口，否则会冲突。参数详细说明请参考[user_config.json配置文件全量参数说明](../../configuration/config_reference.md)：

   ```json
   {
     "motor_deploy_config": {
       "deploy_mode": "single_container",
       ...
     },
     ...
     "motor_controller_config": {
       "api_config": {
         "controller_api_port": 2026,
         "observability_api_port": 2027
       }
     },
     ...
     "motor_engine_prefill_config": {
       "motor_nodemanger_config": {
         "api_config": { "node_manager_port": 3026 }
       },
       ...
     },
     "motor_engine_decode_config": {
       "motor_nodemanger_config": {
         "api_config": { "node_manager_port": 4026 }
       },
       ...
     }
   }
   ```

   >[!NOTE] 说明
   >
   >- deploy_mode必须为single_container。
   >- 如需启用 Render、KV Cache 亲和性调度或 KV 池化，请参照对应功能文档完成配置，确保满足镜像、端口等部署要求。部署脚本会根据配置启动相应组件。
   >    - Render：[Render 分词能力部署](../../features/inference_scheduling/render.md)
   >    - kv亲和：[KV Cache 亲和性调度](../../features/inference_scheduling/kvcache_affinity.md)
   >    - 池化：[KV池化能力](../../features/inference_scheduling/kv_cache_store/README.md)

3. 同步部署脚本配置。

   进入examples目录，将所选模型目录下的 user_config.json、env.json 粘贴到./config目录，再修改后保存：

   ```bash
   cd /home/examples
   mkdir -p ./config
   # 将所选模型目录下的 user_config.json、env.json 粘贴到./config目录下
   vim ./config/user_config.json
   vim ./config/env.json
   ```

## 启动服务

在部署服务器的`/home/examples/deployer`目录下执行以下命令启动服务：

```bash
python3 docker_deploy.py --config_dir /home/examples/config \
  --container-name motor-single --devices 0,1 \
  --pod-ip <本机IP地址> --nic-name <本机主网卡名称>
```

**表 1** 启动参数说明

| 参数 | 说明 |
| :--- | :--- |
| --config_dir | user_config.json和env.json配置文件所在目录，即`/home/examples/config`。 |
| --container-name | 容器名，可自定义。 |
| --devices | 本容器挂载的NPU卡号，如`0,1`。如不填写，默认挂载服务器所有卡。 |
| --pod-ip | 当前服务器的IP地址。<br>可执行`ip -4 route get <IP>`命令查看，`src`字段后面是`--pod-ip`值。 |
| --nic-name | 当前服务器对应`--pod-ip`的网卡名。<br>可执行`ip -4 route get <IP>`命令查看，`dev`字段后面是`--nic-name`值。 |

>[!NOTE] 说明
>启动服务失败时，请自行检查配置文件（user_config.json）和环境变量配置文件（env.json）是否配置正确，修改完成后请按下文步骤停止已启动的组件并重新部署，更多服务部署失败定位详情请参考[部署失败定位指南](../troubleshooting_guide.md)。

## 推理验证

在部署服务器上发送如下推理请求，即可进行推理验证。Coordinator推理面监听启动时`--pod-ip`指定的地址，不是回环地址，`127.0.0.1`不可访问；`<本机IP地址>`填写启动服务时使用的`--pod-ip`值：

```bash
curl -X POST http://<本机IP地址>:1025/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "<模型名称，必须和user_config.json文件中的配置一致>",
    "messages": [{"role": "user", "content": "who are you?"}],
    "max_tokens": 36,
    "stream": true
  }'
```

若返回以下内容，则表示服务尚未就绪，可稍后重试。

```output
{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

## 组件管理与重复部署

在宿主机执行 `docker exec -it motor-single bash` 可重新进入容器。以下命令在容器内执行。

```bash
cd /home/examples/deployer
python3 management.py status
python3 management.py show p0
python3 management.py logs p0 -f
python3 management.py restart p0
```

实例编号从 0 开始。PD 分离使用 `p0`、`p1`（Prefill）和 `d0`（Decode）等名称，混部使用 `u0`、`u1`（Union）等名称。管理面组件可用 `coordinator`、`controller`、`kv-store`、`kv-conductor`、`render`。以 `status` 实际列出的名称为准。

`restart p0` 只重启该实例的 NodeManager 及其管理的引擎，复用部署时保存的命令、环境和端口规划。`logs` 显示组件的控制台输出，原生引擎日志目录见 `status`。`RUNNING` 仅表示进程存活，请通过[推理验证](#推理验证)确认服务恢复。

执行 `stop p0` 或 `restart p0` 时，脚本会先确认旧进程已退出，再按 `job_name` 向 Controller 注销同名实例。注销成功后，新进程可直接重新注册。此操作仅适用于由单个 NodeManager 管理的实例。若注销失败，终端会显示警告，重启仍会继续，旧记录可能要等心跳超时（约 5 分钟）才会释放。可用 `python3 management.py logs p0 -f` 查看该实例的注册和引擎启动情况。

`start`、`stop`、`restart` 不指定名称时操作全部已登记组件。修改配置后，在容器内执行以下命令重新部署。

```bash
cd /home/examples/deployer
python3 management.py stop
python3 docker_deploy.py --config_dir /home/examples/config --start \
  --container-name motor-single --pod-ip <本机IP地址> --nic-name <本机主网卡名称>
```

停止全部组件后容器仍然常驻。如需删除容器，请在宿主机执行 `docker rm -f motor-single`，容器内未挂载到宿主机的数据也将被删除。
