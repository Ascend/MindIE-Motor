# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import json
import os
import re
import threading
import time
from contextlib import ExitStack, contextmanager
from typing import Any
from urllib.parse import urlsplit

from motor.common.http.engine_ft_client import apply_engine_ft_instruction, query_engine_ft_status
from motor.common.http.http_client import SafeHTTPSClient
from motor.common.resources.instance import PDRole
from motor.common.resources.kv_connector import get_transport_connector, is_multi_connector
from motor.common.resources.endpoint import Endpoint
from motor.node_manager.core.services.native_engine.models import RuntimeState
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.common.logger import get_logger
from motor.config.endpoint import DeployConfig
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


class RoleSwitchInProgressError(RuntimeError):
    """Raised when a role switch conflicts with an active role switch or engine restart."""


class RoleSwitchInvalidStateError(ValueError):
    """Raised when the NodeManager environment/arguments cannot perform in-place role switch."""


_DRAIN_POLL_INTERVAL_SEC = 1.0
_ENGINE_DRAIN_METRIC_NAMES = {
    "vllm": ("vllm:num_requests_waiting", "vllm:num_requests_running"),
    "sglang": ("sglang:num_waiting_reqs", "sglang:num_running_reqs"),
}
_ROLE_ENV_KEY_MAP = {
    "prefill": "motor_engine_prefill_env",
    "decode": "motor_engine_decode_env",
}
_METRICS_VALUE_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*$")


