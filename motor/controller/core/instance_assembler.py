# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
import threading
import time
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field, model_validator

from motor.common.resources import (
    AgentCapability,
    AdoptEndpointResult,
    AdoptInstanceMsg,
    AdoptInstanceResponse,
    DeviceInfo,
    Endpoint,
    EndpointStatus,
    EXTERNAL_AGENT_CAPABILITIES,
    InsStatus,
    Instance,
    PDRole,
    RegisterMsg,
    ReregisterMsg,
    StartCmdMsg,
)
from motor.common.resources.instance import FtCapabilitySnapshot
from motor.common.etcd.etcd_client import EtcdClient
from motor.common.etcd.persistent_state import PersistentState
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.common.utils.env import Env
from motor.config.controller import ControllerConfig
from motor.config.resolver import BaseConfigResolver
from motor.controller.api_client.node_manager_api_client import NodeManagerApiClient
from motor.controller.core import InstanceManager
from motor.controller.fault_tolerance.instance_circuit_breaker import InstanceCircuitBreaker
from motor.common.logger import get_logger

logger = get_logger(__name__)


class RegisterStatus(str, Enum):
    NOT_REGISTERED = "NOT_REGISTERED"
    ASSEMBLING = "ASSEMBLING"
    ASSEMBLED = "ASSEMBLED"


