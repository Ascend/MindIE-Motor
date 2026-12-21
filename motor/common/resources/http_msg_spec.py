# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from enum import Enum

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from motor.common.logger import get_logger
from motor.common.resources.dispatch import DispatchPlan
from motor.common.resources.endpoint import Endpoint, EndpointStatus
from motor.common.resources.instance import (
    AgentCapability,
    EXTERNAL_AGENT_CAPABILITIES,
    FtCapabilitySnapshot,
    InsStatus,
    Instance,
    ParallelConfig,
    PDRole,
    PodIdentity,
)
from motor.common.utils.net import split_address

logger = get_logger(__name__)

_EXTERNAL_ALLOWED_DISPATCH_PLANS = (
    DispatchPlan.PREFILL_HANDOFF_DECODE,
    DispatchPlan.CONCURRENT_ENGINE_SYNC,
)

_EXTERNAL_ALLOWED_ENGINE_TYPES = ("vllm", "sglang")


def _require_external_dispatch_plan(value: DispatchPlan) -> DispatchPlan:
    if value not in _EXTERNAL_ALLOWED_DISPATCH_PLANS:
        allowed = ", ".join(plan.value for plan in _EXTERNAL_ALLOWED_DISPATCH_PLANS)
        raise ValueError(f"External Deployer dispatch_capabilities must be one of: {allowed}")
    return value


class RegisterMsg(PodIdentity):
    """
    Registration message format sent from NodeManager to controller.
    """

    job_name: str = Field(..., description="Instance job name")
    model_name: str = Field(..., description="Instance model name")
    engine_type: str | None = Field(default=None, description="Inference engine family")
    dispatch_capabilities: list[str] = Field(
        default_factory=list,
        description="Supported Motor dispatch plans for this instance",
    )
    ft_capability: FtCapabilitySnapshot = Field(default_factory=FtCapabilitySnapshot)
    role: str = Field(..., description="Instance role")
    pod_ip: str = Field(..., description="Pod IP address")
    business_port: list[str] = Field(..., description="Business port for all endpoints managed by this nm")
    bootstrap_port: int | None = Field(default=None, ge=1, le=65535, description="Native PD bootstrap port")
    kv_events_port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="Rank-0 KV-events publish port this NodeManager's engine binds",
    )
    kv_replay_port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="Rank-0 KV replay port this NodeManager's engine binds",
    )
    nm_port: str = Field(..., description="Node manager communication port")
    parallel_config: ParallelConfig = Field(..., description="Parallel configuration")
    enable_multi_endpoints: bool = Field(default=True, description="Whether to enable multi-endpoints mode")
    device_num: int = Field(..., description="Number of visible devices in the container")
    physical_device_ids: list[str] = Field(
        default_factory=list, description="Physical NPU IDs in the same order used by native engine launch"
    )
    nnodes: int = Field(default=1, description="PCP cross-node count, from engine_config")
    is_master: bool = Field(
        default=False,
        description="Whether this node hosts the DP0 engine (snapshot master node)",
    )

    @model_validator(mode="after")
    def validate_physical_device_ids(self) -> "RegisterMsg":
        if self.physical_device_ids and (
            len(self.physical_device_ids) != self.device_num
            or any(not device.isdigit() for device in self.physical_device_ids)
            or len(set(map(int, self.physical_device_ids))) != self.device_num
        ):
            raise ValueError("physical_device_ids must contain device_num distinct nonnegative NPU IDs")
        return self


class StartCmdMsg(BaseModel):
    """
    Start command message format sent from controller to NodeManager.
    This msg brings the necessary information e.g. instance id, role and
    endpoints for NodeManager to start the instance.
    """

    job_name: str = Field(..., description="Instance job name")
    role: str = Field(..., description="Instance role")
    instance_id: int = Field(..., description="Instance id")
    endpoints: list[Endpoint] = Field(..., description="endpoints that managed by nm")
    master_dp_ip: str = Field(..., description="Master data parallel node IP address")
    d2d_peer_ips: list[str] | None = Field(
        default=None, description="IP addresses of ready peer instances for D2D weight transfer"
    )
    node_rank: int = Field(default=0, description="Node rank assigned by Controller (registration order)")
    extra_env: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Extra environment variables merged into native-engine launch env. "
            "Used e.g. for elastic scale-up joiners: VLLM_ELASTIC_EP_SCALE_UP_LAUNCH=1."
        ),
    )


