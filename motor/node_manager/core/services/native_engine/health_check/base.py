# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Engine contract for heartbeat and generation health checks."""

from abc import ABC, abstractmethod

from motor.common.http.http_client import SafeHTTPSClient
from motor.node_manager.core.services.native_engine.models import LaunchContext, LaunchSpec, ProbeSpec


class EngineHealthCheck(ABC):
    """Heartbeat and generation checks for one supervisor."""

    @abstractmethod
    def heartbeat_path(self, probe: ProbeSpec) -> str:
        """Return the REST API path for heartbeat checks."""

    @abstractmethod
    def check_heartbeat(self, client: SafeHTTPSClient, probe: ProbeSpec) -> bool:
        """Return True when ready, False while pending, or raise on failure."""

    @abstractmethod
    def check_generation(self, endpoint_id: int, host: str, port: int, instance_id: int) -> bool:
        """Return False if generation has failed for this ready endpoint."""

    def configure(self, launches: list[tuple[LaunchContext, LaunchSpec]]) -> None:
        """Configure any independent checks after a successful launch."""

    def rebind_endpoints(self, mapping: dict[int, int], targets: dict[int, tuple[str, int]], instance_id: int) -> None:
        """Move probes from old to new ranks using addresses keyed by new rank."""

    def pause_generation_checks(self, lease_sec: float) -> None:
        """Pause independent probes during scale-down. Zero releases the lease."""

    def promote(self, dp_master_rank: int) -> None:
        """Move independent checks to the committed DP master."""

    def on_endpoint_removed(self, endpoint_id: int) -> None:
        """Handle process exit or committed DP retirement without waiting for threads."""

    def stop(self, endpoint_id: int | None = None) -> None:
        """Release resources for one endpoint or all endpoints when omitted."""
