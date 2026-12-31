# Guide to Deploying an Atlas 800I A2 Inference Server 8-Machine Large-EP + GLM5.1 Model + YuanRong Multi-Level Cache + MindIE Motor Comprehensive Scheduling Solution on ModelArts

## Overall Solution Introduction

### YuanRong Data System Introduction

The YuanRong data system is a distributed cache system that aims to make full use of the HBM, DRAM, and SSD resources in a computing cluster to build a multi-level cache system near the computing side, comprehensively improving data access efficiency in scenarios such as model training and inference, big data analytics, and microservices. In inference scenarios, YuanRong, as a high-performance distributed multi-level cache, builds cache layers based on DRAM and SSD, supports application instances reading DRAM data copy-free through shared memory, and significantly reduces data access latency. Meanwhile, the system provides efficient H2D (Host to Device) and D2H (Device to Host) data transfer interfaces, supports fast data exchange between HBM and DRAM, and further accelerates data flow during inference.

The system architecture is shown in the following figure:

![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image1.png)

For details, see the open source link: https://pages.openeuler.openatom.cn/openyuanrong-datasystem/docs/zh-cn/latest/index.html

### MindIE Motor Introduction

MindIE Motor flexibly adapts to multiple inference engines based on a cloud-native plugin architecture, and combines high-performance scheduling and load balancing capabilities to build highly available and scalable large-scale inference services. It mainly provides the following core capabilities:

- Provides high-performance request forwarding, including load balancing and KV affinity scheduling

- Provides high reliability, supporting multiple fault detection and recovery

- Provides multi-engine capability, supporting integration with inference engines such as vLLM and SGLang

The system architecture is shown in the following figure:

![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image2.png)

For details, see the open source link: https://gitcode.com/Ascend/MindIE-Motor

### Overall Architecture Introduction

Based on the HCS ModelArts 8.5.1 (hereinafter referred to as MA) platform, the GLM5.1 model is deployed with large EP, supporting inference-service-level KV cache pooled caching, intra-EP-instance affinity scheduling (DP-domain granularity), and EP-instance-level fault recovery. The main features are as follows:

- Deployment form: an Atlas 800I A2 inference server 8-machine large EP;

- Instance gateway: MindIE Motor, supporting node affinity scheduling and load balancing scheduling;

- KV cache multi-level caching: 0.5-1.6 TB of DDR memory allocated per server, with cross-large-EP cache pooling through global ETCD;

- KV affinity: intra-large-EP-instance affinity scheduling, supporting L1-level (HBM) KV hit rate calculation;

- Key features: automatic deployment on MA, large-EP-instance-level rescheduling to ensure reliability;

The overall architecture is shown in the following figure:

![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image3.JPG)

## MA Configuration and Startup Guide

### Hardware Resource Configuration

The recommended configuration is as follows (Atlas 800I A2 inference servers, 8 machines):

- CPU: 160 cores (80% of the total specification recommended)

- Memory: 1,600 GB (80% of the total specification recommended)

- Ascend cards: 8

- Distributed inference - multi-machine multi-card - instance groups 1 - instances 8

- Deployment timeout: 30 minutes

- Request timeout: 540s

- Storage mounting: enter the OBS file paths used to mount the configuration files of YuanRong, MindIE Motor, and the model

The typical MA configuration is shown in the following figure (MA console - Development and Production - Model Deployment - Online Services - Deploy):

![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image33.png)

### Model Management Configuration

Complete model management content generally includes at least the following 3 versions:

1. Manual startup version of the model service (empty container, without the model automatic startup script and health check script);

2. Automatic startup version of the model service;

3. Model test version (used for AIS_Bench deployment);

Among them, 1 is used for installation, deployment, and debugging, 3 for precision/performance testing, and 2 for reliability testing and formal production. The typical configurations of the preceding versions are shown below:

The manual startup version is configured as follows:

![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image5.png)

Typical configuration of the manual startup version

In the manual startup version, you are advised to select the host IP + port 1025. In the startup command, a service needs to be mounted to occupy the container calling port (an MA constraint).

The automatic startup version is configured as follows:

![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image6.png)

Typical configuration of the automatic startup version

Model test version (used for ais_bench deployment):
![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image7.png)

Typical configuration of the model test version

test_start.sh is implemented as follows. You are advised to use the MindIE image, which bundles the ais_bench tool:

```bash
#Consistent with the external port number of the container
python -m http.server 1025
```

### Service Startup Guide

#### ETCD Pooled Startup

The operation guide is as follows:

1. Log in to the resource tenant. The resource tenant works as follows:

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image8.png)

2. Enter the HCS console and choose "Service List \> Application Services \> Software Repository for Container (SWR)"

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image9.png)

3. Click "Organization Management \> Create Organization", enter the organization name "etcd-yuanrong", and confirm the creation

    > ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image10.png)

4. Click "My Images \> Upload on Page"

    > ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image11.png)

5. Select the organization "etcd-yuanrong" and upload the ETCD image

    > ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image12.png)
    >
    > ETCD uses v3.5.10. You are advised to download the image from quay.io (download command: docker pull
    > quay.io/coreos/etcd:v3.5.10)

6. After the image is uploaded, record the image address (the part after docker pull in the box)

    > ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image14.png)

7. Create the "etcd-all-latest.yaml" file locally, open it and copy the script content in "[ETCD pooled deployment solution](#etcd-pooled-deployment-solution)
    \> Deployment script implementation", and change the image address to the address in step 6;

8. Enter the HCS console and choose "Service List \> Compute \> Cloud Container Engine (CCE)"

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image15.png)

9. On the CCE page, go to "Cluster Management \> Resource Pools", and select and enter the resource pool where the service is to be deployed

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image16.png)

10. Choose "Workloads \> StatefulSets \> Create from YAML"

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image17.png)

11. Use the YAML method to create the ETCD container workload, and import etcd-all-latest.yaml

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image18.png)

12. Click the created ETCD container workload, confirm that all three instances in the workload list are running properly, and record the node IPs

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image19.png)

    > ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image20.png)

13. Select the "Services" tab, and confirm that the two services "etcd-client-service" and "etcd-headless" have been generated

    > ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image21.png)

14. Log in to the Linux backend of the IP corresponding to the etcd-0 instance in step 12, enter the command "ps -ef \| grep
    etcd-0" to view the process, and confirm that the process exists as follows:

    > ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image22.png)

15. Log in to the Linux backend of the IP corresponding to the etcd-1 instance in step 12, enter the command "ps -ef \| grep
    etcd-1" to view the process, and confirm that the process exists as follows

    > ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image23.png)

#### ModelArts Model Service Startup

1. Enter the ModelArts page, select the workspace, and click "Model Management \> Create Model";

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image24.png)

2. Create the configuration according to [Model Management Configuration](#model-management-configuration);

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image6.png)

    Note that "Health Check Command" and "Startup Command" in the configuration must not contain extra spaces

3. Click "Resource Management \> AI Dedicated Resource Pool \> Elastic Cluster", and select the target resource pool

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image25.png)

4. As required in section 2.1, check whether the resource pool has sufficient idle resources;

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image26.png)

5. Enter "Model Deployment \> Online Services" and click Deploy;

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image27.png)

6. For some items, you are advised to configure them as follows; configure the other items based on actual conditions;

    - In "Select Model and Version", select the model and version created in step 1

    - In "Instance Specification", set Ascend to 8, CPU to 160 cores, and memory to 1600 GB;

    - Check "Distributed Inference > Multi-Machine Multi-Card", set "Instance Groups" to the target large-EP instance count, and "Instances" to 8;

    - Set "Deployment Timeout" to 30 minutes;

    - Set "Request Timeout" to 540s;

    - Configure "Storage Mounting" and "Environment Variables" based on actual conditions, and ensure that the files required for service startup already exist in the "/mnt/obs/scripts" path in the container;

    > After the configuration is complete, click "Create Now";

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image4.png)

7. Click to enter the created online service page, observe the events and logs, and wait until the service status becomes "Running", which indicates a successful startup;

    ![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image28.png)

## Automated Deployment Script Materials

### Script Overview and Directory Architecture

The automated deployment content and directory architecture are as follows:

![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image29.png)

### ModelArts Unified Startup Script

The unified entry script does not distinguish between primary and secondary nodes. It is named start.sh and provides a unified execution entry for MA automatic startup (Model Management - Usage Constraints). It performs the following operations:

- Model weight download

- Primary and secondary node identification (the node with index 0 in the ranktable is the primary node), and modification of the node IP configuration in the script

- Script directory migration (from external storage such as OBS/host to the container working directory)

- Automated deployment script execution at per-node granularity

The script is implemented as follows:

