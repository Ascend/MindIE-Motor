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
Fault tolerance type definitions: enums, data models, and mapping utilities.

This module defines fault level/fault_type/category enumerations, data models
(NodeMetadata, InstanceMetadata, FaultInfo), and mapping utilities for the
fault tolerance management subsystem.
"""

import re
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator

from motor.controller.fault_tolerance.engine_recovery.contracts import RecoveryResult, legacy_recovery_result


class FaultCategory(str, Enum):
    """Fault category to distinguish hardware and software faults."""

    HARDWARE = "hardware"
    SOFTWARE = "software"


HBM_UCE_FAULT_CODES = frozenset({0x80E01801})
# Restored from level2_strategy before ae0600bf unified the fast-recovery policies.
TOKEN_REINFERENCE_FAULT_CODES = frozenset({0x00F1FEF5, 0x08520003})


class RecoveryCause(IntEnum):
    """Recovery priority; unrelated observational codes do not identify a cause."""

    SOFTWARE = 0
    TOKEN_REINFERENCE = 1
    HBM = 2


def classify_recovery_cause(codes: tuple[int, ...]) -> RecoveryCause:
    """Classify recognized codes by HBM > token_reinference > generic software priority."""
    observed = set(codes)
    if observed & HBM_UCE_FAULT_CODES:
        return RecoveryCause.HBM
    if observed & TOKEN_REINFERENCE_FAULT_CODES:
        return RecoveryCause.TOKEN_REINFERENCE
    return RecoveryCause.SOFTWARE


class SpecialFaultCode(int, Enum):
    NODE_REBOOT = 0x0000001
    ENGINE_DEAD = 0x1000001
    ENGINE_UNHEALTHY = 0x1000002
    # Device-plugin CardNetworkUnhealthy / linkdown (ConfigMap).
    # A2: PD-disagg isolation trigger; A3/A5: false-positive noise.
    CARD_NETWORK_LINKDOWN = 0x81078603


def parse_fault_code(value: int | str | None, default: int | None = None) -> int | None:
    """Parse a ConfigMap/int fault code; hex digits are case-insensitive."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return int(value)
    if not isinstance(value, str):
        return default
    text = value.strip().lower()
    if not text:
        return default
    try:
        return int(text, 16)
    except ValueError:
        return default


# A2 PD-disagg isolation codes. Membership means ALL of: keep PreSeparateNPU at L6,
# attribute by occupied NPU, and Decode uses NmSuicide (not ScaleP2D).
# Do not add a code that only needs "keep L6".
# Keep independent of LINKDOWN_FAULT_CODES below (it may grow with real codes).
A2_PD_ISOLATION_FAULT_CODES: frozenset[int] = frozenset({int(SpecialFaultCode.CARD_NETWORK_LINKDOWN)})

# Linkdown codes dropped as noise on non-A2 hardware (A3/A5 false positives).
# Independent of A2_PD_ISOLATION_FAULT_CODES above.
LINKDOWN_FAULT_CODES: frozenset[int] = frozenset({int(SpecialFaultCode.CARD_NETWORK_LINKDOWN)})


class NodeStatus(str, Enum):
    READY = "READY"
    NOT_READY = "NOT_READY"


class HardwareFaultType(str, Enum):
    """Fault type enumeration"""

    CARD_UNHEALTHY = "CardUnhealthy"  # Card fault
    CARD_NETWORK_UNHEALTHY = "CardNetworkUnhealthy"  # chip network fault
    NODE_UNHEALTHY = "NodeUnhealthy"  # Node fault


class OriginFaultLevel(str, Enum):
    """Original fault level enumeration for mapping fault type strings"""

    NOT_HANDLE_FAULT = "NotHandleFault"
    SUB_HEALTH_FAULT = "SubHealthFault"
    RESTART_REQUEST = "RestartRequest"
    RESTART_BUSINESS = "RestartBusiness"
    FREE_RESTART_NPU = "FreeRestartNPU"
    RESTART_NPU = "RestartNPU"
    SEPARATE_NPU = "SeparateNPU"
    # MindCluster DPU 故障等级。恢复路径与 SeparateNPU 相同，都映射到 L6。
    SEPARATE_DPU = "SeparateDPU"
    PRE_SEPARATE_NPU = "PreSeparateNPU"
    MANUALLY_SEPARATE_NPU = "ManuallySeparateNPU"


