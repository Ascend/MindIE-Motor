# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import time
import threading
import copy
from collections.abc import Callable
from enum import Enum
from types import MappingProxyType
from pydantic import BaseModel, Field, model_serializer
from motor.common.logger import get_logger
from motor.common.resources.endpoint import Endpoint, EndpointStatus, Workload
from motor.common.alarm.server_exception_event import ServerExceptionEvent, ServerExceptionReason

from motor.common.logger.rate_limited_logger import RateLimitedLogger

logger = get_logger(__name__)
_rl = RateLimitedLogger(logger)

CLEAR_INSTANCE_TIMEOUT = 300
# Default heartbeat timeout for ACTIVE instances (seconds).
# Can be overridden by passing ``active_timeout`` to ``is_all_endpoints_alive()``.
DEFAULT_ACTIVE_HEARTBEAT_TIMEOUT = 10


class InsStatus(str, Enum):
    """Lifecycle states used by the controller for inference instances.

    Attributes:
        INITIAL: The instance is initializing and is not yet ready.
        INACTIVE: The instance is not ready to serve requests.
        ACTIVE: The instance is ready to serve requests.
        PAUSED: The instance is temporarily paused.
        DELETED: The instance is marked for removal from the controller.
    """

    INITIAL = "initial"
    INACTIVE = "inactive"
    ACTIVE = "active"
    PAUSED = "paused"
    DELETED = "deleted"

    def __repr__(self) -> str:
        return str.__repr__(self.value)  # Use value representation for serialization


class PDRole(str, Enum):
    """Inference roles assigned to an instance.

    Attributes:
        ROLE_E: Encode role.
        ROLE_P: Prefill role.
        ROLE_D: Decode role.
        ROLE_U: Union role combining prefill and decode. The historical
            ``"both"`` value is also accepted and resolves to this member.
    """

    ROLE_E = "encode"
    ROLE_P = "prefill"
    ROLE_D = "decode"
    ROLE_U = "union"

    def __repr__(self) -> str:
        return str.__repr__(self.value)

    @classmethod
    def _missing_(cls, value):
        # Accept historical hybrid literal.
        if isinstance(value, str) and value == "both":
            return cls.ROLE_U
        return super()._missing_(value)


# Instance condition event
class InsConditionEvent(str, Enum):
    """Condition events consumed by the controller's instance state machine.

    Attributes:
        INSTANCE_INIT: Instance initialization is in progress.
        INSTANCE_HEARTBEAT_TIMEOUT: An endpoint heartbeat has timed out.
        INSTANCE_NORMAL: The instance is healthy and ready.
        INSTANCE_ABNORMAL: The instance has abnormal endpoints.
        INSTANCE_PAUSED: The instance has entered a paused condition.
        INSTANCE_RESUMED: The instance has recovered from a paused condition.
    """

    INSTANCE_INIT = "instance_init"
    INSTANCE_HEARTBEAT_TIMEOUT = "instance_heartbeat_timeout"
    INSTANCE_NORMAL = "instance_normal"
    INSTANCE_ABNORMAL = "instance_abnormal"
    INSTANCE_PAUSED = "instance_paused"
    INSTANCE_RESUMED = "instance_resumed"

    def __repr__(self) -> str:
        return str.__repr__(self.value)


class PodIdentity(BaseModel):
    """Serialize the migration identity only when a provider reports one."""

    pod_uid: str | None = Field(default=None, description="Kubernetes Pod UID")

    @model_serializer(mode="wrap")
    def _serialize_identity(self, handler):
        data = handler(self)
        if self.pod_uid is None:
            data.pop("pod_uid", None)
        return data


class AgentCapability(str, Enum):
    """Callbacks the Controller may invoke on a node agent.

    Attributes:
        STATUS: ``GET /node-manager/status`` reachability/readiness probe.
        STOP: ``POST /node-manager/stop`` engine stop + agent exit.
        ENGINE_RESTART: ``POST /node-manager/engine-restart`` in-place relaunch.
        ENGINE_FT: ``/node-manager/fault-tolerance/*`` engine FT instructions.
    """

    STATUS = "status"
    STOP = "stop"
    ENGINE_RESTART = "engine_restart"
    ENGINE_FT = "engine_ft"

    def __repr__(self) -> str:
        return str.__repr__(self.value)


NODE_MANAGER_CAPABILITIES = frozenset(
    {
        AgentCapability.STATUS,
        AgentCapability.STOP,
        AgentCapability.ENGINE_RESTART,
        AgentCapability.ENGINE_FT,
    }
)
EXTERNAL_AGENT_CAPABILITIES = frozenset({AgentCapability.STATUS})


