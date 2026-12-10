# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Daemon-side lifecycle manager for memcache LocalService.

The *actual* LocalService worker runs in a subprocess; its entry point is
:mod:`motor.node_manager.core.services.memcache.worker`.  This module only
handles the daemon-side lifecycle (start / stop / health_check) and is
registered with the daemon via ``@register_service``.
"""

import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import nullcontext, suppress
from pathlib import Path

from motor.common.logger import get_logger
from motor.common.resources.instance import PDRole
from motor.common.utils.env import Env
from motor.config.node_manager import KVCacheStoreConfig
from motor.node_manager.core.services.memcache.standalone import (
    claim_node_provider,
    register_node_prefill,
    validate_provider_config,
)
from motor.node_manager.core.services.registry import SERVICE_KV_STORE, register_service

logger = get_logger(__name__)


def _read_exit_plan(payload: dict, *, timeout: float = 10) -> dict:
    from motor.node_manager.api_client.controller_api_client import ControllerApiClient

    return ControllerApiClient.plan_provider_exit(payload, timeout=timeout)


def _create_local_service(hardware_type: str, config):  # pylint: disable=unused-argument
    """Resolve the service profile from the engine Pod's configuration."""
    service = LocalService(
        hardware_type=hardware_type,
        kv_cache_store_config=config.kv_cache_store_config,
        local_world_size=config.basic_config.parallel_config.local_world_size,
        restart_local_service=Env.motor_restart_local_service,
        kv_migration_enabled=config.fault_tolerance_config.enable_kv_migration,
        role=config.basic_config.role,
    )
    if service.is_a5_standalone and (
        config.basic_config.engine_type != "vllm" or config.single_container_config.single_container_flag
    ):
        raise ValueError("A5 standalone requires a dedicated vLLM engine Pod")
    service.announce_prefill()
    return service