class FaultLevel(int, Enum):
    """Fault level enumeration with severity levels from 0 to 6.

    Higher values indicate more severe faults requiring more aggressive
    recovery strategies.
    """

    HEALTHY = 0  # Healthy state, no faults
    L1 = 1  # Level 1: informational / sub-health — no action required
    L2 = 2  # Level 2: self-healing or pre-separation with active business
    L3 = 3  # Level 3: faults that cannot be handled automatically
    L4 = 4  # Level 4: faults requiring severe isolation actions
    L5 = 5  # Level 5: faults requiring NPU restart → instance separation
    L6 = 6  # Level 6: faults requiring NPU separation → instance separation


class FaultInfo(BaseModel):
    """Unified fault information for both hardware and software faults."""

    # --- Common fields ---
    fault_category: FaultCategory = Field(default=FaultCategory.HARDWARE, description="Fault category")
    fault_level: FaultLevel = Field(default=FaultLevel.L1, description="Fault level, L1, L2, L3, L4, L5, L6")
    fault_code: int = Field(default=0x0, description="Fault code")

    # --- Hardware-specific ---
    fault_type: HardwareFaultType | None = Field(default=None, description="Fault type (hardware only)")
    npu_name: str = Field(default="", description="Faulty chip name, empty for node faults")
    origin_fault_level: OriginFaultLevel | None = Field(
        default=None, description="Original fault level (hardware only)"
    )

    # --- Software-specific ---
    exception_type: str | None = Field(default=None, description="Exception class name (software only)")
    exception_message: str | None = Field(default=None, description="Exception message (software only)")
    engine_id: int | None = Field(default=None, description="Engine ID (software only)")
    engine_status: int | None = Field(default=None, description="EngineStatusType value (software only)")
    instance_id: int | None = Field(default=None, description="Owning instance ID (software only)")
    timestamp: str | None = Field(default=None, description="Fault timestamp")
    additional_info: dict | None = Field(default=None, description="Additional fault info (software only)")

    @classmethod
    def from_exception(
        cls,
        exception: Exception,
        engine_id: int,
        engine_status: int,
        additional_info: dict | None = None,
        instance_id: int | None = None,
    ) -> "FaultInfo":
        """Create a software FaultInfo from an exception."""
        fault_level = cls._map_engine_status_to_fault_level(engine_status)
        fault_code = cls._engine_status_to_fault_code(engine_status)
        local_time = time.localtime(time.time())
        return cls(
            fault_category=FaultCategory.SOFTWARE,
            fault_level=fault_level,
            fault_code=fault_code,
            exception_type=type(exception).__name__,
            exception_message=str(exception),
            engine_id=engine_id,
            engine_status=int(engine_status),
            instance_id=instance_id,
            timestamp=time.strftime("%H:%M:%S", local_time),
            additional_info=additional_info or {},
        )

    @staticmethod
    def _map_engine_status_to_fault_level(engine_status: int) -> FaultLevel:
        """Map EngineStatusType to FaultLevel. All engine issues map to L2."""
        # EngineStatusType: HEALTHY=0, DEAD=1, UNHEALTHY=2
        # DEAD and UNHEALTHY both map to L2; strategy dispatch happens by fault_code at L2
        if engine_status in (1, 2):  # DEAD or UNHEALTHY
            return FaultLevel.L2
        return FaultLevel.L1

    @staticmethod
    def _engine_status_to_fault_code(engine_status: int) -> int:
        """Map EngineStatusType to a fault code."""
        if engine_status == 1:
            return int(SpecialFaultCode.ENGINE_DEAD)
        elif engine_status == 2:
            return int(SpecialFaultCode.ENGINE_UNHEALTHY)
        return 0x0


def hardware_fault_storage_key(fault: FaultInfo) -> str:
    """Return a device-scoped key so equal fault codes on different NPUs do not collide."""
    return "%x:%s" % (int(fault.fault_code), fault.npu_name or "node")


def hardware_fault_identity(node_name: str, fault: FaultInfo) -> str:
    """Return the cluster-unique identity of one hardware fault observation."""
    return "%s:%s" % (node_name, hardware_fault_storage_key(fault))