class ReregisterMsg(PodIdentity):
    """
    Re-register message format sent from NodeManager to controller.
    It only occured when controller restarts and NodeManager needs to
    re-register to controller.
    """

    job_name: str = Field(..., description="Instance job name")
    model_name: str = Field(..., description="Instance model name")
    engine_type: str | None = Field(default=None, description="Inference engine family")
    dispatch_capabilities: list[str] = Field(
        default_factory=list,
        description="Supported Motor dispatch plans for this instance",
    )
    ft_capability: FtCapabilitySnapshot = Field(default_factory=FtCapabilitySnapshot)
    instance_id: int = Field(..., description="Instance id")
    role: str = Field(..., description="Instance role")
    pod_ip: str = Field(..., description="Pod IP address")
    nm_port: str = Field(..., description="Node manager communication port")
    parallel_config: ParallelConfig = Field(..., description="Parallel configuration")
    enable_multi_endpoints: bool = Field(default=True, description="Whether to enable multi-endpoints mode")
    device_num: int = Field(default=0, description="Number of visible devices in the container")
    endpoints: list[Endpoint] = Field(..., description="endpoints that managed by nm")
    nnodes: int = Field(default=1, description="PCP cross-node count, from engine_config")
    node_rank: int = Field(default=0, description="PCP node rank assigned by Controller")


class AdoptDeviceInfo(BaseModel):
    """Device ownership override accepted from an adopting agent.

    ``device_id`` may be sent as a string or an integer. ``rank_id`` is
    accepted for payload compatibility but is always recomputed by the
    Controller from the endpoint id and the per-endpoint device count.
    """

    model_config = ConfigDict(extra="ignore")

    device_id: str | int = Field(
        ...,
        description="NPU device id visible in the container; string or integer",
    )
    rank_id: str | int | None = Field(
        default=None,
        description="Optional and ignored; Controller recomputes global rank ids",
    )


class AdoptEndpointSpec(BaseModel):
    """Minimal engine endpoint supplied when adopting a running instance.

    The Controller rebuilds the runtime ``Endpoint`` (id, status, heartbeat
    timestamp, workload). Clients only need ``ip`` and ``business_port``;
    ``id`` is allocated by the Controller when omitted. ``device_infos`` is an
    optional override for pods whose visible NPU ids are not contiguous.
    """

    model_config = ConfigDict(extra="ignore")

    id: int | None = Field(
        default=None,
        ge=0,
        description="Global endpoint id; Controller allocates one when omitted",
    )
    ip: str | None = Field(
        default=None,
        min_length=1,
        description="Optional business IP override; defaults to the request pod_ip",
    )
    business_port: str = Field(..., min_length=1, description="Engine HTTP business port")
    bootstrap_port: int | None = Field(default=None, ge=1, le=65535, description="Native PD bootstrap port")
    kv_events_port: int | None = Field(default=None, ge=1, le=65535, description="Engine KV events port")
    kv_replay_port: int | None = Field(default=None, ge=1, le=65535, description="Engine KV replay port")
    device_infos: list[AdoptDeviceInfo] | None = Field(
        default=None,
        description="Optional override; Controller constructs device ownership when omitted",
    )
    headless: bool | None = Field(
        default=None,
        description="Optional hint; Controller derives it from nnodes/node_rank",
    )


