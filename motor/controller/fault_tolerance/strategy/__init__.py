# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""
Fault tolerance strategy module - contains fault recovery strategies.
"""

__all__ = [
    "StrategyBase",
    "generate_strategy_map",
    "ScaleP2DStrategy",
    "EngineRelaunchStrategy",
    "EngineFastRecoveryStrategy",
    "GenericFastRecoveryStrategy",
    "HbmUceRecoveryStrategy",
    "DpScaleDownStrategy",
    "DpScaleUpStrategy",
    "InstanceReconfigurationStrategy",
    "NmSuicideStrategy",
    "TokenReinferenceStrategy",
]

from .base import StrategyBase
from .strategy import generate_strategy_map
from .scale_p2d import ScaleP2DStrategy
from .engine_ft.engine_relaunch import EngineRelaunchStrategy
from .engine_ft.dp_scaling import DpScaleDownStrategy, DpScaleUpStrategy
from .reconfiguration import InstanceReconfigurationStrategy
from .engine_ft.fast_recovery import (
    EngineFastRecoveryStrategy,
    GenericFastRecoveryStrategy,
    HbmUceRecoveryStrategy,
    TokenReinferenceStrategy,
)
from .nm_suicide import NmSuicideStrategy
