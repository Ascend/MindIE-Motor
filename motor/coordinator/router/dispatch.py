# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

#
# MindIE is licensed under both the Mulan PSL v2 and the Apache License, Version 2.0.
# You may choose to use this software under the terms of either license.
#
# ---------------------------------------------------------------------------
# Mulan PSL v2:
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
#
# Apache License, Version 2.0:
# You may obtain a copy of the License at:
#         http://www.apache.org/licenses/LICENSE-2.0
# ---------------------------------------------------------------------------
#
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the respective licenses for more details.

import asyncio
import os
import string
import time
import uuid
from functools import wraps

import httpx
from fastapi import HTTPException, Request, status
from fastapi.responses import Response

from motor.config.coordinator import CoordinatorConfig
from motor.common.resources.instance import PDRole
from motor.coordinator.models.constants import OpenAIField
from motor.coordinator.models.cache_identity import resolve_request_cache_identity
from motor.coordinator.models.request import RequestInfo, ReqState
from motor.coordinator.render.api_spec import get_render_api_spec
from motor.coordinator.render.image_obfuscation_service import ImageObfuscationError
from motor.coordinator.render.obfuscation_library import is_obfuscation_enabled
from motor.coordinator.render.token_obfuscation_service import TokenObfuscationError
from motor.coordinator.tracer.tracing import TracerManager
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.domain.agent_hint import (
    apply_session_control_autofill,
    parse_agent_hint,
    ensure_minimum_messages_for_session_edits,
)
from motor.coordinator.domain.agent_hint import apply_strict_priority_trust
from motor.coordinator.domain.agent_hint_wire import (
    apply_spec_cache_control_to_engine_body,
)
from motor.coordinator.router.adapters.pd_protocol import trim_vllm_engine_request_id
from motor.coordinator.router.dispatch_session import AttemptContext
from motor.coordinator.router.token_only import parse_token_only_request_id
from motor.coordinator.router.strategies.base import BaseRouter
from motor.coordinator.router.stream_response import CommitAwareStreamingResponse
from motor.coordinator.domain.routing_availability import evaluate_routing_availability
from motor.coordinator.router.strategies.pd_hybrid import PDHybridRouter
from motor.coordinator.router.strategies.unified_pd import UnifiedPDRouter
from motor.coordinator.scheduler.policy.kv_cache_affinity import adapt_context_budget
from motor.coordinator.router.upstream_error import (
    UpstreamHTTPError,
    render_transport_error,
    render_upstream_error,
)
from motor.common.http.security_utils import (
    sanitize_error_message,
    filter_sensitive_headers,
    build_safe_body_structure,
    validate_and_sanitize_path,
)
from motor.common.logger import get_logger
import motor.common.utils.error as cancel_error
from motor.common.utils.error import RequestCancelledError
from motor.coordinator.metrics.request_lifecycle_metrics import (
    get_tracker_from_request,
)
from motor.coordinator.scheduler.runtime.scheduling_obs_metrics import (
    get_scheduling_obs_metrics,
)

logger = get_logger(__name__)

_TRACEPARENT_TRACE_ID_INDEX = 1
_TRACE_ID_LENGTH = 32
_ZERO_TRACE_ID = "0" * _TRACE_ID_LENGTH


def _is_valid_trace_id(trace_id: str) -> bool:
    return (
        len(trace_id) == _TRACE_ID_LENGTH
        and trace_id != _ZERO_TRACE_ID
        and all(char in string.hexdigits for char in trace_id)
    )


def _extract_trace_id_from_traceparent(traceparent: str | None) -> str:
    if not traceparent:
        return ""
    parts = traceparent.strip().split("-")
    if len(parts) < 4:
        logger.warning("Invalid traceparent header format, fallback to request id generation")
        return ""
    trace_id = parts[_TRACEPARENT_TRACE_ID_INDEX].lower()
    if not _is_valid_trace_id(trace_id):
        logger.warning("Invalid trace id in traceparent header, fallback to request id generation")
        return ""
    return trace_id