class NodeManagerInfo(PodIdentity):
    """Node manager registration data stored on an instance.

    Attributes:
        pod_ip: IP address of the node manager pod.
        port: Node manager service port, represented as a string.
        device_num: Number of devices on the node; defaults to zero.
        pod_uid: Kubernetes Pod UID reported at registration, when available.
        agent_type: ``node_manager`` or ``external`` (third-party agent).
        capabilities: Controller callbacks this agent supports.
    """

    pod_ip: str = Field(..., description="Node manager pod ip")
    port: str = Field(..., description="Node manager port")
    device_num: int = Field(default=0, description="Number of devices in this node")
    agent_type: str = Field(default="node_manager", description="node_manager or external")
    capabilities: list[AgentCapability] = Field(
        default_factory=lambda: sorted(NODE_MANAGER_CAPABILITIES, key=lambda item: item.value),
        description="Controller callbacks supported by this agent",
    )

    def supports(self, capability: str | AgentCapability) -> bool:
        """Return whether this agent declared the given callback capability."""
        try:
            normalized = AgentCapability(capability)
        except ValueError:
            return False
        return normalized in self.capabilities


class FtCapabilitySnapshot(BaseModel):
    """Deployment-level engine FT capabilities reported by NodeManager."""

    enabled: bool = Field(default=False, description="Whether engine FT is enabled")
    scale_down_supported: bool = Field(default=False, description="Whether the engine exposes scale_down execution")
    external_lb: bool = Field(default=False, description="Whether vLLM uses external LB mode")


class ParallelConfig(BaseModel):
    """Parallelism sizes and distributed-process group settings.

    Zero or omitted world sizes are derived from the parallelism sizes.
    Passing ``enable_ep=True`` to the constructor sets ``ep_size`` to the
    resulting ``world_size``; otherwise it uses ``ep_size`` or defaults to one.

    Attributes:
        dp_size: Data parallel size; defaults to one.
        pcp_size: Prefill context parallel size; defaults to one.
        tp_size: Tensor parallel size; defaults to one.
        ep_size: Expert parallel size; does not enter the world-size products.
        pp_size: Pipeline parallel size; defaults to one.
        world_size: Process count, derived as
            ``dp_size * pcp_size * tp_size * pp_size`` when zero or omitted.
        local_world_size: Local process count, derived as
            ``pcp_size * tp_size * pp_size`` when zero or omitted.
        dp_master_port: Data parallel store port in the range 1 to 65535;
            defaults to 29500.
    """

    dp_size: int = Field(default=1, description="Data parallel size")
    pcp_size: int = Field(default=1, description="Prefill context parallel size")
    tp_size: int = Field(default=1, description="Tensor parallel size")
    ep_size: int = Field(default=1, description="Expert parallel size")
    pp_size: int = Field(default=1, description="Pipeline parallel size")
    world_size: int = Field(default=0, description="World size: dp * pcp_size * tp * pp")
    local_world_size: int = Field(default=0, description="Local world size: pcp * tp * pp (no dp)")
    dp_master_port: int = Field(default=29500, ge=1, le=65535, description="DP store port")

    def __init__(
        self,
        dp_size: int = None,
        pcp_size: int = None,
        tp_size: int = None,
        ep_size: int = None,
        pp_size: int = None,
        world_size: int = None,
        local_world_size: int = None,
        dp_master_port: int = 29500,
        **kwargs,
    ) -> None:
        dp_val = dp_size if dp_size is not None else 1
        pcp_val = pcp_size if pcp_size is not None else 1
        tp_val = tp_size if tp_size is not None else 1
        pp_val = pp_size if pp_size is not None else 1
        world_size_val = world_size if world_size is not None else 0
        local_world_size_val = local_world_size if local_world_size is not None else 0

        if world_size_val == 0:
            world_size_val = dp_val * pcp_val * tp_val * pp_val
        if local_world_size_val == 0:
            local_world_size_val = pcp_val * tp_val * pp_val

        enable_ep = kwargs.get("enable_ep", False)
        if enable_ep:
            ep_val = world_size_val
        else:
            ep_val = ep_size if ep_size is not None else 1

        super().__init__(
            dp_size=dp_val,
            pcp_size=pcp_val,
            tp_size=tp_val,
            ep_size=ep_val,
            pp_size=pp_val,
            world_size=world_size_val,
            local_world_size=local_world_size_val,
            dp_master_port=dp_master_port,
        )
        logger.debug(
            "ParallelConfig initialized with dp:%d, pcp:%d, tp:%d, ep:%d, pp:%d, "
            "world_size:%d, local_world_size:%d, enable_ep:%s",
            dp_val,
            pcp_val,
            tp_val,
            ep_val,
            pp_val,
            world_size_val,
            local_world_size_val,
            enable_ep,
        )


