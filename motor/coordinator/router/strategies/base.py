# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import asyncio
import contextlib
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Callable, Iterator

import httpx
from anyio import CancelScope
from fastapi import status, HTTPException
from fastapi.responses import StreamingResponse, JSONResponse

from motor.common.resources.endpoint import WorkloadAction
from motor.common.resources.instance import PDRole
from motor.common.http.http_client import HTTPClientPool
from motor.common.logger import get_logger
from motor.common.http.security_utils import filter_sensitive_headers, build_safe_body_structure
from motor.common.utils.net import format_address
import motor.common.utils.error as cancel_error
from motor.config.coordinator import CoordinatorConfig, EpdConfig
from motor.coordinator.models.constants import (
    DEFAULT_REQUEST_ID,
    OpenAIField,
    REQUEST_ID_KEY,
)
from motor.coordinator.models.response import ErrorResponse
from motor.coordinator.domain import ScheduledResource
from motor.coordinator.models.request import RequestInfo, ReqState
from motor.coordinator.domain import SchedulingFacade, UpdateWorkloadParams
from motor.coordinator.router.precision_sample.sample_builder import (
    build_decode_sample,
    _log_sample_submission,
)
from motor.coordinator.router.precision_sample import response as sampling_resp
from motor.coordinator.router.precision_sample.request import inject_logprobs
from motor.coordinator.router.adapters.stream import (
    parse_stream_chunk_json,
    encode_stream_chunk_bytes,
    stream_chunk_needs_sampling_parse,
    update_token_id_cache,
    strip_stream_chunk_bytes_for_client,
)
from motor.common.resources.instance import Instance
from motor.common.resources.endpoint import Endpoint, Workload
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.router.epd.client import EpdEncodeClient, EpdEncodeError
from motor.coordinator.router.epd.rank import consumer_rank, resolve_consumer_zmq
from motor.coordinator.router.workload import WorkloadActionHandler
from motor.coordinator.router.upstream_error import UpstreamHTTPError, read_bounded_response_body
from motor.coordinator.tracer.tracing import TracerManager
from motor.coordinator.domain.scheduling import InstanceReadiness
from motor.coordinator.metrics.request_lifecycle_metrics import (
    get_request_lifecycle_metrics,
)
from motor.coordinator.scheduler.runtime.scheduling_obs_metrics import classify_and_record_kv_attribution

logger = get_logger(__name__)

_SCHEDULING_LOG_SAMPLE_RATE = 100  # ~1% sampling at high QPS


def _should_log_scheduling_sample(req_id: str) -> bool:
    return hash(req_id) % _SCHEDULING_LOG_SAMPLE_RATE == 0


def _scheduling_state_for_role(role: PDRole) -> ReqState:
    if role == PDRole.ROLE_E:
        return ReqState.E_SCHEDULING
    if role == PDRole.ROLE_P:
        return ReqState.P_SCHEDULING
    return ReqState.D_SCHEDULING


def _allocated_state_for_role(role: PDRole) -> ReqState:
    if role == PDRole.ROLE_E:
        return ReqState.E_ALLOCATED
    if role == PDRole.ROLE_P:
        return ReqState.P_ALLOCATED
    return ReqState.D_ALLOCATED


def check_cancel_error(error: asyncio.CancelledError) -> (str, bool):
    """Return cancelled reason and if need retry"""
    reason = "Exception"
    if error.args:
        reason = error.args[0]
        if reason in {cancel_error.CLIENT_DISCONNECT, cancel_error.DISPATCH_ABORT, cancel_error.INFER_TIMEOUT}:
            return reason, False
        elif reason.startswith(cancel_error.SCOPE_ABORT):
            return cancel_error.SCOPE_ABORT, False
        elif reason.startswith(cancel_error.NODE_FAULT):
            return reason, True
    return reason, True


class RequestLoggerAdapter(logging.LoggerAdapter):
    def process(self, msg: str, kwargs: Any) -> tuple[str, Any]:
        req_id = self.extra.get(REQUEST_ID_KEY, DEFAULT_REQUEST_ID) if self.extra else DEFAULT_REQUEST_ID
        return f"[{req_id}] {msg}", kwargs


class EpdRoutingError(HTTPException):
    """Reject an EPD request whose media could not be encoded for Prefill."""


@dataclass
class RecomputeState:
    """Per-request recompute counters and flags for P/D routers."""

    retry_count: int = 0
    wants_retry: bool = False
    total_generated_token: str = ""


