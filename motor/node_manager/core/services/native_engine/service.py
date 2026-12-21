# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import os
import threading
import time

from motor.common.resources.dispatch import classify_vllm_dispatch_profile
from motor.common.resources.endpoint import Endpoint
from motor.common.resources.instance import PDRole
from motor.common.logger import get_logger
from motor.common.utils.net import format_address
from motor.common.utils.snapshot_utils import MOTOR_SNAPSHOT_METADATA_PATH
from motor.config.node_manager import KVCacheStoreConfig, NodeManagerConfig, VLLMStartupAccelerationConfig
from motor.node_manager.core.services.native_engine.ascend_device_ids import (
    A5_DOCKER_PHYSICAL_IDS_ENV,
    a5_docker_runtime_device_ids,
    calc_endpoint_visible_device_ids,
    list_engine_visible_device_ids,
    list_pod_physical_device_ids,
    parse_device_id_list,
    select_a5_docker_physical_device_ids,
)
from motor.node_manager.core.services.native_engine.backends.base import SERVICE_ENGINE_LOG_PATH_ENV
from motor.node_manager.core.services.native_engine.factory import get_backend
from motor.node_manager.core.services.native_engine.models import LaunchContext, LaunchSpec, RuntimeState
from motor.node_manager.core.services.native_engine.startup_acceleration import (
    VLLM_CACHE_ROOT_ENV,
    build_vllm_graph_reuse_engine_overrides,
    build_vllm_startup_environment,
    inspect_graph_reuse_cache_root,
    inspect_startup_plan_profiles,
)
from motor.node_manager.core.services.native_engine.supervisor import ProcessSupervisor
from motor.node_manager.core.services.native_engine.virtual_inference import (
    ASCEND_GLOBAL_LOG_LEVEL_ENV,
    ASCEND_GLOBAL_LOG_LEVEL_ERROR,
    VirtualInferenceSpec,
    VirtualInferenceWorker,
    is_error_ascend_global_log_level,
    should_enable_vllm_virtual_inference,
)
from motor.node_manager.core.services.registry import SERVICE_ENGINE, register_service

logger = get_logger(__name__)


def _create_native_engine(hardware_type: str, config):
    """Factory for NativeEngineService — keeps constructor details out of the daemon."""
    del hardware_type
    return NativeEngineService(
        engine_type=config.basic_config.engine_type,
        config_path=config.config_path,
        device_num=config.basic_config.device_num,
        parallel_config=config.basic_config.parallel_config,
        enable_multi_endpoints=config.basic_config.enable_multi_endpoints,
        single_container_flag=config.single_container_config.single_container_flag,
        device_offset=config.single_container_config.device_offset,
        kv_port=config.single_container_config.kv_port,
        lookup_rpc_port=config.single_container_config.lookup_rpc_port,
        dp_rpc_port=config.single_container_config.dp_rpc_port,
        kv_events_port=config.kv_events_port,
        kv_replay_port=config.kv_replay_port,
        snapshot_metadata=(
            config.snapshot_config.snapshot_metadata_path or MOTOR_SNAPSHOT_METADATA_PATH
            if config.snapshot_config.enable_snapshot
            else None
        ),
        startup_acceleration_config=config.vllm_startup_acceleration_config,
        enable_dp_scale_up=config.fault_tolerance_config.enable_dp_scale_up,
        kv_cache_store_config=config.kv_cache_store_config
        if config.fault_tolerance_config.enable_kv_migration
        else None,
    )