class Instance(BaseModel):
    """
    instance is a group of endpoints, it can be prefill or decode
    """

    job_name: str = Field(..., description="Instance job name")
    model_name: str = Field(..., description="Instance model name")
    engine_type: str | None = Field(default=None, description="Inference engine family, e.g. vllm or sglang")
    dispatch_capabilities: list[str] = Field(
        default_factory=list,
        description="Supported Motor dispatch plans for this instance",
    )
    ft_capability: FtCapabilitySnapshot = Field(default_factory=FtCapabilitySnapshot)
    id: int = Field(..., description="Instance ID")
    role: str = Field(..., description="Instance role")
    nnodes: int = Field(default=1, ge=1, description="Cross-node PCP node count")
    status: InsStatus = Field(default=InsStatus.INITIAL, description="Instance status")
    recovery_paused: bool = Field(
        default=False, description="Block new work during recovery; cancel_inflight controls existing requests"
    )
    cancel_inflight: bool = Field(default=True, description="Cancel existing requests when recovery is paused")
    parallel_config: ParallelConfig | None = Field(None, description="Parallel configuration")
    enable_multi_endpoints: bool = Field(default=True, description="Whether to enable multi-endpoints mode")
    node_managers: list[NodeManagerInfo] = Field(default_factory=list, description="List of node manager info")
    endpoints: dict[str, dict[int, Endpoint]] = Field(
        default_factory=dict, description="Mapping of endpoints by pod IP"
    )
    gathered_workload: Workload = Field(
        default_factory=Workload, description="Gathered workload of all endpoints in the instance"
    )

    def __init__(self, **data) -> None:
        super().__init__(**data)
        self._lock = threading.RLock()  # Use RLock to allow reentrant locking
        self._recovery_pause_token = object()
        # Cache for get_all_endpoints() to avoid repeated tuple creation.
        # Version counter tracks structural changes (add/del); O(1) check vs O(n) hashing.
        self._endpoints_version: int = 0  # Incremented when endpoints structure changes
        self._cached_endpoints_tuple: tuple[Endpoint, ...] | None = None
        self._cached_endpoints_version: int | None = None  # Version at cache time

    def add_node_mgr(
        self,
        pod_ip: str,
        port: str,
        device_num: int = 0,
        pod_uid: str | None = None,
        agent_type: str = "node_manager",
        capabilities: list[str | AgentCapability] | None = None,
    ) -> None:
        """Upsert node manager metadata keyed by ``(pod_ip, port, device_num)``.

        A re-registration refreshes the Pod UID, ``agent_type`` and
        ``capabilities`` instead of appending a duplicate record. When
        ``device_num`` is omitted, the learned value for ``(pod_ip, port)`` is
        kept so minimal re-adoption does not create a second member. When
        ``capabilities`` is omitted, the agent type picks the safe default:
        native NodeManager gets all callbacks, external agents only ``status``.

        Args:
            pod_ip: IP address of the node manager pod.
            port: Node manager service port, represented as a string.
            device_num: Number of devices on the node; defaults to zero.
            pod_uid: Kubernetes Pod UID reported at registration, when available.
            agent_type: ``node_manager`` or ``external``.
            capabilities: Explicit callback capabilities; ``None`` uses the
                default for ``agent_type``.

        Returns:
            None.
        """
        if pod_ip is None or port is None:
            logger.warning("Invalid pod_ip: %s or port: %s", pod_ip, port)
            return

        device_num = int(device_num)
        if capabilities is None:
            default_caps = EXTERNAL_AGENT_CAPABILITIES if agent_type == "external" else NODE_MANAGER_CAPABILITIES
            resolved_caps = sorted(default_caps, key=lambda item: item.value)
        else:
            resolved_caps = sorted({AgentCapability(cap) for cap in capabilities}, key=lambda item: item.value)

        with self._lock:
            if device_num <= 0:
                for existing in self.node_managers:
                    if existing.pod_ip == pod_ip and existing.port == port:
                        device_num = existing.device_num
                        if pod_uid is None:
                            pod_uid = existing.pod_uid
                        break

            node_mgr_info = NodeManagerInfo(
                pod_ip=pod_ip,
                port=port,
                device_num=device_num,
                pod_uid=pod_uid,
                agent_type=agent_type,
                capabilities=resolved_caps,
            )
            member_key = (node_mgr_info.pod_ip, node_mgr_info.port, node_mgr_info.device_num)
            for index, member in enumerate(self.node_managers):
                if (member.pod_ip, member.port, member.device_num) == member_key:
                    self.node_managers[index] = node_mgr_info
                    logger.info("Update node manager %s:%s in instance:%s", pod_ip, port, self.job_name)
                    return
            self.node_managers.append(node_mgr_info)
            logger.info("Add node manager %s:%s to instance:%s", pod_ip, port, self.job_name)

    def del_node_mgr(self, pod_ip: str, port: str) -> None:
        """Remove the first node manager matching a pod IP and service port.

        A missing pod IP, missing port, or absent match leaves the list unchanged.

        Args:
            pod_ip: IP address of the node manager pod to remove.
            port: Service port of the node manager to remove.

        Returns:
            None.
        """
        if pod_ip is None or port is None:
            logger.warning("Invalid pod_ip: %s or port: %s", pod_ip, port)
            return

        with self._lock:
            for i, nm in enumerate(self.node_managers):
                if nm.pod_ip == pod_ip and nm.port == port:
                    self.node_managers.pop(i)
                    logger.info("Del node manager %s:%s from instance:%s", pod_ip, port, self.job_name)
                    return
            logger.info("Node manager %s:%s not in instance:%s", pod_ip, port, self.job_name)

    def has_node_mgr(self, pod_ip: str) -> bool:
        """Check whether any registered node manager has the given pod IP.

        Args:
            pod_ip: Pod IP to look up; the service port is not considered.

        Returns:
            True if a matching record exists, or False if none exists or
            ``pod_ip`` is None.
        """
        if pod_ip is None:
            return False
        with self._lock:
            for nm in self.node_managers:
                if nm.pod_ip == pod_ip:
                    return True
            return False

    def add_endpoints(self, pod_ip: str, endpoints: dict[int, Endpoint]) -> None:
        """Replace a pod's endpoint mapping and invalidate the endpoint cache.

        The supplied dictionary is stored directly, replacing any mapping for
        the same pod IP. None or non-dictionary input is ignored.

        Args:
            pod_ip: IP address of the pod that owns the endpoints.
            endpoints: Endpoint lookup dictionary for the pod. Values contain
                the ``Endpoint.id`` used by heartbeat and status checks.

        Returns:
            None.
        """
        if endpoints is None or not isinstance(endpoints, dict):
            logger.warning("Invalid endpoints for pod_ip: %s", pod_ip)
            return

        new_endpoint_num = len(endpoints.values())
        current_endpoint_num = self.get_endpoints_num()

        with self._lock:
            old_endpoint_num = len(self.endpoints.get(pod_ip, {}))
            self.endpoints[pod_ip] = endpoints
            actual_added_num = new_endpoint_num - old_endpoint_num
            # Bump version when endpoints structure changes
            self._endpoints_version += 1

        expected_count = self._get_expected_endpoint_count()
        total_endpoints = current_endpoint_num + actual_added_num
        logger.info(
            "Add endpoints for pod_ip:%s, added endpoints number is %d, total endpoint number is %d/%d",
            pod_ip,
            actual_added_num,
            total_endpoints,
            expected_count,
        )

    def del_endpoints(self, pod_ip: str):
        """Remove a pod's endpoints and invalidate the endpoint cache if present.

        Args:
            pod_ip: IP address of the pod whose endpoint mapping is removed.
                An absent pod leaves the mappings unchanged.

        Returns:
            None.
        """
        current_endpoint_num = self.get_endpoints_num()
        with self._lock:
            if pod_ip in self.endpoints:
                del_endpoint_num = len(self.endpoints[pod_ip])
                del self.endpoints[pod_ip]
                # Bump version when endpoints structure changes
                self._endpoints_version += 1
            else:
                del_endpoint_num = 0
                logger.warning("Pod_ip:%s not found in instance:%s", pod_ip, self.job_name)

        expected_count = self._get_expected_endpoint_count()
        remaining_endpoints = current_endpoint_num - del_endpoint_num
        logger.info(
            "Del endpoints for pod_ip:%s, deleted endpoints number is %d, total endpoint number is %d/%d",
            pod_ip,
            del_endpoint_num,
            remaining_endpoints,
            expected_count,
        )

    def is_endpoints_enough(self) -> bool:
        """Return True if the instance has enough endpoints or node managers.
        When enable_multi_endpoints is True:
            Check if the number of non-headless endpoints equals dp_size.
        When enable_multi_endpoints is False:
            Check if the number of node managers equals expected node count.
            Expected node count = world_size / device_num_per_node

        Returns:
            bool: Whether this instance has enough endpoints/node managers and is ready.
        """
        with self._lock:
            if self.parallel_config is None:
                return False

            if self.enable_multi_endpoints:
                if self.endpoints is None:
                    return False

                dp_size = self.parallel_config.dp_size
                total_endpoints = self.get_endpoints_num()
                logger.debug("total endpoint size: %d dp size: %d", total_endpoints, dp_size)
                if total_endpoints == dp_size:
                    logger.info("Instance %d has enough endpoints now, endpoint number is %d", self.id, total_endpoints)
                    return True
                return False
            else:
                expected_node_count = self._get_expected_endpoint_count()
                if expected_node_count <= 0:
                    return False

                actual_node_count = len(self.node_managers)
                logger.debug(
                    "world_size: %d, expected_node_count: %d, actual_node_count: %d",
                    self.parallel_config.world_size,
                    expected_node_count,
                    actual_node_count,
                )
                if actual_node_count == expected_node_count:
                    logger.info(
                        "Instance %d has enough node managers now, node manager number is %d",
                        self.id,
                        actual_node_count,
                    )
                    return True
                return False

    def is_all_endpoints_alive(
        self,
        active_timeout: float | None = None,
        ignored_endpoint_ids: set[int] | None = None,
    ) -> bool:
        """Check endpoint heartbeat ages and report timed-out endpoints as alarms.

        Args:
            active_timeout: Heartbeat timeout in seconds for ACTIVE instances.
                None uses ``DEFAULT_ACTIVE_HEARTBEAT_TIMEOUT``. Other instance
                states always use ``CLEAR_INSTANCE_TIMEOUT``.
            ignored_endpoint_ids: Endpoint IDs to skip, or None to check all
                endpoints. IDs refer to ``Endpoint.id``, not mapping keys.

        Returns:
            False if any checked endpoint has timed out, otherwise True.
            Returns True when there are no endpoints to check.
        """
        timestamp = time.time()

        if self.status == InsStatus.ACTIVE:
            timeout = active_timeout if active_timeout is not None else DEFAULT_ACTIVE_HEARTBEAT_TIMEOUT
        else:
            timeout = CLEAR_INSTANCE_TIMEOUT

        ignored_endpoint_ids = ignored_endpoint_ids or set()
        dead_endpoints: dict[str, list[int]] = {}  # pod_ip -> [endpoint_id]
        with self._lock:
            for pod_endpoints in self.endpoints.values():
                for endpoint in pod_endpoints.values():
                    if endpoint.id in ignored_endpoint_ids:
                        continue
                    if not endpoint.is_alive(timestamp, timeout):
                        if endpoint.ip not in dead_endpoints:
                            dead_endpoints[endpoint.ip] = []
                        dead_endpoints[endpoint.ip].append(endpoint.id)

            if dead_endpoints and len(dead_endpoints) > 0:
                for endpoint_ip, endpoint_ids in dead_endpoints.items():
                    from motor.controller.observability.observability import Observability

                    event = ServerExceptionEvent(
                        endpoint_ip=endpoint_ip,
                        endpoint_ids=endpoint_ids,
                        reason_id=ServerExceptionReason.HEARTBEAT_TIMEOUT,
                    )
                    Observability().add_alarm(event)
                # Throttle: the management loop fires every ~1 s; logging every
                # cycle floods the logs. Collapse repeated timeouts into a summary.
                _rl.error_window(
                    f"hb_timeout:{self.id}",
                    "Instance %s(id:%d)'s endpoints %s have heartbeat timeout"
                    % (self.job_name, self.id, dead_endpoints),
                    window_sec=60,
                    level="WARNING",
                )
                return False
            return True

    def is_all_endpoints_ready(self, ignored_endpoint_ids: set[int] | None = None) -> bool:
        """Return whether routable endpoints and their headless workers are ready.

        Headless PCP workers expose no HTTP readiness endpoint. Their
        ``WAIT2START`` status confirms process liveness without advertising a
        routable service; the non-headless master remains the readiness gate.

        Args:
            ignored_endpoint_ids: Endpoint IDs to skip, or None to check all
                endpoints. IDs refer to ``Endpoint.id``, not mapping keys.

        Returns:
            True if at least one checked endpoint is non-headless, every checked
            non-headless endpoint is NORMAL, and every checked headless endpoint
            is NORMAL or WAIT2START. Returns False for an empty checked set or
            one containing only headless endpoints.
        """
        ignored_endpoint_ids = ignored_endpoint_ids or set()
        with self._lock:
            has_routable_endpoint = False
            for pod_endpoints in self.endpoints.values():
                for endpoint in pod_endpoints.values():
                    if endpoint.id in ignored_endpoint_ids:
                        continue
                    if endpoint.headless:
                        if endpoint.status not in (EndpointStatus.NORMAL, EndpointStatus.WAIT2START):
                            return False
                        continue
                    has_routable_endpoint = True
                    if endpoint.status != EndpointStatus.NORMAL:
                        return False
            return has_routable_endpoint

    def is_all_endpoints_heartbeat_fresh(
        self,
        timeout: float = DEFAULT_ACTIVE_HEARTBEAT_TIMEOUT,
        ignored_endpoint_ids: set[int] | None = None,
        not_before: float | None = None,
    ) -> bool:
        """True when every endpoint's last heartbeat is within ``timeout`` seconds.

        Complements ``is_all_endpoints_ready``: the status field alone goes
        stale when a NodeManager dies (nobody updates its endpoints), so an
        instance must not flip ACTIVE on a lone surviving NodeManager's
        heartbeat while another NodeManager's heartbeats have timed out.
        """
        now = time.time()
        ignored_endpoint_ids = ignored_endpoint_ids or set()
        with self._lock:
            for pod_endpoints in self.endpoints.values():
                for endpoint in pod_endpoints.values():
                    if endpoint.id in ignored_endpoint_ids:
                        continue
                    if not endpoint.is_alive(now, timeout) or (
                        not_before is not None and endpoint.hb_timestamp < not_before
                    ):
                        return False
            return True

    def is_have_one_endpoint_abnormal(self, ignored_endpoint_ids: set[int] | None = None) -> bool:
        abnormal_endpoints: dict[str, list[int]] = {}  # pod_ip -> [endpoint_id]
        ignored_endpoint_ids = ignored_endpoint_ids or set()
        with self._lock:
            for pod_endpoints in self.endpoints.values():
                for endpoint in pod_endpoints.values():
                    if endpoint.id in ignored_endpoint_ids:
                        continue
                    if endpoint.status == EndpointStatus.ABNORMAL:
                        if endpoint.ip not in abnormal_endpoints:
                            abnormal_endpoints[endpoint.ip] = []
                        abnormal_endpoints[endpoint.ip].append(endpoint.id)

            if abnormal_endpoints and len(abnormal_endpoints) > 0:
                for endpoint_ip, endpoint_ids in abnormal_endpoints.items():
                    from motor.controller.observability.observability import Observability

                    event = ServerExceptionEvent(
                        endpoint_ip=endpoint_ip,
                        endpoint_ids=endpoint_ids,
                        reason_id=ServerExceptionReason.ENDPOINT_ABNORMAL,
                    )
                    Observability().add_alarm(event)
                logger.warning(
                    "Instance %s(id:%d)'s endpoints %s have ABNORMAL status", self.job_name, self.id, abnormal_endpoints
                )
                return True
            return False

    def is_all_endpoints_paused(self, ignored_endpoint_ids: set[int] | None = None) -> bool:
        ignored_endpoint_ids = ignored_endpoint_ids or set()
        with self._lock:
            if not self.endpoints:
                return False
            found = False
            for pod_endpoints in self.endpoints.values():
                for endpoint in pod_endpoints.values():
                    if endpoint.id in ignored_endpoint_ids:
                        continue
                    found = True
                    if endpoint.status != EndpointStatus.PAUSED:
                        return False
            return found

    def is_any_endpoint_paused(self, ignored_endpoint_ids: set[int] | None = None) -> bool:
        """Check if at least one endpoint is PAUSED (partial PreStop scenario)."""
        ignored_endpoint_ids = ignored_endpoint_ids or set()
        with self._lock:
            for pod_endpoints in self.endpoints.values():
                for endpoint in pod_endpoints.values():
                    if endpoint.id in ignored_endpoint_ids:
                        continue
                    if endpoint.status == EndpointStatus.PAUSED:
                        return True
            return False

    def is_ip_in_endpoints(self, ip: str) -> bool:
        with self._lock:
            return ip in self.endpoints

    def update_heartbeat(
        self,
        ip: str,
        timestamp: float,
        status: dict[int, EndpointStatus],
        ignored_endpoint_ids: set[int] | None = None,
    ) -> bool:
        """Update a pod's heartbeat only when its endpoint ID sets match exactly.

        Args:
            ip: IP address of a pod already registered in ``endpoints``.
            timestamp: Heartbeat timestamp, in seconds since the Unix epoch,
                to store on each non-ignored endpoint.
            status: Status values keyed by ``Endpoint.id`` (global DP rank),
                not by the keys of the pod's endpoint dictionary. Keys must
                exactly match the pod's non-ignored endpoint IDs.
            ignored_endpoint_ids: Endpoint IDs to exclude from the update.
                Excluded endpoints retain their timestamp and status.

        Returns:
            True if the pod exists and the ID sets match, including when both
            sets are empty. False if the pod is absent or the ID sets differ;
            in either case no endpoint timestamp or status is updated.
        """
        with self._lock:
            if ip in self.endpoints:
                ignored_endpoint_ids = ignored_endpoint_ids or set()
                # Heartbeat status is keyed by Endpoint.id (global DP rank). Pod maps
                # may still be keyed by local index, so compare ids rather than dict keys.
                expected_endpoints = {
                    endpoint.id: endpoint
                    for endpoint in self.endpoints[ip].values()
                    if endpoint.id not in ignored_endpoint_ids
                }
                if set(status) != set(expected_endpoints):
                    logger.error(
                        "Heartbeat status ids %s do not match expected endpoint ids %s for pod_ip %s in instance %s",
                        sorted(status),
                        sorted(expected_endpoints),
                        ip,
                        self.job_name,
                    )
                    return False
                for endpoint in expected_endpoints.values():
                    endpoint.hb_timestamp = timestamp
                    endpoint.status = status[endpoint.id]
                logger.debug("Updated heartbeat for pod_ip %s in instance %s", ip, self.job_name)
                return True
            else:
                # Pod sending heartbeat for an IP not registered in this instance's
                # endpoints (e.g. a stale NodeManager after scale-down / Pod eviction).
                # The caller raises HTTPException so the NodeManager knows to
                # re-register. Throttle to avoid flooding the log every heartbeat cycle.
                _rl.error_window(
                    f"hb_unknown_ip:{self.id}:{ip}",
                    "Instance %s not found endpoints for pod_ip %s" % (self.id, ip),
                    window_sec=60,
                    level="WARNING",
                )
                return False

    def get_endpoints_num(self) -> int:
        with self._lock:
            if self.endpoints is not None:
                return sum(len(pod_endpoints) for pod_endpoints in self.endpoints.values())
            return 0

    def get_endpoint_ids(self, exclude_pod_ip: str | None = None) -> set[int]:
        """Return the ``Endpoint.id`` values across the instance, optionally excluding one pod.

        Args:
            exclude_pod_ip: Pod IP whose endpoints are ignored, or None to include all.

        Returns:
            The set of endpoint ids (DP ranks in multi-endpoint mode). Empty when the
            instance has no endpoints.
        """
        with self._lock:
            if self.endpoints is None:
                return set()
            return {
                endpoint.id
                for pod_ip, pod_endpoints in self.endpoints.items()
                if pod_ip != exclude_pod_ip
                for endpoint in pod_endpoints.values()
            }

    def get_endpoints(self, ip: str) -> MappingProxyType[int, Endpoint]:
        """Get endpoints by pod(server) ip"""
        with self._lock:
            return MappingProxyType(self.endpoints.get(ip, {}))

    def invalidate_endpoints_cache(self) -> None:
        """Invalidate the cached endpoints tuple (e.g. after headless flag changes)."""
        with self._lock:
            self._endpoints_version += 1

    def get_all_endpoints(self, include_headless: bool = False) -> tuple[Endpoint, ...]:
        """Return a tuple of all endpoints, with versioned caching.

        When enable_multi_endpoints is True:
            Return all endpoints.
        When enable_multi_endpoints is False:
            Return only endpoints with id=0 (one endpoint per pod).

        Headless endpoints are excluded by default. Set include_headless=True to
        include them (cache is skipped in this case).

        Cache is invalidated when endpoints structure changes (add/del) or when
        invalidate_endpoints_cache() is called (e.g. headless flag change).
        """
        with self._lock:
            if not include_headless:
                if (
                    self._cached_endpoints_tuple is not None
                    and self._cached_endpoints_version == self._endpoints_version
                ):
                    return self._cached_endpoints_tuple

            eps = []
            for pod_endpoints in self.endpoints.values():
                for endpoint in pod_endpoints.values():
                    if not include_headless and endpoint.headless:
                        continue
                    if self.enable_multi_endpoints:
                        eps.append(endpoint)
                    else:
                        if endpoint.id == 0:
                            eps.append(endpoint)

            if not include_headless:
                self._cached_endpoints_tuple = tuple(eps)
                self._cached_endpoints_version = self._endpoints_version
            return tuple(eps)

    def get_node_managers_num(self) -> int:
        with self._lock:
            return len(self.node_managers)

    def get_node_managers(self) -> list[NodeManagerInfo]:
        with self._lock:
            return self.node_managers.copy()

    def supports_capability(self, capability: str | AgentCapability) -> bool:
        """Return True only when every node agent of the instance supports it.

        Recovery actions fan out to all nodes of a collective instance, so a
        single agent without the callback makes the action unsafe.
        """
        with self._lock:
            if not self.node_managers:
                return False
            return all(node_mgr.supports(capability) for node_mgr in self.node_managers)

    def has_external_agent(self) -> bool:
        """Return True when any node was registered by an external agent.

        The public adopt route only accepts ``agent_type=external``, so this
        also identifies instances owned by the third-party launcher.
        """
        with self._lock:
            return any(node_mgr.agent_type == "external" for node_mgr in self.node_managers)

    def has_native_agent(self) -> bool:
        """Return True when any node was registered by the native NodeManager path."""
        with self._lock:
            return any(node_mgr.agent_type == "node_manager" for node_mgr in self.node_managers)

    def update_instance_status(self, status: InsStatus) -> None:
        with self._lock:
            self.status = status
        logger.info("Instance %s(id:%s) status updated to %s", self.job_name, self.id, status)

    def get_expected_endpoint_count(self) -> int:
        """Public wrapper for the readiness endpoint/node expectation."""
        return self._get_expected_endpoint_count()

    def set_recovery_paused(self, paused: bool, *, cancel_inflight: bool = True) -> None:
        """Record a new pause decision, even when its boolean value is unchanged."""
        with self._lock:
            self._recovery_pause_token = object()
            self.recovery_paused = paused
            self.cancel_inflight = cancel_inflight if paused else True

    def finish_recovery_pause(self, expected_token: object, confirm: Callable[[], bool]) -> bool:
        """Confirm publication and clear only the pause observed before it began.

        The callback must not acquire InstanceManager or FaultManager locks.
        Holding the instance lock prevents a new heartbeat pause from being
        overwritten between publication acknowledgement and instance cleanup.
        """
        with self._lock:
            if self._recovery_pause_token is not expected_token or not confirm():
                return False
            self.recovery_paused = False
            self.cancel_inflight = True
            self._recovery_pause_token = object()
            return True

    def _get_expected_endpoint_count(self) -> int:
        """Get expected endpoint count based on enable_multi_endpoints flag.
        When enable_multi_endpoints is True:
            Return dp_size (expected endpoint count).
        When enable_multi_endpoints is False:
            Return expected node count (world_size / device_num_per_node).
        """
        if self.parallel_config is None:
            logger.warning("parallel_config is None")
            return 0

        if self.enable_multi_endpoints:
            return self.parallel_config.dp_size
        else:
            if not self.node_managers or len(self.node_managers) == 0:
                logger.warning("node_managers is empty")
                return 0
            device_num_per_node = self.node_managers[0].device_num
            if device_num_per_node <= 0:
                logger.warning("device_num_per_node is %d", device_num_per_node)
                return 0
            return (self.parallel_config.world_size + device_num_per_node - 1) // device_num_per_node

    @property
    def recovery_pause_token(self) -> object:
        """Identity of the current instance-local pause decision; never serialized."""
        with self._lock:
            return self._recovery_pause_token


