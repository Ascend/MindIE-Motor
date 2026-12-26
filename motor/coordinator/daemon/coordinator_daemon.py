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
CoordinatorDaemon: unified process management for Mgmt, Obs, Infer.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
from tempfile import TemporaryDirectory

from motor.config.coordinator import (
    CoordinatorConfig,
    ROLE_HEARTBEAT_INTERVAL_SEC,
    ROLE_HEARTBEAT_STALE_SEC,
    ROLE_SHM_ISOLATED,
    ROLE_SHM_MASTER,
    ROLE_SHM_NAME,
    ROLE_SHM_STANDBY,
)
from motor.coordinator.daemon.subprocess_supervisor import SubprocessSupervisor
from motor.coordinator.process.base import BaseProcessManager, SupportsSpawnContext
from motor.coordinator.process.connection_drain import DRAIN_DIRECTORY_ENV
from motor.coordinator.process.constants import (
    PROCESS_KEY_INFERENCE,
    PROCESS_KEY_MGMT,
    PROCESS_KEY_OBS,
    STOP_ORDER,
)
from motor.coordinator.process.inference_manager import (
    InferenceProcessManager,
    create_shared_socket,
)
from motor.coordinator.process.mgmt_manager import MgmtProcessManager
from motor.coordinator.process.obs_manager import ObsProcessManager
from motor.coordinator.daemon.role_shm_holder import RoleShmHolder
from motor.common.standby.standby_manager import COORDINATOR_REPORT_EVENT_KEY, StandbyManager
from motor.common.logger import get_logger

logger = get_logger(__name__)


