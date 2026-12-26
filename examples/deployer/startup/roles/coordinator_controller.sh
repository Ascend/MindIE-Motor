#!/bin/bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

if [ "$ROLE" != "coordinator_controller" ]; then
    echo "Error: This script is for coordinator_controller role only. Current ROLE=$ROLE"
    exit 1
fi

# Both components start in one container; disable ASCII logo to avoid log spam.
export MOTOR_DISABLE_LOG_LOGO=1

# Deploy replaces these with the real exports when this container starts them.
function set_kv_store_env() {
    :
}
function set_kv_conductor_env() {
    :
}

set_cann_env

for warn_file in \
    "${CONFIGMAP_PATH}/nodeport_conflict_coordinator.txt" \
    "${CONFIGMAP_PATH}/nodeport_conflict_controller.txt"
do
    if [ -f "$warn_file" ] && [ -s "$warn_file" ]; then
        echo "========== [NodePort] CONFLICT WARNING =========="
        cat "$warn_file"
        echo "================================================="
    fi
done

if [ "${MOTOR_MANAGEMENT_IN_PROCESS:-0}" != "1" ] && [ -z "${MOTOR_DOCKER_MANAGER:-}" ]; then
    set_coordinator_env

    (
        export ROLE=coordinator
        setup_log_paths --role "$ROLE" || exit 1
        exec python3 -m motor.coordinator.main
    ) &
    motor_track_child "$!" Coordinator

    set_controller_env

    (
        export ROLE=controller
        setup_log_paths --role "$ROLE" || exit 1
        exec python3 -m motor.controller.main --config "$USER_CONFIG_PATH"
    ) &
    motor_track_child "$!" Controller

    motor_supervise_children
    exit $?
fi

# PD separation and PD hybrid: each management process has its own session. One exit
# does not stop the others, and each can be started or stopped on its own.
manager="${MOTOR_DOCKER_MANAGER:-$MOTOR_DEPLOYER_DIR/management.py}"
if [ ! -f "$manager" ]; then
    echo "Error: management CLI missing: $manager" >&2
    exit 1
fi
components=(coordinator controller)

# Capture each role's exported environment after the existing setup hooks run.
register_component() {
    local name=$1
    shift
    export ROLE="${name//-/_}"
    python3 "$manager" _register "$name" "$@"
}

(
    set_coordinator_env
    export ROLE=coordinator
    setup_log_paths --role coordinator || exit 1
    register_component coordinator python3 -m motor.coordinator.main
) || exit 1
(
    set_controller_env
    export ROLE=controller
    setup_log_paths --role controller || exit 1
    register_component controller python3 -m motor.controller.main --config "$USER_CONFIG_PATH"
) || exit 1

if [ "${MOTOR_MANAGEMENT_IN_PROCESS:-0}" != "1" ]; then
    exec python3 "$manager" _deploy "${components[@]}"
fi

if [ "${KV_STORE_EXTERNAL:-0}" != "1" ] && [ -n "${POD_IP:-}" ]; then
    export KVS_MASTER_SERVICE="$POD_IP"
fi
case "${KV_STORE_BACKEND:-}" in
    mooncake)
        if [ "${KV_STORE_EXTERNAL:-0}" != "1" ]; then
            (
                gen_kv_store_config
                set_kv_store_env
                register_component kv-store mooncake_master --port "$KV_CACHE_STORE_PORT" \
                    --eviction_high_watermark_ratio "$KV_STORE_EVICTION_HIGH_WATERMARK_RATIO" \
                    --eviction_ratio "$KV_STORE_EVICTION_RATIO" --default_kv_lease_ttl "$DEFAULT_KV_LEASE_TTL" \
                    --metrics_port "${MOONCAKE_METRICS_PORT:-50090}"
            ) || exit 1
            components+=(kv-store)
        fi
        ;;
    memcache)
        (
            sync_mmc_local_config || exit 1
            set_kv_store_env
            register_component kv-store python3 "$CONFIGMAP_PATH/kv_store_backends.memcache.memcache_meta_service.py"
        ) || exit 1
        components+=(kv-store)
        ;;
esac

if [ -n "${KV_CONDUCTOR_PORT:-}" ]; then
    (
        set_kv_conductor_env
        build_kv_conductor_args || exit 2
        register_component kv-conductor python3 -m motor.kv_conductor "${kv_conductor_args[@]}"
    ) || exit 1
    components+=(kv-conductor)
fi

if [ -n "${RENDER_PORT:-}" ]; then
    (
        export PYTHONPATH="${MOTOR_DEPLOYER_DIR}${PYTHONPATH:+:$PYTHONPATH}"
        register_component render python3 -c 'from lib.generator.render import exec_render_in_place
import json, os
exec_render_in_place(json.load(open(os.environ["USER_CONFIG_PATH"], encoding="utf-8")))'
    ) || exit 1
    components+=(render)
fi

python3 "$manager" _deploy "${components[@]}"
