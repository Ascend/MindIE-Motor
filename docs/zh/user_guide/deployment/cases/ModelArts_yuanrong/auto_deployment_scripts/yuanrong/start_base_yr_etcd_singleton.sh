#!/bin/bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

# 获取集群节点信息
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

# 新增 元戎 & vllm-ascend补丁
git config --global user.email "deploy@example.com"
git config --global user.name "deploy"
cd /vllm-workspace/vllm-ascend && git am $SCRIPT_PATH/yuanrong/install_packages/0001-Implement-yuanrong-backend.patch
cd /vllm-workspace/vllm && git am $SCRIPT_PATH/yuanrong/install_packages/0001-Bugfix-Fix-negative-local_cache_hit-in-P-D-disaggreg.patch
cd /vllm-workspace/vllm && git am $SCRIPT_PATH/yuanrong/install_packages/0001-fix-kv-pool-update-yuanrong-backend-handling.patch

# ETCD安装部署
cp $SCRIPT_PATH/yuanrong/install_packages/etcd-v3.5.10-linux-arm64/etcd /usr/local/bin/
cp $SCRIPT_PATH/yuanrong/install_packages/etcd-v3.5.10-linux-arm64/etcdctl /usr/local/bin/

ETCD_PORT=12379
ETCD_K8S_SERVICE="${master_ip}:${ETCD_PORT}"

# 仅主节点启动 ETCD，所有节点连接同一地址
if [ "${master_ip}" == "${host_IP}" ]; then
    bash "$SCRIPT_PATH/yuanrong/start_etcd.sh" "${ETCD_PORT}"
fi

# 等待ETCD启动成功
MAX_WAIT_S="${MAX_WAIT_S:-600}"
CHECK_INTERVAL_S="${CHECK_INTERVAL_S:-10}"

# /proc/uptime 以百分之一秒为精度，不受系统时间回拨影响。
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

    # 探测和休眠共用同一截止时间，timeout 和 sleep 的参数单位为秒。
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

# 启动元戎worker
pip install $SCRIPT_PATH/yuanrong/install_packages/openyuanrong_datasystem-0.8.1-cp311-cp311-manylinux_2_35_aarch64.whl
cd $SCRIPT_PATH/yuanrong
bash start_yr_worker.sh "${ETCD_K8S_SERVICE}"
