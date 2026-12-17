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

if [ "$ROLE" != "ccae_reporter" ]; then
    echo "Error: This script is for ccae_reporter role only. Current ROLE=$ROLE"
    exit 1
fi

# CCAE Reporter always serves both Controller and Coordinator in one process;
# there is no identity switch.

# Reporter no longer shares a container with Controller / Coordinator, so their
# log files may not be readable here. Log transfer to Kafka is disabled until
# requirement 2 provides a remote log source.
export CCAE_REPORTER_LOG_UPLOAD="${CCAE_REPORTER_LOG_UPLOAD:-0}"

# Addresses are injected by the deployer as environment variables. Do not
# fill in defaults here: motor_backend.py treats an exported value as an
# explicit override and then skips user_config.json. Leaving unset variables
# unset lets the backend fall back to POD_IP + user_config.json (the documented
# manual-start behaviour).

setup_log_paths --role ccae_reporter || exit 1

# Exactly one process: exec replaces this shell so reporter owns the container
# lifetime and Ctrl+C / container stop signals reach it directly.
exec python3 -m ccae_reporter.run
