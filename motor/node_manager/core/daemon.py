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
from contextlib import ExitStack, contextmanager
from typing import Any

from motor.common.http.engine_ft_client import apply_engine_ft_instruction, query_engine_ft_status
from motor.common.resources.instance import PDRole
from motor.common.resources.endpoint import Endpoint
from motor.node_manager.core.services.native_engine.models import RuntimeState
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.common.logger import get_logger
from motor.config.node_manager import NodeManagerConfig
from motor.node_manager.api_client.controller_api_client import ControllerApiClient
from motor.node_manager.core.engine_ft_manager import EngineFtManager
from motor.node_manager.core.heartbeat_manager import HeartbeatManager
from motor.node_manager.core.services.protocols import DaemonService, PreparableService
from motor.node_manager.core.services.registry import (
    SERVICE_ENGINE,
    SERVICE_KV_STORE,
    registry,
)

logger = get_logger(__name__)


class KVStoreStartError(RuntimeError):
    """The KV service failed to start after the engine launch."""


class EngineRestartInProgressError(RuntimeError):
    """Raised when a second engine relaunch starts while one is in progress.

    The Controller's dispatch retries may resend a restart command whose
    response was lost; overlapping relaunches would kill/pull engines twice
    and collide on ports — the route maps this to 409 and the strategy
    escalates to container restart.
    """


class EngineRestartParamError(RuntimeError):
    """Raised when the relaunch cannot resolve its launch params.

    Covers "no engine start recorded" (the NodeManager never received a
    start command) and "instance id mismatch" (the NodeManager now serves a
    different instance) — the route maps this to 400.
    """