def _append_unique_request_id_suffix(upstream_id: str) -> str:
    # Upstream ids are useful for correlation, but they can be reused across requests
    # or supplied by untrusted clients. Keep them as a prefix and append a short
    # local suffix so Motor's internal request id remains unique.
    return f"{upstream_id}-{uuid.uuid4().hex[:8]}"


# Resolve request id from traceparent or x-request-id header, or generate a new one
# so we can ensure that the request id is unique and can be used to track the request
async def _resolve_request_id(raw_request: Request, request_manager: RequestManager) -> str:
    trace_id = _extract_trace_id_from_traceparent(raw_request.headers.get("traceparent"))
    if trace_id:
        return _append_unique_request_id_suffix(trace_id)

    request_id = (raw_request.headers.get("x-request-id") or "").strip()
    if request_id:
        return _append_unique_request_id_suffix(request_id)

    return await request_manager.generate_request_id()


async def listen_for_disconnect(request: Request) -> None:
    """Returns if a disconnect message is received"""
    while True:
        message = await request.receive()
        if isinstance(message, dict) and message.get("type") == "http.disconnect":
            break


async def _cancel_tasks_and_wait(*tasks: asyncio.Task, reason: str = "") -> None:
    """Cancel given tasks and await them to avoid pending-task warnings."""
    for t in tasks:
        if not t.done():
            t.cancel(msg=reason)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def with_cancellation(handler_func):
    """
    Decorator: cancel the handler when the client disconnects.

    Runs the handler and listen_for_disconnect(request) concurrently; when one
    finishes, the other is cancelled. If the handler finishes first, its return
    value is returned; if the client disconnects first, raises HTTP 499.
    """

    @wraps(handler_func)
    async def wrapper(*args, **kwargs):
        request = args[0] if args else kwargs["raw_request"]
        handler_task = asyncio.create_task(handler_func(*args, **kwargs))
        disconnect_task = asyncio.create_task(listen_for_disconnect(request))

        try:
            done, pending = await asyncio.wait(
                [handler_task, disconnect_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if handler_task in done:
                await _cancel_tasks_and_wait(*pending)
                return handler_task.result()
            else:
                tracker = get_tracker_from_request(request)
                if tracker is not None:
                    tracker.set_terminal_hint("client_disconnect")
                await _cancel_tasks_and_wait(*pending, reason=cancel_error.CLIENT_DISCONNECT)
                logger.info("Client disconnected; cancelling in-flight request with HTTP 499")
                raise HTTPException(
                    status_code=499,
                    detail=sanitize_error_message(cancel_error.CLIENT_DISCONNECT),
                )
        except HTTPException:
            raise
        except (Exception, asyncio.CancelledError):
            await _cancel_tasks_and_wait(handler_task, disconnect_task, reason=cancel_error.DISPATCH_ABORT)
            raise

    return wrapper


def _attach_hint_block_offsets(req_info: RequestInfo, request_json: dict) -> None:
    """Translate message indices to block coordinates for legacy manage requests.

    ``attach_block_offsets`` used to be reachable only through the
    kv_cache_affinity policy, so a ``manage_request`` routed by load_balance
    reached the engine without ``block_start/block_end``. The same translation
    is also required for ordinary requests that carry a ``cache_control``
    declaration (whole-context TTL / pin). Best-effort: a missing tokenizer only
    leaves ``target="messages"`` edits without coordinates (the engine rejects
    them, and KVC logs the reason).
    """
    try:
        from motor.coordinator.domain.block_offset_translator import (
            attach_block_offsets,
        )
        from motor.coordinator.scheduler.policy.kv_cache_affinity import (
            TokenizerManager,
        )

        tokenizer = getattr(TokenizerManager(), "tokenizer", None)
        attach_block_offsets(
            req_info,
            request_json.get(OpenAIField.MESSAGES),
            request_json.get(OpenAIField.TOOLS),
            tokenizer=tokenizer,
        )
        # Mark the hint as translated so the scheduling policy does not tokenize
        # and rebuild the same offset table again on the request path. Skip the
        # marker when no tokenizer was available: the policy can still lazy-load
        # one, and marking here would suppress that retry.
        if tokenizer is not None:
            req_info._hint_block_offsets_attached = True
    except Exception as e:  # noqa: BLE001 — management translation must not fail the request
        logger.warning("manage-request block offset translation failed, skipping: %s", e)


def _apply_routing_decision_side_effects(decision, req_info: RequestInfo | None, started_at: float) -> None:
    """Log, trace, and count a routing decision. Readiness probes must not call this."""
    emit_warning = decision.warning is not None and (req_info is not None or not decision.warning_requires_request)
    if emit_warning:
        logger.warning("%s", decision.warning)
    if req_info is not None and decision.trace_message:
        req_info.trace_obj.set_trace_error_message(decision.trace_message)
        if decision.route_degradation:
            req_info.trace_obj.route_degradation = decision.route_degradation
    emit_degradation = decision.degradation_reason is not None and (
        req_info is not None or not decision.degradation_requires_request
    )
    if emit_degradation:
        get_scheduling_obs_metrics().record_degradation(
            PDRole.ROLE_D if decision.degradation_reason == "pd_to_decode_colocation" else PDRole.ROLE_U,
            decision.degradation_reason,
            time.perf_counter() - started_at,
        )


async def select_router_class(
    scheduler,
    req_info: RequestInfo | None = None,
    config: CoordinatorConfig | None = None,
) -> type["BaseRouter"]:
    """Select the router implementation from the live instance topology.

    Routing is derived from the live roles and circuit-breaker state. Native protocol
    selection happens inside UnifiedPDRouter from the selected instance engine_type.
    Shared by user traffic and the internal precision probe so both route identically.
    Readiness and inference availability use the same evaluate_routing_availability result.

    Raises HTTPException(503) when no routable topology is available.
    """
    started_at = time.perf_counter()
    decision = await evaluate_routing_availability(scheduler, config)
    _apply_routing_decision_side_effects(decision, req_info, started_at)
    if decision.router_name == "unified_pd":
        return UnifiedPDRouter
    if decision.router_name == "hybrid":
        return PDHybridRouter
    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=decision.detail)


@with_cancellation
async def handle_request(
    raw_request: Request,
    config: CoordinatorConfig,
    scheduler=None,
    *,
    request_manager: RequestManager,
    request_json: dict | None = None,
) -> Response:
    """Handle incoming requests and route them to appropriate router implementation

    Args:
        raw_request: The incoming FastAPI request object
        request_manager: RequestManager instance (required, injected by InferenceServer)
        request_json: Body already parsed by the API ingress, when available

    Returns:
        Response: The response from the selected router implementation (stream, non-stream, or error)

    Raises:
        HTTPException: If request body is empty or request fail
    """

    tracker = get_tracker_from_request(raw_request)
    if tracker is not None:
        tracker.mark_admitted()
        tracker.enter_queue()

    req_info = await __create_request_info(
        raw_request,
        request_manager,
        request_json=request_json,
        config=config,
    )
    if tracker is not None:
        req_info._lifecycle_tracker = tracker

    if TracerManager().contains_trace_headers(raw_request.headers):
        req_info.trace_obj.parent_context = TracerManager().extract_trace_context(raw_request.headers)

    if scheduler is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Scheduler (SchedulingFacade) is required and must be injected by the server",
        )

    tokenization_service = getattr(raw_request.app.state, "tokenization_service", None)
    obfuscation_service = getattr(raw_request.app.state, "token_obfuscation_service", None)
    image_obfuscation_service = getattr(raw_request.app.state, "image_obfuscation_service", None)
    req_info._token_obfuscation_service = obfuscation_service
    if is_obfuscation_enabled(obfuscation_service, image_obfuscation_service):
        # Obfuscation requires the complete token-only/Derender contract.
        spec = get_render_api_spec(req_info.effective_entry_api())
        if spec is None or not spec.supports_derender:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail=(
                    "Token-obfuscated inference does not support "
                    f"{req_info.effective_entry_api()}; use /v1/chat/completions or /v1/completions"
                ),
            )
    tokenized_requests = None
    if tokenization_service is not None:
        try:
            tokenized_requests = await tokenization_service.tokenize(
                req_info.req_id,
                req_info.api,
                req_info.req_data,
            )
        except TokenObfuscationError as error:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(error)) from error
        except ImageObfuscationError as error:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(error)) from error
        if tokenized_requests is not None:
            req_info.tokenized_requests = list(tokenized_requests)
            longest_prompt = max(tokenized_requests, key=lambda item: len(item.prompt_token_ids))
            req_info.token_ids = list(longest_prompt.prompt_token_ids)
            req_info.engine_token_ids = list(longest_prompt.physical_prompt_token_ids)

    adapt_context_budget(req_info, config)
    if tokenized_requests is not None:
        tokenization_service.sync_sampling_params(req_info.req_data, tokenized_requests)

    router_impl_class = await select_router_class(scheduler, req_info=req_info, config=config)

    sampling_manager = getattr(raw_request.app.state, "sampling_manager", None)
    router_impl = router_impl_class(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
        sampling_manager=sampling_manager,
    )
    set_render_client = getattr(router_impl, "set_render_client", None)
    if callable(set_render_client):
        set_render_client(tokenization_service.render_client if tokenization_service is not None else None)

    try:
        response = await router_impl.handle_request()
    except UpstreamHTTPError as e:
        if tracker is not None:
            tracker.set_terminal_hint("timeout" if e.status_code in (408, 504) else "failed")
        req_info.trace_obj.set_trace_error_message(f"Proxy endpoint {req_info.api} failed: {e}")
        logger.warning(
            "Upstream inference request failed api=%s status_code=%s phase=%s",
            req_info.api,
            e.status_code,
            e.phase,
        )
        return render_upstream_error(e)
    except httpx.RequestError as e:
        if tracker is not None:
            tracker.set_terminal_hint("timeout" if isinstance(e, httpx.TimeoutException) else "failed")
        req_info.trace_obj.set_trace_error_message(f"Proxy endpoint {req_info.api} failed: {e}")
        logger.warning("Upstream inference transport failed api=%s error=%s", req_info.api, e)
        return render_transport_error(e)
    except RequestCancelledError as e:
        if tracker is not None:
            if e.reason == cancel_error.CLIENT_DISCONNECT:
                tracker.set_terminal_hint("client_disconnect")
            elif e.reason == cancel_error.INFER_TIMEOUT:
                tracker.set_terminal_hint("timeout")
            else:
                tracker.set_terminal_hint("cancelled")
        req_info.trace_obj.set_trace_error_message(str(e))
        logger.debug(
            "Request cancelled api=%s req_id=%s reason=%s",
            req_info.api,
            req_info.req_id,
            e.reason,
        )
        safe_error_msg = sanitize_error_message(str(e))
        # Client disconnect is not a server fault (nginx-style 499).
        if e.reason == cancel_error.CLIENT_DISCONNECT:
            raise HTTPException(status_code=499, detail=safe_error_msg) from e
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=safe_error_msg) from e
    except HTTPException as e:
        if tracker is not None:
            if e.status_code == 499:
                tracker.set_terminal_hint("client_disconnect")
            elif e.status_code in (408, 504):
                tracker.set_terminal_hint("timeout")
            else:
                tracker.set_terminal_hint("failed")
        req_info.trace_obj.set_trace_error_message(f"Proxy endpoint {req_info.api} failed: {e}")
        logger.error(
            f"Error occurred in proxy server endpoint: {req_info.api}, error: {str(e)}",
            exc_info=True,
        )
        raise
    except Exception as e:
        if tracker is not None:
            tracker.set_terminal_hint("timeout" if isinstance(e, TimeoutError) else "failed")
        req_info.trace_obj.set_trace_error_message(f"Proxy endpoint {req_info.api} failed: {e}")
        logger.error(
            f"Error occurred in proxy server endpoint: {req_info.api}, error: {str(e)}",
            exc_info=True,
        )
        safe_error_msg = sanitize_error_message(str(e))
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=safe_error_msg) from e

    # Normalized AgentHint carries session lifecycle state in-band. Commit the
    # accepted intent only after dispatch succeeds (and, for streaming, only
    # after the commit barrier has crossed the visible-response boundary), so
    # routing uses the old pin and failed requests do not pollute lifecycle state.
    if getattr(response, "status_code", status.HTTP_500_INTERNAL_SERVER_ERROR) < 400:
        lifecycle_hook = getattr(raw_request.app.state, "agent_hint_lifecycle_hook", None)
        if callable(lifecycle_hook):

            async def _run_lifecycle_hook() -> None:
                try:
                    await lifecycle_hook(req_info.agent_hint_info)
                except Exception as e:  # noqa: BLE001 — lifecycle must not fail inference
                    agent_hint_info = getattr(req_info, "agent_hint_info", None)
                    logger.warning(
                        "agent hint lifecycle hook failed: req_id=%s session_id=%s error=%s",
                        getattr(req_info, "req_id", None),
                        getattr(agent_hint_info, "session_id", None),
                        e,
                        exc_info=True,
                    )

            if isinstance(response, CommitAwareStreamingResponse):
                response.set_on_committed(_run_lifecycle_hook)
            else:
                await _run_lifecycle_hook()
    return response


