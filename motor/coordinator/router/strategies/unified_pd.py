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
import copy
import time
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import Any, AsyncGenerator

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response

import motor.common.utils.error as cancel_error
from motor.common.utils.error import RequestCancelledError
from motor.common.utils.env import Env
from motor.common.utils.net import format_address, is_unspecified_host
from motor.common.resources.endpoint import WorkloadAction
from motor.common.resources.dispatch import DispatchPlan
from motor.common.resources.instance import PDRole
from motor.config.coordinator import CoordinatorConfig, EpdConfig
from motor.coordinator.domain import (
    ScheduledResource,
    SchedulingFacade,
    UpdateWorkloadParams,
)
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.domain.scheduling import DecodeAllocationContention
from motor.coordinator.models.request import RequestInfo, ReqState
from motor.coordinator.scheduler.runtime.scheduling_obs_metrics import (
    classify_and_record_kv_attribution,
    is_cache_load_failure_signal,
    mark_kv_cache_load_failed,
)
from motor.coordinator.render.models import TokenizedRequest
from motor.coordinator.render.streaming_response import StreamingDerenderProcessor, StreamingRenderSession
from motor.coordinator.render.vllm_render_client import VLLMRenderClient
from motor.coordinator.router.token_only import (
    active_token_only_request,
    build_token_only_batch,
    build_response_ready_callbacks,
    build_streaming_derender_processor,
    build_streaming_render_session,
    build_trigger_token_only_decode_request,
    build_trigger_token_only_prefill_request,
    finish_token_only_response,
    gather_generate_responses,
    is_token_only_unsupported,
    merge_token_only_streams,
    require_kv_transfer,
    run_token_only_or_fallback,
)
from motor.coordinator.router.dispatch_session import (
    AttemptContext,
    AttemptState,
    AttemptStopReason,
    PDDispatchSession,
)
from motor.coordinator.router.render_execution import (
    RenderAttemptPlan,
    RenderExecutionMode,
    build_render_attempt_plan,
    can_fallback_to_native,
    merge_native_completion_responses,
    merge_native_completion_streams,
)
from motor.coordinator.router.epd.rank import dp_rank_headers
from motor.coordinator.router.strategies.base import BaseRouter, EpdRoutingError, check_cancel_error
from motor.coordinator.router.strategies.pd_hybrid import PDHybridRouter
from motor.coordinator.router.rescheduler.rescheduler import (
    Rescheduler,
    RetryRequestPlan,
)
from motor.coordinator.router.workload import WorkloadActionHandler
from motor.coordinator.metrics.request_lifecycle_metrics import (
    get_request_lifecycle_metrics,
)
from motor.coordinator.router.adapters.completion_to_chat import (
    adapt_completion_nonstream_to_chat,
    is_completion_like_body,
)
from motor.coordinator.router.adapters.pd_protocol import (
    ADAPTERS,
    CoordinationMode,
    EngineEndpointMetadata,
    EngineLegSpec,
    EnginePhase,
    EngineProtocolError,
    EngineRequest,
    GenerationConstraint,
    KVTransferDescriptor,
    LegContext,
    NATIVE_GENERATE_API,
    PDProtocolAdapter,
    PrefillMetadata,
    VllmProtocolAdapter,
)
from motor.coordinator.router.adapters.stream import (
    parse_stream_chunk_json,
    encode_stream_chunk_bytes,
    strip_nonstream_response_body_for_client,
    strip_stream_chunk_bytes_for_client,
)
from motor.coordinator.router.stream_response import (
    CommitAwareStreamingResponse,
    StreamCommitController,
)
from motor.coordinator.router.upstream_error import (
    UpstreamHTTPError,
    is_cb_reportable_failure,
    is_retryable_upstream_error,
)

_DECODE_CONTENTION_BACKOFF_S = 0.001
_SGLANG_PROTOCOL_ADAPTER = ADAPTERS["sglang"]
_TRIGGER_CAPABILITY = DispatchPlan.CONCURRENT_ENGINE_SYNC.value
_HANDOFF_CAPABILITY = DispatchPlan.PREFILL_HANDOFF_DECODE.value


class MissingMessagesPrefillKVError(UpstreamHTTPError):
    """Missing Messages handoff ticket; terminate without retry or hybrid fallback."""


@dataclass(frozen=True)
class ReleaseWorkItem:
    stage: str
    params: UpdateWorkloadParams
    attempt_seq: int
    role: PDRole
    action: WorkloadAction
    attempt: AttemptContext | None = None


@dataclass(frozen=True)
class ReleaseTaskContext:
    stage: str
    req_id: str
    attempt_seq: int
    instance_id: int
    endpoint_id: int
    role: PDRole
    action: WorkloadAction


ReleaseKey = tuple[str, int, PDRole, WorkloadAction]


@dataclass
class _ReleaseTaskRecord:
    """Bookkeeping for a single in-flight background release task.

    Consolidates what used to be four parallel dicts keyed by the task: the dedup
    key, the logging context, and the work item (populated once the release payload
    has been computed inside the task).
    """

    key: ReleaseKey
    context: ReleaseTaskContext
    item: ReleaseWorkItem | None = None