def software_evidence_signature(fault: FaultInfo) -> tuple:
    """Timestamp and repeated diagnostic text do not create another recovery episode."""
    return (
        fault.instance_id,
        fault.engine_id,
        fault.engine_status,
        fault.fault_code,
        fault.fault_level,
        fault.exception_type,
    )


def software_fault_storage_key(fault: FaultInfo) -> str:
    """Return a per-instance DP key so a newer status replaces the prior one."""
    engine_id = fault.engine_id if fault.engine_id is not None else "unknown"
    return "%s:%s" % (fault.instance_id, engine_id) if fault.instance_id is not None else str(engine_id)


def instance_software_fault_key(
    pod_ip: str,
    node_manager_port: str,
    engine_id: int,
) -> str:
    """Reporter-scoped key so endpoints of different NodeManagers do not collide.

    The fault code is deliberately excluded: one reporter/engine pair holds a
    single software-fault slot, so a newer status (e.g. DEAD -> UNHEALTHY)
    replaces the prior one instead of coexisting with it and keeping the rank
    in pending_removed_ranks.
    """
    return "%s:%s:%s" % (pod_ip or "", node_manager_port or "", engine_id)


@dataclass(frozen=True)
class SoftwareFaultReportResult:
    """Whether the Controller accepted a software fault report."""

    accepted: bool
    reason: str = ""


def map_fault_type(fault_type_str: str) -> HardwareFaultType:
    """Map fault type string to HardwareFaultType enum.

    Maps fault type strings from configuration to corresponding HardwareFaultType
    enumeration values based on predefined mapping rules.

    Args:
        fault_type_str: Fault type string from configuration data

    Returns:
        HardwareFaultType: Mapped fault type enum value, defaults to NODE_UNHEALTHY for unknown types

    Mapping rules:
    - CardUnhealthy -> HardwareFaultType.CARD_UNHEALTHY
    - CardNetworkUnhealthy -> HardwareFaultType.CARD_NETWORK_UNHEALTHY
    - Others -> HardwareFaultType.NODE_UNHEALTHY
    """
    fault_type_mapping = {
        "CardUnhealthy": HardwareFaultType.CARD_UNHEALTHY,
        "CardNetworkUnhealthy": HardwareFaultType.CARD_NETWORK_UNHEALTHY,
    }

    return fault_type_mapping.get(fault_type_str, HardwareFaultType.NODE_UNHEALTHY)


def map_fault_level(fault_level_str: str) -> FaultLevel:
    """Map fault level string to FaultLevel enum.

    Maps fault type strings from configuration to corresponding FaultLevel
    enumeration values based on predefined mapping rules.

    Args:
        fault_level_str: Fault level string from configuration data

    Returns:
        FaultLevel: Mapped fault level enum value, defaults to HEALTHY for unknown types

    Mapping rules:
    - L1: OriginFaultLevel.NOT_HANDLE_FAULT, OriginFaultLevel.SUB_HEALTH_FAULT
    - L2: OriginFaultLevel.RESTART_REQUEST
    - L3: OriginFaultLevel.RESTART_BUSINESS
    - L4: OriginFaultLevel.FREE_RESTART_NPU
    - L5: OriginFaultLevel.RESTART_NPU
    - L6: OriginFaultLevel.SEPARATE_NPU, OriginFaultLevel.SEPARATE_DPU,
      OriginFaultLevel.PRE_SEPARATE_NPU, OriginFaultLevel.MANUALLY_SEPARATE_NPU
    - SubHealthFault 保持 L1。Controller 不为其选择恢复策略。

    Note: OriginFaultLevel.PRE_SEPARATE_NPU is statically mapped to L6 here,
    but at runtime the FaultManager may downgrade it to L2 when the affected
    node still hosts INITIAL/ACTIVE instances (see _handle_fault_info_update).
    OriginFaultLevel.MANUALLY_SEPARATE_NPU is never downgraded — it always
    remains at L6 and will trigger scale_p2d.
    """
    fault_level_mapping = {
        OriginFaultLevel.NOT_HANDLE_FAULT: FaultLevel.L1,
        OriginFaultLevel.SUB_HEALTH_FAULT: FaultLevel.L1,
        OriginFaultLevel.RESTART_REQUEST: FaultLevel.L2,
        OriginFaultLevel.RESTART_BUSINESS: FaultLevel.L3,
        OriginFaultLevel.FREE_RESTART_NPU: FaultLevel.L4,
        OriginFaultLevel.RESTART_NPU: FaultLevel.L5,
        OriginFaultLevel.SEPARATE_NPU: FaultLevel.L6,
        OriginFaultLevel.SEPARATE_DPU: FaultLevel.L6,
        OriginFaultLevel.PRE_SEPARATE_NPU: FaultLevel.L6,
        OriginFaultLevel.MANUALLY_SEPARATE_NPU: FaultLevel.L6,
    }

    return fault_level_mapping.get(fault_level_str, FaultLevel.HEALTHY)