class ReadOnlyInstance:
    """
    A read-only wrapper for Instance that prevents modifications.
    Observers can safely access instance data without risking accidental modifications.
    The wrapper can be deep copied if observers need their own mutable copy.
    """

    def __init__(self, instance: Instance) -> None:
        if not isinstance(instance, Instance):
            raise TypeError("ReadOnlyInstance can only wrap Instance objects")
        self._instance = instance

    def __getattr__(self, name: str):
        """Delegate attribute access to the wrapped instance for read-only properties."""
        # Block modification methods
        modification_methods = {
            "add_node_mgr",
            "del_node_mgr",
            "add_endpoints",
            "del_endpoints",
            "update_heartbeat",
            "update_instance_status",
            "set_recovery_paused",
            "finish_recovery_pause",
        }

        if name in modification_methods:
            raise AttributeError(f"'{self.__class__.__name__}' object does not allow modification method '{name}'")

        # For other attributes/methods, delegate to the wrapped instance
        return getattr(self._instance, name)

    def __repr__(self) -> str:
        return f"ReadOnlyInstance({self._instance!r})"

    def __str__(self) -> str:
        return f"ReadOnlyInstance wrapping {self._instance}"

    def __deepcopy__(self, memo):
        """Support deep copying by creating a new instance with copied data."""
        # Create a new Instance with the same data, excluding the lock.
        # engine_type / dispatch_capabilities / enable_multi_endpoints must be carried over
        # (readiness and P/D pairing gate on dispatch_capabilities).
        copied_instance = Instance(
            job_name=self._instance.job_name,
            model_name=self._instance.model_name,
            engine_type=self._instance.engine_type,
            dispatch_capabilities=list(self._instance.dispatch_capabilities or []),
            id=self._instance.id,
            role=self._instance.role,
            nnodes=self._instance.nnodes,
            enable_multi_endpoints=self._instance.enable_multi_endpoints,
        )
        # Copy status and other attributes
        copied_instance.status = self._instance.status
        copied_instance.recovery_paused = self._instance.recovery_paused
        copied_instance.cancel_inflight = self._instance.cancel_inflight
        copied_instance.parallel_config = copy.deepcopy(self._instance.parallel_config, memo)
        copied_instance.ft_capability = copy.deepcopy(self._instance.ft_capability, memo)

        # Deep copy node managers
        copied_instance.node_managers = copy.deepcopy(self._instance.node_managers, memo)

        # Deep copy endpoints (this is the most complex part)
        copied_instance.endpoints = copy.deepcopy(self._instance.endpoints, memo)

        # Copy gathered workload
        copied_instance.gathered_workload = copy.deepcopy(self._instance.gathered_workload, memo)

        return ReadOnlyInstance(copied_instance)

    def get_instance(self) -> Instance:
        """Get the underlying Instance object.

        This method provides controlled access to the internal Instance
        for scenarios where the raw Instance is needed (e.g., serialization).
        The returned Instance should not be modified directly.
        """
        return self._instance

    def to_instance(self) -> Instance:
        """Create a deep copy of the underlying Instance.

        This method creates a new Instance object with the same data as the
        wrapped instance, ensuring that modifications to the returned Instance
        do not affect the original data.
        """
        # Create a new Instance with the same data, excluding the lock.
        # engine_type / dispatch_capabilities / enable_multi_endpoints must be carried over:
        # the controller pushes this copy to the coordinator, and readiness/pairing gate on
        # dispatch_capabilities — dropping it leaves the coordinator with empty capabilities.
        copied_instance = Instance(
            job_name=self._instance.job_name,
            model_name=self._instance.model_name,
            engine_type=self._instance.engine_type,
            dispatch_capabilities=list(self._instance.dispatch_capabilities or []),
            id=self._instance.id,
            role=self._instance.role,
            nnodes=self._instance.nnodes,
            enable_multi_endpoints=self._instance.enable_multi_endpoints,
        )
        # Copy status and other attributes
        copied_instance.status = self._instance.status
        copied_instance.recovery_paused = self._instance.recovery_paused
        copied_instance.cancel_inflight = self._instance.cancel_inflight
        copied_instance.parallel_config = copy.deepcopy(self._instance.parallel_config)
        copied_instance.ft_capability = copy.deepcopy(self._instance.ft_capability)

        # Deep copy node managers
        copied_instance.node_managers = copy.deepcopy(self._instance.node_managers)

        # Deep copy endpoints (this is the most complex part)
        copied_instance.endpoints = copy.deepcopy(self._instance.endpoints)

        # Copy gathered workload
        copied_instance.gathered_workload = copy.deepcopy(self._instance.gathered_workload)

        return copied_instance
