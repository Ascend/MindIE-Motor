# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import asyncio
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from collections.abc import Callable
from typing import Any
from functools import wraps

import uvicorn
from fastapi import Body, FastAPI, Request, HTTPException, status
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp

from motor.common.resources import (
    AdoptInstanceMsg,
    HeartbeatMsg,
    RegisterMsg,
    InsStatus,
    Instance,
    ReadOnlyInstance,
    ReregisterMsg,
    TerminateInstanceMsg,
    PDSwitchMsg,
)
from motor.common.standby.standby_manager import StandbyManager, StandbyRole
from motor.common.http.cert_util import CertUtil
from motor.common.http.error_normalization import HTTPErrorNormalizationMiddleware
from motor.common.logger import get_logger, ApiAccessFilter
from motor.common.http.http_response import (
    format_success_response,
    raise_bad_request,
    raise_http_exception,
    raise_internal_error,
)
from motor.common.utils.net import format_address
from motor.common.alarm.alarm import Alarm
from motor.common.alarm.deserialize import deserialize_incoming_record
from motor.common.alarm.master_to_slave_event import MASTER_TO_SLAVE_EVENT_CONFIGS, MasterToSlaveComponent
from motor.config.controller import ControllerConfig
from motor.controller.api_client.coordinator_api_client import CoordinatorApiClient
from motor.controller.api_client.node_manager_api_client import NodeManagerApiClient
from motor.controller.observability.observability import Observability
from motor.controller.core.instance_assembler import AdoptRejected, InstanceAssembler
from motor.controller.core.instance_manager import InstanceManager
from motor.controller.core.pd_switch_manager import (
    PDSwitchBadRequestError,
    PDSwitchConflictError,
    PDSwitchManager,
)
from motor.controller.fault_tolerance.engine_recovery.serving import ServingOverlay
from motor.controller.fault_tolerance.fault_manager import FaultManager
from motor.controller.fault_tolerance.engine_recovery.runtime import FtPhase, FtRuntime, get_ft_runtime_store
from motor.controller.fault_tolerance.fault_types import FaultInfo
from motor.controller.core.recovery_service import (
    complete_precision_pd_group_recovery,
    is_precision_raise_alarm,
    terminate_instance_for_recovery,
)
from motor.controller.observability.inventory.inventory_collector import (
    InventoryCollector,
)

logger = get_logger(__name__)

# Reported by a Coordinator the moment it takes over as master. Its Scheduler pool is
# empty at that point, so this is the earliest reliable trigger to push instances.
_COORDINATOR_FAILOVER_ALARM_ID = MASTER_TO_SLAVE_EVENT_CONFIGS[MasterToSlaveComponent.COORDINATOR].alarm_id


def observability_enabled_required(func: Callable):
    @wraps(func)
    async def wrapper(self, *args, **kwargs):
        if not self.enable_observability_api:
            return raise_internal_error(message="Observability is not enabled.")
        return await func(self, *args, **kwargs)

    return wrapper


_RESUME_TASK_TIMEOUT_SECONDS = 1800
_RESUME_RESULT_TTL_SECONDS = 60
_FAULT_TOLERANCE_STATUS_PATH = "/controller/fault_tolerance/status"


