# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from typing import AsyncGenerator, Any, Iterator, Callable
import asyncio
import contextlib
import json
import time
from contextlib import aclosing
import httpx
from fastapi.responses import JSONResponse, Response
from fastapi import HTTPException
from starlette import status

from motor.common.http.http_client import HTTPClientPool
from motor.common.http.security_utils import sanitize_error_message
from motor.coordinator.domain import ScheduledResource
from motor.coordinator.models.request import ReqState
from motor.coordinator.scheduler.runtime.scheduling_obs_metrics import (
    classify_and_record_kv_attribution,
    mark_kv_cache_load_failed,
)
from motor.coordinator.render.models import TokenizedRequest
from motor.coordinator.render.streaming_response import StreamingRenderSession
from motor.coordinator.render.vllm_render_client import VLLMRenderClient
from motor.coordinator.router.token_only import (
    build_response_ready_callbacks,
    build_streaming_render_session,
    build_token_only_batch,
    finish_token_only_response,
    gather_generate_responses,
    is_token_only_unsupported,
    merge_token_only_streams,
    token_only_request_id,
)
from motor.coordinator.router.adapters.pd_protocol import (
    EngineEndpointMetadata,
    EngineLegSpec,
    EnginePhase,
    EngineRequest,
    GenerationConstraint,
    LegContext,
    VllmProtocolAdapter,
)
from motor.coordinator.router.strategies.base import BaseRouter, check_cancel_error
from motor.coordinator.router.render_execution import (
    RenderAttemptPlan,
    RenderExecutionMode,
    build_render_attempt_plan,
    can_fallback_to_native,
    merge_native_completion_responses,
    merge_native_completion_streams,
)
from motor.coordinator.router.rescheduler.rescheduler import Rescheduler, RetryRequestPlan
import motor.coordinator.router.adapters as adapters
from motor.coordinator.router.adapters.completion_to_chat import adapt_completion_nonstream_to_chat
from motor.common.resources.instance import PDRole
from motor.common.resources.dispatch import DispatchPlan
from motor.coordinator.domain.scheduling import (
    get_decode_colocation_candidate_ids,
    has_decode_colocation_candidate,
)
from motor.coordinator.metrics.request_lifecycle_metrics import (
    get_request_lifecycle_metrics,
)
from motor.coordinator.tracer.tracing import TracerManager
from motor.coordinator.router.upstream_error import (
    UpstreamHTTPError,
    is_cb_reportable_failure,
    is_retryable_upstream_error,
    render_sse_error_chunk,
)
from motor.coordinator.router.stream_response import (
    CommitAwareStreamingResponse,
    StreamCommitController,
)