def _parse_trigger_attempt_seq(raw_request: Request) -> int:
    raw_value = raw_request.query_params.get("attempt")
    if raw_value is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing attempt query parameter",
        )
    try:
        return int(raw_value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid attempt query parameter",
        ) from exc


@with_cancellation
async def handle_metaserver_request(
    raw_request: Request,
    config: CoordinatorConfig,
    scheduler=None,
    *,
    request_manager: RequestManager,
) -> dict:
    """Handle Decode-side layerwise callback and forward Prefill to a scheduled P instance."""
    try:
        body = await raw_request.json()
    except Exception as e:
        logger.warning("Metaserver JSON parse failed: %s", e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON format") from e
    if not isinstance(body, dict) or not body:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty request json")

    engine_request_id = trim_vllm_engine_request_id(str(body.get("request_id") or ""))
    request_id, id_attempt_seq, generation, prompt_index = parse_token_only_request_id(engine_request_id)
    if not request_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing request_id")
    req_info = await request_manager.get_req_info(request_id)
    if req_info is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Request ID {request_id} not found",
        )

    attempt_seq = _parse_trigger_attempt_seq(raw_request)
    attempt = req_info._trigger_attempt
    if not isinstance(attempt, AttemptContext):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trigger attempt not found")
    if attempt.attempt_seq != attempt_seq:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Stale trigger attempt callback",
        )
    if id_attempt_seq is not None and id_attempt_seq != attempt_seq:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Stale trigger attempt callback",
        )
    plan = attempt.render_plan
    if generation is not None and (plan is None or generation != plan.generation):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Stale trigger generation callback",
        )
    if plan is None:
        if prompt_index is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Invalid trigger prompt callback",
            )
    else:
        if prompt_index is None or not 0 <= prompt_index < len(plan.prompts):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Invalid trigger prompt callback",
            )
        if engine_request_id != plan.prompts[prompt_index].engine_request_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Invalid trigger prompt callback",
            )

    if scheduler is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Scheduler (SchedulingFacade) is required and must be injected by the server",
        )

    router_impl = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )
    try:
        return await router_impl.handle_metaserver_request(body, prompt_index=prompt_index)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error occurred in metaserver endpoint: %s", e, exc_info=True)
        safe_error_msg = sanitize_error_message(str(e))
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=safe_error_msg) from e


