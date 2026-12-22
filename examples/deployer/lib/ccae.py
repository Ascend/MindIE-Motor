# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""CCAE Reporter deployment predicate shared by the Docker and K8s deployers.

Kept in its own module so the Docker entrypoint can evaluate it without
importing ``lib.utils`` / PyYAML.
"""

from __future__ import annotations

import lib.constant as C


def ccae_reporter_enabled(user_config) -> bool:
    """CCAE Reporter is deployed only when ``north_config.name`` selects it.

    Kept byte-for-byte consistent with the Reporter runtime predicate: the
    deployer must not create a container the Reporter would refuse to start in.
    """
    north_config = user_config.get(C.NORTH_CONFIG) if isinstance(user_config, dict) else None
    if not isinstance(north_config, dict):
        return False
    name = north_config.get(C.NAME)
    return isinstance(name, str) and name == C.CCAE_REPORTER_NORTH_NAME