class UnifiedPDRouter(BaseRouter):
    """Native-engine P/D router.

    Coordinator owns lifecycle orchestration and uses stateless protocol adapters
    for native-engine request mapping.
    """

    _supports_epd_metadata = True

    # Background workload-release RPC retry policy.
    _RELEASE_RPC_ATTEMPTS = 3
    _RELEASE_RPC_BACKOFF_BASE_S = 0.05

    def __init__(
        self,
        req_info: RequestInfo,
        config: CoordinatorConfig,
        scheduler: SchedulingFacade,
        request_manager: RequestManager,
        workload_action_handler: WorkloadActionHandler | None = None,
        sampling_manager=None,
    ):
        super().__init__(
            req_info,
            config,
            scheduler,
            request_manager,
            workload_action_handler,
            sampling_manager=sampling_manager,
        )
        self.rescheduler = Rescheduler(
            config.exception_config.reschedule_enabled,
            req_info,
            self.logger,
        )
        self._stream_commit_controller: StreamCommitController | None = None
        self._stream_body_sent = False
        self._active_retry_plan: RetryRequestPlan | None = None
        self._hybrid_stream_fallback_attempted = False  # A request is only allowed to fallback once.
        self._pd_uses_trigger: bool | None = None
        self._render_client: VLLMRenderClient | None = None
        self._streaming_render_session: StreamingRenderSession | None = None
        self._messages_prefill_usage: dict[str, int] = {}
        # Task -> its bookkeeping record (dedup key, logging context, computed work item).
        self._release_records: dict[asyncio.Task[bool], _ReleaseTaskRecord] = {}
        # Dedup reverse index: release key -> the single in-flight task for that key.
        self._release_inflight: dict[ReleaseKey, asyncio.Task[bool]] = {}

    def set_render_client(self, render_client: VLLMRenderClient | None) -> None:
        """Attach the request worker's shared Render/Derender client."""
        self._render_client = render_client

    async def _do_encode_epd(self, epd_config: EpdConfig, *, prefill: ScheduledResource | None = None) -> None:
        if await self._pd_cluster_uses_trigger():
            raise HTTPException(
                status_code=503,
                detail="EPD metadata routing requires non-layerwise Handoff P/D instances",
            )
        await super()._do_encode_epd(epd_config, prefill=prefill)

    async def _encode_for_attempt(self, attempt: AttemptContext) -> None:
        prefill = attempt.prefill_resource
        if self._active_epd_config() is None or prefill is None or self._active_retry_plan is not None:
            return
        self._epd_prefill_body = None
        self._epd_dp_rank = None
        try:
            await self.do_encode(prefill=prefill)
        finally:
            self.is_meta = False

    def _render_execution_mode(self, attempt: AttemptContext) -> RenderExecutionMode:
        plan = self._render_attempt_plan(attempt)
        return plan.mode if plan is not None else RenderExecutionMode.NATIVE_FULL

    def _render_attempt_plan(self, attempt: AttemptContext) -> RenderAttemptPlan | None:
        if self._epd_prefill_body is not None:
            # EC metadata is carried by the native request, not token-only Render requests.
            return None
        if not attempt.render_plan_resolved:
            adapter = self._require_adapter_for_attempt(attempt)
            attempt.render_plan = build_render_attempt_plan(
                self.req_info,
                self.config,
                adapter.engine_type,
                attempt_seq=attempt.attempt_seq,
                retry_plan=self._active_retry_plan,
            )
            attempt.render_plan_resolved = True
        return attempt.render_plan

    def _uses_token_only_derender(self, attempt: AttemptContext) -> bool:
        return self._render_execution_mode(attempt) is RenderExecutionMode.TOKEN_ONLY_DERENDER

    def _inject_render_tokens_into_native_request(
        self,
        attempt: AttemptContext,
        body: dict[str, Any],
        *,
        api: str | None = None,
        tokenized_requests: list[TokenizedRequest] | None = None,
    ) -> bool:
        adapter = self._require_adapter_for_attempt(attempt)
        if self._render_execution_mode(attempt) is not RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE:
            return False
        request_api = api if api is not None else self.req_info.effective_entry_api()
        requests = tokenized_requests
        if requests is None:
            plan = self._render_attempt_plan(attempt)
            requests = plan.tokenized_requests if plan is not None else []
        if VllmProtocolAdapter.inject_render_prompt_tokens(
            body,
            request_api,
            requests,
        ):
            return True
        raise EngineProtocolError(
            engine_type=adapter.engine_type,
            phase="render-native",
            message=(
                "failed to inject Render prompt tokens into native request "
                f"for api={request_api!r} prompt_count={len(requests)}"
            ),
        )

    def _get_streaming_render_session(self) -> StreamingRenderSession | None:
        if self._streaming_render_session is None:
            self._streaming_render_session = build_streaming_render_session(self.req_info, self._render_client)
        return self._streaming_render_session

    def _capture_prompt_tokens_details(self, body: dict[str, Any]) -> None:
        candidates = [body]
        payload = body.get("payload")
        if isinstance(payload, dict):
            candidates.append(payload)

        for candidate in candidates:
            usage = candidate.get("usage")
            if self.req_info.effective_entry_api().strip("/") == "v1/messages" and isinstance(usage, dict):
                self._capture_messages_prefill_usage(usage)
            if not isinstance(usage, dict) or "prompt_tokens_details" not in usage:
                continue
            details = usage["prompt_tokens_details"]
            if details is None:
                details = {"cached_tokens": 0}
            self.req_info.update_prompt_tokens_details(details)
            return

    def _capture_messages_prefill_usage(self, usage: dict[str, Any]) -> None:
        """Normalize native Messages or Generate cache counts; absent counts stay unknown."""
        counts = {}
        details = usage.get("prompt_tokens_details")
        for native_key, generate_key in (
            ("cache_read_input_tokens", "cached_tokens"),
            ("cache_creation_input_tokens", "created_cache_tokens"),
        ):
            value = (
                usage.get(native_key)
                if native_key in usage
                else (details.get(generate_key) if isinstance(details, dict) else None)
            )
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                counts[native_key] = value
        total = usage.get("prompt_tokens")
        native_input = usage.get("input_tokens")
        if isinstance(native_input, int) and not isinstance(native_input, bool) and native_input >= 0:
            total = native_input + sum(counts.values())
        if counts and isinstance(total, int) and not isinstance(total, bool) and total >= 0:
            counts["prompt_tokens"] = total
        self._messages_prefill_usage = counts

    def _record_prefill_complete(self, body: dict[str, Any]) -> None:
        self._capture_prompt_tokens_details(body)
        usage = body.get("usage") if isinstance(body, dict) else None
        if not isinstance(usage, dict) and isinstance(body, dict) and isinstance(body.get("payload"), dict):
            usage = body["payload"].get("usage")
        details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if isinstance(cached, int) and not isinstance(cached, bool):
            classify_and_record_kv_attribution(self.req_info, usage=usage)
        self.req_info.update_state(ReqState.PREFILL_END)

    def _record_bootstrap_prefill_response(
        self,
        attempt: AttemptContext,
        response: httpx.Response,
    ) -> None:
        if not self._is_native_sglang_attempt(attempt):
            self._record_prefill_complete(response.json())
            return

        try:
            body = response.json()
        except ValueError:
            # SGLang's native gateway forwards the client's stream flag to both
            # legs. A streaming P response is internal: consume its SSE frames,
            # retain usage metadata when present, and never forward P chunks.
            for line in response.content.splitlines():
                frame_body = parse_stream_chunk_json(line, self.logger)
                if frame_body is not None:
                    self._capture_prompt_tokens_details(frame_body)
            self.req_info.update_state(ReqState.PREFILL_END)
            return

        self._record_prefill_complete(body)

    def _merge_prompt_tokens_details(self, body: dict[str, Any]) -> bool:
        if self.req_info.effective_entry_api().strip("/") == "v1/messages":
            return self._merge_messages_prefill_usage(body)
        details = self.req_info.prompt_tokens_details
        usage = body.get("usage")
        if not details or not isinstance(usage, dict) or not usage:
            return False
        if usage.get("prompt_tokens_details") == details:
            return False
        usage["prompt_tokens_details"] = details
        return True

    def _merge_messages_prefill_usage(self, body: dict[str, Any]) -> bool:
        message = body.get("message") if body.get("type") == "message_start" else body
        usage = message.get("usage") if isinstance(message, dict) else None
        if not self._messages_prefill_usage or not isinstance(usage, dict) or not usage:
            return False
        merged = dict(usage)
        total = self._messages_prefill_usage.get("prompt_tokens")
        native_input = usage.get("input_tokens")
        if total is None and isinstance(native_input, int) and not isinstance(native_input, bool):
            total = usage["input_tokens"] + sum(
                usage.get(key, 0) or 0 for key in ("cache_read_input_tokens", "cache_creation_input_tokens")
            )
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            if key in self._messages_prefill_usage:
                merged[key] = self._messages_prefill_usage[key]
        if total is not None:
            merged["input_tokens"] = max(
                0,
                total - (merged.get("cache_read_input_tokens") or 0) - (merged.get("cache_creation_input_tokens") or 0),
            )
        if merged == usage:
            return False
        usage.update(merged)
        return True

    def _merge_prompt_tokens_details_into_stream_chunk(self, chunk: bytes) -> bytes:
        if not self.req_info.prompt_tokens_details and not self._messages_prefill_usage:
            return chunk
        # Only usage-bearing chunks (typically just the final include_usage chunk) can carry
        # prompt_tokens_details; skip the JSON parse for the vast majority that have no usage.
        if b"usage" not in chunk:
            return chunk
        chunk_json = parse_stream_chunk_json(chunk, self.logger)
        if chunk_json is None or not self._merge_prompt_tokens_details(chunk_json):
            return chunk
        return encode_stream_chunk_bytes(chunk, chunk_json)

    @staticmethod
    def _is_native_sglang_attempt(attempt: AttemptContext | None) -> bool:
        return UnifiedPDRouter._adapter_for_attempt(attempt) is _SGLANG_PROTOCOL_ADAPTER

    @staticmethod
    def _adapter_for_attempt(attempt: AttemptContext | None) -> PDProtocolAdapter | None:
        if attempt is None:
            return None
        resource = attempt.prefill_resource or attempt.decode_resource
        if resource is None:
            return None
        engine_type = getattr(resource.instance, "engine_type", None)
        if not isinstance(engine_type, str):
            return None
        return ADAPTERS.get(engine_type.strip().lower())

    @staticmethod
    def _require_adapter_for_attempt(attempt: AttemptContext) -> PDProtocolAdapter:
        adapter = UnifiedPDRouter._adapter_for_attempt(attempt)
        if adapter is not None:
            return adapter
        resource = attempt.prefill_resource or attempt.decode_resource
        engine_type = getattr(resource.instance, "engine_type", None) if resource is not None else None
        raise RuntimeError(f"Unsupported native engine type for P/D coordination: {engine_type!r}")

    @staticmethod
    def _strip_native_internal_fields_from_body(body: dict[str, Any], attempt: AttemptContext) -> None:
        adapter = UnifiedPDRouter._adapter_for_attempt(attempt)
        if adapter is None:
            return
        for field in adapter.internal_response_fields:
            body.pop(field, None)

    def _strip_native_internal_fields_from_stream_chunk(
        self,
        chunk: bytes,
        attempt: AttemptContext,
    ) -> bytes:
        adapter = self._adapter_for_attempt(attempt)
        if adapter is None:
            return chunk
        fields = adapter.internal_response_fields
        if not any(f'"{field}"'.encode() in chunk for field in fields):
            return chunk
        chunk_json = parse_stream_chunk_json(chunk, self.logger)
        if chunk_json is None:
            self.logger.warning("Dropping invalid native stream chunk containing internal protocol fields")
            return b""
        mutated = False
        for field in fields:
            if field in chunk_json:
                chunk_json.pop(field)
                mutated = True
        return encode_stream_chunk_bytes(chunk, chunk_json) if mutated else chunk

    async def handle_request(self) -> Response:
        epd_enabled = self._active_epd_config() is not None
        if not epd_enabled:
            await self.do_encode()
        uses_trigger = await self._pd_cluster_uses_trigger()
        if uses_trigger:
            if epd_enabled:
                await self.do_encode()
            self._ensure_trigger_metaserver()
        self.is_meta = False
        if self.req_info.req_data.get("stream", False):
            commit_parts = {"decode"} if uses_trigger else {"prefill", "decode"}
            self._stream_commit_controller = StreamCommitController.requiring(commit_parts)
            return CommitAwareStreamingResponse(
                self._generate_stream_response(),
                self._stream_commit_controller,
                on_first_body_sent=self._mark_stream_body_sent,
                timeout=self._stream_overall_timeout(),
            )
        return await self._generate_response()

    def _mark_stream_body_sent(self) -> None:
        self._stream_body_sent = True

    def _stream_retry_allowed(self) -> bool:
        if not self._stream_body_sent:
            return True
        return self.rescheduler.can_resume_after_visible_output(self.req_info.req_data)

    def _build_hybrid_fallback_router(self) -> PDHybridRouter:
        hybrid = PDHybridRouter(
            self.req_info,
            self.config,
            scheduler=self._scheduler,
            request_manager=self._request_manager,
            workload_action_handler=self._workload_action_handler,
            sampling_manager=self._sampling_manager,
        )
        hybrid.set_render_client(self._render_client)
        return hybrid

    async def _hybrid_fallback_feasible(self) -> bool:
        """True when decode pool is exhausted (no unblocked D) but a hybrid candidate exists.

        Shared by the non-stream / stream-restart / stream-resume fallback gates so the
        ``get_unblocked_instances`` availability probe stays in one place.
        """
        if not self.config.scheduler_config.enable_pd_separation_fallback_to_hybrid:
            return False
        get_unblocked = getattr(self._scheduler, "get_unblocked_instances", None)
        if get_unblocked is None:
            return False
        if await get_unblocked(PDRole.ROLE_D):
            return False
        unblocked_u = await get_unblocked(PDRole.ROLE_U)
        unblocked_p = await get_unblocked(PDRole.ROLE_P)
        return bool(unblocked_u or unblocked_p)

    async def _should_use_hybrid_fallback_nonstream(self) -> bool:
        if self.req_info.req_data.get("stream", False):
            return False
        return await self._hybrid_fallback_feasible()

    async def _should_use_hybrid_fallback_stream_restart(self) -> bool:
        if not self.req_info.req_data.get("stream", False):
            return False
        if self._hybrid_stream_fallback_attempted:
            return False
        if self._stream_body_sent:
            return False
        if self._stream_commit_controller is None or self._stream_commit_controller.commit_sealed:
            return False
        return await self._hybrid_fallback_feasible()

    async def _should_use_hybrid_fallback_stream_resume(self) -> bool:
        """Post-commit continuation gate: visible output already sent, decode pool gone.

        Requires a replayable token cache (prompt + generated ids) so a single hybrid
        instance can continue generation on the same SSE stream without repeating output.
        """
        if not self.req_info.req_data.get("stream", False):
            return False
        if self._hybrid_stream_fallback_attempted:
            return False
        if not self._stream_body_sent:
            return False
        if not self.rescheduler.can_resume_after_visible_output(self.req_info.req_data):
            return False
        return await self._hybrid_fallback_feasible()

    async def _run_hybrid_fallback_nonstream(self) -> JSONResponse:
        self.logger.warning("UnifiedPD fallback to PDHybrid for non-stream request: decode unavailable")
        self.req_info.trace_obj.set_trace_error_message(
            "UnifiedPD fallback to PDHybrid(non-stream): decode unavailable"
        )
        hybrid = self._build_hybrid_fallback_router()
        response = await hybrid.handle_request(manage_request_context=False)
        if not isinstance(response, JSONResponse):
            raise RuntimeError("Hybrid fallback expected non-stream JSON response")
        return response

    async def _run_hybrid_fallback_stream_restart(
        self,
        attempt: AttemptContext | None,
        attempt_index: int,
    ) -> AsyncGenerator[str, None]:
        if self._stream_commit_controller is None:
            raise RuntimeError("Stream fallback requires stream commit controller")
        fallback_attempt_id = (attempt.attempt_seq + 1) if attempt is not None else (attempt_index + 1)
        self._hybrid_stream_fallback_attempted = True
        self._stream_commit_controller.begin_attempt(fallback_attempt_id)
        self.logger.warning(
            "UnifiedPD stream fallback to PDHybrid before commit, fallback_attempt=%d",
            fallback_attempt_id,
        )
        self.req_info.trace_obj.set_trace_error_message(
            "UnifiedPD fallback to PDHybrid(stream restart): decode unavailable"
        )

        def _mark_unified_ready() -> None:
            self._stream_commit_controller.mark_ready("prefill", fallback_attempt_id)
            self._stream_commit_controller.mark_ready("decode", fallback_attempt_id)

        hybrid = self._build_hybrid_fallback_router()
        async with aclosing(
            hybrid.stream_fallback_from_existing_context(
                req_data=self.req_info.req_data.copy(),
                attempt_id=fallback_attempt_id,
                mark_unified_ready=_mark_unified_ready,
                render_session=self._get_streaming_render_session(),
            )
        ) as fallback_stream:
            async for chunk in fallback_stream:
                yield chunk

    async def _run_hybrid_fallback_stream_resume(
        self,
        attempt: AttemptContext | None,
        attempt_index: int,
    ) -> AsyncGenerator[str, None]:
        """Continue a committed stream on one hybrid instance via token replay.

        The HTTP response is already committed (tokens were sent), so the commit
        controller is left untouched; the replay body carries prompt + generated
        token ids so the hybrid leg resumes generation instead of repeating it.
        """
        fallback_attempt_id = (attempt.attempt_seq + 1) if attempt is not None else (attempt_index + 1)
        self._hybrid_stream_fallback_attempted = True
        self.rescheduler.retry_count = max(attempt_index, 1)
        retry_plan = self.rescheduler.build_retry_plan(self.req_info.req_data)
        if retry_plan is None:
            raise RuntimeError("Hybrid stream resume requires cached token ids for replay")
        replay_req, replay_api = self.rescheduler.apply_retry_plan(
            self.req_info.req_data.copy(),
            retry_plan,
        )
        self.logger.warning(
            "UnifiedPD stream fallback to PDHybrid after commit (token replay), "
            "fallback_attempt=%d replay_len=%d api=%s",
            fallback_attempt_id,
            len(retry_plan.prompt_token_ids),
            replay_api,
        )
        self.req_info.trace_obj.set_trace_error_message(
            "UnifiedPD fallback to PDHybrid(stream resume): decode unavailable"
        )
        hybrid = self._build_hybrid_fallback_router()
        async with aclosing(
            hybrid.stream_fallback_from_existing_context(
                req_data=replay_req,
                attempt_id=fallback_attempt_id,
                api=replay_api,
                is_resume=True,
                retry_plan=retry_plan,
                render_session=self._get_streaming_render_session(),
            )
        ) as fallback_stream:
            async for chunk in fallback_stream:
                yield chunk

    async def _generate_stream_response(self) -> AsyncGenerator[str, None]:
        trace_obj = self.req_info.trace_obj
        with self._trace_span("UnifiedPD_Stream", True):
            max_retry = max(self.config.exception_config.transport_retry_limit, 1)
            session = PDDispatchSession(self.req_info.req_id)

            async with self._manage_request_context():
                retry_started_at: float | None = None
                for attempt_index in range(max_retry):
                    get_request_lifecycle_metrics().record_attempt("unified_pd")
                    attempt: AttemptContext | None = None
                    cleanup_reason = AttemptStopReason.OTHER
                    render_session = self._get_streaming_render_session()
                    if render_session is not None:
                        render_session.begin_attempt()
                    render_attempt_visible = False
                    try:
                        self._active_retry_plan = None
                        if attempt_index > 0:
                            if retry_started_at is None:
                                retry_started_at = time.perf_counter()
                            self.rescheduler.is_rescheduling = True
                            self.rescheduler.retry_count = attempt_index
                            self._active_retry_plan = self.rescheduler.build_retry_plan(self.req_info.req_data)

                        attempt = await self._create_attempt(session)
                        if not self._stream_commit_controller.commit_sealed:
                            self._stream_commit_controller.begin_attempt(attempt.attempt_seq)
                        attempt.register_canceller()
                        coordination_mode = self._select_coordination_mode(attempt)
                        await self._encode_for_attempt(attempt)
                        if attempt_index > 0:
                            self.logger.warning(
                                "Rescheduling %d/%d: P=[%s], D=[%s]",
                                attempt_index,
                                max_retry,
                                self._resource_label(attempt.prefill_resource),
                                self._resource_label(attempt.decode_resource),
                            )
                        attempt.transition(AttemptState.DISPATCHING)
                        stream_usage: dict[str, Any] | None = None
                        async with aclosing(self._run_stream_attempt(attempt, coordination_mode)) as attempt_stream:
                            async for chunk in attempt_stream:
                                if isinstance(chunk, (bytes, bytearray)) and b"usage" in chunk:
                                    chunk_json = parse_stream_chunk_json(chunk, self.logger)
                                    if isinstance(chunk_json, dict) and isinstance(chunk_json.get("usage"), dict):
                                        stream_usage = chunk_json["usage"]
                                render_attempt_visible = True
                                attempt.transition(AttemptState.FIRST_VISIBLE)
                                yield chunk
                        await self._release_attempt(attempt, wait=False)
                        try:
                            await self._drain_release_tasks()
                        except asyncio.CancelledError:
                            self.logger.warning(
                                "Unified PD stream cancelled while draining release tasks req_id=%s attempt=%s",
                                self.req_info.req_id,
                                attempt.attempt_seq,
                            )
                        attempt.transition(AttemptState.DONE)
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_recovered(
                                "unified_pd", time.perf_counter() - retry_started_at
                            )
                        classify_and_record_kv_attribution(self.req_info, usage=stream_usage)
                        if render_session is not None:
                            render_session.finish_attempt(True)
                        self.logger.info(trace_obj.set_end_and_ttft_tpot())
                        return
                    except GeneratorExit:
                        cleanup_reason = AttemptStopReason.CLIENT_DISCONNECT
                        tracker = getattr(self.req_info, "_lifecycle_tracker", None)
                        if tracker is not None:
                            tracker.set_terminal_hint("client_disconnect")
                        if render_session is not None:
                            render_session.finish_attempt(render_attempt_visible)
                        raise
                    except (asyncio.CancelledError, Exception) as e:
                        if render_session is not None:
                            render_session.finish_attempt(render_attempt_visible)
                        error, retry = await self._process_response_error(
                            attempt,
                            attempt_index,
                            e,
                            allow_retry=self._stream_retry_allowed(),
                        )
                        if isinstance(error, EpdRoutingError):
                            raise error
                        if await self._should_use_hybrid_fallback_stream_restart():
                            fb_start = retry_started_at or time.perf_counter()
                            get_request_lifecycle_metrics().record_retry("unified_pd", "hybrid_fallback")
                            async with aclosing(
                                self._run_hybrid_fallback_stream_restart(attempt, attempt_index)
                            ) as fallback_stream:
                                async for chunk in fallback_stream:
                                    yield chunk
                            get_request_lifecycle_metrics().record_retry_recovered(
                                "unified_pd", time.perf_counter() - fb_start
                            )
                            return
                        if await self._should_use_hybrid_fallback_stream_resume():
                            fb_start = retry_started_at or time.perf_counter()
                            get_request_lifecycle_metrics().record_retry("unified_pd", "hybrid_fallback")
                            async with aclosing(
                                self._run_hybrid_fallback_stream_resume(attempt, attempt_index)
                            ) as fallback_stream:
                                async for chunk in fallback_stream:
                                    yield chunk
                            get_request_lifecycle_metrics().record_retry_recovered(
                                "unified_pd", time.perf_counter() - fb_start
                            )
                            self.logger.info(trace_obj.set_end_and_ttft_tpot())
                            return
                        if not retry:
                            if retry_started_at is not None:
                                get_request_lifecycle_metrics().record_retry_duration(
                                    "unified_pd", time.perf_counter() - retry_started_at
                                )
                            raise error
                        if retry_started_at is None:
                            retry_started_at = time.perf_counter()
                        retry_reason = (
                            "cancelled"
                            if isinstance(e, asyncio.CancelledError)
                            else "timeout"
                            if isinstance(e, (TimeoutError, httpx.TimeoutException))
                            else "upstream_error"
                            if isinstance(e, (UpstreamHTTPError, httpx.RequestError))
                            else "other"
                        )
                        get_request_lifecycle_metrics().record_retry("unified_pd", retry_reason)
                    finally:
                        if attempt is not None:
                            attempt.unregister_canceller()
                            if attempt.state not in (
                                AttemptState.DONE,
                                AttemptState.STOPPED,
                            ):
                                await self._stop_attempt(attempt, cleanup_reason)

    async def _generate_response(self) -> JSONResponse:
        trace_obj = self.req_info.trace_obj
        with self._trace_span("UnifiedPD", False):
            max_retry = max(self.config.exception_config.transport_retry_limit, 1)
            session = PDDispatchSession(self.req_info.req_id)

            async with self._manage_request_context():
                retry_started_at: float | None = None
                for attempt_index in range(max_retry):
                    get_request_lifecycle_metrics().record_attempt("unified_pd")
                    attempt: AttemptContext | None = None
                    try:
                        attempt = await self._create_attempt(session)
                        attempt.register_canceller()
                        coordination_mode = self._select_coordination_mode(attempt)
                        await self._encode_for_attempt(attempt)
                        if attempt_index > 0:
                            if retry_started_at is None:
                                retry_started_at = time.perf_counter()
                            self.rescheduler.retry_count = attempt_index
                            self.logger.warning(
                                "Rescheduling %d/%d: P=[%s], D=[%s]",
                                attempt_index,
                                max_retry,
                                self._resource_label(attempt.prefill_resource),
                                self._resource_label(attempt.decode_resource),
                            )
                        attempt.transition(AttemptState.DISPATCHING)
                        body = await self._run_nonstream_attempt(attempt, coordination_mode)
                        attempt.unregister_canceller()
                        attempt.transition(AttemptState.DONE)
                        if retry_started_at is not None:
                            get_request_lifecycle_metrics().record_retry_recovered(
                                "unified_pd", time.perf_counter() - retry_started_at
                            )
                        self._merge_prompt_tokens_details(body)
                        classify_and_record_kv_attribution(
                            self.req_info,
                            usage=body.get("usage") if isinstance(body, dict) else None,
                        )
                        if "chat" in self.req_info.effective_entry_api() and is_completion_like_body(body):
                            adapt_completion_nonstream_to_chat(body, req_id=self.req_info.req_id)
                        self._strip_native_internal_fields_from_body(body, attempt)
                        strip_nonstream_response_body_for_client(
                            body,
                            client_return_token_ids=self.req_info.client_expects_token_ids,
                            preserve_chat_token_id_keys=self._preserve_chat_token_id_keys(attempt.decode_resource),
                        )
                        return JSONResponse(content=body)
                    except (asyncio.CancelledError, Exception) as e:
                        error, retry = await self._process_response_error(attempt, attempt_index, e)
                        if isinstance(error, EpdRoutingError):
                            raise error
                        if await self._should_use_hybrid_fallback_nonstream():
                            fb_start = retry_started_at or time.perf_counter()
                            get_request_lifecycle_metrics().record_retry("unified_pd", "hybrid_fallback")
                            resp = await self._run_hybrid_fallback_nonstream()
                            get_request_lifecycle_metrics().record_retry_recovered(
                                "unified_pd", time.perf_counter() - fb_start
                            )
                            return resp
                        if not retry:
                            if retry_started_at is not None:
                                get_request_lifecycle_metrics().record_retry_duration(
                                    "unified_pd", time.perf_counter() - retry_started_at
                                )
                            raise error
                        if retry_started_at is None:
                            retry_started_at = time.perf_counter()
                        retry_reason = (
                            "cancelled"
                            if isinstance(e, asyncio.CancelledError)
                            else "timeout"
                            if isinstance(e, (TimeoutError, httpx.TimeoutException))
                            else "upstream_error"
                            if isinstance(e, (UpstreamHTTPError, httpx.RequestError))
                            else "other"
                        )
                        get_request_lifecycle_metrics().record_retry("unified_pd", retry_reason)

        error_message = "Unified PD request ended without response"
        trace_obj.set_trace_prompt(self.req_info.req_data)
        trace_obj.set_trace_error_message(error_message)
        raise RuntimeError(error_message)

    async def _process_response_error(
        self,
        attempt: AttemptContext | None,
        attempt_index: int,
        error: Exception | asyncio.CancelledError,
        *,
        allow_retry: bool = True,
    ) -> (Exception, bool):
        trace_obj = self.req_info.trace_obj
        trace_obj.set_trace_prompt(self.req_info.req_data)
        trace_obj.set_trace_exception(error)
        max_retry = max(self.config.exception_config.transport_retry_limit, 1)

        if isinstance(error, asyncio.CancelledError):
            reason_str, retry = check_cancel_error(error)
            reason = self._cancel_stop_reason(reason_str)
            retry = retry and allow_retry and (attempt_index < max_retry - 1)
            error = RequestCancelledError(reason_str)
            label = f"Unified PD cancelled {attempt_index}/{max_retry}"
        else:
            reason = AttemptStopReason.PEER_FAILED
            reason_str = str(error)
            mark_kv_cache_load_failed(self.req_info, reason_str)
            retry = allow_retry and attempt_index < max_retry - 1
            if isinstance(error, (HTTPException, MissingMessagesPrefillKVError)):
                retry = False
            elif isinstance(error, (UpstreamHTTPError, httpx.RequestError)):
                retry = retry and is_retryable_upstream_error(error)
            label = f"Unified PD exception {attempt_index}/{max_retry}"
        if not retry:
            classify_and_record_kv_attribution(self.req_info)

        if attempt:
            error_msg = str(
                f"{label}: P=[{self._resource_label(attempt.prefill_resource)}] "
                f"D=[{self._resource_label(attempt.decode_resource)}] because of "
                f"{reason_str}, {retry=}"
            )
            trace_obj.set_trace_error_message(error_msg)
            self.logger.warning("%s", error_msg)
            await self._stop_attempt(attempt, reason)
        else:
            error_msg = str(f"{label}, because of {reason_str}, {retry=}")
            trace_obj.set_trace_error_message(error_msg)
            self.logger.warning("%s", error_msg)

        if isinstance(error, MissingMessagesPrefillKVError):
            # Cleanup must finish before bypassing the caller's hybrid fallback.
            self.req_info.update_state(ReqState.EXCEPTION)
            raise error

        if retry:
            await asyncio.sleep(self.config.exception_config.retry_delay * (2**attempt_index))
        else:
            self.req_info.update_state(ReqState.EXCEPTION)
        return error, retry

    @staticmethod
    def _cancel_stop_reason(reason: str) -> AttemptStopReason:
        if reason.startswith(cancel_error.NODE_FAULT):
            return AttemptStopReason.PEER_FAILED
        if reason == cancel_error.CLIENT_DISCONNECT:
            return AttemptStopReason.CLIENT_DISCONNECT
        if reason == cancel_error.INFER_TIMEOUT:
            return AttemptStopReason.TIMEOUT
        return AttemptStopReason.OTHER

    @staticmethod
    def _resource_label(resource: ScheduledResource | None) -> str:
        if resource is None:
            return "pending"
        return f"{resource.endpoint.ip} {resource.instance.job_name}"

    async def _create_attempt(self, session: PDDispatchSession) -> AttemptContext:
        self._messages_prefill_usage = {}
        attempt_seq = session._attempt_seq + 1
        if await self._pd_cluster_uses_trigger():
            self._ensure_trigger_metaserver()
            d_resource = await self._prepare_attempt_resource(PDRole.ROLE_D, attempt_seq)
            return session.new_attempt(None, d_resource, self.config)

        p_resource = await self._prepare_attempt_resource(PDRole.ROLE_P, attempt_seq)

        # Handoff connectors (CPCD-style) do not need a concrete decode endpoint while prefill runs.
        # Allocate D after prefill completes so long prompts do not reserve stale decode workload for
        # the entire prefill window. Concurrent connectors still allocate both legs up front.
        if self._should_defer_decode_allocation(p_resource):
            return session.new_attempt(p_resource, None, self.config)

        try:
            d_resource = await self._prepare_attempt_resource(
                PDRole.ROLE_D,
                attempt_seq,
                required_engine_type=str(p_resource.instance.engine_type),
            )
        except BaseException as e:
            error_message = (
                f"Unified PD D allocation failed after P allocated "
                f"req_id={self.req_info.req_id} attempt={attempt_seq}: {e!r}"
            )
            self.req_info.trace_obj.set_trace_error_message(error_message)
            self.logger.warning(error_message)
            self._submit_release_attempt_resource_background(p_resource, attempt_seq, WorkloadAction.RELEASE_TOKENS)
            try:
                await self._drain_release_tasks()
            except asyncio.CancelledError:
                self.logger.warning(
                    "Unified PD cancelled while draining P release after D allocation failure req_id=%s attempt=%s",
                    self.req_info.req_id,
                    attempt_seq,
                )
            raise
        return session.new_attempt(p_resource, d_resource, self.config)

    @staticmethod
    def _should_defer_decode_allocation(
        prefill_resource: ScheduledResource | None,
    ) -> bool:
        if prefill_resource is None:
            return False
        engine_type = getattr(prefill_resource.instance, "engine_type", None)
        if not isinstance(engine_type, str):
            return False
        adapter = ADAPTERS.get(engine_type.strip().lower())
        return adapter is not None and adapter.coordination_mode == CoordinationMode.HANDOFF

    async def _pd_cluster_uses_trigger(self) -> bool:
        if self._pd_uses_trigger is not None:
            return self._pd_uses_trigger
        self._pd_uses_trigger = await self._detect_vllm_trigger_cluster()
        return self._pd_uses_trigger

    async def _detect_vllm_trigger_cluster(self) -> bool:
        p_plans = await self._vllm_dispatch_plans(PDRole.ROLE_P)
        d_plans = await self._vllm_dispatch_plans(PDRole.ROLE_D)
        combined = p_plans | d_plans
        if not combined:
            return False
        if _TRIGGER_CAPABILITY in combined and _HANDOFF_CAPABILITY in combined:
            raise HTTPException(
                status_code=503,
                detail="Mixed vLLM handoff and layerwise/trigger P/D instances are not supported",
            )
        return combined == {_TRIGGER_CAPABILITY}

    async def _vllm_dispatch_plans(self, role: PDRole) -> set[str]:
        get_instances = getattr(self._scheduler, "get_local_instances", None)
        if get_instances is None:
            get_instances = getattr(self._scheduler, "get_available_instances", None)
        if get_instances is None:
            return set()
        get_unblocked = getattr(self._scheduler, "get_unblocked_instances", None)
        unblocked_ids = set(await get_unblocked(role)) if get_unblocked is not None else None
        instances = await get_instances(role)
        plans: set[str] = set()
        for inst in instances.values():
            if unblocked_ids is not None and inst.id not in unblocked_ids:
                continue
            if str(getattr(inst, "engine_type", "") or "").strip().lower() != "vllm":
                continue
            caps = list(getattr(inst, "dispatch_capabilities", None) or [])
            if _TRIGGER_CAPABILITY in caps:
                plans.add(_TRIGGER_CAPABILITY)
            else:
                plans.add(_HANDOFF_CAPABILITY)
        return plans

    def _ensure_trigger_metaserver(self) -> None:
        port = getattr(self.config, "worker_metaserver_port", None)
        if not isinstance(port, int) or isinstance(port, bool) or port <= 0:
            raise HTTPException(
                status_code=503,
                detail=("layerwise/trigger PD requires inference_workers_config.worker_metaserver_base_port > 0"),
            )

    def _trigger_metaserver_url(self, attempt: AttemptContext) -> str:
        host = Env.pod_ip or self.config.api_config.coordinator_api_host
        if is_unspecified_host(host):
            self.logger.error(
                "Trigger metaserver callback host is unreachable: advertised_host=%s. "
                "Wildcard listen addresses (0.0.0.0/::) cannot be used as Decode callback targets; "
                "set POD_IP or a concrete coordinator_api_host",
                host,
            )
            raise HTTPException(
                status_code=503,
                detail="Trigger metaserver requires POD_IP or a concrete coordinator_api_host",
            )
        port = self.config.worker_metaserver_port
        return f"http://{format_address(host, port)}/v1/metaserver?attempt={attempt.attempt_seq}"

    def _bind_trigger_attempt(self, attempt: AttemptContext) -> None:
        self.req_info._trigger_attempt = attempt

    async def _trigger_decode_request_for_attempt(
        self,
        attempt: AttemptContext,
        *,
        prompt_index: int | None = None,
    ) -> tuple[dict[str, Any], str]:
        adapter = self._require_adapter_for_attempt(attempt)
        if not isinstance(adapter, VllmProtocolAdapter):
            raise RuntimeError(f"Trigger decode requires vLLM adapter, got {adapter.engine_type}")
        req, api = self._base_request_for_attempt(PDRole.ROLE_D)
        api = api.lstrip("/")
        plan = self._render_attempt_plan(attempt)
        prompt = plan.prompts[prompt_index] if plan is not None and prompt_index is not None else None
        context = replace(
            self._native_leg_context(attempt, PDRole.ROLE_D, api),
            engine_request_id=prompt.engine_request_id if prompt is not None else self.req_info.req_id,
        )
        engine_request = adapter.build_trigger_decode_request(req, context, self._trigger_metaserver_url(attempt))
        self._inject_render_tokens_into_native_request(
            attempt,
            engine_request.body,
            api=api,
            tokenized_requests=[prompt.tokenized_request] if prompt is not None else None,
        )
        return engine_request.body, engine_request.api

    def _select_active_token_only_request(
        self,
        attempt: AttemptContext,
        *,
        allow_streaming: bool = False,
        require_render_client: bool = True,
        prompt_index: int | None = None,
    ) -> TokenizedRequest | None:
        if require_render_client and self._render_client is None:
            return None
        plan = self._render_attempt_plan(attempt)
        requests = plan.tokenized_requests if plan is not None else []
        if self.req_info.req_data.get("stream", False) and not allow_streaming:
            return None
        return active_token_only_request(requests, prompt_index) if requests else None

    def _tokenized_trigger_decode_request_for_attempt(
        self,
        attempt: AttemptContext,
        *,
        prompt_index: int | None = None,
    ) -> EngineRequest | None:
        stream = bool(self.req_info.req_data.get("stream", False))
        if not self._uses_token_only_derender(attempt):
            return None
        tokenized = self._select_active_token_only_request(
            attempt,
            allow_streaming=stream,
            prompt_index=prompt_index,
        )
        if tokenized is None:
            return None
        adapter = self._require_adapter_for_attempt(attempt)
        if not isinstance(adapter, VllmProtocolAdapter):
            return None
        plan = self._render_attempt_plan(attempt)
        context = replace(
            self._native_leg_context(attempt, PDRole.ROLE_D, self.req_info.entry_api),
            engine_request_id=(
                plan.prompts[prompt_index].engine_request_id
                if plan is not None and prompt_index is not None
                else self.req_info.req_id
            ),
        )
        return build_trigger_token_only_decode_request(
            adapter,
            tokenized,
            context,
            self._trigger_metaserver_url(attempt),
            stream=stream,
        )

    def _tokenized_trigger_prefill_request(
        self,
        attempt: AttemptContext,
        kv_transfer_params: dict[str, Any],
        *,
        prompt_index: int | None = None,
    ) -> EngineRequest | None:
        if self._render_execution_mode(attempt) is not RenderExecutionMode.TOKEN_ONLY_DERENDER:
            return None
        tokenized = self._select_active_token_only_request(
            attempt,
            allow_streaming=True,
            require_render_client=False,
            prompt_index=prompt_index,
        )
        if tokenized is None:
            return None
        adapter = self._require_adapter_for_attempt(attempt)
        if not isinstance(adapter, VllmProtocolAdapter):
            return None
        plan = self._render_attempt_plan(attempt)
        context = replace(
            self._native_leg_context(attempt, PDRole.ROLE_P, self.req_info.entry_api),
            engine_request_id=(
                plan.prompts[prompt_index].engine_request_id
                if plan is not None and prompt_index is not None
                else self.req_info.req_id
            ),
        )
        return build_trigger_token_only_prefill_request(
            adapter,
            tokenized,
            context,
            kv_transfer_params,
        )

    async def _run_stream_attempt(
        self, attempt: AttemptContext, coordination_mode: CoordinationMode
    ) -> AsyncGenerator[str, None]:
        if coordination_mode == CoordinationMode.HANDOFF:
            run_func = self._run_handoff_stream_attempt
        elif coordination_mode == CoordinationMode.TRIGGER:
            run_func = self._run_trigger_stream_attempt
        else:
            run_func = self._run_bootstrap_stream_attempt
        async with aclosing(run_func(attempt)) as attempt_stream:
            async for chunk in attempt_stream:
                yield chunk
        return

    async def _run_bootstrap_stream_attempt(self, attempt: AttemptContext) -> AsyncGenerator[str, None]:
        attempt.transition(AttemptState.ACTIVE)
        p_req, p_api = self._request_for_attempt(attempt, PDRole.ROLE_P)
        stream_adapter_state = {}
        sampling_state = self._init_sampling_state()
        d_req, d_api = await self._decode_request_for_attempt(attempt, sampling_state)
        await self._claim_decode_precision_sample(attempt, d_req, sampling_state, tokenized_decode=None)
        async with (
            self._client_for(attempt.prefill_resource) as p_client,
            self._client_for(attempt.decode_resource) as d_client,
        ):
            p_instance_id = attempt.prefill_resource.instance.id

            async def prefill_task():
                try:
                    attempt.mark_dispatched(PDRole.ROLE_P.value)
                    response = await self._forward_prefill(EngineRequest(api=p_api, body=p_req), p_client)
                    attempt.mark_completed(PDRole.ROLE_P.value)
                    self._record_bootstrap_prefill_response(attempt, response)
                    self._stream_commit_controller.mark_ready("prefill", attempt.attempt_seq)
                    await self._scheduler.report_cb_event(p_instance_id, "success")
                except asyncio.CancelledError:  # pylint: disable=try-except-raise
                    raise
                except Exception as e:
                    if isinstance(e, UpstreamHTTPError):
                        attempt.mark_completed(PDRole.ROLE_P.value)
                    if is_cb_reportable_failure(e):
                        await self._scheduler.report_cb_event(p_instance_id, "failure")
                    raise

            p_task = attempt.register_prefill_task(asyncio.create_task(prefill_task()))
            async with aclosing(
                self._run_stream_decode_phase(
                    attempt,
                    d_client,
                    d_api,
                    d_req,
                    stream_adapter_state,
                    sampling_state=sampling_state,
                    prefill_task=p_task,
                    release_prefill_on_stream=True,
                )
            ) as decode_stream:
                async for chunk in decode_stream:
                    yield chunk

    async def _run_stream_decode_phase(
        self,
        attempt: AttemptContext,
        d_client,
        d_api: str,
        d_req: dict[str, Any],
        stream_adapter_state: dict,
        *,
        sampling_state: dict | None = None,
        prefill_task: asyncio.Task | None = None,
        release_prefill_on_stream: bool = False,
    ) -> AsyncGenerator[str, None]:
        queue = asyncio.Queue(maxsize=1)
        terminal = asyncio.get_running_loop().create_future()
        stream_derender = (
            build_streaming_derender_processor(
                self.req_info,
                self._render_client,
                self._get_streaming_render_session(),
            )
            if d_api.strip("/") == NATIVE_GENERATE_API
            else None
        )
        self._start_stream_decode_task(
            attempt,
            queue,
            terminal,
            d_api,
            d_req,
            d_client,
            first_token_start=attempt.prefill_completed_event,
            first_token_timeout=max(
                0.0,
                self.config.exception_config.decode_first_token_timeout
                - (
                    time.perf_counter() - attempt.prefill_completed_at
                    if attempt.prefill_completed_at is not None
                    else 0.0
                ),
            ),
        )
        async with aclosing(
            self._iter_stream_decode_queue(
                attempt,
                queue,
                terminal,
                stream_adapter_state,
                stream_derender=stream_derender,
                sampling_state=sampling_state,
                prefill_task=prefill_task,
                release_prefill_on_stream=release_prefill_on_stream,
            )
        ) as queue_stream:
            async for chunk in queue_stream:
                yield chunk
        if stream_derender is not None:
            self.logger.info(
                "token-only generate and derender success request_id=%s prompt_count=1 stream=true",
                self.req_info.req_id,
            )

    def _start_stream_decode_task(
        self,
        attempt: AttemptContext,
        queue: asyncio.Queue,
        terminal: asyncio.Future,
        d_api: str,
        d_req: dict[str, Any],
        d_client,
        *,
        first_token_start: asyncio.Event | None = None,
        first_token_timeout: float | None = None,
    ) -> asyncio.Task:
        d_instance_id = attempt.decode_resource.instance.id

        async def decode_task() -> None:
            try:
                attempt.mark_dispatched(PDRole.ROLE_D.value)
                stream = self.forward_stream_request(
                    d_api,
                    d_req,
                    d_client,
                    self.config.exception_config.infer_timeout,
                    on_response_ready=lambda: self._stream_commit_controller.mark_ready("decode", attempt.attempt_seq),
                )
                async for chunk in self._iter_with_first_item_timeout(
                    stream,
                    first_token_timeout
                    if first_token_timeout is not None
                    else self.config.exception_config.decode_first_token_timeout,
                    start_event=first_token_start,
                ):
                    if chunk:
                        await queue.put(chunk)
                attempt.mark_completed(PDRole.ROLE_D.value)
                if not terminal.done():
                    terminal.set_result(("done", None))
                await self._scheduler.report_cb_event(d_instance_id, "success")
            except asyncio.CancelledError as e:
                if not terminal.done():
                    terminal.set_result(("cancel", e))
            except Exception as e:
                if isinstance(e, UpstreamHTTPError):
                    attempt.mark_completed(PDRole.ROLE_D.value)
                if is_cb_reportable_failure(e):
                    await self._scheduler.report_cb_event(d_instance_id, "failure")
                if not terminal.done():
                    terminal.set_result(("error", e))

        return attempt.register_decode_task(asyncio.create_task(decode_task()))

    @staticmethod
    async def _iter_with_first_item_timeout(
        stream,
        timeout: float,
        *,
        start_event: asyncio.Event | None = None,
    ) -> AsyncGenerator[bytes, None]:
        """Apply one absolute deadline to the first complete stream item only."""
        iterator = aiter(stream)
        first_item_task = asyncio.create_task(anext(iterator))
        start_task = None
        try:
            if start_event is not None and not start_event.is_set():
                start_task = asyncio.create_task(start_event.wait())
                done, _ = await asyncio.wait((first_item_task, start_task), return_when=asyncio.FIRST_COMPLETED)
                if first_item_task in done:
                    start_task.cancel()
                    try:
                        first_item = first_item_task.result()
                    except StopAsyncIteration:
                        return
                    yield first_item
                    async for item in iterator:
                        yield item
                    return

            try:
                first_item = await asyncio.wait_for(asyncio.shield(first_item_task), timeout=timeout)
            except StopAsyncIteration:
                return
            yield first_item
            async for item in iterator:
                yield item
        finally:
            if start_task is not None and not start_task.done():
                start_task.cancel()
            if not first_item_task.done():
                first_item_task.cancel()
            await asyncio.gather(
                *(task for task in (start_task, first_item_task) if task is not None),
                return_exceptions=True,
            )

    async def _iter_stream_decode_queue(
        self,
        attempt: AttemptContext,
        queue: asyncio.Queue,
        terminal: asyncio.Future,
        stream_adapter_state: dict,
        *,
        stream_derender: StreamingDerenderProcessor | None = None,
        sampling_state: dict | None = None,
        prefill_task: asyncio.Task | None = None,
        release_prefill_on_stream: bool = False,
    ) -> AsyncGenerator[str, None]:
        queue_task: asyncio.Task | None = None
        try:
            while True:
                # Atomic non-blocking drain: get_nowait() either returns a queued chunk or raises,
                # so there is no empty()-then-get window. Decode chunks put on the queue are always
                # non-None, so None unambiguously means "queue was empty".
                try:
                    queued_chunk = queue.get_nowait()
                except asyncio.QueueEmpty:
                    queued_chunk = None
                if queued_chunk is not None:
                    key, value = "chunk", queued_chunk
                elif terminal.done():
                    key, value = terminal.result()
                else:
                    queue_task = asyncio.create_task(
                        queue.get(),
                        name=f"unified-pd-queue-{self.req_info.req_id}-a{attempt.attempt_seq}",
                    )
                    waitables = [queue_task, terminal]
                    if prefill_task is not None:
                        waitables.append(prefill_task)
                    done, _ = await asyncio.wait(waitables, return_when=asyncio.FIRST_COMPLETED)

                    if prefill_task is not None and prefill_task in done:
                        # Prefill HTTP may only mean "prepared" in trigger mode; do not release
                        # P load here. Wait for the first decode chunk (below).
                        try:
                            await prefill_task
                        except BaseException as error:
                            queue_task.cancel()
                            await asyncio.gather(queue_task, return_exceptions=True)
                            await attempt.cancel(repr(error))
                            raise
                        prefill_task = None

                    if queue_task in done:
                        key, value = "chunk", queue_task.result()
                    else:
                        queue_task.cancel()
                        await asyncio.gather(queue_task, return_exceptions=True)
                        if not queue.empty():
                            continue
                        if terminal in done:
                            key, value = terminal.result()
                        else:
                            continue
                if key == "chunk":
                    if prefill_task is not None:
                        try:
                            await prefill_task
                        except BaseException as error:
                            await attempt.cancel(repr(error))
                            raise
                        prefill_task = None
                    # Concurrent/trigger: release P only after decode proves progress (first chunk).
                    # Earlier P HTTP completion can be a prepared ACK before real prefill/metaserver work.
                    if release_prefill_on_stream:
                        self._submit_prefill_release_background(attempt, WorkloadAction.RELEASE_TOKENS)
                        release_prefill_on_stream = False
                    if sampling_state is not None:
                        value = self._collect_logprobs_from_stream_chunk(value, sampling_state)
                    if stream_derender is not None:
                        value = await stream_derender.process(value)
                    value = self._process_stream_chunk_for_client(
                        value,
                        stream_adapter_state=stream_adapter_state,
                        rescheduler=(self.rescheduler if self.config.exception_config.reschedule_enabled else None),
                        usage_merger=self._merge_prompt_tokens_details_into_stream_chunk,
                        preserve_chat_token_id_keys=self._preserve_chat_token_id_keys(attempt.decode_resource),
                        internal_filter=lambda chunk: self._strip_native_internal_fields_from_stream_chunk(
                            chunk, attempt
                        ),
                    )
                    yield value
                elif key == "done":
                    if prefill_task is not None:
                        # Mirror the "chunk" branch: a prefill failure surfacing here (e.g. the P
                        # leg returned a non-JSON body) must abort the decode leg before it
                        # propagates, so both legs are torn down symmetrically.
                        try:
                            await prefill_task
                        except BaseException as error:
                            await attempt.cancel(repr(error))
                            raise
                        prefill_task = None
                    # No decode chunk arrived: do not early-release P here; _release_attempt cleans up.
                    self.req_info.update_state(ReqState.DECODE_END)
                    if sampling_state is not None:
                        await self._maybe_submit_sample(attempt, sampling_state)
                    return
                elif key in {"cancel", "error"}:
                    await attempt.cancel(repr(value))
                    raise value
        finally:
            if queue_task is not None and not queue_task.done():
                queue_task.cancel()
                await asyncio.gather(queue_task, return_exceptions=True)
            if not terminal.done():
                terminal.cancel()

    async def _run_nonstream_attempt(
        self, attempt: AttemptContext, coordination_mode: CoordinationMode
    ) -> dict[str, Any]:
        if coordination_mode == CoordinationMode.HANDOFF:
            return await self._run_handoff_nonstream_attempt(attempt)
        if coordination_mode == CoordinationMode.TRIGGER:
            return await self._run_trigger_nonstream_attempt(attempt)
        return await self._run_bootstrap_nonstream_attempt(attempt)

    async def _run_trigger_stream_attempt(self, attempt: AttemptContext) -> AsyncGenerator[str, None]:
        self._bind_trigger_attempt(attempt)
        attempt.transition(AttemptState.ACTIVE)
        completion_requests = self._tokenized_stream_completion_requests(attempt)
        if len(completion_requests) > 1:
            try:
                async for chunk in self._run_trigger_completion_stream(attempt, completion_requests):
                    yield chunk
                return
            except UpstreamHTTPError as error:
                native_plan = self._switch_trigger_completion_to_native(attempt, error)
                if native_plan is None:
                    raise
                self.logger.warning(
                    "vLLM token-only Trigger Completion stream is unsupported; retrying the whole batch with "
                    "native Decode req_id=%s status_code=%s",
                    self.req_info.req_id,
                    error.status_code,
                )
                render_session = self._get_streaming_render_session()
                if render_session is not None:
                    render_session.rollback_attempt()
                    render_session.begin_attempt()
                if self._stream_commit_controller is not None and not self._stream_commit_controller.commit_sealed:
                    self._stream_commit_controller.begin_attempt(attempt.attempt_seq)
                async for chunk in self._run_trigger_completion_stream(
                    attempt,
                    native_plan.tokenized_requests,
                ):
                    yield chunk
                return
        plan = self._render_attempt_plan(attempt)
        prompt_index = 0 if plan is not None and len(plan.prompts) == 1 else None
        stream_adapter_state = {}
        sampling_state = self._init_sampling_state()
        d_req, d_api = await self._trigger_decode_request_for_attempt(
            attempt,
            prompt_index=prompt_index,
        )
        tokenized_decode = self._tokenized_trigger_decode_request_for_attempt(attempt, prompt_index=prompt_index)
        if tokenized_decode is not None:
            d_req, d_api = tokenized_decode.body, tokenized_decode.api
        await self._claim_decode_precision_sample(attempt, d_req, sampling_state, tokenized_decode=tokenized_decode)
        async with self._client_for(attempt.decode_resource) as d_client:
            async with aclosing(
                self._run_stream_decode_phase(
                    attempt,
                    d_client,
                    d_api,
                    d_req,
                    stream_adapter_state,
                    sampling_state=sampling_state,
                )
            ) as decode_stream:
                async for chunk in decode_stream:
                    yield chunk

    @staticmethod
    def _reset_trigger_legs(attempt: AttemptContext) -> None:
        attempt.prefill_task = None
        attempt.decode_task = None
        attempt.prefill_dispatched = False
        attempt.prefill_completed = False
        attempt.prefill_completed_at = None
        attempt.prefill_completed_event.clear()
        attempt.decode_dispatched = False
        attempt.decode_completed = False

    def _switch_trigger_completion_to_native(
        self,
        attempt: AttemptContext,
        error: UpstreamHTTPError,
    ) -> RenderAttemptPlan | None:
        plan = self._render_attempt_plan(attempt)
        if (
            not is_token_only_unsupported(error)
            or plan is None
            or plan.mode is not RenderExecutionMode.TOKEN_ONLY_DERENDER
            or not can_fallback_to_native(plan)
        ):
            return None
        native_plan = plan.with_mode(
            self.req_info.req_id,
            RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE,
        )
        attempt.render_plan = native_plan
        attempt.reset_trigger_prompts()
        self._reset_trigger_legs(attempt)
        return native_plan

    async def _build_trigger_completion_requests(
        self,
        attempt: AttemptContext,
        tokenized_requests: list[TokenizedRequest],
    ) -> list[EngineRequest]:
        mode = self._render_execution_mode(attempt)
        if mode is RenderExecutionMode.TOKEN_ONLY_DERENDER:
            requests = []
            for index, _ in enumerate(tokenized_requests):
                tokenized_decode = self._tokenized_trigger_decode_request_for_attempt(
                    attempt,
                    prompt_index=index,
                )
                if tokenized_decode is None:
                    raise RuntimeError("Trigger Completion batch requires a tokenized vLLM request")
                requests.append(tokenized_decode)
            return requests
        requests = []
        for index, _ in enumerate(tokenized_requests):
            native_body, native_api = await self._trigger_decode_request_for_attempt(attempt, prompt_index=index)
            requests.append(EngineRequest(api=native_api, body=native_body))
        return requests

    async def _run_trigger_completion_stream(
        self,
        attempt: AttemptContext,
        tokenized_requests: list[TokenizedRequest],
    ) -> AsyncGenerator[str, None]:
        if self._stream_commit_controller is None:
            raise RuntimeError("Trigger Completion stream requires a commit controller")
        attempt.trigger_batch_active = True
        sampling_state = self._init_sampling_state()
        decode_requests = await self._build_trigger_completion_requests(
            attempt,
            tokenized_requests,
        )
        sampled_index = 0
        if await self._claim_precision_sample_tokenized(
            attempt.decode_resource,
            [decode_requests[sampled_index]],
            sampling_state,
        ):
            sampling_state["tokenized_sample_index"] = sampled_index
            sampling_state["info"]["cached_prompt_token_ids"] = list(tokenized_requests[sampled_index].prompt_token_ids)
        d_instance_id = attempt.decode_resource.instance.id
        native_decode = self._render_execution_mode(attempt) is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE
        if not native_decode and self._render_client is None:
            raise RuntimeError("Derender client is not configured")
        try:
            async with self._client_for(attempt.decode_resource) as d_client:
                ready_callbacks = build_response_ready_callbacks(
                    len(decode_requests),
                    lambda: self._stream_commit_controller.mark_ready("decode", attempt.attempt_seq),
                )
                streams = [
                    self._iter_with_first_item_timeout(
                        self.forward_stream_request(
                            request.api,
                            request.body,
                            d_client,
                            self.config.exception_config.infer_timeout,
                            on_response_ready=ready_callbacks[index],
                        ),
                        self.config.exception_config.decode_first_token_timeout,
                        start_event=attempt.trigger_prompt(index).prefill_completed_event,
                    )
                    for index, request in enumerate(decode_requests)
                ]

                def before_derender(index: int, chunk: bytes) -> bytes:
                    if index == sampled_index:
                        return self._collect_logprobs_from_stream_chunk(chunk, sampling_state)
                    return chunk

                attempt.mark_dispatched(PDRole.ROLE_D.value)
                if native_decode:
                    merged_stream = merge_native_completion_streams(
                        streams,
                        request_id=self.req_info.req_id,
                        model=self.req_info.req_data.get("model"),
                        choices_per_prompt=int(self.req_info.req_data.get("n", 1)),
                        before_merge=before_derender,
                    )
                else:
                    merged_stream = merge_token_only_streams(
                        self.req_info,
                        self._render_client,
                        streams,
                        tokenized_requests=tokenized_requests,
                        session=self._get_streaming_render_session(),
                        emit_prompt_token_ids=not bool(self.req_info.prompt_token_ids),
                        before_derender=before_derender,
                    )
                pending_chunks = []
                async for chunk in merged_stream:
                    pending_chunks.append(chunk)
                    if not self._stream_commit_controller.ready_to_commit:
                        continue
                    for pending in pending_chunks:
                        pending = self._merge_prompt_tokens_details_into_stream_chunk(pending)
                        pending = strip_stream_chunk_bytes_for_client(
                            pending,
                            client_return_token_ids=self.req_info.client_expects_token_ids,
                        )
                        yield self._strip_native_internal_fields_from_stream_chunk(pending, attempt)
                    pending_chunks.clear()
                if pending_chunks:
                    raise RuntimeError("Trigger Completion stream ended before every Decode stream was ready")
                attempt.mark_completed(PDRole.ROLE_D.value)
                await self._scheduler.report_cb_event(d_instance_id, "success")
        finally:
            attempt.trigger_batch_active = False

        self.req_info.update_state(ReqState.DECODE_END)
        await self._maybe_submit_sample(attempt, sampling_state)

    async def _run_trigger_completion_batch(
        self,
        attempt: AttemptContext,
        tokenized_requests: list[TokenizedRequest],
        sampling_state: dict,
    ) -> dict[str, Any]:
        generate_responses = []
        d_instance_id = attempt.decode_resource.instance.id
        attempt.trigger_batch_active = True
        mode = self._render_execution_mode(attempt)
        decode_requests = await self._build_trigger_completion_requests(
            attempt,
            tokenized_requests,
        )
        try:
            # A Completion batch is one outer request but contains independent prompts.
            # One admission must produce one independent sample, so select its first
            # prompt deterministically and leave every other body untouched.
            sampled_index = 0
            if await self._claim_precision_sample_tokenized(
                attempt.decode_resource,
                [decode_requests[sampled_index]],
                sampling_state,
            ):
                sampling_state["tokenized_sample_index"] = sampled_index
                sampling_state["info"]["cached_prompt_token_ids"] = list(
                    tokenized_requests[sampled_index].prompt_token_ids
                )
            async with self._client_for(attempt.decode_resource) as d_client:
                for index, tokenized_decode in enumerate(decode_requests):
                    self._reset_trigger_legs(attempt)
                    attempt.mark_dispatched(PDRole.ROLE_D.value)
                    response = await self.forward_request(
                        tokenized_decode.api,
                        tokenized_decode.body,
                        d_client,
                        self.config.exception_config.infer_timeout,
                    )
                    attempt.mark_completed(PDRole.ROLE_D.value)
                    await self._scheduler.report_cb_event(d_instance_id, "success")
                    generate_responses.append(response.json())
        finally:
            attempt.trigger_batch_active = False

        if mode is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE:
            body = merge_native_completion_responses(
                generate_responses,
                request_id=self.req_info.req_id,
                choices_per_prompt=int(self.req_info.req_data.get("n", 1)),
            )
        else:
            if self._render_client is None:
                raise RuntimeError("Derender client is not configured")
            body = await finish_token_only_response(self._render_client, self.req_info, generate_responses)
        self.req_info.update_state(ReqState.DECODE_END)
        sampled_index = sampling_state.get("tokenized_sample_index")
        if sampled_index is not None:
            self._collect_logprobs_from_nonstream_body(generate_responses[sampled_index], sampling_state)
        await self._maybe_submit_sample(attempt, sampling_state)
        self._strip_logprobs_for_client(body, sampling_state)
        await self._release_attempt(attempt, wait=False)
        await self._drain_release_tasks()
        return body

    async def _run_trigger_nonstream_attempt(self, attempt: AttemptContext) -> dict[str, Any]:
        self._bind_trigger_attempt(attempt)
        attempt.transition(AttemptState.ACTIVE)
        tokenized_requests = self._tokenized_completion_batch(attempt)
        if len(tokenized_requests) > 1:
            try:
                return await self._run_trigger_completion_batch(
                    attempt,
                    tokenized_requests,
                    self._init_sampling_state(),
                )
            except UpstreamHTTPError as error:
                native_plan = self._switch_trigger_completion_to_native(attempt, error)
                if native_plan is None:
                    raise
                self.logger.warning(
                    "vLLM token-only Trigger Completion batch is unsupported; retrying the whole batch with "
                    "native Decode req_id=%s status_code=%s",
                    self.req_info.req_id,
                    error.status_code,
                )
                return await self._run_trigger_completion_batch(
                    attempt,
                    native_plan.tokenized_requests,
                    self._init_sampling_state(),
                )

        sampling_state = self._init_sampling_state()
        plan = self._render_attempt_plan(attempt)
        prompt_index = 0 if plan is not None and len(plan.prompts) == 1 else None
        d_req, d_api = await self._trigger_decode_request_for_attempt(
            attempt,
            prompt_index=prompt_index,
        )
        tokenized_decode = self._tokenized_trigger_decode_request_for_attempt(attempt, prompt_index=prompt_index)
        await self._claim_decode_precision_sample(attempt, d_req, sampling_state, tokenized_decode=tokenized_decode)
        async with self._client_for(attempt.decode_resource) as d_client:
            return await self._await_nonstream_decode(
                attempt,
                d_api,
                d_req,
                d_client,
                sampling_state=sampling_state,
                tokenized_decode=tokenized_decode,
            )

    async def handle_metaserver_request(
        self,
        kv_transfer_params: dict[str, Any],
        *,
        prompt_index: int | None = None,
    ) -> dict[str, Any]:
        """Forward Decode's layerwise metaserver callback to a scheduled Prefill instance."""
        t0_metaserver = time.perf_counter()
        attempt = self.req_info._trigger_attempt
        if not isinstance(attempt, AttemptContext):
            raise HTTPException(status_code=404, detail="Trigger attempt not found")
        plan = self._render_attempt_plan(attempt)
        if prompt_index is None and plan is not None and len(plan.prompts) == 1:
            prompt_index = 0
        if plan is None and prompt_index is not None:
            raise HTTPException(status_code=409, detail="Invalid trigger prompt callback")
        if plan is not None and (prompt_index is None or not 0 <= prompt_index < len(plan.prompts)):
            raise HTTPException(status_code=409, detail="Invalid trigger prompt callback")
        prompt = plan.prompts[prompt_index] if plan is not None and prompt_index is not None else None
        prompt_state = attempt.trigger_prompt(prompt_index)
        async with prompt_state.lock:
            if self.req_info.is_cancelled:
                raise HTTPException(status_code=409, detail="Request already cancelled")
            if attempt.state in (AttemptState.STOPPING, AttemptState.STOPPED, AttemptState.DONE):
                raise HTTPException(status_code=409, detail="Trigger attempt is no longer active")
            if attempt.decode_resource is None:
                raise HTTPException(status_code=409, detail="Trigger decode resource is missing")
            if prompt_state.prefill_completed:
                return {}
            if prompt_state.prefill_dispatched:
                raise HTTPException(status_code=409, detail="Prefill dispatch did not complete")

            adapter = self._require_adapter_for_attempt(attempt)
            if not isinstance(adapter, VllmProtocolAdapter):
                raise HTTPException(status_code=500, detail="Trigger metaserver requires vLLM")

            current_task = asyncio.current_task()
            if current_task is None:
                raise RuntimeError("Metaserver callback must run in an asyncio task")
            prompt_state.prefill_task = current_task
            p_instance_id = None
            try:
                if attempt.prefill_resource is None:
                    async with attempt.trigger_lock:
                        if attempt.prefill_resource is None:
                            attempt.prefill_resource = await self._prepare_attempt_resource(
                                PDRole.ROLE_P,
                                attempt.attempt_seq,
                                required_engine_type=str(attempt.decode_resource.instance.engine_type),
                            )
                if self.req_info.is_cancelled or attempt.state in (
                    AttemptState.STOPPING,
                    AttemptState.STOPPED,
                    AttemptState.DONE,
                ):
                    raise HTTPException(status_code=409, detail="Trigger attempt is no longer active")

                req, api = self._base_request_for_attempt(PDRole.ROLE_P)
                context = replace(
                    self._native_leg_context(attempt, PDRole.ROLE_P, api),
                    engine_request_id=prompt.engine_request_id if prompt is not None else self.req_info.req_id,
                )
                fallback_request = adapter.build_trigger_prefill_request(req, context, kv_transfer_params)
                self._inject_render_tokens_into_native_request(
                    attempt,
                    fallback_request.body,
                    api=api,
                    tokenized_requests=[prompt.tokenized_request] if prompt is not None else None,
                )
                tokenized_request = self._tokenized_trigger_prefill_request(
                    attempt,
                    kv_transfer_params,
                    prompt_index=prompt_index,
                )
                p_instance_id = attempt.prefill_resource.instance.id
                async with self._client_for(attempt.prefill_resource) as p_client:

                    async def send(request: EngineRequest):
                        return await self._forward_prefill(request, p_client)

                    def log_fallback(error: UpstreamHTTPError) -> None:
                        self.logger.warning(
                            "vLLM token-only Trigger Prefill is unsupported; fallback to native OpenAI Prefill "
                            "req_id=%s status_code=%s",
                            self.req_info.req_id,
                            error.status_code,
                        )

                    attempt.register_canceller()
                    attempt.prefill_completed = False
                    attempt.prefill_completed_at = None
                    attempt.prefill_completed_event.clear()
                    attempt.mark_dispatched(PDRole.ROLE_P.value)
                    prompt_state.mark_dispatched()
                    response, used_token_only = await run_token_only_or_fallback(
                        tokenized_request,
                        fallback_request,
                        send,
                        on_unsupported=log_fallback,
                        allow_fallback=can_fallback_to_native(plan),
                    )
                    attempt.mark_completed(PDRole.ROLE_P.value)
                    prompt_state.mark_completed()
                    body = response.json()
                    self._record_prefill_complete(body)
                    if used_token_only:
                        self.logger.info(
                            "token-only prefill success request_id=%s prompt_length=%d stream=%s",
                            self.req_info.req_id,
                            len(self.req_info.token_ids or []),
                            str(bool(self.req_info.req_data.get("stream", False))).lower(),
                        )
                    await self._scheduler.report_cb_event(p_instance_id, "success")
                    if not attempt.trigger_batch_active:
                        self._submit_prefill_release_background(attempt, WorkloadAction.RELEASE_TOKENS)
                    elapsed_ms = (time.perf_counter() - t0_metaserver) * 1000
                    self.logger.info(
                        "Scheduling latency stage=metaserver_request_total elapsed_ms=%.2f role=ROLE_P req_id=%s",
                        elapsed_ms,
                        self.req_info.req_id,
                    )
                    return body
            except asyncio.CancelledError:
                self.logger.info("Metaserver request was cancelled req_id=%s", self.req_info.req_id)
                if attempt.state not in (AttemptState.STOPPING, AttemptState.STOPPED, AttemptState.DONE):
                    await self._stop_attempt(attempt, AttemptStopReason.PEER_FAILED)
                raise
            except Exception as e:
                elapsed_ms = (time.perf_counter() - t0_metaserver) * 1000
                self.logger.warning(
                    "Scheduling latency stage=metaserver_request_total elapsed_ms=%.2f error=%s req_id=%s",
                    elapsed_ms,
                    e,
                    self.req_info.req_id,
                )
                if p_instance_id is not None and is_cb_reportable_failure(e):
                    await self._scheduler.report_cb_event(p_instance_id, "failure")
                if isinstance(e, UpstreamHTTPError):
                    attempt.mark_completed(PDRole.ROLE_P.value)
                    prompt_state.mark_completed()
                await self._stop_attempt(attempt, AttemptStopReason.PEER_FAILED)
                raise
            finally:
                if prompt_state.prefill_task is current_task:
                    prompt_state.prefill_task = None

    async def _run_bootstrap_nonstream_attempt(self, attempt: AttemptContext) -> dict[str, Any]:
        attempt.transition(AttemptState.ACTIVE)
        p_req, p_api = self._request_for_attempt(attempt, PDRole.ROLE_P)
        sampling_state = self._init_sampling_state()
        d_req, d_api = await self._decode_request_for_attempt(attempt, sampling_state)
        await self._claim_decode_precision_sample(attempt, d_req, sampling_state, tokenized_decode=None)
        async with (
            self._client_for(attempt.prefill_resource) as p_client,
            self._client_for(attempt.decode_resource) as d_client,
        ):
            p_instance_id = attempt.prefill_resource.instance.id

            async def prefill_task():
                try:
                    attempt.mark_dispatched(PDRole.ROLE_P.value)
                    response = await self._forward_prefill(EngineRequest(api=p_api, body=p_req), p_client)
                    attempt.mark_completed(PDRole.ROLE_P.value)
                    self._record_bootstrap_prefill_response(attempt, response)
                    await self._scheduler.report_cb_event(p_instance_id, "success")
                except asyncio.CancelledError:  # pylint: disable=try-except-raise
                    raise
                except Exception as e:
                    if isinstance(e, UpstreamHTTPError):
                        attempt.mark_completed(PDRole.ROLE_P.value)
                    if is_cb_reportable_failure(e):
                        await self._scheduler.report_cb_event(p_instance_id, "failure")
                    raise

            p_task = attempt.register_prefill_task(asyncio.create_task(prefill_task()))
            return await self._await_nonstream_decode(
                attempt,
                d_api,
                d_req,
                d_client,
                sampling_state=sampling_state,
                prefill_task=p_task,
            )

    async def _await_nonstream_decode(
        self,
        attempt: AttemptContext,
        d_api: str,
        d_req: dict[str, Any],
        d_client,
        *,
        sampling_state: dict | None = None,
        prefill_task: asyncio.Task | None = None,
        tokenized_decode: EngineRequest | None = None,
    ) -> dict[str, Any]:
        d_instance_id = attempt.decode_resource.instance.id

        async def decode_task() -> tuple[Any, Any, bool, dict[str, Any] | None]:
            fallback_request = EngineRequest(api=d_api, body=d_req)

            async def send(request: EngineRequest):
                return await self.forward_request(
                    request.api,
                    request.body,
                    d_client,
                    self.config.exception_config.infer_timeout,
                )

            def log_fallback(error: UpstreamHTTPError) -> None:
                self.logger.warning(
                    "vLLM token-only Decode is unsupported; fallback to native OpenAI Decode req_id=%s status_code=%s",
                    self.req_info.req_id,
                    error.status_code,
                )

            generate_body: dict[str, Any] | None = None
            try:
                attempt.mark_dispatched(PDRole.ROLE_D.value)
                response, used_token_only = await run_token_only_or_fallback(
                    tokenized_decode,
                    fallback_request,
                    send,
                    on_unsupported=log_fallback,
                    allow_fallback=can_fallback_to_native(self._render_attempt_plan(attempt)),
                )
                response_body = response.json()
                if used_token_only:
                    # The claimed sampling fields only live on the token-only body;
                    # keep the raw GenerateResponse for logprob collection.
                    generate_body = response_body
                    if self._render_client is None:
                        raise RuntimeError("Derender client is not configured")
                    response_body = await finish_token_only_response(
                        self._render_client,
                        self.req_info,
                        [response_body],
                    )
                elif sampling_state is not None and sampling_state["enabled"] and tokenized_decode is not None:
                    # The token-only body claimed the sampling window but the engine
                    # rejected it; the fallback body carries no injected fields, so
                    # disable sampling instead of collecting nonexistent logprobs.
                    sampling_state["enabled"] = False
                    sampling_state["logprobs_metadata"] = None
                attempt.mark_completed(PDRole.ROLE_D.value)
                await self._scheduler.report_cb_event(d_instance_id, "success")
                return response_body, None, used_token_only, generate_body
            except asyncio.CancelledError:  # pylint: disable=try-except-raise
                raise
            except Exception as e:
                if isinstance(e, UpstreamHTTPError):
                    attempt.mark_completed(PDRole.ROLE_D.value)
                if is_cb_reportable_failure(e):
                    await self._scheduler.report_cb_event(d_instance_id, "failure")
                return None, e, False, None

        d_task = attempt.register_decode_task(asyncio.create_task(decode_task()))
        try:
            while True:
                waitables = [d_task]
                if prefill_task is not None:
                    waitables.append(prefill_task)
                done, _ = await asyncio.wait(waitables, return_when=asyncio.FIRST_COMPLETED)
                if prefill_task is not None and prefill_task in done:
                    # Trigger prepared ACK is not real prefill completion; hold P until decode returns.
                    await prefill_task
                    prefill_task = None
                if d_task in done:
                    break

            response, error, used_token_only, generate_body = await d_task
            if error:
                await attempt.cancel(repr(error))
                await self._release_attempt(attempt, wait=False)
                await self._drain_release_tasks()
                raise error
            if prefill_task is not None:
                await prefill_task
                prefill_task = None
            # Non-stream concurrent: decode HTTP success is the first-progress signal (no chunks).
            self._submit_prefill_release_background(attempt, WorkloadAction.RELEASE_TOKENS)
            self.req_info.update_state(ReqState.DECODE_END)
            if sampling_state is not None:
                if used_token_only and generate_body is not None:
                    # Token-only path: logprobs live on the raw GenerateResponse, which
                    # was consumed by Derender; collect from it without replacing the
                    # client-visible derendered body.
                    self._collect_logprobs_from_nonstream_body(generate_body, sampling_state)
                else:
                    self._collect_logprobs_from_nonstream_body(response, sampling_state)
                await self._maybe_submit_sample(attempt, sampling_state)
                self._strip_logprobs_for_client(response, sampling_state)
            if used_token_only:
                strip_nonstream_response_body_for_client(
                    response,
                    client_return_token_ids=self.req_info.client_expects_token_ids,
                    preserve_chat_token_id_keys=self._preserve_chat_token_id_keys(attempt.decode_resource),
                )
            await self._release_attempt(attempt, wait=False)
            await self._drain_release_tasks()
            return response
        except (asyncio.CancelledError, Exception) as e:
            self.logger.warning(
                "Unified PD non-stream decode failed req_id=%s attempt=%s: %s",
                self.req_info.req_id,
                attempt.attempt_seq,
                e,
            )
            await attempt.cancel(repr(e))
            await self._release_attempt(attempt, wait=False)
            await self._drain_release_tasks()
            raise

    def _tokenized_handoff_decode_request(
        self,
        attempt: AttemptContext,
        prefill_result: PrefillMetadata,
        *,
        allow_streaming: bool = False,
    ) -> EngineRequest | None:
        if not self._uses_token_only_derender(attempt):
            return None
        tokenized = self._select_active_token_only_request(attempt, allow_streaming=allow_streaming)
        if tokenized is None:
            return None
        adapter = self._require_adapter_for_attempt(attempt)
        if not isinstance(adapter, VllmProtocolAdapter):
            return None
        context = self._native_leg_context(attempt, PDRole.ROLE_D, self.req_info.entry_api)
        return adapter.build_tokenized_request(
            tokenized.physical_prompt_token_ids,
            tokenized.metadata,
            EngineLegSpec(
                context=context,
                phase=EnginePhase.DECODE,
                generation=GenerationConstraint(stream=allow_streaming),
                kv_transfer=require_kv_transfer(prefill_result.handoff_ticket, phase=EnginePhase.DECODE),
            ),
        )

    async def _run_handoff_stream_attempt(self, attempt: AttemptContext) -> AsyncGenerator[str, None]:
        attempt.transition(AttemptState.ACTIVE)
        completion_requests = self._tokenized_stream_completion_requests(attempt)
        if completion_requests:
            async for chunk in self._run_handoff_completion_stream(attempt, completion_requests):
                yield chunk
            return
        stream_adapter_state = {}
        sampling_state = self._init_sampling_state()
        async with self._client_for(attempt.prefill_resource) as p_client:
            prefill_result = await self._await_handoff_prefill(attempt, p_client)

        self._submit_release_attempt_resource_background(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
        )
        late_decode = await self._ensure_handoff_decode_resource(attempt)
        d_req, d_api = await self._decode_request_for_attempt(
            attempt,
            sampling_state,
            prefill_result=prefill_result,
        )
        tokenized_decode = self._tokenized_handoff_decode_request(
            attempt,
            prefill_result,
            allow_streaming=True,
        )
        if tokenized_decode is not None:
            d_req, d_api = tokenized_decode.body, tokenized_decode.api
        await self._claim_decode_precision_sample(attempt, d_req, sampling_state, tokenized_decode=tokenized_decode)
        async with self._client_for(attempt.decode_resource) as d_client:
            if late_decode:
                # Client is now in the pool; the canceller can bind to it.
                attempt.register_decode_canceller()
            async with aclosing(
                self._run_stream_decode_phase(
                    attempt,
                    d_client,
                    d_api,
                    d_req,
                    stream_adapter_state,
                    sampling_state=sampling_state,
                )
            ) as decode_stream:
                async for chunk in decode_stream:
                    yield chunk

    def _tokenized_stream_completion_requests(self, attempt: AttemptContext) -> list[TokenizedRequest]:
        plan = self._render_attempt_plan(attempt)
        if plan is None or self._render_client is None:
            return []
        if self.req_info.effective_entry_api().strip("/") != "v1/completions":
            return []
        return plan.tokenized_requests

    def _tokenized_completion_batch(self, attempt: AttemptContext) -> list[TokenizedRequest]:
        plan = self._render_attempt_plan(attempt)
        requests = plan.tokenized_requests if plan is not None and self._render_client is not None else []
        if self.req_info.effective_entry_api().strip("/") != "v1/completions":
            return []
        if plan is not None and plan.mode is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE:
            return requests
        return requests if len(requests) > 1 else []

    def _build_handoff_batch_requests(
        self,
        attempt: AttemptContext,
        tokenized_requests: list[TokenizedRequest],
        *,
        prefill_results: list[PrefillMetadata] | None = None,
        stream: bool = False,
    ) -> list[EngineRequest]:
        adapter = self._require_adapter_for_attempt(attempt)
        if not isinstance(adapter, VllmProtocolAdapter):
            return []
        role = PDRole.ROLE_P if prefill_results is None else PDRole.ROLE_D
        plan = self._render_attempt_plan(attempt)

        def leg_factory(index: int) -> EngineLegSpec:
            context = replace(
                self._native_leg_context(attempt, role, self.req_info.entry_api),
                engine_request_id=plan.prompts[index].engine_request_id,
            )
            if prefill_results is None:
                return EngineLegSpec(
                    context=context,
                    phase=EnginePhase.PREFILL,
                    generation=GenerationConstraint(max_tokens=1, min_tokens=1),
                    kv_transfer=KVTransferDescriptor(
                        {
                            "do_remote_decode": True,
                            "do_remote_prefill": False,
                        }
                    ),
                )
            ticket = prefill_results[index].handoff_ticket
            return EngineLegSpec(
                context=context,
                phase=EnginePhase.DECODE,
                generation=GenerationConstraint(stream=stream),
                kv_transfer=require_kv_transfer(ticket, phase=EnginePhase.DECODE),
            )

        if (
            prefill_results is not None
            and self._render_execution_mode(attempt) is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE
        ):
            requests = []
            for index, tokenized in enumerate(tokenized_requests):
                request, api = self._base_request_for_attempt(PDRole.ROLE_D)
                context = leg_factory(index).context
                engine_request = adapter.build_decode_request(request, context, prefill_results[index])
                self._inject_render_tokens_into_native_request(
                    attempt,
                    engine_request.body,
                    api=api,
                    tokenized_requests=[tokenized],
                )
                requests.append(engine_request)
            return requests
        return build_token_only_batch(adapter, tokenized_requests, leg_factory)

    async def _run_handoff_completion_batch(
        self,
        attempt: AttemptContext,
        tokenized_requests: list[TokenizedRequest],
        sampling_state: dict,
    ) -> dict[str, Any]:
        adapter = self._require_adapter_for_attempt(attempt)
        prefill_requests = self._build_handoff_batch_requests(attempt, tokenized_requests)
        p_instance_id = attempt.prefill_resource.instance.id
        async with self._client_for(attempt.prefill_resource) as p_client:

            async def send_prefill(request: EngineRequest) -> dict[str, Any]:
                response = await self._forward_prefill(request, p_client)
                return response.json()

            attempt.mark_dispatched(PDRole.ROLE_P.value)
            prefill_bodies = await gather_generate_responses(prefill_requests, send_prefill)
            prefill_results = [adapter.parse_prefill_response(body) for body in prefill_bodies]
            attempt.mark_completed(PDRole.ROLE_P.value)
            await self._scheduler.report_cb_event(p_instance_id, "success")

        self._submit_release_attempt_resource_background(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
        )
        late_decode = await self._ensure_handoff_decode_resource(attempt)
        decode_requests = self._build_handoff_batch_requests(
            attempt,
            tokenized_requests,
            prefill_results=prefill_results,
        )
        # A Completion batch is one outer request but contains independent prompts.
        # One admission must produce one independent sample, so select its first
        # prompt deterministically and leave every other body untouched.
        sampled_index = 0
        if await self._claim_precision_sample_tokenized(
            attempt.decode_resource,
            [decode_requests[sampled_index]],
            sampling_state,
        ):
            sampling_state["tokenized_sample_index"] = sampled_index
            sampling_state["info"]["cached_prompt_token_ids"] = list(tokenized_requests[sampled_index].prompt_token_ids)
        d_instance_id = attempt.decode_resource.instance.id
        async with self._client_for(attempt.decode_resource) as d_client:
            if late_decode:
                attempt.register_decode_canceller()

            async def send_decode(request: EngineRequest) -> dict[str, Any]:
                response = await self.forward_request(
                    request.api,
                    request.body,
                    d_client,
                    self.config.exception_config.infer_timeout,
                )
                return response.json()

            attempt.mark_dispatched(PDRole.ROLE_D.value)
            generate_responses = await gather_generate_responses(decode_requests, send_decode)
            attempt.mark_completed(PDRole.ROLE_D.value)
            await self._scheduler.report_cb_event(d_instance_id, "success")

        if self._render_execution_mode(attempt) is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE:
            body = merge_native_completion_responses(
                generate_responses,
                request_id=self.req_info.req_id,
                choices_per_prompt=int(self.req_info.req_data.get("n", 1)),
            )
        else:
            if self._render_client is None:
                raise RuntimeError("Derender client is not configured")
            body = await finish_token_only_response(self._render_client, self.req_info, generate_responses)
        self.req_info.update_state(ReqState.DECODE_END)
        sampled_index = sampling_state.get("tokenized_sample_index")
        if sampled_index is not None:
            self._collect_logprobs_from_nonstream_body(generate_responses[sampled_index], sampling_state)
        await self._maybe_submit_sample(attempt, sampling_state)
        self._strip_logprobs_for_client(body, sampling_state)
        await self._release_attempt(attempt, wait=False)
        await self._drain_release_tasks()
        return body

    async def _run_handoff_completion_stream(
        self,
        attempt: AttemptContext,
        tokenized_requests: list[TokenizedRequest],
    ) -> AsyncGenerator[str, None]:
        adapter = self._require_adapter_for_attempt(attempt)
        sampling_state = self._init_sampling_state()
        prefill_requests = self._build_handoff_batch_requests(attempt, tokenized_requests)
        p_instance_id = attempt.prefill_resource.instance.id
        async with self._client_for(attempt.prefill_resource) as p_client:

            async def send_prefill(request: EngineRequest) -> tuple[dict[str, Any], float]:
                response = await self._forward_prefill(request, p_client)
                return response.json(), time.perf_counter()

            attempt.mark_dispatched(PDRole.ROLE_P.value)
            timed_prefill_bodies = await gather_generate_responses(prefill_requests, send_prefill)
            prefill_bodies = [body for body, _ in timed_prefill_bodies]
            prefill_completed_at = [completed_at for _, completed_at in timed_prefill_bodies]
            prefill_results = [adapter.parse_prefill_response(body) for body in prefill_bodies]
            if len(prefill_results) == 1 and prefill_results[0].usage is not None:
                self._capture_prompt_tokens_details({"usage": prefill_results[0].usage})
            self.req_info.update_state(ReqState.PREFILL_END)
            if self._stream_commit_controller is not None:
                self._stream_commit_controller.mark_ready("prefill", attempt.attempt_seq)
            attempt.mark_completed(PDRole.ROLE_P.value)
            await self._scheduler.report_cb_event(p_instance_id, "success")

        self._submit_release_attempt_resource_background(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
        )
        late_decode = await self._ensure_handoff_decode_resource(attempt)
        decode_requests = self._build_handoff_batch_requests(
            attempt,
            tokenized_requests,
            prefill_results=prefill_results,
            stream=True,
        )
        sampled_index = 0
        if await self._claim_precision_sample_tokenized(
            attempt.decode_resource,
            [decode_requests[sampled_index]],
            sampling_state,
        ):
            sampling_state["tokenized_sample_index"] = sampled_index
            sampling_state["info"]["cached_prompt_token_ids"] = list(tokenized_requests[sampled_index].prompt_token_ids)
        d_instance_id = attempt.decode_resource.instance.id
        stream_adapter_state: dict[str, Any] = {}
        native_decode = self._render_execution_mode(attempt) is RenderExecutionMode.RENDER_PREFILL_NATIVE_DECODE
        if not native_decode and self._render_client is None:
            raise RuntimeError("Derender client is not configured")
        async with self._client_for(attempt.decode_resource) as d_client:
            if late_decode:
                attempt.register_decode_canceller()
            ready_callbacks = build_response_ready_callbacks(
                len(decode_requests),
                lambda: self._stream_commit_controller.mark_ready("decode", attempt.attempt_seq),
            )
            streams = [
                self._iter_with_first_item_timeout(
                    self.forward_stream_request(
                        request.api,
                        request.body,
                        d_client,
                        self.config.exception_config.infer_timeout,
                        on_response_ready=ready_callbacks[index],
                    ),
                    max(
                        0.0,
                        self.config.exception_config.decode_first_token_timeout
                        - (time.perf_counter() - prefill_completed_at[index]),
                    ),
                )
                for index, request in enumerate(decode_requests)
            ]

            def before_derender(index: int, chunk: bytes) -> bytes:
                if index == sampled_index:
                    return self._collect_logprobs_from_stream_chunk(chunk, sampling_state)
                return chunk

            attempt.mark_dispatched(PDRole.ROLE_D.value)
            if native_decode:
                merged_stream = merge_native_completion_streams(
                    streams,
                    request_id=self.req_info.req_id,
                    model=self.req_info.req_data.get("model"),
                    choices_per_prompt=int(self.req_info.req_data.get("n", 1)),
                    before_merge=before_derender,
                )
            else:
                merged_stream = merge_token_only_streams(
                    self.req_info,
                    self._render_client,
                    streams,
                    tokenized_requests=tokenized_requests,
                    session=self._get_streaming_render_session(),
                    emit_prompt_token_ids=not bool(self.req_info.prompt_token_ids),
                    before_derender=before_derender,
                )
            async for chunk in merged_stream:
                if self.config.exception_config.reschedule_enabled and len(tokenized_requests) == 1:
                    chunk = self.rescheduler.process_stream_chunk(
                        chunk,
                        stream_adapter_state=stream_adapter_state,
                    )
                else:
                    chunk = self._merge_prompt_tokens_details_into_stream_chunk(chunk)
                    chunk = strip_stream_chunk_bytes_for_client(
                        chunk,
                        client_return_token_ids=self.req_info.client_expects_token_ids,
                    )
                yield self._strip_native_internal_fields_from_stream_chunk(chunk, attempt)
            attempt.mark_completed(PDRole.ROLE_D.value)
            await self._scheduler.report_cb_event(d_instance_id, "success")

        self.req_info.update_state(ReqState.DECODE_END)
        await self._maybe_submit_sample(attempt, sampling_state)

    async def _run_handoff_nonstream_attempt(self, attempt: AttemptContext) -> dict[str, Any]:
        attempt.transition(AttemptState.ACTIVE)
        tokenized_requests = self._tokenized_completion_batch(attempt)
        if tokenized_requests:
            try:
                return await self._run_handoff_completion_batch(
                    attempt,
                    tokenized_requests,
                    self._init_sampling_state(),
                )
            except UpstreamHTTPError as error:
                if not is_token_only_unsupported(error) or not can_fallback_to_native(
                    self._render_attempt_plan(attempt)
                ):
                    raise
                self.logger.warning(
                    "vLLM token-only Completion batch is unsupported; fallback to native OpenAI request "
                    "req_id=%s status_code=%s",
                    self.req_info.req_id,
                    error.status_code,
                )
                self.req_info.tokenized_requests = []

        sampling_state = self._init_sampling_state()
        async with self._client_for(attempt.prefill_resource) as p_client:
            prefill_result = await self._await_handoff_prefill(attempt, p_client)

        self._submit_release_attempt_resource_background(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
        )
        late_decode = await self._ensure_handoff_decode_resource(attempt)
        d_req, d_api = await self._decode_request_for_attempt(
            attempt,
            sampling_state,
            prefill_result=prefill_result,
        )
        tokenized_decode = self._tokenized_handoff_decode_request(attempt, prefill_result)
        await self._claim_decode_precision_sample(attempt, d_req, sampling_state, tokenized_decode=tokenized_decode)
        async with self._client_for(attempt.decode_resource) as d_client:
            if late_decode:
                # Client is now in the pool; the canceller can bind to it.
                attempt.register_decode_canceller()
            return await self._await_nonstream_decode(
                attempt,
                d_api,
                d_req,
                d_client,
                sampling_state=sampling_state,
                tokenized_decode=tokenized_decode,
            )

    async def _ensure_handoff_decode_resource(self, attempt: AttemptContext) -> bool:
        """Lazily allocate the decode leg for a handoff attempt.

        Returns True when the decode resource was allocated by this call. In that case the
        caller must register the decode canceller *after* opening the decode client, because
        the canceller can only bind once the client exists in the pool (see the callers).
        """
        if attempt.decode_resource is not None:
            return False
        start = time.perf_counter()
        adapter = self._require_adapter_for_attempt(attempt)
        d_resource = await self._prepare_attempt_resource(
            PDRole.ROLE_D,
            attempt.attempt_seq,
            required_engine_type=adapter.engine_type,
        )
        elapsed_ms = (time.perf_counter() - start) * 1000
        self.logger.info(
            "Scheduling latency stage=late_select_d elapsed_ms=%.2f instance_id=%s endpoint_id=%s req_id=%s",
            elapsed_ms,
            d_resource.instance.id,
            d_resource.endpoint.id,
            self.req_info.req_id,
        )
        attempt.decode_resource = d_resource
        try:
            adapter = self._require_adapter_for_attempt(attempt)
            decode_engine_type = getattr(attempt.decode_resource.instance, "engine_type", None)
            if not isinstance(decode_engine_type, str) or decode_engine_type.strip().lower() != adapter.engine_type:
                raise RuntimeError(f"{adapter.engine_type} handoff requires a matching decode instance")
        except Exception:
            await self._release_attempt_resource(
                d_resource,
                attempt.attempt_seq,
                WorkloadAction.RELEASE_TOKENS,
                attempt,
            )
            attempt.decode_resource = None
            raise
        return True

    async def _await_handoff_prefill(
        self,
        attempt: AttemptContext,
        p_client,
    ) -> PrefillMetadata:
        p_instance_id = attempt.prefill_resource.instance.id

        async def prefill_task():
            try:
                result = await self._request_prefill_result(attempt, p_client)
                await self._scheduler.report_cb_event(p_instance_id, "success")
                attempt.unregister_prefill_canceller()
                return result
            except asyncio.CancelledError:  # pylint: disable=try-except-raise
                raise
            except Exception as e:
                if is_cache_load_failure_signal(e):
                    classify_and_record_kv_attribution(self.req_info, cache_load_failed=True)
                if is_cb_reportable_failure(e):
                    await self._scheduler.report_cb_event(p_instance_id, "failure")
                raise

        p_task = attempt.register_prefill_task(asyncio.create_task(prefill_task()))
        return await p_task

    def _request_for_attempt(
        self,
        attempt: AttemptContext,
        role: PDRole,
        *,
        prefill_result: PrefillMetadata | None = None,
    ) -> (dict[str, Any], str):
        req, api = self._base_request_for_attempt(role)
        adapter = self._require_adapter_for_attempt(attempt)
        return self._native_request_for_attempt(
            attempt,
            role,
            adapter=adapter,
            req=req,
            api=api,
            prefill_metadata=prefill_result,
        )

    def _tokenized_handoff_prefill_request(self, attempt: AttemptContext) -> EngineRequest | None:
        if self._render_execution_mode(attempt) is RenderExecutionMode.NATIVE_FULL:
            return None
        tokenized_request = self._select_active_token_only_request(
            attempt,
            allow_streaming=True,
            require_render_client=False,
        )
        if tokenized_request is None:
            return None
        adapter = self._require_adapter_for_attempt(attempt)
        if not isinstance(adapter, VllmProtocolAdapter):
            return None
        context = self._native_leg_context(attempt, PDRole.ROLE_P, self.req_info.entry_api)
        return adapter.build_tokenized_request(
            tokenized_request.physical_prompt_token_ids,
            tokenized_request.metadata,
            EngineLegSpec(
                context=context,
                phase=EnginePhase.PREFILL,
                generation=GenerationConstraint(max_tokens=1, min_tokens=1),
                kv_transfer=KVTransferDescriptor(
                    {
                        "do_remote_decode": True,
                        "do_remote_prefill": False,
                    }
                ),
            ),
        )

    async def _decode_request_for_attempt(
        self,
        attempt: AttemptContext,
        sampling_state: dict,
        *,
        prefill_result: PrefillMetadata | None = None,
    ) -> tuple[dict[str, Any], str]:
        req, api = self._base_request_for_attempt(PDRole.ROLE_D)
        adapter = self._require_adapter_for_attempt(attempt)
        return self._native_request_for_attempt(
            attempt,
            PDRole.ROLE_D,
            adapter=adapter,
            req=req,
            api=api,
            prefill_metadata=prefill_result,
        )

    async def _claim_decode_precision_sample(
        self,
        attempt: AttemptContext,
        d_req: dict[str, Any],
        sampling_state: dict,
        *,
        tokenized_decode: EngineRequest | None,
    ) -> None:
        """Claim D-instance admission against the decode body actually dispatched.

        Token-only decode bypasses the OpenAI-shaped body, so when a tokenized
        request exists the claim injects into its body instead of the fallback
        ``d_req``; otherwise the engine would run without logprobs while the exit
        path collects them (空采).
        """
        if tokenized_decode is not None:
            await self._claim_precision_sample_tokenized(attempt.decode_resource, [tokenized_decode], sampling_state)
        else:
            await self._claim_precision_sample(attempt.decode_resource, d_req, sampling_state)

    @staticmethod
    def _select_attempt_body(
        original: dict[str, Any],
        epd_body: dict[str, Any] | None,
        role: PDRole,
        replay: bool,
    ) -> dict[str, Any]:
        if epd_body is not None and role == PDRole.ROLE_P and not replay:
            return copy.deepcopy(epd_body)
        request = original.copy() if epd_body is None else copy.deepcopy(original)
        request.pop("ec_transfer_params", None)
        return request

    def _base_request_for_attempt(self, role: PDRole) -> tuple[dict[str, Any], str]:
        api = self.req_info.entry_api
        req = self._select_attempt_body(
            self.req_info.req_data,
            getattr(self, "_epd_prefill_body", None),
            role,
            self._active_retry_plan is not None,
        )
        stream = self.req_info.req_data.get("stream", False)
        if stream and self.config.exception_config.reschedule_enabled:
            req["return_token_ids"] = True
            if self._active_retry_plan is not None:
                req, api = self.rescheduler.apply_retry_plan(
                    req,
                    self._active_retry_plan,
                    prefill=role == PDRole.ROLE_P,
                )
        return req, api

    def _pin_sglang_prefill_dp(self, adapter: PDProtocolAdapter, attempt: AttemptContext, req: dict[str, Any]) -> None:
        """Send an SGLang prefill to the DP that holds the matched prefix.

        One HTTP endpoint fronts every engine DP. ``routed_dp_rank`` is honored
        before round-robin. vLLM builds its own body and never reads this field.
        """
        if getattr(adapter, "engine_type", None) != "sglang":
            return
        resource = attempt.prefill_resource
        if resource is None or resource.instance is None or resource.endpoint is None:
            return
        ranks = getattr(self.req_info, "kv_routed_dp_rank", None)
        if not isinstance(ranks, dict):
            return
        rank = ranks.get((resource.instance.id, resource.endpoint.id))
        if not isinstance(rank, int) or isinstance(rank, bool) or rank < 0:
            return
        req["routed_dp_rank"] = rank
        self.logger.info(
            "sglang prefill routed_dp_rank=%s instance=%s endpoint=%s req_id=%s",
            rank,
            resource.instance.id,
            resource.endpoint.id,
            self.req_info.req_id,
        )

    def _native_request_for_attempt(
        self,
        attempt: AttemptContext,
        role: PDRole,
        *,
        adapter: PDProtocolAdapter,
        req: dict[str, Any],
        api: str,
        prefill_metadata: PrefillMetadata | None = None,
    ) -> tuple[dict[str, Any], str]:
        context = self._native_leg_context(attempt, role, api)
        if role == PDRole.ROLE_P:
            self._pin_sglang_prefill_dp(adapter, attempt, req)
            engine_request = adapter.build_prefill_request(req, context)
        else:
            engine_request = adapter.build_decode_request(req, context, prefill_metadata)
        if isinstance(adapter, VllmProtocolAdapter):
            self._inject_render_tokens_into_native_request(attempt, engine_request.body)
        return engine_request.body, engine_request.api

    @staticmethod
    def _native_leg_context(attempt: AttemptContext, role: PDRole, api: str) -> LegContext:
        resource = attempt.prefill_resource if role == PDRole.ROLE_P else attempt.decode_resource
        if resource is None:
            raise RuntimeError(f"Missing {role.value} resource for native engine request")
        peer_resource = attempt.decode_resource if role == PDRole.ROLE_P else attempt.prefill_resource
        return LegContext(
            engine_request_id=f"{attempt.root_request_id}#a{attempt.attempt_seq}",
            pair_id=attempt.pair_id,
            attempt_seq=attempt.attempt_seq,
            api=api,
            endpoint=UnifiedPDRouter._native_endpoint_metadata(resource),
            peer_endpoint=(
                UnifiedPDRouter._native_endpoint_metadata(peer_resource) if peer_resource is not None else None
            ),
        )

    @staticmethod
    def _native_endpoint_metadata(resource: ScheduledResource) -> EngineEndpointMetadata:
        endpoint = resource.endpoint
        return EngineEndpointMetadata(
            host=endpoint.ip,
            bootstrap_port=endpoint.bootstrap_port,
        )

    async def _forward_prefill(self, request: EngineRequest, client: httpx.AsyncClient) -> httpx.Response:
        rank = self._epd_dp_rank if self._active_retry_plan is None else None
        headers = dp_rank_headers(rank)
        args = {"extra_headers": headers} if headers else {}
        return await self.forward_request(
            request.api, request.body, client, self.config.exception_config.first_token_timeout, **args
        )

    async def _request_prefill_result(
        self,
        attempt: AttemptContext,
        p_client,
    ) -> PrefillMetadata:
        tokenized_request = self._tokenized_handoff_prefill_request(attempt)
        p_req, p_api = self._request_for_attempt(attempt, PDRole.ROLE_P)
        fallback_request = EngineRequest(api=p_api, body=p_req)

        async def send(request: EngineRequest):
            return await self._forward_prefill(request, p_client)

        def log_fallback(error: UpstreamHTTPError) -> None:
            self.logger.warning(
                "vLLM token-only Prefill is unsupported; fallback to native OpenAI Prefill req_id=%s status_code=%s",
                self.req_info.req_id,
                error.status_code,
            )

        attempt.mark_dispatched(PDRole.ROLE_P.value)
        try:
            response, used_token_only = await run_token_only_or_fallback(
                tokenized_request,
                fallback_request,
                send,
                on_unsupported=log_fallback,
                allow_fallback=can_fallback_to_native(self._render_attempt_plan(attempt)),
            )
        except UpstreamHTTPError:
            attempt.mark_completed(PDRole.ROLE_P.value)
            raise
        attempt.mark_completed(PDRole.ROLE_P.value)
        response_body = response.json()
        adapter = self._require_adapter_for_attempt(attempt)
        try:
            prefill_metadata = adapter.parse_prefill_response(response_body)
        except EngineProtocolError as error:
            error_type = UpstreamHTTPError
            if (
                self.req_info.effective_entry_api().strip("/") == "v1/messages"
                and response_body.get("kv_transfer_params") is None
            ):
                error_type = MissingMessagesPrefillKVError
            raise error_type(
                status_code=502,
                body=str(error).encode("utf-8"),
                headers={"content-type": "text/plain; charset=utf-8"},
                phase="prefill",
                synthesized=True,
            ) from error
        if prefill_metadata.usage is not None:
            self._capture_prompt_tokens_details({"usage": prefill_metadata.usage})
        if used_token_only:
            self.logger.info(
                "token-only prefill success request_id=%s prompt_length=%d stream=%s",
                self.req_info.req_id,
                len(self.req_info.token_ids or []),
                str(bool(self.req_info.req_data.get("stream", False))).lower(),
            )
        self.req_info.update_state(ReqState.PREFILL_END)
        if self._stream_commit_controller is not None:
            self._stream_commit_controller.mark_ready("prefill", attempt.attempt_seq)
        return prefill_metadata

    def _select_coordination_mode(self, attempt: AttemptContext) -> CoordinationMode:
        adapter = self._require_adapter_for_attempt(attempt)
        if adapter.coordination_mode == CoordinationMode.BOOTSTRAP:
            if attempt.decode_resource is None:
                raise RuntimeError(f"{adapter.engine_type} bootstrap requires a decode instance")
            if attempt.prefill_resource is not None:
                decode_engine_type = getattr(attempt.decode_resource.instance, "engine_type", None)
                if not isinstance(decode_engine_type, str) or decode_engine_type.strip().lower() != adapter.engine_type:
                    raise RuntimeError(
                        f"P/D engine types must match: prefill={adapter.engine_type}, decode={decode_engine_type!r}"
                    )
            return CoordinationMode.BOOTSTRAP
        # Prefer cluster detection already done in create_attempt: ALLOCATE_ONLY historically
        # dropped dispatch_capabilities, which would otherwise fall back to adapter HANDOFF.
        if self._pd_uses_trigger:
            return self._require_trigger_decode(attempt)
        resource = attempt.prefill_resource or attempt.decode_resource
        caps = list(getattr(resource.instance, "dispatch_capabilities", None) or []) if resource is not None else []
        if _TRIGGER_CAPABILITY in caps:
            return self._require_trigger_decode(attempt)
        if attempt.decode_resource is not None and attempt.prefill_resource is not None:
            decode_engine_type = getattr(attempt.decode_resource.instance, "engine_type", None)
            if not isinstance(decode_engine_type, str) or decode_engine_type.strip().lower() != adapter.engine_type:
                raise RuntimeError(
                    f"P/D engine types must match: prefill={adapter.engine_type}, decode={decode_engine_type!r}"
                )
        return adapter.coordination_mode

    def _require_trigger_decode(self, attempt: AttemptContext) -> CoordinationMode:
        if attempt.decode_resource is None:
            self.logger.error(
                "Trigger mode selected without a decode resource req_id=%s attempt=%s",
                self.req_info.req_id,
                attempt.attempt_seq,
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "Trigger P/D requires a decode instance; cluster detection and "
                    "allocated instance capabilities are inconsistent"
                ),
            )
        return CoordinationMode.TRIGGER

    async def _prepare_attempt_resource(
        self,
        role: PDRole,
        attempt_seq: int,
        *,
        required_engine_type: str | None = None,
    ) -> ScheduledResource:
        self.req_info.update_state(ReqState.P_SCHEDULING if role == PDRole.ROLE_P else ReqState.D_SCHEDULING)
        target_instance_id = None
        constraint = self.req_info.scheduling_constraint
        if constraint is not None:
            target_instance_id = constraint.target_for_role(role)
        scheduler_kwargs = {"target_instance_id": target_instance_id}
        if required_engine_type is not None:
            scheduler_kwargs["required_engine_type"] = required_engine_type
        # The failed CAS never charged D. Retry just this leg once, preserving the
        # existing P reservation, attempt number, engine and any pinned target.
        for retry in (False, True):
            try:
                result = await self._scheduler.select_and_allocate(role, self.req_info, **scheduler_kwargs)
                break
            except DecodeAllocationContention as exc:
                if retry:
                    self.req_info.update_state(ReqState.EXCEPTION)
                    self.req_info.trace_obj.set_trace_error_message(str(exc), is_meta=self.is_meta)
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
                await asyncio.sleep(_DECODE_CONTENTION_BACKOFF_S)
        if result is None:
            error_message = f"No instance available for role {role}"
            if required_engine_type is not None:
                error_message += f" with engine_type={required_engine_type}"
            self.req_info.trace_obj.set_trace_error_message(error_message, is_meta=self.is_meta)
            if required_engine_type is not None:
                self.req_info.update_state(ReqState.EXCEPTION)
                raise HTTPException(status_code=503, detail=error_message)
            raise RuntimeError(error_message)
        ins, endpoint, workload = result
        try:
            recorded = await self._request_manager.add_req_attempt_workload(
                self.req_info.req_id,
                attempt_seq,
                role,
                workload,
                instance_id=ins.id,
                endpoint_id=endpoint.id,
            )
        except BaseException as e:
            self.logger.error(
                "Workload bookkeeping interrupted after allocation; rolling back "
                "req_id=%s attempt_seq=%s role=%s instance_id=%s endpoint_id=%s error=%r",
                self.req_info.req_id,
                attempt_seq,
                role,
                ins.id,
                endpoint.id,
                e,
            )
            await self._rollback_allocated_workload(ins, endpoint, role, workload)
            raise
        if not recorded:
            await self._rollback_allocated_workload(ins, endpoint, role, workload)
            raise RuntimeError(
                f"Request {self.req_info.req_id} already allocated for attempt {attempt_seq} role {role}"
            )
        self.req_info.update_state(ReqState.P_ALLOCATED if role == PDRole.ROLE_P else ReqState.D_ALLOCATED)
        return ScheduledResource(instance=ins, endpoint=endpoint)

    async def _release_attempt(self, attempt: AttemptContext, *, wait: bool = True) -> None:
        if attempt.prefill_resource:
            await self._release_attempt_resource(
                attempt.prefill_resource,
                attempt.attempt_seq,
                WorkloadAction.RELEASE_TOKENS,
                attempt,
                wait=wait,
            )
        if attempt.decode_resource:
            await self._release_attempt_resource(
                attempt.decode_resource,
                attempt.attempt_seq,
                WorkloadAction.RELEASE_TOKENS,
                attempt,
                wait=wait,
            )

    async def _drain_pending_releases(self) -> None:
        """Unified PD runs releases as background tasks; settle them before residual reclaim."""
        await self._drain_release_tasks()

    def _submit_prefill_release_background(self, attempt: AttemptContext, action: WorkloadAction) -> None:
        if attempt.prefill_resource is None:
            return
        self._submit_release_attempt_resource_background(
            attempt.prefill_resource,
            attempt.attempt_seq,
            action,
            attempt,
        )

    async def _release_attempt_resource(
        self,
        resource: ScheduledResource,
        attempt_seq: int,
        action: WorkloadAction,
        attempt: AttemptContext | None = None,
        *,
        wait: bool = True,
    ) -> bool:
        task = self._enqueue_release_attempt_resource(resource, attempt_seq, action, attempt=attempt, wait=wait)
        if task is None:
            return False
        if not wait:
            return True
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                self._cleanup_release_task(task)

    def _submit_release_attempt_resource_background(
        self,
        resource: ScheduledResource,
        attempt_seq: int,
        action: WorkloadAction,
        attempt: AttemptContext | None = None,
    ) -> None:
        self._enqueue_release_attempt_resource(resource, attempt_seq, action, attempt=attempt, wait=False)

    def _enqueue_release_attempt_resource(
        self,
        resource: ScheduledResource,
        attempt_seq: int,
        action: WorkloadAction,
        *,
        attempt: AttemptContext | None = None,
        wait: bool,
    ) -> asyncio.Task[bool] | None:
        if attempt is not None and self._release_already_marked(attempt, PDRole(resource.instance.role), action):
            return None
        key = self._release_key(resource, attempt_seq, action)
        inflight = self._release_inflight.get(key)
        if inflight is not None:
            self.logger.debug(
                "Release workload already in-flight stage=%s req_id=%s attempt_seq=%s role=%s action=%s wait=%s",
                self._release_stage(resource, action),
                self.req_info.req_id,
                attempt_seq,
                key[2].value,
                action.value,
                wait,
            )
            return inflight
        context = self._release_task_context(resource, attempt_seq, action)
        task = asyncio.create_task(
            self._release_attempt_resource_task(resource, attempt_seq, action, attempt, task_context=context),
            name=(f"unified-pd-release-{self._release_stage(resource, action)}-{self.req_info.req_id}-a{attempt_seq}"),
        )
        self._track_release_task(task, key=key, context=context)
        self.logger.debug(
            "Release workload enqueued stage=%s instance_id=%s endpoint_id=%s role=%s action=%s req_id=%s wait=%s",
            context.stage,
            context.instance_id,
            context.endpoint_id,
            context.role.value,
            context.action.value,
            context.req_id,
            wait,
        )
        return task

    async def _release_attempt_resource_task(
        self,
        resource: ScheduledResource,
        attempt_seq: int,
        action: WorkloadAction,
        attempt: AttemptContext | None = None,
        task_context: ReleaseTaskContext | None = None,
    ) -> bool:
        try:
            if attempt is not None and self._release_already_marked(attempt, PDRole(resource.instance.role), action):
                self.logger.debug(
                    "Release workload task skipped already_released stage=%s req_id=%s attempt_seq=%s action=%s",
                    self._release_stage(resource, action),
                    self.req_info.req_id,
                    attempt_seq,
                    action.value,
                )
                return True
            item = await self._prepare_release_work_item(resource, attempt_seq, action, attempt=attempt)
            if item is None:
                self.logger.debug(
                    "Release workload task skipped no_workload_change stage=%s req_id=%s attempt_seq=%s action=%s",
                    self._release_stage(resource, action),
                    self.req_info.req_id,
                    attempt_seq,
                    action.value,
                )
                return True
            current_task = asyncio.current_task()
            record = self._release_records.get(current_task) if current_task is not None else None
            if record is not None:
                record.item = item
            ok = await self._send_release_work_item(item)
            if ok:
                # Mark released BEFORE finalize: this is the atomic commit point, so a
                # finalize_release failure below can't reopen the window for a later re-enqueue
                # to resend (and double-subtract) the same delta.
                if item.attempt is not None:
                    self._mark_released(item.attempt, item.role, item.action)
                try:
                    await self._workload_action_handler.finalize_release(self.req_info.req_id, item.role, attempt_seq)
                except Exception as exc:
                    # Scheduler already applied the release; keep the ACK as success regardless.
                    self.logger.warning(
                        "finalize_release failed after scheduler ACK req_id=%s attempt_seq=%s action=%s: %s",
                        self.req_info.req_id,
                        attempt_seq,
                        action.value,
                        exc,
                    )
            return ok
        except Exception as exc:
            self._log_release_task_result_error(None, "raised", exc, context=task_context)
            return False

    async def _prepare_release_work_item(
        self,
        resource: ScheduledResource,
        attempt_seq: int,
        action: WorkloadAction,
        *,
        attempt: AttemptContext | None = None,
    ) -> ReleaseWorkItem | None:
        workload_change, role = await self._workload_action_handler.compute_and_update(
            resource,
            self.req_info.req_id,
            action,
            self.req_info,
            attempt_seq=attempt_seq,
        )
        if workload_change is None or role is None:
            return None
        params = UpdateWorkloadParams(
            instance_id=resource.instance.id,
            endpoint_id=resource.endpoint.id,
            role=resource.instance.role,
            req_id=self.req_info.req_id,
            workload_action=action,
            workload_change=workload_change,
            # Deterministic id for log/trace correlation across retries only -- the CAS release
            # path does not dedup on it (see _mark_released in _release_attempt_resource_task).
            operation_id=(
                f"{self.req_info.req_id}:a{attempt_seq}:{resource.instance.id}:{resource.endpoint.id}:{action.value}"
            ),
        )
        return ReleaseWorkItem(
            stage=self._release_stage(resource, action),
            params=params,
            attempt_seq=attempt_seq,
            role=role,
            action=action,
            attempt=attempt,
        )

    def _track_release_task(
        self,
        task: asyncio.Task[bool],
        *,
        key: ReleaseKey,
        context: ReleaseTaskContext,
    ) -> None:
        self._release_inflight[key] = task
        self._release_records[task] = _ReleaseTaskRecord(key=key, context=context)

    def _cleanup_release_task(self, task: asyncio.Task[bool]) -> ReleaseWorkItem | None:
        record = self._release_records.pop(task, None)
        key = record.key if record is not None else None
        if key is not None and self._release_inflight.get(key) is task:
            self._release_inflight.pop(key, None)
        return record.item if record is not None else None

    def _release_task_context(
        self,
        resource: ScheduledResource,
        attempt_seq: int,
        action: WorkloadAction,
    ) -> ReleaseTaskContext:
        return ReleaseTaskContext(
            stage=self._release_stage(resource, action),
            req_id=self.req_info.req_id,
            attempt_seq=attempt_seq,
            instance_id=resource.instance.id,
            endpoint_id=resource.endpoint.id,
            role=PDRole(resource.instance.role),
            action=action,
        )

    async def _send_release_work_item(self, item: ReleaseWorkItem) -> bool:
        start = time.perf_counter()
        attempts = self._RELEASE_RPC_ATTEMPTS
        last_timeout = False
        retries_done = 0
        for retry in range(attempts):
            if retry > 0:
                retries_done += 1
            try:
                ok = await self._scheduler.update_workload(item.params)
                last_timeout = False
            except asyncio.CancelledError:
                get_request_lifecycle_metrics().record_resource_release(
                    item.role, "failed", time.perf_counter() - start, retries=retries_done
                )
                self.logger.warning(
                    "Release workload task cancelled stage=%s req_id=%s role=%s action=%s retry=%d",
                    item.stage,
                    item.params.req_id,
                    item.role.value,
                    item.action.value,
                    retry,
                )
                raise
            except TimeoutError as exc:
                ok = False
                last_timeout = True
                self.logger.warning(
                    "Release workload RPC timed out stage=%s req_id=%s role=%s action=%s retry=%d error=%s",
                    item.stage,
                    item.params.req_id,
                    item.role.value,
                    item.action.value,
                    retry,
                    exc,
                )
            except Exception as exc:
                ok = False
                last_timeout = isinstance(exc, (TimeoutError, httpx.TimeoutException))
                self.logger.warning(
                    "Release workload RPC raised stage=%s req_id=%s role=%s action=%s retry=%d error=%s",
                    item.stage,
                    item.params.req_id,
                    item.role.value,
                    item.action.value,
                    retry,
                    exc,
                )
            if ok:
                # NOTE: the release is NOT marked here. The mark happens in the caller only after
                # finalize_release removed the local ledger record, so a finalize failure leaves
                # the release unmarked and a later re-enqueue can recompute and finalize it.
                elapsed_s = time.perf_counter() - start
                elapsed_ms = elapsed_s * 1000
                get_request_lifecycle_metrics().record_resource_release(
                    item.role, "success", elapsed_s, retries=retries_done
                )
                self.logger.info(
                    "Release workload succeeded stage=%s elapsed_ms=%.2f instance_id=%s endpoint_id=%s role=%s action=%s retry=%d",
                    item.stage,
                    elapsed_ms,
                    item.params.instance_id,
                    item.params.endpoint_id,
                    item.role.value,
                    item.action.value,
                    retry,
                )
                return True
            if retry < attempts - 1:
                await asyncio.sleep(self._RELEASE_RPC_BACKOFF_BASE_S * (retry + 1))
        elapsed_s = time.perf_counter() - start
        elapsed_ms = elapsed_s * 1000
        get_request_lifecycle_metrics().record_resource_release(
            item.role,
            "timeout" if last_timeout else "failed",
            elapsed_s,
            retries=retries_done,
        )
        self.logger.error(
            "Release workload failed stage=%s elapsed_ms=%.2f instance_id=%s endpoint_id=%s role=%s action=%s req_id=%s",
            item.stage,
            elapsed_ms,
            item.params.instance_id,
            item.params.endpoint_id,
            item.role.value,
            item.action.value,
            item.params.req_id,
        )
        return False

    async def _drain_release_tasks(self) -> None:
        while self._release_records:
            tasks = list(self._release_records)
            gather_task = asyncio.gather(*tasks, return_exceptions=True)
            try:
                results = await asyncio.shield(gather_task)
            except asyncio.CancelledError:
                # The shielded gather keeps running. Finalize it from a callback so a repeated
                # cancellation of this drain coroutine cannot cancel the gather or leak records.
                self._finalize_release_gather_when_done(tasks, gather_task)
                raise
            self._handle_release_task_results(tasks, results)

    def _finalize_release_gather_when_done(
        self,
        tasks: list[asyncio.Task[bool]],
        gather_task: asyncio.Future,
    ) -> None:
        if gather_task.done():
            self._finalize_release_gather(tasks, gather_task)
            return
        gather_task.add_done_callback(
            lambda done_task, release_tasks=tasks: self._finalize_release_gather(release_tasks, done_task)
        )

    def _finalize_release_gather(self, tasks: list[asyncio.Task[bool]], gather_task: asyncio.Future) -> None:
        try:
            results = gather_task.result()
        except asyncio.CancelledError as exc:
            self.logger.warning(
                "Release drain gather cancelled before background tasks settled req_id=%s pending=%d",
                self.req_info.req_id,
                len(tasks),
            )
            self._handle_release_task_results(tasks, [exc for _ in tasks])
        except BaseException as exc:
            self.logger.error(
                "Release drain gather failed req_id=%s pending=%d error=%s",
                self.req_info.req_id,
                len(tasks),
                exc,
            )
            self._handle_release_task_results(tasks, [exc for _ in tasks])
        else:
            self._handle_release_task_results(tasks, results)

    def _handle_release_task_results(self, tasks: list[asyncio.Task[bool]], results: list[Any]) -> None:
        for task, result in zip(tasks, results, strict=False):
            record = self._release_records.get(task)
            if record is None:
                continue
            item = record.item if record is not None else None
            context = record.context if record is not None else None
            if isinstance(result, asyncio.CancelledError):
                self._log_release_task_result_error(item, "cancelled", result, context=context)
            elif isinstance(result, BaseException):
                self._log_release_task_result_error(item, "raised", result, context=context)
            elif result is False:
                self._log_release_task_result_error(item, "failed", context=context)
            self._cleanup_release_task(task)

    def _log_release_task_result_error(
        self,
        item: ReleaseWorkItem | None,
        status: str,
        error: BaseException | None = None,
        *,
        context: ReleaseTaskContext | None = None,
    ) -> None:
        if item is None:
            if context is not None:
                self.logger.error(
                    "Release workload background task %s stage=%s req_id=%s attempt_seq=%s instance_id=%s "
                    "endpoint_id=%s role=%s action=%s error=%s",
                    status,
                    context.stage,
                    context.req_id,
                    context.attempt_seq,
                    context.instance_id,
                    context.endpoint_id,
                    context.role.value,
                    context.action.value,
                    error,
                )
                return
            self.logger.error(
                "Release workload background task %s req_id=%s error=%s",
                status,
                self.req_info.req_id,
                error,
            )
            return
        self.logger.error(
            "Release workload background task %s stage=%s req_id=%s attempt_seq=%s instance_id=%s endpoint_id=%s "
            "role=%s action=%s error=%s",
            status,
            item.stage,
            item.params.req_id,
            item.attempt_seq,
            item.params.instance_id,
            item.params.endpoint_id,
            item.role.value,
            item.action.value,
            error,
        )

    def _release_key(self, resource: ScheduledResource, attempt_seq: int, action: WorkloadAction) -> ReleaseKey:
        return (
            self.req_info.req_id,
            attempt_seq,
            PDRole(resource.instance.role),
            action,
        )

    @staticmethod
    def _release_stage(resource: ScheduledResource, action: WorkloadAction) -> str:
        role = PDRole(resource.instance.role)
        if role == PDRole.ROLE_P and action == WorkloadAction.RELEASE_TOKENS:
            return "release_p_tokens"
        if role == PDRole.ROLE_D and action == WorkloadAction.RELEASE_TOKENS:
            return "release_d_tokens"
        return f"release_{role.value}_{action.value.lower()}"

    async def _stop_attempt(self, attempt: AttemptContext | None, reason: AttemptStopReason) -> None:
        if attempt is None:
            return
        async with attempt.stop_lock:
            attempt.unregister_canceller()
            if attempt.state in (AttemptState.DONE, AttemptState.STOPPED):
                return

            attempt.stop()
            await self._abort_native_attempt(attempt)
            await attempt.cancel(reason.value)
            await self._release_attempt(attempt, wait=False)
            try:
                await self._drain_release_tasks()
            except asyncio.CancelledError:
                self.logger.warning(
                    "Unified PD stop cancelled while draining release tasks req_id=%s attempt=%s reason=%s",
                    self.req_info.req_id,
                    attempt.attempt_seq,
                    reason.value,
                )
            attempt.transition(AttemptState.STOPPED)

    async def _abort_native_attempt(self, attempt: AttemptContext) -> None:
        """Best-effort native cancellation; failures never mask the original stop reason."""
        try:
            adapter = self._require_adapter_for_attempt(attempt)
        except Exception:
            return
        aborts = []
        for role, resource in (
            (PDRole.ROLE_P, attempt.prefill_resource),
            (PDRole.ROLE_D, attempt.decode_resource),
        ):
            if resource is None or not attempt.needs_abort(role.value):
                continue
            context = self._native_leg_context(attempt, role, self.req_info.entry_api)
            abort_request = adapter.build_abort_request(context)
            if abort_request is not None:
                aborts.append(self._send_native_abort(resource, abort_request))
        if aborts:
            await asyncio.gather(*aborts)

    async def _send_native_abort(self, resource: ScheduledResource, request: EngineRequest) -> None:
        try:
            async with self._client_for(resource) as client:
                timeout = min(float(self.config.exception_config.first_token_timeout), 1.0)
                response = await asyncio.wait_for(
                    client.post(
                        f"/{request.api}",
                        json=request.body,
                        timeout=timeout,
                    ),
                    timeout=timeout,
                )
                if response.status_code >= 400:
                    self.logger.warning(
                        "Native abort rejected engine=%s instance_id=%s endpoint_id=%s status=%s",
                        resource.instance.engine_type,
                        resource.instance.id,
                        resource.endpoint.id,
                        response.status_code,
                    )
        except Exception as err:
            self.logger.warning(
                "Native abort failed engine=%s instance_id=%s endpoint_id=%s error=%s",
                resource.instance.engine_type,
                resource.instance.id,
                resource.endpoint.id,
                err,
            )

    def _client_for(self, resource: ScheduledResource):
        if resource is None:
            raise RuntimeError("Scheduled resource is missing")
        return self._manage_client_context(resource)

    @staticmethod
    def _release_already_marked(attempt: AttemptContext, role: PDRole, action: WorkloadAction) -> bool:
        flags = attempt.release_flags
        if role == PDRole.ROLE_P and action == WorkloadAction.RELEASE_TOKENS:
            return flags.prefill_tokens
        if role == PDRole.ROLE_D and action == WorkloadAction.RELEASE_TOKENS:
            return flags.decode_tokens
        return False

    @staticmethod
    def _mark_released(attempt: AttemptContext, role: PDRole, action: WorkloadAction) -> None:
        flags = attempt.release_flags
        if role == PDRole.ROLE_P and action == WorkloadAction.RELEASE_TOKENS:
            flags.prefill_tokens = True
        elif role == PDRole.ROLE_D and action == WorkloadAction.RELEASE_TOKENS:
            flags.decode_tokens = True

    # ------------------------------------------------------------------
    # Precision sampling helpers
    # ------------------------------------------------------------------

    async def _maybe_submit_sample(self, attempt: AttemptContext, sampling_state: dict) -> None:
        self.logger.debug(
            "_maybe_submit_sample entry: enabled=%s mgr_ok=%s",
            sampling_state["enabled"],
            self._sampling_manager is not None,
        )
        if not sampling_state["enabled"] or self._sampling_manager is None:
            return
        if not attempt.prefill_resource or not attempt.decode_resource:
            return
        info = sampling_state["info"]
        info.setdefault("cached_output_token_ids", [])
        info.setdefault("cached_prompt_token_ids", self.req_info.token_ids)
        p_id = attempt.prefill_resource.instance.id
        d_id = attempt.decode_resource.instance.id
        await self._submit_token_sample(p_id, d_id, info, attempt.decode_resource)

    @staticmethod
    async def _cancel_task_quietly(task: asyncio.Task | None) -> None:
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    # Circuit breaker reporting helpers
    # ------------------------------------------------------------------
