# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Cache TTL bounds and scalar parsing shared by AgentHint parsing and wire normalization."""

import math

CACHE_TTL_DEFAULT = 300
CACHE_TTL_MIN = 60
CACHE_TTL_MAX = 3600


def parse_strict_int(value: object) -> int | None:
    """Accept only JSON integers or finite integral floats.

    Booleans, numeric strings and fractional floats are rejected so middleware
    and scheduler parsing cannot disagree on the same wire value.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None