def is_800i_a2(hardware_type: str) -> bool:
    """True for Atlas 800I A2, accepting both 800I_A2 and 800I-A2 spellings."""
    normalized = (hardware_type or "").strip().replace("_", "-").upper()
    return normalized == "800I-A2"


def is_a2_linkdown_pre_separate(fault_info: FaultInfo, hardware_type: str) -> bool:
    """A2 CardNetworkUnhealthy that maps to PreSeparateNPU (must stay L6 for PD)."""
    if not is_800i_a2(hardware_type):
        return False
    if fault_info.origin_fault_level != OriginFaultLevel.PRE_SEPARATE_NPU:
        return False
    return int(fault_info.fault_code) in A2_PD_ISOLATION_FAULT_CODES


def is_non_a2_linkdown_noise(fault_info: FaultInfo, hardware_type: str) -> bool:
    """Whether a linkdown (0x81078603) is noise to ignore on this hardware.

    Ignored on non-A2 hardware; A2 and empty/unknown keep legacy storage.
    """
    hw = (hardware_type or "").strip()
    if not hw or is_800i_a2(hw):
        return False
    return int(fault_info.fault_code) in LINKDOWN_FAULT_CODES


def instance_requires_a2_linkdown_l6(instance: Any) -> bool:
    """Whether this instance should keep A2 linkdown at L6 (P, D, or multi-pod union)."""
    if instance is None:
        return False
    role = getattr(instance, "role", None)
    role_val = getattr(role, "value", role)
    if role_val in ("prefill", "decode"):
        return True
    if role_val == "union":
        if hasattr(instance, "get_node_managers_num"):
            return instance.get_node_managers_num() > 1
        node_managers = instance.get_node_managers() if hasattr(instance, "get_node_managers") else []
        return len(node_managers) > 1
    return False


def parse_npu_chip_ids(npu_name: str) -> set[int]:
    """Parse chip ids from ConfigMap npu_name values.

    Accepts ``Ascend910-6``, ``npu-4``, ``npu0``, and comma-joined lists such as
    ``Ascend910-0, Ascend910-1``. Tokens that cannot be parsed are skipped.
    """
    if not npu_name:
        return set()
    chip_ids: set[int] = set()
    for token in npu_name.replace(";", ",").split(","):
        token = token.strip()
        if not token or token.startswith("..."):
            continue
        match = re.fullmatch(r"(?:Ascend\d+|npu)-?(\d+)", token, re.IGNORECASE)
        if match is None:
            continue
        chip_ids.add(int(match.group(1)))
    return chip_ids


def collect_instance_chip_ids(instance: Any) -> set[int]:
    """Physical device ids this instance registered on its endpoints."""
    if instance is None or not hasattr(instance, "get_all_endpoints"):
        return set()
    raw_eps = instance.get_all_endpoints()
    if not isinstance(raw_eps, (list, tuple)):
        return set()
    chip_ids: set[int] = set()
    for endpoint in raw_eps:
        for device in getattr(endpoint, "device_infos", None) or []:
            raw_id = getattr(device, "device_id", None)
            if raw_id is None:
                continue
            try:
                chip_ids.add(int(str(raw_id).strip()))
            except (TypeError, ValueError):
                continue
    return chip_ids