class AdoptInstanceMsg(BaseModel):
    """Adopt an already-running instance for Controller RAS management.

    Used by a third-party per-node agent. The Controller never sends a
    StartCmd for an adopted instance. Native NodeManager re-registration keeps
    using ``/controller/reregister``.
    """

    job_name: str = Field(..., min_length=1, description="Logical instance name (assembly key)")
    instance_id: int | None = Field(
        default=None,
        ge=1,
        description="Global instance id; Controller allocates one when omitted",
    )
    model_name: str = Field(..., min_length=1, description="Served model name")
    engine_type: str = Field(default="vllm", description="vllm or sglang")
    role: str = Field(..., description="prefill, decode, union or encode")
    dispatch_capabilities: list[str] = Field(
        default_factory=list,
        description="Optional DispatchPlan values; empty means undeclared",
    )
    ft_capability: FtCapabilitySnapshot | None = Field(
        default=None,
        description="Optional engine FT capabilities; None means all false",
    )

    parallel_config: ParallelConfig
    nnodes: int = Field(default=1, ge=1, description="Cross-node PCP node count; 1 for DP multi-pod")
    enable_multi_endpoints: bool = Field(default=True, description="Multi-endpoint mode")

    pod_ip: str = Field(..., min_length=1, description="Agent pod/node IP; heartbeat ip must match")
    agent_port: str = Field(
        ...,
        validation_alias=AliasChoices("agent_port", "nm_port"),
        description="Agent management port; accepts the legacy nm_port alias",
    )
    agent_type: str = Field(
        default="external",
        description="Adopt route accepts external only; declare callbacks via agent_capabilities",
    )
    agent_capabilities: list[AgentCapability] | None = Field(
        default=None,
        description="Callbacks this agent supports; None means status only",
    )
    node_rank: int = Field(default=0, ge=0, description="PCP group rank or pod index")
    device_num: int = Field(default=0, ge=0, description="Visible NPU count on this node")

    endpoints: list[AdoptEndpointSpec] = Field(
        ...,
        min_length=1,
        description="Endpoints managed by this agent; ip + business_port is the minimum",
    )

    @model_validator(mode="after")
    def validate_adopt_instance(self) -> "AdoptInstanceMsg":
        """Reject role/engine/capability combinations the Controller cannot manage."""
        try:
            PDRole(self.role)
        except ValueError as exc:
            raise ValueError("role must be one of: prefill, decode, union, encode") from exc

        self.engine_type = self.engine_type.strip().lower()
        if self.engine_type not in ("vllm", "sglang"):
            raise ValueError("engine_type must be vllm or sglang")
        self.agent_type = self.agent_type.strip().lower()
        if self.agent_type != "external":
            raise ValueError("adopt_instance supports agent_type=external only; declare agent_capabilities explicitly")
        if self.engine_type != "vllm":
            raise ValueError("external agents currently support engine_type=vllm only")

        dp_size = self.parallel_config.dp_size
        if dp_size < 1:
            raise ValueError("parallel_config.dp_size must be >= 1")
        if self.parallel_config.world_size < 1 or self.parallel_config.local_world_size < 1:
            raise ValueError("parallel_config.world_size and local_world_size must be >= 1")

        endpoint_ids = [endpoint.id for endpoint in self.endpoints if endpoint.id is not None]
        if len(endpoint_ids) != len(set(endpoint_ids)):
            raise ValueError("endpoints[].id must be unique within one adopt request")
        addresses = [(endpoint.ip or self.pod_ip, endpoint.business_port) for endpoint in self.endpoints]
        if len(addresses) != len(set(addresses)):
            raise ValueError("endpoints[].(ip, business_port) must be unique within one adopt request")

        if self.nnodes > 1 and self.node_rank >= self.nnodes:
            raise ValueError("node_rank must be less than nnodes when nnodes > 1")

        if self.enable_multi_endpoints:
            # A single-node DP group can never assemble more endpoints than dp_size.
            # Cross-node PCP counts nodes instead of endpoints, so the bound does not apply.
            if self.nnodes <= 1 and len(self.endpoints) > dp_size:
                raise ValueError(f"endpoints count {len(self.endpoints)} exceeds parallel_config.dp_size {dp_size}")
        else:
            if len(self.endpoints) != 1 or self.endpoints[0].id != 0:
                raise ValueError("enable_multi_endpoints=false requires exactly one endpoint with id=0")
            if self.device_num <= 0:
                raise ValueError("device_num is required when enable_multi_endpoints=false")

        if self.agent_capabilities is None:
            effective_capabilities = set(EXTERNAL_AGENT_CAPABILITIES)
        else:
            effective_capabilities = set(self.agent_capabilities)
        if AgentCapability.ENGINE_FT in effective_capabilities:
            if self.ft_capability is None or not self.ft_capability.enabled:
                raise ValueError("engine_ft capability requires ft_capability.enabled=true")
            if any(endpoint.id is None for endpoint in self.endpoints):
                raise ValueError("endpoints[].id is required when engine_ft is declared")
        return self


class AdoptEndpointResult(BaseModel):
    """Final endpoint id mapping returned to the adopting agent."""

    id: int
    ip: str
    business_port: str


