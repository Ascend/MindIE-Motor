# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from motor.common.http.http_client import SafeHTTPSClient
from motor.node_manager.core.services.native_engine.health_check.base import EngineHealthCheck
from motor.node_manager.core.services.native_engine.models import ProbeSpec


class SGLangHealthCheck(EngineHealthCheck):
    """One generative /health request covers both heartbeat and generation."""

    def heartbeat_path(self, probe: ProbeSpec) -> str:
        return "/health"

    def check_heartbeat(self, client: SafeHTTPSClient, probe: ProbeSpec) -> bool:
        client.do_get(self.heartbeat_path(probe))
        return True

    def check_generation(self, endpoint_id: int, host: str, port: int, instance_id: int) -> bool:
        # Reaching READY already required a successful generative /health request.
        return True