def a2_linkdown_targets_instance(fault_info: FaultInfo, instance: Any, hardware_type: str) -> bool:
    """Whether an A2 linkdown fault should isolate this instance.

    Ownership is the intersection of ConfigMap ``npu_name`` chip ids and the
    instance endpoint ``device_id`` list. Unknown ``npu_name`` still fails open
    so isolation is not skipped. An instance with no ``device_id`` list fails
    closed so a colocated INITIAL instance is not isolated as the owner.
    Non-A2-linkdown faults always return True (caller decides separately).
    """
    if not is_a2_linkdown_pre_separate(fault_info, hardware_type):
        return True
    chip_ids = parse_npu_chip_ids(fault_info.npu_name)
    if not chip_ids:
        return True
    owned = collect_instance_chip_ids(instance)
    if not owned:
        return False
    return bool(chip_ids & owned)


class NodeMetadata(BaseModel):
    """
    Each node metadata represents a physical node in the cluster.
    A single physical node may host multiple instances (e.g., Prefill and Decode
    in a 2P1D deployment), so instance tracking uses sets/maps keyed by instance_id.

    We don't determine the node's status, we just use this
    node's device configmap info to update the node's status.
    And the `hardware_fault_infos` is used to record the device faults
    of the node, if there is no device fault, it will be an empty dict.
    """

    node_name: str = Field(..., description="Kubernetes node name")
    instance_ids: set[int] = Field(default_factory=set, description="Instance IDs running on this node")
    instance_pod_ips: dict[int, str] = Field(
        default_factory=dict,
        description="Per-instance pod IP mapping (instance_id -> pod_ip)",
    )
    instance_job_names: dict[int, str] = Field(
        default_factory=dict,
        description="Per-instance job name mapping (instance_id -> job_name)",
    )
    node_status: NodeStatus = Field(default=NodeStatus.READY, description="Node status")
    hardware_fault_infos: dict[int | str, FaultInfo] = Field(
        default_factory=dict,
        description="Hardware faults keyed by fault_code and device identity",
    )
    scale_p2d_fault_generation: str = Field(default_factory=lambda: uuid.uuid4().hex)
    scale_p2d_handled_jobs: set[str] = Field(
        default_factory=set,
        description="Decode jobs with successful Prefill preemption in this node's continuous hardware fault episode",
    )
    software_fault_infos: dict[int | str, FaultInfo] = Field(
        default_factory=dict,
        description="Software faults keyed by fault_code and engine identity",
    )

    def reset_scale_p2d_if_faults_cleared(self) -> bool:
        """Rearm on cleared L3+ hardware evidence; return whether an acknowledgement was removed."""
        if not any(fault.fault_level >= FaultLevel.L3 for fault in self.hardware_fault_infos.values()):
            had_handled_jobs = bool(self.scale_p2d_handled_jobs)
            self.scale_p2d_handled_jobs.clear()
            # Also invalidate in-flight acknowledgements from the previous episode.
            self.scale_p2d_fault_generation = uuid.uuid4().hex
            return had_handled_jobs
        return False


def pre_separate_fault_affects_instance(
    fault_info: FaultInfo,
    node: "NodeMetadata",
    instance: Any,
    hardware_type: str,
) -> bool:
    """Whether a node-level hardware fault should raise this instance's fault level.

    A2 CardNetworkUnhealthy is attributed per occupied NPU so a Prefill linkdown
    on a shared node does not isolate a colocated Decode instance.
    """
    if fault_info.origin_fault_level != OriginFaultLevel.PRE_SEPARATE_NPU:
        return True
    if (
        fault_info.fault_level == FaultLevel.L6
        and is_a2_linkdown_pre_separate(fault_info, hardware_type)
        and not instance_requires_a2_linkdown_l6(instance)
    ):
        return False
    if not a2_linkdown_targets_instance(fault_info, instance, hardware_type):
        return False
    if fault_info.fault_level != FaultLevel.L6:
        return True
    return len(node.instance_ids) > 0