class AdoptInstanceResponse(BaseModel):
    """Adoption response: identity, assembly progress and heartbeat hints."""

    result: int = 0
    job_name: str
    instance_id: int
    state: str = Field(description="assembling, assembled, active, inactive or paused")
    already_managed: bool = False
    expected_nodes: int | None = None
    registered_nodes: int = 0
    expected_endpoints: int = 0
    registered_endpoints: int = 0
    endpoints: list[AdoptEndpointResult] = Field(default_factory=list)
    heartbeat_interval_seconds: int = 3
    heartbeat_timeout_seconds: int = 10


class HeartbeatMsg(BaseModel):
    """
    Heartbeat message format sent from NodeManager to controller.
    """

    job_name: str = Field(..., description="Instance job name")
    ins_id: int = Field(..., description="Instance id")
    ip: str = Field(..., description="Pod IP address")
    status: dict[int, EndpointStatus] = Field(..., description="Endpoints status list")


class TerminateInstanceMsg(BaseModel):
    """
    Heartbeat message format sent from NodeManager to controller.
    """

    instance_id: int = Field(..., description="Instance id")
    reason: str = Field(..., description="The reason for terminating the instance")
    p_instance_id: int | None = Field(default=None, description="Optional paired P instance id for PD-group recovery")
    precision_alarm_clear: bool = Field(
        default=False,
        description="Whether to clear active precision alarm after terminating the PD group",
    )


class EventType(str, Enum):
    """
    Event types for instance events, currently include add, delete, and set.
    And used by EventPusher to notify the coordinator.
    """

    ADD = "add"
    DEL = "del"
    SET = "set"
    PAUSE = "pause"
    RESUME = "resume"

    def __repr__(self) -> str:
        return str.__repr__(self.value)  # return the value of the enum


class InsEventMsg(BaseModel):
    """
    Message format for instance events to be sent to the coordinator.
    Add and delete events carry a list of instances, while set events
    carry the full list of instances for the coordinator to update its state.
    """

    event: EventType = Field(..., description="event type: add, del, set")
    instances: list[Instance] = Field(..., description="instances for coordinator")

    @model_validator(mode="after")
    def validate_unique_instance_ids(self) -> "InsEventMsg":
        """Reject duplicate IDs before consumers convert the list into an ID-keyed mapping."""
        instance_ids = [instance.id for instance in self.instances]
        if len(instance_ids) != len(set(instance_ids)):
            raise ValueError("duplicate instance IDs in one request")
        return self


class ExternalEndpoint(BaseModel):
    """Minimal routable endpoint supplied by an External Deployer."""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(..., ge=0, description="Data-parallel endpoint ID")
    address: str = Field(
        ..., min_length=1, description="Engine host:port, e.g. 192.168.1.20:8200 or [2001:db8::1]:8200"
    )
    bootstrap_port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="SGLang PD bootstrap rendezvous port; required on every endpoint of a sglang prefill instance",
    )

    def parsed_host_port(self) -> tuple[str, str]:
        host, port = split_address(self.address.strip())
        if not host:
            raise ValueError(f"address must contain a host, got {self.address!r}")
        if not port:
            raise ValueError(f"address must contain a port, got {self.address!r}")
        try:
            port_int = int(port)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"address port must be an integer, got {port!r}") from exc
        if not 1 <= port_int <= 65535:
            raise ValueError(f"address port must be in range 1-65535, got {port_int}")
        return host, str(port_int)


class ExternalInstance(BaseModel):
    """Minimal P/D instance supplied by an External Deployer."""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(..., ge=1, description="Globally unique instance ID")
    role: PDRole = Field(..., description="Only prefill or decode is supported")
    endpoints: list[ExternalEndpoint] = Field(..., min_length=1, description="Routable engine endpoints")