class BaseRouter(ABC):
    """
    Base router; depends on SchedulingFacade injection.
    """

    _supports_epd_metadata = False

    def __init__(
        self,
        req_info: RequestInfo,
        config: CoordinatorConfig,
        scheduler: SchedulingFacade,
        request_manager: RequestManager,
        workload_action_handler: WorkloadActionHandler | None = None,
        sampling_manager=None,
    ):
        self.config = config
        self.req_info = req_info
        self.first_chunk_sent = False
        self.logger = RequestLoggerAdapter(logger, extra={REQUEST_ID_KEY: req_info.req_id})
        self.is_meta = False
        self._scheduler: SchedulingFacade = scheduler
        self._request_manager = request_manager
        self._workload_action_handler = (
            workload_action_handler
            if workload_action_handler is not None
            else WorkloadActionHandler(self._request_manager)
        )
        self._sampling_manager = sampling_manager
        self._forward_resource: ScheduledResource | None = None
        self._sched_to_p_logged = False
        # Metadata-only body for the prefill leg; None means no EPD rewrite happened.
        self._epd_prefill_body: dict[str, Any] | None = None
        # Prefill DP rank pinned for this request (None when EPD is inactive).
        self._epd_dp_rank: int | None = None

    def _stream_overall_timeout(self) -> float:
        """Remaining infer_timeout budget for the streaming response, counted from request arrival.

        Streaming responses are served by uvicorn after the handler returns, so the
        ``timeout_handler`` decorator cannot bound them; the budget is passed to
        CommitAwareStreamingResponse and enforced as an overall wall-clock deadline.
        """
        infer_timeout = self.config.exception_config.infer_timeout
        elapsed = time.time() - self.req_info.status.get(ReqState.ARRIVE, time.time())
        return max(infer_timeout - elapsed, 0.0)

    def _log_sched_to_p_if_needed(self) -> None:
        """Full-INFO T_sched→P end mark, immediately before the first HTTP POST to P/U."""
        resource = self._forward_resource
        if self._sched_to_p_logged or resource is None or resource.instance is None:
            return
        role = resource.instance.role
        if role not in (PDRole.ROLE_P, PDRole.ROLE_U):
            return
        self._sched_to_p_logged = True
        now = time.time()
        arrive = self.req_info.status.get(ReqState.ARRIVE, now)
        self.logger.info(
            "Scheduling metric stage=dispatch_to_p req_id=%s unix_ts=%.6f elapsed_ms=%.2f role=%s",
            self.req_info.req_id,
            now,
            (now - arrive) * 1000.0,
            getattr(role, "value", role),
        )

    @staticmethod
    def build_error_response(e: Exception) -> ErrorResponse:
        if isinstance(e, HTTPException):
            return ErrorResponse(
                code=e.status_code,
                type=type(e).__name__,
                message=e.detail,
            )
        if isinstance(e, UpstreamHTTPError):
            return ErrorResponse(
                code=e.status_code,
                type=type(e).__name__,
                message=str(e),
            )
        if isinstance(e, httpx.HTTPStatusError):
            return ErrorResponse(code=e.response.status_code, type=type(e).__name__, message=str(e))
        return ErrorResponse(
            code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            type=type(e).__name__,
            message=str(e),
        )

    @staticmethod
    def _apply_prefill_params(
        req_data: dict,
        *,
        set_min_tokens: bool = True,
    ) -> dict:
        p_req = req_data.copy()
        p_req[OpenAIField.STREAM] = False
        p_req[OpenAIField.MAX_TOKENS] = 1
        if OpenAIField.MAX_COMPLETION_TOKENS in p_req:
            p_req[OpenAIField.MAX_COMPLETION_TOKENS] = 1
        if set_min_tokens:
            p_req[OpenAIField.MIN_TOKENS] = 1
        p_req.pop(OpenAIField.STREAM_OPTIONS, None)
        return p_req

    def _forward_request_id(self, req_data: dict) -> str:
        for field in ("request_id", "rid"):
            engine_request_id = req_data.get(field)
            if isinstance(engine_request_id, str) and engine_request_id:
                return engine_request_id
        return self.req_info.req_id

    @contextlib.contextmanager
    def _trace_span(self, span_name: str, is_stream: bool) -> Iterator[Any]:
        trace_obj = self.req_info.trace_obj
        with TracerManager().tracer.start_as_current_span(span_name, context=trace_obj.parent_context) as span:
            if is_stream:
                trace_obj.set_time_start()
            trace_obj.span = span
            trace_obj.trace_headers = TracerManager().inject_trace_context()
            trace_obj.set_trace_attribute("requestId", self.req_info.req_id)
            trace_obj.set_trace_attribute("stream", is_stream)
            route_degradation = getattr(trace_obj, "route_degradation", "")
            if route_degradation:
                trace_obj.set_trace_attribute("routing.degradation", route_degradation)
            if trace_obj.error_message:
                trace_obj.set_trace_error_message(trace_obj.error_message)
            yield span

    @abstractmethod
    async def handle_request(self) -> StreamingResponse | JSONResponse:
        pass

    @contextlib.asynccontextmanager
    async def _manage_request_context(self):
        """
        Lifecycle management for request in the RequestManager.
        Ensures request info is added and cleaned up.
        """
        await self._request_manager.add_req_info(self.req_info)
        try:
            yield
        finally:
            try:
                classify_and_record_kv_attribution(self.req_info)
            except Exception as e:
                self.logger.warning(
                    "KV attribution failed during request cleanup req_id=%s: %s", self.req_info.req_id, e
                )
            with CancelScope(shield=True):
                await self._reclaim_residual_workloads()
                await self._request_manager.del_req_info(self.req_info.req_id)
            self._log_request_details()

    async def _drain_pending_releases(self) -> None:
        """Hook: routers that run background release tasks drain them before residual reclaim."""
        return

    async def _reclaim_residual_workloads(self) -> None:
        """Release scheduler-ledger entries whose local records survived the whole request.

        Must run after all in-flight releases settle (see _drain_pending_releases), because a
        record is only removed by finalize_release after the ledger ACKed the release; popping
        a record while its release RPC is still in flight would double-subtract the ledger.
        """
        try:
            await self._drain_pending_releases()
        except Exception as e:
            self.logger.error(
                "Draining pending releases failed; skip residual workload reclaim to avoid "
                "double release req_id=%s error=%r",
                self.req_info.req_id,
                e,
            )
            return
        residuals = await self._request_manager.pop_residual_workloads(self.req_info.req_id)
        for key, workload, owner in residuals:
            if owner is None:
                self.logger.error(
                    "Orphan workload record has no owner; cannot reclaim ledger tokens "
                    "req_id=%s key=%s active_tokens=%s",
                    self.req_info.req_id,
                    key,
                    workload.active_tokens,
                )
                continue
            instance_id, endpoint_id = owner
            self.logger.error(
                "Reclaiming orphan workload allocation req_id=%s key=%s instance_id=%s endpoint_id=%s active_tokens=%s",
                self.req_info.req_id,
                key,
                instance_id,
                endpoint_id,
                workload.active_tokens,
            )
            params = UpdateWorkloadParams(
                instance_id=instance_id,
                endpoint_id=endpoint_id,
                role=key[-1],
                req_id=self.req_info.req_id,
                workload_action=WorkloadAction.RELEASE_TOKENS,
                workload_change=workload.model_copy(update={"active_tokens": -workload.active_tokens}),
            )
            t_rel = time.perf_counter()
            try:
                ok = await self._scheduler.update_workload(params)
            except TimeoutError as e:
                get_request_lifecycle_metrics().record_resource_release(
                    key[-1], "timeout", time.perf_counter() - t_rel, retries=1
                )
                self.logger.error(
                    "Reclaim release RPC timed out req_id=%s instance_id=%s endpoint_id=%s error=%r",
                    self.req_info.req_id,
                    instance_id,
                    endpoint_id,
                    e,
                )
                continue
            except Exception as e:
                get_request_lifecycle_metrics().record_resource_release(
                    key[-1], "failed", time.perf_counter() - t_rel, retries=1
                )
                self.logger.error(
                    "Reclaim release RPC raised req_id=%s instance_id=%s endpoint_id=%s error=%r",
                    self.req_info.req_id,
                    instance_id,
                    endpoint_id,
                    e,
                )
                continue
            get_request_lifecycle_metrics().record_resource_release(
                key[-1],
                "success" if ok else "failed",
                time.perf_counter() - t_rel,
                retries=1,
            )
            if not ok:
                self.logger.error(
                    "Reclaim release rejected by scheduler req_id=%s instance_id=%s endpoint_id=%s",
                    self.req_info.req_id,
                    instance_id,
                    endpoint_id,
                )

    @contextlib.asynccontextmanager
    async def _manage_client_context(self, resource: ScheduledResource):
        endpoint = resource.endpoint
        t0_client = time.perf_counter()
        client_pool = HTTPClientPool()
        client = await client_pool.get_client(
            ip=endpoint.ip,
            port=endpoint.business_port,
            tls_config=self.config.infer_tls_config,
            keepalive_expiry=self.config.timeout_config.engine_client_keepalive_expiry,
        )
        elapsed_client_ms = (time.perf_counter() - t0_client) * 1000
        self.logger.debug(
            "Scheduling latency stage=get_http_client elapsed_ms=%.2f endpoint=%s:%s",
            elapsed_client_ms,
            endpoint.ip,
            endpoint.business_port,
        )
        previous = self._forward_resource
        self._forward_resource = resource
        try:
            yield client
        finally:
            self._forward_resource = previous

    @contextlib.asynccontextmanager
    async def _manage_resource_context(self, role: PDRole, release_func):
        resource: ScheduledResource | None = None
        trace_obj = self.req_info.trace_obj
        try:
            trace_obj.add_trace_event("Begin Scheduled Resource", is_meta=self.is_meta)
            resource = await self.prepare_resource(role)
            attributes = {
                "instance": f"{resource.instance.id}-{resource.instance.role}",
                "endpoint": f"{resource.endpoint.id}-{resource.endpoint.ip}:{resource.endpoint.business_port}",
            }
            trace_obj.add_trace_event("Scheduled Resource ok", attributes=attributes, is_meta=self.is_meta)
            yield resource
        finally:
            if resource:
                if asyncio.iscoroutinefunction(release_func):
                    with CancelScope(shield=True):
                        result = await release_func(resource)
                else:
                    result = release_func(resource)
                if not result:
                    self.logger.debug(
                        "release_func(%s) returned False instance_id=%s endpoint_id=%s state=%s",
                        role.name,
                        resource.instance.id,
                        resource.endpoint.id,
                        self.req_info.state,
                    )

    async def prepare_resource(
        self,
        role: PDRole,
        *,
        target_instance_id: int | None = None,
        required_engine_type: str | None = None,
        required_dispatch_capability: str | None = None,
    ) -> ScheduledResource:
        """Select instance + allocate workload (one RPC), record in RequestManager, retry on failure."""
        self.req_info.update_state(_scheduling_state_for_role(role))

        constraint = self.req_info.scheduling_constraint
        if target_instance_id is None and constraint is not None:
            target_instance_id = constraint.target_for_role(role)

        last_exception = None
        t0_prepare = time.perf_counter()
        for attempt in range(self.config.exception_config.max_retry):
            try:
                t0_select = time.perf_counter()
                scheduler_kwargs = {"target_instance_id": target_instance_id}
                if required_engine_type is not None:
                    scheduler_kwargs["required_engine_type"] = required_engine_type
                if required_dispatch_capability is not None:
                    scheduler_kwargs["required_dispatch_capability"] = required_dispatch_capability
                result = await self._scheduler.select_and_allocate(role, self.req_info, **scheduler_kwargs)
                elapsed_select_ms = (time.perf_counter() - t0_select) * 1000
                if _should_log_scheduling_sample(self.req_info.req_id):
                    self.logger.info(
                        "Scheduling latency role=%s stage=select_and_allocate elapsed_ms=%.2f attempt=%d/%d",
                        role,
                        elapsed_select_ms,
                        attempt + 1,
                        self.config.exception_config.max_retry,
                    )

                if result is None:
                    msg = f"No instance available for role {role} or allocate failed"
                    raise ValueError(msg)

                ins, endpoint, allocate_workload = result
                if not ins or not endpoint:
                    msg = f"Invalid scheduler result: {result}"
                    raise ValueError(msg)

                try:
                    recorded = await self._request_manager.add_req_workload(
                        self.req_info.req_id,
                        role,
                        allocate_workload,
                        instance_id=ins.id,
                        endpoint_id=endpoint.id,
                    )
                except BaseException as e:
                    # The ledger commit inside select_and_allocate already succeeded; if local
                    # bookkeeping is interrupted (incl. CancelledError, which is not an
                    # Exception subclass), roll the commit back before propagating.
                    self.logger.error(
                        "Workload bookkeeping interrupted after allocation; rolling back "
                        "req_id=%s role=%s instance_id=%s endpoint_id=%s error=%r",
                        self.req_info.req_id,
                        role,
                        ins.id,
                        endpoint.id,
                        e,
                    )
                    await self._rollback_allocated_workload(ins, endpoint, role, allocate_workload)
                    raise
                if not recorded:
                    await self._rollback_allocated_workload(ins, endpoint, role, allocate_workload)
                    msg = f"Request {self.req_info.req_id} already allocated for role {role}"
                    raise RuntimeError(msg)

                self.req_info.update_state(_allocated_state_for_role(role))

                elapsed_prepare_ms = (time.perf_counter() - t0_prepare) * 1000
                if _should_log_scheduling_sample(self.req_info.req_id):
                    self.logger.info(
                        "Scheduling role=%s allocated instance_id=%s endpoint_id=%s "
                        "job=%s endpoint=%s:%s total_ms=%.2f",
                        role,
                        ins.id,
                        endpoint.id,
                        ins.job_name,
                        endpoint.ip,
                        endpoint.business_port,
                        elapsed_prepare_ms,
                    )
                self.logger.debug(
                    "Dispatch api=%s len=%d endpoint_status=%s model=%s",
                    self.req_info.api,
                    self.req_info.req_len,
                    endpoint.status,
                    ins.model_name,
                )
                return ScheduledResource(instance=ins, endpoint=endpoint)

            except Exception as e:
                last_exception = e
                exc_info_flag = attempt == 0
                self.logger.warning(
                    "Scheduling attempt %d/%d failed for role %s: %s",
                    attempt + 1,
                    self.config.exception_config.max_retry,
                    role,
                    e,
                    exc_info=exc_info_flag,
                )

                if attempt < self.config.exception_config.max_retry - 1:
                    await asyncio.sleep(0.1)
                    continue

        self.req_info.update_state(ReqState.EXCEPTION)
        error_detail = f"Scheduling failed after {self.config.exception_config.max_retry} attempts, role: {role}"
        if last_exception:
            error_detail += f", last error: {str(last_exception)}"
        trace_obj = self.req_info.trace_obj
        trace_obj.set_trace_error_message(error_detail, is_meta=self.is_meta)

        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=error_detail)

    async def _rollback_allocated_workload(
        self,
        instance: Instance,
        endpoint: Endpoint,
        role: PDRole,
        allocate_workload: Workload,
    ) -> bool:
        """Undo a scheduler allocation if local request workload bookkeeping fails."""
        rollback_workload = allocate_workload.model_copy(update={"active_tokens": -allocate_workload.active_tokens})
        params = UpdateWorkloadParams(
            instance_id=instance.id,
            endpoint_id=endpoint.id,
            role=role,
            req_id=self.req_info.req_id,
            workload_action=WorkloadAction.RELEASE_TOKENS,
            workload_change=rollback_workload,
        )
        with CancelScope(shield=True):
            success = await self._scheduler.update_workload(params)
        if not success:
            self.logger.warning(
                "Failed to rollback allocated workload instance_id=%s endpoint_id=%s role=%s",
                instance.id,
                endpoint.id,
                role,
            )
        return success

    def _build_request_timeout(self, timeout: int) -> httpx.Timeout:
        """Bound the TCP connect phase without touching the overall request timeout.

        ``timeout`` (first_token_timeout / decode_first_token_timeout /
        infer_timeout) keeps governing
        read/write/pool exactly as before; only the connect phase gets an
        independent bounded limit. Without this, a blackholed engine address
        (pod deleted, IP released) fails only after the kernel SYN budget
        (~63s): the circuit breaker re-trips and the hybrid fallback engages
        far beyond the client timeout, so requests die instead of degrading.
        ``connect_timeout <= 0`` keeps the historical single-value behavior.
        """
        connect_timeout = self.config.exception_config.connect_timeout
        if connect_timeout > 0:
            return httpx.Timeout(timeout=timeout, connect=connect_timeout)
        return httpx.Timeout(timeout=timeout)

    async def forward_stream_request(
        self,
        api: str,
        req_data: dict,
        client: httpx.AsyncClient,
        timeout: int,
        *,
        on_response_ready: Callable[[], None] | None = None,
    ) -> AsyncGenerator[str, None]:
        trace_obj = self.req_info.trace_obj
        headers = {"Content-Type": "application/json", "X-Request-Id": self._forward_request_id(req_data)}
        trace_obj.set_trace_attribute("server.path", api, self.is_meta)
        headers.update(trace_obj.get_trace_headers_dict(self.is_meta))
        filtered_headers = filter_sensitive_headers(headers)
        safe_body_structure = build_safe_body_structure(req_data)
        self.logger.debug(
            "Forward stream request base_url: %s, api: %s, headers: %s, body: %s, timeout: %s",
            client.base_url,
            api,
            filtered_headers,
            safe_body_structure,
            timeout,
        )

        self.first_chunk_sent = False
        tracker = getattr(self.req_info, "_lifecycle_tracker", None)
        if tracker is not None:
            tracker.enter_executing()
        trace_obj.add_trace_event(f"Begin to stream: {client.base_url}/{api}, {client.timeout}", is_meta=self.is_meta)
        self._log_sched_to_p_if_needed()
        t0_forward = time.perf_counter()
        async with client.stream(
            "POST",
            f"/{api}",
            json=req_data,
            headers=headers,
            timeout=self._build_request_timeout(timeout),
        ) as response:
            trace_obj.add_trace_event(f"Stream ok: {response.status_code}", is_meta=self.is_meta)
            elapsed_to_connect_ms = (time.perf_counter() - t0_forward) * 1000
            if _should_log_scheduling_sample(self.req_info.req_id):
                self.logger.info(
                    "Scheduling latency stage=forward_to_engine_connect elapsed_ms=%.2f api=%s",
                    elapsed_to_connect_ms,
                    api,
                )
            if not response.is_success:
                error_body, body_truncated = await read_bounded_response_body(
                    response, self.config.exception_config.upstream_error_body_max_bytes
                )
                upstream_error = UpstreamHTTPError.from_response(
                    response,
                    body=error_body,
                    phase="stream",
                    truncated=body_truncated,
                )
                trace_obj.set_trace_error_message(str(upstream_error), is_meta=self.is_meta)
                raise upstream_error
            if on_response_ready is not None:
                on_response_ready()
            count_token = 0
            pending = b""
            async for chunk in response.aiter_bytes():
                if not self.first_chunk_sent and chunk:
                    self.first_chunk_sent = True
                    trace_obj.set_time_first_token()
                    elapsed_first_chunk_ms = (time.perf_counter() - t0_forward) * 1000
                    if _should_log_scheduling_sample(self.req_info.req_id):
                        self.logger.info(
                            "Scheduling latency stage=forward_to_engine_first_chunk elapsed_ms=%.2f api=%s",
                            elapsed_first_chunk_ms,
                            self.req_info.api,
                        )
                    self.req_info.update_state(ReqState.FIRST_TOKEN_FINISH)
                else:
                    count_token += 1
                pending += chunk
                while True:
                    split_idx = pending.find(b"\n\n")
                    delim_len = 2
                    split_idx_crlf = pending.find(b"\r\n\r\n")
                    if split_idx_crlf != -1 and (split_idx == -1 or split_idx_crlf < split_idx):
                        split_idx = split_idx_crlf
                        delim_len = 4
                    if split_idx == -1:
                        break
                    frame_end = split_idx + delim_len
                    frame = pending[:frame_end]
                    pending = pending[frame_end:]
                    yield frame
            if pending:
                # Keep backward compatibility for non-SSE upstream responses.
                yield pending
            trace_obj.set_count_token(count_token)

    async def forward_request(
        self,
        api: str,
        req_data: dict,
        client: httpx.AsyncClient,
        timeout: int,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Forward non-streaming request to the given resource

        Args:
            req_data: The request data to forward
            client: The client to scheduled endpoint

        Returns:
            The response from the endpoint
        """
        trace_obj = self.req_info.trace_obj
        tracker = getattr(self.req_info, "_lifecycle_tracker", None)
        if tracker is not None:
            tracker.enter_executing()
        headers = {'Content-Type': 'application/json', 'X-Request-Id': self._forward_request_id(req_data)}
        trace_obj.set_trace_attribute("server.path", api, self.is_meta)
        headers.update(trace_obj.get_trace_headers_dict(self.is_meta))
        if extra_headers:
            headers.update(extra_headers)

        filtered_headers = filter_sensitive_headers(headers)
        filtered_body = build_safe_body_structure(req_data)
        self.logger.debug(
            "Forward request base_url: %s, api: %s, headers: %s, body: %s, timeout: %s",
            client.base_url,
            api,
            filtered_headers,
            filtered_body,
            timeout,
        )

        trace_obj.add_trace_event(f"Begin to post: {client.base_url}/{api}, {client.timeout}", is_meta=self.is_meta)
        self._log_sched_to_p_if_needed()
        t0_forward = time.perf_counter()
        url = f"/{api}"
        async with self._open_nonstream_response(
            client,
            url,
            req_data=req_data,
            headers=headers,
            timeout=timeout,
        ) as (response, streamed):
            if not response.is_success:
                if streamed:
                    error_body, body_truncated = await read_bounded_response_body(
                        response, self.config.exception_config.upstream_error_body_max_bytes
                    )
                else:
                    # Compatibility for lightweight internal/test clients that only
                    # implement post(). Production httpx clients use the bounded path.
                    limit = max(self.config.exception_config.upstream_error_body_max_bytes, 0)
                    full_body = response.content
                    error_body = full_body[:limit]
                    body_truncated = len(full_body) > limit
                upstream_error = UpstreamHTTPError.from_response(
                    response,
                    body=error_body,
                    phase="non-stream",
                    truncated=body_truncated,
                )
                trace_obj.set_trace_error_message(str(upstream_error), is_meta=self.is_meta)
                raise upstream_error
            # Callers parse the returned response after this context exits, so cache
            # the complete successful body before the connection is closed.
            if streamed:
                await response.aread()

        trace_obj.add_trace_event(f"Post ok: {response.status_code}", is_meta=self.is_meta)
        elapsed_forward_ms = (time.perf_counter() - t0_forward) * 1000
        if _should_log_scheduling_sample(self.req_info.req_id):
            self.logger.info(
                "Scheduling latency stage=forward_to_engine elapsed_ms=%.2f api=%s",
                elapsed_forward_ms,
                api,
            )
        return response

    @contextlib.asynccontextmanager
    async def _open_nonstream_response(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        req_data: dict,
        headers: dict[str, str],
        timeout: int,
    ):
        if isinstance(client, httpx.AsyncClient):
            async with client.stream(
                "POST",
                url,
                json=req_data,
                headers=headers,
                timeout=self._build_request_timeout(timeout),
            ) as response:
                yield response, True
            return

        response = await client.post(
            url,
            json=req_data,
            headers=headers,
            timeout=self._build_request_timeout(timeout),
        )
        try:
            yield response, False
        finally:
            await response.aclose()

    def _infer_base_url_for_resource(self, resource: ScheduledResource) -> str:
        scheme = "https" if self.config.infer_tls_config.enable_tls else "http"
        ep = resource.endpoint
        return f"{scheme}://{format_address(ep.ip, ep.business_port)}"

    async def release_all(self, resource: ScheduledResource):
        """Release compute ledger (active_tokens)."""
        return await self._update_workload(resource, WorkloadAction.RELEASE_TOKENS)

    async def release_tokens(self, resource: ScheduledResource):
        return await self._update_workload(resource, WorkloadAction.RELEASE_TOKENS)

    async def do_encode(self, *, prefill: ScheduledResource | None = None) -> None:
        epd_config = self._active_epd_config()
        # Hybrid routing forwards original media and has no EC metadata consumer.
        if epd_config is not None and not self._supports_epd_metadata:
            return
        if not await self._check_can_encode():
            return
        trace_obj = self.req_info.trace_obj
        headers = trace_obj.get_trace_headers_dict(self.is_meta)
        trace_context = TracerManager().extract_trace_context(headers)
        with TracerManager().tracer.start_as_current_span("PD_Encode", context=trace_context) as span:
            self.is_meta = True
            trace_obj.meta_span = span
            trace_obj.meta_trace_headers = TracerManager().inject_trace_context()
            trace_obj.set_trace_attribute("requestId", self.req_info.req_id, is_meta=True)

            if epd_config is not None:
                await self._do_encode_epd(epd_config, prefill=prefill)
                return

            req_data = self.req_info.req_data.copy()
            max_retry = self.config.exception_config.transport_retry_limit
            for attempt in range(max_retry):
                req_data[OpenAIField.STREAM] = False
                req_data[OpenAIField.MAX_TOKENS] = 1
                req_data[OpenAIField.MIN_TOKENS] = 1
                if OpenAIField.MAX_COMPLETION_TOKENS in req_data:
                    req_data[OpenAIField.MAX_COMPLETION_TOKENS] = 1
                if OpenAIField.STREAM_OPTIONS in req_data:
                    del req_data[OpenAIField.STREAM_OPTIONS]

                try:
                    if await self._forward_encode(req_data, self.config.exception_config.infer_timeout) is not None:
                        break
                except asyncio.CancelledError:
                    self.logger.info(
                        "The non streaming request was terminated because of infer timeout or client disconnect."
                    )
                    self.req_info.cancel_scope()
                    raise
                except HTTPException:
                    self.req_info.cancel_scope()
                    raise
                except Exception as e:
                    self.logger.error(f"Post Decode error: {e}")
                    self.req_info.cancel_scope()
                    trace_obj.set_trace_error_message(f"Post Decode error: {e}", is_meta=self.is_meta)
                    trace_obj.set_trace_exception(e)

                    if attempt < max_retry - 1:
                        wait_time = self.config.exception_config.retry_delay * (2**attempt)
                        self.logger.info("Retrying non-streaming request in %.2f seconds...", wait_time)
                        await asyncio.sleep(wait_time)
                        continue

                    self.req_info.update_state(ReqState.EXCEPTION)
                    raise e

    async def _forward_encode(self, body: dict[str, Any], timeout: int) -> httpx.Response | None:
        async with (
            self._manage_resource_context(PDRole.ROLE_E, self.release_tokens) as resource,
            self._manage_client_context(resource) as client,
        ):
            cancel_scope = CancelScope()
            self.req_info.set_cancel_scope(cancel_scope, PDRole.ROLE_E)
            with cancel_scope:
                return await self.forward_request(self.req_info.api, body, client, timeout)
        # CancelScope suppresses a cancellation it issued, leaving no response.
        return None

    async def _do_encode_epd(self, epd_config: EpdConfig, *, prefill: ScheduledResource | None = None) -> None:
        """Publish embeddings via E and prepare the metadata-only prefill body."""
        trace_obj = self.req_info.trace_obj
        span = trace_obj.meta_span
        try:
            if epd_config.consumer_zmq:
                # An explicit address names one consumer; do not pin a rank.
                parallel = prefill.instance.parallel_config if prefill is not None else None
                if parallel is not None and parallel.dp_size > 1:
                    raise ValueError("consumer_zmq requires a single Prefill DP rank")
                dp_size, tp_size = 1, 1
            else:
                dp_size, tp_size = epd_config.p_dp_size, epd_config.p_tp_size
                if min(dp_size, tp_size) < 1:
                    raise ValueError("p_dp_size and p_tp_size must be positive without consumer_zmq")
            if prefill is not None and prefill.instance.enable_multi_endpoints:
                rank = prefill.endpoint.engine_dp_rank
                # This listener already selects the rank and only accepts local DP indices.
                rank_hint = None
            else:
                rank = consumer_rank(self.req_info.req_id, dp_size)
                rank_hint = rank if dp_size > 1 else None
            if not 0 <= rank < dp_size:
                raise ValueError(f"Prefill endpoint rank {rank} is outside configured DP size {dp_size}")
            consumer_zmq = resolve_consumer_zmq(
                explicit=epd_config.consumer_zmq,
                ip=epd_config.consumer_ec_ip,
                base_port=epd_config.consumer_ec_port,
                rank=rank,
                tp_size=tp_size,
            )
            client = EpdEncodeClient(
                consumer_zmq=consumer_zmq,
                max_images=epd_config.max_images,
                codec=epd_config.meta_codec,
                strict=epd_config.strict,
            )
        except (TypeError, ValueError) as exc:
            trace_obj.set_trace_error_message(str(exc), is_meta=True)
            if epd_config.strict:
                raise EpdRoutingError(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"EPD misconfigured: {exc}",
                ) from exc
            self.logger.error("EPD disabled for this request: %s", exc)
            return

        async def forward(body: dict[str, Any]) -> Any:
            max_retry = max(self.config.exception_config.transport_retry_limit, 1)
            for attempt in range(max_retry):
                try:
                    response = await self._forward_encode(body, epd_config.encode_timeout_s)
                    if response is None:
                        raise EpdEncodeError("encoder request was cancelled")
                    return response.json()
                except (asyncio.CancelledError, EpdEncodeError, ValueError):
                    self.req_info.cancel_scope()
                    raise
                except Exception as exc:
                    if attempt >= max_retry - 1:
                        self.req_info.cancel_scope()
                        raise
                    self.logger.warning(
                        "EPD encode retry %d/%d req_id=%s error=%r",
                        attempt + 1,
                        max_retry,
                        self.req_info.req_id,
                        exc,
                    )
                    await asyncio.sleep(min(2**attempt, 4))
            return None

        try:
            self._epd_prefill_body = await client.run(self.req_info.req_data, forward)
            if self._epd_prefill_body is not None:
                self._epd_dp_rank = rank_hint
            span.set_attribute("epd.metadata_only", self._epd_prefill_body is not None)
            span.set_attribute("epd.consumer_rank", rank)
        except EpdEncodeError as exc:
            trace_obj.set_trace_error_message(str(exc), is_meta=True)
            raise EpdRoutingError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"EPD encode failed: {exc}",
            ) from exc
        finally:
            for stage, duration_ms in client.timings_ms.items():
                span.set_attribute(f"epd.{stage}_ms", duration_ms)

    async def _check_can_encode(self) -> bool:
        messages = self.req_info.req_data.get("messages")
        if not messages:
            return False
        is_multimodal = False
        for msg in messages:
            if not isinstance(msg.get("content"), list):
                continue

            for content_item in msg["content"]:
                content_type = content_item.get("type")
                if not content_type:
                    continue

                if content_type in {"image_url", "video_url"}:
                    is_multimodal = True
                    break

        if not is_multimodal:
            return False

        instance_readiness = await self._scheduler.has_required_instances()
        if instance_readiness not in {
            InstanceReadiness.REQUIRED_MET_EPD,
            InstanceReadiness.ENCODE_PREFILL,
        }:
            epd_config = self._active_epd_config()
            if epd_config is not None and epd_config.strict:
                raise EpdRoutingError(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="EPD encoder is unavailable",
                )
            return False

        return True

    def _active_epd_config(self) -> EpdConfig | None:
        epd_config = getattr(self.config, "epd_config", None)
        return epd_config if epd_config is not None and epd_config.enabled else None

    async def _update_workload(self, resource: ScheduledResource, action: WorkloadAction):
        """Update the given resource's workload.
        Delegates to WorkloadActionHandler to compute workload_change, update RequestManager, then call Scheduler.
        """
        workload_change, role = await self._workload_action_handler.compute_and_update(
            resource,
            self.req_info.req_id,
            action,
            self.req_info,
        )
        if workload_change is None or role is None:
            return False
        params = UpdateWorkloadParams(
            instance_id=resource.instance.id,
            endpoint_id=resource.endpoint.id,
            role=resource.instance.role,
            req_id=self.req_info.req_id,
            workload_action=action,
            workload_change=workload_change,
        )
        # Shield covers finalize_release too: it is the only gate against re-sending this release,
        # so it must not be interrupted by the same cancellation that shields update_workload.
        t_rel = time.perf_counter()
        with CancelScope(shield=True):
            try:
                ok = await self._scheduler.update_workload(params)
            except TimeoutError:
                if action == WorkloadAction.RELEASE_TOKENS:
                    get_request_lifecycle_metrics().record_resource_release(
                        role, "timeout", time.perf_counter() - t_rel
                    )
                raise
            except Exception:
                if action == WorkloadAction.RELEASE_TOKENS:
                    get_request_lifecycle_metrics().record_resource_release(role, "failed", time.perf_counter() - t_rel)
                raise
            if action == WorkloadAction.RELEASE_TOKENS:
                get_request_lifecycle_metrics().record_resource_release(
                    role, "success" if ok else "failed", time.perf_counter() - t_rel
                )
            if ok and action == WorkloadAction.RELEASE_TOKENS:
                try:
                    await self._workload_action_handler.finalize_release(self.req_info.req_id, role)
                except Exception as exc:
                    # Scheduler already applied the release; keep the ACK as success regardless.
                    self.logger.warning(
                        "finalize_release failed after scheduler ACK req_id=%s action=%s: %s",
                        self.req_info.req_id,
                        action.value,
                        exc,
                    )
        return ok

    async def _submit_token_sample(
        self,
        p_instance_id: int | None,
        d_instance_id: int,
        request_info: dict,
        decode_resource: ScheduledResource | None = None,
    ) -> None:
        if self._sampling_manager is None:
            return
        try:
            d_url = ""
            if decode_resource is not None:
                d_url = self._infer_base_url_for_resource(decode_resource)
            req_data = self.req_info.req_data
            request_structure = json.dumps(build_safe_body_structure(req_data), ensure_ascii=False)
            sample = build_decode_sample(
                p_instance_id,
                d_instance_id,
                request_info,
                self.req_info.req_id,
                model=req_data.get("model", "") or "",
                d_infer_base_url=d_url,
                trace_headers=self.req_info.trace_obj.get_trace_headers_dict(),
                request_structure=request_structure,
            )
            _log_sample_submission(sample)
            self._sampling_manager.enqueue_sample(sample)
        except Exception as e:
            self.logger.warning("_submit_token_sample failed: %s", e)

    def _init_sampling_state(self) -> dict:
        return {
            "enabled": False,
            "lp_count": self.config.precision_detection_config.logprobs_count,
            "logprobs_metadata": None,
            "info": {},
        }

    async def _claim_precision_sample(
        self,
        decode_resource: ScheduledResource | None,
        request_data: dict,
        sampling_state: dict,
    ) -> bool:
        """Claim D-instance admission and inject fields only for the selected request."""
        if (
            decode_resource is None
            or decode_resource.instance is None
            or self._sampling_manager is None
            or not self.config.precision_detection_config.precision_check_enabled
        ):
            return False
        d_instance_id = decode_resource.instance.id
        if not await self._sampling_manager.claim_sample(d_instance_id, time.time()):
            return False
        metadata = inject_logprobs(
            request_data,
            self.config.precision_detection_config,
            req_id=self.req_info.req_id,
        )
        sampling_state["enabled"] = True
        sampling_state["lp_count"] = metadata.effective_count
        sampling_state["logprobs_metadata"] = metadata
        return True

    async def _claim_precision_sample_tokenized(
        self,
        decode_resource: ScheduledResource | None,
        tokenized_requests: list,
        sampling_state: dict,
    ) -> bool:
        """Claim D-instance admission and inject fields into token-only engine bodies.

        Token-only requests bypass the OpenAI-shaped ``request_data`` body, so the
        injected fields must land on each selected ``EngineRequest.body`` (and its
        ``sampling_params``). Preserve an explicit client width from Render's
        metadata: sampling may expand a request, never narrow it.
        """
        if (
            not tokenized_requests
            or decode_resource is None
            or decode_resource.instance is None
            or self._sampling_manager is None
            or not self.config.precision_detection_config.precision_check_enabled
        ):
            return False
        d_instance_id = decode_resource.instance.id
        if not await self._sampling_manager.claim_sample(d_instance_id, time.time()):
            return False
        sampling_width = self.config.precision_detection_config.logprobs_count
        for engine_request in tokenized_requests:
            body = engine_request.body
            sampling_params = body.get("sampling_params")
            client_width = self._tokenized_logprobs_width(body, sampling_params)
            effective_width = max(client_width, sampling_width)
            body["logprobs"] = effective_width
            if isinstance(sampling_params, dict):
                sampling_params["logprobs"] = effective_width
            body["return_token_ids"] = True
            body["return_tokens_as_token_ids"] = True
        sampling_state["enabled"] = True
        sampling_state["lp_count"] = max(
            self._tokenized_logprobs_width(request.body, request.body.get("sampling_params"))
            for request in tokenized_requests
        )
        # The derendered client-visible body keeps the client's original logprobs
        # contract; Motor-requested logprobs never surface, so no width projection
        # is needed for the token-only path.
        sampling_state["logprobs_metadata"] = None
        logger.debug(
            "PrecisionSample: claimed token-only d_instance_id=%s req_id=%s logprobs=%d prompts=%d",
            d_instance_id,
            self.req_info.req_id,
            sampling_state["lp_count"],
            len(tokenized_requests),
        )
        return True

    @staticmethod
    def _tokenized_logprobs_width(body: dict, sampling_params: object) -> int:
        """Return the explicit positive client width retained by a token-only body."""
        candidates = [body.get("logprobs")]
        if isinstance(sampling_params, dict):
            candidates.append(sampling_params.get("logprobs"))
        return max(
            (value for value in candidates if isinstance(value, int) and not isinstance(value, bool) and value > 0),
            default=0,
        )

    def _collect_logprobs_from_stream_chunk(self, chunk: bytes, sampling_state: dict) -> bytes:
        if not sampling_state["enabled"] or not chunk:
            return chunk
        if not stream_chunk_needs_sampling_parse(chunk):
            return chunk
        chunk_json = parse_stream_chunk_json(chunk, self.logger)
        if chunk_json is None:
            return chunk
        update_token_id_cache(sampling_state["info"], chunk_json)
        sampling_resp.update_logprob_cache(
            sampling_state["info"],
            chunk_json,
            logprobs_count=sampling_state["lp_count"],
        )
        has_logprobs_field = any(isinstance(ch, dict) and "logprobs" in ch for ch in chunk_json.get("choices") or [])
        changed = sampling_resp.project_logprobs_for_client(
            chunk_json,
            metadata=sampling_state["logprobs_metadata"],
        )
        if not has_logprobs_field or not changed:
            return chunk
        return encode_stream_chunk_bytes(chunk, chunk_json)

    def _preserve_chat_token_id_keys(self, resource: ScheduledResource | None) -> bool:
        engine_type = getattr(resource.instance, "engine_type", None) if resource is not None else None
        return (
            self.req_info.effective_entry_api().strip("/") == "v1/chat/completions"
            and (engine_type or "").strip().lower() == "vllm"
        )

    def _process_stream_chunk_for_client(
        self,
        chunk: bytes,
        *,
        sampling_state: dict | None = None,
        stream_adapter_state: dict[str, Any] | None = None,
        rescheduler: Any | None = None,
        usage_merger: Callable[[bytes], bytes] | None = None,
        internal_filter: Callable[[bytes], bytes] | None = None,
        preserve_chat_token_id_keys: bool = False,
    ) -> bytes:
        """Apply the shared client-visible stream transformations in one order."""
        if sampling_state is not None:
            chunk = self._collect_logprobs_from_stream_chunk(chunk, sampling_state)
        if rescheduler is not None:
            chunk = rescheduler.process_stream_chunk(
                chunk,
                stream_adapter_state=stream_adapter_state if stream_adapter_state is not None else {},
                preserve_chat_token_id_keys=preserve_chat_token_id_keys,
            )
        else:
            if usage_merger is not None:
                chunk = usage_merger(chunk)
            chunk = strip_stream_chunk_bytes_for_client(
                chunk,
                client_return_token_ids=self.req_info.client_expects_token_ids,
                preserve_chat_token_id_keys=preserve_chat_token_id_keys,
            )
        if internal_filter is not None:
            chunk = internal_filter(chunk)
        return chunk

    def _collect_logprobs_from_nonstream_body(self, body: dict, sampling_state: dict) -> dict:
        if not sampling_state["enabled"]:
            return body
        info = sampling_state["info"]
        update_token_id_cache(info, body)
        sampling_resp.update_logprob_cache(info, body, logprobs_count=sampling_state["lp_count"])
        return body

    def _strip_logprobs_for_client(self, body: dict, sampling_state: dict) -> None:
        if not sampling_state["enabled"]:
            return
        sampling_resp.project_logprobs_for_client(
            body,
            metadata=sampling_state["logprobs_metadata"],
        )

    def _log_request_details(self):
        current_time = time.time()
        cost_time = current_time - self.req_info.status[ReqState.ARRIVE]
        self.logger.debug(
            "API: %s, Length: %d, State: %s, Cost Time: %s, All status Time: %s",
            self.req_info.api,
            self.req_info.req_len,
            self.req_info.state,
            cost_time,
            self.req_info.status,
        )