class CoordinatorDaemon:
    """Coordinator daemon: starts and monitors Mgmt / Obs / Infer processes.

    Mgmt and Obs run on both master and standby (Mgmt binds ROUTER/PUB and creates SHM).
    With master/standby enabled: only Infer is started on master and stopped on standby
    (on_become_master / on_become_standby). Role shm is created by Daemon; role byte is written
    in on_role_changed callback so StandbyManager stays shm-agnostic (controller does not use shm).
    """

    def __init__(self, config: CoordinatorConfig, management_socket: socket.socket | None = None):
        self.config = config
        self._management_socket = management_socket
        self._process_managers: dict[str, BaseProcessManager] = {}
        self._supervisor: SubprocessSupervisor | None = None
        self._standby_manager: StandbyManager | None = None
        self._role_shm_holder: RoleShmHolder | None = None
        self._stop_event = asyncio.Event()

    async def run(self) -> None:
        """Run the daemon with a private, generation-scoped Worker drain directory."""
        with TemporaryDirectory(prefix="motor-coordinator-drain-") as directory:
            previous = os.environ.get(DRAIN_DIRECTORY_ENV)
            os.environ[DRAIN_DIRECTORY_ENV] = directory
            try:
                await self._run()
            finally:
                if previous is None:
                    os.environ.pop(DRAIN_DIRECTORY_ENV, None)
                else:
                    os.environ[DRAIN_DIRECTORY_ENV] = previous

    async def _run(self) -> None:
        """Daemon main loop."""
        try:
            await self._run_until_stopped()
        finally:
            self._stop_all_processes()
            if self._standby_manager is not None:
                self._standby_manager.stop()
                logger.info("Standby manager stopped")
            if self._role_shm_holder is not None:
                self._role_shm_holder.stop()
                self._role_shm_holder = None

    async def _run_until_stopped(self) -> None:
        if self.config.standby_config.enable_master_standby:
            from motor.coordinator.api_client.controller_api_client import (
                ControllerApiClient,
            )

            ControllerApiClient.start_discovery()
        self._initialize_process_managers()

        # Inject daemon PID into any process manager that supports spawn context (e.g. Mgmt for orphan detection).
        # When Daemon is PID 1, ppid check is unreliable; Mgmt also uses role shm heartbeat.
        daemon_pid = os.getpid()
        for key, mgr in self._process_managers.items():
            if isinstance(mgr, SupportsSpawnContext):
                mgr.set_daemon_pid(daemon_pid)
                logger.debug("[Daemon] set_daemon_pid=%s for %s", daemon_pid, key)

        sc = self.config.standby_config
        need_shm = sc.enable_master_standby or ROLE_HEARTBEAT_INTERVAL_SEC > 0
        if need_shm:
            # When master/standby is enabled, initial role must be standby (0) so Mgmt does
            # not report master before etcd lock is acquired. See coordinator-master-standby-ipc-analysis.md.
            self._role_shm_holder = RoleShmHolder(
                ROLE_SHM_NAME,
                ROLE_HEARTBEAT_INTERVAL_SEC,
                stale_sec=ROLE_HEARTBEAT_STALE_SEC,
                initial_role_master=not sc.enable_master_standby,
            )
            if not self._role_shm_holder.start():
                self._role_shm_holder = None
            elif self.config.standby_config.enable_master_standby:
                # Initial role standby so Mgmt does not report master until etcd lock is acquired.
                self._write_role_shm_byte(ROLE_SHM_STANDBY)

        # Mgmt first so ROUTER/PUB/SHM exist before Obs/Infer connect.
        # Keep InferenceWorkers up on standby so promotion can go Ready quickly.
        # Standby readiness stays 0/1; only master is 1/1.
        self._start_processes([PROCESS_KEY_MGMT, PROCESS_KEY_OBS, PROCESS_KEY_INFERENCE])

        if self.config.standby_config.enable_master_standby:
            # Deployed config still has ttl=15 / interval=5. That is the 30s flake:
            # old master is 503'd out before the standby can take the lock, so
            # kube-proxy has no Ready endpoint when the client fires.
            sc = self.config.standby_config
            if sc.master_lock_ttl > 8:
                logger.warning(
                    "Coordinator master_lock_ttl=%ss is too long for 30s recovery; using 8s",
                    sc.master_lock_ttl,
                )
                sc.master_lock_ttl = 8
            sc.master_standby_check_interval = min(sc.master_standby_check_interval, 2)
            self._standby_manager = StandbyManager(self.config)
            self._standby_manager.start(
                on_become_master=self._on_become_master,
                on_become_standby=self._on_become_standby,
                report_event_key=COORDINATOR_REPORT_EVENT_KEY,
                on_lock_unhealthy=self._on_master_lock_unhealthy,
                on_lock_healthy=self._on_master_lock_healthy,
            )
            get_supervised_keys = self._get_supervised_keys
        else:
            get_supervised_keys = None

        self._supervisor = SubprocessSupervisor(
            self._process_managers,
            get_supervised_keys=get_supervised_keys,
            required_process=PROCESS_KEY_MGMT if self._management_socket is not None else None,
        )

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(
                    sig,
                    self._on_stop_signal,
                )
            except (ValueError, OSError):
                logger.warning("Cannot add signal handler for %s", sig)

        await self._supervisor.run(self._stop_event)

    def _on_become_master(self, should_report_event: bool = False) -> None:
        """Called when this node becomes master: write role shm (if any), then start Inference only."""
        if self._role_shm_holder is not None:
            self._write_role_shm_byte(ROLE_SHM_MASTER)
        self._start_processes([PROCESS_KEY_INFERENCE])
        logger.info("_on_become_master")
        if should_report_event:
            self._report_coordinator_to_slave_event()

    def _on_become_standby(self) -> None:
        """Called when this node becomes standby: write role shm (if any), then stop Inference only."""
        if self._role_shm_holder is not None:
            self._write_role_shm_byte(ROLE_SHM_STANDBY)
        self._stop_all_processes(exclude_processes={PROCESS_KEY_MGMT, PROCESS_KEY_OBS})

    def _on_master_lock_unhealthy(self) -> None:
        """First renew miss: fail readiness now as an early Service-removal signal.

        Do not exit yet — a single transient miss may recover on the retry. If the
        renew ultimately fails, _on_become_standby exits the process.
        """
        if self._role_shm_holder is not None:
            self._write_role_shm_byte(ROLE_SHM_ISOLATED)
        logger.warning("Master lock renew missed; marking Coordinator not ready")

    def _on_master_lock_healthy(self) -> None:
        """etcd renew recovered before the lock was given up."""
        if self._role_shm_holder is not None:
            self._write_role_shm_byte(ROLE_SHM_MASTER)
        logger.info("Master lock renew recovered; marking Coordinator ready")

    def _report_coordinator_to_slave_event(self) -> None:
        """Report coordinator master-to-slave event to controller observability."""
        from motor.common.alarm.master_to_slave_event import (
            MasterToSlaveComponent,
            MasterToSlaveEvent,
            MasterToSlaveReason,
        )
        from motor.coordinator.api_client.controller_api_client import (
            ControllerApiClient,
        )

        event = MasterToSlaveEvent(
            component=MasterToSlaveComponent.COORDINATOR,
            reason_id=MasterToSlaveReason.MASTER_COMPONENT_EXCEPTION,
        )
        ControllerApiClient.report_alarms(event.model_dump(mode="json"))

    def _initialize_process_managers(self) -> None:
        """Initialize Mgmt / Obs / Infer process managers."""
        self._process_managers[PROCESS_KEY_MGMT] = MgmtProcessManager(self.config, self._management_socket)

        self._process_managers[PROCESS_KEY_OBS] = ObsProcessManager(self.config)

        host = self.config.api_config.coordinator_api_host
        port = self.config.api_config.coordinator_api_infer_port
        sock = create_shared_socket(host, port)
        if sock is not None:
            bound_port = int(sock.getsockname()[1])
            # Do not keep a parent listen fd in the SO_REUSEPORT group: it never
            # accept()s, so a fraction of SYNs would sit in a dead queue.
            try:
                sock.close()
            except Exception as e:
                logger.warning("Ignored error closing parent infer probe socket: %s", e)
            num_workers = self.config.inference_workers_config.num_workers
            self._process_managers[PROCESS_KEY_INFERENCE] = InferenceProcessManager(
                self.config, (host, bound_port), None, num_workers
            )
        else:
            if self._management_socket is not None:
                raise RuntimeError(f"Cannot bind inference socket at {host}:{port}")
            logger.warning("Shared socket not available, inference workers disabled")

    def _start_processes(self, names: list[str]) -> None:
        """Start given process managers in order."""
        for name in names:
            mgr = self._process_managers.get(name)
            if mgr is None:
                continue
            logger.info("Starting %s...", name)
            try:
                started = mgr.start()
                if not started:
                    logger.error("Failed to start %s", name)
                    continue
                logger.info("%s started successfully", name)
            except Exception as e:
                logger.error("Error starting %s: %s", name, e, exc_info=True)
                continue

    def _stop_all_processes(self, exclude_processes: set[str] | None = None) -> None:
        """Stop in order: Infer -> Obs -> Mgmt. Skip specified processes when exclude is set."""
        exclude = exclude_processes or set()
        for name in STOP_ORDER:
            if name in exclude:
                logger.info("Skipping %s (excluded)", name)
                continue
            mgr = self._process_managers.get(name)
            if mgr is not None and hasattr(mgr, "stop"):
                logger.info("Stopping %s...", name)
                try:
                    mgr.stop()
                except Exception as e:
                    logger.error("Error stopping %s: %s", name, e)
        logger.info("All processes stopped")

    def _on_stop_signal(self) -> None:
        """Handle SIGTERM/SIGINT."""
        logger.info("Received stop signal")
        self._stop_event.set()

    def _write_role_shm_byte(self, byte_val: int) -> None:
        """Write role byte to shm for Mgmt readiness. No-op if no holder."""
        if self._role_shm_holder is None:
            return
        shm = self._role_shm_holder.get_shm()
        if shm is None:
            return
        try:
            shm.buf[0] = byte_val
            logger.debug("[Daemon] Role shm written: byte=%s", byte_val)
        except Exception as e:
            logger.warning("Failed to write role shm: %s", e)

    def _get_supervised_keys(self) -> set[str]:
        """Return process keys to supervise this round"""
        if not self.config.standby_config.enable_master_standby:
            return set(self._process_managers)
        if self._standby_manager is not None and self._standby_manager.is_master():
            return set(self._process_managers)
        return {PROCESS_KEY_MGMT, PROCESS_KEY_OBS, PROCESS_KEY_INFERENCE}