class ExternalInsEventMsg(BaseModel):
    """Standalone Coordinator instance event containing only routing information."""

    model_config = ConfigDict(extra="forbid")

    event: EventType
    model_name: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The single served model. Optional in single-model deployments; "
            "for set/add, Coordinator probes every instance DP /v1/models. "
            "When omitted, all reachable DPs must advertise the same single model. "
            "When provided, every reachable DP must serve this model_name. "
            "Required when any engine advertises multiple models."
        ),
    )
    dispatch_capabilities: DispatchPlan = Field(
        default=DispatchPlan.PREFILL_HANDOFF_DECODE,
        description="P/D coordination plan; only prefill_handoff_decode or concurrent_engine_sync",
    )
    engine_type: str = Field(
        default="vllm", min_length=1, description="Inference engine family shared by all instances (vllm or sglang)"
    )
    instances: list[ExternalInstance]

    @field_validator("dispatch_capabilities")
    @classmethod
    def reject_non_pd_dispatch_plans(cls, value: DispatchPlan) -> DispatchPlan:
        return _require_external_dispatch_plan(value)

    def validate_engine_specific_endpoints(self) -> None:
        """Fail fast on engine-specific endpoint metadata before any /v1/models probing.

        Runs as part of to_internal() (called from management_server _parse_instance_event),
        BEFORE instances with unreachable engines are filtered out by model-name probing:
        a request whose reachable subset passes must not silently drop the constraint.
        - SGLang prefill endpoints must carry bootstrap_port (decode endpoints never use it).
        - On set/add, SGLang decode endpoints must not carry bootstrap_port. On del the field
          is accepted so the registered value can be replayed for endpoint-identity matching
          (including instances registered by an earlier build that accepted it on decode).
        - On set/add, non-SGLang engines must not carry bootstrap_port: the field exists for the
          SGLang BOOTSTRAP rendezvous only. On del it is accepted so endpoint-identity matching
          can replay a value stored by an earlier build.
        """
        engine_type = self.engine_type.strip().lower()
        if engine_type == "sglang":
            reject_decode_port = self.event in (EventType.SET, EventType.ADD)
            for external_instance in self.instances:
                for external_endpoint in external_instance.endpoints:
                    if external_instance.role == PDRole.ROLE_P:
                        if external_endpoint.bootstrap_port is None:
                            raise ValueError(
                                f"sglang prefill instance {external_instance.id} endpoint "
                                f"{external_endpoint.id} requires bootstrap_port "
                                "(the engine's disaggregation bootstrap rendezvous port)"
                            )
                    elif reject_decode_port and external_endpoint.bootstrap_port is not None:
                        raise ValueError(
                            f"bootstrap_port is only valid on sglang prefill endpoints; "
                            f"instance {external_instance.id} endpoint {external_endpoint.id} "
                            f"is role={external_instance.role.value!r}"
                        )
        else:
            reject_port = self.event in (EventType.SET, EventType.ADD)
            for external_instance in self.instances:
                for external_endpoint in external_instance.endpoints:
                    if reject_port and external_endpoint.bootstrap_port is not None:
                        raise ValueError(
                            f"bootstrap_port is only valid for engine_type='sglang' prefill endpoints; "
                            f"instance {external_instance.id} endpoint {external_endpoint.id} "
                            "must not carry it for non-sglang engines"
                        )

    def to_internal(self, configured_model_name: str = "", resolved_model_name: str = "") -> InsEventMsg:
        if self.event not in (EventType.SET, EventType.ADD, EventType.DEL):
            raise ValueError("External Deployer only supports event='set', 'add', or 'del'")

        model_name = (self.model_name or resolved_model_name).strip()
        if not model_name:
            raise ValueError("model_name is required when it cannot be resolved from native engine /v1/models")
        if configured_model_name and model_name.casefold() != configured_model_name.casefold():
            raise ValueError(
                f"external model_name {model_name!r} does not match configured single model {configured_model_name!r}"
            )
        internal_model_name = configured_model_name or model_name

        dispatch_plan = _require_external_dispatch_plan(self.dispatch_capabilities)
        engine_type = self.engine_type.strip().lower()
        if engine_type not in _EXTERNAL_ALLOWED_ENGINE_TYPES:
            allowed = ", ".join(_EXTERNAL_ALLOWED_ENGINE_TYPES)
            raise ValueError(f"External Deployer supports engine_type in: {allowed}; got {engine_type!r}")
        if engine_type == "sglang":
            # SGLang P/D coordination is BOOTSTRAP rendezvous. The standard chain fixes sglang
            # dispatch to concurrent_engine_sync (motor/config/node_manager.py); standalone
            # registration forces the same value so a P registered with dispatch omitted
            # (default prefill_handoff_decode) and an explicitly registered D stay pairable.
            explicit_dispatch = "dispatch_capabilities" in self.model_fields_set
            if explicit_dispatch and dispatch_plan != DispatchPlan.CONCURRENT_ENGINE_SYNC:
                raise ValueError(
                    "engine_type='sglang' only supports dispatch_capabilities="
                    f"'{DispatchPlan.CONCURRENT_ENGINE_SYNC.value}'; got {dispatch_plan.value!r}"
                )
            dispatch_capability = DispatchPlan.CONCURRENT_ENGINE_SYNC.value
        else:
            dispatch_capability = dispatch_plan.value
        self.validate_engine_specific_endpoints()

        instance_ids: set[int] = set()
        internal_instances: list[Instance] = []
        for external_instance in self.instances:
            if external_instance.id in instance_ids:
                raise ValueError(f"duplicate instance id: {external_instance.id}")
            instance_ids.add(external_instance.id)
            if external_instance.role not in (PDRole.ROLE_P, PDRole.ROLE_D):
                raise ValueError(f"unsupported external instance role: {external_instance.role.value}")

            endpoint_ids: set[int] = set()
            endpoint_addresses: set[tuple[str, str]] = set()
            endpoints_by_ip: dict[str, dict[int, Endpoint]] = {}
            for external_endpoint in external_instance.endpoints:
                if external_endpoint.id in endpoint_ids:
                    raise ValueError(f"duplicate endpoint id {external_endpoint.id} in instance {external_instance.id}")
                endpoint_ids.add(external_endpoint.id)
                host, business_port = external_endpoint.parsed_host_port()
                address_key = (host, business_port)
                if address_key in endpoint_addresses:
                    raise ValueError(
                        f"duplicate endpoint address {external_endpoint.address!r} in instance {external_instance.id}"
                    )
                endpoint_addresses.add(address_key)
                endpoint = Endpoint(
                    id=external_endpoint.id,
                    ip=host,
                    business_port=business_port,
                    bootstrap_port=external_endpoint.bootstrap_port,
                    status=EndpointStatus.NORMAL,
                )
                endpoints_by_ip.setdefault(endpoint.ip, {})[endpoint.id] = endpoint

            internal_instances.append(
                Instance(
                    job_name=f"external-{external_instance.role.value}-{external_instance.id}",
                    model_name=internal_model_name,
                    engine_type=engine_type,
                    dispatch_capabilities=[dispatch_capability],
                    id=external_instance.id,
                    role=external_instance.role.value,
                    status=InsStatus.ACTIVE,
                    parallel_config=ParallelConfig(dp_size=len(endpoint_ids)),
                    enable_multi_endpoints=True,
                    endpoints=endpoints_by_ip,
                )
            )

        return InsEventMsg(event=self.event, instances=internal_instances)