class InstanceMetadata(BaseModel):
    """
    Instance metadata for fault tolerance management.

    When an instance's nodes are faulty, we need to trigger
    the recovery function, we record the current strategy,
    strategy level and fault code. if the instance is healthy,
    we should try to stop the strategy.

    strategy_fault_level records the fault level of the currently running strategy,
    used for downgrade prevention and fault cleanup after strategy completion.
    """

    instance_id: int = Field(..., description="Instance ID")
    software_fault_infos: dict[int | str, FaultInfo] = Field(
        default_factory=dict,
        description="Instance-scoped software faults keyed by reporter/engine identity",
    )
    software_fault_versions: dict[int | str, int] = Field(default_factory=dict, exclude=True)
    evidence_sequence: int = Field(default=0, exclude=True)
    fault_level: FaultLevel = Field(default=FaultLevel.HEALTHY, description="Current instance fault level")
    fault_code: int = Field(default=0x0, description="Fault code that trigger the current strategy")
    strategy_fault_level: FaultLevel = Field(
        default=FaultLevel.HEALTHY,
        description="Fault level of the currently running strategy",
    )
    #: Set when the last strategy finished without restoring health; the
    #: strategy center then escalates to the fallback strategy
    #: (EngineRelaunchStrategy) instead of re-running the same strategy.
    prev_strategy_failed: bool = Field(default=False, description="Last strategy failed to recover")
    prev_strategy_name: str = Field(default="", description="Last completed recovery strategy")
    prev_strategy_fallback: str = Field(default="", description="Original fallback after scale-down failure")
    prev_recovery_result: RecoveryResult | None = None
    relaunch_relapse_guard: bool = Field(
        default=False, description="Reconfigure on relapse after a fast-recovery fallback relaunch"
    )
    relaunch_healthy_since: float | None = Field(default=None, description="Start of stable post-relaunch health")
    handled_hardware_faults: set[str] = Field(
        default_factory=set,
        description="Hardware fault identities already committed by DP scale-down",
    )
    fault_collection_started_at: float | None = Field(
        default=None,
        description="Wall-clock time when the current software FT status round started",
    )
    fault_collection_deadline: float | None = Field(default=None, exclude=True)
    hardware_correlation_deadline: float | None = Field(default=None, exclude=True)
    hardware_fault_observed_at: float | None = Field(
        default=None,
        description="Wall-clock time when actionable hardware evidence opened the recovery session",
    )
    software_dead_observed_at: dict[int, float] = Field(
        default_factory=dict,
        exclude=True,
        description="First wall-clock DEAD observation time for each DP rank",
    )
    software_unhealthy_observed_at: dict[int, float] = Field(
        default_factory=dict,
        exclude=True,
        description="First wall-clock UNHEALTHY observation time for each DP rank",
    )
    recovery_ready: bool = Field(
        default=True,
        description="Whether hardware recovery completed readiness baseline collection",
    )
    ignored_pre_ready_hardware_faults: set[str] = Field(
        default_factory=set,
        description="Hardware fault identities already present before the instance became ready",
    )

    # Non-serializable fields (excluded from serialization)
    lock: Any = Field(default=None, exclude=True)
    # StrategyBase instance, using Any to avoid requiring arbitrary_types_allowed
    strategy: Any = Field(default=None, exclude=True)
    strategy_future: Any = Field(default=None, exclude=True)
    strategy_settling: bool = Field(default=False, exclude=True)
    strategy_preempted: bool = Field(
        default=False,
        exclude=True,
        description="Current strategy is stopping before a higher-level strategy starts",
    )
    kill_prepare: bool = Field(
        default=False,
        exclude=True,
        description="Recover is draining or about to kill marked ranks; do not start another plan",
    )
    scale_up_pending: bool = Field(
        default=False,
        exclude=True,
        description="A recover-driven scale-down has committed; submit scale-up when the slot is free",
    )
    recover_reconfigure: bool = Field(
        default=False,
        exclude=True,
        description="Marked ranks were not healthy before the kill; restart the instance once",
    )

    @model_validator(mode="after")
    def init_lock(self):
        """Initialize lock if not provided"""
        if self.lock is None:
            self.lock = threading.RLock()
        return self

    @property
    def failure_result(self) -> RecoveryResult:
        """Prefer the persisted contract; decode old name-only records at the boundary."""
        if self.prev_recovery_result is not None:
            return self.prev_recovery_result
        return legacy_recovery_result(self.prev_strategy_name, self.prev_strategy_fallback)

    def model_dump(self, **kwargs) -> dict:
        """Override model_dump to exclude non-serializable fields"""
        return super().model_dump(
            exclude={
                "lock",
                "strategy",
                "strategy_future",
                "strategy_preempted",
                "kill_prepare",
                "scale_up_pending",
                "recover_reconfigure",
            },
            **kwargs,
        )