```bash
set +x
echo "server start!"

## Download weights
mkdir -p /mnt/cache
mkdir -p /workspace/scripts
SCRIPT_PATH=/workspace/scripts
cp -rf /mnt/obs/scripts/* $SCRIPT_PATH

MOTOR_SCRIPT_PATH="$SCRIPT_PATH/PyMotor"

WEIGHTS_DIR="/mnt/cache/GLM-5.1-W8A8"
if [ ! -d "$WEIGHTS_DIR" ];then
    echo "Download weights"
    [*Download model weights to: /mnt/cache/*]
    mv /mnt/cache/[*weight files*] /mnt/cache/GLM-5.1-W8A8/
    du -s /mnt/cache/GLM-5.1-W8A8
    df -h
else
    echo "Weight directory already exists"
fi

## vLLM 0.18.0 requires patching mooncake_connector.py to fix the GLM5.1 precision problem

## Update and generate ranktable.json
MS_GLOBAL_RANKTABLE_TABLE=/user/global/config/global_rank_table.json

while true; do
    json_string=$(cat $MS_GLOBAL_RANKTABLE_TABLE)
    echo $json_string;
    RESULT=$(jq -r '.status' $MS_GLOBAL_RANKTABLE_TABLE 2>/dev/null)
    echo $RESULT
    if [[ $RESULT = "completed" ]]; then
        echo "MA ranktable is completed";
        break;
    fi
    sleep 1;
done;

host_IP=$(hostname -I | xargs)
echo "host_IP = $host_IP"

### check port
netstat -anop

### Start YuanRong
mkdir -p /mnt/cache/logs
bash $SCRIPT_PATH/yuanrong/start_base_env.sh

NODE_IPS=$(jq -r '.server_group_list[].server_list[].server_ip' "$MS_GLOBAL_RANKTABLE_TABLE")
echo $NODE_IPS
IFS=$'\n' read -r -d '' -a ip_array <<< "$NODE_IPS"
P0="${ip_array[0]}"
P1="${ip_array[1]}"
P2="${ip_array[2]}"
P3="${ip_array[3]}"
D0="${ip_array[4]}"
D1="${ip_array[5]}"
D2="${ip_array[6]}"
D3="${ip_array[7]}"

echo "P0 = $P0"
echo "P1 = $P1"
echo "P2 = $P2"
echo "P3 = $P3"
echo "D0 = $D0"
echo "D1 = $D1"
echo "D2 = $D2"
echo "D3 = $D3"

## Start the service
source $MOTOR_SCRIPT_PATH/prepare.sh

LOG_DIR=/mnt/cache/logs/motor/$(date +%Y-%m-%d_%H-%M-%S)/
mkdir -p ${LOG_DIR}

echo "LOG_DIR: ${LOG_DIR}"

## Set the load balancing calling port of the inference engine to 1028 (that is, motor affinity scheduling is not used)
if [ "$host_IP" = "$P0" ]; then
    echo "this is p0 and proxy"
    echo "start proxy"
    nohup python $SCRIPT_PATH/load_balance_proxy_server_example.py \
        --port 1028 \
        --host 0.0.0.0 \
        --prefiller-hosts $P0 $P1 $P2 $P3 \
        --prefiller-ports 10000 10000 10000 10000 \
        --decoder-hosts $D0 $D0 $D1 $D1 $D2 $D2 $D3 $D3 \
        --decoder-ports 10000 10002 10000 10002 10000 10002 10000 10002 \
        2>&1 | tee ${LOG_DIR}/proxy.log &
fi

## Start motor and the inference instances
if [ "$host_IP" = "$P0" ]; then
    echo "p0 & coordinator"
    source $MOTOR_SCRIPT_PATH/start_motor.sh coordinator $P0 $P1 $P0 "coordinator" $P2 $P3 2>&1 | tee ${LOG_DIR}/coordinator.log &
    source $MOTOR_SCRIPT_PATH/start_motor.sh prefill $P0 $P1 $P0 "instance-p0" $P2 $P3 2>&1 | tee ${LOG_DIR}/p0.log
elif [ "$host_IP" = "$P1" ]; then
    echo "p1 & controller"
    source $MOTOR_SCRIPT_PATH/start_motor.sh controller $P0 $P1 $P1 "controller" $P2 $P3 2>&1 | tee ${LOG_DIR}/controller.log &
    source $MOTOR_SCRIPT_PATH/start_motor.sh prefill $P0 $P1 $P1 "instance-p0" $P2 $P3 2>&1 | tee ${LOG_DIR}/p1.log
elif [ "$host_IP" = "$P2" ]; then
    echo "p2 & kv_conductor"
    source $MOTOR_SCRIPT_PATH/start_motor.sh kv_conductor $P0 $P1 $P2 "kv_conductor" $P2 $P3 2>&1 | tee ${LOG_DIR}/kv_conductor.log &
    source $MOTOR_SCRIPT_PATH/start_motor.sh prefill $P0 $P1 $P2 "instance-p0" $P2 $P3 2>&1 | tee ${LOG_DIR}/p2.log
elif [ "$host_IP" = "$P3" ]; then
    echo "p3"
    source $MOTOR_SCRIPT_PATH/start_motor.sh prefill $P0 $P1 $P3 "instance-p0" $P2 $P3 2>&1 | tee ${LOG_DIR}/p3.log
elif [ "$host_IP" = "$D0" ]; then
    echo "d0"
    source $MOTOR_SCRIPT_PATH/start_motor.sh decode $P0 $P1 $D0 "instance-d0" $P2 $P3 2>&1 | tee ${LOG_DIR}/d0.log
elif [ "$host_IP" = "$D1" ]; then
    echo "d1"
    source $MOTOR_SCRIPT_PATH/start_motor.sh decode $P0 $P1 $D1 "instance-d0" $P2 $P3 2>&1 | tee ${LOG_DIR}/d1.log
elif [ "$host_IP" = "$D2" ]; then
    echo "d2"
    source $MOTOR_SCRIPT_PATH/start_motor.sh decode $P0 $P1 $D2 "instance-d0" $P2 $P3 2>&1 | tee ${LOG_DIR}/d2.log
elif [ "$host_IP" = "$D3" ]; then
    echo "d3"
    source $MOTOR_SCRIPT_PATH/start_motor.sh decode $P0 $P1 $D3 "instance-d0" $P2 $P3 2>&1 | tee ${LOG_DIR}/d3.log
fi

echo "server start end!"
sleep 36000000

```

Notes:

- The content in \[ \] needs to be supplemented according to the actual environment;

- The sleep field at the end of the script must be retained in the MA inference 1.0 scenario;

### YuanRong Multi-Level Cache Automated Deployment Script

#### Directory Architecture Overview

The [automated deployment script `start.sh`](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/auto_deployment_scripts/start.sh) calls [`yuanrong/start_base_env.sh`](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/auto_deployment_scripts/yuanrong/start_base_env.sh) by default. After this script waits for the deployed ETCD service `etcd-client-service.default.svc.cluster.local:2379` to pass the health check, it calls [`start_yr_worker.sh`](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/auto_deployment_scripts/yuanrong/start_yr_worker.sh) to start the YuanRong worker.

All three startup scripts calculate the waiting time through `/proc/uptime`, to prevent system clock adjustments from affecting the timeout determination, and use the GNU `timeout` to limit the duration of a single health probe. The total waiting upper limit for probing and retry sleeps is specified by `MAX_WAIT_S`, 600 seconds by default, and a direct timeout when set to 0. The retry interval `CHECK_INTERVAL_S` defaults to 10 seconds.

The two deployment solutions below each have an independent entry script, and `start_base_env.sh` does not automatically call them.

| Deployment Solution | Entry Script | ETCD Startup Method |
| --- | --- | --- |
| ETCD single-instance mode | [`start_base_yr_etcd_singleton.sh`](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/auto_deployment_scripts/yuanrong/start_base_yr_etcd_singleton.sh) | The primary node calls [`start_etcd.sh`](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/auto_deployment_scripts/yuanrong/start_etcd.sh) to start one ETCD instance. |
| ETCD pooled mode | [`start_base_yr_etcd_pool.sh`](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/auto_deployment_scripts/yuanrong/start_base_yr_etcd_pool.sh) | Uses the deployed ETCD cluster. |

To switch between solutions, first verify the installation package and patch paths according to the actual environment, and then replace `bash $SCRIPT_PATH/yuanrong/start_base_env.sh` in `start.sh` with the startup command in the corresponding section.

#### Installation Package Preparation

The deployment scripts use YuanRong 0.8.1 (Python 3.11, AArch64). First check the memory page size of the target environment:

```bash
getconf PAGESIZE
```

Contact YuanRong support personnel to obtain the `openyuanrong_datasystem-0.8.1-cp311-cp311-manylinux_2_35_aarch64.whl` matching the page size of the target environment, and place it in the `$SCRIPT_PATH/yuanrong/install_packages/` directory.

If the ETCD single-instance mode is used for deployment, download ETCD v3.5.10 in advance. You are advised to download the image from quay.io:

```bash
docker pull quay.io/coreos/etcd:v3.5.10
```

#### Deployment Solution 1 (ETCD Single-Instance Mode)

In single-instance mode, only the primary node starts ETCD. All nodes use the IP of the first node in the global Rank Table and port `12379` for health checks and connecting to ETCD.

The startup command is `bash $SCRIPT_PATH/yuanrong/start_base_yr_etcd_singleton.sh`. The following is the script example of `start_base_yr_etcd_singleton.sh`.

```bash
#!/bin/bash
# Obtain cluster node information
MS_GLOBAL_RANKTABLE_TABLE=/user/global/config/global_rank_table.json
SCRIPT_PATH=/workspace/scripts

while true; do
    json_string=$(cat $MS_GLOBAL_RANKTABLE_TABLE)
    echo $json_string;
    RESULT=$(jq -r '.status' $MS_GLOBAL_RANKTABLE_TABLE 2>/dev/null)
    echo $RESULT
    if [[ $RESULT = "completed" ]]; then
        echo "MA ranktable is completed";
        break;
    fi
    sleep 1;
done;

host_IP=$(hostname -I | xargs)
echo "host_IP = $host_IP"

NODE_IPS=$(jq -r '.server_group_list[].server_list[].server_ip' "$MS_GLOBAL_RANKTABLE_TABLE")
echo $NODE_IPS
IFS=$'\n' read -r -d '' -a ip_array <<<"$NODE_IPS"
master_ip="${ip_array[0]}"
echo "master_ip = $master_ip"

# Add the YuanRong & vllm-ascend patches
git config --global user.email "deploy@example.com"
git config --global user.name "deploy"
cd /vllm-workspace/vllm-ascend && git am $SCRIPT_PATH/yuanrong/install_packages/0001-Implement-yuanrong-backend.patch
cd /vllm-workspace/vllm && git am $SCRIPT_PATH/yuanrong/install_packages/0001-Bugfix-Fix-negative-local_cache_hit-in-P-D-disaggreg.patch
cd /vllm-workspace/vllm && git am $SCRIPT_PATH/yuanrong/install_packages/0001-fix-kv-pool-update-yuanrong-backend-handling.patch

# ETCD installation and deployment
cp $SCRIPT_PATH/yuanrong/install_packages/etcd-v3.5.10-linux-arm64/etcd /usr/local/bin/
cp $SCRIPT_PATH/yuanrong/install_packages/etcd-v3.5.10-linux-arm64/etcdctl /usr/local/bin/

ETCD_PORT=12379
ETCD_K8S_SERVICE="${master_ip}:${ETCD_PORT}"

# Only the primary node starts ETCD, and all nodes connect to the same address
if [ "${master_ip}" == "${host_IP}" ]; then
    bash "$SCRIPT_PATH/yuanrong/start_etcd.sh" "${ETCD_PORT}"
fi

# Wait for ETCD to start successfully
MAX_WAIT_S="${MAX_WAIT_S:-600}"
CHECK_INTERVAL_S="${CHECK_INTERVAL_S:-10}"

# /proc/uptime has a precision of one hundredth of a second and is not affected by system time rollback.
read_uptime_ms() {
    local seconds centiseconds
    IFS='. ' read -r seconds centiseconds _ < /proc/uptime || exit 1
    now_ms=$((seconds * 1000 + 10#$centiseconds * 10))
}

read_uptime_ms
start_ms=$now_ms
deadline_ms=$((start_ms + MAX_WAIT_S * 1000))
while true; do
    read_uptime_ms
    remaining_ms=$((deadline_ms - now_ms))
    if ((remaining_ms <= 0)); then
        echo "etcd not ready after ${MAX_WAIT_S}s: ${ETCD_K8S_SERVICE}" >&2
        exit 1
    fi

    # Probing and sleeping share the same deadline; the parameters of timeout and sleep are in seconds.
    printf -v remaining_s '%d.%03d' "$((remaining_ms / 1000))" "$((remaining_ms % 1000))"
    if timeout --foreground --signal=KILL "${remaining_s}s" \
        etcdctl --endpoints="${ETCD_K8S_SERVICE}" endpoint health >/dev/null 2>&1 &&
        read_uptime_ms && ((now_ms < deadline_ms)); then
        echo "etcd is ready: ${ETCD_K8S_SERVICE}"
        break
    fi

    read_uptime_ms
    remaining_ms=$((deadline_ms - now_ms))
    if ((remaining_ms <= 0)); then
        continue
    fi
    sleep_s="${CHECK_INTERVAL_S}"
    if ((remaining_ms < CHECK_INTERVAL_S * 1000)); then
        printf -v sleep_s '%d.%03d' "$((remaining_ms / 1000))" "$((remaining_ms % 1000))"
    fi
    elapsed_s=$(((now_ms - start_ms) / 1000))
    echo "waiting for etcd... elapsed ${elapsed_s}s, max ${MAX_WAIT_S}s, next check in ${sleep_s}s"
    sleep "${sleep_s}"
done

# Start the YuanRong worker
pip install $SCRIPT_PATH/yuanrong/install_packages/openyuanrong_datasystem-0.8.1-cp311-cp311-manylinux_2_35_aarch64.whl
cd $SCRIPT_PATH/yuanrong
bash start_yr_worker.sh "${ETCD_K8S_SERVICE}"
```

