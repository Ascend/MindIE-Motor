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
Observability server: runs in a dedicated Obs process (spawned by CoordinatorDaemon via
ObsProcessManager).  Provides metrics, request counts, completion status, and other
observability endpoints.  Designed to host OpenTelemetry and other observability
tooling in the future.
"""

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import TypeVar

import uvicorn
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ValidationError

from motor.common.logger import get_logger
from motor.common.http.cert_util import CertUtil
from motor.common.utils.net import format_address
from motor.config.coordinator import CoordinatorConfig, MGMT_API_KEY_HEADER
from motor.coordinator.api_server.base_server import BaseCoordinatorServer
from motor.coordinator.api_server.app_builder import AppBuilder
from motor.coordinator.domain.probe import is_master_from_role_shm
from motor.coordinator.metrics.metrics_collector import MetricsCollector, parse_metric_text
from motor.coordinator.metrics.runtime_guard_pipeline import RuntimeGuardPipeline
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.fault_tolerance.probe.router_probe import InternalRouterProbe
from motor.coordinator.domain.agent_hint import AgentStatusHint
from motor.coordinator.profiling.models import (
    ProfilingStartRequest,
    ProfilingTargetSelector,
)
from motor.coordinator.profiling.service import ProfilingError, ProfilingService
from motor.coordinator.scheduler.runtime.agent_hint_lifecycle import CentralAgentLifecycle
from motor.coordinator.scheduler.runtime.agent_hint_metrics import (
    KvcMetricsShmReader,
    kvc_metrics_to_motor_metrics,
)
from motor.coordinator.scheduler.runtime import SchedulerConnectionManager
from motor.coordinator.scheduler.runtime.kv_usage import KvUsageShmPublisher
from motor.coordinator.scheduler.runtime.scheduler_metrics import (
    SchedulerMetricsShmReader,
    sched_metrics_snapshot_to_motor_metrics,
)
from motor.coordinator.metrics.request_lifecycle_metrics import (
    DEFAULT_REQ_LIFECYCLE_SHM_NAME,
    RequestLifecycleMetricsShmReader,
    RequestLifecycleRateTracker,
    merge_request_lifecycle_snapshots,
    request_lifecycle_slots_to_motor_metrics,
)
from motor.coordinator.scheduler.runtime.scheduling_obs_metrics import (
    DEFAULT_SCHED_OBS_SHM_NAME,
    SchedulingObsMetricsShmReader,
    merge_scheduling_obs_snapshots,
    scheduling_obs_slots_to_motor_metrics,
)
from motor.common.resources.instance import Instance

logger = get_logger(__name__)

_PROFILING_MAX_BODY_BYTES = 1024 * 1024
_PROFILING_DETAIL_LIMIT = 512
_ProfilingModel = TypeVar("_ProfilingModel", bound=BaseModel)


class _SchedulerInstanceProvider:
    """Expose the live instance view to MetricsCollector in the Obs process.

    The Obs process has no /instances/refresh handler to feed a local
    InstanceManager, so it reads instances from the scheduler client, which
    subscribes to the scheduler's instance-change pub and keeps the cache fresh.
    """

    def __init__(self, connection: SchedulerConnectionManager):
        self._connection = connection

    async def get_all_instances(self) -> tuple[dict[int, Instance], dict[int, Instance]]:
        client = self._connection.get_client()
        if client is None:
            return {}, {}
        available = await client.get_available_instances(None)
        return available, {}


class ObservabilityServer(BaseCoordinatorServer):
    """
    Observability plane: runs in the Obs process only.
    Provides metrics and observability endpoints.
    """

    def __init__(
        self,
        config: CoordinatorConfig | None = None,
        daemon_pid: int | None = None,
    ):
        if config is None:
            config = CoordinatorConfig()
        super().__init__(config)
        self._daemon_pid = daemon_pid
        self._obs_ssl_config = self.coordinator_config.mgmt_tls_config
        self._mgmt_api_key_config = self.coordinator_config.mgmt_api_key_config
        self._mgmt_api_key = self._load_mgmt_api_key()

        # Connect to the scheduler the same way Inference/Mgmt servers do, so the
        # client subscribes to the scheduler's instance-change pub and keeps a live view.
        self._scheduler_connection = SchedulerConnectionManager.from_config(config)
        self._instance_provider = _SchedulerInstanceProvider(self._scheduler_connection)
        self._profiling_service = ProfilingService(
            config=config.profiling_config,
            tls_config=config.infer_tls_config,
            instances_provider=self._get_profiling_instances,
        )
        self._runtime_guard_request_manager = RequestManager(config)
        status_cfg = config.agent_status_config
        self._central_lifecycle = (
            CentralAgentLifecycle(
                session_ttl_s=status_cfg.session_ttl_s,
                max_sessions=status_cfg.max_sessions,
                kvc_config=config.kvc_lifecycle_config,
            )
            if (status_cfg.enabled or config.kvc_lifecycle_config.enabled) and status_cfg.central_lifecycle
            else None
        )
        self._sched_metrics_reader = None
        self._kvc_metrics_readers: dict[int, KvcMetricsShmReader] = {}
        self._req_lifecycle_readers: dict[int, RequestLifecycleMetricsShmReader] = {}
        self._req_lifecycle_rate_tracker = RequestLifecycleRateTracker()
        self._sched_obs_readers: dict[int, SchedulingObsMetricsShmReader] = {}
        self._app_builder = AppBuilder(config)
        self.observability_app = self._app_builder.create_observability_app(lifespan=self._lifespan)
        self._register_routes()

    @asynccontextmanager
    async def _lifespan(self, app: FastAPI):
        logger.info("Observability server is starting...")
        await self._scheduler_connection.connect()
        self._wire_central_lifecycle()
        try:
            MetricsCollector().set_event_loop(asyncio.get_running_loop())
            MetricsCollector().set_scheduler_provider(lambda: self._instance_provider)

            def runtime_guard_probe():
                scheduler = self._scheduler_connection.get_client()
                if scheduler is None:
                    return None
                return InternalRouterProbe(self.coordinator_config, scheduler, self._runtime_guard_request_manager)

            if self.coordinator_config.runtime_guard_enabled:
                MetricsCollector().set_runtime_guard_pipeline(
                    RuntimeGuardPipeline(
                        parser=parse_metric_text,
                        scheduler_provider=self._scheduler_connection.get_client,
                        probe_provider=runtime_guard_probe,
                        config_provider=lambda: self.coordinator_config,
                    )
                )
            logger.info(
                "[PrecisionDetection] runtime guard metrics enabled=%s", self.coordinator_config.runtime_guard_enabled
            )
            # 复用 MetricsCollector 已抓取的指标：把 kv_cache_usage_perc 发布到共享内存，
            # 供 SchedulerServer/worker 读取，避免调度侧再单独查询引擎 /metrics。
            MetricsCollector().set_kv_usage_publisher(KvUsageShmPublisher(self._get_kv_usage_shm_name).publish)
            # 读取 SchedulerServer 发布的调度指标（cnt/fresh_load/a_tokens）并输出为 motor: 指标。
            MetricsCollector().set_sched_metrics_provider(self._provide_exported_metrics)
            MetricsCollector().start()
        except Exception as e:
            logger.warning("Ignored error setting up metrics collector: %s", e)
        try:
            yield
        except asyncio.CancelledError:
            logger.info("Observability server startup was cancelled")
        except Exception as e:
            logger.error("Observability server startup failed: %s", e)
            raise
        finally:
            logger.info("Observability server is shutting down...")
            try:
                MetricsCollector().stop()
            except Exception as e:
                logger.warning("Ignored error stopping metrics collector: %s", e)
            if getattr(self, "_sched_metrics_reader", None) is not None:
                try:
                    self._sched_metrics_reader.detach()
                except Exception as e:
                    logger.warning("Ignored error detaching sched metrics reader: %s", e)
                self._sched_metrics_reader = None
            for reader in list(getattr(self, "_kvc_metrics_readers", {}).values()):
                try:
                    reader.detach()
                except Exception as e:
                    logger.warning("Ignored error detaching kvc metrics reader: %s", e)
            if hasattr(self, "_kvc_metrics_readers"):
                self._kvc_metrics_readers.clear()
            for reader in list(getattr(self, "_req_lifecycle_readers", {}).values()):
                try:
                    reader.detach()
                except Exception as e:
                    logger.warning("Ignored error detaching req lifecycle metrics reader: %s", e)
            if hasattr(self, "_req_lifecycle_readers"):
                self._req_lifecycle_readers.clear()
            for reader in list(getattr(self, "_sched_obs_readers", {}).values()):
                try:
                    reader.detach()
                except Exception as e:
                    logger.warning("Ignored error detaching sched obs metrics reader: %s", e)
            if hasattr(self, "_sched_obs_readers"):
                self._sched_obs_readers.clear()
            if self._central_lifecycle is not None:
                await self._central_lifecycle.aclose()
            await self._scheduler_connection.disconnect()

    def _provide_sched_metrics(self) -> list:
        """Return the SchedulerServer's scheduling metrics as ``motor:*`` Metric objects.

        Attaches lazily to the scheduling-metrics shm (name received via the scheduler
        client), and returns [] until the shm is available. KVC counters stay on this
        path when the shm is missing. Request-lifecycle and scheduling observation metrics are added separately.
        """
        shm_name = self._get_sched_metrics_shm_name()
        if not shm_name:
            return self._provide_kvc_metrics()
        reader = getattr(self, "_sched_metrics_reader", None)
        if reader is None or reader.shm_name != shm_name:
            if reader is not None:
                try:
                    reader.detach()
                except Exception as e:
                    logger.warning("Ignored error detaching sched metrics reader: %s", e)
            reader = SchedulerMetricsShmReader(shm_name)
            try:
                reader.attach()
            except FileNotFoundError:
                logger.debug("Sched metrics shm %s not ready yet, will retry", shm_name)
                self._sched_metrics_reader = None
                # Sched shm can lag behind KVC; keep exporting KVC counters instead
                # of dropping them from /metrics.
                return self._provide_kvc_metrics()
            self._sched_metrics_reader = reader
        metrics = sched_metrics_snapshot_to_motor_metrics(reader.read_snapshot())
        metrics.extend(self._provide_kvc_metrics())
        return metrics

    def _provide_exported_metrics(self) -> list:
        """MetricsCollector callback: scheduler/KVC, request lifecycle, and scheduling observation."""
        metrics = list(self._provide_sched_metrics() or [])
        try:
            metrics.extend(self._provide_req_lifecycle_metrics())
        except Exception as e:
            logger.warning("request lifecycle metrics unavailable: %s", e)
        try:
            metrics.extend(self._provide_sched_obs_metrics())
        except Exception as e:
            logger.warning("scheduling observation metrics unavailable: %s", e)
        return metrics

    def _provide_req_lifecycle_metrics(self) -> list:
        """Read and aggregate per-worker Coordinator request lifecycle metrics."""
        config = getattr(self, "coordinator_config", None)
        workers_cfg = getattr(config, "inference_workers_config", None)
        workers = max(1, int(getattr(workers_cfg, "num_workers", 1) or 1))
        readers = getattr(self, "_req_lifecycle_readers", None)
        if readers is None:
            readers = {}
            self._req_lifecycle_readers = readers
        rate_tracker = getattr(self, "_req_lifecycle_rate_tracker", None)
        if rate_tracker is None:
            rate_tracker = RequestLifecycleRateTracker()
            self._req_lifecycle_rate_tracker = rate_tracker
        snapshots: list[tuple[int, ...]] = []
        for worker_index in range(workers):
            shm_name = f"{DEFAULT_REQ_LIFECYCLE_SHM_NAME}_{worker_index}"
            reader = readers.get(worker_index)
            if reader is None or reader.shm_name != shm_name:
                if reader is not None:
                    reader.detach()
                reader = RequestLifecycleMetricsShmReader(shm_name)
                if not reader.attach():
                    readers.pop(worker_index, None)
                    continue
                readers[worker_index] = reader
            snap = reader.read()
            if snap is not None:
                snapshots.append(snap)
        if not snapshots:
            return []
        return request_lifecycle_slots_to_motor_metrics(
            merge_request_lifecycle_snapshots(snapshots),
            rate_tracker=rate_tracker,
        )

    def _provide_sched_obs_metrics(self) -> list:
        """Read per-worker scheduling & KV attribution metrics from shared memory."""
        config = getattr(self, "coordinator_config", None)
        workers_cfg = getattr(config, "inference_workers_config", None)
        workers = max(1, int(getattr(workers_cfg, "num_workers", 1) or 1))
        readers = getattr(self, "_sched_obs_readers", None)
        if readers is None:
            readers = {}
            self._sched_obs_readers = readers
        snapshots: list[list[int]] = []
        for worker_index in range(workers):
            shm_name = f"{DEFAULT_SCHED_OBS_SHM_NAME}_{worker_index}"
            reader = readers.get(worker_index)
            if reader is None or reader.shm_name != shm_name:
                if reader is not None:
                    reader.detach()
                reader = SchedulingObsMetricsShmReader(shm_name)
                if not reader.attach():
                    readers.pop(worker_index, None)
                    continue
                readers[worker_index] = reader
            snap = reader.read()
            if snap is not None:
                snapshots.append(snap)
        if not snapshots:
            return []
        return scheduling_obs_slots_to_motor_metrics(merge_scheduling_obs_snapshots(snapshots))

    def _provide_kvc_metrics(self) -> list:
        """Append KVC counters from the single central owner or per-worker shm."""
        if self._central_lifecycle is not None:
            stats = self._central_lifecycle.stats()
            return kvc_metrics_to_motor_metrics(stats, scope="central") if stats else []
        kvc_cfg = self.coordinator_config.kvc_lifecycle_config
        base_name = kvc_cfg.metrics_shm_name if kvc_cfg.enabled else ""
        if not base_name:
            return []
        workers = max(1, int(getattr(self.coordinator_config.inference_workers_config, "num_workers", 1) or 1))
        metrics: list = []
        readers = getattr(self, "_kvc_metrics_readers", None)
        if readers is None:
            readers = {}
            self._kvc_metrics_readers = readers
        for worker_index in range(workers):
            shm_name = f"{base_name}_{worker_index}"
            reader = readers.get(worker_index)
            if reader is None or reader.shm_name != shm_name:
                if reader is not None:
                    reader.detach()
                reader = KvcMetricsShmReader(shm_name)
                if not reader.attach():
                    readers.pop(worker_index, None)
                    continue
                readers[worker_index] = reader
            metrics.extend(kvc_metrics_to_motor_metrics(reader.read(), worker_index=worker_index))
        return metrics

    def _get_sched_metrics_shm_name(self) -> str | None:
        """Return the scheduler-metrics shm name from the scheduler client, or None."""
        client = self._scheduler_connection.get_client()
        if client is None:
            return None
        return client.sched_metrics_shm_name

    def _get_kv_usage_shm_name(self) -> str | None:
        """Return the kv usage shm name from the scheduler client, or None.

        The Obs scheduler client receives ``kv_usage_shm_name`` in the
        GET_AVAILABLE_INSTANCES response and attaches a KvUsageShmReader; reuse that
        name so the publisher writes into the same region SchedulerServer created.
        """
        client = self._scheduler_connection.get_client()
        if client is None:
            return None
        return client.kv_usage_shm_name

    async def _get_profiling_instances(self) -> dict[int, Instance]:
        """Return the live available-instance view used to resolve profiling targets.

        The Obs process has no local InstanceManager, so it reuses the scheduler
        client cache — the same source MetricsCollector scrapes.
        """
        available, _ = await self._instance_provider.get_all_instances()
        return available

    def _verify_profiling_access(self, request: Request) -> None:
        """Gate the profiling API behind its config switch, master role and management key."""
        if not self.coordinator_config.profiling_config.enable:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    "Profiling API is not enabled. Set "
                    "motor_coordinator_config.profiling_config.enable=true to enable it."
                ),
            )
        if self.coordinator_config.standby_config.enable_master_standby and not is_master_from_role_shm():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Coordinator is not master; trigger profiling on the master Coordinator",
            )
        self._verify_mgmt_api_key(request)

    async def _parse_profiling_request(self, request: Request, model_class: type[_ProfilingModel]) -> _ProfilingModel:
        """Parse and validate one profiling request body."""
        raw_body = bytearray()
        async for chunk in request.stream():
            if len(raw_body) + len(chunk) > _PROFILING_MAX_BODY_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Request body exceeds {_PROFILING_MAX_BODY_BYTES} bytes",
                )
            raw_body.extend(chunk)
        if not raw_body:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Request body cannot be empty",
            )
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid JSON format: {str(e)}",
            ) from e
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Request body must be a JSON object",
            )
        try:
            return model_class.model_validate(body)
        except ValidationError as e:
            detail = f"Invalid profiling request: {e}"
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=detail[:_PROFILING_DETAIL_LIMIT],
            ) from e

    def _register_routes(self):
        @self.observability_app.get("/instances")
        async def list_instances(request: Request):
            self._verify_mgmt_api_key(request)
            client = self._scheduler_connection.get_client()
            if client is None:
                raise HTTPException(status_code=503, detail="Coordinator control plane is unavailable")
            try:
                instance_status = await client.get_instance_status()
            except Exception as e:
                logger.warning("Failed to fetch instance status from management process: %s", e)
                instance_status = None
            if instance_status is None:
                raise HTTPException(status_code=503, detail="Coordinator instance status is unavailable")
            return instance_status

        @self.observability_app.get("/metrics")
        async def get_metrics(request: Request):
            metrics_type = request.query_params.get("type", "full")
            role = request.query_params.get("role", None)
            metrics_format = request.query_params.get("format", "prometheus")
            try:
                result = MetricsCollector().get_metrics(
                    metrics_type=metrics_type,
                    role=role,
                    metrics_format=metrics_format,
                )
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            if isinstance(result, str):
                return PlainTextResponse(content=result)
            return JSONResponse(content=result)

        @self.observability_app.get("/instance/metrics")
        async def get_instance_metrics():
            return PlainTextResponse(
                content=("# /instance/metrics is deprecated. Use GET /metrics?type=instance instead.\n"),
                status_code=410,
            )

        @self.observability_app.get("/health")
        async def health():
            return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}

        @self.observability_app.post("/profiling/start")
        async def start_profiling(request: Request):
            """Start profiling on the selected service/instance/DP/role targets."""
            self._verify_profiling_access(request)
            payload = await self._parse_profiling_request(request, ProfilingStartRequest)
            try:
                return await self._profiling_service.start(payload)
            except ProfilingError as e:
                raise HTTPException(status_code=e.status_code, detail=e.message) from e

        @self.observability_app.post("/profiling/stop")
        async def stop_profiling(request: Request):
            """Stop profiling on the selected live targets."""
            self._verify_profiling_access(request)
            payload = await self._parse_profiling_request(request, ProfilingTargetSelector)
            try:
                return await self._profiling_service.stop(payload)
            except ProfilingError as e:
                raise HTTPException(status_code=e.status_code, detail=e.message) from e

        if self._central_lifecycle is not None:

            @self.observability_app.post("/internal/agent-status")
            async def central_agent_status_report(request: Request):
                self._wire_central_lifecycle()
                try:
                    raw = await request.body()
                    if not raw:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST, detail="Request body cannot be empty"
                        )
                    body = json.loads(raw.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError) as e:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid JSON format: {str(e)}"
                    ) from e
                if not isinstance(body, dict):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST, detail="Request body must be a JSON object"
                    )
                session = body.get("session")
                status_data = body.get("agent_status")
                if not isinstance(session, dict) or not isinstance(status_data, dict):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Both 'session' and 'agent_status' must be JSON objects",
                    )
                session_id = session.get("session_id")
                if not isinstance(session_id, str) or not session_id:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="session.session_id is required",
                    )
                raw_epoch = session.get("epoch")
                if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool):
                    epoch: int | None = max(0, raw_epoch)
                else:
                    epoch = None
                dispatch_action = body.get("dispatch_action", True)
                if not isinstance(dispatch_action, bool):
                    dispatch_action = True
                raw_inband_edits = body.get("inband_edits")
                inband_edits: tuple[str, ...] | None = None
                if isinstance(raw_inband_edits, list):
                    inband_edits = tuple(
                        edit_type
                        for edit_type in raw_inband_edits
                        if isinstance(edit_type, str) and edit_type in {"offload", "prefetch", "evict"}
                    )
                try:
                    agent_status = AgentStatusHint.model_validate(status_data)
                except ValidationError as e:
                    logger.warning(
                        "central agent_status event rejected (field-level invalid): session_id=%s error=%s",
                        session_id,
                        e,
                    )
                    return {"status": "ok", "applied": False, "reason": "invalid_agent_status"}
                result = await self._central_lifecycle.apply(
                    session_id,
                    agent_status.state,
                    epoch=epoch,
                    reason=agent_status.reason,
                    tools=[tool.model_dump(exclude_none=True) for tool in agent_status.tools],
                    state_since_ms=agent_status.state_since_ms,
                    finalize_release=self._release_central_session_pins,
                    dispatch_action=dispatch_action,
                    inband_edits=inband_edits,
                )
                logger.info(
                    "central agent_status event session_id=%s state=%s epoch=%s applied=%s reason=%s previous=%s",
                    session_id,
                    agent_status.state,
                    epoch,
                    result["applied"],
                    result["reason"],
                    result["previous_state"],
                )
                return result

            @self.observability_app.get("/internal/agent-status")
            async def central_agent_status_query(request: Request):
                session_id = request.query_params.get("session_id")
                if not session_id:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="session_id query parameter is required",
                    )
                record = self._central_lifecycle.get(session_id)
                if record is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"No agent status record for session_id={session_id}",
                    )
                return record

    def _wire_central_lifecycle(self) -> None:
        """Attach the Obs-owned lifecycle to the scheduler client (lazy)."""
        if self._central_lifecycle is None:
            return
        client = self._scheduler_connection.get_client()
        if client is None:
            return
        self._central_lifecycle.set_sender(client.send_session_manage_request)

    async def _release_central_session_pins(self, session_id: str, epoch: int | None = None) -> None:
        """Finalize cleanup on the owner: local drop plus fleet-wide PUB."""
        client = self._scheduler_connection.get_client()
        if client is None:
            logger.warning(
                "central agent_status finalize: scheduler client unavailable, pins kept: session_id=%s",
                session_id,
            )
            return
        dropped = client.drop_session_pins(session_id)
        logger.info(
            "central agent_status finalize released session pins: session_id=%s dropped=%d",
            session_id,
            dropped,
        )
        await client.report_agent_status(session_id, "finalize", epoch)

    async def run(self) -> None:
        config_kwargs = self.create_base_uvicorn_config(
            self.observability_app,
            self.coordinator_config.api_config.coordinator_api_host,
            self.coordinator_config.api_config.coordinator_obs_port,
        )
        self.apply_timeout_to_config(config_kwargs)
        uv_config = uvicorn.Config(**config_kwargs)
        uv_config.load()
        if self._obs_ssl_config and self._obs_ssl_config.enable_tls:
            obs_ssl_context = CertUtil.create_ssl_context(tls_config=self._obs_ssl_config)
            if obs_ssl_context:
                uv_config.ssl = obs_ssl_context
                logger.info(
                    "Starting observability API server on https://%s",
                    format_address(
                        self.coordinator_config.api_config.coordinator_api_host,
                        self.coordinator_config.api_config.coordinator_obs_port,
                    ),
                )
            else:
                logger.warning(
                    "Failed to create SSL context for observability API server on %s, "
                    "falling back to HTTP. Check certificate and key file paths.",
                    format_address(
                        self.coordinator_config.api_config.coordinator_api_host,
                        self.coordinator_config.api_config.coordinator_obs_port,
                    ),
                )
        server = uvicorn.Server(uv_config)
        await server.serve()

    def _apply_config_changes(self, new_config: CoordinatorConfig) -> None:
        self._obs_ssl_config = new_config.mgmt_tls_config
        new_mgmt_api_key_config = new_config.mgmt_api_key_config
        new_mgmt_api_key = new_mgmt_api_key_config.load_api_key() if new_mgmt_api_key_config.enable_api_key else ""
        self._mgmt_api_key_config = new_mgmt_api_key_config
        self._mgmt_api_key = new_mgmt_api_key
        self._profiling_service.update_config(new_config.profiling_config, new_config.infer_tls_config)
        if self._central_lifecycle is not None:
            status_cfg = new_config.agent_status_config
            self._central_lifecycle.update_limits(status_cfg.session_ttl_s, status_cfg.max_sessions)

    def _load_mgmt_api_key(self) -> str:
        if not self._mgmt_api_key_config.enable_api_key:
            return ""
        return self._mgmt_api_key_config.load_api_key()

    def _verify_mgmt_api_key(self, request: Request) -> None:
        if not self._mgmt_api_key_config.enable_api_key:
            return
        api_key = request.headers.get(MGMT_API_KEY_HEADER)
        if not api_key:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Missing {MGMT_API_KEY_HEADER} header",
            )
        if not secrets.compare_digest(api_key.encode("utf-8"), self._mgmt_api_key.encode("utf-8")):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid management API key")