class PDHybridRouter(BaseRouter):
    """Handle request with a single PD hybrid instance"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._resolved_roles: tuple[PDRole, ...] | None = None
        self._stream_commit_controller: StreamCommitController | None = None
        self._stream_body_sent = False
        self._scheduled_resource: ScheduledResource | None = None
        self._cb_iid: int | None = None
        self._render_client: VLLMRenderClient | None = None
        self._streaming_render_session: StreamingRenderSession | None = None
        self._active_retry_plan: RetryRequestPlan | None = None
        self._render_plan: RenderAttemptPlan | None = None
        self._render_plan_key: tuple[str, int, int] | None = None
        self.rescheduler = Rescheduler(
            self.config.exception_config.reschedule_enabled,
            self.req_info,
            self.logger,
        )

    def _get_streaming_render_session(self) -> StreamingRenderSession | None:
        if self._streaming_render_session is None:
            self._streaming_render_session = build_streaming_render_session(self.req_info, self._render_client)
        return self._streaming_render_session

    def _decode_colocation_enabled(self) -> bool:
        scheduler_config = getattr(self.config, "scheduler_config", None)
        return bool(getattr(scheduler_config, "enable_pd_separation_fallback_to_hybrid", True))

    def _mark_decode_colocation(self) -> None:
        error_message = "No union or prefill instances available, degraded to decode co-location"
        self.logger.warning("%s", error_message)
        self.req_info.trace_obj.route_degradation = "decode_co_location"
        self.req_info.trace_obj.set_trace_attribute("routing.degradation", "decode_co_location")
        self.req_info.trace_obj.set_trace_error_message(error_message, is_meta=True)

    def set_render_client(self, render_client: VLLMRenderClient | None) -> None:
        """Attach the request worker's shared Render/Derender client."""
        self._render_client = render_client

    def _render_execution_mode(self) -> RenderExecutionMode:
        plan = self._render_attempt_plan()
        return plan.mode if plan is not None else RenderExecutionMode.NATIVE_FULL

    def _render_attempt_plan(self) -> RenderAttemptPlan | None:
        resource = self._scheduled_resource
        engine_type = ""
        if resource is not None and resource.instance is not None:
            engine_type = resource.instance.engine_type
        key = (str(engine_type).strip().lower(), self.rescheduler.retry_count, id(self._active_retry_plan))
        if self._render_plan_key != key:
            self._render_plan = build_render_attempt_plan(
                self.req_info,
                self.config,
                engine_type,
                attempt_seq=self.rescheduler.retry_count + 1,
                retry_plan=self._active_retry_plan,
            )
            self._render_plan_key = key
        return self._render_plan

    def _inject_render_tokens_into_native_request(
        self,
        body: dict[str, Any],
        api: str,
    ) -> bool:
        if self._render_execution_mode() is not RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE:
            return False
        plan = self._render_attempt_plan()
        if plan is None:
            return False
        return VllmProtocolAdapter.inject_render_prompt_tokens(
            body,
            api,
            plan.tokenized_requests,
        )

    @contextlib.asynccontextmanager
    async def _optional_request_context(self, manage_request_context: bool):
        if manage_request_context:
            async with self._manage_request_context():
                yield
        else:
            yield

    async def _resolve_candidate_roles(self) -> tuple[PDRole, ...]:
        """Pick a single scheduling role with unblocked instances for hybrid mode."""
        if self._resolved_roles is not None:
            return self._resolved_roles

        get_unblocked = getattr(self._scheduler, "get_unblocked_instances", None)
        if get_unblocked is not None:
            for role in (PDRole.ROLE_U, PDRole.ROLE_P):
                if await get_unblocked(role):
                    self._resolved_roles = (role,)
                    return self._resolved_roles
            if self._decode_colocation_enabled() and await has_decode_colocation_candidate(self._scheduler):
                self._mark_decode_colocation()
                self._resolved_roles = (PDRole.ROLE_D,)
                return self._resolved_roles
            self._resolved_roles = ()
            return self._resolved_roles

        roles = await self._scheduler.get_available_instance_roles()
        if PDRole.ROLE_U in roles:
            self._resolved_roles = (PDRole.ROLE_U,)
            return self._resolved_roles

        if PDRole.ROLE_P in roles:
            error_message = "No union instances available, using prefill instances for single-node scheduling"
            self.logger.info(error_message)
            self.req_info.trace_obj.set_trace_error_message(error_message, is_meta=True)
            self._resolved_roles = (PDRole.ROLE_P,)
            return self._resolved_roles

        if (
            PDRole.ROLE_D in roles
            and self._decode_colocation_enabled()
            and await has_decode_colocation_candidate(self._scheduler)
        ):
            self._mark_decode_colocation()
            self._resolved_roles = (PDRole.ROLE_D,)
            return self._resolved_roles

        self._resolved_roles = ()
        return self._resolved_roles

    @contextlib.contextmanager
    def _inference_span(self) -> Iterator[Any]:
        trace_obj = self.req_info.trace_obj
        headers = trace_obj.get_trace_headers_dict(is_meta=False)
        trace_context = TracerManager().extract_trace_context(headers)
        with TracerManager().tracer.start_as_current_span("PDHybrid_Inference", context=trace_context) as span:
            trace_obj.meta_span = span
            trace_obj.meta_trace_headers = TracerManager().inject_trace_context()
            trace_obj.set_trace_attribute("requestId", self.req_info.req_id, is_meta=True)
            if trace_obj.meta_error_message:
                trace_obj.set_trace_error_message(trace_obj.meta_error_message, is_meta=True)
            yield span

    @contextlib.asynccontextmanager
    async def _manage_hybrid_resource_context(self, attempt: int, max_retry: int):
        """Schedule using the role resolved from instance pool pre-check."""
        self._cb_iid = None  # reset before each attempt so stale id is never mis-reported
        candidate_roles = await self._resolve_candidate_roles()
        if not candidate_roles:
            error_message = "No available instance for hybrid scheduling"
            self.req_info.trace_obj.set_trace_error_message(error_message, is_meta=True)
            raise HTTPException(status_code=503, detail=error_message)

        role = candidate_roles[0]
        async with self._manage_resource_context(role, self.release_all) as resource:
            self._scheduled_resource = resource
            if resource.instance and resource.endpoint:
                self._cb_iid = resource.instance.id
            yield resource

    async def prepare_resource(
        self,
        role: PDRole,
        *,
        target_instance_id: int | None = None,
        required_engine_type: str | None = None,
        required_dispatch_capability: str | None = None,
    ) -> ScheduledResource:
        """Pin Decode co-location to an instance that passed the capability gate."""
        if role != PDRole.ROLE_D:
            return await super().prepare_resource(
                role,
                target_instance_id=target_instance_id,
                required_engine_type=required_engine_type,
                required_dispatch_capability=required_dispatch_capability,
            )

        candidate_ids = await get_decode_colocation_candidate_ids(self._scheduler)
        if not candidate_ids:
            raise HTTPException(status_code=503, detail="No eligible Decode instance for co-location")
        selected_target = target_instance_id
        constraint = self.req_info.scheduling_constraint
        if selected_target is None and constraint is not None:
            selected_target = constraint.target_for_role(role)
        if selected_target is not None and selected_target not in candidate_ids:
            raise HTTPException(status_code=503, detail="Target Decode instance is not eligible for co-location")
        return await super().prepare_resource(
            role,
            target_instance_id=selected_target,
            required_engine_type="vllm",
            required_dispatch_capability=DispatchPlan.DECODE_COLOCATION.value,
        )

    async def _report_cb(self, event: str) -> None:
        iid = getattr(self, "_cb_iid", None)
        if iid is not None:
            await self._scheduler.report_cb_event(iid, event)

    def _instance_label(self) -> str:
        """Serving-instance log label, mirroring unified PD's P=[...] D=[...] style."""
        resource = self._scheduled_resource
        if resource is None:
            return "U=[unscheduled]"
        return f"U=[{resource.endpoint.ip} {resource.instance.job_name}]"

    @contextlib.asynccontextmanager
    async def _manage_canceller_context(self, resource: ScheduledResource):
        """Register a node-fault canceller on the endpoint HTTP client for this attempt.

        When the instance is removed from the pool (node fault), ``cancel_all`` cancels
        the in-flight request task with a ``NODE_FAULT`` reason so the retry loop can
        reschedule instead of hanging until transport timeout.
        """
        pool = HTTPClientPool()
        pool_key = pool._get_pool_key(
            resource.endpoint.ip,
            resource.endpoint.business_port,
            self.config.infer_tls_config,
        )
        task = asyncio.current_task()

        async def _cancel_inflight_attempt(reason: str = ""):
            if task is not None and not task.done():
                task.cancel(msg=reason)

        pool.register_canceller(pool_key, self.req_info.req_id, _cancel_inflight_attempt)
        try:
            yield
        finally:
            pool.unregister_canceller(pool_key, self.req_info.req_id)

    @staticmethod
    def _uncancel_current_task():
        """Clear pending cancellation state after a retryable node-fault cancel."""
        task = asyncio.current_task()
        while task is not None and task.cancelling():
            task.uncancel()

    @contextlib.asynccontextmanager
    async def _inference_lifecycle(  # pylint: disable=contextmanager-generator-missing-cleanup
        self, attempt: int, max_retry: int, *, manage_request_context: bool = True
    ):
        """Tracer span + request lifecycle + hybrid scheduling + HTTP client."""
        with self._inference_span():
            async with (
                self._optional_request_context(manage_request_context),
                self._manage_hybrid_resource_context(attempt, max_retry) as resource,
                self._manage_client_context(resource) as client,
                self._manage_canceller_context(resource),
            ):
                yield client

    async def handle_request(self, *, manage_request_context: bool = True) -> Response:
        req_data = self._copy_request_body(self.req_info.req_data)

        if self.req_info.req_data.get("stream", False):
            self._stream_commit_controller = StreamCommitController.requiring({"engine"})
            return CommitAwareStreamingResponse(
                self._generate_stream(req_data, manage_request_context=manage_request_context),
                self._stream_commit_controller,
                on_first_body_sent=self._mark_stream_body_sent,
                timeout=self._stream_overall_timeout(),
            )
        return await self._generate_post(req_data, manage_request_context=manage_request_context)

    def _copy_request_body(self, req_data: dict[str, Any]) -> dict[str, Any]:
        """Keep original media and remove EPD handles from hybrid requests."""
        body = req_data.copy()
        if self._active_epd_config() is not None:
            body.pop("ec_transfer_params", None)
        return body

    def _mark_stream_body_sent(self) -> None:
        self._stream_body_sent = True

    def _init_hybrid_sampling_state(self) -> dict:
        return self._init_sampling_state()

    async def _maybe_submit_hybrid_sample(self, resource: ScheduledResource | None, sampling_state: dict) -> None:
        if not sampling_state["enabled"] or self._sampling_manager is None or resource is None:
            return
        info = sampling_state["info"]
        info.setdefault("cached_output_token_ids", [])
        info.setdefault("cached_prompt_token_ids", self.req_info.token_ids)
        union_id = resource.instance.id
        await self._submit_token_sample(None, union_id, info, resource)

    async def _stream_inference_attempt(  # pylint: disable=contextmanager-generator-missing-cleanup
        self,
        req_data: dict[str, Any],
        api: str,
        attempt: int,
        max_retry: int,
        stream_adapter_state: dict[str, Any],
        sampling_state: dict,
        *,
        manage_request_context: bool = True,
        on_response_ready: Callable[[], None] | None = None,
    ) -> AsyncGenerator[str, None]:
        trace_obj = self.req_info.trace_obj
        reschedule_enabled = self.config.exception_config.reschedule_enabled
        ready_cb = on_response_ready
        if ready_cb is None:

            def ready_cb() -> None:
                self._stream_commit_controller.mark_ready("engine", attempt + 1)

        resource = None
        async with self._inference_lifecycle(
            attempt, max_retry, manage_request_context=manage_request_context
        ) as client:
            resource = self._scheduled_resource
            tokenized_inputs = self._tokenized_hybrid_inputs(allow_streaming=True)
            tokenized_requests = self._tokenized_hybrid_requests(
                attempt,
                allow_streaming=True,
                request_data=req_data,
                tokenized_inputs=tokenized_inputs,
            )
            native_decode = self._render_execution_mode() is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE
            if tokenized_requests:
                await self._claim_precision_sample_tokenized(resource, tokenized_requests, sampling_state)
            else:
                await self._claim_precision_sample(resource, req_data, sampling_state)
                self._inject_render_tokens_into_native_request(req_data, api)

            if tokenized_requests:
                if not native_decode and self._render_client is None:
                    raise RuntimeError("Derender client is not configured")
                ready_callbacks = build_response_ready_callbacks(len(tokenized_requests), ready_cb)
                streams = [
                    self.forward_stream_request(
                        request.api,
                        request.body,
                        client,
                        self.config.exception_config.first_token_timeout,
                        on_response_ready=ready_callbacks[index],
                    )
                    for index, request in enumerate(tokenized_requests)
                ]

                def before_derender(index: int, chunk: bytes) -> bytes:
                    if index == 0:
                        return self._collect_logprobs_from_stream_chunk(chunk, sampling_state)
                    return chunk

                if native_decode:
                    response_stream = merge_native_completion_streams(
                        streams,
                        request_id=self.req_info.req_id,
                        model=self.req_info.req_data.get("model"),
                        choices_per_prompt=int(self.req_info.req_data.get("n", 1)),
                        before_merge=before_derender,
                    )
                else:
                    response_stream = merge_token_only_streams(
                        self.req_info,
                        self._render_client,
                        streams,
                        tokenized_requests=tokenized_inputs,
                        session=self._get_streaming_render_session(),
                        emit_prompt_token_ids=not bool(self.req_info.prompt_token_ids),
                        before_derender=before_derender,
                    )
            else:
                response_stream = self.forward_stream_request(
                    api,
                    req_data,
                    client,
                    self.config.exception_config.first_token_timeout,
                    on_response_ready=ready_cb,
                )

            preserve_chat_token_id_keys = self._preserve_chat_token_id_keys(resource)
            stream_usage: dict[str, Any] | None = None
            async for chunk in response_stream:
                if b"usage" in chunk:
                    chunk_json = adapters.parse_stream_chunk_json(chunk, self.logger)
                    if isinstance(chunk_json, dict) and isinstance(chunk_json.get("usage"), dict):
                        stream_usage = chunk_json["usage"]
                yield self._process_stream_chunk_for_client(
                    chunk,
                    sampling_state=None if tokenized_requests else sampling_state,
                    stream_adapter_state=stream_adapter_state,
                    rescheduler=(self.rescheduler if reschedule_enabled and len(tokenized_requests) <= 1 else None),
                    preserve_chat_token_id_keys=preserve_chat_token_id_keys,
                )

            classify_and_record_kv_attribution(self.req_info, usage=stream_usage)
            self.req_info.update_state(ReqState.DECODE_END)
            await self._maybe_submit_hybrid_sample(resource, sampling_state)
            self.logger.info(trace_obj.set_end_and_ttft_tpot())

    async def _generate_stream(
        self, req_data: dict[str, Any], *, manage_request_context: bool = True
    ) -> AsyncGenerator[str, None]:
        """
        Handling hybrid streaming requests
        """
        trace_obj = self.req_info.trace_obj
        with self._trace_span("PDHybrid_Stream", True):
            await self.do_encode()
            self.is_meta = False
            self.logger.debug("Handling hybrid streaming request")
            max_retry = max(self.config.exception_config.transport_retry_limit, 1)
            reschedule_enabled = self.config.exception_config.reschedule_enabled
            api = self.req_info.api

            retry_started_at: float | None = None
            for attempt in range(max_retry):
                get_request_lifecycle_metrics().record_attempt("pd_hybrid")
                stream_adapter_state: dict[str, Any] = {}
                sampling_state = self._init_hybrid_sampling_state()
                attempt_req = req_data.copy()
                attempt_api = api
                if not self._stream_commit_controller.commit_sealed:
                    self._stream_commit_controller.begin_attempt(attempt + 1)
                render_session = self._get_streaming_render_session()
                if render_session is not None:
                    render_session.begin_attempt()
                render_attempt_visible = False
                render_attempt_succeeded = False
                try:
                    self._active_retry_plan = None
                    if attempt > 0:
                        if retry_started_at is None:
                            retry_started_at = time.perf_counter()
                        self.rescheduler.is_rescheduling = True
                        self.rescheduler.retry_count = attempt
                        if reschedule_enabled:
                            self._active_retry_plan = self.rescheduler.build_retry_plan(attempt_req)
                            if self._active_retry_plan is not None:
                                attempt_req, attempt_api = self.rescheduler.apply_retry_plan(
                                    attempt_req,
                                    self._active_retry_plan,
                                )
                        self.logger.warning("Rescheduling stream[%d/%d] to a new hybrid instance", attempt, max_retry)
                    if reschedule_enabled:
                        attempt_req["return_token_ids"] = True
                    async with aclosing(
                        self._stream_inference_attempt(
                            attempt_req,
                            attempt_api,
                            attempt,
                            max_retry,
                            stream_adapter_state,
                            sampling_state,
                            manage_request_context=manage_request_context,
                        )
                    ) as attempt_stream:
                        async for chunk in attempt_stream:
                            render_attempt_visible = True
                            yield chunk
                    render_attempt_succeeded = True
                    if retry_started_at is not None:
                        get_request_lifecycle_metrics().record_retry_recovered(
                            "pd_hybrid", time.perf_counter() - retry_started_at
                        )
                    await self._report_cb("success")
                    return
                except asyncio.CancelledError as e:
                    reason, cancel_retryable = check_cancel_error(e)
                    retry = (
                        cancel_retryable
                        and attempt < max_retry - 1
                        and (not self._stream_body_sent or reschedule_enabled)
                    )
                    self.logger.warning(
                        "Cancelled stream[%d/%d]: %s because of %s, retry=%s",
                        attempt,
                        max_retry,
                        self._instance_label(),
                        reason,
                        retry,
                    )
                    if not retry:
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_duration(
                                "pd_hybrid", time.perf_counter() - retry_started_at
                            )
                        if not cancel_retryable:
                            # Client disconnect or dispatch abort: propagate cancellation;
                            # the engine aborts via upstream connection closure.
                            raise
                        # Node-fault cancel with retries exhausted: clear the pending
                        # cancellation, then raise (don't yield) so the commit-aware response
                        # renders the error itself -- a proper HTTP error before commit, or an
                        # SSE error chunk after. Yielding here would stall _pump_stream on
                        # wait_committed() when the failure happens before HTTP 200 was sent.
                        self._uncancel_current_task()
                        error = RuntimeError(f"Cancelled because of {reason}")
                        trace_obj.set_trace_error_message(str(error))
                        trace_obj.set_trace_error_message(str(error), is_meta=True)
                        self.req_info.update_state(ReqState.EXCEPTION)
                        await self._report_cb("failure")
                        raise error
                    if retry_started_at is None:
                        retry_started_at = time.perf_counter()
                    get_request_lifecycle_metrics().record_retry("pd_hybrid", "cancelled")
                    self._uncancel_current_task()
                    await self._report_cb("failure")
                except httpx.TimeoutException as e:
                    elapsed_ms = (time.time() - self.req_info.status[ReqState.ARRIVE]) * 1000
                    trace_obj.set_trace_timeout("first_token_timeout", elapsed_ms)
                    trace_obj.set_trace_error_message(f"Hybrid stream timeout: {e}")
                    trace_obj.set_trace_prompt(req_data)
                    trace_obj.set_trace_exception(e)
                    trace_obj.set_trace_status(e)
                    self.req_info.update_state(ReqState.TIMEOUT)
                    self.logger.error(
                        "Hybrid stream timeout (attempt %d/%d) after %.0fms: %s",
                        attempt + 1,
                        max_retry,
                        elapsed_ms,
                        str(e),
                    )
                    if self.first_chunk_sent or self._stream_commit_controller.ready_to_commit:
                        tracker = getattr(self.req_info, "_lifecycle_tracker", None)
                        if tracker is not None:
                            tracker.set_terminal_hint("timeout")
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_duration(
                                "pd_hybrid", time.perf_counter() - retry_started_at
                            )
                        yield self._generate_streaming_error_chunk(e)
                        return
                    if attempt < max_retry - 1:
                        if retry_started_at is None:
                            retry_started_at = time.perf_counter()
                        get_request_lifecycle_metrics().record_retry("pd_hybrid", "timeout")
                        wait_time = self.config.exception_config.retry_delay * (2**attempt)
                        self.logger.info("Retrying streaming request in %.2f seconds...", wait_time)
                        await asyncio.sleep(wait_time)
                        continue
                    if retry_started_at is not None:
                        get_request_lifecycle_metrics().record_retry_duration(
                            "pd_hybrid", time.perf_counter() - retry_started_at
                        )
                    raise
                except Exception as e:
                    if isinstance(e, HTTPException):
                        transport_retryable = False
                    elif isinstance(e, (UpstreamHTTPError, httpx.RequestError)):
                        transport_retryable = is_retryable_upstream_error(e)
                    else:
                        transport_retryable = True
                    retry = (
                        attempt < max_retry - 1
                        and (not self._stream_body_sent or reschedule_enabled)
                        and transport_retryable
                    )
                    self.logger.error(
                        "Error in streaming (attempt %d/%d): %s", attempt + 1, max_retry, str(e), exc_info=True
                    )
                    if not retry:
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_duration(
                                "pd_hybrid", time.perf_counter() - retry_started_at
                            )
                        mark_kv_cache_load_failed(self.req_info, str(e))
                        classify_and_record_kv_attribution(self.req_info)
                        trace_obj.set_trace_error_message(f"Streaming request failed: {e}")
                        trace_obj.set_trace_error_message(f"Streaming request failed: {e}", is_meta=True)
                        trace_obj.set_trace_prompt(req_data)
                        trace_obj.set_trace_status(e)
                        trace_obj.set_trace_exception(e, is_meta=True)
                        self.req_info.update_state(ReqState.EXCEPTION)
                        if is_cb_reportable_failure(e):
                            await self._report_cb("failure")
                        raise

                    if retry_started_at is None:
                        retry_started_at = time.perf_counter()
                    retry_reason = (
                        "upstream_error" if isinstance(e, (UpstreamHTTPError, httpx.RequestError)) else "other"
                    )
                    get_request_lifecycle_metrics().record_retry("pd_hybrid", retry_reason)
                    if is_cb_reportable_failure(e):
                        await self._report_cb("failure")
                finally:
                    if render_session is not None:
                        render_session.finish_attempt(render_attempt_succeeded or render_attempt_visible)
                wait_time = self.config.exception_config.retry_delay * (2**attempt)
                self.logger.info("Retrying streaming request in %.2f seconds...", wait_time)
                await asyncio.sleep(wait_time)

    def _tokenized_hybrid_inputs(
        self,
        *,
        allow_streaming: bool = False,
    ) -> list[TokenizedRequest]:
        resource = self._scheduled_resource
        plan = self._render_attempt_plan()
        if plan is None or self._render_client is None:
            return []
        if resource is None or str(getattr(resource.instance, "engine_type", "")).strip().lower() != "vllm":
            return []
        if self.req_info.req_data.get("stream", False) and not allow_streaming:
            return []
        requests = plan.tokenized_requests
        if (
            plan.mode is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE
            and self.req_info.effective_entry_api().strip("/") != "v1/completions"
        ):
            return []
        return requests

    def _tokenized_hybrid_requests(
        self,
        attempt: int,
        *,
        allow_streaming: bool = False,
        tokenized_inputs: list[TokenizedRequest] | None = None,
        request_data: dict[str, Any] | None = None,
    ) -> list[EngineRequest]:
        resource = self._scheduled_resource
        if resource is None:
            return []
        if tokenized_inputs is None:
            tokenized_inputs = self._tokenized_hybrid_inputs(allow_streaming=allow_streaming)
        if not tokenized_inputs:
            return []

        adapter = VllmProtocolAdapter()
        if self._render_execution_mode() is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE:
            requests = []
            for index, tokenized in enumerate(tokenized_inputs):
                body = self._copy_request_body(request_data or self.req_info.req_data)
                body["stream"] = allow_streaming
                adapter.inject_request_id(
                    body,
                    token_only_request_id(
                        self.req_info.req_id,
                        attempt_seq=attempt + 1,
                        prompt_index=index,
                    ),
                )
                VllmProtocolAdapter.inject_render_prompt_tokens(
                    body,
                    self.req_info.entry_api,
                    [tokenized],
                )
                requests.append(EngineRequest(api=self.req_info.entry_api, body=body))
            return requests

        def leg_factory(index: int) -> EngineLegSpec:
            return EngineLegSpec(
                context=LegContext(
                    engine_request_id=token_only_request_id(
                        self.req_info.req_id,
                        attempt_seq=attempt + 1,
                        prompt_index=index,
                    ),
                    pair_id=self.req_info.req_id,
                    attempt_seq=attempt + 1,
                    api=self.req_info.entry_api,
                    endpoint=EngineEndpointMetadata(
                        host=resource.endpoint.ip,
                        bootstrap_port=resource.endpoint.bootstrap_port,
                    ),
                ),
                phase=EnginePhase.DECODE,
                generation=GenerationConstraint(stream=allow_streaming),
            )

        return build_token_only_batch(adapter, tokenized_inputs, leg_factory)

    async def _generate_post(self, req_data: dict[str, Any], *, manage_request_context: bool = True) -> JSONResponse:
        """
        Handling hybrid non-streaming requests
        """
        trace_obj = self.req_info.trace_obj
        with self._trace_span("PDHybrid", False):
            await self.do_encode()
            self.is_meta = False
            self.logger.debug("Handling hybrid non-streaming request")
            max_retries = max(self.config.exception_config.transport_retry_limit, 1)

            retry_started_at: float | None = None
            for attempt in range(max_retries):
                get_request_lifecycle_metrics().record_attempt("pd_hybrid")
                if attempt > 0 and retry_started_at is None:
                    retry_started_at = time.perf_counter()
                sampling_state = self._init_hybrid_sampling_state()
                attempt_req = req_data.copy()
                try:
                    async with self._inference_lifecycle(
                        attempt, max_retries, manage_request_context=manage_request_context
                    ) as client:
                        tokenized_requests = self._tokenized_hybrid_requests(attempt, request_data=attempt_req)
                        native_decode = (
                            self._render_execution_mode() is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE
                        )
                        if tokenized_requests:
                            # Per-prompt path: inject precision-sampling fields into the
                            # bodies actually sent to the engine.
                            await self._claim_precision_sample_tokenized(
                                self._scheduled_resource, tokenized_requests, sampling_state
                            )
                        else:
                            await self._claim_precision_sample(self._scheduled_resource, attempt_req, sampling_state)
                            self._inject_render_tokens_into_native_request(attempt_req, self.req_info.api)
                        body = None
                        generate_responses: list[dict[str, Any]] = []
                        if tokenized_requests:
                            try:

                                async def send_generate(
                                    request: EngineRequest,
                                    request_client: Any = client,
                                ) -> dict[str, Any]:
                                    response = await self.forward_request(
                                        request.api,
                                        request.body,
                                        request_client,
                                        self.config.exception_config.infer_timeout,
                                    )
                                    return response.json()

                                generate_responses = await gather_generate_responses(
                                    tokenized_requests,
                                    send_generate,
                                )
                                if native_decode:
                                    body = merge_native_completion_responses(
                                        generate_responses,
                                        request_id=self.req_info.req_id,
                                        choices_per_prompt=int(self.req_info.req_data.get("n", 1)),
                                    )
                                else:
                                    if self._render_client is None:
                                        raise RuntimeError("Derender client is not configured")
                                    body = await finish_token_only_response(
                                        self._render_client,
                                        self.req_info,
                                        generate_responses,
                                    )
                            except UpstreamHTTPError as error:
                                if (
                                    native_decode
                                    or not is_token_only_unsupported(error)
                                    or not can_fallback_to_native(self._render_attempt_plan())
                                ):
                                    raise
                                self.logger.warning(
                                    "vLLM token-only Union is unsupported; fallback to native OpenAI request "
                                    "req_id=%s status_code=%s",
                                    self.req_info.req_id,
                                    error.status_code,
                                )
                                # The claimed token-only bodies were rejected by the engine;
                                # disable sampling instead of re-claiming the fallback body,
                                # otherwise the exit path would collect nonexistent logprobs.
                                sampling_state = self._init_hybrid_sampling_state()
                        if body is None:
                            response = await self.forward_request(
                                self.req_info.api,
                                attempt_req,
                                client,
                                self.config.exception_config.infer_timeout,
                            )
                            body = response.json()

                        self.req_info.update_state(ReqState.DECODE_END)
                        classify_and_record_kv_attribution(
                            self.req_info,
                            usage=body.get("usage") if isinstance(body, dict) else None,
                        )

                        if "chat" in self.req_info.effective_entry_api() and body.get("object") == "text_completion":
                            adapt_completion_nonstream_to_chat(body, req_id=self.req_info.req_id)
                        if sampling_state["enabled"] and sampling_state["logprobs_metadata"] is None:
                            # Per-prompt responses carry the logprobs; collect from them
                            # in place of the merged client-visible body.
                            for gen_response in generate_responses:
                                self._collect_logprobs_from_nonstream_body(gen_response, sampling_state)
                        else:
                            body = self._collect_logprobs_from_nonstream_body(body, sampling_state)
                        await self._maybe_submit_hybrid_sample(self._scheduled_resource, sampling_state)
                        self._strip_logprobs_for_client(body, sampling_state)
                        adapters.strip_nonstream_response_body_for_client(
                            body,
                            client_return_token_ids=self.req_info.client_expects_token_ids,
                            preserve_chat_token_id_keys=self._preserve_chat_token_id_keys(self._scheduled_resource),
                        )
                        await self._report_cb("success")
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_recovered(
                                "pd_hybrid", time.perf_counter() - retry_started_at
                            )
                        return JSONResponse(content=body)

                except asyncio.CancelledError as e:
                    reason, retryable = check_cancel_error(e)
                    retry = retryable and attempt < max_retries - 1
                    self.logger.warning(
                        "Cancelled nonstream[%d/%d]: %s because of %s, retry=%s",
                        attempt,
                        max_retries,
                        self._instance_label(),
                        reason,
                        retry,
                    )
                    if not retry:
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_duration(
                                "pd_hybrid", time.perf_counter() - retry_started_at
                            )
                        if not retryable:
                            # Client disconnect or dispatch abort: propagate cancellation;
                            # the engine aborts via upstream connection closure.
                            raise
                        trace_obj.set_trace_error_message(f"Non-streaming request cancelled: {reason}")
                        trace_obj.set_trace_error_message(f"Non-streaming request cancelled: {reason}", is_meta=True)
                        self.req_info.update_state(ReqState.EXCEPTION)
                        await self._report_cb("failure")
                        raise e
                    if retry_started_at is None:
                        retry_started_at = time.perf_counter()
                    get_request_lifecycle_metrics().record_retry("pd_hybrid", "cancelled")
                    self._uncancel_current_task()
                    await self._report_cb("failure")
                except httpx.TimeoutException as e:
                    elapsed_ms = (time.time() - self.req_info.status[ReqState.ARRIVE]) * 1000
                    trace_obj.set_trace_timeout("infer_timeout", elapsed_ms)
                    trace_obj.set_trace_error_message(f"Hybrid non-streaming timeout: {e}")
                    trace_obj.set_trace_prompt(req_data)
                    trace_obj.set_trace_exception(e)
                    trace_obj.set_trace_status(e)
                    self.req_info.update_state(ReqState.TIMEOUT)
                    self.logger.error(
                        "Hybrid non-streaming timeout (attempt %d/%d) after %.0fms: %s",
                        attempt + 1,
                        max_retries,
                        elapsed_ms,
                        str(e),
                    )
                    if attempt < max_retries - 1:
                        if retry_started_at is None:
                            retry_started_at = time.perf_counter()
                        get_request_lifecycle_metrics().record_retry("pd_hybrid", "timeout")
                        wait_time = self.config.exception_config.retry_delay * (2**attempt)
                        self.logger.info("Retrying non-streaming request in %.2f seconds...", wait_time)
                        await asyncio.sleep(wait_time)
                        continue
                    if retry_started_at is not None:
                        get_request_lifecycle_metrics().record_retry_duration(
                            "pd_hybrid", time.perf_counter() - retry_started_at
                        )
                    self.logger.error("All retries failed for non-streaming decode request (timeout).")
                    self.req_info.update_state(ReqState.TIMEOUT)
                    raise e
                except Exception as e:
                    self.logger.error(
                        "Error in post (attempt %d/%d): %s",
                        attempt + 1,
                        max_retries,
                        str(e),
                    )

                    trace_obj.set_trace_exception(e)
                    trace_obj.set_trace_exception(e, is_meta=True)
                    trace_obj.set_trace_error_message(f"Non-streaming request failed: {e}")
                    trace_obj.set_trace_error_message(f"Non-streaming request failed: {e}", is_meta=True)
                    trace_obj.set_trace_prompt(req_data)
                    if isinstance(e, HTTPException):
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_duration(
                                "pd_hybrid", time.perf_counter() - retry_started_at
                            )
                        mark_kv_cache_load_failed(self.req_info, str(e))
                        classify_and_record_kv_attribution(self.req_info)
                        self.req_info.update_state(ReqState.EXCEPTION)
                        raise
                    if isinstance(e, (UpstreamHTTPError, httpx.RequestError)) and not is_retryable_upstream_error(e):
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_duration(
                                "pd_hybrid", time.perf_counter() - retry_started_at
                            )
                        mark_kv_cache_load_failed(self.req_info, str(e))
                        classify_and_record_kv_attribution(self.req_info)
                        self.req_info.update_state(ReqState.EXCEPTION)
                        raise
                    if attempt >= max_retries - 1:
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_duration(
                                "pd_hybrid", time.perf_counter() - retry_started_at
                            )
                        mark_kv_cache_load_failed(self.req_info, str(e))
                        classify_and_record_kv_attribution(self.req_info)
                        self.logger.error("All retries failed for non-streaming decode request.")
                        self.req_info.update_state(ReqState.EXCEPTION)
                        if is_cb_reportable_failure(e):
                            await self._report_cb("failure")
                        raise e

                    if retry_started_at is None:
                        retry_started_at = time.perf_counter()
                    retry_reason = (
                        "upstream_error" if isinstance(e, (UpstreamHTTPError, httpx.RequestError)) else "other"
                    )
                    get_request_lifecycle_metrics().record_retry("pd_hybrid", retry_reason)
                    if is_cb_reportable_failure(e):
                        await self._report_cb("failure")
                wait_time = self.config.exception_config.retry_delay * (2**attempt)
                self.logger.info("Retrying non-streaming request in %.2f seconds...", wait_time)
                await asyncio.sleep(wait_time)

    async def stream_fallback_from_existing_context(
        self,
        *,
        req_data: dict[str, Any],
        attempt_id: int,
        mark_unified_ready: Callable[[], None] | None = None,
        api: str | None = None,
        is_resume: bool = False,
        retry_plan: RetryRequestPlan | None = None,
        render_session: StreamingRenderSession | None = None,
    ) -> AsyncGenerator[str, None]:
        """Run one hybrid stream attempt inside an already-managed outer request context.

        ``is_resume`` marks a post-commit continuation: the HTTP response is already
        committed and ``req_data`` is a token-replay body, so the commit-controller
        readiness callback is skipped and the rescheduler normalizes replayed chunks
        (Completions-shaped chunks adapted back for chat clients, token ids stripped).
        ``api`` overrides the forward target (e.g. chat replayed via ``v1/completions``).
        """
        trace_obj = self.req_info.trace_obj
        with self._trace_span("PDHybrid_Stream_Fallback", True):
            await self.do_encode()
            self.is_meta = False
            self._active_retry_plan = retry_plan
            self._streaming_render_session = render_session
            self.logger.warning("Running stream fallback to hybrid mode in existing request context")
            stream_adapter_state: dict[str, Any] = {}
            request_data = self._copy_request_body(req_data)
            if self.config.exception_config.reschedule_enabled:
                request_data["return_token_ids"] = True
            if is_resume:
                self.rescheduler.is_rescheduling = True
                self.rescheduler.retry_count = max(attempt_id - 1, 1)
            on_ready = mark_unified_ready if mark_unified_ready is not None else (lambda: None)
            if render_session is not None:
                render_session.begin_attempt()
            render_attempt_visible = False
            render_attempt_succeeded = False
            try:
                async with aclosing(
                    self._stream_inference_attempt(
                        request_data,
                        api or self.req_info.api,
                        max(attempt_id - 1, 0),
                        1,
                        stream_adapter_state,
                        sampling_state=self._init_hybrid_sampling_state(),
                        manage_request_context=False,
                        on_response_ready=on_ready,
                    )
                ) as attempt_stream:
                    async for chunk in attempt_stream:
                        render_attempt_visible = True
                        yield chunk
                render_attempt_succeeded = True
                await self._report_cb("success")
            except Exception as e:
                trace_obj.set_trace_error_message(f"Hybrid stream fallback failed: {e}")
                trace_obj.set_trace_error_message(f"Hybrid stream fallback failed: {e}", is_meta=True)
                if is_cb_reportable_failure(e):
                    await self._report_cb("failure")
                raise
            finally:
                if render_session is not None:
                    render_session.finish_attempt(render_attempt_succeeded or render_attempt_visible)

    @staticmethod
    def _generate_streaming_error_chunk(error: Exception) -> bytes:
        """Build an SSE ``data:`` error chunk from *error* for mid-stream failure reporting."""
        if (chunk := render_sse_error_chunk(error)) is not None:
            return chunk
        if isinstance(error, UpstreamHTTPError) and error.body:
            try:
                payload = json.loads(error.body)
                encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
                return b"data: " + encoded + b"\n\n"
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass

        if isinstance(error, UpstreamHTTPError):
            code = error.status_code
        elif isinstance(error, httpx.TimeoutException):
            code = status.HTTP_504_GATEWAY_TIMEOUT
        elif isinstance(error, httpx.RequestError):
            code = status.HTTP_502_BAD_GATEWAY
        elif isinstance(error, HTTPException):
            code = error.status_code
        else:
            code = status.HTTP_500_INTERNAL_SERVER_ERROR
        payload = {
            "error": {
                "message": sanitize_error_message(str(error)),
                "type": type(error).__name__,
                "code": code,
            }
        }
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        return b"data: " + encoded + b"\n\n"
