# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Single asynchronous engine probe, independent of monitoring policy."""

from abc import ABC, abstractmethod
from enum import StrEnum
from typing import NamedTuple

import httpx


class ProbeStatus(StrEnum):
    OK = "ok"
    UNSUPPORTED = "unsupported"
    DEAD = "dead"
    SLEEPING = "sleeping"
    SCALING = "scaling"
    TIMEOUT = "timeout"
    UPSTREAM_TIMEOUT = "upstream_timeout"
    ERROR = "error"


class GenerationResult(NamedTuple):
    status: ProbeStatus
    detail: str = ""


class GenerationProbe(ABC):
    """Use the client's base URL or an explicit origin for a shared client."""

    @abstractmethod
    async def probe(self, client: httpx.AsyncClient, origin: str = "") -> GenerationResult:
        """Probe a single engine endpoint once."""