class Daemon(ThreadSafeSingleton):
    """Orchestrate engine subprocess and KV-store service lifecycle.

    Backend-agnostic — all services are discovered and instantiated via
    :mod:`motor.node_manager.core.services.registry`.  Adding a new
    backend only requires a service module with ``@register_service``
    and an entry in the registry's ``_MODULE_MAP``; this class stays
    unchanged.
    """

    def __init__(self, config: NodeManagerConfig | None = None):
        if hasattr(self, "_initialized"):
            return

        if config is None:
            config = NodeManagerConfig.from_json()

        # --- Determine which services to activate ---
        # Derived from kv_cache_store_config in user_config.json:
        #   mode="combined" (default): engine + KV in same pod
        #   mode="separated":         KV-only pod (no engine, no heartbeat)
        self._config = config
        self.config_lock = threading.RLock()

        #   no kv config:             engine-only pod
        kv_cfg = config.kv_cache_store_config
        if not kv_cfg.enable:
            services = "engine"
        elif kv_cfg.mode == "separated":
            services = kv_cfg.backend
        else:
            services = f"engine,{kv_cfg.backend}"

        # --- Discover & instantiate all active services ---
        registry.discover(services=services)
        self._services: dict[str, DaemonService] = {}

        hardware_type = str(config.basic_config.hardware_type)

        for name, reg in registry.get_active_sorted():
            self._services[name] = reg.instantiate(
                hardware_type=hardware_type,
                config=config,
            )

        # --- Process monitor ---
        self._monitor_thread: threading.Thread | None = None
        self._monitor_stop = threading.Event()
        self._monitor_interval = 5

        # --- Suicide arbitration (single decision point for pod rescheduling) ---
        # The heartbeat module only reports endpoint-state facts; the Daemon
        # (process/service lifecycle owner) decides whether to kill the pod:
        # N consecutive abnormal-endpoint observations after the cold-start
        # grace period, unless the suicide counter is frozen (engine relaunch
        # window). A deadline (not a boolean) freeze keeps the fallback alive:
        # if the abort message is lost the freeze expires and counting resumes.
        self._suicide_abnormal_count = 0
        self._suicide_freeze_until = 0.0
        self._should_suicide = False
        self._suicide_lock = threading.Lock()
        self._engine_ft_transaction_id: str | None = None
        self._engine_ft_transaction_lock = threading.Lock()
        self._last_endpoints_generation = -1
        # Consecutive abnormal observations that trigger suicide. Arbitrated
        # in a dedicated loop paced by the configured heartbeat interval
        # (matching the former heartbeat cadence, which counted per heartbeat
        # report): threshold x interval = ~15s of continuous unhealthiness
        # with the default 3s interval — same as before the move.
        self._suicide_threshold = 5
        self._suicide_interval = getattr(config.basic_config, "heartbeat_interval_seconds", 3.0)
        self._suicide_thread: threading.Thread | None = None
        # PIDs whose death was already reported to the Controller (dedup by
        # pid — a relaunched engine gets a fresh PID, so it can be reported
        # again on its next death).
        # Engine relaunch in progress (route serializes via this flag — a
        # second restart is rejected 409 instead of racing the pull). Owned
        # here because the Daemon is the process-lifecycle owner; the flag is
        # set/cleared inside restart_engine, so the lock only guards access.
        # Engine FT status reporter: the third monitoring source alongside the
        # process monitor and the suicide arbitration — owned by the Daemon
        # (the process-lifecycle owner), started when engines are pulled,
        # paused across an engine relaunch.
        self._engine_ft_manager = EngineFtManager(
            config,
            guard_callback=self.guard_engine_ft_transaction,
            finalize_callback=self.finalize_engine_ft_transaction,
        )
        self._endpoints_info: list[Endpoint] = []
        self._instance_id: int | None = None
        # Set once the pulled engines' mgmt ports accept connections — the
        # HeartbeatManager starts probing engine status only after this
        # handoff (no engine readiness logic of its own).
        self._engine_ready = threading.Event()
        self._start_lock = threading.Lock()
        self._engine_restart_in_progress = False
        self._engine_restart_lock = threading.Lock()
        self._reported_dead_pids: set[int] = set()
        self._retired_endpoint_ids: set[int] = set()
        self._retired_endpoint_lock = threading.Lock()
        # Endpoint ids whose ABNORMAL state was already reported (dedup —
        # cleared once all endpoints recover, so a re-failure is reported
        # again).
        self._reported_abnormal_ep_ids: set[int] = set()
        # Endpoint ids that have ever been NORMAL. Cold-starting engines
        # (model loading) are never NORMAL yet — their ABNORMAL observations
        # must not be reported as engine death (they would trigger a relaunch
        # that interrupts the loading).
        self._seen_normal_ep_ids: set[int] = set()

        self._initialized = True
        self._start_process_monitor()

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------

    @contextmanager
    def _prepare_engine_services(self, endpoints_count: int, role: PDRole, *, keep_reservations: bool = True):
        """Release new reservations on failure, or after a restart that only launches engines."""
        with ExitStack() as rollback:
            for reg in registry.get_preparable():
                svc = self._services.get(reg.name)
                if svc is not None and isinstance(svc, PreparableService):
                    undo = svc.prepare(endpoints_count=endpoints_count, role=role)
                    if undo is not None:
                        rollback.callback(undo)
            yield
            if keep_reservations:
                rollback.pop_all()

    def pull_engine(
        self,
        pd_role_info: PDRole,
        endpoints_info: list[Endpoint],
        instance_id: int,
        master_dp_ip: str,
        d2d_peer_ips: list[str] | None = None,
        node_rank: int = 0,
        *,
        start_kv_store: bool = False,
    ) -> None:
        """Launch endpoints and, for a cold start, their KV service before publishing readiness."""
        with self._start_lock, self._prepare_engine_services(len(endpoints_info), pd_role_info):
            with self._retired_endpoint_lock:
                self._retired_endpoint_ids.clear()
            self._engine_ft_manager.reset_retired_endpoints()
            for endpoint in endpoints_info:
                endpoint.engine_rank = None
            self._endpoints_info = endpoints_info
            self._instance_id = instance_id
            engine = self._services.get(SERVICE_ENGINE)
            started = []
            if engine is not None:
                started = engine.pull(  # type: ignore[attr-defined]
                    pd_role_info,
                    endpoints_info,
                    instance_id,
                    master_dp_ip,
                    d2d_peer_ips=d2d_peer_ips,
                    node_rank=node_rank,
                )

            if start_kv_store:
                try:
                    self.pull_kv_store()
                except Exception as exc:
                    kv = self._services.get(SERVICE_KV_STORE)
                    try:
                        if kv is not None:
                            kv.stop()
                    except Exception:
                        logger.exception("Failed to stop KV store during startup rollback")
                    if engine is not None:
                        engine.rollback_pull(started)  # type: ignore[attr-defined]
                    raise KVStoreStartError("Failed to start KV store service") from exc

            # A failed launch must never publish readiness or start FT reporting.
            self._engine_ready.clear()
            threading.Thread(
                target=self._wait_engines_ready,
                args=(endpoints_info, instance_id),
                daemon=True,
                name="engine_ready_wait",
            ).start()

    def restart_engine(self, instance_id: int | None = None) -> None:
        """Relaunch the engine service in place, owned entirely by the Daemon.

        Serializes relaunches (second call raises
        :class:`EngineRestartInProgressError`), resolves the launch params
        from the RegisterManager (raises :class:`EngineRestartParamError` when
        nothing was started or the instance id mismatches), freezes suicide
        arbitration for the relaunch window (unfrozen on failure so the
        container-restart fallback stays live), suspends the EngineFtManager
        while the engines are down and resumes it afterwards. Used by the
        Controller-driven engine relaunch flow (``/node-manager/engine-restart``).
        """
        with self._engine_restart_lock:
            if self._engine_restart_in_progress:
                raise EngineRestartInProgressError()
            self._engine_restart_in_progress = True
        readiness_handoff_started = False
        try:
            self._engine_ft_manager.pause()
            restart_params = self._get_register_manager().get_restart_params()
            if restart_params is None:
                raise EngineRestartParamError("no engine start recorded")
            if instance_id is not None and instance_id != restart_params["instance_id"]:
                raise EngineRestartParamError("instance id mismatch")
            # Stop old FT transactions from finalizing against the new process group.
            with self._engine_ft_transaction_lock:
                restore_full_membership = self._engine_ft_transaction_id is not None
                self._engine_ft_transaction_id = None
            with self._retired_endpoint_lock:
                restore_full_membership = restore_full_membership or bool(self._retired_endpoint_ids)
                self._retired_endpoint_ids.clear()
            if restore_full_membership:
                self._engine_ft_manager.reset_retired_endpoints()
                self._reported_dead_pids.clear()
                self._seen_normal_ep_ids.clear()
                self._reported_abnormal_ep_ids.clear()
                self._engine_ready.clear()
            for endpoint in restart_params["endpoints"]:
                endpoint.engine_rank = None
            with self.config_lock:
                freeze_sec = self._config.fault_tolerance_config.engine_restart_freeze_sec
            self.freeze_suicide(freeze_sec)

            role = PDRole(restart_params["role"])
            with self._prepare_engine_services(len(restart_params["endpoints"]), role, keep_reservations=False):
                engine = self._services.get(SERVICE_ENGINE)
                if engine is None:
                    raise RuntimeError("native engine service is unavailable")
                engine.restart(  # type: ignore[attr-defined]
                    role,
                    restart_params["endpoints"],
                    restart_params["instance_id"],
                    restart_params["master_dp_ip"],
                    d2d_peer_ips=restart_params["d2d_peer_ips"],
                    node_rank=restart_params["node_rank"],
                )

            # A prior shrink's monitor roster must include every restarted DP again.
            if restore_full_membership:
                HeartbeatManager().reset_after_engine_restart(restart_params["endpoints"])

            # Phase 3: keep runtime FT polling paused until model readiness.
            # The API returns immediately while this handoff runs in the
            # background, matching the normal cold-start lifecycle.
            threading.Thread(
                target=self._finish_engine_restart,
                args=(engine, restart_params["endpoints"]),
                daemon=True,
                name="engine_restart_ready_wait",
            ).start()
            readiness_handoff_started = True
        except Exception:
            self.unfreeze_suicide()
            self._engine_ft_manager.resume()
            raise
        finally:
            if not readiness_handoff_started:
                with self._engine_restart_lock:
                    self._engine_restart_in_progress = False

    def _finish_engine_restart(self, engine: Any, endpoints: list[Endpoint]) -> None:
        """Resume FT polling only after every relaunched engine is ready."""
        try:
            if engine.wait_ready(endpoints):
                self._engine_ready.set()
                self._engine_ft_manager.resume()
                with self._suicide_lock:
                    # A successful relaunch ends the previous fault episode.
                    # Clear its freeze and endpoint-report dedup atomically so
                    # a subsequent ABNORMAL observation starts a new episode.
                    self._suicide_freeze_until = 0.0
                    self._suicide_abnormal_count = 0
                    self._should_suicide = False
                    self._reported_abnormal_ep_ids.clear()
            else:
                logger.error("Relaunched engines did not become ready; Engine FT polling remains paused")
        except Exception:
            logger.exception("Failed while waiting for relaunched engines to become ready")
        finally:
            with self._engine_restart_lock:
                self._engine_restart_in_progress = False

    @staticmethod
    def _get_register_manager():
        """RegisterManager singleton (owns the engine launch params).

        Lazy import: register_manager pulls in controller_api_client which
        pulls in more of the module graph; keep it out of daemon import time.
        """
        from motor.node_manager.core.register_manager import (
            RegisterManager,  # pylint: disable=cyclic-import
        )

        return RegisterManager()

    def update_config(self, config: NodeManagerConfig) -> None:
        """Apply a new config, (re)configuring the FT status reporter."""
        with self.config_lock:
            self._config = config
        self._engine_ft_manager.update_config(config, self._endpoints_info)
        logger.info("Daemon configuration updated")

    @property
    def config(self) -> NodeManagerConfig:
        """Return the current in-memory configuration used by NodeManager."""
        with self.config_lock:
            return self._config

    @property
    def engine_ft_manager(self) -> EngineFtManager:
        """Return the single owner of engine FT polling, cache and commands."""
        return self._engine_ft_manager

    def commit_retired_endpoints(self, endpoint_ids: list[int]) -> None:
        """Commit local DP retirement across heartbeat and fault detection."""
        if not endpoint_ids:
            return
        heartbeat_manager = HeartbeatManager()
        heartbeat_manager.validate_retire_endpoints(endpoint_ids)
        self._engine_ft_manager.validate_retire_endpoints(endpoint_ids)
        heartbeat_manager.retire_endpoints(endpoint_ids)
        self._engine_ft_manager.retire_endpoints(endpoint_ids)
        with self._retired_endpoint_lock:
            self._retired_endpoint_ids.update(endpoint_ids)

    def guard_engine_ft_transaction(self, request_id: str, lease_sec: float) -> None:
        """Acquire or renew the local suicide guard for one scale-down transaction."""
        with self._engine_ft_transaction_lock:
            if self._engine_ft_transaction_id not in {None, request_id} and self.is_suicide_frozen():
                raise RuntimeError("another engine FT transaction is active: %s" % self._engine_ft_transaction_id)
            self._engine_ft_transaction_id = request_id
            self.freeze_suicide(lease_sec)

    def finalize_engine_ft_transaction(
        self,
        request_id: str,
        retired_endpoint_ids: list[int],
        commit: bool,
        dp_master_rank: int | None = None,
    ) -> None:
        """Commit or abort only the transaction that currently owns the guard."""
        with self._engine_ft_transaction_lock:
            if request_id != self._engine_ft_transaction_id:
                raise RuntimeError("stale engine FT transaction finalize: %s" % request_id)
            try:
                if commit:
                    self.commit_retired_endpoints(retired_endpoint_ids)
                    engine = self._services.get(SERVICE_ENGINE)
                    if engine is not None and dp_master_rank is not None:
                        engine.promote_virtual_inference_target(dp_master_rank)  # type: ignore[attr-defined]
            finally:
                self._engine_ft_transaction_id = None
                self.unfreeze_suicide()

    def pull_kv_store(self) -> None:
        """Start/restart the KV store service (if active)."""
        kv = self._services.get(SERVICE_KV_STORE)
        if kv is not None:
            kv.pull()  # type: ignore[attr-defined]

    @property
    def engine_pids(self) -> list[int]:
        """Return a snapshot of engine PIDs (thread-safe copy)."""
        engine = self._services.get(SERVICE_ENGINE)
        if engine is not None:
            return engine.pid_list()  # type: ignore[attr-defined]
        return []

    @property
    def has_engine(self) -> bool:
        """True when the engine service is active (i.e. this pod runs inference)."""
        return SERVICE_ENGINE in self._services

    def rebind_engine_endpoints_after_restore(self, endpoints: list[Endpoint]) -> dict[int, int]:
        """Rebind local engine runtimes to restore start_cmd endpoint ids."""
        engine = self._services.get(SERVICE_ENGINE)
        if engine is None:
            logger.warning("[snapshot] No engine service to rebind after restore")
            return {}
        return engine.rebind_endpoints_after_restore(endpoints)  # type: ignore[attr-defined]

    def get_engine_runtime_state(self, endpoint: Endpoint, instance_id: int) -> RuntimeState:
        """Return the native runtime state for one locally managed endpoint."""
        engine = self._services.get(SERVICE_ENGINE)
        if engine is None:
            return RuntimeState.STOPPED
        return engine.runtime_state(endpoint, instance_id)  # type: ignore[attr-defined]

    def get_engine_metrics_target(self, endpoint: Endpoint) -> str | None:
        engine = self._services.get(SERVICE_ENGINE)
        if engine is None:
            return None
        return engine.metrics_target(endpoint)  # type: ignore[attr-defined]

    def _active_ft_endpoints(self) -> list[Endpoint]:
        with self._retired_endpoint_lock:
            retired = set(self._retired_endpoint_ids)
        return [endpoint for endpoint in self._endpoints_info if not endpoint.headless and endpoint.id not in retired]

    def _resolve_ft_endpoint(self, engine_id: int | None) -> Endpoint:
        endpoints = self._active_ft_endpoints()
        if not endpoints:
            raise ValueError("no engine endpoints recorded")
        if engine_id is None:
            if len(endpoints) != 1:
                raise ValueError("engine_id is required when multiple endpoints are managed")
            return endpoints[0]
        for endpoint in endpoints:
            if endpoint.id == int(engine_id):
                return endpoint
        raise ValueError("engine endpoint %s not found" % engine_id)

    def _resolve_ft_endpoints(self, params: dict) -> list[Endpoint]:
        endpoints = self._active_ft_endpoints()
        if not endpoints:
            raise ValueError("no engine endpoints recorded")

        scope = params.get("scope")
        if scope is not None:
            if scope != "all_local_endpoints":
                raise ValueError("unsupported fault tolerance scope: %s" % scope)
            return endpoints

        engine_ids = params.get("engine_ids")
        if engine_ids is not None:
            if not isinstance(engine_ids, list) or not engine_ids:
                raise ValueError("engine_ids must be a non-empty list")
            resolved = []
            seen: set[int] = set()
            for engine_id in engine_ids:
                endpoint = self._resolve_ft_endpoint(engine_id)
                if endpoint.id in seen:
                    continue
                seen.add(endpoint.id)
                resolved.append(endpoint)
            return resolved

        return [self._resolve_ft_endpoint(params.get("engine_id"))]

    @staticmethod
    def _payload_for_ft_endpoint(payload: dict, engine_id: int) -> dict:
        endpoint_payload = dict(payload)
        endpoint_params = dict(payload.get("params", {}))
        endpoint_params.pop("engine_ids", None)
        endpoint_params.pop("scope", None)
        endpoint_params["engine_id"] = engine_id
        endpoint_payload["params"] = endpoint_params
        return endpoint_payload

    @staticmethod
    def _apply_engine_ft_command(endpoint: Endpoint, payload: dict, timeout: float) -> dict:
        return apply_engine_ft_instruction(
            endpoint,
            str(payload.get("instruction", "")),
            payload.get("params") if isinstance(payload.get("params"), dict) else {},
            str(payload.get("request_id") or ""),
            timeout,
        )

    def apply_fault_tolerance(self, payload: dict) -> dict:
        """Forward a vLLM FT instruction to one or more local engine endpoints."""
        params = payload.get("params", {})
        if not isinstance(params, dict):
            raise TypeError("params must be a dict")
        endpoints = self._resolve_ft_endpoints(params)
        with self.config_lock:
            timeout = self._config.fault_tolerance_config.poll_timeout_sec
        if len(endpoints) == 1 and "engine_ids" not in params and params.get("scope") != "all_local_endpoints":
            return self._apply_engine_ft_command(endpoints[0], payload, timeout)

        results: list[dict] = []
        for endpoint in endpoints:
            endpoint_payload = self._payload_for_ft_endpoint(payload, endpoint.id)
            try:
                response = self._apply_engine_ft_command(endpoint, endpoint_payload, timeout)
                results.append({"engine_id": endpoint.id, "success": True, "response": response})
            except Exception as e:  # noqa: BLE001
                results.append({"engine_id": endpoint.id, "success": False, "error": str(e)})
        return {"engines": results}

    def query_fault_tolerance_status(self) -> dict:
        """Return vLLM FT status for every local engine endpoint."""
        with self.config_lock:
            timeout = self._config.fault_tolerance_config.poll_timeout_sec
        engines: list[dict] = []
        for endpoint in self._active_ft_endpoints():
            try:
                payload = query_engine_ft_status(endpoint, timeout)
                inner = payload.get("engines") if isinstance(payload, dict) else []
                if not isinstance(inner, list):
                    inner = []
                engines.append({"engine_id": endpoint.id, "engines": inner})
            except Exception as e:  # noqa: BLE001
                logger.warning("Failed to query FT status for engine %s: %s", endpoint.id, e)
                engines.append({"engine_id": endpoint.id, "engines": [], "query_error": str(e)})
        return {"engines": engines}

    def kill_engine_workers(self, endpoint_ids: list[int] | None = None) -> dict[str, list[int]]:
        """SIGKILL local VLLM::Worker processes; leave engine API/EngineCore up."""
        engine = self._services.get(SERVICE_ENGINE)
        if engine is None:
            raise RuntimeError("no engine service to kill workers")
        return engine.kill_workers(endpoint_ids)  # type: ignore[attr-defined]

    @property
    def engine_ready_event(self) -> threading.Event:
        """Set once the pulled engines' readiness probes succeed.

        Injected into the HeartbeatManager at start time: the status polling
        waits for this handoff instead of probing engine readiness itself.
        """
        return self._engine_ready

    def _wait_engines_ready(self, endpoints_info: list[Endpoint], instance_id: int) -> None:
        """Wait for engine readiness, then start runtime FT reporting.

        Runs detached so the start command returns immediately; the event is
        set even when the wait aborted (engine died or the load exceeds the
        timeout) so the HeartbeatManager never blocks on it — its probing
        then reports ABNORMAL (or keeps STARTING) and the arbitration handles
        the death.  EngineFtManager starts only after successful readiness so
        cold-start failures cannot enter the runtime fault pipeline.
        """
        engine = self._services.get(SERVICE_ENGINE)
        ready = False
        if engine is not None:
            try:
                ready = engine.wait_ready(endpoints_info)  # type: ignore[attr-defined]
            except Exception:
                logger.exception("Failed to wait for engines ready")
        self._engine_ready.set()
        if ready and not self._monitor_stop.is_set():
            self._engine_ft_manager.start(endpoints_info, instance_id=instance_id)

    def is_engine_restart_in_progress(self) -> bool:
        with self._engine_restart_lock:
            return self._engine_restart_in_progress

    def stop(self) -> None:
        self._monitor_stop.set()
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=5.0)
        self._monitor_thread = None
        if self._suicide_thread is not None and self._suicide_thread.is_alive():
            self._suicide_thread.join(timeout=5.0)
        self._suicide_thread = None
        self._engine_ft_manager.stop()

        # Stop services in reverse registration order
        for svc in reversed(list(self._services.values())):
            try:
                svc.stop()
            except Exception:
                logger.exception("Error stopping service")

    # ------------------------------------------------------------------
    # process monitor
    # ------------------------------------------------------------------

    def _start_process_monitor(self) -> None:
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            return
        self._monitor_stop.clear()
        self._monitor_thread = threading.Thread(
            target=self._process_monitor_loop,
            daemon=True,
            name="process_monitor",
        )
        self._monitor_thread.start()
        logger.info("Process monitor thread started (interval=%ss)", self._monitor_interval)

    def _process_monitor_loop(self) -> None:
        while not self._monitor_stop.is_set():
            for name, svc in self._services.items():
                try:
                    deaths = svc.health_check() or []
                    self._handle_engine_deaths(deaths)
                except Exception:
                    logger.exception("Health check failed for service %s", name)

            if self._monitor_stop.wait(self._monitor_interval):
                break

    def _handle_engine_deaths(self, deaths: list) -> None:
        """Handle engine subprocess deaths: report to Controller, freeze on acceptance.

        The engine-relaunch flow is a base capability — it must work without
        fault-tolerance reporting enabled, so the Daemon (the process
        lifecycle owner) detects PID deaths via the monitor's health_check
        and reports them itself. Dedup by pid: a relaunched engine gets a
        fresh PID, so the next death is reported again.

        The suicide freeze is only applied after the Controller ACCEPTED the
        report AND when the in-place relaunch is enabled: a rejected or
        undeliverable report means no relaunch is coming, so the arbitration
        must keep counting and the container-restart fallback (k8s) stays
        live instead of being frozen.
        """
        if not deaths:
            return
        for pid, endpoint_id in deaths:
            with self._retired_endpoint_lock:
                if endpoint_id in self._retired_endpoint_ids:
                    continue
            if pid in self._reported_dead_pids:
                continue
            try:
                if self._report_engine_death(endpoint_id, "Engine process died"):
                    with self.config_lock:
                        enable_relaunch = self._config.fault_tolerance_config.enable_engine_relaunch
                        freeze_sec = self._config.fault_tolerance_config.engine_restart_wait_timeout_sec
                    if enable_relaunch:
                        self.freeze_suicide(freeze_sec)
                    self._reported_dead_pids.add(pid)
                    logger.error(
                        "Engine death reported to Controller: endpoint_id=%s pid=%s (relaunch expected)",
                        endpoint_id,
                        pid,
                    )
            except Exception as e:
                logger.error("Failed to handle engine death pid=%s: %s", pid, e)

    def _report_engine_death(self, endpoint_id: int, exception_message: str) -> bool:
        """Report a dead engine to the Controller via the shared software-fault channel."""
        fault_data = self._build_software_fault_payload(endpoint_id, exception_message)
        if fault_data is None:
            return False
        try:
            return ControllerApiClient.report_software_fault(fault_data)
        except Exception as e:
            logger.error("Failed to report engine death to Controller: %s", e)
            return False

    def _build_software_fault_payload(self, endpoint_id: int, exception_message: str) -> dict | None:
        """Build a software-fault payload with full reporter identity for Controller validation."""
        with self.config_lock:
            pod_ip = self._config.api_config.pod_ip
            node_manager_port = str(self._config.api_config.node_manager_port)
        if self._instance_id is None:
            logger.error("Cannot report software fault before instance start command")
            return None
        return {
            "exception_type": "EngineDeadError",
            "exception_message": exception_message,
            "engine_id": endpoint_id,
            "engine_status": 1,
            "pod_ip": pod_ip,
            "node_manager_port": node_manager_port,
            "instance_id": self._instance_id,
        }

    def start_suicide_arbitration(self) -> None:
        """Public entry: start suicide arbitration after HeartbeatManager is bound."""
        self._start_suicide_arbitration()

    def _start_suicide_arbitration(self) -> None:
        """Dedicated 3s suicide-arbitration loop.

        Kept separate from the 5s process monitor so the arbitration cadence
        (3s, matching the former heartbeat rhythm: 5 x 3s ~ 15s to suicide)
        does not change the process health-check cadence.
        """
        if self._suicide_thread is not None and self._suicide_thread.is_alive():
            return
        self._suicide_thread = threading.Thread(
            target=self._suicide_arbitration_loop,
            daemon=True,
            name="suicide_arbitration",
        )
        self._suicide_thread.start()
        logger.info("Suicide arbitration thread started (interval=%ss)", self._suicide_interval)

    def _suicide_arbitration_loop(self) -> None:
        while not self._monitor_stop.is_set():
            try:
                self._check_suicide_condition()
            except Exception:
                logger.exception("Suicide arbitration failed")

            if self._monitor_stop.wait(self._suicide_interval):
                break

    # ------------------------------------------------------------------
    # suicide arbitration (pod rescheduling decision)
    # ------------------------------------------------------------------

    def _check_suicide_condition(self) -> None:
        """One arbitration round: observe endpoint health and update the counter.

        State facts come from the HeartbeatManager (endpoint status, grace
        period, endpoint generation); the decision (consecutive abnormal
        count >= threshold -> should_suicide) lives here.
        """
        hb = HeartbeatManager()
        generation = hb.endpoints_generation()
        if generation != self._last_endpoints_generation:
            # Endpoints were (re)set — restart the counting window.
            self._last_endpoints_generation = generation
            with self._suicide_lock:
                self._suicide_abnormal_count = 0
                self._should_suicide = False
            return

        if (
            self.is_suicide_frozen()
            or self._engine_ft_manager.is_fast_recovery_guard_active()
            or hb.is_within_grace_period()
        ):
            with self._suicide_lock:
                self._suicide_abnormal_count = 0
            return

        self._seen_normal_ep_ids.update(hb.normal_endpoint_ids())
        if hb.has_abnormal_endpoints():
            self._report_abnormal_engines(hb.abnormal_endpoint_ids())
            with self._suicide_lock:
                self._suicide_abnormal_count += 1
                if self._suicide_abnormal_count >= self._suicide_threshold:
                    with self.config_lock:
                        restart_managed = self._config.fault_tolerance_config.effective_container_restart_managed()
                    if not restart_managed:
                        logger.error(
                            "Reached %d consecutive abnormal endpoint observations but "
                            "container_restart_managed=false; keeping NodeManager alive "
                            "(no external container supervisor, e.g. docker-only)",
                            self._suicide_threshold,
                        )
                        self._suicide_abnormal_count = 0
                        return
                    logger.error(
                        "Reached %d consecutive abnormal endpoint observations, "
                        "setting suicide flag for main to handle (k8s pod restart)",
                        self._suicide_threshold,
                    )
                    self._should_suicide = True
        else:
            with self._suicide_lock:
                self._suicide_abnormal_count = 0
            # All endpoints recovered — allow re-reporting on the next failure.
            self._reported_abnormal_ep_ids.clear()

    def _report_abnormal_engines(self, abnormal_ep_ids: list[int]) -> None:
        """Report ABNORMAL endpoints as dead engines so the Controller relaunches them.

        Covers the case the PID monitor cannot see: the native engine alive
        but its internal executor (vLLM EngineCore) died — the heartbeat marks
        the endpoint ABNORMAL (business-level health failed). Dedup per
        endpoint: a recovered (and re-failed) endpoint is reported again.

        The suicide freeze is only applied after a successful report (see
        :meth:`_handle_engine_deaths`): a Controller that cannot be reached
        must not keep the fallback frozen.
        """
        for ep_id in abnormal_ep_ids:
            if ep_id in self._reported_abnormal_ep_ids:
                continue
            if ep_id not in self._seen_normal_ep_ids:
                # Never NORMAL yet = cold start (model loading) — not a death.
                continue
            try:
                if self._report_engine_death(ep_id, "Engine process died"):
                    with self.config_lock:
                        enable_relaunch = self._config.fault_tolerance_config.enable_engine_relaunch
                        freeze_sec = self._config.fault_tolerance_config.engine_restart_wait_timeout_sec
                    if enable_relaunch:
                        self.freeze_suicide(freeze_sec)
                    self._reported_abnormal_ep_ids.add(ep_id)
                    logger.error(
                        "Engine death reported to Controller: endpoint_id=%s (ABNORMAL, relaunch expected)",
                        ep_id,
                    )
            except Exception as e:  # noqa: BLE001
                logger.error("Failed to report abnormal engine endpoint %s: %s", ep_id, e)

    def freeze_suicide(self, seconds: float) -> None:
        """Freeze suicide arbitration for ``seconds`` and reset counting state.

        Used by the engine relaunch flow: while engines are being re-pulled
        (or a potential engine fault is being reported to the Controller) the
        abnormal observations must not accumulate the threshold that would
        kill this pod before recovery completes. Concurrent death reporting
        may request a shorter wait window while an explicit engine relaunch
        has already installed a longer freeze. Never shorten the existing
        deadline in that case; doing so can make the pod suicide before the
        relaunch completion timeout.
        """
        with self._suicide_lock:
            requested_until = time.monotonic() + seconds
            self._suicide_freeze_until = max(self._suicide_freeze_until, requested_until)
            self._suicide_abnormal_count = 0
            self._should_suicide = False

    def unfreeze_suicide(self) -> None:
        """Resume suicide arbitration immediately (container-restart fallback)."""
        with self._suicide_lock:
            self._suicide_freeze_until = 0.0

    def is_suicide_frozen(self) -> bool:
        with self._suicide_lock:
            return time.monotonic() < self._suicide_freeze_until

    def should_suicide(self) -> bool:
        """True when the pod should reschedule (main loop handles shutdown)."""
        with self._suicide_lock:
            return self._should_suicide