@register_service(SERVICE_ENGINE, backend="engine", factory=_create_native_engine)
class NativeEngineService:
    """Manage engine subprocess lifecycle: start, track PIDs, stop."""

    def __init__(
        self,
        engine_type: str,
        config_path: str,
        device_num: int,
        parallel_config,
        enable_multi_endpoints: bool,
        single_container_flag: bool = False,
        device_offset: int = 0,
        kv_port: int | None = None,
        lookup_rpc_port: int | None = None,
        dp_rpc_port: int | None = None,
        kv_events_port: int | None = None,
        kv_replay_port: int | None = None,
        snapshot_metadata: str | None = None,
        startup_acceleration_config: VLLMStartupAccelerationConfig | None = None,
        enable_dp_scale_up: bool = False,
        kv_cache_store_config: KVCacheStoreConfig | None = None,
    ):
        self.engine_type = str(engine_type).strip().lower()
        self.config_path = config_path
        self.device_num = device_num
        self.parallel_config = parallel_config
        self.enable_multi_endpoints = enable_multi_endpoints
        self.single_container_flag = single_container_flag
        self.device_offset = device_offset
        self.kv_port = kv_port
        self.lookup_rpc_port = lookup_rpc_port
        self.dp_rpc_port = dp_rpc_port
        self.kv_events_port = kv_events_port
        self.kv_replay_port = kv_replay_port
        self.snapshot_metadata = snapshot_metadata
        self.startup_acceleration_config = startup_acceleration_config or VLLMStartupAccelerationConfig()
        self.enable_dp_scale_up = enable_dp_scale_up
        self.kv_cache_store_config = kv_cache_store_config
        self.backend = get_backend(self.engine_type)
        self.supervisor = ProcessSupervisor()
        # Serializes pull/stop so a completed stop() cannot be followed by a late monitor install.
        self._pull_lock = threading.RLock()
        # Monitor slot only; worker.start()/stop() run outside this lock (may block).
        self._monitor_lock = threading.Lock()
        self._virtual_monitor: VirtualInferenceWorker | None = None
        self._virtual_specs: dict[int, VirtualInferenceSpec] = {}

        # Number of engine relaunches performed in this container's lifetime;
        # used to label the log separators between successive engine launches.
        self._restart_count = 0

    def reconfigure(
        self,
        config: NodeManagerConfig,
        *,
        kv_port: int | None = None,
        dp_rpc_port: int | None = None,
    ) -> None:
        """Refresh engine launch settings in place after a role switch."""
        with self._pull_lock:
            self.engine_type = str(config.basic_config.engine_type or "").strip().lower()
            self.config_path = config.config_path
            self.device_num = config.basic_config.device_num
            self.parallel_config = config.basic_config.parallel_config
            self.enable_multi_endpoints = config.basic_config.enable_multi_endpoints
            self.single_container_flag = config.single_container_config.single_container_flag
            self.device_offset = config.single_container_config.device_offset
            self.kv_port = kv_port if kv_port is not None else config.single_container_config.kv_port
            self.lookup_rpc_port = config.single_container_config.lookup_rpc_port
            self.dp_rpc_port = dp_rpc_port if dp_rpc_port is not None else config.single_container_config.dp_rpc_port
            self.kv_events_port = config.kv_events_port
            self.kv_replay_port = config.kv_replay_port
            self.snapshot_metadata = (
                config.snapshot_config.snapshot_metadata_path or MOTOR_SNAPSHOT_METADATA_PATH
                if config.snapshot_config.enable_snapshot
                else None
            )
            self.startup_acceleration_config = config.vllm_startup_acceleration_config
            self.enable_dp_scale_up = config.fault_tolerance_config.enable_dp_scale_up
            self.kv_cache_store_config = (
                config.kv_cache_store_config if config.fault_tolerance_config.enable_kv_migration else None
            )
            self.backend = get_backend(self.engine_type)
            self._virtual_specs = {}

    def pull(
        self,
        pd_role_info: PDRole,
        endpoints_info: list[Endpoint],
        instance_id: int,
        master_dp_ip: str,
        d2d_peer_ips: list[str] | None = None,
        node_rank: int = 0,
    ) -> list[int]:
        """Launch native engine subprocesses for every endpoint on this node."""
        with self._pull_lock:
            return self._pull(pd_role_info, endpoints_info, instance_id, master_dp_ip, d2d_peer_ips, node_rank)

    def _kv_event_config_overrides(self) -> dict:
        """Force the launched engine to bind the ports this NodeManager reports."""
        events = {}
        if self.kv_events_port:
            events["endpoint"] = "tcp://*:%s" % self.kv_events_port
        if self.kv_replay_port:
            events["replay_endpoint"] = "tcp://*:%s" % self.kv_replay_port
        if not events:
            return {}
        # EngineConfig normalizes native option names from dashes to underscores.
        # Use the normalized key so the endpoint override is merged into the
        # user-provided config instead of producing a duplicate CLI argument.
        return {"kv_events_config": events}

    def _pull(
        self,
        pd_role_info: PDRole,
        endpoints_info: list[Endpoint],
        instance_id: int,
        master_dp_ip: str,
        d2d_peer_ips: list[str] | None,
        node_rank: int,
    ) -> list[int]:
        started_endpoint_ids: list[int] = []
        desired_spec: VirtualInferenceSpec | None = None
        virtual_specs: dict[int, VirtualInferenceSpec] = {}
        try:
            base_env = os.environ.copy()
            engine_config_overrides = {}
            if self.engine_type == "vllm":
                startup_environment = build_vllm_startup_environment(
                    self.startup_acceleration_config,
                    base_env,
                )
                engine_config_overrides = build_vllm_graph_reuse_engine_overrides(
                    self.startup_acceleration_config,
                    pd_role_info,
                )
                base_env.update(startup_environment)
                if startup_environment:
                    cache_root = startup_environment[VLLM_CACHE_ROOT_ENV]
                    logger.info(
                        "vLLM startup acceleration configured: startup_plan=%s, graph_reuse=%s, cache_root=%s",
                        self.startup_acceleration_config.enable_startup_plan,
                        self.startup_acceleration_config.enable_graph_reuse,
                        cache_root,
                    )
                    if self.startup_acceleration_config.enable_startup_plan:
                        inspect_startup_plan_profiles(cache_root)
                    if self.startup_acceleration_config.enable_graph_reuse:
                        inspect_graph_reuse_cache_root(cache_root)
            engine_config_overrides.update(self._kv_event_config_overrides())
            # Controller-supplied launch env (e.g. VLLM_ELASTIC_EP_SCALE_UP_LAUNCH for joiners).
            try:
                from motor.node_manager.core.register_manager import RegisterManager

                extra_env = dict(getattr(RegisterManager(), "extra_env", None) or {})
            except Exception:
                extra_env = {}
            if extra_env:
                base_env.update({str(k): str(v) for k, v in extra_env.items()})
                logger.info("Applying StartCmdMsg.extra_env keys=%s", sorted(extra_env))
            kv = self.kv_cache_store_config
            if kv and kv.enable and kv.backend == "memcache" and kv.local_service_mode == "standalone":
                # Memcache falls back to this variable when the engine client's config has no label.
                base_env.pop("MMC_LOCAL_SERVICE_NODE_LABEL", None)
            pod_ip = base_env.get("POD_IP")
            if pod_ip and not base_env.get("VLLM_HOST_IP"):
                base_env["VLLM_HOST_IP"] = pod_ip
            if base_env.get("MOONCAKE_ASCEND_IPV6_EXPERIMENT") == "1":
                base_env["MC_USE_IPV6"] = base_env.get("MC_USE_IPV6", "1")
            device_size = self.device_num
            plugin_device_ids = list_pod_physical_device_ids(base_env)
            runtime_ids = list_engine_visible_device_ids(base_env)
            docker_physical_ids = parse_device_id_list(base_env.get(A5_DOCKER_PHYSICAL_IDS_ENV))
            docker_role_ids = []
            if docker_physical_ids:
                docker_role_ids = select_a5_docker_physical_device_ids(
                    base_env,
                    docker_physical_ids,
                    device_size,
                    self.device_offset if self.single_container_flag else 0,
                    devices_per_endpoint=self.parallel_config.local_world_size
                    if self.enable_multi_endpoints
                    else device_size,
                )
            if plugin_device_ids:
                logger.info("Pod Ascend plugin/env device ids: %s", ",".join(plugin_device_ids))
            if runtime_ids:
                logger.info("Pod runtime device ids: %s", ",".join(runtime_ids))
            # Keep endpoint directories stable when retries launch only a subset.
            use_endpoint_log_subdir = (
                self.enable_multi_endpoints
                and self.parallel_config.dp_size > 1
                and device_size >= 2 * self.parallel_config.local_world_size
            )
            for i, endpoint in enumerate(endpoints_info):
                env = base_env.copy()
                engine_log_path = env.get(SERVICE_ENGINE_LOG_PATH_ENV)
                if use_endpoint_log_subdir and engine_log_path:
                    env[SERVICE_ENGINE_LOG_PATH_ENV] = f"{engine_log_path.rstrip('/')}/endpoint-{endpoint.id}"
                if self.enable_multi_endpoints or docker_role_ids:
                    device_ids_str = self._endpoint_visible_device_ids(env, i, device_size, docker_role_ids)
                    if docker_role_ids:
                        env["ASCEND_VISIBLE_DEVICES"] = device_ids_str
                        device_ids_str = a5_docker_runtime_device_ids(device_ids_str, docker_physical_ids)
                        logger.info(
                            "A5 Docker endpoint %s physical device IDs: %s",
                            endpoint.id,
                            env["ASCEND_VISIBLE_DEVICES"],
                        )
                    elif runtime_ids:
                        # Device-plugin allocations may be narrower than the visible /dev nodes.
                        env["ASCEND_VISIBLE_DEVICES"] = device_ids_str
                    logger.info("Device IDs: %s", device_ids_str)
                    env["ASCEND_RT_VISIBLE_DEVICES"] = device_ids_str

                peer_ips = self._get_d2d_peer_ips(endpoint.id, d2d_peer_ips)
                if d2d_peer_ips:
                    logger.info("D2D peer IPs for ep_id %s: %s", endpoint.id, list(peer_ips))

                context = LaunchContext(
                    role=pd_role_info,
                    instance_id=instance_id,
                    dp_rank=endpoint.id,
                    node_rank=node_rank,
                    host=endpoint.ip,
                    business_port=int(endpoint.business_port),
                    config_path=self.config_path,
                    master_dp_ip=master_dp_ip,
                    kv_port=self.kv_port,
                    lookup_rpc_port=self.lookup_rpc_port,
                    dp_rpc_port=self.dp_rpc_port,
                    d2d_peer_ips=peer_ips,
                    environment=env,
                    headless=endpoint.headless,
                    snapshot_metadata=self.snapshot_metadata,
                    engine_config_overrides=engine_config_overrides,
                )
                launch_spec = self.backend.prepare(context)
                cmd = list(launch_spec.command.argv)
                logger.info(" ".join(cmd))
                started = self.supervisor.start(endpoint.id, launch_spec.command, launch_spec.probe)
                if started:
                    started_endpoint_ids.append(endpoint.id)

                # Spec build is optional; failure disables virtual inference but keeps the engine.
                try:
                    spec = self._build_virtual_spec(endpoint, context, launch_spec, active_dp_master_rank=endpoint.id)
                except Exception:  # pylint: disable=broad-except
                    logger.exception(
                        "Failed to build virtual inference spec for endpoint %s; "
                        "virtual inference disabled but engine remains started",
                        endpoint.id,
                    )
                    spec = None
                if spec is not None:
                    virtual_specs[endpoint.id] = spec
                    if endpoint.id == 0:
                        desired_spec = spec

        except Exception as e:
            self.rollback_pull(started_endpoint_ids)
            raise RuntimeError("Failed to pull engine: %s" % e) from e

        self._virtual_specs = virtual_specs
        self._reconcile_virtual_monitor(desired_spec)
        return started_endpoint_ids

    def rollback_pull(self, started_endpoint_ids: list[int]) -> None:
        """Stop only the endpoints created by this start attempt."""
        with self._pull_lock:
            rolled_back_endpoint_ids: list[int] = []
            for endpoint_id in reversed(started_endpoint_ids):
                try:
                    self.supervisor.stop(endpoint_id)
                    rolled_back_endpoint_ids.append(endpoint_id)
                except Exception:  # pylint: disable=broad-except
                    logger.exception("Failed to stop engine endpoint %s during pull rollback", endpoint_id)
            # Keep the monitor when the target engine may still be alive (different launch spec, non-DP0 rollback).
            self._clear_virtual_monitor_if_target_stopped(rolled_back_endpoint_ids)
            for endpoint_id in rolled_back_endpoint_ids:
                self._virtual_specs.pop(endpoint_id, None)

    def promote_virtual_inference_target(self, dp_master_rank: int) -> None:
        """Move virtual inference to the committed DP master, if it is local."""
        with self._pull_lock:
            desired_spec = self._virtual_specs.get(dp_master_rank)
            self._reconcile_virtual_monitor(desired_spec)
            if desired_spec is None:
                logger.info("DP master rank %d is not a local virtual inference target", dp_master_rank)
                return
            logger.info("Virtual inference target promoted to DP master rank %d", dp_master_rank)

    def stop(self) -> list[int]:
        """Stop virtual inference monitor, then all native process groups (serialized with pull via _pull_lock)."""
        with self._pull_lock:
            self._clear_virtual_monitor()
            return self.supervisor.stop_all()

    def kill_workers(self, endpoint_ids: list[int] | None = None) -> dict[str, list[int]]:
        """SIGKILL VLLM::Worker children for the given endpoints (or all local)."""
        return self.supervisor.kill_workers(endpoint_ids)

    def pid_list(self) -> list[int]:
        return self.supervisor.pid_list()

    def rebind_endpoints_after_restore(self, endpoints: list[Endpoint]) -> dict[int, int]:
        """Remap supervisor runtime keys to start_cmd endpoint ids after host snapshot restore."""
        return self.supervisor.rebind_endpoint_ids([endpoint.id for endpoint in endpoints])

    def runtime_state(self, endpoint: Endpoint, instance_id: int) -> RuntimeState:
        state = self.supervisor.state(endpoint.id, endpoint.ip, int(endpoint.business_port))
        with self._monitor_lock:
            worker = self._virtual_monitor
            if worker is None or not self._endpoint_matches_monitor(worker, endpoint, instance_id):
                return state
        if state != RuntimeState.READY:
            return state
        worker.start()  # Outside monitor lock; may block on subprocess check or thread spawn.
        with self._monitor_lock:
            if self._virtual_monitor is not worker:
                return state  # Monitor replaced/cleared during start(); ignore stale abnormal state.
            if worker.is_abnormal():
                return RuntimeState.UNHEALTHY  # Degrades state only; never kills or restarts the engine.
            return state

    def metrics_target(self, endpoint: Endpoint) -> str | None:
        """Return the native metrics URL for a routable local endpoint."""
        if endpoint.headless:
            return None
        probe = self.supervisor.probe_spec(endpoint.id)
        if probe is None:
            return None
        scheme = "https" if probe.tls_config and probe.tls_config.enable_tls else "http"
        return f"{scheme}://{format_address(endpoint.ip, endpoint.business_port)}/metrics"

    def restart(
        self,
        pd_role_info: PDRole,
        endpoints_info: list[Endpoint],
        instance_id: int,
        master_dp_ip: str,
        d2d_peer_ips: list[str] | None = None,
        node_rank: int = 0,
    ) -> None:
        """Relaunch the native engines in place: stop the old process groups,
        then pull fresh ones. Owns the whole relaunch lifecycle (the Daemon
        stays engine-agnostic).

        The engines inherit this process's stdout/stderr, so every relaunch
        appends to the same container log file — a prominent separator is
        printed between the old and the new engine logs to mark the relaunch
        number.
        """
        logger.info("Restarting native engines for instance %d (stop -> pull)", instance_id)
        self.stop()
        self._log_restart_separator(instance_id)
        self.pull(pd_role_info, endpoints_info, instance_id, master_dp_ip, d2d_peer_ips, node_rank)

    def _log_restart_separator(self, instance_id: int) -> None:
        """Print a prominent separator marking the N-th engine relaunch.

        Engine subprocesses inherit this process's stdout/stderr, so their
        logs accumulate in the same container log file. This banner (printed
        between the old engines' stop and the new engines' pull) makes each
        relaunch clearly delimited and greppable: ``[ENGINE RELAUNCH #N]``.
        """
        self._restart_count += 1
        banner = (
            "\n"
            f"{'=' * 24} [ENGINE RELAUNCH #{self._restart_count}] "
            f"instance_id={instance_id} {time.strftime('%Y-%m-%d %H:%M:%S')} "
            f"{'=' * 24}\n"
        )
        # Straight to the container stdout stream (k8s collects it as the
        # container log file) — independent of this process's logger setup.
        print(banner, flush=True)
        logger.info("Engine relaunch #%d separator printed to container log", self._restart_count)

    def wait_ready(self, endpoints: list[Endpoint], timeout: float | None = None) -> bool:
        """Wait until every native engine's readiness probe succeeds.

        Headless endpoints have no HTTP readiness probe and are excluded.
        An empty HTTP target list succeeds without asserting process liveness.
        The probe hits the engine's business port (the OpenAI API), which only
        accepts connections once the model finished loading.  By default the
        wait uses the longest configured probe startup timeout.  False means
        at least one endpoint did not become ready before the deadline.
        """
        endpoints = [endpoint for endpoint in endpoints if not endpoint.headless]
        if timeout is None:
            startup_timeouts = [
                probe.startup_timeout_seconds
                for endpoint in endpoints
                if (probe := self.supervisor.probe_spec(endpoint.id)) is not None
            ]
            timeout = max(startup_timeouts, default=60.0)
        deadline = time.monotonic() + timeout
        for endpoint in endpoints:
            address = format_address(endpoint.ip, endpoint.business_port)
            logger.info("Waiting for native engine at %s to become ready...", address)
            while time.monotonic() < deadline:
                if self.supervisor.state(endpoint.id, endpoint.ip, int(endpoint.business_port)) == RuntimeState.READY:
                    logger.info("Native engine at %s is ready.", address)
                    break
                time.sleep(1)
            else:
                logger.error("Timed out waiting for native engine at %s to become ready", address)
                return False
        return True

    def health_check(self) -> list:
        """Return deaths ``[(pid, endpoint_id)]`` for the Daemon's death handling.

        The Daemon reports these PIDs and handles the arbitration freeze.
        """
        dead = self.supervisor.dead_pids()
        if not dead:
            return []
        logger.warning("Engine PIDs %s died", [pid for pid, _ in dead])
        return dead

    def _build_virtual_spec(
        self,
        endpoint: Endpoint,
        context: LaunchContext,
        launch_spec: LaunchSpec,
        active_dp_master_rank: int = 0,
    ) -> VirtualInferenceSpec | None:
        """Build a vLLM virtual inference spec, including standby candidates used after DP scale-down."""
        if self.engine_type != "vllm":
            return None
        deploy_config = launch_spec.deploy_config
        if deploy_config is None:
            return None
        health_config = deploy_config.health_check_config

        if not should_enable_vllm_virtual_inference(
            enable_virtual_inference=health_config.enable_virtual_inference,
            dp_rank=context.dp_rank,
            headless=context.headless,
            npu_usage_threshold=health_config.npu_usage_threshold,
            active_dp_master_rank=active_dp_master_rank,
        ):
            return None

        # Gate on final engine launch env (launch_spec.command.env), not NodeManager os.environ.
        raw_log_level = launch_spec.command.env.get(ASCEND_GLOBAL_LOG_LEVEL_ENV)
        if not is_error_ascend_global_log_level(raw_log_level):
            logger.warning(
                "Virtual inference requires ASCEND_GLOBAL_LOG_LEVEL=%s (ERROR); "
                "got %r from final engine launch env. "
                "Not creating vLLM virtual inference monitor.",
                ASCEND_GLOBAL_LOG_LEVEL_ERROR,
                raw_log_level,
            )
            return None

        profile = classify_vllm_dispatch_profile(
            deploy_config.engine_config,
            explicit_profile=deploy_config.dispatch_profile,
        )
        return VirtualInferenceSpec(
            instance_id=context.instance_id,
            endpoint_id=endpoint.id,
            host=endpoint.ip,
            port=int(endpoint.business_port),
            role=context.role,
            engine_type=self.engine_type,
            model_name=deploy_config.model_config.model_name,
            dispatch_profile=profile,
            tls_config=deploy_config.infer_tls_config,
            enabled=True,
            npu_usage_threshold=health_config.npu_usage_threshold,
            max_failure_count=health_config.max_failure_count,
            warmup_timeout_seconds=health_config.virtual_inference_warmup_timeout,
            request_timeout_seconds=float(health_config.virtual_inference_timeout),
        )

    def _reconcile_virtual_monitor(self, desired_spec: VirtualInferenceSpec | None) -> None:
        """Reconcile the single monitor to desired_spec (full spec equality; CAS install after unlocked build)."""
        if desired_spec is None:
            self._stop_detached(self._detach_virtual_monitor())
            return

        with self._monitor_lock:
            expected_current = self._virtual_monitor
            if expected_current is not None and expected_current.spec == desired_spec:
                return

        # Worker build failure must not roll back the engine; detach only if still expected.
        try:
            worker = VirtualInferenceWorker(desired_spec)
        except Exception:  # pylint: disable=broad-except
            logger.exception(
                "Failed to build virtual inference worker for endpoint %s; "
                "virtual inference disabled but engine remains started",
                desired_spec.endpoint_id,
            )
            self._stop_detached(self._detach_virtual_monitor_if_current(expected_current))
            return

        if self._install_virtual_monitor_if_current(expected_current, worker):
            if expected_current is not None:
                self._stop_worker(expected_current)
        else:
            self._stop_worker(worker)  # CAS failed: discard candidate, never overwrite newer monitor.

    def _detach_virtual_monitor(self) -> VirtualInferenceWorker | None:
        """Atomically clear and return the currently installed monitor worker."""
        with self._monitor_lock:
            worker = self._virtual_monitor
            self._virtual_monitor = None
        return worker

    def _detach_virtual_monitor_if_current(
        self, expected: VirtualInferenceWorker | None
    ) -> VirtualInferenceWorker | None:
        """Clear the monitor only if it is still ``expected``; return it or None."""
        with self._monitor_lock:
            if self._virtual_monitor is not expected:
                return None
            self._virtual_monitor = None
            return expected

    def _install_virtual_monitor_if_current(
        self, expected: VirtualInferenceWorker | None, new_worker: VirtualInferenceWorker
    ) -> bool:
        """Install ``new_worker`` only if the current monitor is still ``expected``."""
        with self._monitor_lock:
            if self._virtual_monitor is not expected:
                return False
            self._virtual_monitor = new_worker
            return True

    def _clear_virtual_monitor(self) -> None:
        """Clear the monitor and stop the detached worker outside the lock."""
        self._stop_detached(self._detach_virtual_monitor())

    def _clear_virtual_monitor_if_target_stopped(self, rolled_back_endpoint_ids: list[int]) -> None:
        """Clear the monitor only when this pull stopped its target endpoint (process killed)."""
        with self._monitor_lock:
            worker = self._virtual_monitor
            if worker is None or worker.spec.identity.endpoint_id not in rolled_back_endpoint_ids:
                return
            self._virtual_monitor = None
        self._stop_worker(worker)

    def _stop_detached(self, worker: VirtualInferenceWorker | None) -> None:
        if worker is not None:
            self._stop_worker(worker)

    def _stop_worker(self, worker: VirtualInferenceWorker) -> None:
        try:
            worker.stop()
        except Exception:  # pylint: disable=broad-except
            logger.exception(
                "Failed to stop virtual inference worker for endpoint %s",
                worker.spec.endpoint_id,
            )

    @staticmethod
    def _endpoint_matches_monitor(worker: VirtualInferenceWorker, endpoint: Endpoint, instance_id: int) -> bool:
        """Return whether a runtime probe refers to the current monitor target."""
        identity = worker.spec.identity
        return (
            identity.instance_id == instance_id
            and identity.endpoint_id == endpoint.id
            and identity.host == endpoint.ip
            and identity.port == int(endpoint.business_port)
        )

    def _endpoint_visible_device_ids(self, env: dict, index: int, device_size: int, docker_role_ids: list[str]) -> str:
        """Cards for one engine process.

        A5 Docker role ids already incorporate any explicit selection or offset.
        For other deployments, preserve explicit --start --devices order, or
        fall back to the device-plugin allocation and runtime device discovery.
        """
        if docker_role_ids:
            if not self.enable_multi_endpoints:
                return ",".join(docker_role_ids)
            return calc_endpoint_visible_device_ids(
                index,
                device_size,
                self.parallel_config.local_world_size,
                pod_physical_ids=docker_role_ids,
                single_container_flag=False,
                device_offset=0,
            )
        start_devices = (env.get("MOTOR_START_DEVICES") or "").strip()
        if start_devices:
            return self._slice_start_devices(start_devices, index)
        return calc_endpoint_visible_device_ids(
            index,
            device_size,
            self.parallel_config.local_world_size,
            pod_physical_ids=list_engine_visible_device_ids(env) or None,
            single_container_flag=self.single_container_flag,
            device_offset=self.device_offset,
        )

    def _slice_start_devices(self, start_devices: str, index: int) -> str:
        cards = [part.strip() for part in start_devices.split(",") if part.strip()]
        local_world_size = self.parallel_config.local_world_size
        start = index * local_world_size
        end = start + local_world_size
        if start < 0 or end > len(cards):
            raise ValueError(
                f"MOTOR_START_DEVICES={start_devices!r} has {len(cards)} card(s); "
                f"endpoint index={index} needs {local_world_size} card(s) at offset {start}"
            )
        return ",".join(cards[start:end])

    def _calc_visible_device_ids(self, index: int, device_size: int) -> str:
        local_world_size = self.parallel_config.local_world_size
        start_device_id = index * local_world_size % device_size
        end_device_id = start_device_id + local_world_size
        if end_device_id > device_size:
            device_ids = list(range(start_device_id, device_size)) + list(range(end_device_id - device_size))
        else:
            device_ids = list(range(start_device_id, end_device_id))
        if self.single_container_flag:
            device_ids = [x + self.device_offset for x in device_ids]
        return ",".join(map(str, device_ids))

    @staticmethod
    def _get_d2d_peer_ips(endpoint_id: int, d2d_peer_ips: list[str] | None) -> tuple[str, ...]:
        if not d2d_peer_ips:
            return ()
        endpoint_id_text = str(endpoint_id)
        peers = []
        for entry in d2d_peer_ips:
            encoded_endpoint_id, ip = entry.split(":", 1)
            if encoded_endpoint_id == endpoint_id_text:
                peers.append(ip)
        return tuple(peers)
