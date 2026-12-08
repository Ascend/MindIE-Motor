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

if [ "$ROLE" != "coordinator" ]; then
    echo "Error: This script is for coordinator role only. Current ROLE=$ROLE"
    exit 1
fi

set_coordinator_env

NODEPORT_WARN_FILE="${CONFIGMAP_PATH}/nodeport_conflict_coordinator.txt"
if [ -f "$NODEPORT_WARN_FILE" ] && [ -s "$NODEPORT_WARN_FILE" ]; then
    echo "========== [NodePort] CONFLICT WARNING =========="
    cat "$NODEPORT_WARN_FILE"
    echo "================================================="
fi

 set_cann_env

# not necessary if no ccae
python3 -m ccae_reporter.run Coordinator &
motor_track_helper $!

# Start the reporter before setting Motor's derived log path so it does not inherit it.
setup_log_paths --role coordinator || exit 1
if [ -n "${MOTOR_DOCKER_INFER_PORT:-}" ]; then
    python3 -m motor.coordinator.main &
    coordinator_pid=$!
    motor_track_child "$coordinator_pid"
    motor_supervise_children "$coordinator_pid"
else
    python3 -m motor.coordinator.main
fi