The content of start_etcd.sh is as follows:

```bash
#!/bin/bash
host_IP=$(hostname -I | xargs)
echo "host_IP = $host_IP"

export ETCD_IP="${host_IP}"
export ETCD_PORT=$1
export ETCD_PEER_PORT=12380
mkdir -p /mnt/cache/logs/etcd

etcd \
  --name etcd-single \
  --data-dir /mnt/cache/logs/etcd/etcd-data \
  --listen-client-urls http://0.0.0.0:${ETCD_PORT} \
  --advertise-client-urls http://${ETCD_IP}:${ETCD_PORT} \
  --listen-peer-urls http://0.0.0.0:${ETCD_PEER_PORT} \
  --initial-advertise-peer-urls http://${ETCD_IP}:${ETCD_PEER_PORT} \
  --initial-cluster etcd-single=http://${ETCD_IP}:${ETCD_PEER_PORT} \
  > /mnt/cache/logs/etcd/etcd.log 2>&1 &

sleep 3

etcdctl --endpoints "${ETCD_IP}:${ETCD_PORT}" put key "value"
etcdctl --endpoints "${ETCD_IP}:${ETCD_PORT}" get key
```

The content of start_yr_worker.sh is as follows:

```bash
# Obtain cluster node information
MS_GLOBAL_RANKTABLE_TABLE=/user/global/config/global_rank_table.json

while true; do
    json_string=$(cat $MS_GLOBAL_RANKTABLE_TABLE)
    echo $json_string;
    RESULT=$(jq -r '.status' $MS_GLOBAL_RANKTABLE_TABLE 2>/dev/null)
    echo $RESULT
    if [[ $RESULT = "completed" ]]; then
    echo "MA ranktable is completed";
    break;
    fi
    sleep 1;
done;

host_IP=$(hostname -I | xargs)
echo "host_IP = $host_IP"

NODE_IPS=$(jq -r '.server_group_list[].server_list[].server_ip' "$MS_GLOBAL_RANKTABLE_TABLE")
echo $NODE_IPS
IFS=$'\n' read -r -d '' -a ip_array <<< "$NODE_IPS"
master_ip="${ip_array[0]}"
echo "master_ip = $master_ip"

# Start the YuanRong worker
export HOST_IP=${host_IP}
export ETCD_K8S_SERVICE=$1
export WORKER_PORT=18481
export SHM_SIZE=512000
export NODE_TIMEOUT=300
export NODE_DEAD_TIMEOUT=600
export LIVENESS_PATH=/workspace/liveness
export DS_HOME_LOG="/mnt/cache/logs/ds/${HOST_IP}"

dsc1 start -t 600 -w \
    --worker_address "${HOST_IP}:${WORKER_PORT}" \
    --etcd_address "${ETCD_K8S_SERVICE}" \
    --cluster_name "etcd-glm5.1-EP" \
    --shared_memory_size_mb "${SHM_SIZE}" \
    --node_timeout_s "${NODE_TIMEOUT}" \
    --node_dead_timeout_s "${NODE_DEAD_TIMEOUT}" \
    --liveness_check_path "${LIVENESS_PATH}" \
    --log_dir "${DS_HOME_LOG}"

echo "yr worker start finished"

```

#### Deployment Solution 2 (ETCD Pooled Mode)