class AdoptRejected(Exception):
    """Adoption refused with a machine-readable reason and HTTP status."""

    def __init__(self, reason: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status_code = status_code


class AdoptConflict(AdoptRejected):
    """Adoption conflicts with existing instance identity or topology."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(reason, message, status_code=409)


class AssembleInstanceMetadata(BaseModel):
    """
    Metadata for instance assembly process.
    """

    instance: Instance = Field(..., description="Instance object")
    register_status: RegisterStatus = Field(default=RegisterStatus.NOT_REGISTERED, description="Registration status")
    start_command_send_times: int = Field(default=0, description="Number of times start command was sent")
    register_timestamp: float = Field(default=0.0, description="Registration timestamp")
    last_seen_timestamp: float = Field(default=0.0, description="Last idempotent adopt/heartbeat-free contact")
    is_reregister: bool = Field(default=False, description="Whether this is a re-registration or adoption")
    nnodes: int = Field(default=1, description="Expected PCP cross-node count")
    snapshot_dp_master_ip: str | None = Field(
        default=None,
        description="DP master node IP reported by is_master during snapshot restore registration",
    )

    # Non-serializable field (excluded from serialization)
    lock: Any = Field(default=None, exclude=True)

    @model_validator(mode='after')
    def init_lock(self):
        """Initialize lock if not provided"""
        if self.lock is None:
            self.lock = threading.Lock()
        return self


class InstanceAssembler(ThreadSafeSingleton):
    def __init__(self, config: ControllerConfig | None = None) -> None:
        super().__init__()
        # If the instance assembler is already initialized, return.
        if hasattr(self, '_initialized'):
            return

        # Use default config if not provided (for backward compatibility)
        if config is None:
            config = ControllerConfig()

        self.ins_id_cnt = 1
        self.instances: dict[str, AssembleInstanceMetadata] = {}

        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.config_lock = threading.RLock()
        self.work_condition = threading.Condition()

        self.instance_circuit_breaker = InstanceCircuitBreaker(config)

        # Extract required config fields
        self._user_config_path = config.config_path or Env.user_config_path
        self._d2d_enabled_cache: dict[PDRole, bool] = {}

        with self.config_lock:
            self.etcd_config = config.etcd_config
            self.etcd_tls_config = config.etcd_tls_config
            self.instance_assemble_timeout = config.instance_config.instance_assemble_timeout
            self.instance_assembler_check_interval = config.instance_config.instance_assembler_check_interval
            self.instance_assembler_cmd_send_internal = config.instance_config.instance_assembler_cmd_send_interval
            self.send_cmd_retry_times = config.instance_config.send_cmd_retry_times
            self.enable_dp_scale_up = config.fault_tolerance_config.enable_dp_scale_up

        # Version control for data persistence
        self._data_version = 0
        self._version_lock = threading.Lock()

        with self.config_lock:
            self.etcd_client = EtcdClient(etcd_config=self.etcd_config, tls_config=self.etcd_tls_config)

        self.assemble_instance_thread = None
        self.start_command_thread = None

        self._initialized = True
        logger.info("InstanceAssembler initialized.")

    def start(self) -> None:
        """Start the instance assembler threads"""
        # Reset stop_event if it was previously set (for singleton reuse)
        if self.stop_event.is_set():
            self.stop_event.clear()

        # Try to restore data from ETCD, if failed,
        # it will start with empty state.
        with self.config_lock:
            enable_persistence = self.etcd_config.enable_etcd_persistence
        if enable_persistence and not self.restore_data():
            logger.warning("Failed to restore instance assembler data from ETCD, starting with empty state")

        if self.instance_circuit_breaker.enable_instance_circuit_breaker:
            logger.warning(
                "Instance circuit breaker is enabled. Its state is not carried over across Controller restart or "
                "failover. Previously isolated instances may receive new requests after the next refresh."
            )

        # Create instance assembler threads
        self.assemble_instance_thread = threading.Thread(
            target=self._instances_assembler_loop, daemon=True, name="InstanceAssemblerLoop"
        )
        self.start_command_thread = threading.Thread(
            target=self._start_commmand_sender, daemon=True, name="StartCommandSender"
        )

        self.assemble_instance_thread.start()
        self.start_command_thread.start()
        logger.info("InstanceAssembler started.")

    def stop(self) -> None:
        self.stop_event.set()
        with self.work_condition:
            self.work_condition.notify_all()
        # Only join threads that have been started
        if (
            hasattr(self, 'assemble_instance_thread')
            and self.assemble_instance_thread is not None
            and self.assemble_instance_thread.is_alive()
        ):
            self.assemble_instance_thread.join()
        if (
            hasattr(self, 'start_command_thread')
            and self.start_command_thread is not None
            and self.start_command_thread.is_alive()
        ):
            self.start_command_thread.join()

        self.instance_circuit_breaker.clear()
        logger.info("InstanceAssembler stopped.")

    def is_alive(self) -> bool:
        """Check if the instance_assembler threads are alive"""
        return (self.assemble_instance_thread is not None and self.assemble_instance_thread.is_alive()) and (
            self.start_command_thread is not None and self.start_command_thread.is_alive()
        )

    def update_config(self, config: ControllerConfig) -> None:
        """Update configuration for the instance assembler"""
        with self.config_lock:
            self._user_config_path = config.config_path or Env.user_config_path
            self._d2d_enabled_cache.clear()
            # Update config fields
            self.etcd_config = config.etcd_config
            self.etcd_tls_config = config.etcd_tls_config
            self.instance_assemble_timeout = config.instance_config.instance_assemble_timeout
            self.instance_assembler_check_interval = config.instance_config.instance_assembler_check_interval
            self.instance_assembler_cmd_send_internal = config.instance_config.instance_assembler_cmd_send_interval
            self.send_cmd_retry_times = config.instance_config.send_cmd_retry_times
            self.enable_dp_scale_up = config.fault_tolerance_config.enable_dp_scale_up

            # Update ETCD client with new configuration
            self.etcd_client = EtcdClient(etcd_config=self.etcd_config, tls_config=self.etcd_tls_config)

            self.instance_circuit_breaker.update_config(config)

            logger.info("InstanceAssembler configuration updated")

    def persist_data(self) -> bool:
        """Persist instance assembler data to ETCD with version control and checksum"""
        try:
            with self.lock:
                current_time = time.time()
                next_version = self._get_next_version()

                # Prepare instance assembler data - all data in one dict
                assembler_data = {"ins_id_cnt": self.ins_id_cnt, "instances": {}}
                for job_name, metadata in self.instances.items():
                    assembler_data["instances"][job_name] = metadata.model_dump(mode='json')
                logger.debug("Persisting instance assembler data - full data: %s", assembler_data)

                # Create persistent state with version control and checksum
                persistent_state = PersistentState(
                    data=assembler_data,
                    version=next_version,
                    timestamp=current_time,
                    checksum="",  # Will be calculated
                )
                persistent_state.checksum = persistent_state.calculate_checksum()
                logger.debug(
                    "Persisting instance assembler data - calculated checksum: %s, version: %s, timestamp: %s",
                    persistent_state.checksum,
                    next_version,
                    current_time,
                )

                # Convert PersistentState to dict for etcd storage
                dict_data = {"state": persistent_state.model_dump()}

            # Release lock before ETCD I/O to avoid blocking other operations
            success = self.etcd_client.persist_data("/controller/instance_assembler", dict_data)
            if success:
                logger.info("Successfully persisted instance assembler data with version %d", next_version)
            return success

        except Exception as e:
            logger.error("Error persisting instance assembler data: %s", e)
            return False

    def restore_data(self) -> bool:
        """Restore instance assembler data from ETCD with version control and validation"""
        try:
            persistent_states = self.etcd_client.restore_data("/controller/instance_assembler", PersistentState)
            if persistent_states is None:
                logger.info("No instance assembler data found in ETCD, starting with empty state")
                return True

            logger.info("Restoring instance assembler data from ETCD")

            persistent_state = persistent_states.get("state")
            if persistent_state is None:
                logger.warning(
                    "Expected 'state' key not found in persistent states, found keys: %s",
                    list(persistent_states.keys()),
                )
                return False
            if not isinstance(persistent_state, PersistentState):
                logger.error("Invalid persistent state format, expected PersistentState instance")
                return False

            # Validate data integrity
            if not persistent_state.is_valid():
                logger.error("Data integrity check failed for instance_assembler, cannot restore")
                return False

            # Update data version
            with self._version_lock:
                self._data_version = max(self._data_version, persistent_state.version)

            with self.lock:
                self.instances.clear()

                # Restore ins_id_cnt
                self.ins_id_cnt = persistent_state.data.get("ins_id_cnt", 0)
                logger.info("Restored ins_id_cnt: %d (v%d)", self.ins_id_cnt, persistent_state.version)

                # Restore instances metadata
                instances_data = persistent_state.data.get("instances", {})
                valid_instances, invalid_instances = 0, 0

                for job_name, metadata_data in instances_data.items():
                    try:
                        metadata = AssembleInstanceMetadata.model_validate(metadata_data)
                        # After Controller restart, all subsequent registrations from pods
                        # will be reregister (not register). Mark restored instances as
                        # reregister so pods can rejoin assembly without being rejected.
                        metadata.is_reregister = True
                        self.instances[job_name] = metadata
                        logger.info(
                            "Restored instance assembler state for %s (v%d, is_reregister=True)",
                            job_name,
                            persistent_state.version,
                        )
                        valid_instances += 1
                    except Exception as e:
                        logger.error("Error reconstructing instance assembler state %s: %s", job_name, e)
                        invalid_instances += 1
                        continue

                logger.info(
                    "Successfully restored instance assembler data: %d valid instances, %d invalid instances skipped",
                    valid_instances,
                    invalid_instances,
                )
                return True
        except Exception as e:
            logger.error("Error restoring instance assembler data: %s", e)
            return False

    def register(self, msg: RegisterMsg) -> int:
        """
        Each node manager(nm) will register to instance assembler when it starts,
        and instance assembler will create or update the instance, then check
        wether the instance is ready to be start. If ready, notify the relative
        node manager to start inference engine and handle this instance to the
        instance manager to manager instance's status.
        """
        join_assembled = False
        with self.lock:
            status = self._eval_register_status(msg.job_name)
            if status == RegisterStatus.ASSEMBLED:
                join_assembled = True
            elif status == RegisterStatus.NOT_REGISTERED:
                instance = Instance(
                    job_name=msg.job_name,
                    model_name=msg.model_name,
                    engine_type=msg.engine_type,
                    dispatch_capabilities=msg.dispatch_capabilities,
                    ft_capability=msg.ft_capability,
                    id=self.ins_id_cnt,
                    role=msg.role,
                    nnodes=msg.nnodes,
                    parallel_config=msg.parallel_config,
                    enable_multi_endpoints=msg.enable_multi_endpoints,
                )
                metadata = AssembleInstanceMetadata(
                    instance=instance,
                    register_timestamp=time.time(),
                    nnodes=msg.nnodes,
                )
                self.instances[msg.job_name] = metadata
                self.ins_id_cnt += 1
                logger.info("New instance %s(id:%d) created and added.", msg.job_name, instance.id)
            elif status == RegisterStatus.ASSEMBLING:
                metadata = self.instances[msg.job_name]
                if metadata.instance.has_external_agent():
                    logger.warning(
                        "Instance %s is being assembled by an external launcher, rejecting register from %s",
                        msg.job_name,
                        msg.pod_ip,
                    )
                    return -1
                if metadata.is_reregister:
                    logger.warning(
                        "Instance %s is being assembled via reregister, rejecting register from %s",
                        msg.job_name,
                        msg.pod_ip,
                    )
                    return -1

            if not join_assembled and metadata.instance.ft_capability != msg.ft_capability:
                logger.error(
                    "Instance %s received inconsistent FT capability from pod %s: expected=%s, actual=%s",
                    msg.job_name,
                    msg.pod_ip,
                    metadata.instance.ft_capability.model_dump(),
                    msg.ft_capability.model_dump(),
                )
                return -1

        if join_assembled:
            return self._join_or_reject_assembled(msg)

        with metadata.lock:
            if metadata.instance.has_node_mgr(msg.pod_ip):
                metadata.register_timestamp = time.time()
                logger.info("Pod %s already registered in node_managers, skip duplicate registration.", msg.pod_ip)
                return 0

            endpoint_ids = self._allocate_endpoint_ids(msg, metadata)
            if endpoint_ids is None:
                # A rejected retry must not refresh register_timestamp: otherwise a pod
                # that can never get a rank would keep a stuck assembly alive forever and
                # defeat the assemble-timeout cleanup. NodeManager retries registration
                # with unlimited exponential backoff (register_manager._register, capped
                # at 32s), so this pod rejoins as soon as the assembler loop filters the
                # dead pod and frees the rank.
                logger.warning(
                    "Instance %s rejected registration from pod %s: no free DP rank slot "
                    "(used=%s, expected=%d, required=%d); the NodeManager will retry after "
                    "the assembler loop filters dead pods",
                    msg.job_name,
                    msg.pod_ip,
                    sorted(metadata.instance.get_endpoint_ids()),
                    self._expected_dp_rank_count(metadata.instance),
                    self._endpoint_count_for_pod(msg),
                )
                return -1

            metadata.register_timestamp = time.time()
            if msg.is_master:
                # Only keep the existing master when its node is still registered (a genuine
                # concurrent conflict). If the old master was killed/filtered, let the new
                # is_master take over instead of dispatching a dead pod as master_dp_ip.
                if (
                    metadata.snapshot_dp_master_ip
                    and metadata.snapshot_dp_master_ip != msg.pod_ip
                    and metadata.instance.has_node_mgr(metadata.snapshot_dp_master_ip)
                ):
                    logger.warning(
                        "Instance %s already has snapshot_dp_master_ip=%s, ignoring conflicting is_master from %s",
                        msg.job_name,
                        metadata.snapshot_dp_master_ip,
                        msg.pod_ip,
                    )
                else:
                    metadata.snapshot_dp_master_ip = msg.pod_ip
                    logger.info(
                        "Recorded snapshot_dp_master_ip=%s for instance %s from is_master registration",
                        msg.pod_ip,
                        msg.job_name,
                    )

            metadata.instance.add_node_mgr(msg.pod_ip, msg.nm_port, msg.device_num, pod_uid=msg.pod_uid)
            pod_endpoints = self._build_endpoints(msg, metadata, endpoint_ids)
            metadata.instance.add_endpoints(msg.pod_ip, pod_endpoints)

        logger.info("Endpoints added for instance %s from pod %s.", msg.job_name, msg.pod_ip)

        # Wake the assembler loop to process the new registration
        with self.work_condition:
            self.work_condition.notify_all()

        # Persist data on state change
        with self.config_lock:
            enable_persistence = self.etcd_config.enable_etcd_persistence
        if enable_persistence and not self.persist_data():
            logger.warning("Failed to persist instance assembler data to ETCD")

        return 0

    def reregister(self, msg: ReregisterMsg) -> int:
        """
        When controller restarts, all node manager will re-register to controller,
        instance assembler will recover its instance info and max instance's id and
        max device's cluster id according to the reregister msg.
        """
        join_assembled = False
        with self.lock:
            status = self._eval_register_status(msg.job_name)
            if status == RegisterStatus.ASSEMBLED:
                join_assembled = True
            elif status == RegisterStatus.NOT_REGISTERED:
                instance = Instance(
                    job_name=msg.job_name,
                    model_name=msg.model_name,
                    engine_type=msg.engine_type,
                    dispatch_capabilities=msg.dispatch_capabilities,
                    ft_capability=msg.ft_capability,
                    id=msg.instance_id,
                    role=msg.role,
                    nnodes=msg.nnodes,
                    parallel_config=msg.parallel_config,
                    enable_multi_endpoints=msg.enable_multi_endpoints,
                )
                metadata = AssembleInstanceMetadata(
                    instance=instance, register_timestamp=time.time(), is_reregister=True, nnodes=msg.nnodes
                )
                self.instances[msg.job_name] = metadata
                logger.info("New instance %s(id:%d) created and added by re-registration.", msg.job_name, instance.id)
            elif status == RegisterStatus.ASSEMBLING:
                metadata = self.instances[msg.job_name]
                if metadata.instance.has_external_agent():
                    logger.warning(
                        "Instance %s is being assembled by an external launcher, rejecting reregister from %s",
                        msg.job_name,
                        msg.pod_ip,
                    )
                    return -1
                if not metadata.is_reregister:
                    logger.warning(
                        "Instance %s is being assembled via register, rejecting reregister from %s",
                        msg.job_name,
                        msg.pod_ip,
                    )
                    return -1
                with metadata.lock:
                    metadata.register_timestamp = time.time()

            if not join_assembled and metadata.instance.ft_capability != msg.ft_capability:
                logger.error(
                    "Instance %s received inconsistent FT capability from pod %s during reregistration: "
                    "expected=%s, actual=%s",
                    msg.job_name,
                    msg.pod_ip,
                    metadata.instance.ft_capability.model_dump(),
                    msg.ft_capability.model_dump(),
                )
                return -1

            if not join_assembled:
                # recover ins_id_cnt
                self.ins_id_cnt = max(self.ins_id_cnt, msg.instance_id + 1)

        if join_assembled:
            return self._join_or_reject_assembled(msg)

        metadata.instance.add_node_mgr(msg.pod_ip, msg.nm_port, msg.device_num, pod_uid=msg.pod_uid)
        # Re-registration carries original node_rank. PCP slaves (stored nnodes > 1 and
        # node_rank != 0) are headless. Multi-pod DP uses nnodes=1 and node_rank as the pod
        # index, so those endpoints stay routable. Use the instance's stored nnodes rather
        # than the message default.
        nnodes = metadata.nnodes
        if isinstance(nnodes, int) and nnodes > 1 and msg.node_rank != 0:
            for endpoint in msg.endpoints:
                endpoint.headless = True
        metadata.instance.add_endpoints(msg.pod_ip, {endpoint.id: endpoint for endpoint in msg.endpoints})
        logger.info("Recovery instance assembler's info, current ins_id_idx is %d.", self.ins_id_cnt)

        # Wake the assembler loop to process the re-registration
        with self.work_condition:
            self.work_condition.notify_all()

        # Persist data on state change
        with self.config_lock:
            enable_persistence = self.etcd_config.enable_etcd_persistence
        if enable_persistence and not self.persist_data():
            logger.warning("Failed to persist instance assembler data to ETCD after reregistration")

        return 0

    def adopt(self, msg: AdoptInstanceMsg) -> AdoptInstanceResponse:
        """Adopt an already-running instance for Controller RAS management.

        The Controller never sends a StartCmd on this path. Adoption is
        idempotent: re-sending the same node registration returns
        ``already_managed``; a different identity or topology is rejected with
        an ``AdoptConflict``. Endpoint ids omitted by the client are allocated
        here and returned so the agent can use them in heartbeats.
        """
        ft_capability = msg.ft_capability or FtCapabilitySnapshot()
        capabilities = self._resolve_agent_capabilities(msg)
        with self.lock:
            existing = InstanceManager().get_instance_by_job_name(msg.job_name)
            if existing is not None and existing.status == InsStatus.DELETED:
                InstanceManager().del_instance(existing.id)
                existing = None
            if existing is not None:
                response = self._adopt_into_managed_instance(existing, msg, ft_capability, capabilities)
            else:
                metadata = self.instances.get(msg.job_name)
                if metadata is not None:
                    response = self._adopt_into_assembling_instance(metadata, msg, ft_capability, capabilities)
                else:
                    response = self._adopt_new_instance(msg, ft_capability, capabilities)
        # persist_data() acquires self.lock, so it must run after the block above.
        self._persist_if_enabled()
        return response

    def _adopt_into_managed_instance(
        self,
        instance: Instance,
        msg: AdoptInstanceMsg,
        ft_capability: FtCapabilitySnapshot,
        capabilities: list[AgentCapability],
    ) -> AdoptInstanceResponse:
        if instance.has_native_agent():
            raise AdoptConflict(
                "instance_origin_conflict",
                f"instance {msg.job_name} was created by native registration and cannot be adopted",
            )
        if msg.instance_id is not None and msg.instance_id != instance.id:
            raise AdoptConflict(
                "instance_id_conflict",
                f"instance_id {msg.instance_id} does not match managed instance {instance.id}",
            )
        self._validate_same_instance_fields(instance, msg, ft_capability)

        stale_pod_ips = self._stale_adopted_pod_ips(instance, msg) if instance.status != InsStatus.ACTIVE else set()
        endpoints = self._prepare_adopt_endpoints(instance, msg, excluded_pod_ips=stale_pod_ips)
        replace_endpoints = True
        response_endpoints = endpoints
        if instance.status == InsStatus.ACTIVE:
            if not instance.has_node_mgr(msg.pod_ip):
                raise AdoptConflict(
                    "topology_mismatch",
                    f"cannot add pod {msg.pod_ip} to an ACTIVE instance; re-adopt after it is stopped",
                )
            existing_endpoints = dict(instance.get_endpoints(msg.pod_ip))
            if not self._same_endpoint_topology(existing_endpoints, endpoints):
                raise AdoptConflict(
                    "topology_mismatch",
                    f"pod {msg.pod_ip} endpoints changed for ACTIVE instance {instance.job_name}",
                )
            # Idempotent replay: keep the live Endpoint objects so status,
            # heartbeat timestamps and workload are not reset to bootstrap values.
            replace_endpoints = False
            response_endpoints = existing_endpoints
        self._commit_node_registration(
            instance,
            msg,
            capabilities,
            endpoints,
            replace_endpoints=replace_endpoints,
        )
        self._remove_stale_pods(instance, stale_pod_ips)
        logger.info(
            "Adopted node %s into managed instance %s(id:%d), state=%s",
            msg.pod_ip,
            instance.job_name,
            instance.id,
            instance.status.value,
        )
        return self._adopt_response(
            instance,
            msg,
            response_endpoints,
            self._managed_state(instance),
            already_managed=True,
        )

    def _adopt_into_assembling_instance(
        self,
        metadata: AssembleInstanceMetadata,
        msg: AdoptInstanceMsg,
        ft_capability: FtCapabilitySnapshot,
        capabilities: list[AgentCapability],
    ) -> AdoptInstanceResponse:
        instance = metadata.instance
        if not metadata.is_reregister:
            raise AdoptConflict(
                "job_name_conflict",
                f"instance {msg.job_name} is being assembled by native registration",
            )
        if instance.has_native_agent():
            raise AdoptConflict(
                "instance_origin_conflict",
                f"instance {msg.job_name} is being assembled by native registration",
            )
        if msg.instance_id is not None and msg.instance_id != instance.id:
            raise AdoptConflict(
                "instance_id_conflict",
                f"instance_id {msg.instance_id} does not match assembling instance {instance.id}",
            )
        if metadata.nnodes != msg.nnodes:
            raise AdoptConflict(
                "topology_mismatch",
                f"nnodes {msg.nnodes} does not match assembling instance nnodes {metadata.nnodes}",
            )
        self._validate_same_instance_fields(instance, msg, ft_capability)

        stale_pod_ips = self._stale_adopted_pod_ips(instance, msg)
        endpoints = self._prepare_adopt_endpoints(instance, msg, excluded_pod_ips=stale_pod_ips)
        self._commit_node_registration(instance, msg, capabilities, endpoints)
        self._remove_stale_pods(instance, stale_pod_ips)
        metadata.last_seen_timestamp = time.time()
        with self.work_condition:
            self.work_condition.notify_all()
        logger.info(
            "Adopted node %s into assembling instance %s(id:%d), endpoints=%d/%d",
            msg.pod_ip,
            instance.job_name,
            instance.id,
            instance.get_endpoints_num(),
            instance.get_expected_endpoint_count(),
        )
        return self._adopt_response(instance, msg, endpoints, "assembling", already_managed=False)

    def _adopt_new_instance(
        self,
        msg: AdoptInstanceMsg,
        ft_capability: FtCapabilitySnapshot,
        capabilities: list[AgentCapability],
    ) -> AdoptInstanceResponse:
        instance_id = msg.instance_id if msg.instance_id is not None else self._allocate_instance_id()
        self._validate_instance_id_available(instance_id, msg.job_name)
        instance = Instance(
            job_name=msg.job_name,
            model_name=msg.model_name,
            engine_type=msg.engine_type,
            dispatch_capabilities=list(msg.dispatch_capabilities),
            ft_capability=ft_capability,
            id=instance_id,
            role=msg.role,
            nnodes=msg.nnodes,
            parallel_config=msg.parallel_config,
            enable_multi_endpoints=msg.enable_multi_endpoints,
        )
        endpoints = self._prepare_adopt_endpoints(instance, msg)
        metadata = AssembleInstanceMetadata(
            instance=instance,
            register_timestamp=time.time(),
            last_seen_timestamp=time.time(),
            is_reregister=True,
            nnodes=msg.nnodes,
        )
        self.instances[msg.job_name] = metadata
        self.ins_id_cnt = max(self.ins_id_cnt, instance_id + 1)
        self._commit_node_registration(instance, msg, capabilities, endpoints)
        with self.work_condition:
            self.work_condition.notify_all()
        logger.info(
            "New instance %s(id:%d) adopted from node %s, endpoints=%d/%d",
            instance.job_name,
            instance.id,
            msg.pod_ip,
            instance.get_endpoints_num(),
            instance.get_expected_endpoint_count(),
        )
        return self._adopt_response(instance, msg, endpoints, "assembling", already_managed=False)

    @staticmethod
    def _resolve_agent_capabilities(msg: AdoptInstanceMsg) -> list[AgentCapability]:
        if msg.agent_capabilities is not None:
            return list(msg.agent_capabilities)
        return sorted(EXTERNAL_AGENT_CAPABILITIES, key=lambda item: item.value)

    @staticmethod
    def _validate_same_instance_fields(
        instance: Instance,
        msg: AdoptInstanceMsg,
        ft_capability: FtCapabilitySnapshot,
    ) -> None:
        mismatches = []
        if instance.model_name != msg.model_name:
            mismatches.append("model_name")
        if (instance.engine_type or "vllm").strip().lower() != msg.engine_type:
            mismatches.append("engine_type")
        if instance.role != msg.role:
            mismatches.append("role")
        if sorted(set(instance.dispatch_capabilities)) != sorted(set(msg.dispatch_capabilities)):
            mismatches.append("dispatch_capabilities")
        # An omitted ft_capability is an idempotent replay, not a topology change:
        # keep the capability snapshot learned at the first adoption.
        if msg.ft_capability is not None and instance.ft_capability != ft_capability:
            mismatches.append("ft_capability")
        if instance.parallel_config != msg.parallel_config:
            mismatches.append("parallel_config")
        if instance.enable_multi_endpoints != msg.enable_multi_endpoints:
            mismatches.append("enable_multi_endpoints")
        if instance.nnodes != msg.nnodes:
            mismatches.append("nnodes")
        if mismatches:
            raise AdoptConflict(
                "topology_mismatch",
                f"instance {msg.job_name} fields differ from the first adoption: {', '.join(mismatches)}",
            )

    def _allocate_instance_id(self) -> int:
        candidate = max(1, self.ins_id_cnt)
        assembler_ids = {metadata.instance.id for metadata in self.instances.values()}
        while InstanceManager().find_instance(candidate) is not None or candidate in assembler_ids:
            candidate += 1
        self.ins_id_cnt = candidate + 1
        return candidate

    def _validate_instance_id_available(self, instance_id: int, job_name: str) -> None:
        existing = InstanceManager().find_instance(instance_id)
        if existing is not None and existing.job_name != job_name:
            raise AdoptConflict(
                "instance_id_conflict",
                f"instance_id {instance_id} already belongs to job {existing.job_name}",
            )
        for metadata in self.instances.values():
            if metadata.instance.id == instance_id and metadata.instance.job_name != job_name:
                raise AdoptConflict(
                    "instance_id_conflict",
                    f"instance_id {instance_id} is being assembled for job {metadata.instance.job_name}",
                )

    def _prepare_adopt_endpoints(
        self,
        instance: Instance,
        msg: AdoptInstanceMsg,
        excluded_pod_ips: set[str] | None = None,
    ) -> dict[int, Endpoint]:
        if instance.enable_multi_endpoints and msg.nnodes <= 1 and instance.parallel_config is not None:
            expected = instance.parallel_config.dp_size
            occupied = instance.get_endpoint_ids(exclude_pod_ip=msg.pod_ip)
            for pod_ip in excluded_pod_ips or ():
                occupied -= {endpoint.id for endpoint in instance.get_endpoints(pod_ip).values()}
            if len(occupied) + len(msg.endpoints) > expected:
                raise AdoptRejected(
                    "invalid_topology",
                    f"adopting {len(msg.endpoints)} endpoints would exceed dp_size {expected} "
                    f"for instance {msg.job_name}",
                )
        endpoint_ids = self._resolve_endpoint_ids(instance, msg, excluded_pod_ips=excluded_pod_ips)
        previous = {endpoint.id: endpoint for endpoint in instance.get_endpoints(msg.pod_ip).values()}
        return self._build_adopt_endpoints(msg, endpoint_ids, previous)

    def _resolve_endpoint_ids(
        self,
        instance: Instance,
        msg: AdoptInstanceMsg,
        excluded_pod_ips: set[str] | None = None,
    ) -> list[int]:
        if not instance.enable_multi_endpoints:
            # Single-endpoint mode uses id 0 per Pod as the local entry point
            # (Instance.get_all_endpoints() exposes exactly that id), so ids are
            # not globally unique across Pods.
            return [0 for _ in msg.endpoints]
        previous_ids = {
            (endpoint.ip, endpoint.business_port): endpoint.id
            for endpoint in instance.get_endpoints(msg.pod_ip).values()
        }
        used_ids = instance.get_endpoint_ids(exclude_pod_ip=msg.pod_ip)
        for pod_ip in excluded_pod_ips or ():
            used_ids -= {endpoint.id for endpoint in instance.get_endpoints(pod_ip).values()}
        assigned: list[int | None] = []

        for spec in msg.endpoints:
            if spec.id is None:
                assigned.append(None)
                continue
            if spec.id in used_ids:
                raise AdoptConflict(
                    "endpoint_id_conflict",
                    f"endpoint id {spec.id} is already used by another pod of instance {msg.job_name}",
                )
            used_ids.add(spec.id)
            assigned.append(spec.id)

        next_id = max(used_ids) + 1 if used_ids else 0
        for index, spec in enumerate(msg.endpoints):
            if assigned[index] is not None:
                continue
            reused = previous_ids.get((spec.ip or msg.pod_ip, spec.business_port))
            if reused is not None and reused not in used_ids:
                assigned[index] = reused
                used_ids.add(reused)
                continue
            while next_id in used_ids:
                next_id += 1
            assigned[index] = next_id
            used_ids.add(next_id)
            next_id += 1
        return [int(endpoint_id) for endpoint_id in assigned]

    @staticmethod
    def _build_adopt_endpoints(
        msg: AdoptInstanceMsg,
        endpoint_ids: list[int],
        previous: dict[int, Endpoint] | None = None,
    ) -> dict[int, Endpoint]:
        previous = previous or {}
        endpoint_count = len(msg.endpoints)
        local_world_size = msg.parallel_config.local_world_size or 1
        if msg.device_num > 0:
            if msg.device_num % endpoint_count != 0:
                raise AdoptRejected(
                    "invalid_topology",
                    f"device_num {msg.device_num} is not divisible by {endpoint_count} endpoints",
                )
            devices_per_endpoint = msg.device_num // endpoint_count
            if local_world_size > 0 and devices_per_endpoint != local_world_size:
                raise AdoptRejected(
                    "invalid_topology",
                    f"devices per endpoint {devices_per_endpoint} does not match local_world_size {local_world_size}",
                )
        else:
            devices_per_endpoint = local_world_size
        if devices_per_endpoint <= 0:
            raise AdoptRejected("invalid_topology", "devices per endpoint must be greater than zero")

        endpoints: dict[int, Endpoint] = {}
        seen_device_ids: set[str] = set()
        for index, spec in enumerate(msg.endpoints):
            endpoint_id = endpoint_ids[index]
            existing = previous.get(endpoint_id)
            device_infos: list[DeviceInfo] = []
            if spec.device_infos is None and msg.device_num <= 0 and existing is not None:
                # A minimal re-adoption keeps the device ownership learned at the
                # previous registration instead of synthesizing a new mapping.
                device_infos = list(existing.device_infos)
                seen_device_ids.update(device.device_id for device in device_infos)
            elif spec.device_infos is None:
                for offset in range(devices_per_endpoint):
                    device_id = str(index * devices_per_endpoint + offset)
                    if device_id in seen_device_ids:
                        raise AdoptRejected("invalid_device_info", f"duplicate device_id {device_id} on node")
                    seen_device_ids.add(device_id)
                    device_infos.append(
                        DeviceInfo(
                            device_id=device_id,
                            rank_id=str(endpoint_id * devices_per_endpoint + offset),
                        )
                    )
            else:
                if len(spec.device_infos) != devices_per_endpoint:
                    raise AdoptRejected(
                        "invalid_device_info",
                        f"endpoint {endpoint_id} has {len(spec.device_infos)} device_infos, "
                        f"expected {devices_per_endpoint}",
                    )
                for offset, device in enumerate(spec.device_infos):
                    raw_device_id = str(device.device_id)
                    if not raw_device_id.isdigit():
                        raise AdoptRejected(
                            "invalid_device_info",
                            f"device_id {raw_device_id!r} is not a nonnegative int",
                        )
                    device_id = str(int(raw_device_id))
                    if device_id in seen_device_ids:
                        raise AdoptRejected("invalid_device_info", f"duplicate device_id {device_id} on node")
                    seen_device_ids.add(device_id)
                    device_infos.append(
                        DeviceInfo(
                            device_id=device_id,
                            rank_id=str(endpoint_id * devices_per_endpoint + offset),
                        )
                    )

            bootstrap_port = spec.bootstrap_port
            if bootstrap_port is None and existing is not None:
                bootstrap_port = existing.bootstrap_port
            kv_events_port = spec.kv_events_port
            if kv_events_port is None and existing is not None:
                kv_events_port = existing.kv_events_port
            kv_replay_port = spec.kv_replay_port
            if kv_replay_port is None and existing is not None:
                kv_replay_port = existing.kv_replay_port

            # Headless is derived from PCP topology only. A single-endpoint or
            # single-node instance always exposes a routable endpoint.
            headless = msg.enable_multi_endpoints and msg.nnodes > 1 and msg.node_rank != 0
            endpoints[endpoint_id] = Endpoint(
                id=endpoint_id,
                ip=spec.ip or msg.pod_ip,
                business_port=spec.business_port,
                bootstrap_port=bootstrap_port,
                kv_events_port=kv_events_port,
                kv_replay_port=kv_replay_port,
                device_infos=device_infos,
                headless=headless,
                status=EndpointStatus.INITIAL,
            )
        return endpoints

    @staticmethod
    def _same_endpoint_topology(previous: dict[int, Endpoint], current: dict[int, Endpoint]) -> bool:
        """Compare immutable endpoint topology while ignoring runtime state."""

        def topology(endpoint: Endpoint) -> tuple:
            return (
                endpoint.id,
                endpoint.ip,
                endpoint.business_port,
                endpoint.bootstrap_port,
                endpoint.kv_events_port,
                endpoint.kv_replay_port,
                endpoint.headless,
                tuple((device.device_id, device.rank_id) for device in endpoint.device_infos),
            )

        if set(previous) != set(current):
            return False
        return all(topology(previous[endpoint_id]) == topology(current[endpoint_id]) for endpoint_id in previous)

    @staticmethod
    def _stale_adopted_pod_ips(instance: Instance, msg: AdoptInstanceMsg) -> set[str]:
        """Find pods whose endpoint ranks are taken over by this re-adoption.

        A replacement pod normally reports the same global endpoint ids as the
        pod it replaces. Endpoint ids are unique across an instance, so an
        overlap identifies the stale pod without adding a node-rank field to
        the persisted model. If the client omitted all endpoint ids, Controller
        cannot infer the replacement and keeps the existing roster untouched.
        """
        if not instance.enable_multi_endpoints:
            # Every Pod exposes id 0, so id overlap cannot identify a replacement.
            return set()
        new_ids = {endpoint.id for endpoint in msg.endpoints if endpoint.id is not None}
        if not new_ids:
            return set()
        stale: set[str] = set()
        for node_mgr in instance.get_node_managers():
            if node_mgr.pod_ip == msg.pod_ip:
                continue
            old_ids = {endpoint.id for endpoint in instance.get_endpoints(node_mgr.pod_ip).values()}
            if old_ids & new_ids:
                stale.add(node_mgr.pod_ip)
        return stale

    @staticmethod
    def _remove_stale_pods(instance: Instance, stale_pod_ips: set[str]) -> None:
        """Drop stale node-manager and endpoint records after a replacement commit."""
        for pod_ip in stale_pod_ips:
            removed = False
            for node_mgr in list(instance.get_node_managers()):
                if node_mgr.pod_ip == pod_ip:
                    instance.del_node_mgr(node_mgr.pod_ip, node_mgr.port)
                    removed = True
            instance.del_endpoints(pod_ip)
            if removed:
                logger.info("Removed stale adopted pod %s from instance %s", pod_ip, instance.job_name)

    def _commit_node_registration(
        self,
        instance: Instance,
        msg: AdoptInstanceMsg,
        capabilities: list[AgentCapability],
        endpoints: dict[int, Endpoint],
        replace_endpoints: bool = True,
    ) -> None:
        for node_mgr in instance.get_node_managers():
            if node_mgr.pod_ip == msg.pod_ip and node_mgr.port != msg.agent_port:
                raise AdoptConflict(
                    "pod_ip_conflict",
                    f"pod_ip {msg.pod_ip} is already registered with agent_port {node_mgr.port}",
                )
        instance.add_node_mgr(
            msg.pod_ip,
            msg.agent_port,
            msg.device_num,
            agent_type=msg.agent_type,
            capabilities=capabilities,
        )
        if replace_endpoints:
            instance.add_endpoints(msg.pod_ip, endpoints)

    def _adopt_response(
        self,
        instance: Instance,
        msg: AdoptInstanceMsg,
        endpoints: dict[int, Endpoint],
        state: str,
        already_managed: bool,
    ) -> AdoptInstanceResponse:
        expected_nodes = None
        if msg.nnodes > 1:
            expected_nodes = msg.nnodes * (msg.parallel_config.dp_size or 1)
        expected_endpoints = 0 if msg.nnodes > 1 else instance.get_expected_endpoint_count()
        return AdoptInstanceResponse(
            job_name=instance.job_name,
            instance_id=instance.id,
            state=state,
            already_managed=already_managed,
            expected_nodes=expected_nodes,
            registered_nodes=instance.get_node_managers_num(),
            expected_endpoints=expected_endpoints,
            registered_endpoints=instance.get_endpoints_num(),
            endpoints=[
                AdoptEndpointResult(id=endpoint.id, ip=endpoint.ip, business_port=endpoint.business_port)
                for endpoint in endpoints.values()
            ],
        )

    @staticmethod
    def _managed_state(instance: Instance) -> str:
        if instance.status == InsStatus.INITIAL:
            return "assembled"
        return instance.status.value

    def _persist_if_enabled(self) -> None:
        with self.config_lock:
            enabled = self.etcd_config.enable_etcd_persistence
        if enabled and not self.persist_data():
            logger.warning("Failed to persist adopted instance state to ETCD")

    def _eval_register_status(self, job_name: str) -> RegisterStatus:
        # Adopted instances own the job_name in every live state: duplicating one
        # would race the external launcher. Native registration keeps the
        # historical ACTIVE-only check so an INACTIVE/PAUSED native instance can
        # still be reassembled by its NodeManager.
        for instance in InstanceManager().get_instances():
            if instance.job_name != job_name or instance.status == InsStatus.DELETED:
                continue
            if instance.status == InsStatus.ACTIVE or instance.has_external_agent():
                return RegisterStatus.ASSEMBLED

        # Then check if instance is still being assembled locally
        if job_name in self.instances:
            return RegisterStatus.ASSEMBLING

        # Instance not found anywhere
        return RegisterStatus.NOT_REGISTERED

    @staticmethod
    def _endpoint_count_for_pod(msg: RegisterMsg) -> int:
        """Number of endpoints one pod registration contributes."""
        if not msg.enable_multi_endpoints:
            return 1
        devices_per_endpoint = msg.parallel_config.local_world_size or 1
        if devices_per_endpoint <= 0:
            return 0
        max_endpoints_by_device = msg.device_num // devices_per_endpoint
        return max(0, min(len(msg.business_port), max_endpoints_by_device))

    @staticmethod
    def _expected_dp_rank_count(instance: Instance) -> int:
        parallel_config = instance.parallel_config
        dp_size = getattr(parallel_config, "dp_size", 0) or 0
        return dp_size if isinstance(dp_size, int) and dp_size > 0 else 0

    def _uses_dp_rank_slots(self, msg: RegisterMsg, metadata: AssembleInstanceMetadata) -> bool:
        """Whether endpoint ids of this instance are DP ranks.

        Only single-node DP groups use ``Endpoint.id`` as the DP rank. Cross-node PCP
        (``nnodes > 1``) numbers endpoints as node indices, and single-endpoint mode is
        keyed per pod, so both keep the legacy count-based offset.
        """
        if not msg.enable_multi_endpoints:
            return False
        nnodes = metadata.nnodes if isinstance(metadata.nnodes, int) else 1
        return nnodes <= 1 and self._expected_dp_rank_count(metadata.instance) > 0

    def _allocate_endpoint_ids(self, msg: RegisterMsg, metadata: AssembleInstanceMetadata) -> list[int] | None:
        """Allocate the endpoint ids (DP ranks) for a registering pod.

        For DP groups the endpoint id is the DP rank, so ids are taken from the free
        slots in ``[0, dp_size)`` instead of being appended after the current endpoint
        count. A failed pod's endpoints stay in the roster until the assembler loop
        filters them; a count-based offset would then hand the replacement pod an
        out-of-range rank (e.g. a DP=2 instance assembled as ranks 1 and 2).

        Returns:
            The allocated ids, or None when no free rank slot is available. The caller
            rejects that registration so the NodeManager retries after the dead pod's
            endpoints are filtered.
        """
        endpoint_count = self._endpoint_count_for_pod(msg)
        if not self._uses_dp_rank_slots(msg, metadata):
            id_offset = metadata.instance.get_endpoints_num()
            return list(range(id_offset, id_offset + endpoint_count))

        expected = self._expected_dp_rank_count(metadata.instance)
        used_ids = metadata.instance.get_endpoint_ids()
        free_ranks = [rank for rank in range(expected) if rank not in used_ids]
        if len(free_ranks) < endpoint_count:
            return None
        return free_ranks[:endpoint_count]

    @staticmethod
    def _reported_kv_port(base: int | None, endpoint_id: int) -> int | None:
        """Absolute publish port for one DP rank.

        NodeManager reports the rank-0 base it will bind. Coordinator resolves
        ``base + dp_rank - endpoint_id``, so the value stored on an endpoint is
        ``base + endpoint_id``.
        """
        if base is None:
            return None
        port = base + endpoint_id
        if 1 <= port <= 65535:
            return port
        logger.warning("KV event port %s is outside 1-65535; leaving it unset", port)
        return None

    def _build_endpoints(
        self, msg: RegisterMsg, metadata: AssembleInstanceMetadata, endpoint_ids: list[int]
    ) -> dict[int, Endpoint]:
        if msg.enable_multi_endpoints:
            pod_endpoints = self._build_multi_endpoints(msg, endpoint_ids)
        else:
            pod_endpoints = self._build_single_endpoint(msg, endpoint_ids[0] if endpoint_ids else 0)

        return pod_endpoints

    def _build_single_endpoint(self, msg: RegisterMsg, id_offset: int) -> dict[int, Endpoint]:
        devices_per_endpoint = msg.parallel_config.local_world_size
        device_infos = self._build_device_infos(msg, 0, devices_per_endpoint, id_offset)

        logger.info("Building single endpoint for pod %s, %d devices per endpoint", msg.pod_ip, devices_per_endpoint)
        return {
            id_offset: Endpoint(
                id=id_offset,
                ip=msg.pod_ip,
                business_port=msg.business_port[0],
                bootstrap_port=msg.bootstrap_port,
                kv_events_port=self._reported_kv_port(msg.kv_events_port, id_offset),
                kv_replay_port=self._reported_kv_port(msg.kv_replay_port, id_offset),
                device_infos=device_infos,
            )
        }

    def _build_multi_endpoints(self, msg: RegisterMsg, endpoint_ids: list[int]) -> dict[int, Endpoint]:
        devices_per_endpoint = msg.parallel_config.local_world_size
        total_devices_needed = len(msg.business_port) * devices_per_endpoint
        total_devices_available = msg.device_num

        logger.info(
            "Building multi endpoints: %d ports, %d devices per endpoint, total needed: %d, available: %d",
            len(msg.business_port),
            devices_per_endpoint,
            total_devices_needed,
            total_devices_available,
        )

        if total_devices_needed > total_devices_available:
            logger.warning(
                "Not enough devices: need %d, have %d. Will use available devices.",
                total_devices_needed,
                total_devices_available,
            )
            max_endpoints = total_devices_available // devices_per_endpoint
            actual_ports = msg.business_port[:max_endpoints]
            logger.info("Will create %d endpoints instead of %d", max_endpoints, len(msg.business_port))
        else:
            actual_ports = msg.business_port

        pod_endpoints: dict[int, Endpoint] = {}
        for i, port in enumerate(actual_ports):
            start_idx = devices_per_endpoint * i
            end_idx = start_idx + devices_per_endpoint

            if end_idx > msg.device_num:
                logger.warning("Not enough devices for endpoint %d, skipping", i)
                break

            if i >= len(endpoint_ids):
                logger.warning("No allocated endpoint id for endpoint index %d, skipping", i)
                break
            endpoint_id = endpoint_ids[i]
            device_infos = self._build_device_infos(msg, start_idx, devices_per_endpoint, endpoint_id)
            pod_endpoints[endpoint_id] = Endpoint(
                id=endpoint_id,
                ip=msg.pod_ip,
                business_port=port,
                bootstrap_port=msg.bootstrap_port,
                kv_events_port=self._reported_kv_port(msg.kv_events_port, endpoint_id),
                kv_replay_port=self._reported_kv_port(msg.kv_replay_port, endpoint_id),
                device_infos=device_infos,
            )
        logger.debug("Built %d endpoints for pod %s", len(pod_endpoints), msg.pod_ip)
        return pod_endpoints

    def _join_or_reject_assembled(self, msg: RegisterMsg | ReregisterMsg) -> int:
        """Attach a replacement Pod to a still-ACTIVE scaled-down instance.

        Replacement join is only available when DP scale-up is enabled. With the
        switch off, an already assembled instance rejects every registration.
        A replacement must report the same ``ft_capability`` as the instance.
        Mixing engines with different FT capabilities is rejected the same way
        as a pod that joins while the instance is still assembling.
        """
        with self.config_lock:
            scale_up_enabled = self.enable_dp_scale_up
        if not scale_up_enabled:
            logger.info("Instance %s already registered, no need to register again.", msg.job_name)
            return -1

        instance = self._active_instance_by_job_name(msg.job_name)
        if instance is None:
            logger.info("Instance %s already registered, no need to register again.", msg.job_name)
            return -1

        if instance.has_external_agent():
            logger.warning(
                "Instance %s was adopted by an external launcher; rejecting native registration from pod %s",
                msg.job_name,
                msg.pod_ip,
            )
            return -1

        if instance.ft_capability != msg.ft_capability:
            logger.error(
                "Instance %s received inconsistent FT capability from pod %s: expected=%s, actual=%s",
                msg.job_name,
                msg.pod_ip,
                instance.ft_capability.model_dump(),
                msg.ft_capability.model_dump(),
            )
            return -1

        if instance.has_node_mgr(msg.pod_ip):
            logger.info("Pod %s already registered in node_managers, skip duplicate registration.", msg.pod_ip)
            return 0

        from motor.controller.fault_tolerance.engine_recovery.runtime import FtPhase, get_ft_runtime_store

        runtime = get_ft_runtime_store().get(instance.id)
        if runtime is None or runtime.get("phase") not in {
            FtPhase.SCALED_DOWN_RUNNING.value,
            FtPhase.POST_SCALE_CLEANUP.value,
            FtPhase.WARMING_UP.value,
        }:
            logger.info("Instance %s already registered, no need to register again.", msg.job_name)
            return -1

        missing_ranks = self._missing_dp_ranks(instance, runtime)
        slot_ranks = self._pick_replacement_rank_slot(msg, missing_ranks)
        if not slot_ranks:
            logger.info(
                "Instance %s: replacement pod %s cannot fill missing ranks %s (device_num=%s, ports=%s)",
                msg.job_name,
                msg.pod_ip,
                missing_ranks,
                getattr(msg, "device_num", None),
                len(self._replacement_business_ports(msg)),
            )
            return -1

        new_endpoints = self._build_replacement_endpoints(msg, slot_ranks)
        if not new_endpoints:
            logger.error(
                "Instance %s: failed to build endpoints for ranks %s on pod %s",
                msg.job_name,
                slot_ranks,
                msg.pod_ip,
            )
            return -1

        with self.lock:
            if instance.has_node_mgr(msg.pod_ip):
                logger.info("Pod %s already registered in node_managers, skip duplicate registration.", msg.pod_ip)
                return 0
            missing_ranks = self._missing_dp_ranks(instance, runtime)
            if any(rank not in missing_ranks for rank in slot_ranks):
                logger.info(
                    "Instance %s: ranks %s no longer missing when joining %s (missing=%s)",
                    msg.job_name,
                    slot_ranks,
                    msg.pod_ip,
                    missing_ranks,
                )
                return -1
            instance.add_endpoints(msg.pod_ip, new_endpoints)
            instance.add_node_mgr(msg.pod_ip, msg.nm_port, msg.device_num, pod_uid=msg.pod_uid)

        try:
            started = self._send_replacement_start_command(instance, msg, new_endpoints)
        except Exception as e:
            logger.error(
                "Replacement start raised for pod %s instance %s: %s",
                msg.pod_ip,
                msg.job_name,
                e,
            )
            started = False
        if started:
            logger.info(
                "Replacement pod %s joined instance %s(id:%d), ranks=%s",
                msg.pod_ip,
                msg.job_name,
                instance.id,
                sorted(new_endpoints),
            )
            InstanceManager().persist_topology("replacement pod %s joined" % msg.pod_ip)
            return 0

        with self.lock:
            instance.del_node_mgr(msg.pod_ip, msg.nm_port)
            instance.del_endpoints(msg.pod_ip)
        logger.error(
            "Failed to start replacement pod %s for instance %s, rolled back roster.",
            msg.pod_ip,
            msg.job_name,
        )
        return -1

    @staticmethod
    def _missing_dp_ranks(instance: Instance, runtime: dict) -> list[int]:
        original = list(runtime.get("original_dp_ranks") or [])
        if not original:
            parallel_config = getattr(instance, "parallel_config", None)
            dp_size = getattr(parallel_config, "dp_size", 0) or 0
            original = list(range(dp_size)) if isinstance(dp_size, int) and dp_size > 0 else []
        registered = {nm.pod_ip for nm in instance.get_node_managers()}
        present = {
            endpoint.id for endpoint in instance.get_all_endpoints(include_headless=True) if endpoint.ip in registered
        }
        return sorted(set(original) - present)

    @staticmethod
    def _replacement_business_ports(msg: RegisterMsg | ReregisterMsg) -> list[str]:
        """Ports for a replacement pod.

        ``RegisterMsg`` carries ``business_port``. ``ReregisterMsg`` does not;
        each carried endpoint already has its own port.
        """
        explicit = getattr(msg, "business_port", None) or []
        if explicit:
            return [str(port) for port in explicit]
        return [str(endpoint.business_port) for endpoint in (getattr(msg, "endpoints", None) or [])]

    @staticmethod
    def _pick_replacement_rank_slot(msg: RegisterMsg | ReregisterMsg, missing_ranks: list[int]) -> list[int]:
        if not missing_ranks:
            return []
        devices_per_rank = getattr(getattr(msg, "parallel_config", None), "local_world_size", 1) or 1
        ports = InstanceAssembler._replacement_business_ports(msg)
        device_num = int(getattr(msg, "device_num", 0) or 0)
        if device_num < devices_per_rank:
            return []
        max_ranks_by_device = device_num // devices_per_rank
        max_ranks_by_ports = len(ports) if ports else max_ranks_by_device
        capacity = min(max_ranks_by_device, max_ranks_by_ports)
        if capacity <= 0:
            return []
        slot = missing_ranks[:capacity]
        if device_num < len(slot) * devices_per_rank:
            return []
        if ports and len(ports) < len(slot):
            return []
        return slot

    def _build_replacement_endpoints(
        self, msg: RegisterMsg | ReregisterMsg, rank_ids: list[int]
    ) -> dict[int, Endpoint]:
        rank_ids = sorted(rank_ids)
        devices_per_rank = getattr(msg.parallel_config, "local_world_size", 1) or 1

        if isinstance(msg, ReregisterMsg):
            carried = list(getattr(msg, "endpoints", None) or [])
            if len(carried) < len(rank_ids):
                logger.error(
                    "replacement pod %s reregistered %d endpoints but needs %d for ranks %s",
                    msg.pod_ip,
                    len(carried),
                    len(rank_ids),
                    rank_ids,
                )
                return {}
            built: dict[int, Endpoint] = {}
            for idx, rank_id in enumerate(rank_ids):
                src = carried[idx]
                built[rank_id] = src.model_copy(
                    update={
                        "id": rank_id,
                        "ip": msg.pod_ip,
                        "status": EndpointStatus.INITIAL,
                        "hb_timestamp": 0,
                    }
                )
            return built

        ports = self._replacement_business_ports(msg)
        if len(ports) < len(rank_ids):
            logger.error(
                "replacement pod %s has %d business ports but needs %d for ranks %s",
                msg.pod_ip,
                len(ports),
                len(rank_ids),
                rank_ids,
            )
            return {}

        built = {}
        for idx, rank_id in enumerate(rank_ids):
            start_idx = devices_per_rank * idx
            device_infos = self._build_device_infos(msg, start_idx, devices_per_rank, rank_id)
            if not device_infos:
                device_infos = [
                    DeviceInfo(device_id=str(start_idx + j), rank_id=str(rank_id * devices_per_rank + j))
                    for j in range(devices_per_rank)
                    if start_idx + j < int(getattr(msg, "device_num", 0) or 0)
                ]
            built[rank_id] = Endpoint(
                id=rank_id,
                ip=msg.pod_ip,
                business_port=ports[idx],
                bootstrap_port=getattr(msg, "bootstrap_port", None),
                device_infos=device_infos,
                status=EndpointStatus.INITIAL,
            )
        return built

    @staticmethod
    def _active_instance_by_job_name(job_name: str) -> Instance | None:
        current_id: int | None = None
        for candidate in InstanceManager().get_instances({InsStatus.ACTIVE}):
            if candidate.job_name != job_name:
                continue
            if current_id is None or candidate.id >= current_id:
                current_id = candidate.id
        if current_id is None:
            return None
        return InstanceManager().get_instance(current_id)

    def _send_replacement_start_command(
        self,
        instance: Instance,
        msg: RegisterMsg | ReregisterMsg,
        endpoints: dict[int, Endpoint],
    ) -> bool:
        """Start replacement engines only; survivors expand via /scale_elastic_ep.

        Joiners often occupy 0..N-1. Master must be the lowest-rank endpoint on a
        *survivor* pod. Including this pod's ranks makes the handshake target the
        joiner itself (nnodes=1) and scale-up never joins the surviving group.
        Same-round joiners are INITIAL; if any non-INITIAL endpoint exists, drop
        INITIAL so min(id) stays on the live group. Otherwise keep the previous
        "all other pods" list. When card-level scale-up is on, prefer the
        scale-down recorded DP master so later joiners/rounds do not re-elect.
        """
        from motor.controller.fault_tolerance.engine_recovery.runtime import get_ft_runtime_store

        pod_ip = msg.pod_ip
        node_mgr = next((nm for nm in instance.get_node_managers() if nm.pod_ip == pod_ip), None)
        if node_mgr is None:
            return False

        master_dp_ip = None
        master_rank = None
        if self.enable_dp_scale_up:
            recorded = get_ft_runtime_store().get(instance.id) or {}
            recorded_ip = recorded.get("dp_master_ip")
            recorded_rank = recorded.get("dp_master_rank")
            if recorded_ip and instance.has_node_mgr(recorded_ip):
                master_dp_ip = recorded_ip
                master_rank = recorded_rank

        if master_dp_ip is None:
            other_eps = []
            for nm in instance.get_node_managers():
                if nm.pod_ip == pod_ip:
                    continue
                other_eps.extend(instance.get_endpoints(nm.pod_ip).values())
            live_eps = [ep for ep in other_eps if ep.status != EndpointStatus.INITIAL]
            survivor_eps = live_eps or other_eps
            if not survivor_eps:
                logger.error(
                    "Replacement start aborted: no survivor endpoints for joiner pod %s ranks=%s",
                    pod_ip,
                    sorted(endpoints),
                )
                return False
            master_ep = min(survivor_eps, key=lambda ep: ep.id)
            master_dp_ip = master_ep.ip
            master_rank = master_ep.id
        logger.info(
            "Replacement start master_dp_ip=%s (rank=%s) for pod %s joining ranks=%s",
            master_dp_ip,
            master_rank,
            pod_ip,
            sorted(endpoints),
        )
        ep_ids = sorted(endpoints)
        node_rank = (min(ep_ids) // len(ep_ids)) if ep_ids else 0
        start_cmd_msg = StartCmdMsg(
            job_name=instance.job_name,
            role=instance.role,
            instance_id=instance.id,
            endpoints=list(endpoints.values()),
            master_dp_ip=master_dp_ip,
            node_rank=node_rank,
            # Joiner / warmup Pod for elastic scale-up: engine starts in
            # VLLM_ELASTIC_EP_SCALE_UP_LAUNCH mode until /scale_elastic_ep + resume.
            extra_env={"VLLM_ELASTIC_EP_SCALE_UP_LAUNCH": "1"},
        )
        return NodeManagerApiClient.send_start_command(node_mgr, start_cmd_msg)

    def _build_device_infos(
        self, msg: RegisterMsg, start_idx: int, devices_per_endpoint: int, endpoint_id: int
    ) -> list[DeviceInfo]:
        # Physical ids are the launch-order truth; registrations without them
        # fall back to synthesized local ids.
        physical_ids = msg.physical_device_ids[start_idx : start_idx + devices_per_endpoint]
        if physical_ids:
            return [
                DeviceInfo(
                    device_id=device_id,
                    rank_id=str(endpoint_id * devices_per_endpoint + offset),
                )
                for offset, device_id in enumerate(physical_ids)
            ]

        device_infos = []
        for j in range(devices_per_endpoint):
            device_idx = start_idx + j
            if device_idx < msg.device_num:
                global_rank_id = endpoint_id * devices_per_endpoint + j
                physical_id = msg.physical_device_ids[device_idx] if msg.physical_device_ids else str(device_idx)
                device_infos.append(DeviceInfo(device_id=physical_id, rank_id=str(global_rank_id)))
        return device_infos

    def _start_commmand_sender(self) -> None:
        while not self.stop_event.is_set():
            with self.lock:
                job_names = list(self.instances.keys())

            with self.config_lock:
                max_retry_times = self.send_cmd_retry_times

            state_changed = False
            for job_name in job_names:
                with self.lock:
                    if job_name not in self.instances:
                        continue
                    metadata = self.instances[job_name]
                    with metadata.lock:
                        if metadata.register_status != RegisterStatus.ASSEMBLED:
                            continue

                if self._send_start_command(metadata):
                    if not metadata.is_reregister and self.instance_circuit_breaker.enable_instance_circuit_breaker:
                        self.instance_circuit_breaker.record_instance_start(metadata.instance)
                    logger.info("Start command sent for instance %s successfully.", job_name)
                    with self.lock:
                        self.instances.pop(job_name, None)
                    # Persist data on state change (instance removed after successful start command)
                    state_changed = True
                else:
                    retry_times = metadata.start_command_send_times + 1
                    if retry_times < max_retry_times:
                        logger.warning(
                            "Failed to send start command to instance %s with (%d/%d) times.",
                            job_name,
                            retry_times,
                            max_retry_times,
                        )
                        metadata.start_command_send_times = retry_times
                        # Persist data on state change (retry count updated)
                        state_changed = True
                    else:
                        logger.error(
                            "Failed to send start command to instance %s with (%d/%d) times, abort it.",
                            job_name,
                            retry_times,
                            max_retry_times,
                        )
                        with self.lock:
                            self.instances.pop(job_name, None)
                        # Persist data on state change (instance removed after max retries)
                        state_changed = True

            with self.config_lock:
                enable_persistence = self.etcd_config.enable_etcd_persistence
                sleep_interval = self.instance_assembler_cmd_send_internal

            # Persist data if any state changes occurred and persistence is enabled
            if state_changed and enable_persistence and not self.persist_data():
                logger.warning("Failed to persist instance assembler data to ETCD after sending start command")

            with self.work_condition:
                self.work_condition.wait(timeout=sleep_interval)

    def _send_start_command(self, metadata: AssembleInstanceMetadata) -> bool:
        is_succeed = True

        # Whole-instance start (cold start or reconfig): engines re-elect from
        # rank 0 / snapshot is_master. Drop any scale-down recorded DP master.
        if self.enable_dp_scale_up:
            from motor.controller.fault_tolerance.engine_recovery.runtime import get_ft_runtime_store

            get_ft_runtime_store().clear_dp_master(metadata.instance.id)

        # If current is snapshot restored instance, Master DP IP = registered node with is_master=True
        master_dp_ip = metadata.snapshot_dp_master_ip
        node_managers = metadata.instance.get_node_managers()
        if master_dp_ip:
            logger.info(
                "Using snapshot_dp_master_ip=%s as master_dp_ip for instance %s",
                master_dp_ip,
                metadata.instance.job_name,
            )
        else:
            # Cold start / reconfiguration: the DP master is the pod owning rank 0.
            # Registration order is not a valid proxy for the rank: after a rescheduled
            # pod is filtered, the replacement takes the freed rank while an earlier
            # replacement may already be registered.
            master_endpoint = min(
                metadata.instance.get_all_endpoints(include_headless=False),
                key=lambda endpoint: endpoint.id,
                default=None,
            )
            if master_endpoint is not None:
                master_dp_ip = master_endpoint.ip
            elif node_managers:
                logger.warning(
                    "Instance %s has no visible endpoint, falling back to first registered node %s as master_dp_ip",
                    metadata.instance.job_name,
                    node_managers[0].pod_ip,
                )
                master_dp_ip = node_managers[0].pod_ip

        if not master_dp_ip:
            logger.error("Failed to find master DP address for instance %s", metadata.instance.job_name)
            return False

        d2d_enabled = self._is_d2d_enabled_for_role(metadata.instance.role)

        # Cross-node PCP: node_rank within the PCP group = registration_index % nnodes.
        # Single-node DP: node_rank is the pod's DP rank (lowest endpoint id), so the pod
        # owning endpoint 0 is the only one a NodeManager may treat as the master.
        # Re-registration not handled here — _start_commmand_sender skips re-registered instances.
        nnodes = metadata.nnodes
        sent = 0
        for index, node_mgr in enumerate(node_managers):
            endpoints = metadata.instance.get_endpoints(node_mgr.pod_ip)
            if not endpoints:
                logger.error(
                    "Skip start command for instance %s node %s: no endpoints registered",
                    metadata.instance.job_name,
                    node_mgr.pod_ip,
                )
                continue

            d2d_peer_ips = None
            if d2d_enabled:
                endpoint_list = list(endpoints.values())
                d2d_peer_ips = self._collect_d2d_peer_ips(metadata, endpoint_list)
                if d2d_peer_ips:
                    logger.info(
                        "Collected D2D peer IPs for instance %s node %s: %s",
                        metadata.instance.job_name,
                        node_mgr.pod_ip,
                        d2d_peer_ips,
                    )

            if nnodes > 1:
                node_rank = index % nnodes
            else:
                node_rank = min(endpoint.id for endpoint in endpoints.values())

            start_cmd_msg = StartCmdMsg(
                job_name=metadata.instance.job_name,
                role=metadata.instance.role,
                instance_id=metadata.instance.id,
                endpoints=list(endpoints.values()),
                master_dp_ip=master_dp_ip,
                d2d_peer_ips=d2d_peer_ips,
                node_rank=node_rank,
            )

            ok = NodeManagerApiClient.send_start_command(node_mgr, start_cmd_msg)
            if not ok:
                logger.error(
                    "Failed to send start command for instance %s to node %s (node_rank=%s)",
                    metadata.instance.job_name,
                    node_mgr.pod_ip,
                    start_cmd_msg.node_rank,
                )
            is_succeed = ok and is_succeed
            sent += 1

        if sent == 0:
            logger.error(
                "No start command sent for instance %s: node_managers=%d have no endpoints",
                metadata.instance.job_name,
                len(node_managers),
            )
            return False
        # Cross-node PP/PCP requires every registered node manager to receive start;
        # a partial send would leave a missing stage that never retries.
        if nnodes > 1 and sent < len(node_managers):
            logger.error(
                "Incomplete start for instance %s: sent=%d/%d node managers "
                "(nnodes=%d); refusing partial cross-node start",
                metadata.instance.job_name,
                sent,
                len(node_managers),
                nnodes,
            )
            return False
        return is_succeed

    _D2D_SOURCE_SENTINEL = "auto"

    _ROLE_TO_SECTION_KEY = {
        PDRole.ROLE_E: "motor_engine_encode_config",
        PDRole.ROLE_P: "motor_engine_prefill_config",
        PDRole.ROLE_D: "motor_engine_decode_config",
        PDRole.ROLE_U: "motor_engine_union_config",
    }

    def _is_d2d_enabled_for_role(self, role: PDRole) -> bool:
        """Check if D2D is enabled by reading engine_config via resolver.

        Result is cached per role since the engine config does not change
        across individual _send_start_command calls.
        """
        if role in self._d2d_enabled_cache:
            cached = self._d2d_enabled_cache[role]
            logger.info("D2D for role %s: using cached value %s", role, cached)
            return cached
        config_path = self._user_config_path
        if not config_path:
            logger.warning("D2D check skipped for role %s: no user_config_path", role)
            enabled = False
        else:
            section_key = self._ROLE_TO_SECTION_KEY.get(role, "motor_engine_union_config")
            logger.info("Checking D2D for role=%s section=%s config=%s", role, section_key, config_path)
            try:
                resolver = BaseConfigResolver.load_section(config_path, section_key)
                d2d = resolver.get_d2d_config()
                if d2d is None:
                    logger.info("D2D not enabled for role %s: model_loader_extra_config not found or invalid", role)
                    enabled = False
                elif d2d.get("source") != self._D2D_SOURCE_SENTINEL:
                    logger.info(
                        "D2D not enabled for role %s: source=%s (expected '%s')",
                        role,
                        d2d.get("source"),
                        self._D2D_SOURCE_SENTINEL,
                    )
                    enabled = False
                elif d2d.get("listen_port") is None:
                    logger.warning(
                        "D2D SOURCE is 'auto' but LISTEN_PORT is not configured, D2D disabled for role %s", role
                    )
                    enabled = False
                else:
                    logger.info("D2D enabled for role %s: listen_port=%s", role, d2d.get("listen_port"))
                    enabled = True
            except Exception as e:
                logger.warning("Failed to check D2D status for role %s: %s", role, e)
                enabled = False
        self._d2d_enabled_cache[role] = enabled
        return enabled

    def _collect_d2d_peer_ips(
        self, metadata: AssembleInstanceMetadata, endpoint_list: list[Endpoint]
    ) -> list[str] | None:
        """Collect D2D peer entries for engines on one pod.

        Returns encoded endpoint.id:ip list (e.g. ["0:10.0.0.1", "1:10.0.0.3"]) so NM can
        route each entry to the matching engine. Port/device binding is in vllm_config.
        """
        if not endpoint_list:
            return None

        ep_ids = {ep.id for ep in endpoint_list}
        role = metadata.instance.role
        own_job_name = metadata.instance.job_name

        grouped: dict[int, set[str]] = {ep_id: set() for ep_id in ep_ids}
        for inst in InstanceManager().get_instances({InsStatus.ACTIVE}):
            if inst.role != role or inst.job_name == own_job_name:
                continue
            for ep in inst.get_all_endpoints(include_headless=True):
                if ep.id in ep_ids:
                    grouped[ep.id].add(ep.ip)

        encoded: list[str] = []
        for ep in endpoint_list:
            for ip in grouped.get(ep.id, set()):
                encoded.append(f"{ep.id}:{ip}")

        return encoded if encoded else None

    def _instances_assembler_loop(self) -> None:
        # Check all instances in assembling, if one instance is ready,
        # notify relative node manager to start inference engine and
        # handle this instance to instance manager.
        while not self.stop_event.is_set():
            with self.lock:
                keys = list(self.instances.keys())

            logger.debug("Assembling instance... remain %d instances.", len(keys))
            for job_name in keys:
                with self.lock:
                    if job_name not in self.instances:
                        logger.warning("Instance %s is not exist!", job_name)
                        continue
                    metadata = self.instances[job_name]
                    with metadata.lock:
                        if metadata.register_status == RegisterStatus.ASSEMBLED:
                            logger.info("Instance %s is already assembled!", job_name)
                            continue

                self._assemble_instance(metadata)

            with self.config_lock:
                check_interval = self.instance_assembler_check_interval
            with self.work_condition:
                self.work_condition.wait(timeout=check_interval)

    def _assemble_instance(self, metadata: AssembleInstanceMetadata) -> None:
        job_name = metadata.instance.job_name
        logger.debug("Assembling instance %s(id:%d)...", job_name, metadata.instance.id)
        need_persist = False

        # Filter abnormal endpoints before assembling
        self._filter_abnormal_endpoints(metadata)
        # Drop stale snapshot master: if the recorded is_master node was killed
        # (filtered out above), never dispatch a dead pod as master_dp_ip.
        # Cold start never sets this field, so the lock-free guard makes this a no-op there.
        if metadata.snapshot_dp_master_ip:
            with metadata.lock:
                if metadata.snapshot_dp_master_ip and not metadata.instance.has_node_mgr(
                    metadata.snapshot_dp_master_ip
                ):
                    logger.warning(
                        "Clearing stale snapshot_dp_master_ip=%s for instance %s: node manager no longer registered",
                        metadata.snapshot_dp_master_ip,
                        job_name,
                    )
                    metadata.snapshot_dp_master_ip = None
        # Cross-node PCP: when nnodes > 1, each DP group needs nnodes nodes.
        # Total expected nodes = dp_size * nnodes (multi-endpoint) or world_size / device_num (single).
        nnodes = metadata.nnodes
        if isinstance(nnodes, int) and nnodes > 1:
            if metadata.instance.enable_multi_endpoints:
                dp_size = metadata.instance.parallel_config.dp_size if metadata.instance.parallel_config else 1
                expected_nodes = dp_size * nnodes
            else:
                expected_nodes = metadata.instance._get_expected_endpoint_count()
            is_ready = metadata.instance.get_node_managers_num() >= expected_nodes
            logger.debug(
                "Cross-node PCP readiness: %d/%d node managers registered (dp=%d, nnodes=%d)",
                metadata.instance.get_node_managers_num(),
                expected_nodes,
                metadata.instance.parallel_config.dp_size if metadata.instance.parallel_config else 1,
                nnodes,
            )
        else:
            is_ready = metadata.instance.is_endpoints_enough()

        if is_ready:
            # Cross-node PCP: mark slave endpoints as headless (original registration only).
            # Re-registration endpoints already have headless set during reregister().
            if isinstance(nnodes, int) and nnodes > 1 and not metadata.is_reregister:
                node_managers = metadata.instance.get_node_managers()
                for rank, node_mgr in enumerate(node_managers):
                    if rank % nnodes == 0:
                        continue
                    pod_endpoints = metadata.instance.get_endpoints(node_mgr.pod_ip)
                    for endpoint in pod_endpoints.values():
                        endpoint.headless = True
                    logger.info(
                        "Marked %d endpoint(s) as headless for slave node %s (node_rank=%d)",
                        len(pod_endpoints),
                        node_mgr.pod_ip,
                        rank,
                    )
                # Bump version to invalidate get_all_endpoints() cache after headless changes
                metadata.instance.invalidate_endpoints_cache()

            if (
                isinstance(nnodes, int)
                and nnodes > 1
                and not metadata.instance.get_all_endpoints(include_headless=False)
            ):
                logger.error(
                    "Instance %s has no routable endpoint after assembly (nnodes=%d, node managers=%d); "
                    "every pod reported a non-zero node_rank",
                    job_name,
                    nnodes,
                    metadata.instance.get_node_managers_num(),
                )
                with self.lock:
                    self.instances.pop(job_name, None)
                need_persist = True
            else:
                # All endpoints are healthy, assemble successfully
                with metadata.lock:
                    metadata.register_status = RegisterStatus.ASSEMBLED
                    if metadata.is_reregister:
                        # Reregister instance, just handle it to instance manager.
                        InstanceManager().add_instance(metadata.instance)
                        with self.lock:
                            self.instances.pop(job_name, None)
                        need_persist = True
                    else:
                        # Only new registered instance need to send start command
                        # Keep it in instances with ASSEMBLED status for _start_commmand_sender to handle
                        InstanceManager().add_instance(metadata.instance)
                        # No need to persist for new registration until start command is sent

                # Wake the start-command sender — an instance is now ASSEMBLED
                with self.work_condition:
                    self.work_condition.notify_all()
        else:
            # Assembling... check if this instance registration is timeout.
            # A live re-adoption counts as contact: agents retry every few seconds
            # while a peer Pod is still starting, so the timeout must follow the
            # latest accepted request, not only the first one.
            with self.config_lock:
                assemble_timeout = self.instance_assemble_timeout
            with metadata.lock:
                last_contact = max(metadata.register_timestamp, metadata.last_seen_timestamp)
                if time.time() - last_contact > assemble_timeout:
                    with self.lock:
                        self.instances.pop(job_name, None)
                    need_persist = True
                    logger.warning("Instance %s registration timed out and removed.", job_name)

        # Persist data on state change
        with self.config_lock:
            enable_persistence = self.etcd_config.enable_etcd_persistence
        if need_persist and enable_persistence and not self.persist_data():
            logger.warning("Failed to persist instance assembler data to ETCD")

    def _filter_abnormal_endpoints(self, metadata: AssembleInstanceMetadata) -> None:
        """
        Filter abnormal endpoints by checking node managers status.
        Remove any abnormal endpoints found during the check.
        """
        instance = metadata.instance
        node_managers = instance.get_node_managers()
        if not node_managers:
            logger.warning(
                "No node managers found for instance %s(id:%d), cannot filter endpoints", instance.job_name, instance.id
            )
            return

        for node_mgr in node_managers:
            if not self._is_node_manager_alive(node_mgr, instance):
                instance.del_endpoints(node_mgr.pod_ip)
                instance.del_node_mgr(node_mgr.pod_ip, node_mgr.port)

        logger.info("Endpoint filtering completed for instance %s(id:%d)", instance.job_name, instance.id)

    def _is_node_manager_alive(self, node_mgr, instance: Instance) -> bool:
        """Check if a node manager is alive for instance"""
        try:
            _ = NodeManagerApiClient.query_status(node_mgr)
            # Only check if node manager is reachable and responsive, not endpoint status
            logger.debug(
                "Node manager %s:%s is reachable for instance %s(id:%d)",
                node_mgr.pod_ip,
                node_mgr.port,
                instance.job_name,
                instance.id,
            )
            return True
        except Exception as e:
            logger.warning(
                "Node manager %s:%s is not alive for instance %s(id:%d): %s",
                node_mgr.pod_ip,
                node_mgr.port,
                instance.job_name,
                instance.id,
                e,
            )
            return False

    def _get_next_version(self) -> int:
        """Get next data version for persistence"""
        with self._version_lock:
            self._data_version += 1
            return self._data_version

    def get_instance_circuit_breaker(self) -> InstanceCircuitBreaker:
        return self.instance_circuit_breaker