@register_service(
    SERVICE_KV_STORE,
    backend="memcache",
    prepare_priority=10,
    factory=_create_local_service,
)
class LocalService:
    """Manage memcache LocalService lifecycle: conf, start, health-check, restart.

    In ``inprocess`` mode the LocalService runs inside vLLM — only the
    ``mmc-local-inprocess.conf`` is prepared.  In ``standalone`` mode a
    dedicated subprocess is started via ``sys.executable -m``, mirroring
    how engine processes are launched.
    """

    def __init__(
        self,
        hardware_type: str,
        kv_cache_store_config: KVCacheStoreConfig | None = None,
        local_world_size: int = 1,
        restart_local_service: bool = True,
        kv_migration_enabled: bool = False,
        role: PDRole = PDRole.ROLE_U,
    ):
        self.hardware_type = hardware_type
        self._kv_cfg = kv_cache_store_config or KVCacheStoreConfig()
        if self.is_a5_standalone and self._kv_cfg.mode != "combined":
            raise ValueError("A5 standalone requires combined mode")
        self._provider_lease = None
        self._role = role
        self._prefill_presence = None
        self._pool_endpoints: tuple[str, str] | None = None
        self._standby = False
        self._local_world_size = local_world_size
        self.restart_local_service = restart_local_service
        self._process_lock = threading.RLock() if self.is_a5_standalone else nullcontext()
        self._restart_pending = False
        self._recovery_thread: threading.Thread | None = None
        self._reaper: threading.Thread | None = None
        self._meta_api_url = os.environ.get("MMC_DRAIN_API_URL", "").rstrip("/")
        self._ls_process: subprocess.Popen | None = None
        self._ls_rank_directory: tempfile.TemporaryDirectory | None = None
        self.migration = None
        if kv_migration_enabled:
            from motor.node_manager.core.services.memcache.migration import (
                MemcacheMigration,
            )

            self.migration = MemcacheMigration(
                self._meta_api_url,
                self._live_storage_rank,
                _read_exit_plan,
                lambda: getattr(self._ls_rank_directory, "name", None),
            )

    def _live_storage_rank(self) -> tuple[subprocess.Popen, int]:
        process = self._ls_process
        directory = self._ls_rank_directory
        if process is None or self._reaper is not None or process.poll() is not None:
            raise RuntimeError("Cannot identify a live standalone source Pod")
        if directory is None:
            raise RuntimeError("Missing standalone storage rank")
        try:
            pid, rank = map(int, (Path(directory.name) / "rank").read_text(encoding="ascii").split())
        except (FileNotFoundError, ValueError) as exc:
            raise RuntimeError("Missing or invalid standalone storage rank") from exc
        if pid != process.pid or not 0 <= rank < (1 << 32) - 1:
            raise RuntimeError("Invalid standalone storage rank for the running worker")
        if (
            process is not self._ls_process
            or directory is not self._ls_rank_directory
            or self._reaper is not None
            or process.poll() is not None
        ):
            raise RuntimeError("LocalService changed while reading its storage rank")
        return process, rank

    # ------------------------------------------------------------------
    # conditional launch
    # ------------------------------------------------------------------

    def should_launch(self) -> bool:
        return (
            self._kv_cfg.enable
            and self._kv_cfg.backend == "memcache"
            and self._kv_cfg.local_service_mode == "standalone"
        )

    @property
    def is_a5_standalone(self) -> bool:
        return self._is_a5 and self.should_launch()

    @property
    def _is_a5(self) -> bool:
        return self.hardware_type in ("Ascend950", "Ascend950-Pod16")

    # ------------------------------------------------------------------
    # mmc-local-inprocess.conf preparation
    # ------------------------------------------------------------------

    @staticmethod
    def _set_node_label(conf_path: str, node_label: str | None) -> None:
        """Set the storage provider's drain selector, or remove it from a client config."""
        if not os.path.exists(conf_path):
            return
        if node_label is not None and (not node_label or any(char in node_label for char in "\r\n=")):
            raise ValueError("MMC_LOCAL_SERVICE_NODE_LABEL contains invalid characters")
        # Memcache LocalService configuration uses the ock.mmc.local_service namespace.
        key = "ock.mmc.local_service.node_label"
        with open(conf_path, "r", encoding="utf-8") as conf_file:
            lines = conf_file.readlines()
        output = [line for line in lines if line.partition("=")[0].strip() != key]
        if node_label is not None:
            if output and not output[-1].endswith("\n"):
                output[-1] += "\n"
            output.append(f"{key} = {node_label}\n")
        if output == lines:
            return
        with open(conf_path, "w", encoding="utf-8") as conf_file:
            conf_file.writelines(output)

    def _prepare_drain_label(self, conf_path: str) -> None:
        provider_path = os.path.join(os.path.dirname(conf_path), "mmc-local-standalone.conf")
        if os.path.exists(provider_path) and os.path.samefile(conf_path, provider_path):
            raise ValueError("Standalone Memcache storage and engine clients require separate config files")
        self._set_node_label(conf_path, None)
        label = os.environ.get("MMC_LOCAL_SERVICE_NODE_LABEL") or os.environ.get("POD_IP")
        if label:
            self._set_node_label(provider_path, label)

    def _validated_provider_path(self) -> Path:
        """Validate the A5 configuration before engine launch and on independent provider restarts."""
        worker_path = Path(self._kv_cfg.local_config_path)
        provider_path = worker_path.with_name("mmc-local-standalone.conf")
        if self.is_a5_standalone:
            if self.migration is not None and not self._meta_api_url:
                raise ValueError("A5 standalone KV migration requires the MetaService HTTP URL")
            endpoints = validate_provider_config(worker_path, provider_path)
            if self._provider_lease is not None and self._pool_endpoints != endpoints:
                raise ValueError("Cannot change Memcache pool endpoints while holding the A5 node provider lease")
            if self._role == PDRole.ROLE_P and (self._prefill_presence is None or self._pool_endpoints != endpoints):
                presence = register_node_prefill(endpoints)
                self._release_prefill()
                self._prefill_presence = presence
            self._pool_endpoints = endpoints
        return provider_path

    def announce_prefill(self) -> None:
        """Advertise P before Controller dispatches start commands in either order."""
        if self.is_a5_standalone and self._role == PDRole.ROLE_P:
            try:
                self._validated_provider_path()
            except (OSError, ValueError) as exc:
                # Config and mounts are checked again at the mandatory pre-engine gate.
                logger.debug("Deferring A5 prefill registration until engine prepare: %s", exc)

    def _release_prefill(self) -> None:
        if self._prefill_presence is not None:
            self._prefill_presence.close()
            self._prefill_presence = None

    def _claim_provider(self) -> bool:
        if self._provider_lease is None:
            if self._pool_endpoints is None:
                raise RuntimeError("Missing validated A5 pool endpoints")
            self._provider_lease = claim_node_provider(self._pool_endpoints, decode=self._role == PDRole.ROLE_D)
        if self._provider_lease is None and self.migration is not None:
            raise ValueError("A5 standalone KV migration requires a local provider in each participating Pod")
        return self._provider_lease is not None

    def _release_provider(self) -> None:
        if self._provider_lease is not None:
            self._provider_lease.close()
            self._provider_lease = None

    def prepare(self, **kwargs) -> Callable[[], None] | None:
        """Select the engine config and configure the drain label on the storage provider.

        Keyword Args:
            endpoints_count: Number of DP endpoints on this node (informational only).
            role: Instance role assigned by the Controller for this launch.
        """
        with self._process_lock:
            self._check_not_stopping()
            try:
                if self.is_a5_standalone and "role" in kwargs:
                    self._role = PDRole(kwargs["role"])
                    if self._role != PDRole.ROLE_P:
                        self._release_prefill()
                return self._prepare(kwargs.get("endpoints_count", 0))
            except Exception:
                if not (self.is_started() or self._restart_pending or self._standby):
                    self._release_prefill()
                raise

    def _prepare(self, endpoints_count: int) -> Callable[[], None] | None:
        if not self._kv_cfg.enable:
            return None
        if self._kv_cfg.backend != "memcache":
            return None

        conf_path = self._kv_cfg.local_config_path
        if not conf_path or not os.path.isfile(conf_path):
            if self.is_a5_standalone:
                raise FileNotFoundError(f"A5 standalone worker config not found: {conf_path}")
            logger.warning("MMC_LOCAL_CONFIG_PATH not found: %s", conf_path)
            return None

        ls_mode = self._kv_cfg.local_service_mode

        if not self.is_a5_standalone and self.hardware_type not in ("800I_A3", "800T_A3"):
            if ls_mode not in ("", "inprocess"):
                logger.warning(
                    "Hardware %s does not support standalone mode; forcing inprocess (configured: %s)",
                    self.hardware_type,
                    ls_mode,
                )
            ls_mode = "inprocess"
            self._kv_cfg.local_service_mode = "inprocess"

        if self.is_a5_standalone:
            self._validated_provider_path()
        if self.migration is not None and ls_mode == "standalone":
            self._prepare_drain_label(conf_path)

        # vLLM workers read MMC_LOCAL_CONFIG_PATH to locate their conf file.
        os.environ["MMC_LOCAL_CONFIG_PATH"] = conf_path
        logger.info(
            "Prepared mmc-local-inprocess.conf: mode=%s, path=%s, endpoints=%d",
            ls_mode,
            conf_path,
            endpoints_count,
        )

        if not self.is_a5_standalone or self._provider_lease is not None:
            return None
        self._claim_provider()
        if self._role == PDRole.ROLE_D and self.migration is None:
            # Check admission now, decide D ownership at actual worker launch.
            self._release_provider()
        lease = self._provider_lease
        presence = self._prefill_presence
        if lease is None and presence is None:
            return None

        def rollback():
            with self._process_lock:
                if (
                    self._provider_lease is lease
                    and self._prefill_presence is presence
                    and not (self.is_started() or self._restart_pending or self._standby)
                ):
                    self._release_provider()
                    self._release_prefill()

        return rollback

    # ------------------------------------------------------------------
    # standalone LS launch (subprocess)
    # ------------------------------------------------------------------

    def pull(self) -> None:
        """Launch one standalone worker without waiting for native pool initialization."""
        if not self.should_launch():
            return
        if not self.is_a5_standalone:
            if self.is_alive():
                return
            try:
                provider_path = Path(os.path.dirname(self._kv_cfg.local_config_path)) / "mmc-local-standalone.conf"
                if not provider_path.is_file():
                    logger.error("Standalone conf not found: %s", provider_path)
                    return
                self._launch_worker(provider_path)
            except Exception:
                logger.exception("Failed to start standalone LocalService")
            return

        with self._process_lock:
            self._check_not_stopping()
            if self.is_alive():
                return
            if self._ls_process is not None:
                self.mark_dead()

            provider_path = self._validated_provider_path()
            if self._role == PDRole.ROLE_D:
                # A live worker returned above. Re-elect on a new generation, even on self-heal.
                self._release_provider()
            if not self._claim_provider():
                if not self._standby:
                    logger.info("A5 Memcache client: another Pod owns the provider or local prefill has priority")
                self._standby = True
                return
            self._standby = False
            self._restart_pending = self.restart_local_service
            try:
                self._launch_worker(provider_path)
            except Exception:
                self._stop_a5_process()
                raise

    def _launch_worker(self, provider_path: Path) -> None:
        cmd = [sys.executable, "-m", "motor.node_manager.core.services.memcache.worker"]
        env = os.environ.copy()
        env["MMC_LOCAL_CONFIG_PATH"] = str(provider_path)
        options = {}
        if self.is_a5_standalone:
            # The A5 child keeps the node reserved even if its parent exits first.
            options["pass_fds"] = (self._provider_lease.fileno(),)
            cmd.append("--check-init")
        with self.migration.submission_guard() if self.migration is not None else nullcontext():
            # A3 migration already serialized launches with drain submissions.
            if self.migration is not None and self.is_alive():
                return
            rank_directory = None
            try:
                if self.migration is not None:
                    rank_directory = tempfile.TemporaryDirectory(  # pylint: disable=consider-using-with
                        prefix="motor-memcache-"
                    )
                    cmd.append(str(Path(rank_directory.name) / "rank"))
                logger.info("Starting standalone LocalService")
                process = subprocess.Popen(cmd, shell=False, env=env, **options)  # pylint: disable=consider-using-with
                if self.is_a5_standalone:
                    # Even a failed startup poll must leave the child and identity available to the reaper.
                    self._ls_process, self._ls_rank_directory = process, rank_directory
                if process.poll() is not None:
                    raise RuntimeError(f"LocalService exited with code {process.returncode}")
            except Exception:
                if not self.is_a5_standalone and not self.is_alive():
                    self._ls_process = None
                if rank_directory is not None and rank_directory is not self._ls_rank_directory:
                    rank_directory.cleanup()
                raise
            self._ls_process, self._ls_rank_directory = process, rank_directory

    def _check_not_stopping(self) -> None:
        if self._reaper is not None:
            raise RuntimeError("Previous LocalService is still stopping")

    def _finish_stop(self) -> None:
        self._ls_process = None
        self._clear_rank_directory()
        self._release_provider()

    @staticmethod
    def _kill_and_wait(process: subprocess.Popen) -> None:
        if process.poll() is None:
            with suppress(ProcessLookupError):
                process.kill()
        process.wait(timeout=5)

    def _reap_after_stop(self, process: subprocess.Popen) -> None:
        try:
            process.wait()
        except OSError:
            logger.exception("Failed to reap LocalService PID %s", process.pid)
            return
        with self._process_lock:
            self._finish_stop()
            self._reaper = None

    def _stop_a5_process(self) -> None:
        if self._reaper is not None and self._reaper.is_alive():
            return
        process = self._ls_process
        if process is not None:
            try:
                self._kill_and_wait(process)
            except (subprocess.TimeoutExpired, OSError) as exc:
                logger.warning("Deferring LocalService cleanup for PID %s: %s", process.pid, exc)
                self._reaper = threading.Thread(target=self._reap_after_stop, args=(process,), daemon=True)
                self._reaper.start()
                return
        self._finish_stop()
        self._reaper = None

    def stop(self) -> None:
        if not self.is_a5_standalone:
            process = self._ls_process
            if process is not None:
                try:
                    self._kill_and_wait(process)
                except subprocess.TimeoutExpired:
                    logger.warning("LocalService PID %s did not terminate in time", process.pid)
                except Exception:
                    logger.exception("Failed to stop LocalService PID %s", process.pid)
                finally:
                    self._ls_process = None
                    self._clear_rank_directory()
            return
        with self._process_lock:
            self._restart_pending = False
            self._standby = False
            self._stop_a5_process()
            self._release_prefill()

    def is_started(self) -> bool:
        with self._process_lock:
            return self._ls_process is not None

    def is_alive(self) -> bool:
        with self._process_lock:
            process = self._ls_process
            return process is not None and process.poll() is None

    def mark_dead(self) -> None:
        """Reap a worker reported dead by the process monitor."""
        if not self.is_a5_standalone:
            process = self._ls_process
            if process is not None:
                process.poll()
            self._ls_process = None
            self._clear_rank_directory()
            return
        with self._process_lock:
            process = self._ls_process
            if self._reaper is None and process is not None and process.poll() is not None:
                logger.warning("LocalService PID %s exited with code %s", process.pid, process.returncode)
                self._ls_process = None
                self._clear_rank_directory()
                if not self._restart_pending:
                    self._release_provider()
                    self._release_prefill()

    def _clear_rank_directory(self) -> None:
        if self._ls_rank_directory is not None:
            # Retain the last generation name for reconciling its migration journal.
            self._ls_rank_directory.cleanup()

    def health_check(self) -> None:
        if not self.is_a5_standalone:
            if self.is_started() and not self.is_alive():
                logger.warning("LocalService process died (restart_local_service=%s)", self.restart_local_service)
                self.mark_dead()
                if self.restart_local_service:
                    self.pull()
            return
        # The shared engine monitor must not wait for a concurrent provider restart.
        if not self._process_lock.acquire(blocking=False):  # pylint: disable=consider-using-with
            return
        try:
            if self._reaper is not None:
                if not self._reaper.is_alive() and self._ls_process.poll() is not None:
                    self._finish_stop()
                    self._reaper = None
                return
            if (not self.is_started() and not self._restart_pending and not self._standby) or self.is_alive():
                return
            self.mark_dead()
            if (self._restart_pending or self._standby) and (
                self._recovery_thread is None or not self._recovery_thread.is_alive()
            ):
                self._recovery_thread = threading.Thread(target=self._recover_provider, daemon=True)
                self._recovery_thread.start()
        finally:
            self._process_lock.release()

    def _recover_provider(self) -> None:
        with self._process_lock:
            if self._restart_pending or self._standby:
                try:
                    self.pull()
                except Exception:
                    logger.exception("Failed to restore standalone provider; the process monitor will retry")
