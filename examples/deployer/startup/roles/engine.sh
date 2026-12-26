#!/bin/bash
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

if [ "$ROLE" != "encode" ] && [ "$ROLE" != "prefill" ] && [ "$ROLE" != "decode" ] && [ "$ROLE" != "union" ]; then
    echo "Error: This script is for encode/prefill/decode/union role only. Current ROLE=$ROLE"
    exit 1
fi

# RBG uses a Downward API RI ordinal; fail before starting an incorrectly grouped member.
if [ "${MOTOR_DEPLOY_MODE:-}" = "rbg" ]; then
    case "${INSTANCE_INDEX:-}" in
        ''|*[!0-9]*) echo "Error: RBG requires a numeric INSTANCE_INDEX" >&2; exit 1 ;;
    esac
    if [ "${INFER_SERVICE_INDEX:-}" != "0" ] || [ "${INSTANCE_ROLE:-}" != "$ROLE" ] || [ -z "${JOB_NAME:-}" ]; then
        echo "Error: invalid RBG Motor instance identity" >&2
        exit 1
    fi
fi

# set up kv store backend
case "${KV_STORE_BACKEND:-}" in
    mooncake) gen_kv_store_config ;;
    memcache) sync_mmc_local_config || exit 1 ;;
esac

set_cann_env

if is_a5_hardware; then
    set_a5_engine_env || exit 1
fi

apply_patches || exit 1

# for SGLang
set_mf_store_env

# CRD scenario: refresh JOB_NAME with INFER_SERVICE_INDEX and INSTANCE_INDEX injected by CRD
# Final format: {namespace}-{InferServiceSet_name}-{INFER_SERVICE_INDEX}-p/d/u{INSTANCE_INDEX}
if [ -n "$INFER_SERVICE_INDEX" ] && [ -n "$INSTANCE_INDEX" ]; then
    if [ "$ROLE" = "encode" ]; then
        export JOB_NAME="${JOB_NAME}-${INFER_SERVICE_INDEX}-e${INSTANCE_INDEX}"
    elif [ "$ROLE" = "prefill" ]; then
        export JOB_NAME="${JOB_NAME}-${INFER_SERVICE_INDEX}-p${INSTANCE_INDEX}"
    elif [ "$ROLE" = "decode" ]; then
        export JOB_NAME="${JOB_NAME}-${INFER_SERVICE_INDEX}-d${INSTANCE_INDEX}"
    elif [ "$ROLE" = "union" ]; then
        export JOB_NAME="${JOB_NAME}-${INFER_SERVICE_INDEX}-u${INSTANCE_INDEX}"
    fi
    echo "CRD mode: JOB_NAME refreshed to $JOB_NAME"
fi

if [ "$ROLE" = "encode" ]; then
    set_encode_env
elif [ "$ROLE" = "decode" ]; then
    set_decode_env
elif [ "$ROLE" = "prefill" ]; then
    set_prefill_env
elif [ "$ROLE" = "union" ]; then
    set_union_env
fi

setup_prometheus_multiproc_dir || exit 1

# Resolve after role overrides so derived paths follow the effective root directory.
setup_log_paths --role "$ROLE" || exit 1
apply_instance_port_env || exit 1

set_container_snapshot_engine_env || exit 1

# Only when inter-node HCCS is disabled: assign per-node logic SuperPod ID
# so cross-node traffic (esp. multi-node decode) is forced onto RoCE.
# When HCCS remains available, skip so pods can stay in one SuperPod.
if [ "${HCCL_INTER_HCCS_DISABLE:-}" = "TRUE" ] || \
   [ "${HCCL_INTER_HCCS_DISABLE:-}" = "true" ] || \
   [ "${HCCL_INTER_HCCS_DISABLE:-}" = "1" ]; then
    set_logic_superpod_id_per_node
else
    echo "Skip set_logic_superpod_id_per_node (HCCL_INTER_HCCS_DISABLE=${HCCL_INTER_HCCS_DISABLE:-unset}; keep HCCS SuperPod)"
fi

if [ -n "${MOTOR_DOCKER_MANAGER:-}" ]; then
    exec python3 "$MOTOR_DOCKER_MANAGER" _launch "$JOB_NAME" python3 -m motor.node_manager.main
fi

echo "pull up $ROLE instance"
python3 -m motor.node_manager.main
