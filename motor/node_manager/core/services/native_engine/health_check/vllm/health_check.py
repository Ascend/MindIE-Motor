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
from dataclasses import replace
from http import HTTPStatus
from time import monotonic

from motor.common.http.http_client import SafeHTTPSClient
from motor.common.logger import get_logger
from motor.common.resources.dispatch import classify_vllm_dispatch_profile
from motor.node_manager.core.services.native_engine.health_check.vllm.check_generation_methods.native_generation_monitor import (
    NativeGenerationMonitor,
    NativeGenerationSpec,
)
from motor.node_manager.core.services.native_engine.health_check.vllm.check_generation_methods.virtual_inference import (
    ASCEND_GLOBAL_LOG_LEVEL_ENV,
    ASCEND_GLOBAL_LOG_LEVEL_ERROR,
    VirtualInferenceSpec,
    VirtualInferenceWorker,
    is_error_ascend_global_log_level,
    should_enable_vllm_virtual_inference,
)
from motor.node_manager.core.services.native_engine.health_check.base import EngineHealthCheck
from motor.node_manager.core.services.native_engine.models import LaunchContext, LaunchSpec, ProbeSpec

logger = get_logger(__name__)


class VllmHealthCheck(EngineHealthCheck):
    """Keep generation off the heartbeat path, including during snapshot restore."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation_check_specs: dict[int, NativeGenerationSpec | VirtualInferenceSpec] = {}
        self._virtual_inference_worker: VirtualInferenceWorker | None = None
        self._native_monitors: dict[int, NativeGenerationMonitor] = {}

    def heartbeat_path(self, probe: ProbeSpec) -> str:
        return "/snapshot/health" if probe.snapshot else "/health"

    def check_heartbeat(self, client: SafeHTTPSClient, probe: ProbeSpec) -> bool:
        response = client.do_get(self.heartbeat_path(probe))
        if probe.snapshot:
            if response.status_code == HTTPStatus.ACCEPTED:
                return False
            if response.status_code != HTTPStatus.OK:
                raise RuntimeError("Unexpected snapshot health status: %s" % response.status_code)
        return True

    def _get_generation_monitor(self, endpoint_id: int) -> NativeGenerationMonitor | VirtualInferenceWorker | None:
        """Caller must hold self._lock."""
        spec = self._generation_check_specs.get(endpoint_id)
        if isinstance(spec, NativeGenerationSpec):
            return self._native_monitors.get(endpoint_id)
        if isinstance(spec, VirtualInferenceSpec):
            worker = self._virtual_inference_worker
            if worker is not None and worker.spec == spec:
                return worker
        return None

    def check_generation(self, endpoint_id: int, host: str, port: int, instance_id: int) -> bool:
        with self._lock:
            monitor = self._get_generation_monitor(endpoint_id)
            if monitor is None:
                return True
            spec = monitor.spec
            if (spec.endpoint_id, spec.host, spec.port, spec.instance_id) != (endpoint_id, host, port, instance_id):
                return True

        # The legacy worker may check HDK support during start. Ignore stale results after promotion.
        monitor.start()
        with self._lock:
            current_monitor = self._get_generation_monitor(endpoint_id)
            return current_monitor is not monitor or not monitor.is_abnormal()

    def configure(self, launches: list[tuple[LaunchContext, LaunchSpec]]) -> None:
        specs: dict[int, NativeGenerationSpec | VirtualInferenceSpec] = {}
        for context, launch in launches:
            try:
                spec = self._build_generation_spec(context, launch)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("Skipping generation check for endpoint %s: %s", context.dp_rank, exc)
                continue
            if spec is not None:
                specs[context.dp_rank] = spec

        self._apply_generation_specs(specs)

    def rebind_endpoints(self, mapping: dict[int, int], targets: dict[int, tuple[str, int]], instance_id: int) -> None:
        specs = {}
        with self._lock:
            for old_id, new_id in mapping.items():
                spec = self._generation_check_specs.get(old_id)
                if spec is not None and new_id in targets:
                    host, port = targets[new_id]
                    specs[new_id] = replace(spec, instance_id=instance_id, endpoint_id=new_id, host=host, port=port)
        self._apply_generation_specs(specs)

    def _apply_generation_specs(self, specs: dict[int, NativeGenerationSpec | VirtualInferenceSpec]) -> None:
        if not specs:
            self.stop()
            return

        # All endpoints in a deployment use the same generation check mode.
        if isinstance(next(iter(specs.values())), VirtualInferenceSpec):
            with self._lock:
                self._generation_check_specs = specs
            self.promote(0)
            return

        with self._lock:
            # PID collection can remove ranks while the new monitors are being built.
            self._generation_check_specs = specs.copy()
            previous, self._native_monitors = self._native_monitors, {}

        for monitor in previous.values():
            self._stop_monitor(monitor)
        for spec in specs.values():
            if isinstance(spec, NativeGenerationSpec):
                self._install_native_monitor(spec)

    def _install_native_monitor(self, spec: NativeGenerationSpec) -> None:
        try:
            monitor = NativeGenerationMonitor(spec)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Cannot create native generation monitor for endpoint %s: %s", spec.endpoint_id, exc)
            return
        with self._lock:
            # PID collection can invalidate this endpoint during construction.
            if self._generation_check_specs.get(spec.endpoint_id) is spec:
                self._native_monitors[spec.endpoint_id] = monitor

    def promote(self, dp_master_rank: int) -> None:
        """Only legacy virtual inference follows the DP master."""
        with self._lock:
            spec = self._generation_check_specs.get(dp_master_rank)
            worker = self._virtual_inference_worker
            if worker is None and not isinstance(spec, VirtualInferenceSpec):
                return
            if worker is not None and worker.spec == spec:
                return

        # PID collection and heartbeats must not wait for worker construction.
        new_worker = None
        try:
            if isinstance(spec, VirtualInferenceSpec):
                new_worker = VirtualInferenceWorker(spec)
        except Exception:  # pylint: disable=broad-except
            logger.exception("Cannot create generation monitor for endpoint %s", dp_master_rank)

        with self._lock:
            # Service serializes promotions, but an unexpected exit can invalidate the target.
            previous_worker = self._virtual_inference_worker
            self._virtual_inference_worker = (
                new_worker if self._generation_check_specs.get(dp_master_rank) is spec else None
            )
        self._stop_monitor(previous_worker)

    def pause_generation_checks(self, lease_sec: float) -> None:
        with self._lock:
            # On release, keep the timestamp to ignore probes that spanned the entire lease.
            deadline = monotonic() + lease_sec
            for monitor in self._native_monitors.values():
                monitor.paused_until = max(monitor.paused_until, deadline) if lease_sec else deadline

    def on_endpoint_removed(self, endpoint_id: int) -> None:
        # Legacy workers stay registered until rollback, promotion, reconfiguration or explicit stop.
        with self._lock:
            if isinstance(self._generation_check_specs.get(endpoint_id), NativeGenerationSpec):
                del self._generation_check_specs[endpoint_id]
            monitor = self._native_monitors.pop(endpoint_id, None)
        if monitor is not None:
            monitor.cancel()

    def stop(self, endpoint_id: int | None = None) -> None:
        with self._lock:
            if endpoint_id is None:
                self._generation_check_specs.clear()
                native_monitors = list(self._native_monitors.values())
                self._native_monitors.clear()
            else:
                self._generation_check_specs.pop(endpoint_id, None)
                native_monitor = self._native_monitors.pop(endpoint_id, None)
                native_monitors = [native_monitor] if native_monitor is not None else []
            virtual_inference_worker = self._virtual_inference_worker
            if virtual_inference_worker is not None and (
                endpoint_id is None or virtual_inference_worker.spec.endpoint_id == endpoint_id
            ):
                self._virtual_inference_worker = None
            else:
                virtual_inference_worker = None
        for monitor in native_monitors:
            self._stop_monitor(monitor)
        self._stop_monitor(virtual_inference_worker)

    @staticmethod
    def _stop_monitor(monitor: NativeGenerationMonitor | VirtualInferenceWorker | None) -> None:
        if monitor is None:
            return
        try:
            monitor.stop()
        except Exception:  # pylint: disable=broad-except
            logger.exception("Cannot stop generation monitor for endpoint %s", monitor.spec.endpoint_id)

    @staticmethod
    def _build_generation_spec(
        context: LaunchContext, launch: LaunchSpec
    ) -> NativeGenerationSpec | VirtualInferenceSpec | None:
        deploy_config = launch.deploy_config
        if deploy_config is None:
            return None
        health_config = deploy_config.health_check_config

        if health_config.use_native_health_generate:
            if not health_config.enable_virtual_inference or context.headless:
                return None
            # vLLM sets TRITON_CACHE_AUTOTUNING to "1" on import unless explicitly configured.
            cache_autotuning = launch.command.env.get("TRITON_CACHE_AUTOTUNING", "1") == "1"
            return NativeGenerationSpec(
                instance_id=context.instance_id,
                endpoint_id=context.dp_rank,
                host=context.host,
                port=context.business_port,
                tls_config=deploy_config.infer_tls_config,
                max_failure_count=health_config.max_failure_count,
                request_timeout_seconds=health_config.virtual_inference_timeout,
                timeout_grace_seconds=(
                    0.0 if context.is_relaunch and cache_autotuning else health_config.health_generate_grace_seconds
                ),
            )

        if not should_enable_vllm_virtual_inference(
            enable_virtual_inference=health_config.enable_virtual_inference,
            dp_rank=context.dp_rank,
            headless=context.headless,
            npu_usage_threshold=health_config.npu_usage_threshold,
            active_dp_master_rank=context.dp_rank,
        ):
            return None

        # Gate on final engine launch env (launch.command.env), not NodeManager os.environ.
        raw_log_level = launch.command.env.get(ASCEND_GLOBAL_LOG_LEVEL_ENV)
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
            endpoint_id=context.dp_rank,
            host=context.host,
            port=context.business_port,
            role=context.role,
            engine_type="vllm",
            model_name=deploy_config.model_config.model_name,
            dispatch_profile=profile,
            tls_config=deploy_config.infer_tls_config,
            enabled=True,
            npu_usage_threshold=health_config.npu_usage_threshold,
            max_failure_count=health_config.max_failure_count,
            warmup_timeout_seconds=health_config.virtual_inference_warmup_timeout,
            request_timeout_seconds=float(health_config.virtual_inference_timeout),
        )