class SwitchRoleMsg(BaseModel):
    """Switch a Docker-only NodeManager to a new PD role in place."""

    target_role: PDRole = Field(..., description="Target PD role ('prefill' or 'decode')")
    target_job_name: str | None = Field(
        default=None,
        description="Optional new job_name when regrouping pods across asymmetric P/D pod counts",
    )
    target_dp_rpc_port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="Optional DP RPC port aligned across all pods in the target instance group",
    )

    @field_validator("target_role")
    @classmethod
    def validate_pd_role(cls, value: PDRole) -> PDRole:
        if value not in (PDRole.ROLE_P, PDRole.ROLE_D):
            raise ValueError("target_role must be 'prefill' or 'decode'")
        return value

    @field_validator("target_job_name")
    @classmethod
    def validate_target_job_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("target_job_name must not be empty")
        return cleaned


class DrainEnginesMsg(BaseModel):
    """Wait for active requests on local engines to drain before teardown."""

    timeout_sec: float = Field(
        default=15.0,
        ge=0.0,
        le=300.0,
        description="Maximum seconds to wait for waiting+running requests to drop to zero",
    )


class PDSwitchMsg(BaseModel):
    """Manual PD ratio switch request for Docker-only multi-container deployments."""

    p_instances_num: int = Field(..., ge=1, description="Target number of prefill instances")
    d_instances_num: int = Field(..., ge=1, description="Target number of decode instances")
    drain_timeout_sec: float = Field(
        default=15.0,
        ge=0.0,
        le=300.0,
        description="Maximum seconds to wait for paused engines to drain before stopping them",
    )