First deploy the ETCD cluster according to the [ETCD pooled deployment solution](#etcd-pooled-deployment-solution).

The startup command is `bash $SCRIPT_PATH/yuanrong/start_base_yr_etcd_pool.sh`. The following is the script example of `start_base_yr_etcd_pool.sh`.

```bash
#!/bin/bash
# Obtain cluster node information
MS_GLOBAL_RANKTABLE_TABLE=/user/global/config/global_rank_table.json
SCRIPT_PATH=/workspace/scripts

while true; do
    json_string=$(cat $MS_GLOBAL_RANKTABLE_TABLE)
    echo $json_string;
    RESULT=$(jq -r '.status' $MS_GLOBAL_RANKTABLE_TABLE 2>/dev/null)
    echo $RESULT
    if [[ $RESULT = "completed" ]]; then
        echo "MA ranktable is completed";
        break;
    fi
    sleep 1;
done;

host_IP=$(hostname -I | xargs)
echo "host_IP = $host_IP"

NODE_IPS=$(jq -r '.server_group_list[].server_list[].server_ip' "$MS_GLOBAL_RANKTABLE_TABLE")
echo $NODE_IPS
IFS=$'\n' read -r -d '' -a ip_array <<<"$NODE_IPS"
master_ip="${ip_array[0]}"
echo "master_ip = $master_ip"

# Add the YuanRong & vllm-ascend patches
git config --global user.email "deploy@example.com"
git config --global user.name "deploy"
cd /vllm-workspace/vllm-ascend && git am $SCRIPT_PATH/yuanrong/install_packages/0001-Implement-yuanrong-backend.patch
cd /vllm-workspace/vllm && git am $SCRIPT_PATH/yuanrong/install_packages/0001-Bugfix-Fix-negative-local_cache_hit-in-P-D-disaggreg.patch
cd /vllm-workspace/vllm && git am $SCRIPT_PATH/yuanrong/install_packages/0001-fix-kv-pool-update-yuanrong-backend-handling.patch

# ETCD installation and deployment
cp $SCRIPT_PATH/yuanrong/install_packages/etcd-v3.5.10-linux-arm64/etcd /usr/local/bin/
cp $SCRIPT_PATH/yuanrong/install_packages/etcd-v3.5.10-linux-arm64/etcdctl /usr/local/bin/

ETCD_K8S_SERVICE=etcd-client-service.default.svc.cluster.local:2379
# Wait for ETCD to start successfully
MAX_WAIT_S="${MAX_WAIT_S:-600}"
CHECK_INTERVAL_S="${CHECK_INTERVAL_S:-10}"

# /proc/uptime has a precision of one hundredth of a second and is not affected by system time rollback.
read_uptime_ms() {
    local seconds centiseconds
    IFS='. ' read -r seconds centiseconds _ < /proc/uptime || exit 1
    now_ms=$((seconds * 1000 + 10#$centiseconds * 10))
}

read_uptime_ms
start_ms=$now_ms
deadline_ms=$((start_ms + MAX_WAIT_S * 1000))
while true; do
    read_uptime_ms
    remaining_ms=$((deadline_ms - now_ms))
    if ((remaining_ms <= 0)); then
        echo "etcd not ready after ${MAX_WAIT_S}s: ${ETCD_K8S_SERVICE}" >&2
        exit 1
    fi

    # Probing and sleeping share the same deadline; the parameters of timeout and sleep are in seconds.
    printf -v remaining_s '%d.%03d' "$((remaining_ms / 1000))" "$((remaining_ms % 1000))"
    if timeout --foreground --signal=KILL "${remaining_s}s" \
        etcdctl --endpoints="${ETCD_K8S_SERVICE}" endpoint health >/dev/null 2>&1 &&
        read_uptime_ms && ((now_ms < deadline_ms)); then
        echo "etcd is ready: ${ETCD_K8S_SERVICE}"
        break
    fi

    read_uptime_ms
    remaining_ms=$((deadline_ms - now_ms))
    if ((remaining_ms <= 0)); then
        continue
    fi
    sleep_s="${CHECK_INTERVAL_S}"
    if ((remaining_ms < CHECK_INTERVAL_S * 1000)); then
        printf -v sleep_s '%d.%03d' "$((remaining_ms / 1000))" "$((remaining_ms % 1000))"
    fi
    elapsed_s=$(((now_ms - start_ms) / 1000))
    echo "waiting for etcd... elapsed ${elapsed_s}s, max ${MAX_WAIT_S}s, next check in ${sleep_s}s"
    sleep "${sleep_s}"
done

# Start the YuanRong worker
pip install $SCRIPT_PATH/yuanrong/install_packages/openyuanrong_datasystem-0.8.1-cp311-cp311-manylinux_2_35_aarch64.whl
cd $SCRIPT_PATH/yuanrong
bash start_yr_worker.sh "${ETCD_K8S_SERVICE}"
```

The content of start_yr_worker.sh is as follows:

```bash
# Obtain cluster node information
MS_GLOBAL_RANKTABLE_TABLE=/user/global/config/global_rank_table.json

while true; do
    echo $json_string;
    json_string=$(cat $MS_GLOBAL_RANKTABLE_TABLE)
    RESULT=$(jq -r '.status' $MS_GLOBAL_RANKTABLE_TABLE 2>/dev/null)
    echo $RESULT
    if [[ $RESULT = "completed" ]]; then
    echo "MA ranktable is completed";
    break;
    fi
    sleep 1;
done;

host_IP=$(hostname -I | xargs)
echo "host_IP = $host_IP"

NODE_IPS=$(jq -r '.server_group_list[].server_list[].server_ip' "$MS_GLOBAL_RANKTABLE_TABLE")
echo $NODE_IPS
IFS=$'\n' read -r -d '' -a ip_array <<< "$NODE_IPS"
master_ip="${ip_array[0]}"
echo "master_ip = $master_ip"

# Start the YuanRong worker
export HOST_IP=${host_IP}
export ETCD_K8S_SERVICE=$1
export WORKER_PORT=18481
export SHM_SIZE=512000
export NODE_TIMEOUT=300
export NODE_DEAD_TIMEOUT=600
export LIVENESS_PATH=/workspace/liveness
export DS_HOME_LOG="/mnt/cache/logs/ds/${HOST_IP}"

dsc1 start -t 600 -w \
    --worker_address "${HOST_IP}:${WORKER_PORT}" \
    --etcd_address "${ETCD_K8S_SERVICE}" \
    --cluster_name "etcd-glm5.1-EP" \
    --shared_memory_size_mb "${SHM_SIZE}" \
    --node_timeout_s "${NODE_TIMEOUT}" \
    --node_dead_timeout_s "${NODE_DEAD_TIMEOUT}" \
    --liveness_check_path "${LIVENESS_PATH}" \
    --log_dir "${DS_HOME_LOG}"

echo "yr worker start finished"
```

### MindIE Motor Automated Deployment Script

#### Directory Architecture Overview

This guide deploys large-EP-instance-level scheduling based on ModelArts, and MindIE Motor performs affinity scheduling based on DP domains within large-EP instances. The cluster deployment and reliability overview is shown in the following figure:

![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image31.png)

Under the preceding ModelArts cluster deployment form, the MindIE Motor deployment within a single EP instance is shown in the following figure:
![](../../../../../zh/user_guide/deployment/cases/ModelArts_yuanrong/imgs/MA_GLM5_yuanrong_Motor_8Node_BigEP_image32.png)

#### Installation Package Preparation Based on the vLLM Image

Download motor and its dependencies offline, mainly including the following parts:

- motor whl package

- dependencies in motor requirements.txt

- libzmq

- pciutils

- motor source code, used to copy the examples directory. Place the examples directory under the
  /mnt/obs/scripts/PyMotor path

#### Installation Package Preparation Based on the motor Image

Copy the examples directory from the container

Place the examples directory under the /mnt/obs/scripts/PyMotor path

```bash
IMAGE="<*image name or image ID*>"
cid=$(docker create "$IMAGE")
docker cp "$cid:/tmp/motor/examples" /mnt/obs/scripts/PyMotor/examples
docker rm "$cid"

```

#### Preparing the Startup Script

Use prepare.sh to generate the startup script. The content of prepare.sh is as follows

```bash
EXAMPLES_PATH="/mnt/obs/scripts/PyMotor/examples" # Path of the host examples deployment scripts
CONFIGMAP_PATH="/mnt/obs/scripts/PyMotor/configmap" # Path of the service startup scripts, which needs to be mounted into the container
USER_CONFIG_PATH="/mnt/obs/scripts/PyMotor/model_configs/vllm/models/GLM/5/user_config.json" # user_config.json path
ENV_PATH="/mnt/obs/scripts/PyMotor/model_configs/vllm/models/GLM/5/env.json" # env.json path
mkdir -p $CONFIGMAP_PATH
# The container startup script boot.sh calls other scripts in the startup directory at runtime; they need to be copied together to the $CONFIGMAP_PATH directory.
cp -f $EXAMPLES_PATH/deployer/startup/boot.sh $CONFIGMAP_PATH/boot.sh
cp -f $EXAMPLES_PATH/deployer/startup/common.sh $CONFIGMAP_PATH/common.sh
cp -f $EXAMPLES_PATH/deployer/startup/mooncake_config.py $CONFIGMAP_PATH/mooncake_config.py
cp -f $EXAMPLES_PATH/deployer/startup/roles/* $CONFIGMAP_PATH/

# Copy the prepared user_config.json and env.json configuration files to the $CONFIGMAP_PATH directory
[ ! -f "$CONFIGMAP_PATH/user_config.json" ] && cp -f $USER_CONFIG_PATH $CONFIGMAP_PATH/user_config.json
[ ! -f "$CONFIGMAP_PATH/env.json" ] && cp -f $ENV_PATH $CONFIGMAP_PATH/env.json
# If the environment variables have been loaded but have changed, clear the old environment variables first.
sed -i '/^function set_controller_env()/,/^}/d' $CONFIGMAP_PATH/controller.sh
sed -i '/^function set_coordinator_env()/,/^}/d' $CONFIGMAP_PATH/coordinator.sh
sed -i '/^function set_prefill_env()/,/^}/d' $CONFIGMAP_PATH/engine.sh
sed -i '/^function set_decode_env()/,/^}/d' $CONFIGMAP_PATH/engine.sh
sed -i '/^function set_common_env()/,/^}/d' $CONFIGMAP_PATH/common.sh
sed -i '/^function set_kv_pool_env()/,/^}/d' $CONFIGMAP_PATH/kv_pool.sh
sed -i '/^function set_kv_conductor_env()/,/^}/d' $CONFIGMAP_PATH/kv_conductor.sh
sed -i '/^function set_controller_env()/,/^}/d' $CONFIGMAP_PATH/all_combine_in_single_container.sh
sed -i '/^function set_coordinator_env()/,/^}/d' $CONFIGMAP_PATH/all_combine_in_single_container.sh
sed -i '/^function set_prefill_env()/,/^}/d' $CONFIGMAP_PATH/all_combine_in_single_container.sh
sed -i '/^function set_decode_env()/,/^}/d' $CONFIGMAP_PATH/all_combine_in_single_container.sh
sed -i '/^function set_kv_pool_env()/,/^}/d' $CONFIGMAP_PATH/all_combine_in_single_container.sh
sed -i '/^function set_kv_conductor_env()/,/^}/d' $CONFIGMAP_PATH/all_combine_in_single_container.sh
sed -i '/./,$!d' $CONFIGMAP_PATH/common.sh

# Load the environment variables in user_config.json and env.json, and apply them to the container startup script.
python $EXAMPLES_PATH/deployer/startup/set_env_docker.py --configmap_path $CONFIGMAP_PATH

```

#### Modifying user_config.json and env.json

Model: GLM5.1

Hardware information: Atlas 800I A2 inference servers, 8 machines

The content of user_config.json is as follows

```json
{
    "version": "v2.0",
    "motor_deploy_config": {
        "p_instances_num": 1,
        "d_instances_num": 1,
        "single_p_instance_pod_num": 4,
        "single_d_instance_pod_num": 4,
        "p_pod_npu_num": 8,
        "d_pod_npu_num": 8,
        "image_name": "mindie-motor-vllm:r0.17.0rc1-800I-A2-py311-lts-aarch64",
        "job_id": "mindie-motor",
        "hardware_type": "800I_A2",
        "env_path": "./conf/env.json",
        "weight_mount_path": "/mnt/cache/GLM-5.1-W8A8",
        "deploy_mode": "multi_deployment"
    },
    "motor_controller_config": {
        "api_config": {
            "controller_api_port": 2026
        }
    },
    "motor_coordinator_config": {
        "logging_config": {
            "log_level": "INFO"
        },
        "scheduler_config": {
            "deploy_mode": "cpcd_separate",
            "scheduler_type": "kv_cache_affinity"
        },
        "api_config": {
            "coordinator_api_infer_port": 1026,
            "coordinator_api_mgmt_port": 4026
        }
    },
    "motor_nodemanger_config": {},
    "motor_engine_prefill_config": {
        "engine_type": "vllm",
        "motor_nodemanger_config": {
            "api_config": {
                "node_manager_port": 3026
            }
        },
        "model_config": {
            "model_name": "glm51",
            "model_path": "/mnt/cache/GLM-5.1-W8A8",
            "npu_mem_utils": 0.92,
            "parallel_config": {
                "dp_size": 4,
                "tp_size": 8,
                "pp_size": 1,
                "enable_ep": true,
                "dp_rpc_port": 10521
            }
        },
        "engine_config": {
            "kv-events-config": {
                "publisher": "zmq",
                "enable_kv_cache_events": true,
                "endpoint": "tcp://*:5557",
                "topic": "kv-events",
                "replay_endpoint": "tcp://*:6667"
            },
            "enable-log-requests": true,
            "enable-expert-parallel": true,
            "enable-chunked-prefill": true,
            "enable-prefix-caching": true,
            "enable-prompt-tokens-details": true,
            "seed": 1024,
            "max-model-len": 202752,
            "max-num-batched-tokens": 4096,
            "trust-remote-code": true,
            "max-num-seqs": 32,
            "quantization": "ascend",
            "async-scheduling": true,
            "enforce-eager": true,
            "enable-auto-tool-choice": true,
            "tool-call-parser": "glm47",
            "default-chat-template-kwargs": {
                "enable_thinking": false
            },
            "speculative-config": {
                "num_speculative_tokens": 3,
                "method": "deepseek_mtp"
            },
            "additional-config": {
                "recompute_scheduler_enable": true,
                "multistream_overlap_shared_expert": true,
                "fuse_qknorm_rope": false,
                "fuse_muls_add": true,
                "enable_npugraph_ex": true,
                "layer_sharding": [
                    "q_b_proj",
                    "o_proj"
                ]
            },
            "kv_transfer_config": {
                "kv_connector": "MultiConnector",
                "engine_id": "0",
                "kv_role": "kv_producer",
                "kv_connector_extra_config": {
                    "connectors": [
                        {
                            "kv_connector": "MooncakeConnectorV1",
                            "kv_role": "kv_producer",
                            "kv_port": "30100",
                            "kv_connector_module_path": "vllm_ascend.distributed.mooncake_connector",
                            "kv_connector_extra_config": {
                                "use_ascend_direct": true,
                                "prefill": {
                                    "dp_size": 4,
                                    "tp_size": 8
                                },
                                "decode": {
                                    "dp_size": 8,
                                    "tp_size": 4
                                }
                            }
                        },
                        {
                            "kv_connector": "AscendStoreConnector",
                            "kv_role": "kv_producer",
                            "kv_connector_extra_config": {
                                "lookup_rpc_port": "10521",
                                "backend": "yuanrong"
                            }
                        }
                    ]
                }
            },
            "health_check_config": {
                "health_collector_timeout": 5,
                "health_collector_timeout_retry_attempts": 3,
                "startup_timeout": 1800
            }
        }
    },
    "motor_engine_decode_config": {
        "engine_type": "vllm",
        "motor_nodemanger_config": {
            "api_config": {
                "node_manager_port": 3026
            }
        },
        "model_config": {
            "model_name": "glm51",
            "model_path": "/mnt/cache/GLM-5.1-W8A8",
            "npu_mem_utils": 0.92,
            "parallel_config": {
                "dp_size": 8,
                "tp_size": 4,
                "pp_size": 1,
                "enable_ep": true,
                "dp_rpc_port": 10521
            }
        },
        "engine_config": {
            "enable-log-requests": true,
            "enable-expert-parallel": true,
            "enable-chunked-prefill": true,
            "enable-prefix-caching": true,
            "enable-prompt-tokens-details": true,
            "seed": 1024,
            "max-model-len": 202752,
            "max-num-batched-tokens": 128,
            "trust-remote-code": true,
            "max-num-seqs": 48,
            "async-scheduling": true,
            "quantization": "ascend",
            "enable-auto-tool-choice": true,
            "tool-call-parser": "glm47",
            "default-chat-template-kwargs": {
                "enable_thinking": false
            },
            "speculative-config": {
                "num_speculative_tokens": 3,
                "method": "deepseek_mtp"
            },
            "compilation_config": {
                "cudagraph_capture_sizes": [
                    1,
                    4,
                    8,
                    16,
                    32,
                    48,
                    56,
                    64,
                    80,
                    96
                ],
                "cudagraph_mode": "FULL_DECODE_ONLY"
            },
            "additional-config": {
                "recompute_scheduler_enable": true,
                "multistream_overlap_shared_expert": true,
                "fuse_qknorm_rope": false,
                "fuse_muls_add": true,
                "enable_npugraph_ex": true
            },
            "kv_transfer_config": {
                "kv_connector": "MultiConnector",
                "kv_role": "kv_consumer",
                "kv_connector_extra_config": {
                    "connectors": [
                        {
                            "kv_connector": "MooncakeConnectorV1",
                            "kv_role": "kv_consumer",
                            "kv_port": "30100",
                            "kv_connector_module_path": "vllm_ascend.distributed.mooncake_connector",
                            "kv_connector_extra_config": {
                                "use_ascend_direct": true,
                                "prefill": {
                                    "dp_size": 4,
                                    "tp_size": 8
                                },
                                "decode": {
                                    "dp_size": 8,
                                    "tp_size": 4
                                }
                            }
                        },
                        {
                            "kv_connector": "AscendStoreConnector",
                            "kv_role": "kv_consumer",
                            "kv_connector_extra_config": {
                                "lookup_rpc_port": "10521",
                                "backend": "yuanrong"
                            }
                        }
                    ]
                }
            }
        }
    }
}

```

The content of env.json is as follows

```json
{
  "version": "2.0.0",
  "motor_common_env": {
    "CANN_INSTALL_PATH": "/usr/local/Ascend",
    "MOTOR_LOG_ROOT_PATH": "/root/ascend/log"
  },
  "motor_controller_env": {},
  "motor_coordinator_env": {},
  "motor_engine_prefill_env": {
    "VLLM_LOGGING_LEVEL": "INFO",
    "VLLM_ASCEND_ENABLE_MLAPO": 1,
    "VLLM_ASCEND_ENABLE_NZ": 1,
    "HCCL_OP_EXPANSION_MODE": "AIV",
    "OMP_PROC_BIND": "false",
    "OMP_NUM_THREADS": 10,
    "VLLM_USE_V1": 1,
    "HCCL_BUFFSIZE": 256,
    "PYTORCH_NPU_ALLOC_CONF": "expandable_segments:True",
    "VLLM_ASCEND_BALANCE_SCHEDULING": 0,
    "TASK_QUEUE_ENABLE": 1,
    "CPU_AFFINITY_CONF": 1,
    "VLLM_ASCEND_ENABLE_FLASHCOMM1": 1,
    "ASCEND_AGGREGATE_ENABLE": 1,
    "ASCEND_TRANSPORT_PRINT": 1,
    "ACL_OP_INIT_MODE": 1,
    "VLLM_NIXL_ABORT_REQUEST_TIMEOUT": 300,
    "ASCEND_CONNECT_TIMEOUT": 300000,
    "ASCEND_TRANSFER_TIMEOUT": 300000,
    "ASCEND_BUFFER_POOL": "4:8",
    "HCCL_INTRA_ROCE_ENABLE": 1,
    "DS_H2D_MEMCPY_POLICY": "direct",
    "DS_D2H_MEMCPY_POLICY": "direct"
  },
  "motor_engine_decode_env": {
    "VLLM_LOGGING_LEVEL": "INFO",
    "VLLM_ASCEND_ENABLE_MLAPO": 1,
    "VLLM_ASCEND_ENABLE_NZ": 1,
    "HCCL_OP_EXPANSION_MODE": "AIV",
    "OMP_PROC_BIND": "false",
    "OMP_NUM_THREADS": 10,
    "VLLM_USE_V1": 1,
    "HCCL_BUFFSIZE": 512,
    "PYTORCH_NPU_ALLOC_CONF": "expandable_segments:True",
    "VLLM_ASCEND_BALANCE_SCHEDULING": 0,
    "TASK_QUEUE_ENABLE": 1,
    "CPU_AFFINITY_CONF": 1,
    "ASCEND_AGGREGATE_ENABLE": 1,
    "ASCEND_TRANSPORT_PRINT": 1,
    "ACL_OP_INIT_MODE": 1,
    "VLLM_NIXL_ABORT_REQUEST_TIMEOUT": 300,
    "ASCEND_CONNECT_TIMEOUT": 300000,
    "ASCEND_TRANSFER_TIMEOUT": 300000,
    "ASCEND_BUFFER_POOL": "4:8",
    "HCCL_INTRA_ROCE_ENABLE": 1,
    "DS_H2D_MEMCPY_POLICY": "direct",
    "DS_D2H_MEMCPY_POLICY": "direct"
  },
  "motor_kv_cache_store_env": {},
  "motor_kv_conductor_env": {}
}

```

#### Adding the start_motor.sh Script

As the entry point for motor startup, it mainly does the following:

- Installs motor dependencies offline

- Sets environment variables

- Starts the motor process

The content of start_motor.sh is as follows:

```bash
# install dependency. $MOTOR_SCRIPT_PATH is passed by the upper-layer script start.sh. If the motor image is used, this variable does not need to be passed.
pip install --no-index --find-links=$MOTOR_SCRIPT_PATH/packages -r $MOTOR_SCRIPT_PATH/configmap/requirements.txt
# install pciutils
dpkg -i $MOTOR_SCRIPT_PATH/pciutils-offline/*.deb
# install libzmq
dpkg -i $MOTOR_SCRIPT_PATH/libzmq-offline/*.deb
# install motor
pip install $MOTOR_SCRIPT_PATH/MindIE-Motor/dist/motor-*.whl
echo "motor install succeed"
# copy conductor
cp $MOTOR_SCRIPT_PATH/mooncake_conductor /usr/local/bin/
# export env
export CONFIGMAP_PATH=$MOTOR_SCRIPT_PATH/configmap
export CONFIG_PATH=$MOTOR_SCRIPT_PATH/configmap
export ROLE=$1
export COORDINATOR_SERVICE=$2
export CONTROLLER_SERVICE=$3
export POD_IP=$4
export MOTOR_LOG_ROOT_PATH=/mnt/cache/logs/
export JOB_NAME=$5
export KV_CONDUCTOR_SERVICE=$6
export KVP_MASTER_SERVICE=$7
# yuanrong
export DS_WORKER_ADDR="${POD_IP}:18481"
unset GOOGLE_LOGTOSTDERR GOOGLE_ALSOLOGTOSTDERR
source $CONFIGMAP_PATH/boot.sh
echo "start boot.sh"

```

In the start.sh script, start_motor.sh is called

```shell
# Other content omitted...

# ============ Start different roles based on the node IP ============
# p0 node: coordinator + prefill
if [ "$host_IP" = "$P0" ]; then
    echo "p0 & coordinator"
    source $MOTOR_SCRIPT_PATH/start_motor.sh coordinator $P0 $P1 $P0 "coordinator" $P2 $P3 2>&1 | tee ${LOG_DIR}/coordinator.log &
    source $MOTOR_SCRIPT_PATH/start_motor.sh prefill $P0 $P1 $P0 "instance-p0" $P2 $P3 2>&1 | tee ${LOG_DIR}/p0.log
# p1 node: controller + prefill
elif [ "$host_IP" = "$P1" ]; then
    echo "p1 & controller"
    source $MOTOR_SCRIPT_PATH/start_motor.sh controller $P0 $P1 $P1 "controller" $P2 $P3 2>&1 | tee ${LOG_DIR}/controller.log &
    source $MOTOR_SCRIPT_PATH/start_motor.sh prefill $P0 $P1 $P1 "instance-p0" $P2 $P3 2>&1 | tee ${LOG_DIR}/p1.log
# p2 node: kv_conductor + prefill
elif [ "$host_IP" = "$P2" ]; then
    echo "p2 & kv_conductor"
    source $MOTOR_SCRIPT_PATH/start_motor.sh kv_conductor $P0 $P1 $P2 "kv_conductor" $P2 $P3 2>&1 | tee ${LOG_DIR}/kv_conductor.log &
    source $MOTOR_SCRIPT_PATH/start_motor.sh prefill $P0 $P1 $P2 "instance-p0" $P2 $P3 2>&1 | tee ${LOG_DIR}/p2.log
elif [ "$host_IP" = "$P3" ]; then
    echo "p3"
    source $MOTOR_SCRIPT_PATH/start_motor.sh prefill $P0 $P1 $P3 "instance-p0" $P2 $P3 2>&1 | tee ${LOG_DIR}/p3.log
elif [ "$host_IP" = "$D0" ]; then
    echo "d0"
    source $MOTOR_SCRIPT_PATH/start_motor.sh decode $P0 $P1 $D0 "instance-d0" $P2 $P3 2>&1 | tee ${LOG_DIR}/d0.log
elif [ "$host_IP" = "$D1" ]; then
    echo "d1"
    source $MOTOR_SCRIPT_PATH/start_motor.sh decode $P0 $P1 $D1 "instance-d0" $P2 $P3 2>&1 | tee ${LOG_DIR}/d1.log
elif [ "$host_IP" = "$D2" ]; then
    echo "d2"
    source $MOTOR_SCRIPT_PATH/start_motor.sh decode $P0 $P1 $D2 "instance-d0" $P2 $P3 2>&1 | tee ${LOG_DIR}/d2.log
elif [ "$host_IP" = "$D3" ]; then
    echo "d3"
    source $MOTOR_SCRIPT_PATH/start_motor.sh decode $P0 $P1 $D3 "instance-d0" $P2 $P3 2>&1 | tee ${LOG_DIR}/d3.log
fi

# Other content omitted...

```

### ETCD Pooled Deployment Solution

#### Deployment Solution Introduction

In the cross-node KV cache pooling solution that uses YuanRong, ETCD is used as the central management node to process and forward computing node information and service data information. ETCD deployment must meet the following requirements:

- Based on the dedicated resource pool (cluster) granularity, any computing node in the resource pool can be managed;

- Supports ETCD abnormal self-recovery (process-level and container-level);

- After ETCD abnormal self-recovery, the external access identifier of the newly started ETCD remains unchanged (IP/DNS/k8s
  service or others);

Based on the preceding requirements, the deployment solution is defined as: within the MA resource tenant, use CCE to deploy the ETCD container, with ETCD communicating through the headless
service, and external access through clusterIP;

#### Deployment Script Implementation

The etcd-all-latest.yaml script is implemented as follows. The image address in line 22 needs to be modified based on the actual image (field: swr.cn...)

```yaml
apiVersion: apps/v1
kind: StatefulSet
metadata:
  labels:
    appgroup: ''
    version: v1
  name: etcd
  namespace: default
spec:
  selector:
    matchLabels:
      app: etcd
      version: v1
  template:
    metadata:
      labels:
        app: etcd
        version: v1
    spec:
      containers:
        - name: etcd-server
          image: swr.cn-southwest-2.myhuaweicloud.com/private-cs/etcd:v3.5.10
          command:
            - /usr/local/bin/etcd
          args:
            - --name=$(POD_NAME)
            - --data-dir=/tmp/etcd-yuanrong
            - --listen-peer-urls=http://0.0.0.0:2380
            - --listen-client-urls=http://0.0.0.0:2379
            - --advertise-client-urls=http://$(POD_NAME).etcd-headless.default.svc.cluster.local:2379
            - --initial-advertise-peer-urls=http://$(POD_NAME).etcd-headless.default.svc.cluster.local:2380
            - --initial-cluster=etcd-0=http://etcd-0.etcd-headless.default.svc.cluster.local:2380,etcd-1=http://etcd-1.etcd-headless.default.svc.cluster.local:2380,etcd-2=http://etcd-2.etcd-headless.default.svc.cluster.local:2380
            - --initial-cluster-state=new
            - --initial-cluster-token=etcd-cluster-token
            - --auto-compaction-retention=1
          imagePullPolicy: Always
          env:
            - name: PAAS_APP_NAME
              value: etcd
            - name: PAAS_NAMESPACE
              value: default
            - name: POD_NAME
              valueFrom:
                fieldRef:
                  fieldPath: metadata.name
          resources:
            requests:
              cpu: 100m
              memory: 256Mi
            limits:
              cpu: 2000m
              memory: 8192Mi
          livenessProbe:
            tcpSocket:
              port: 2379
            initialDelaySeconds: 10
            periodSeconds: 10
            timeoutSeconds: 5
          readinessProbe:
            tcpSocket:
              port: 2379
            initialDelaySeconds: 5
            periodSeconds: 5
            timeoutSeconds: 5
          volumeMounts:
            - name: etcd-data
              readOnly: false
              mountPath: /tmp/etcd-yuanrong
              subPath:
      imagePullSecrets:
        - name: default-secret
      affinity:
        podAntiAffinity:
          preferredDuringSchedulingIgnoredDuringExecution:
            - weight: 100
              podAffinityTerm:
                labelSelector:
                  matchExpressions:
                    - key: app
                      operator: In
                      values:
                        - etcd
                topologyKey: kubernetes.io/hostname
      terminationGracePeriodSeconds: 30
      dnsPolicy: ClusterFirst
      tolerations:
        - key: node.kubernetes.io/not-ready
          operator: Exists
          effect: NoExecute
          tolerationSeconds: 300
        - key: node.kubernetes.io/unreachable
          operator: Exists
          effect: NoExecute
          tolerationSeconds: 300
      initContainers: []
      volumes:
        - name: etcd-data
          hostPath:
            path: /tmp/etcd-yuanrong
  serviceName: etcd-headless
  replicas: 3
  podManagementPolicy: OrderedReady
  revisionHistoryLimit: 10
  updateStrategy:
    type: RollingUpdate

---
apiVersion: v1
kind: Service
metadata:
  name: etcd-headless
  labels:
    app: etcd
    version: v1
  namespace: default
spec:
  selector:
    app: etcd
    version: v1
  clusterIP: None
  ports:
    - name: peer
      targetPort: 2380
      nodePort: 0
      port: 2380
      protocol: TCP

---
apiVersion: v1
kind: Service
metadata:
  name: etcd-client-service
  labels:
    app: etcd
    version: v1
  namespace: default
  annotations: {}
spec:
  selector:
    app: etcd
    version: v1
  ports:
    - name: cce-service-0
      targetPort: 2379
      nodePort: 0
      port: 2379
      protocol: TCP
  type: ClusterIP

```

## Health Check Configuration

### Overall Introduction

In the large-EP deployment scenario of this guide (ModelArts inference 1.0), the following health detection capabilities are included:

- Readiness probe: periodically performs readiness detection on the large model service. After the probe failures exceed the limit, MA restarts the inference service container and performs a complete deployment operation

- Liveness probe: periodically performs liveness detection on the large model service and YuanRong. After the probe failures exceed the limit, MA restarts the inference service container and performs a complete deployment operation;

Notes:

- The readiness probe checks only the vllm service status

- The liveness probe checks the vllm service and YuanRong status

- Failure of either the readiness probe or the liveness probe exceeding the maximum number of times triggers an MA service restart

### Readiness Probe Check Script

The readiness probe script does not distinguish between primary and secondary nodes. It is named vllm_probe.py and performs the following operations:

- Primary and secondary node identification (a node whose hostname contains the head field is the primary node);

- Constructs an HTTP request to the model service on the primary node (v1/chat/completions);

- Determines whether the request is correctly returned;

The script is implemented as follows:

```python
import sys
import subprocess
import requests
import socket
import logging
import json
logging.basicConfig(format='%(asctime)s [%(levelname)s] [%(filename)s:%(lineno)d] %(message)s',datefmt='%Y-%m-%d %H:%M:%S', level=logging.INFO, filename='/mnt/cache/health_check_probe.log', filemode='a')

if __name__ == "__main__":

    # only master node has this resource. For slave node, do not check vllm process.
    hostname = socket.gethostname()
    if "head" not in hostname:
        logging.debug(f"node {hostname} is not head, do not need probe")
        sys.exit(0)
    logging.info("health check start")

    local_ip = socket.gethostbyname(hostname)
    api_url = f"http://{local_ip}:1025/v1/chat/completions"

    headers = {
        'Content-Type': 'application/json',
    }
    request_data = {
        "model": "glm51",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": False,
        "max_tokens": 2,
        "temperature": 0.6,
        "chat_template_kwargs":{"enable_thinking":False}
    }

    try:
        response = requests.post(
            api_url,
            json=request_data,
            headers=headers,
            stream=False,
            timeout=1200
        )
    except Exception as e:
        logging.error(f"requests post failed, Exception: {e}")
        sys.exit(1)

    if response.status_code != 200:
        logging.error(f"Response error, status code: {response.status_code}, text: {response.text}")
        sys.exit(1)

    try:
        response_info = json.loads(response.text)
        if len(response_info['choices'][0]['message']['content']) == 0:
            logging.error("response content len is 0")
            sys.exit(1)
    except Exception as e:
        logging.error(f"json parse failed, text: {response.text}, Exception: {e}")
        sys.exit(1)

    logging.info(f"health check success, response: {response.text}")

```

### Liveness Probe Check Script

The liveness probe script does not distinguish between primary and secondary nodes. It is named vllm_probe_yr.py and performs the following operations:

- Performs the YuanRong health check

- Primary and secondary node identification (a node whose hostname contains the head field is the primary node);

- Constructs an HTTP request to the model service on the primary node (v1/chat/completions);

- Determines whether the request is correctly returned;

Note: the file utils.sh on which the script depends needs to be manually uploaded to the same directory as the script. The utils.sh script is implemented as follows:

```bash
#!/bin/bash
set -e

shopt -s expand_aliases

readonly UTILS_WORK_DIR=$(dirname "$(readlink -f "$0")")
readonly UTILS_LOG_FILE=${WORKER_LOG_DIR}/container.log
readonly UTILS_LOCK_FILE=${WORKER_LOG_DIR}/.loglock
readonly UTILS_LOCK_DIR=${WORKER_LOG_DIR}/.loglockdir
readonly UTILS_MAX_LOG_SIZE=10485760 # not 10MB
readonly UTILS_MAX_LOG_COUNT=9 # not include the current log file.
readonly UTILS_POD_NAME=${POD_NAME:-$(hostname)}
readonly UTILS_PREFIX=${UTILS_LOG_FILE%.*}
readonly UTILS_SUFFIX=${UTILS_LOG_FILE#*.}

alias ilog='utils_log I ${BASH_SOURCE##*/}:${LINENO}'
alias wlog='utils_log W ${BASH_SOURCE##*/}:${LINENO}'
alias elog='utils_log E ${BASH_SOURCE##*/}:${LINENO}'

function utils_log_impl() {
    echo -e "$(date -u '+%Y-%m-%dT%H:%M:%S.%6N') $1 | $2 | ${UTILS_POD_NAME} | $$ |   | $3" >> ${UTILS_LOG_FILE}
    if [ "$1" == "E" -o "$1" == "W" ]; then
        echo -e "$3" >&2
    fi
}

function utils_rm_logfile() {
    local files=($(ls ${UTILS_PREFIX}.*.${UTILS_SUFFIX}))
    local to_del_count=$((${#files[@]} - ${UTILS_MAX_LOG_COUNT}))
    for file in "${files[@]}"; do
        if [ ${to_del_count} -lt 1 ]; then
            break
        fi
        to_del_count=$((to_del_count-1))
        utils_log_impl I ${BASH_SOURCE##*/}:${LINENO} "rm log file ${file}"
        rm ${file}
    done
}

# rotate the logs if log file exceeds the max size
function utils_rotate_logfile() {
    local cur_time_str=$(date -u "+%Y%m%d%H%M%S")
    local new_log_file=${UTILS_PREFIX}.${cur_time_str}.${UTILS_SUFFIX}
    local file_size=$((du -b ${UTILS_LOG_FILE} 2>/dev/null || echo 0) | awk '{print $1}')
    if [ ${file_size} -gt ${UTILS_MAX_LOG_SIZE} ]; then
        mv ${UTILS_LOG_FILE} ${new_log_file}
        touch ${UTILS_LOG_FILE}
        touch ${UTILS_LOG_FILE}
        utils_rm_logfile
    fi
}

function utils_trylock_exec() {
    local cmd="$1"
    if command -v flock >/dev/null 2>&1; then
        flock -n ${UTILS_LOCK_FILE} -c "$cmd"
    else
        # using create dir to simulate flock.
        if mkdir "${UTILS_LOCK_DIR}" 2>/dev/null; then
            ${cmd} || true
            rmdir "${UTILS_LOCK_DIR}"
        else
            # remove dir if the lock dir was created 30s ago.
            local current_time=$(date +%s)
            local update_time=$(stat -c %Z ${UTILS_LOCK_DIR} 2>/dev/null || echo ${current_time})
            local timeout=30
            if [ $((current_time - update_time)) -gt ${timeout} ]; then
                utils_log_impl I ${BASH_SOURCE##*/}:${LINENO} "rm timeout lock dir ${UTILS_LOCK_DIR}"
                rmdir "${UTILS_LOCK_DIR}" 2>/dev/null
            fi
        fi
    fi
}

function utils_log() {
    utils_log_impl "$@"
    local file_size=$((du -b ${UTILS_LOG_FILE} 2>/dev/null || echo 0) | awk '{print $1}')
    if [ ${file_size} -gt ${UTILS_MAX_LOG_SIZE} ]; then
        utils_trylock_exec "bash ${UTILS_WORK_DIR}/utils.sh ROTATE_LOG" || true
    fi
    chmod 640 ${UTILS_LOG_FILE} 2>/dev/null || true
}

if [ "${1}" == "ROTATE_LOG" ]; then
    utils_rotate_logfile
fi
```

The liveness probe script vllm_probe_yr.py is implemented as follows:

```python

import sys
import subprocess
import requests
import socket
import logging
import json

logging.basicConfig(format='%(asctime)s [%(levelname)s][%(filename)s:%(lineno)d] %(message)s',
                    datefmt='%Y-%m-%d %H:%M:%S', level=logging.INFO, filename='/mnt/cache/health_check_probe.log', filemode='a')

if __name__ == "__main__":
    # check yuanrong
    try:
        ret = subprocess.run(["/bin/bash", "/workspace/scripts/health_check/yr_liveness_check.sh"])
        if ret.returncode != 0:
            logging.error(f"yuanrong check fail !")
            sys.exit(1)
    except Exception as e:
        logging.error(f"yuanrong check failed, Exception: {e}")
        sys.exit(1)

    logging.info(f"yuanrong check success !")

    # only master node has response. For slave node, do not check vllm and ETCD process.
    hostname = socket.gethostname()
    if "head" not in hostname:
        logging.debug(f"node {hostname} is not head, do not need probe")
        sys.exit(0)

    logging.info(f"health check start")

    local_ip = socket.gethostbyname(hostname)

    api_url = f"http://{local_ip}:1026/v1/chat/completions"

    headers = {
        'Content-Type': 'application/json',
    }

    request_data = {
        "model": "glm51",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": False,
        "max_tokens": 2,
        "temperature": 0.6,
        "chat_template_kwargs": {"enable_thinking": False}
    }

    try:
        response = requests.post(
            api_url,
            json=request_data,
            headers=headers,
            stream=False,
            timeout=1200
        )
    except Exception as e:
        logging.error(f"requests.post failed, Exception: {e}")
        sys.exit(1)

    if response.status_code != 200:
        logging.error(f"response error, status_code: {response.status_code}, text: {response.text}")
        sys.exit(1)

    try:
        response_info = json.loads(response.text)
        if len(response_info['choices'][0]['message']['content']) == 0:
            logging.error(f"response content len is 0")
            sys.exit(1)
    except Exception as e:
        logging.error(f"json parse failed, text: {response.text}, Exception: {e}")
        sys.exit(1)

    logging.info(f"health check success, response: {response.text}")
```

### Key Notes

1. The health check script succeeds only when it returns sys.exit(0) normally; returning sys.exit(1) or raising an error means the health check failed. After the check is executed, you can run the echo \$? command to view the exit value of the script just executed. Only 0 is correct, and there should be a success print (this print appears only during manual debugging).

2. How to determine whether the health check has been executed: the vllm background logs show the **200 OK** wording, indicating that a health check request has been received (but not indicating a success judgment).

3. When the health check reports that the "\\r" command is not recognized: first try dos2unix utils.sh. If the container reports that there is no dos2unix command, use the following command: sed -i "s/\\r//" utils.sh, which replaces all \\r characters in the file with blanks.

## Test Guide

### Performance Testing Based on vLLM Bench Serve

#### Quick Manual Test

Use vllm bench serve to quickly stress test the started OpenAI-compatible service. The script example is as follows:

```bash
BENCH_HOST=127.0.0.1
BENCH_PORT=1026
TOKENIZER_PATH=/mnt/cache/GLM-5.1-W8A8
vllm bench serve \
--backend openai-chat \
--endpoint /v1/chat/completions \
--dataset-name prefix_repetition \
--prefix-repetition-prefix-len 31744 \
--prefix-repetition-suffix-len 1024 \
--prefix-repetition-output-len 2048 \
--num-prompts 100 \
--prefix-repetition-num-prefixes 5 \
--ignore-eos \
--model glm-5 \
--tokenizer $TOKENIZER_PATH \
--seed 1000 \
--host $BENCH_HOST \
--port $BENCH_PORT \
--max-concurrency 10
```

The parameters mean the following:

| Configuration Parameter | Purpose |
|------|------|
|--backend|Specifies the backend interface type for testing.
|--endpoint|Specifies the specific API path to which stress test requests are sent.
|--dataset-name|Selects the dataset type used for the stress test.
|--prefix-repetition-prefix-len|In prefix repetition mode, the token length of the common prefix.
|--prefix-repetition-suffix-len|The token length of the non-repeating suffix immediately after the common prefix.
|--prefix-repetition-output-len|Specifies the target token length of the model-generated answer.
|--num-prompts|The total number of stress test requests (prompts) sent.
|--prefix-repetition-num-prefixes|How many different common prefixes are included.
|--ignore-eos|Forces the model to ignore the end symbol.
|--model|Specifies the name of the tested model.
|--tokenizer|The tokenizer path used by the stress test client to calculate tokens.
|--seed|Random number seed.
|--host|Specifies the IP address on which the stress test service itself runs.
|--port|Specifies the port on which the stress test service itself runs.
|--max-concurrency|Maximum number of concurrent requests

#### Automatic Deep Test

Through the built shell automation script, the vllm bench
serve capability is called to perform deep automated stress and performance tests on the model. The automation script can flexibly combine test concurrency, input length, prefix repetition ratio, output length, test dataset size, and more. During the test, the script obtains key metrics such as the number of prefix hit blocks through the vllm
metrics capability, and processes and integrates them into a csv file for output.

The automation test script vLLM_bench_template.sh is implemented as follows:

```bash
#!/usr/bin/env bash
# Script execution command (stress test on 127.0.0.1 by default; to stress test a remote service, you can specify BENCH_HOST=<service IP> before the command):
# nohup bash vLLM_bench_template.sh </dev/null > /mnt/obs/scripts/test/vllm_bench/output/runtime.log 2>&1 &
set -euo pipefail

# ==========================================
# 1. Configure the test environment and model service information
# ==========================================
BENCH_HOST="${BENCH_HOST:-${BENCH_IP:-127.0.0.1}}"
BENCH_PORT="${BENCH_PORT:-1026}"
METRICS_PORT="${METRICS_PORT:-4026}"
TOKENIZER_PATH="${TOKENIZER_PATH:-/mnt/cache/GLM-5.1-W8A8}"

OUTPUT_DIR="/mnt/obs/scripts/test/vllm_bench/output/vLLM_bench_test_$(date +%Y%m%d_%H%M)"
mkdir -p ${OUTPUT_DIR}

METRIC_DIR="${OUTPUT_DIR}/bench_metrics"
CSV_FILE="${OUTPUT_DIR}/bench_prefix_cache_summary.csv"

mkdir -p "${METRIC_DIR}"
METRICS_URL="http://${BENCH_HOST}:${METRICS_PORT}/metrics"

MODEL_NAME="${MODEL_NAME:-glm51}"

# ==========================================
# 2. Configure the test matrix and fixed control parameters
# ==========================================
# Concurrency request list settings
CONCURRENCY_LIST=(8 16 32 48 64)
# Input length list settings
INPUT_LENGTH_LIST=(32768 65536 131072 163840 190000)
# Output length list settings
OUTPUT_LENGTH_LIST=(1024 2048 4096 8192)
# Total test rounds
TOTAL_ROUNDS=$(( ${#CONCURRENCY_LIST[@]} * ${#INPUT_LENGTH_LIST[@]} * ${#OUTPUT_LENGTH_LIST[@]} ))
CURRENT_ROUND=0

# Repeated prefix ratio setting (integer, range 1-99, default 90 means 90%)
PREFIX_RATIO="${PREFIX_RATIO:-90}"
# Dynamically calculate the suffix ratio
SUFFIX_RATIO=$(( 100 - PREFIX_RATIO ))
# Test dataset size per round
NUM_PROMPTS="${NUM_PROMPTS:-200}"
# Number of dataset repeated prefix types
PREFIX_REPETITION_NUM="${PREFIX_REPETITION_NUM:-10}"

echo "=========================================================="
echo " Start vLLM 90% prefix reuse matrix stress test | Total planned test rounds: ${TOTAL_ROUNDS}"
echo " Concurrency dimension: [${CONCURRENCY_LIST[*]}]"
echo " Input length: [${INPUT_LENGTH_LIST[*]}]"
echo " Output length: [${OUTPUT_LENGTH_LIST[*]}]"
echo "=========================================================="

# ==========================================
# 3. Execute the tests in nested loops
# ==========================================
for CONC in "${CONCURRENCY_LIST[@]}"; do
    for TOTAL_LEN in "${INPUT_LENGTH_LIST[@]}"; do
        for OUT_LEN in "${OUTPUT_LENGTH_LIST[@]}"; do
            CURRENT_ROUND=$((CURRENT_ROUND + 1))

            # Dynamically calculate the prefix length and suffix length based on PREFIX_RATIO
            PREFIX_LEN=$(( TOTAL_LEN * PREFIX_RATIO / 100 ))
            SUFFIX_LEN=$(( TOTAL_LEN - PREFIX_LEN ))

            # Generate a unique SEED isolation identifier for each round
            SEED=$(date +%s)_${CONC}_${TOTAL_LEN}_${OUT_LEN}

            BEFORE_FILE="${METRIC_DIR}/metrics_before_round_${CURRENT_ROUND}.txt"
            AFTER_FILE="${METRIC_DIR}/metrics_after_round_${CURRENT_ROUND}.txt"

            echo ""
            echo ">> [Round ${CURRENT_ROUND}/${TOTAL_ROUNDS}] concurrency=${CONC} | input length=${TOTAL_LEN} | output length=${OUT_LEN}"
            echo "   -> [${PREFIX_RATIO}%] common prefix: ${PREFIX_LEN} | [${SUFFIX_RATIO}%] dynamic suffix: ${SUFFIX_LEN}"
            echo ""

            # Collect metrics before the stress test
            if ! curl -s --max-time 5 "${METRICS_URL}" > "${BEFORE_FILE}"; then
                echo "❌ Error: cannot connect to vLLM monitoring, skipping this round..."
                continue
            fi

            TIMESTAMP=$(date +%H%M%S)

            # Execute the stress test for the current dimension
            vllm bench serve \
              --backend openai-chat \
              --endpoint /v1/chat/completions \
              --dataset-name prefix_repetition \
              --prefix-repetition-prefix-len "${PREFIX_LEN}" \
              --prefix-repetition-suffix-len "${SUFFIX_LEN}" \
              --prefix-repetition-output-len "${OUT_LEN}" \
              --num-prompts "${NUM_PROMPTS}" \
              --prefix-repetition-num-prefixes "${PREFIX_REPETITION_NUM}" \
              --ignore-eos \
              --model "${MODEL_NAME}" \
              --tokenizer "${TOKENIZER_PATH}" \
              --seed "$(date +%s)" \
              --host "${BENCH_HOST}" \
              --port "${BENCH_PORT}" \
              --max-concurrency "${CONC}" \
              > ${OUTPUT_DIR}/bench_${TIMESTAMP}_${SEED}.log 2>&1

            echo "⏳ Wait 5 seconds to ensure the Prometheus asynchronous counters are persisted..."
            sleep 5

            # Collect metrics after the stress test
            curl -s --max-time 5 "${METRICS_URL}" > "${AFTER_FILE}"

# ==========================================
# 4. Parse metrics and append them to the unified CSV report
# ==========================================
python3 - <<EOF
import re
import csv
from pathlib import Path

before_file = Path("${BEFORE_FILE}")
after_file = Path("${AFTER_FILE}")
csv_file = Path("${CSV_FILE}")

def collect_metric(path):
    values = {
        "local_queries": 0.0, "local_hits": 0.0,
        "ext_queries": 0.0, "ext_hits": 0.0
    }
    if not path.exists(): return values

    text = path.read_text()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"): continue

        # Filter out the special _created timestamp metrics; look at the data itself only
        if "_created" in line:
            continue

        # Extract the float/integer at the end of the line
        match_val = re.search(r'([0-9.]+(?:[eE][+-]?[0-9]+)?)\s*$', line)
        if not match_val: continue
        val = float(match_val.group(1))

        # Compatible with colons and underscores, precisely match the core vLLM _total metrics
        if re.search(r'vllm[:_]prefix_cache_queries(_total)?', line):
            values["local_queries"] += val
        elif re.search(r'vllm[:_]prefix_cache_hits(_total)?', line):
            values["local_hits"] += val
        elif re.search(r'vllm[:_]external_prefix_cache_queries(_total)?', line):
            values["ext_queries"] += val
        elif re.search(r'vllm[:_]external_prefix_cache_hits(_total)?', line):
            values["ext_hits"] += val

    return values

before = collect_metric(before_file)
after = collect_metric(after_file)

# Calculate the pure increments (Delta) during the stress test
prefix_queries = max(0.0, after["local_queries"] - before["local_queries"])
prefix_hits = max(0.0, after["local_hits"] - before["local_hits"])
external_queries = max(0.0, after["ext_queries"] - before["ext_queries"])
external_hits = max(0.0, after["ext_hits"] - before["ext_hits"])

prefix_hit_rate = round(prefix_hits / prefix_queries, 4) if prefix_queries > 0 else "N/A"
external_hit_rate = round(external_hits / external_queries, 4) if external_queries > 0 else "N/A"

row = {
    "test_round": "${CURRENT_ROUND}",
    "concurrency": "${CONC}",
    "max_model_length": "${TOTAL_LEN}",
    "prefix_len": "${PREFIX_LEN}",
    "suffix_len": "${SUFFIX_LEN}",
    "output_len": "${OUT_LEN}",
    "prefix_queries_delta": int(prefix_queries),
    "prefix_hits_delta": int(prefix_hits),
    "prefix_hit_rate": prefix_hit_rate,
    "external_prefix_queries_delta": int(external_queries),
    "external_prefix_hits_delta": int(external_hits),
    "external_prefix_hit_rate": external_hit_rate
}

write_header = not csv_file.exists()
with csv_file.open("a", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=row.keys())
    if write_header: writer.writeheader()
    writer.writerow(row)

print(f"📊 [Round ${CURRENT_ROUND}] local hit rate: {row['prefix_hit_rate']} | external hit rate: {row['external_prefix_hit_rate']}")
print(f"   (DEBUG absolute values -> local Q/H: {int(after['local_queries'])}/{int(after['local_hits'])} | external Q/H: {int(after['ext_queries'])}/{int(after['ext_hits'])})")
EOF

            # Defensive sleep strategy for long texts
            if [ $CURRENT_ROUND -lt $TOTAL_ROUNDS ]; then
                echo "💤 Memory protection: deep sleep for 10 seconds to avoid OOM caused by residual memory of ultra-long texts..."
                sleep 10
            fi

        done
    done
done

echo ""
echo "=========================================================="
echo "  ✅ ${PREFIX_RATIO}% prefix reuse ratio matrix tests all completed!"
echo "  📁 The results summary report has been saved to: ${CSV_FILE}"
echo "=========================================================="
```

### Precision Testing Based on AIS_Bench

This guide uses AIS_Bench to perform precision testing on the model service, mainly using test datasets such as gpqa and aime. Build it based on the usage guide of AIS_Bench in the open source repositories on GitHub or Gitee. For the tool usage guide, see: https://github.com/AISBench/benchmark/blob/master/README.md

## FAQ - Key Issues

1. During the stress test, the MA readiness/liveness probe check fails:

   After the service recovers, export the health check logs, confirm whether the probe check has reached the maximum number of failures, and adjust the maximum number of failures and the timeout. Failure of either the readiness probe or the liveness probe triggers the MA rescheduling recovery mechanism.

2. After MindIE Motor scheduling replaces the vllm proxy, TTFT is greatly degraded:

   Check whether the P instance configuration parameter max_completions_tokens is 1. In PD-disaggregated scenarios, a value greater than 1 causes unexpected performance degradation.

3. ETCD connection failure is reported during startup or running:

   Enter the following command in the container to check whether the ETCD status is normal: etcdctl \--endpoints
   \"\${ETCD_IP}:2379\" endpoint health

4. The YuanRong KV cache hit rate is unexpectedly 0:

   Enter the container and verify that PYTHONHASHSEED is consistent with the startup setting parameter: echo \$PYTHONHASHSEED

5. The same health check implementation works properly on the GLM model service, but after switching to deepseek or another model service, MA reports a health check failure:

   When judging service health by accessing the /v1/chat/completions interface of vllm through Post to obtain a normal return value, note the matching of the request body and return format with the specific model. For example, the thinking mode of DeepSeek is in the "content" field in the "\<think\>xxxx\<\\think\>" format, while the thinking process of models such as GLM5 is in the reasoning_content field. You are advised to add the \"chat_template_kwargs\":{\"enable_thinking\": False} field to the health probe request body of GLM series models to disable the thinking mode, ensuring that the returned content is in the "content" field.

6. After creating a new version of the MA model service and copying the health check command from another page, the service reports an error at startup:

   Note that there must be no extra spaces before the health check command (for example, the python
   xxx command must have no space before python). Copying always causes this problem, so be sure to avoid it.