class FaultToleranceStatusAccessFilter(logging.Filter):
    """Hide successful status polling while retaining failures and control requests."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if record.name != "uvicorn.access" or not isinstance(args, tuple) or len(args) != 5:
            return True
        _, method, path, _, status_code = args
        return not (
            record.levelno < logging.WARNING
            and method == "GET"
            and isinstance(path, str)
            and path.split("?", 1)[0] == _FAULT_TOLERANCE_STATUS_PATH
            and status_code == 200
        )


class ControllerAPI:
    def __init__(
        self,
        config: ControllerConfig | None = None,
        modules: dict[str, Any] | None = None,
        host: str = None,
        port: int = None,
    ):
        if config is None:
            config = ControllerConfig()

        self.observability = Observability()
        # Extract required config fields for TLS and standby mode
        self.enable_master_standby = config.standby_config.enable_master_standby
        self.mgmt_tls_config = config.mgmt_tls_config

        self.modules = modules
        self._resume_tasks: dict[int, asyncio.Task[HTTPException | None]] = {}
        self.config_lock = threading.RLock()
        self.host = host if host is not None else config.api_config.controller_api_host
        self.port = port if port is not None else config.api_config.controller_api_port
        self.server = None
        self.loop = None
        self.enable_kv_migration = config.fault_tolerance_config.enable_kv_migration
        self.app = self._create_app()
        self.api_server_thread = None

        # Observability API configuration
        self.enable_observability_api = config.observability_config.observability_enable
        self.normalize_observability_http_errors = config.observability_config.normalize_http_errors
        self.enable_fault_tolerance = config.fault_tolerance_config.enable_fault_tolerance
        self.enable_dp_scale_down = config.fault_tolerance_config.enable_dp_scale_down
        self.enable_dp_scale_up = config.fault_tolerance_config.enable_dp_scale_up
        self.observability_api_host = host if host is not None else config.api_config.controller_api_host
        self.observability_api_port = config.api_config.observability_api_port
        self.observability_tls_config = config.observability_tls_config
        self.observability_server = None
        self.observability_loop = None
        self.observability_app = self._create_observability_app()
        self.observability_api_server_thread = None

        # Independent of coordinator sampling; only gates terminate-on-precision-alarm.
        self.precision_auto_recovery_enabled = getattr(config, "precision_auto_recovery_enabled", False)

        logger.info("ControllerAPI initialized.")

    def start(self) -> None:
        # Create API server thread
        self.api_server_thread = threading.Thread(target=self._run_api_server, daemon=True, name="APIServer")
        self.api_server_thread.start()

        # Observability API startup logic merging
        self.observability_api_server_thread = threading.Thread(
            target=self._run_observability_api_server,
            daemon=True,
            name="ObservabilityAPIServer",
        )
        self.observability_api_server_thread.start()
        logger.info(
            "Observability API started successfully. Host: %s, Port: %d",
            self.observability_api_host,
            self.observability_api_port,
        )

        logger.info("ControllerAPI started.")

    def is_alive(self) -> bool:
        """Check if the API server thread is alive"""
        # Controller API server status
        controller_alive = self.api_server_thread is not None and self.api_server_thread.is_alive()

        # check observability API server status
        observability_alive = (
            self.observability_api_server_thread is not None and self.observability_api_server_thread.is_alive()
        )
        return controller_alive and observability_alive

    def stop(self) -> None:
        if self.server and self.loop:
            try:
                future = asyncio.run_coroutine_threadsafe(self.server.shutdown(), self.loop)
                future.result(timeout=3)
                logger.info("API server stopped gracefully")
            except Exception as e:
                logger.error("Error stopping server: %s", e)
                if self.loop and not self.loop.is_closed():
                    self.loop.call_soon_threadsafe(self.loop.stop)

        # stop observability API server
        if self.observability_server and self.observability_loop:
            try:
                future = asyncio.run_coroutine_threadsafe(self.observability_server.shutdown(), self.observability_loop)
                future.result(timeout=3)
                logger.info("Observability API server stopped gracefully")
            except Exception as e:
                logger.error("Error stopping Observability API server: %s", e)
                if self.observability_loop and not self.observability_loop.is_closed():
                    self.observability_loop.call_soon_threadsafe(self.observability_loop.stop)

    def update_config(self, config: ControllerConfig) -> None:
        """Update configuration for the controller API"""
        # Note: API server configuration cannot be updated while running
        # Only update the extracted config fields for future use
        with self.config_lock:
            normalize_http_errors = config.observability_config.normalize_http_errors
            if normalize_http_errors != self.normalize_observability_http_errors:
                logger.warning(
                    "observability_config.normalize_http_errors changed from %s to %s and requires restarting "
                    "Controller to take effect",
                    self.normalize_observability_http_errors,
                    normalize_http_errors,
                )
            # Observability API and fault tolerance configuration update
            self.enable_observability_api = config.observability_config.observability_enable
            self.enable_fault_tolerance = config.fault_tolerance_config.enable_fault_tolerance
            self.enable_dp_scale_down = config.fault_tolerance_config.enable_dp_scale_down
            self.enable_dp_scale_up = config.fault_tolerance_config.enable_dp_scale_up
            self.precision_auto_recovery_enabled = config.precision_auto_recovery_enabled

            logger.info("ControllerAPI configuration updated (runtime changes may require restart)")

    @asynccontextmanager
    async def _lifespan(self, app: FastAPI):
        logger.info("API server startup started")
        try:
            yield
        finally:
            tasks = tuple(self._resume_tasks.values())
            self._resume_tasks.clear()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("API server shutdown completed")

    # Observability API lifecycle management
    @asynccontextmanager
    async def _observability_api_lifespan(self, app: FastAPI):
        logger.info("Observability API server startup started")
        yield
        logger.info("Observability API server shutdown completed")

    @observability_enabled_required
    async def _get_inventory(self) -> dict[str, Any]:
        try:
            return format_success_response(InventoryCollector().collect_inventory())

        except Exception as e:
            logger.error("Failed to get inventory: %s", e)
            raise_internal_error(f"Internal server error: {str(e)}")

    @observability_enabled_required
    async def _get_metrics(self, request: Request):
        """[DEPRECATED] Metrics proxy: forward to Coordinator.
        Use Coordinator's GET /metrics?type={type}&role={role} directly.
        """
        logger.warning(
            "[DEPRECATED] /observability/metrics is deprecated. Use Coordinator's GET /metrics?type=%s instead.",
            request.query_params.get("type", "full"),
        )
        try:
            metrics_type = request.query_params.get("type", "full").strip()
            role = request.query_params.get("role", None)
            if role is not None:
                role = role.strip()
            metrics_data = self.observability.get_metrics(metrics_type=metrics_type, role=role)
            return PlainTextResponse(content=metrics_data)
        except Exception as e:
            logger.error("Failed to get metrics: %s", e)
            raise_internal_error("Internal server error: %s" % str(e))

    @observability_enabled_required
    async def _get_alarms(self, request: Request) -> dict[str, Any]:
        try:
            source_id = request.query_params.get("source_id", None)
            alarms = self.observability.get_alarms(source_id=source_id)

            return format_success_response(
                {
                    "total": len(alarms),
                    "alarms": alarms,
                }
            )
        except Exception as e:
            logger.error("Failed to get alarms: %s", e)
            raise_internal_error(f"Internal server error: {str(e)}")

    def _create_app(self) -> FastAPI:
        app = FastAPI(lifespan=self._lifespan)

        # Apply filter to suppress access logs for specified APIs unless level >= configured level
        api_filters = {
            "/controller/heartbeat": logging.ERROR,
            "/controller/register": logging.INFO,
            "/controller/reregister": logging.INFO,
            "/controller/adopt_instance": logging.INFO,
            "/controller/terminate_instance": logging.INFO,
            "/controller/pd_switch": logging.INFO,
            "/controller/report_software_fault": logging.ERROR,
            "/controller/fault_tolerance/recover": logging.INFO,
            "/observability/add_alarm": logging.INFO,
            "/startup": logging.ERROR,
            "/readiness": logging.ERROR,
            "/liveness": logging.ERROR,
        }
        logging.getLogger("uvicorn.access").addFilter(ApiAccessFilter(api_filters))
        logging.getLogger("uvicorn.access").addFilter(FaultToleranceStatusAccessFilter())

        # Register routes
        post_methods = ["POST"]
        get_methods = ["GET"]
        app.add_api_route("/controller/heartbeat", self._heartbeat, methods=post_methods)
        app.add_api_route("/controller/register", self._register, methods=post_methods)
        if os.getenv("MOTOR_SINGLE_MANAGER"):
            app.add_api_route("/controller/deregister", self._deregister, methods=post_methods)
        app.add_api_route("/controller/reregister", self._reregister, methods=post_methods)
        app.add_api_route("/controller/adopt_instance", self._adopt_instance, methods=post_methods)
        app.add_api_route(
            "/controller/terminate_instance",
            self._terminate_instance,
            methods=post_methods,
        )
        if self.enable_kv_migration:
            from motor.controller.fault_tolerance.scale_in_migration import (
                ScaleInIngress,
            )

            self._scale_in_ingress = ScaleInIngress()
            app.add_api_route("/controller/migration/exit-targets", self._plan_provider_exit, methods=post_methods)
        app.add_api_route("/controller/check_instance", self._check_instance, methods=post_methods)
        upgrade_path = "/controller/instances/{instance_id}"
        app.add_api_route(f"{upgrade_path}/quiesce", self._quiesce_instance, methods=post_methods)
        app.add_api_route(f"{upgrade_path}/release", self._release_instance, methods=post_methods)
        app.add_api_route(f"{upgrade_path}/resume", self._resume_instance, methods=post_methods, status_code=202)
        app.add_api_route(f"{upgrade_path}/resume", self._get_resume_status, methods=get_methods)
        app.add_api_route(f"{upgrade_path}/drain-status", self._get_instance_drain_status, methods=get_methods)

        app.add_api_route("/startup", self._startup, methods=get_methods)
        app.add_api_route("/readiness", self._readiness, methods=get_methods)
        app.add_api_route("/liveness", self._liveness, methods=get_methods)

        app.add_api_route("/observability/add_alarm", self._add_alarm, methods=post_methods)

        app.add_api_route(
            "/controller/report_software_fault",
            self._report_software_fault,
            methods=post_methods,
        )
        app.add_api_route(
            _FAULT_TOLERANCE_STATUS_PATH,
            self._get_fault_tolerance_status,
            methods=get_methods,
        )
        app.add_api_route(
            "/controller/fault_tolerance/recover",
            self._recover_dp_scale_down,
            methods=post_methods,
        )
        app.add_api_route(
            "/controller/pd_switch",
            self._pd_switch,
            methods=post_methods,
        )

        return app

    async def _get_fault_tolerance_status(self, request: Request) -> dict:
        """Return read-only summaries of instance recovery and serving state."""
        raw_instance_id = request.query_params.get("instance_id")
        if not self.enable_fault_tolerance:
            return format_success_response(data={"phase": FtPhase.DISABLED.value, "instances": []})
        try:
            instance_id = int(raw_instance_id) if raw_instance_id is not None else None
        except (TypeError, ValueError) as e:
            raise HTTPException(status_code=400, detail="instance_id must be an integer") from e

        store = get_ft_runtime_store()
        manager = InstanceManager()
        instances = {instance.id: instance for instance in manager.get_instances()}
        instances.update({instance.id: instance for instance in manager.get_active_instances()})
        if raw_instance_id is None:
            statuses = {status["instance_id"]: status for status in store.list()}
            for instance_id in instances:
                statuses.setdefault(instance_id, FtRuntime(instance_id=instance_id).to_dict())
            return format_success_response(
                data={
                    "instances": [
                        self._project_fault_tolerance_status(
                            statuses[key], manager.get_instance(key) or instances.get(key)
                        )
                        for key in sorted(statuses)
                    ]
                }
            )
        runtime = store.get(instance_id)
        if runtime is None:
            if instance_id not in instances:
                raise HTTPException(status_code=404, detail="fault-tolerance runtime not found")
            runtime = FtRuntime(instance_id=instance_id).to_dict()
        return format_success_response(
            data=self._project_fault_tolerance_status(
                runtime, manager.get_instance(instance_id) or instances.get(instance_id)
            )
        )

    @staticmethod
    def _project_fault_tolerance_status(
        runtime: dict[str, Any], instance: Instance | ReadOnlyInstance | None
    ) -> dict[str, Any]:
        """Project the summary; alive ranks describe topology, not live health."""
        phase = runtime["phase"]
        ranks = set(runtime["original_dp_ranks"])
        if not ranks and instance is not None and not runtime["reconfiguration_dispatched"]:
            ranks = {endpoint.id for endpoint in instance.get_all_endpoints(include_headless=False)}
        retired = set(runtime["dead_committed"])
        ignored = set(retired)
        if phase == FtPhase.WARMING_UP and runtime["serving_dp_ranks"]:
            ignored.update(ranks - set(runtime["serving_dp_ranks"]))
        can_serve = bool(
            runtime["can_serve"]
            and instance is not None
            and instance.status == InsStatus.ACTIVE
            and ranks - ignored
            and instance.is_all_endpoints_ready(ignored_endpoint_ids=ignored)
            and instance.is_all_endpoints_heartbeat_fresh(ignored_endpoint_ids=ignored)
            and ServingOverlay.project(instance) is not None
        )
        return {
            "instance_id": runtime["instance_id"],
            "phase": phase,
            "stage": runtime["stage"],
            "can_serve": can_serve,
            "alive_dp_ranks": sorted(ranks - retired - set(runtime["pending_removed_ranks"])),
            "dead_dp_ranks": list(runtime["dead_committed"]),
            "last_error": runtime["last_error"],
        }

    def _require_dp_scale_down(self) -> None:
        if not self.enable_fault_tolerance or not self.enable_dp_scale_down:
            raise HTTPException(status_code=400, detail="DP scale-down is not enabled")

    def _require_dp_scale_up(self) -> None:
        self._require_dp_scale_down()
        if not self.enable_dp_scale_up:
            raise HTTPException(status_code=400, detail="DP scale-up is not enabled")

    async def _recover_dp_scale_down(self) -> dict:
        """User-triggered recovery for an instance that has already scaled down.

        No separate scale-up API. Controller kills any remaining VLLM::Worker
        processes on the problem Pod, waits for FT scale-down, recycles the
        empty shell, then expands via ``/scale_elastic_ep``. A healthy instance
        is not cut from this API. This endpoint takes no parameters.
        """
        self._require_dp_scale_up()
        try:
            results = FaultManager().start_user_recovery()
        except LookupError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except Exception as e:
            logger.error("Failed to start user DP recovery: %s", e)
            return raise_internal_error(f"Internal server error: {str(e)}")
        if not results:
            raise HTTPException(
                status_code=404,
                detail="no recoverable instance (need scaled-down state)",
            )
        if all(item.get("action") == "reconfigure" for item in results):
            message = "whole-instance restart accepted"
        elif any(item.get("action") == "reconfigure" for item in results):
            message = "recovery accepted; some instances restart, others kill problem-pod workers"
        elif any(item.get("action") == "kill_problem_pod_workers" for item in results):
            message = (
                "problem-pod worker kill accepted; waiting for native FT scale-down, "
                "then empty-shell recycle and elastic scale-up"
            )
        else:
            message = "scale-up accepted via /scale_elastic_ep after empty-shell recycle"
        return format_success_response(data={"instances": results}, message=message)

    async def _pd_switch(self, request: Request):
        """Synchronously switch PD roles in place for Docker-only multi-container deployments."""
        if self.enable_master_standby and StandbyManager.is_initialized() and not StandbyManager().is_master():
            raise_http_exception(
                "This controller is not master",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Body must be a JSON object")
            switch_msg = PDSwitchMsg(**body)
        except Exception as e:
            logger.error("Failed to parse PDSwitchMsg: %s", e)
            return raise_bad_request(f"Invalid PDSwitchMsg format: {e}")

        try:
            result = await asyncio.to_thread(PDSwitchManager().switch_pd_instances, switch_msg)
        except PDSwitchBadRequestError as e:
            logger.warning("Rejected PD switch request: %s", e)
            return raise_bad_request(str(e))
        except PDSwitchConflictError as e:
            logger.warning("Conflicting PD switch request: %s", e)
            return raise_http_exception(str(e), status_code=status.HTTP_409_CONFLICT)
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Unexpected error during PD switch: %s", e)
            return raise_internal_error(f"Internal server error: {str(e)}")

        if result.get("status") != "succeeded":
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={
                    "code": status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "message": result.get("message", "PD switch failed"),
                    "data": result,
                },
            )
        return format_success_response(data=result, message=result.get("message", "Success"))

    async def _heartbeat(self, request: Request):
        body = await request.json()
        try:
            hb_msg = HeartbeatMsg(**body)
        except Exception as e:
            logger.error("Failed to parse HeartbeatMsg: %s, body: %s", e, body)
            return {"error": "Invalid HeartbeatMsg format"}
        ret = InstanceManager().handle_heartbeat(hb_msg)
        return {"result": ret}

    async def _register(self, request: Request) -> dict:
        body = await request.json()
        try:
            if not self.enable_kv_migration and isinstance(body, dict):
                body.pop("pod_uid", None)
            register_msg = RegisterMsg(**body)
        except Exception as e:
            logger.error("Failed to parse RegisterMsg: %s, body: %s", e, body)
            return {"error": "Invalid RegisterMsg format"}
        ret = InstanceAssembler().register(register_msg)
        if ret == -1:
            return {"error": "Instance already registered"}
        else:
            return {"result": ret}

    async def _deregister(self, job_name: str = Body(embed=True, min_length=1, max_length=256)) -> dict:
        if not await asyncio.to_thread(InstanceManager().deregister, job_name):
            raise HTTPException(status_code=409, detail="No matching single-NodeManager instance")
        return {"removed": True}

    async def _reregister(self, request: Request) -> dict:
        body = await request.json()
        try:
            if not self.enable_kv_migration and isinstance(body, dict):
                body.pop("pod_uid", None)
            reregister_msg = ReregisterMsg(**body)
        except Exception as e:
            logger.error("Failed to parse ReregisterMsg: %s, body: %s", e, body)
            return {"error": "Invalid ReregisterMsg format"}
        ret = InstanceAssembler().reregister(reregister_msg)
        if ret == -1:
            return {"error": "Instance already registered"}
        else:
            return {"result": ret}

    async def _adopt_instance(self, request: Request) -> dict:
        """Adopt an already-running instance for Controller RAS management."""
        body = None
        try:
            body = await request.json()
            adopt_msg = AdoptInstanceMsg(**body)
        except (TypeError, ValueError) as e:
            # ValidationError and JSONDecodeError are both ValueError subclasses.
            # Unexpected internal exceptions must fall through to the 500 handler.
            logger.error("Failed to parse AdoptInstanceMsg: %s, body: %s", e, body)
            raise_bad_request(
                "Invalid AdoptInstanceMsg format",
                data={"error": "invalid_message"},
            )
        try:
            response = InstanceAssembler().adopt(adopt_msg)
        except AdoptRejected as e:
            raise_http_exception(
                e.message,
                status_code=e.status_code,
                code=e.status_code,
                data={"error": e.reason},
            )
        except Exception as e:
            logger.error("Failed to adopt instance %s: %s", adopt_msg.job_name, e)
            raise_internal_error(
                "Internal server error",
                data={"error": "internal_error"},
            )
        return response.model_dump()

    def _run_api_server(self) -> None:
        try:
            server_config = uvicorn.Config(self.app, host=self.host, port=self.port, log_level="info")
            if self.mgmt_tls_config.enable_tls:
                server_config.load()
                context = CertUtil.create_ssl_context(self.mgmt_tls_config)
                if not context:
                    raise RuntimeError("Failed to create SSL context")

                server_config.ssl = context
                logger.info(
                    "Starting Controller API server on https://%s",
                    format_address(self.host, self.port),
                )
            else:
                logger.info(
                    "Starting Controller API server on http://%s",
                    format_address(self.host, self.port),
                )

            self.server = uvicorn.Server(server_config)
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self.server.serve())
        except Exception as e:
            logger.error("API server error: %s", e)
        finally:
            if self.loop and not self.loop.is_closed():
                self.loop.close()

    async def _terminate_instance(self, request: Request) -> dict:
        body = await request.json()
        try:
            terminate_instance_msg = TerminateInstanceMsg(**body)
        except Exception as e:
            logger.error("Failed to parse TerminateInstanceMsg: %s, body: %s", e, body)
            return {"error": "Invalid TerminateInstanceMsg format"}
        logger.warning(
            "Terminate instance request: instance_id=%s p_instance_id=%s precision_alarm_clear=%s reason=%s",
            terminate_instance_msg.instance_id,
            terminate_instance_msg.p_instance_id,
            terminate_instance_msg.precision_alarm_clear,
            terminate_instance_msg.reason,
        )
        if terminate_instance_msg.precision_alarm_clear:
            outcome = complete_precision_pd_group_recovery(
                p_instance_id=terminate_instance_msg.p_instance_id,
                d_instance_id=terminate_instance_msg.instance_id,
                source="ccae_manual",
                observability=self.observability,
                terminate=True,
                reason=terminate_instance_msg.reason,
                report_to_om=self.enable_observability_api,
            )
            if not outcome.terminated:
                return {"error": "Instance not found or terminate failed"}
            return format_success_response(
                data={
                    "precision_alarm_cleared": outcome.cleared,
                    "scheduler_state_cleared": outcome.scheduler_state_cleared,
                    "terminated": outcome.terminated,
                    "moi": outcome.moi,
                },
            )
        if not terminate_instance_for_recovery(terminate_instance_msg.instance_id, terminate_instance_msg.reason):
            return {"error": "Instance not found or terminate failed"}
        return {"result": "Terminate instance succeed!"}

    async def _check_instance(self, request: Request) -> dict:
        body = await request.json()
        instance_id = body.get("instance_id")
        if not isinstance(instance_id, int) or isinstance(instance_id, bool):
            return {"error": "Invalid instance_id"}
        return {"exists": InstanceManager().get_instance(instance_id) is not None}

    def _event_pusher(self):
        event_pusher = (self.modules or {}).get("EventPusher")
        if event_pusher is None:
            raise HTTPException(status_code=503, detail="EventPusher is unavailable")
        return event_pusher

    def _require_upgrade_master(self) -> None:
        if self.enable_master_standby and StandbyManager.is_initialized() and not StandbyManager().is_master():
            raise_http_exception("This controller is not master", status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    @staticmethod
    async def _wait_instance_status(instance_id: int, expected: InsStatus, timeout: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while (remaining := deadline - asyncio.get_running_loop().time()) > 0:
            instance = InstanceManager().get_instance(instance_id)
            if instance is not None and instance.status == expected:
                return True
            await asyncio.sleep(min(0.1, remaining))
        return False

    async def _quiesce_instance(self, instance_id: int, request: Request) -> dict:
        """Pause the NodeManagers and wait for the Controller state to change."""
        self._require_upgrade_master()
        instance = InstanceManager().get_instance(instance_id)
        if instance is None:
            raise HTTPException(status_code=404, detail="Instance not found")
        if instance.status == InsStatus.PAUSED:
            return format_success_response(data={"instance_id": instance_id, "state": "paused"})

        body = await request.json()
        try:
            timeout = float(body.get("timeout_sec", 30))
        except (TypeError, ValueError, OverflowError) as error:
            raise HTTPException(status_code=400, detail="timeout_sec must be a finite positive number") from error
        if not 0 < timeout < float("inf"):
            raise HTTPException(status_code=400, detail="timeout_sec must be a finite positive number")
        node_managers = instance.get_node_managers()
        pause_results = await asyncio.gather(
            *(asyncio.to_thread(NodeManagerApiClient.set_paused, node_manager, True) for node_manager in node_managers)
        )
        if not node_managers or not all(pause_results):
            await asyncio.gather(
                *(
                    asyncio.to_thread(NodeManagerApiClient.set_paused, node_manager, False)
                    for node_manager in node_managers
                )
            )
            raise HTTPException(status_code=502, detail="Failed to pause every NodeManager; resume attempted")

        if not await self._wait_instance_status(instance_id, InsStatus.PAUSED, timeout):
            await asyncio.gather(
                *(
                    asyncio.to_thread(NodeManagerApiClient.set_paused, node_manager, False)
                    for node_manager in node_managers
                )
            )
            raise HTTPException(status_code=504, detail="Pause was not confirmed by Controller; resume attempted")
        return format_success_response(data={"instance_id": instance_id, "state": "paused"})

    async def _release_instance(self, instance_id: int, request: Request) -> dict:
        """Release the registration of a replaced, paused instance."""
        self._require_upgrade_master()
        body = await request.json()
        job_name = body.get("job_name") if isinstance(body, dict) else None
        if not isinstance(job_name, str) or not job_name:
            raise HTTPException(status_code=400, detail="Invalid job_name")
        released = await asyncio.to_thread(InstanceManager().release_paused_instance, instance_id, job_name)
        if not released:
            raise HTTPException(status_code=409, detail="Instance is not paused or job_name does not match")
        return format_success_response(data={"instance_id": instance_id, "state": "released"})

    async def _resume_instance(self, instance_id: int) -> dict:
        """Start a recovery task, sharing it across concurrent requests."""
        self._require_upgrade_master()
        if InstanceManager().get_instance(instance_id) is None:
            raise HTTPException(status_code=404, detail="Instance not found")
        task = self._resume_tasks.get(instance_id)
        if task is None or task.done():
            task = asyncio.create_task(self._run_resume(instance_id))
            self._resume_tasks[instance_id] = task
            task.add_done_callback(
                lambda done: done.get_loop().call_later(
                    _RESUME_RESULT_TTL_SECONDS, self._expire_resume_result, instance_id, done
                )
            )
        return format_success_response(data={"instance_id": instance_id, "state": "recovering"})

    def _expire_resume_result(self, instance_id: int, task: asyncio.Task[HTTPException | None]) -> None:
        if self._resume_tasks.get(instance_id) is task:
            self._resume_tasks.pop(instance_id)

    async def _get_resume_status(self, instance_id: int) -> dict:
        self._require_upgrade_master()
        task = self._resume_tasks.get(instance_id)
        state = "idle"
        if task is not None:
            state = "recovering"
            if task.done():
                error = task.result()
                if error is not None:
                    raise HTTPException(status_code=error.status_code, detail=error.detail, headers=error.headers)
                state = "active"
        return format_success_response(data={"instance_id": instance_id, "state": state})

    async def _run_resume(self, instance_id: int) -> HTTPException | None:
        try:
            await asyncio.wait_for(self._restore_instance_admission(instance_id), timeout=_RESUME_TASK_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("Instance %d resume timed out after %d seconds", instance_id, _RESUME_TASK_TIMEOUT_SECONDS)
            return HTTPException(
                status_code=504,
                detail=f"Instance {instance_id} did not resume within {_RESUME_TASK_TIMEOUT_SECONDS} seconds",
            )
        except HTTPException as error:
            return error
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("Unexpected resume failure for instance %d", instance_id)
            return HTTPException(status_code=500, detail="Unexpected instance resume failure")
        return None

    async def _restore_instance_admission(self, instance_id: int) -> None:
        """Wait for the instance and Coordinator to confirm request admission."""
        instance = InstanceManager().get_instance(instance_id)
        if instance is None:
            raise HTTPException(status_code=404, detail="Instance not found")
        if instance.status != InsStatus.ACTIVE:
            node_managers = instance.get_node_managers()
            results = await asyncio.gather(
                *(asyncio.to_thread(NodeManagerApiClient.set_paused, nm, False) for nm in node_managers)
            )
            if not node_managers or not all(results):
                raise HTTPException(status_code=502, detail="Failed to resume every NodeManager")
        while True:
            instance = InstanceManager().get_instance(instance_id)
            if instance is None:
                raise HTTPException(status_code=404, detail="Instance disappeared during resume")
            if instance.status != InsStatus.ACTIVE:
                await asyncio.sleep(1)
                continue
            pool = await asyncio.to_thread(CoordinatorApiClient.query_instance_pool, instance_id)
            if pool == "available":
                return
            if pool is None:
                await asyncio.to_thread(self._event_pusher().register_missing_serving_instance, instance_id)
            await asyncio.sleep(1)

    async def _get_instance_drain_status(self, instance_id: int) -> dict:
        self._require_upgrade_master()
        instance = InstanceManager().get_instance(instance_id)
        if instance is None:
            raise HTTPException(status_code=404, detail="Instance not found")
        node_managers = instance.get_node_managers()
        if not node_managers:
            raise HTTPException(status_code=502, detail="Instance has no NodeManager for drain status")
        queries = []
        for node_manager in node_managers:
            endpoints = instance.endpoints.get(node_manager.pod_ip, {}).values()
            if endpoints and all(endpoint.headless for endpoint in endpoints):
                continue
            queries.append(asyncio.to_thread(NodeManagerApiClient.query_drain_status, node_manager))
        try:
            statuses = await asyncio.gather(*queries)
        except Exception as e:
            logger.error("Failed to query engine drain status for instance %d: %s", instance_id, e)
            raise HTTPException(status_code=502, detail="Failed to query NodeManager drain status") from e
        engines = [engine for status_item in statuses for engine in status_item.get("engines", [])]
        if not statuses or any(
            item.get("metrics_available") is not True or not item.get("engines") for item in statuses
        ):
            raise HTTPException(status_code=502, detail="Engine drain metrics are unavailable")
        waiting = sum(int(status_item.get("waiting", 0)) for status_item in statuses)
        running = sum(int(status_item.get("running", 0)) for status_item in statuses)
        return {
            "instance_id": instance_id,
            "pool": "paused" if instance.status == InsStatus.PAUSED else instance.status.value,
            "metrics_available": True,
            "waiting": waiting,
            "running": running,
            "request_count": waiting + running,
            "drained": waiting == 0 and running == 0,
            "endpoints": engines,
        }

    async def _readiness(self) -> dict:
        """
        Readiness probe - returns result base on deploy mode and role:

        STANDALONE: returns 200 if overall healthy.
                    Otherwise, returns 503.

        MASTER_STANDBY: returns 200 only when role is master and overall healthy.
                        Otherwise, returns 503.

        """
        status = self._get_controller_status()
        msg = "message"
        reason = "reason"
        if status.get("overall_healthy") is False:
            raise HTTPException(
                status_code=503,
                detail={msg: "Controller is not ready", reason: "Overall not healthy"},
            )

        if status.get("deploy_mode") == "master_standby":
            if status.get("role") != StandbyRole.MASTER.value:
                raise HTTPException(
                    status_code=503,
                    detail={msg: "Controller is not ready", reason: "Not master"},
                )
        return {msg: "Controller is ready"}

    def _get_controller_status(self) -> dict:
        """
        Get controller status including:
        - deploy mode: "master_standby" or "standalone"
        - role(Optional): "master" or "standby"
        - overall health of all modules
        """
        status = {}

        # Set deploy mode and role
        with self.config_lock:
            enable_master_standby = self.enable_master_standby
        if enable_master_standby:
            status["deploy_mode"] = "master_standby"
            # Get singleton instance (assumes it has been initialized)
            if StandbyManager.is_initialized():
                status["role"] = "master" if StandbyManager().is_master() else "standby"
            else:
                status["role"] = "standby"
        else:
            status["deploy_mode"] = "standalone"

        # Check module health
        # In master_standby mode, standby node doesn't run modules, so don't check health
        if enable_master_standby and StandbyManager.is_initialized() and not StandbyManager().is_master():
            # Standby node: modules are not running, but this is expected
            status["overall_healthy"] = True
        else:
            unhealthy_modules = []
            for name, module in self.modules.items():
                if not hasattr(module, "is_alive"):
                    continue
                alive = module.is_alive()
                if not alive:
                    unhealthy_modules.append(name)

            if unhealthy_modules:
                status["overall_healthy"] = False
                logger.error("Unhealthy modules: %s", unhealthy_modules)
            else:
                status["overall_healthy"] = True

        return status

    async def _startup(self) -> dict:
        return {"message": "Controller startup"}

    async def _liveness(self) -> dict:
        """Liveness probe - returns 200 as long as the process is running"""
        status = self._get_controller_status()

        # For liveness, we just check if the process is responsive
        # Even standby controllers should be considered alive
        if status.get("overall_healthy") is False:
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "Controller is not alive",
                    "reason": "Overall not healthy",
                },
            )
        else:
            return {"message": "Controller is alive"}

    async def _add_alarm(self, request: Request) -> dict:
        body = await request.json()
        try:
            record = deserialize_incoming_record(body)
            if record.alarm_id == _COORDINATOR_FAILOVER_ALARM_ID:
                client = getattr(request, "client", None)
                peer = getattr(client, "host", None) if client is not None else None
                self._push_instances_to_new_coordinator_master(peer)
            if isinstance(record, Alarm) and is_precision_raise_alarm(record):
                with self.config_lock:
                    allow = self.precision_auto_recovery_enabled
                if allow:
                    try:
                        d_id = int(record.instance_id) if record.instance_id else 0
                        p_id = int(record.p_instance_id) if record.p_instance_id else None
                    except (TypeError, ValueError):
                        logger.error(
                            "Precision auto-recover: invalid instance_id=%r p_instance_id=%r",
                            record.instance_id,
                            record.p_instance_id,
                        )
                    else:
                        outcome = complete_precision_pd_group_recovery(
                            p_instance_id=p_id,
                            d_instance_id=d_id,
                            source="auto_recovery",
                            observability=self.observability,
                            raise_record=record,
                            terminate=True,
                            reason="precision_alarm",
                            report_to_om=self.enable_observability_api,
                        )
                        if outcome.cleared:
                            # Auto-recovery already terminated instances, reported CLEAR
                            # to OM (when report_to_om=True), and notified Coordinator.
                            # Skip add_alarm below: with OM disabled the raise never enters
                            # AlarmStore by design (recovery_service skips OM reporting).
                            return format_success_response(
                                data={
                                    "precision_alarm_cleared": True,
                                    "precision_alarm_cleared_by_auto_recovery": True,
                                    "scheduler_state_cleared": outcome.scheduler_state_cleared,
                                },
                            )
            if not self.enable_observability_api:
                return format_success_response(message="OM is not enabled.")
            self.observability.add_alarm(record)
            return format_success_response()
        except Exception as e:
            logger.error("Failed to add alarms: %s", e)
            raise_internal_error(f"Internal server error: {str(e)}")

    def _push_instances_to_new_coordinator_master(self, master_host: str | None = None) -> None:
        """Reload the promoted Coordinator's instance pool as soon as it reports the switch."""
        event_pusher = (self.modules or {}).get("EventPusher")
        if event_pusher is None:
            logger.warning("Coordinator master switch reported but EventPusher is unavailable.")
            return
        try:
            event_pusher.notify_coordinator_failover(master_host)
        except Exception as e:
            # Never fail the alarm report: heartbeat detection still covers this case.
            logger.error("Failed to push instances after Coordinator master switch: %s", e)

    async def _plan_provider_exit(self, request: Request) -> dict:
        """Plan cross-instance targets for one exiting Pod."""
        from motor.controller.fault_tolerance.kv_migration_service import plan_provider_exit

        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(body, dict) or not all(
            isinstance(body.get(key), str) and body[key].strip() for key in ("source_uid", "source_ip")
        ):
            raise HTTPException(status_code=400, detail="Expected source_ip and source_uid")
        headless = body.get("headless", False)
        if (
            not isinstance(headless, bool)
            or body.get("scale_in", True) is not True
            or body.get("retiring_pod_ips", []) != []
        ):
            raise HTTPException(status_code=400, detail="Invalid exit scope")
        # Older NodeManagers omit the budget and stop waiting for this request after 10 seconds.
        timeout = body.get("timeout_sec", 10)
        if type(timeout) not in (int, float) or not 0 < timeout <= 600:
            raise HTTPException(status_code=400, detail="Invalid exit planning timeout_sec")
        try:
            return await asyncio.to_thread(
                plan_provider_exit,
                InstanceManager(),
                body["source_ip"],
                body["source_uid"],
                deadline=time.monotonic() + timeout,
                ingress=self._scale_in_ingress,
                headless=headless,
            )
        except (ValueError, RuntimeError, TimeoutError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    async def _report_software_fault(self, request: Request) -> dict:
        """Receive software fault reports from NodeManagers at node granularity.

        Request body:
        {
            "exception_type": "RuntimeError",
            "exception_message": "engine crashed",
            "engine_id": 1,
            "engine_status": 1,
            "instance_id": 2,
            "pod_ip": "192.168.1.1",
            "additional_info": {}
        }
        """
        if not self.enable_fault_tolerance:
            return format_success_response(message="Fault tolerance is not enabled")

        body = await request.json()
        try:
            exception_message = body.get("exception_message", "")
            engine_id = body.get("engine_id")
            engine_status = body.get("engine_status")
            pod_ip = body.get("pod_ip", "")
            additional_info = body.get("additional_info")
            instance_id = body.get("instance_id")
            node_manager_port = body.get("node_manager_port", "")

            if engine_id is None or engine_status is None:
                return raise_bad_request(
                    "Missing required fields: engine_id, engine_status",
                    data={"accepted": False, "reason": "missing engine_id or engine_status"},
                )
            if not pod_ip:
                return raise_bad_request(
                    "Missing required field: pod_ip",
                    data={"accepted": False, "reason": "missing pod_ip"},
                )

            try:
                parsed_engine_id = int(engine_id)
                parsed_engine_status = int(engine_status)
            except (TypeError, ValueError):
                return raise_bad_request(
                    "invalid engine_id or engine_status",
                    data={"accepted": False, "reason": "invalid engine_id or engine_status"},
                )

            parsed_instance_id = None
            if instance_id is not None:
                try:
                    parsed_instance_id = int(instance_id)
                except (TypeError, ValueError):
                    return raise_bad_request(
                        "invalid instance_id",
                        data={"accepted": False, "reason": "invalid instance_id"},
                    )

            exc = RuntimeError(exception_message or "")
            fault_info = FaultInfo.from_exception(
                exception=exc,
                engine_id=parsed_engine_id,
                engine_status=parsed_engine_status,
                additional_info=additional_info,
                instance_id=parsed_instance_id,
            )

            result = FaultManager().report_software_fault(
                fault_info,
                pod_ip=pod_ip,
                instance_id=parsed_instance_id,
                node_manager_port=str(node_manager_port) if node_manager_port is not None else "",
            )
            if not result.accepted:
                return raise_bad_request(
                    result.reason or "software fault rejected",
                    data={"accepted": False, "reason": result.reason},
                )
            return format_success_response(
                data={"accepted": True},
                message="Software fault reported successfully",
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Failed to report software fault: %s, body: %s", e, body)
            return raise_internal_error(f"Internal server error: {str(e)}")

    def _create_observability_app(self) -> FastAPI:
        app = FastAPI(lifespan=self._observability_api_lifespan)

        # Apply filter to suppress access logs for specified APIs unless level >= configured level
        api_filters = {
            "/observability/inventory": logging.ERROR,
            "/observability/metrics": logging.ERROR,
            "/observability/alarms": logging.ERROR,
        }
        logging.getLogger("uvicorn.access").addFilter(ApiAccessFilter(api_filters))

        # Register middleware check role
        app.middleware("http")(self._master_standby_middleware)

        # Register observability routes
        get_methods = ["GET"]
        app.add_api_route("/observability/inventory", self._get_inventory, methods=get_methods)
        app.add_api_route("/observability/metrics", self._get_metrics, methods=get_methods)
        app.add_api_route("/observability/alarms", self._get_alarms, methods=get_methods)

        return app

    async def _master_standby_middleware(self, request: Request, call_next):
        # if enable master/standby and is standby role then raise exception
        if self.enable_master_standby and StandbyManager.is_initialized() and not StandbyManager().is_master():
            # raise exception at the middleware layer is an incorrect way. It is better to construct the response.
            raise_internal_error("This controller is not master")
        # master continue
        response = await call_next(request)
        return response

    def _run_observability_api_server(self) -> None:
        try:
            app: ASGIApp = self.observability_app
            if self.normalize_observability_http_errors:
                app = HTTPErrorNormalizationMiddleware(app, endpoint="observability")
            server_config = uvicorn.Config(
                app,
                host=self.observability_api_host,
                port=self.observability_api_port,
                log_level="info",
            )
            if self.observability_tls_config.enable_tls:
                server_config.load()
                context = CertUtil.create_ssl_context(self.observability_tls_config)
                if not context:
                    raise RuntimeError("Failed to create SSL context")

                server_config.ssl = context
                logger.info(
                    "Starting observability API server on https://%s",
                    format_address(self.observability_api_host, self.observability_api_port),
                )
            else:
                logger.info(
                    "Starting observability API server on http://%s",
                    format_address(self.observability_api_host, self.observability_api_port),
                )

            self.observability_server = uvicorn.Server(server_config)
            self.observability_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.observability_loop)
            self.observability_loop.run_until_complete(self.observability_server.serve())

        except Exception as e:
            logger.error("Observability API server error: %s", e)
        finally:
            if self.observability_loop and not self.observability_loop.is_closed():
                self.observability_loop.close()