async def __create_request_info(
    raw_request: Request,
    request_manager: RequestManager,
    request_json: dict | None = None,
    config: CoordinatorConfig | None = None,
) -> RequestInfo:
    request_body = await raw_request.body()
    if not request_body:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty request body")

    if request_json is None:
        try:
            request_json = await raw_request.json()
        except Exception as e:
            logger.warning("JSON parse failed: %s", e)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON format") from e

    if not request_json:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty request json")
    filtered_headers = filter_sensitive_headers(raw_request.headers)
    filtered_body = build_safe_body_structure(request_json)
    logger.debug("Got request headers: %s, body: %s", filtered_headers, filtered_body)
    req_id = await _resolve_request_id(raw_request, request_manager)
    req_len = len(request_body)
    api = validate_and_sanitize_path(raw_request.url.path)

    client_expects_token_ids = bool(request_json.get("return_token_ids", False))
    client_expects_chat_shape = OpenAIField.MESSAGES in request_json

    # The normalized protocol is body-only. Derive session edits from body
    # session.state, then copy the body so the engine view can receive a
    # translated cache_control without mutating the parse view.
    apply_session_control_autofill(request_json)
    req_data = request_json.copy()
    cache_identity = None
    if config is not None and config.scheduler_config.kv_conductor_config.identity_mode == "v1":
        try:
            cache_identity = resolve_request_cache_identity(req_data, config.request_model_map)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid cache identity fields",
            ) from exc
    # The engine view gets a private agent_hint dict: the canonical body
    # cache_control is translated for the engine here, while request_json keeps
    # the parsed hint for parse_agent_hint.
    if isinstance(req_data.get("agent_hint"), dict):
        req_data["agent_hint"] = dict(req_data["agent_hint"])
    apply_spec_cache_control_to_engine_body(req_data)
    ensure_minimum_messages_for_session_edits(request_json, req_data, api=api)
    agent_hint_info = parse_agent_hint(
        request_json,
        headers=dict(raw_request.headers),
        request_path=api,
    )
    # WP-E2: entry trust gate — strip untrusted strict_priority before any
    # consumer can see it (anti-forgery; enabled-off means always stripped).
    apply_strict_priority_trust(
        agent_hint_info,
        dict(raw_request.headers),
        getattr(config, "strict_priority_config", None),
    )
    req_info = RequestInfo(
        req_id=req_id,
        req_data=req_data,
        cache_identity=cache_identity,
        api=api,
        req_len=req_len,
        entry_api=api,
        client_expects_token_ids=client_expects_token_ids,
        client_expects_chat_shape=client_expects_chat_shape,
        agent_hint_info=agent_hint_info,
    )
    if agent_hint_info.session_id is not None:
        logger.debug(
            "session identity resolved req_id=%s session_id=%s parent_session_id=%s session_source=%s",
            req_id,
            agent_hint_info.session_id,
            agent_hint_info.parent_session_id,
            agent_hint_info.session_source,
        )
    context_management = getattr(agent_hint_info, "context_management", None)
    manage_request = context_management is not None and bool(getattr(context_management, "manage_request", False))
    cache_control = getattr(agent_hint_info, "cache_control", None)
    if manage_request or cache_control is not None:
        # Tokenizing a long prompt is CPU-bound; keep it off the event loop.
        await asyncio.to_thread(_attach_hint_block_offsets, req_info, request_json)
    # Motor-side affinity can consume hints while the engine keeps its normal
    # prefix cache (no session block pinning). Manage requests must keep the
    # hint or the engine cannot resolve the target session.
    if not manage_request and os.getenv("MOTOR_ENGINE_AGENT_HINT", "1").strip() == "0":
        req_info.req_data.pop("agent_hint", None)
    logger.info(
        "Scheduling metric stage=request_arrive req_id=%s unix_ts=%.6f",
        req_info.req_id,
        req_info.status[ReqState.ARRIVE],
    )
    return req_info