def _parse_prometheus_drain_metrics(text: str, engine_type: str) -> tuple[int, int] | None:
    """Parse Prometheus /metrics text into (waiting, running) request counts."""
    metric_names = _ENGINE_DRAIN_METRIC_NAMES.get(engine_type.strip().lower())
    if metric_names is None:
        return None
    waiting_name, running_name = metric_names
    waiting = 0
    running = 0
    found_waiting = False
    found_running = False
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        match = _METRICS_VALUE_RE.search(line)
        if not match:
            continue
        val = int(float(match.group(1)))
        metric_name = line.split("{", 1)[0].split(None, 1)[0]
        if metric_name == waiting_name:
            waiting += val
            found_waiting = True
        elif metric_name == running_name:
            running += val
            found_running = True
    if not found_waiting or not found_running:
        return None
    return waiting, running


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

        # Heartbeat faults are reported to the Controller for recovery.
        self.abnormal_rounds: dict[int, int] = {}
        self._arbitration_freeze_until = 0.0
        self._arbitration_lock = threading.Lock()
        self._engine_ft_transaction_id: str | None = None
        self._engine_ft_transaction_lock = threading.Lock()
        self._last_endpoints_generation = -1
        self._arbitration_interval = getattr(config.basic_config, "heartbeat_interval_seconds", 3.0)
        self._arbitration_thread: threading.Thread | None = None
        # PIDs whose death was already reported to the Controller (dedup by
        # pid — a relaunched engine gets a fresh PID, so it can be reported
        # again on its next death).
        # Engine relaunch in progress (route serializes via this flag — a
        # second restart is rejected 409 instead of racing the pull). Owned
        # here because the Daemon is the process-lifecycle owner; the flag is
        # set/cleared inside restart_engine, so the lock only guards access.
        # Engine FT status reporter: the third monitoring source alongside the
        # process monitor and the heartbeat arbitration — owned by the Daemon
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
        self._reported_abnormal_endpoint_ids: set[int] = set()
        # Endpoint ids that have ever been NORMAL. Cold-starting engines
        # (model loading) are never NORMAL yet — their ABNORMAL observations
        # must not be reported as engine death (they would trigger a relaunch
        # that interrupts the loading).
        self._seen_normal_endpoint_ids: set[int] = set()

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

        Concurrent relaunches raise :class:`EngineRestartInProgressError`.
        Missing launch parameters or an instance ID mismatch raise
        :class:`EngineRestartParamError`.

        Pause EngineFtManager polling and freeze heartbeat arbitration before
        restarting the engine. If restart setup raises, resume both immediately.
        After launch, the readiness worker resumes polling and clears the
        arbitration freeze once all engines are ready.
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
                self._seen_normal_endpoint_ids.clear()
                self._reported_abnormal_endpoint_ids.clear()
                self._engine_ready.clear()
            for endpoint in restart_params["endpoints"]:
                endpoint.engine_rank = None
            with self.config_lock:
                freeze_sec = self._config.fault_tolerance_config.engine_restart_freeze_sec
            self.freeze_heartbeat_arbitration(freeze_sec)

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
            self.unfreeze_heartbeat_arbitration()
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
                with self._arbitration_lock:
                    # A successful relaunch ends the previous fault episode.
                    # Clear its freeze and endpoint-report dedup atomically so
                    # a subsequent ABNORMAL observation starts a new episode.
                    self._arbitration_freeze_until = 0.0
                    self.abnormal_rounds.clear()
                    self._reported_abnormal_endpoint_ids.clear()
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

    def commit_retired_endpoints(self, endpoint_ids: list[int], dp_master_rank: int | None = None) -> None:
        """The DP master can change even when all retired ranks belong to other nodes."""
        if endpoint_ids:
            heartbeat_manager = HeartbeatManager()
            heartbeat_manager.validate_retire_endpoints(endpoint_ids)
            self._engine_ft_manager.validate_retire_endpoints(endpoint_ids)
            heartbeat_manager.retire_endpoints(endpoint_ids)
            self._engine_ft_manager.retire_endpoints(endpoint_ids)
            with self._retired_endpoint_lock:
                self._retired_endpoint_ids.update(endpoint_ids)
        engine = self._services.get(SERVICE_ENGINE)
        if engine is not None and (endpoint_ids or dp_master_rank is not None):
            engine.commit_scale_down(endpoint_ids, dp_master_rank)  # type: ignore[attr-defined]

    def guard_engine_ft_transaction(self, request_id: str, lease_sec: float) -> None:
        """Acquire or renew the local arbitration guard for one scale-down transaction."""
        with self._engine_ft_transaction_lock:
            if self._engine_ft_transaction_id not in {None, request_id} and self.is_heartbeat_arbitration_frozen():
                raise RuntimeError("another engine FT transaction is active: %s" % self._engine_ft_transaction_id)
            self._engine_ft_transaction_id = request_id
            self.freeze_heartbeat_arbitration(lease_sec)
            engine = self._services.get(SERVICE_ENGINE)
            if engine is not None:
                engine.set_scale_down_lease(lease_sec)  # type: ignore[attr-defined]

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
                    self.commit_retired_endpoints(retired_endpoint_ids, dp_master_rank)
            finally:
                self._engine_ft_transaction_id = None
                self.unfreeze_heartbeat_arbitration()
                engine = self._services.get(SERVICE_ENGINE)
                if engine is not None:
                    engine.set_scale_down_lease(0)  # type: ignore[attr-defined]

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

    def rebind_engine_endpoints_after_restore(self, endpoints: list[Endpoint], instance_id: int) -> dict[int, int]:
        """Rebind local engine runtimes to restore start_cmd endpoint ids."""
        engine = self._services.get(SERVICE_ENGINE)
        if engine is None:
            logger.warning("[snapshot] No engine service to rebind after restore")
            return {}
        return engine.rebind_endpoints_after_restore(endpoints, instance_id)  # type: ignore[attr-defined]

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
            with self._arbitration_lock:
                self._arbitration_freeze_until = 0.0
                self.abnormal_rounds.clear()
                self._reported_abnormal_endpoint_ids.clear()
            self._engine_ft_manager.resume()
            self._engine_ft_manager.start(endpoints_info, instance_id=instance_id)

    def drain_engines(self, timeout_sec: float) -> dict[str, Any]:
        """Poll local non-headless engine /metrics until active requests drain or timeout expires."""
        if timeout_sec <= 0:
            return {"drained": True, "remaining_requests": None}

        engine = self._services.get(SERVICE_ENGINE)
        if engine is None:
            return {"drained": True, "remaining_requests": 0}

        endpoints = self._active_ft_endpoints()
        targets: list[tuple[str, Any]] = []
        for endpoint in endpoints:
            target = engine.metrics_target(endpoint)  # type: ignore[attr-defined]
            if not target:
                continue
            probe = engine.supervisor.probe_spec(endpoint.id)  # type: ignore[attr-defined]
            tls_config = probe.tls_config if probe is not None else None
            targets.append((target, tls_config))

        if not targets:
            return {"drained": True, "remaining_requests": 0}

        with self.config_lock:
            engine_type = str(self._config.basic_config.engine_type or "vllm").strip().lower()
        if engine_type not in _ENGINE_DRAIN_METRIC_NAMES:
            logger.warning("Drain skipped for unsupported engine_type=%s", engine_type)
            return {"drained": False, "remaining_requests": None}

        deadline = time.monotonic() + timeout_sec
        last_total: int | None = None
        while True:
            total_active = 0
            all_available = True
            for target_url, tls_config in targets:
                counts = self._query_engine_active_requests(target_url, tls_config, engine_type)
                if counts is None:
                    all_available = False
                    break
                total_active += counts[0] + counts[1]

            if all_available:
                last_total = total_active
                if total_active == 0:
                    logger.info("All local engine requests drained")
                    return {"drained": True, "remaining_requests": 0}

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("Engine drain timed out after %.1fs (remaining_requests=%s)", timeout_sec, last_total)
                return {"drained": last_total == 0, "remaining_requests": last_total}
            time.sleep(min(_DRAIN_POLL_INTERVAL_SEC, remaining))

    @staticmethod
    def _query_engine_active_requests(target_url: str, tls_config: Any, engine_type: str) -> tuple[int, int] | None:
        parsed = urlsplit(target_url)
        if not parsed.scheme or not parsed.netloc:
            return None
        path = parsed.path or "/metrics"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        try:
            with SafeHTTPSClient(
                address=parsed.netloc,
                protocol=f"{parsed.scheme}://",
                tls_config=tls_config,
                timeout=3.0,
            ) as client:
                resp = client.do_get(path)
            if resp is None or resp.status_code != 200:
                return None
            return _parse_prometheus_drain_metrics(resp.text, engine_type)
        except Exception as err:  # noqa: BLE001
            logger.debug("Failed to poll engine metrics at %s: %s", target_url, err)
            return None

    @staticmethod
    def _resolve_role_ports(config: NodeManagerConfig, engine: Any, role: str) -> tuple[int | None, int | None]:
        kv_port = getattr(engine, "kv_port", None)
        dp_rpc_port = getattr(engine, "dp_rpc_port", None)
        if kv_port is not None and dp_rpc_port is not None:
            return kv_port, dp_rpc_port
        if not config.config_path or not os.path.exists(config.config_path) or role not in ("prefill", "decode"):
            return kv_port, dp_rpc_port

        try:
            deploy_cfg = DeployConfig.load(config.config_path, role=role)
        except Exception as err:  # noqa: BLE001
            logger.warning("Failed to inspect current role ports from %s: %s", config.config_path, err)
            return kv_port, dp_rpc_port

        if kv_port is None:
            kv_cfg = deploy_cfg.engine_config.get("kv_transfer_config", {})
            if isinstance(kv_cfg, dict):
                try:
                    transport = get_transport_connector(kv_cfg) if is_multi_connector(kv_cfg) else kv_cfg
                except ValueError as err:
                    logger.warning("Failed to inspect current role KV port: %s", err)
                    transport = None
                raw_kv_port = transport.get("kv_port") if transport is not None else None
                if raw_kv_port is not None:
                    kv_port = int(raw_kv_port)

        if dp_rpc_port is None:
            parallel_cfg = (
                deploy_cfg.model_config.prefill_parallel_config
                if role == "prefill"
                else deploy_cfg.model_config.decode_parallel_config
            )
            dp_rpc_port = getattr(parallel_cfg, "dp_rpc_port", None)

        return kv_port, dp_rpc_port

    @staticmethod
    def _swap_role_env_in_memory(old_role: str, target_role: str, config_path: str | None) -> None:
        configmap_dir = os.getenv("CONFIGMAP_PATH") or (os.path.dirname(config_path) if config_path else None)
        env_path = os.path.join(configmap_dir, "env.json") if configmap_dir else None
        if env_path and os.path.exists(env_path):
            try:
                with open(env_path, "r", encoding="utf-8") as f:
                    env_data = json.load(f)
                if isinstance(env_data, dict):
                    old_key = _ROLE_ENV_KEY_MAP.get(old_role)
                    if old_key and isinstance(env_data.get(old_key), dict):
                        for key in env_data[old_key]:
                            os.environ.pop(str(key), None)
                    new_key = _ROLE_ENV_KEY_MAP.get(target_role)
                    if new_key and isinstance(env_data.get(new_key), dict):
                        for key, val in env_data[new_key].items():
                            os.environ[str(key)] = str(val)
            except Exception as err:  # noqa: BLE001
                logger.warning("Failed to read env.json at %s during role switch: %s", env_path, err)
        os.environ["ROLE"] = target_role

    def switch_role(
        self,
        target_role: PDRole,
        target_job_name: str | None = None,
        target_dp_rpc_port: int | None = None,
    ) -> dict[str, Any]:
        """Stop old engines, freeze heartbeats, reload config with reused ports, and re-register."""
        if target_role not in (PDRole.ROLE_P, PDRole.ROLE_D):
            raise RoleSwitchInvalidStateError(f"unsupported target role for switch: {target_role.value}")

        with self.config_lock:
            current_config = self._config
        if self.is_engine_restart_in_progress():
            raise RoleSwitchInProgressError("engine restart is in progress")

        HeartbeatManager().freeze_heartbeat()
        self._engine_ft_manager.pause()

        engine = self._services.get(SERVICE_ENGINE)
        old_role = current_config.basic_config.role.value
        old_pod_ip = current_config.api_config.pod_ip
        old_nm_port = current_config.api_config.node_manager_port
        old_base_port = current_config.endpoint_config.base_port
        old_kv_port, old_dp_rpc_port = self._resolve_role_ports(current_config, engine, old_role)
        effective_dp_rpc_port = target_dp_rpc_port if target_dp_rpc_port is not None else old_dp_rpc_port

        if engine is not None:
            engine.stop()  # type: ignore[attr-defined]

        self._reported_dead_pids.clear()
        with self._arbitration_lock:
            self._seen_normal_endpoint_ids.clear()
            self._reported_abnormal_endpoint_ids.clear()
            self.abnormal_rounds.clear()
            self._arbitration_freeze_until = 0.0
        with self._retired_endpoint_lock:
            self._retired_endpoint_ids.clear()
        with self._engine_ft_transaction_lock:
            self._engine_ft_transaction_id = None
        self._endpoints_info = []
        self._instance_id = None
        self._engine_ready.clear()

        self._swap_role_env_in_memory(old_role, target_role.value, current_config.config_path)
        if target_job_name:
            os.environ["JOB_NAME"] = target_job_name
        new_config = NodeManagerConfig.from_dict(current_config.user_config, config_path=current_config.config_path)

        new_config.basic_config.role = target_role
        if target_job_name:
            new_config.basic_config.job_name = target_job_name
        new_config.api_config.pod_ip = old_pod_ip
        new_config.api_config.node_manager_port = old_nm_port
        new_config.endpoint_config.base_port = old_base_port
        new_config.endpoint_config.service_ports = [
            str(old_base_port + i * 2) for i in range(new_config.endpoint_config.endpoint_num)
        ]

        with self.config_lock:
            self._config = new_config
        if engine is not None:
            engine.reconfigure(new_config, kv_port=old_kv_port, dp_rpc_port=effective_dp_rpc_port)  # type: ignore[attr-defined]
        self._engine_ft_manager.reset_for_role_switch(new_config)

        register_manager = self._get_register_manager()
        register_manager.apply_role_switch_config(new_config, target_role.value)
        HeartbeatManager().apply_role_switch_config(new_config, target_role.value)
        ControllerApiClient.nodemanager_config = new_config

        if not register_manager.post_register_msg():
            raise RuntimeError("failed to register switched role with Controller")

        logger.info(
            "Switched NodeManager role %s -> %s and registered with Controller "
            "(nm_port=%s, base_port=%s, kv_port=%s, dp_rpc_port=%s)",
            old_role,
            target_role.value,
            old_nm_port,
            old_base_port,
            old_kv_port,
            effective_dp_rpc_port,
        )
        return {
            "status": "ok",
            "role": target_role.value,
            "job_name": new_config.basic_config.job_name,
            "dp_rpc_port": effective_dp_rpc_port,
        }

    def is_engine_restart_in_progress(self) -> bool:
        with self._engine_restart_lock:
            return self._engine_restart_in_progress

    def stop(self) -> None:
        self._monitor_stop.set()
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=5.0)
        self._monitor_thread = None
        if self._arbitration_thread is not None and self._arbitration_thread.is_alive():
            self._arbitration_thread.join(timeout=5.0)
        self._arbitration_thread = None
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

        The heartbeat arbitration freeze is only applied after the Controller ACCEPTED the
        report AND when the in-place relaunch is enabled: a rejected or
        undeliverable report means no relaunch is coming, so the arbitration
        can continue counting and retry reporting.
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
                        self.freeze_heartbeat_arbitration(freeze_sec)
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

    def start_heartbeat_arbitration(self) -> None:
        """Public entry: start heartbeat arbitration after HeartbeatManager is bound."""
        self._start_heartbeat_arbitration()

    def _start_heartbeat_arbitration(self) -> None:
        """Sample endpoint health independently of the process monitor."""
        if self._arbitration_thread is not None and self._arbitration_thread.is_alive():
            return
        self._arbitration_thread = threading.Thread(
            target=self._heartbeat_arbitration_loop,
            daemon=True,
            name="heartbeat_arbitration",
        )
        self._arbitration_thread.start()
        logger.info("Heartbeat arbitration thread started (interval=%ss)", self._arbitration_interval)

    def _heartbeat_arbitration_loop(self) -> None:
        while not self._monitor_stop.is_set():
            try:
                self._check_abnormal_endpoints()
            except Exception:
                logger.exception("Heartbeat arbitration failed")

            if self._monitor_stop.wait(self._arbitration_interval):
                break

    # ------------------------------------------------------------------
    # heartbeat arbitration (software fault reporting)
    # ------------------------------------------------------------------

    def _check_abnormal_endpoints(self) -> None:
        """One arbitration round: observe endpoint health and update the counter.

        State facts come from the HeartbeatManager (endpoint status, grace
        period, endpoint generation); the decision (consecutive abnormal
        count >= threshold -> report to Controller) lives here.
        """
        hb = HeartbeatManager()
        generation = hb.endpoints_generation()
        if generation != self._last_endpoints_generation:
            # Endpoints were (re)set — restart the counting window.
            self._last_endpoints_generation = generation
            with self._arbitration_lock:
                self.abnormal_rounds.clear()
            return

        if (
            self.is_heartbeat_arbitration_frozen()
            or self._engine_ft_manager.is_fast_recovery_guard_active()
            or hb.is_within_grace_period()
        ):
            with self._arbitration_lock:
                self.abnormal_rounds.clear()
            return

        normal_endpoint_ids = hb.normal_endpoint_ids()
        abnormal_endpoint_ids = hb.abnormal_endpoint_ids()
        with self.config_lock:
            threshold = self._config.basic_config.heartbeat_fault_report_threshold
        with self._arbitration_lock:
            self._seen_normal_endpoint_ids.update(normal_endpoint_ids)
            self._reported_abnormal_endpoint_ids.difference_update(normal_endpoint_ids)
            counts = {
                endpoint_id: min(self.abnormal_rounds.get(endpoint_id, 0) + 1, threshold)
                for endpoint_id in abnormal_endpoint_ids
                if endpoint_id in self._seen_normal_endpoint_ids
                and endpoint_id not in self._reported_abnormal_endpoint_ids
            }
            self.abnormal_rounds = counts
            due = [endpoint_id for endpoint_id, count in counts.items() if count >= threshold]
            if abnormal_endpoint_ids:
                logger.info(
                    "Heartbeat arbitration observed abnormal endpoints %s (consecutive rounds: %s, threshold: %d)",
                    abnormal_endpoint_ids,
                    counts,
                    threshold,
                )
        if due:
            self._report_abnormal_engines(due)

    def _report_abnormal_engines(self, abnormal_endpoint_ids: list[int]) -> None:
        """Report ABNORMAL endpoints as dead engines so the Controller relaunches them.

        Covers the case the PID monitor cannot see: the native engine alive
        but its internal executor (vLLM EngineCore) died — the heartbeat marks
        the endpoint ABNORMAL (business-level health failed). Dedup per
        endpoint: a recovered (and re-failed) endpoint is reported again.

        The heartbeat arbitration freeze is only applied after a successful report (see
        :meth:`_handle_engine_deaths`): a Controller that cannot be reached
        must not prevent later fault reports.
        """
        for endpoint_id in abnormal_endpoint_ids:
            if endpoint_id in self._reported_abnormal_endpoint_ids:
                continue
            if endpoint_id not in self._seen_normal_endpoint_ids:
                # Never NORMAL yet = cold start (model loading) — not a death.
                continue
            try:
                if self._report_engine_death(endpoint_id, "Engine process died"):
                    with self.config_lock:
                        enable_relaunch = self._config.fault_tolerance_config.enable_engine_relaunch
                        freeze_sec = self._config.fault_tolerance_config.engine_restart_wait_timeout_sec
                    if enable_relaunch:
                        self.freeze_heartbeat_arbitration(freeze_sec)
                    self._reported_abnormal_endpoint_ids.add(endpoint_id)
                    logger.error(
                        "Engine death reported to Controller: endpoint_id=%s (ABNORMAL)",
                        endpoint_id,
                    )
            except Exception as e:  # noqa: BLE001
                logger.error("Failed to report abnormal engine endpoint %s: %s", endpoint_id, e)

    def freeze_heartbeat_arbitration(self, seconds: float) -> None:
        """Freeze heartbeat arbitration for ``seconds`` and reset counting state.

        Used by the engine relaunch flow: while engines are being re-pulled
        (or a potential engine fault is being reported to the Controller) the
        abnormal observations must not trigger a new fault report before
        recovery completes. Concurrent death reporting
        may request a shorter wait window while an explicit engine relaunch
        has already installed a longer freeze. Never shorten the existing
        deadline while the relaunch is still in progress.
        """
        with self._arbitration_lock:
            requested_until = time.monotonic() + seconds
            self._arbitration_freeze_until = max(self._arbitration_freeze_until, requested_until)
            self.abnormal_rounds.clear()

    def unfreeze_heartbeat_arbitration(self) -> None:
        """Resume heartbeat arbitration immediately."""
        with self._arbitration_lock:
            self._arbitration_freeze_until = 0.0

    def is_heartbeat_arbitration_frozen(self) -> bool:
        with self._arbitration_lock:
            return time.monotonic() < self._arbitration_freeze_until
