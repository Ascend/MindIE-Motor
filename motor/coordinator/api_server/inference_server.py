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
Inference plane: Worker subprocess only; provides /v1/completions, /v1/chat/completions,
/v1/responses, /v1/messages, /v1/messages/count_tokens, /v1/models, etc.
Dedicated per-worker metaserver (POST /v1/metaserver) is served on worker_metaserver_port
when inference_workers_config.worker_metaserver_base_port > 0.
"""

import asyncio
import os
from contextlib import asynccontextmanager
from typing import Any

import msgspec
from anyio import fail_after
from anyio.lowlevel import checkpoint_if_cancelled
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import TypeAdapter, ValidationError

from motor.common.http.http_client import HTTPClientPool
from motor.common.http.key_encryption import verify_api_key_against_valid_keys
from motor.common.logger import get_logger
from motor.common.resources.instance import PDRole
from motor.config.coordinator import CoordinatorConfig, RateLimitConfig
from motor.coordinator.api_server.app_builder import AppBuilder
from motor.coordinator.api_server.base_server import BaseCoordinatorServer
from motor.coordinator.api_server.count_tokens import (
    COUNT_TOKENS_PATH,
    CountTokensProxy,
)
from motor.coordinator.domain.agent_hint import agent_hint_implies_manage_request
from motor.coordinator.domain.agent_session_status import (
    AgentSessionStateMachine,
)
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.domain.routing_availability import evaluate_routing_availability
from motor.coordinator.middleware.fastapi_middleware import (
    RateLimitConfigHolder,
    SimpleRateLimitMiddleware,
)
from motor.coordinator.middleware.rate_limiter import SimpleRateLimiter
from motor.coordinator.models.constants import OpenAIField
from motor.coordinator.models.request import RequestType
from motor.coordinator.render.image_obfuscation_service import (
    ImageObfuscationService,
    resolve_image_obfuscation_config,
)
from motor.coordinator.render.obfuscation_library import is_obfuscation_enabled
from motor.coordinator.render.token_obfuscation_service import (
    TokenObfuscationService,
    resolve_token_obfuscation_config,
)
from motor.coordinator.render.tokenization_service import TokenizationService
from motor.coordinator.render.vllm_render_client import VLLMRenderClient
from motor.coordinator.router.dispatch import handle_metaserver_request, handle_request
from motor.coordinator.scheduler.policy.kv_cache_affinity import TokenizerManager
from motor.coordinator.scheduler.runtime import SchedulerConnectionManager
from motor.coordinator.scheduler.runtime.agent_hint_lifecycle import (
    AgentHintLifecycleManager,
)
from motor.coordinator.scheduler.runtime.agent_hint_metrics import KvcMetricsShmWriter
from motor.coordinator.metrics.request_lifecycle_metrics import (
    DEFAULT_REQ_LIFECYCLE_SHM_NAME,
    RequestLifecycleMiddleware,
    get_request_lifecycle_metrics,
)
from motor.coordinator.scheduler.runtime.scheduling_obs_metrics import (
    DEFAULT_SCHED_OBS_SHM_NAME,
    get_scheduling_obs_metrics,
)
from motor.coordinator.tracer.tracing import TracerManager

logger = get_logger(__name__)

_OPENAI_INT_ADAPTER = TypeAdapter(int)
_OPENAI_BOOL_ADAPTER = TypeAdapter(bool)
_STATE_REQUIRED_INBAND_EDIT = {
    "pause": "offload",
    "stop": "evict",
    "compact": "evict",
    "resume": "prefetch",
}
_CENTRAL_AGENT_STATUS_FORWARD_QUEUE_SIZE = 1024
_CENTRAL_AGENT_STATUS_FORWARD_DRAIN_TIMEOUT_S = 5.0


def _dispatch_fallback_required(state: str, inband_edits: tuple[str, ...]) -> bool:
    """Return whether the lifecycle action still needs the fallback queue."""
    required_edit = _STATE_REQUIRED_INBAND_EDIT.get(state)
    return required_edit is None or required_edit not in inband_edits


def get_request_manager(request: Request) -> RequestManager:
    """FastAPI dependency: inject RequestManager from app.state."""
    return request.app.state.request_manager


def _decode_inference_body(body: bytes) -> dict[str, Any]:
    """Reject malformed UTF-8, invalid JSON values and non-object requests before field validation."""
    try:
        return msgspec.json.decode(body, type=dict)
    except (msgspec.DecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON request") from exc


def _validate_positive_int_field(body_json: dict[str, Any], field_name: str) -> None:
    """Validate an optional positive integer field.

    If the field is present but not a positive integer, remove it from the
    request body and log a warning with the body content before removal.
    """
    value = body_json.get(field_name)
    if value is None:
        return
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        logger.warning(
            "Invalid %s=%r in request body, removing it.",
            field_name,
            value,
        )
        body_json.pop(field_name, None)


def _validate_anthropic_request(
    body_json: dict[str, Any],
    *,
    require_max_tokens: bool = True,
    allow_empty_for_manage: bool = True,
) -> None:
    """Validate Anthropic-style request body. Raises HTTPException on invalid."""
    if not body_json.get("model"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required field: model",
        )
    messages = body_json.get("messages")
    manage_request = agent_hint_implies_manage_request(body_json.get("agent_hint"))
    if not isinstance(messages, list) or (len(messages) == 0 and not (manage_request and allow_empty_for_manage)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required field: messages (must be a non-empty array)",
        )
    if require_max_tokens:
        max_tokens = body_json.get("max_tokens")
        if max_tokens is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing required field: max_tokens",
            )
        if not isinstance(max_tokens, int) or max_tokens <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="max_tokens must be a positive integer",
            )


def _is_assistant_tool_call_message(message: dict[str, Any]) -> bool:
    """Return whether an assistant message has a non-empty OpenAI tool_calls list."""
    tool_calls = message.get(OpenAIField.TOOLS_CALLS)
    return message.get(OpenAIField.ROLE) == "assistant" and isinstance(tool_calls, list) and bool(tool_calls)


def _validate_message_array(messages: list[Any], field_name: str) -> None:
    """Validate and normalize messages in place, adding content=None for eligible assistant tool calls.

    Raises HTTPException when a message is invalid.
    """
    if len(messages) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {field_name} field: must be a non-empty array",
        )
    for i, message in enumerate(messages):
        if not isinstance(message, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid message format at index {i}: must be an object",
            )
        if OpenAIField.ROLE not in message:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid message at index {i}: missing {OpenAIField.ROLE}",
            )
        role = message[OpenAIField.ROLE]
        if role not in ["system", "developer", "user", "assistant", "tool"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid {OpenAIField.ROLE} "
                    f"'{role}' at index {i}: must be system, "
                    "developer, user, assistant, or tool"
                ),
            )
        if OpenAIField.CONTENT not in message:
            if _is_assistant_tool_call_message(message):
                message[OpenAIField.CONTENT] = None
            else:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid message at index {i}: missing {OpenAIField.CONTENT}",
                )


def _validate_responses_input_items(input_items: list[Any]) -> None:
    """Validate Responses message items while deferring other typed items to the engine."""
    if not input_items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid input field: must be a non-empty array",
        )
    for i, item in enumerate(input_items):
        if not isinstance(item, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid input item at index {i}: must be an object",
            )

        item_type = item.get("type")
        if item_type is None and OpenAIField.ROLE not in item and OpenAIField.CONTENT not in item:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid input item at index {i}: missing type or message fields",
            )
        if item_type is not None and (not isinstance(item_type, str) or not item_type):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid input item type at index {i}: must be a non-empty string",
            )
        if item_type not in (None, "message"):
            continue

        if OpenAIField.ROLE not in item or OpenAIField.CONTENT not in item:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(f"Invalid Responses message at index {i}: missing {OpenAIField.ROLE} or {OpenAIField.CONTENT}"),
            )
        if item[OpenAIField.ROLE] not in ["system", "developer", "user", "assistant"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid {OpenAIField.ROLE} '{item[OpenAIField.ROLE]}' at index {i}: "
                    "must be system, developer, user, or assistant"
                ),
            )


def _validate_openai_request(
    body_json: dict[str, Any],
    request_type: RequestType,
    *,
    allow_empty_messages_for_manage: bool = True,
) -> None:
    """Validate OpenAI-style request body. Raises HTTPException on invalid."""
    if OpenAIField.MODEL not in body_json:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Missing required field: {OpenAIField.MODEL}",
        )
    _validate_positive_int_field(body_json, OpenAIField.MAX_TOKENS)
    _validate_positive_int_field(body_json, OpenAIField.MAX_COMPLETION_TOKENS)
    for field_name, adapter in (
        (OpenAIField.STREAM, _OPENAI_BOOL_ADAPTER),
        (OpenAIField.MIN_TOKENS, _OPENAI_INT_ADAPTER),
    ):
        if field_name not in body_json or (field_name == OpenAIField.STREAM and body_json[field_name] is None):
            continue
        try:
            adapter.validate_python(body_json[field_name])
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid {field_name} field.",
            ) from exc

    min_tokens = (
        0
        if OpenAIField.MIN_TOKENS not in body_json
        else _OPENAI_INT_ADAPTER.validate_python(body_json[OpenAIField.MIN_TOKENS])
    )

    # Deliberately inspect the raw stream value, matching the engine protocol's
    # mode="before" validator. String "false" is truthy here and later coerced
    # to False, so Prefill and Decode consistently accept it.
    if body_json.get(OpenAIField.STREAM_OPTIONS) and not body_json.get(OpenAIField.STREAM):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Stream options can only be defined when `stream=True`.",
        )
    max_field = (
        OpenAIField.MAX_COMPLETION_TOKENS
        if OpenAIField.MESSAGES in body_json and OpenAIField.MAX_COMPLETION_TOKENS in body_json
        else OpenAIField.MAX_TOKENS
    )
    max_tokens = body_json.get(max_field)
    if min_tokens < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{OpenAIField.MIN_TOKENS} must be greater than or equal to 0.",
        )
    if max_tokens is not None and min_tokens > max_tokens:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{OpenAIField.MIN_TOKENS} must be less than or equal to {max_field}.",
        )
    if request_type != RequestType.OPENAI:
        return
    if OpenAIField.PROMPT not in body_json and OpenAIField.MESSAGES not in body_json:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Missing required field: {OpenAIField.PROMPT} or {OpenAIField.MESSAGES}",
        )
    if OpenAIField.MESSAGES in body_json:
        if not isinstance(body_json[OpenAIField.MESSAGES], list):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid {OpenAIField.MESSAGES} field: must be an array",
            )
        # Empty messages are filled only for APIs that accept a synthetic messages array.
        if (
            len(body_json[OpenAIField.MESSAGES]) == 0
            and allow_empty_messages_for_manage
            and agent_hint_implies_manage_request(body_json.get("agent_hint"))
        ):
            pass
        else:
            _validate_message_array(body_json[OpenAIField.MESSAGES], OpenAIField.MESSAGES)


def _validate_responses_request(body_json: dict[str, Any]) -> None:
    """Validate the required fields of a Responses create request."""
    model = body_json.get(OpenAIField.MODEL)
    if not isinstance(model, str) or not model:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Missing or invalid required field: {OpenAIField.MODEL}",
        )
    if "input" not in body_json:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required field: input",
        )
    input_value = body_json["input"]
    manage_request = agent_hint_implies_manage_request(body_json.get("agent_hint"))
    if isinstance(input_value, str):
        if not input_value and not manage_request:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid input field: must not be empty",
            )
        return
    if not isinstance(input_value, list):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid input field: must be a string or array",
        )
    if not input_value and manage_request:
        return
    _validate_responses_input_items(input_value)


class InferenceServer(BaseCoordinatorServer):
    """
    Inference plane: inference_app only, runs in Worker process; started by
    InferenceProcessManager via run_inference_worker_proc with uvicorn.
    """

    def __init__(
        self,
        config: CoordinatorConfig | None = None,
        *,
        request_manager: RequestManager,
    ):
        super().__init__(config)
        self.normalize_http_errors = self.coordinator_config.inference_workers_config.normalize_http_errors
        self._request_manager = request_manager
        self._count_tokens_proxy = CountTokensProxy()
        self._api_key_config = self.coordinator_config.api_key_config
        self._infer_ssl_config = self.coordinator_config.infer_tls_config
        self._log_configuration()
        self._app_builder = AppBuilder(self.coordinator_config)
        self._inference_app = self._app_builder.create_inference_app(lifespan=self._lifespan)
        self._scheduler_connection = SchedulerConnectionManager.from_config(
            self.coordinator_config,
            on_instance_refreshed=self._make_on_instance_refreshed(),
        )
        self._rate_limit_config: RateLimitConfigHolder | None = None
        self._agent_status_listener_wired = False
        status_cfg = self.coordinator_config.agent_status_config
        kvc_cfg = self.coordinator_config.kvc_lifecycle_config
        self._agent_status_machine = (
            AgentSessionStateMachine(
                session_ttl_s=status_cfg.session_ttl_s,
                max_sessions=status_cfg.max_sessions,
            )
            if (status_cfg.enabled or kvc_cfg.enabled)
            else None
        )
        # Central mode: Obs owns the state machine + KVC ledger; this worker only
        # forwards events. Per-worker state cannot be cancelled across workers
        # when SO_REUSEPORT delivers the next state to another worker.
        self._central_agent_status = bool((status_cfg.enabled or kvc_cfg.enabled) and status_cfg.central_lifecycle)
        self._central_agent_status_forward_queue: asyncio.Queue | None = None
        self._central_agent_status_forward_worker: asyncio.Task[None] | None = None
        self._central_agent_status_forward_loop: asyncio.AbstractEventLoop | None = None
        self._central_agent_status_forward_closing = False
        self._central_agent_status_forward_queue_size = max(1, int(kvc_cfg.queue_size))
        api_cfg = self.coordinator_config.api_config
        central_host = str(api_cfg.coordinator_api_host)
        if central_host in ("0.0.0.0", "::", ""):
            central_host = "127.0.0.1"
        self._central_agent_status_endpoint = (
            central_host,
            str(api_cfg.coordinator_obs_port),
        )
        self._kvc_lifecycle = (
            AgentHintLifecycleManager(
                enabled=True,
                max_sessions=status_cfg.max_sessions,
                queue_size=kvc_cfg.queue_size,
                prefetch_enabled=kvc_cfg.prefetch_enabled,
            )
            if kvc_cfg.enabled and not self._central_agent_status
            else None
        )
        self._kvc_metrics_writer = None
        worker_index = int(getattr(self.coordinator_config, "worker_index", None) or 0)
        if self._kvc_lifecycle is not None and kvc_cfg.metrics_shm_name:
            try:
                shm_name = f"{kvc_cfg.metrics_shm_name}_{worker_index}"
                self._kvc_metrics_writer = KvcMetricsShmWriter(shm_name)
                self._kvc_lifecycle.set_stats_listener(self._kvc_metrics_writer.update)
            except Exception as e:  # noqa: BLE001 — metrics export must not block startup
                logger.warning("kvc metrics shm unavailable; counters stay local: %s", e)
                self._kvc_metrics_writer = None
        get_request_lifecycle_metrics().attach_shm_writer(f"{DEFAULT_REQ_LIFECYCLE_SHM_NAME}_{worker_index}")
        self._inference_app.add_middleware(RequestLifecycleMiddleware)
        get_scheduling_obs_metrics().attach_shm_writer(f"{DEFAULT_SCHED_OBS_SHM_NAME}_{worker_index}")
        self._register_routes()

    @property
    def app(self) -> FastAPI:
        """Inference FastAPI app, run by process_worker with uvicorn."""
        return self._inference_app

    def get_error_body_max_bytes(self) -> int:
        return self.coordinator_config.exception_config.upstream_error_body_max_bytes

    def create_metaserver_app(self) -> FastAPI:
        """Dedicated per-worker app for Decode layerwise callbacks. No API key / TLS."""
        app = FastAPI(title="Inference Worker Metaserver")

        @app.get("/metrics")
        async def policy_metrics():
            client = self._get_scheduler_client()
            return Response(
                client.policy_metrics_text() if client else "",
                media_type="text/plain; version=0.0.4",
            )

        @app.post("/v1/metaserver")
        async def metaserver(request: Request):
            return await handle_metaserver_request(
                request,
                self.coordinator_config,
                scheduler=self._get_scheduler_client(),
                request_manager=self._request_manager,
            )

        return app

    @asynccontextmanager
    async def _lifespan(self, app: FastAPI):
        logger.info("Inference server is starting...")
        self._central_agent_status_forward_closing = False
        from motor.coordinator.api_client.controller_api_client import (
            ControllerApiClient,
        )

        app.state.request_manager = self._request_manager
        app.state.agent_hint_lifecycle_hook = self._on_agent_hint_state
        # Precision check: inject logprobs + token-id sampling only when precision_check_enabled
        from motor.coordinator.fault_tolerance.precision import (
            build_precision_reporter,
        )
        from motor.coordinator.fault_tolerance.precision.sample_controller import (
            SampleController,
        )

        sampling_cfg = self.coordinator_config.precision_detection_config
        TracerManager(self.coordinator_config)
        await self._scheduler_connection.connect()
        # Wire the agent_status PUB listener at startup (not lazily on the first
        # POST): every worker must observe the fleet-wide event stream from the
        # beginning, otherwise its local state machine starts empty and a
        # finalize can be applied out of order.
        self._wire_agent_status_listener()
        if sampling_cfg.precision_check_enabled:
            scheduler_client = self._scheduler_connection.get_client()
            if scheduler_client is None:
                logger.warning(
                    "Precision check enabled but scheduler client unavailable; "
                    "disabling precision sampling until scheduler connects"
                )
                app.state.sampling_manager = None
            else:
                precision = build_precision_reporter(
                    sampling_cfg,
                    self.coordinator_config.infer_tls_config,
                    config=self.coordinator_config,
                    scheduler=scheduler_client,
                    request_manager=self._request_manager,
                    scheduler_client=scheduler_client,
                )
                sampling_manager = SampleController(
                    sampling_cfg,
                    precision,
                    scheduler_client=scheduler_client,
                )
                logger.info(
                    "Precision check (token sampling): interval=%.1fs logprobs_count=%d "
                    "threshold=%d probe_attempts=%d probe_timeout=%.1fs "
                    "entry_admission=scheduler_zmq streak=scheduler_zmq probe=internal_router",
                    sampling_cfg.interval_seconds,
                    sampling_cfg.logprobs_count,
                    sampling_cfg.precision_issue_threshold,
                    sampling_cfg.probe_max_attempts,
                    sampling_cfg.probe_timeout_seconds,
                )
                app.state.sampling_manager = sampling_manager
        else:
            app.state.sampling_manager = None
        render_client = None
        app.state.tokenization_service = None
        app.state.token_obfuscation_service = None
        app.state.image_obfuscation_service = None
        try:
            ControllerApiClient.start_discovery()
            obfuscation_config = self.coordinator_config.token_obfuscation_config
            render_config = self.coordinator_config.render_config
            if render_config.enable:
                if obfuscation_config.enable:
                    token_config, vocab_source = resolve_token_obfuscation_config(
                        obfuscation_config,
                        self.coordinator_config.engine_model_paths,
                    )
                    app.state.token_obfuscation_service = TokenObfuscationService(token_config)
                    logger.info(
                        "Token data obfuscation is enabled vocab_size_source=%s",
                        vocab_source,
                    )
                image_obfuscation_service = None
                if obfuscation_config.enable and obfuscation_config.image_config.enable:
                    image_config, geometry_source = resolve_image_obfuscation_config(
                        obfuscation_config.image_config,
                        self.coordinator_config.engine_model_paths,
                    )
                    image_obfuscation_service = ImageObfuscationService(
                        image_config,
                        obfuscation_config.seed_content,
                    )
                    logger.info(
                        "Vision data obfuscation is enabled for Render image items geometry_source=%s",
                        geometry_source,
                    )
                app.state.image_obfuscation_service = image_obfuscation_service
                render_client = VLLMRenderClient(render_config)
                app.state.tokenization_service = TokenizationService(
                    render_config,
                    render_client=render_client,
                    local_tokenizer=TokenizerManager(self.coordinator_config),
                    context_budget_mode=self.coordinator_config.context_budget_mode,
                    obfuscation_service=app.state.token_obfuscation_service,
                    image_obfuscation_service=image_obfuscation_service,
                )
            yield
        except asyncio.CancelledError:
            logger.info("Inference server startup was cancelled")
        except Exception as e:
            logger.error("Inference server startup failed: %s", e)
            raise
        finally:
            logger.info("Inference server is shutting down...")
            sampling_manager = getattr(app.state, "sampling_manager", None)
            if sampling_manager is not None:
                await sampling_manager.shutdown()
            if render_client is not None:
                await render_client.aclose()
            try:
                TracerManager().shutdown()
            except Exception as e:
                logger.warning("TracerManager shutdown during lifespan: %s", e)
            manager = getattr(self, "_kvc_lifecycle", None)
            if manager is not None:
                try:
                    await manager.aclose()
                except Exception as e:
                    logger.warning("KVC lifecycle shutdown failed: %s", e)
            try:
                await self._close_central_agent_status_forwarder()
            except Exception as e:
                logger.warning("central agent status forward shutdown failed: %s", e)
            writer = getattr(self, "_kvc_metrics_writer", None)
            if writer is not None:
                try:
                    writer.close()
                except Exception as e:
                    logger.warning("KVC metrics shm close failed: %s", e)
                self._kvc_metrics_writer = None
            get_request_lifecycle_metrics().detach_shm_writer()
            get_scheduling_obs_metrics().detach_shm_writer()
            await self._scheduler_connection.disconnect()

    def verify_api_key(self, request: Request) -> None:
        if not self._api_key_config.enable_api_key:
            return
        if request.url.path in self._api_key_config.skip_paths:
            return
        authorization = request.headers.get(self._api_key_config.header_name)
        if not authorization:
            logger.warning("API Key validation failed: missing Authorization header")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Authorization header",
                headers={"WWW-Authenticate": "Bearer"},
            )
        api_key = authorization
        if self._api_key_config.key_prefix and authorization.startswith(self._api_key_config.key_prefix):
            api_key = authorization[len(self._api_key_config.key_prefix) :]
        if api_key in self._api_key_config.valid_keys:
            return
        if verify_api_key_against_valid_keys(api_key, self._api_key_config.valid_keys):
            return
        logger.warning("API Key validation failed: invalid key")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid API Key")

    def setup_rate_limiting(self, rate_limit_config: RateLimitConfig | None = None) -> None:
        if rate_limit_config is None:
            rate_limit_config = self.coordinator_config.rate_limit_config
        if not rate_limit_config.enable_rate_limit:
            logger.info("Rate limiting is disabled")
            return

        if rate_limit_config.provider == "olc":
            try:
                path = rate_limit_config.olc_config_path
                os.environ["OLC_CONFIG_PATH"] = path
                from olc.adapters.fastapi import OlcAdapterConfig, OlcFastAPIAdapter

                adapter_config = OlcAdapterConfig(tag_extractor=self._extract_tags_from_request)
                self._inference_app.add_middleware(OlcFastAPIAdapter, adapter_config)
                logger.info("Olc limit setup succeeded, config path: %s", path)
            except Exception as e:
                logger.error(
                    "Using simple rate limit, Failed to create olc limit middleware: %s",
                    e,
                    exc_info=True,
                )
                self.build_simple_rate_limit(rate_limit_config)
        else:
            self.build_simple_rate_limit(rate_limit_config)
        self._ensure_request_lifecycle_middleware_outermost()

    def _ensure_request_lifecycle_middleware_outermost(self) -> None:
        """Keep RequestLifecycleMiddleware outermost so rate-limited requests are accounted."""
        middlewares = getattr(self._inference_app, "user_middleware", None)
        if not isinstance(middlewares, list):
            return
        for idx, mw in enumerate(middlewares):
            if getattr(mw, "cls", None) is RequestLifecycleMiddleware:
                if idx > 0:
                    middlewares.insert(0, middlewares.pop(idx))
                self._inference_app.middleware_stack = None
                return

    def build_simple_rate_limit(self, rate_limit_config: RateLimitConfig | None = None) -> None:
        try:
            holder = RateLimitConfigHolder(
                skip_paths=rate_limit_config.skip_paths,
                error_message=rate_limit_config.error_message,
                error_status_code=rate_limit_config.error_status_code,
                max_request_body_size=rate_limit_config.max_request_body_size,
                strict_priority_enabled=self.coordinator_config.strict_priority_config.enabled,
                strict_priority_tokens=list(self.coordinator_config.strict_priority_config.tokens),
            )

            rate_limiter = SimpleRateLimiter(
                max_requests=rate_limit_config.max_requests,
                window_size=rate_limit_config.window_size,
                priority_reserve_ratio=rate_limit_config.priority_reserve_ratio,
                priority_admission_level=self.coordinator_config.scheduler_config.priority_admission_level,
            )

            self._inference_app.add_middleware(
                SimpleRateLimitMiddleware,
                rate_limiter=rate_limiter,
                config_holder=holder,
            )

            holder.rate_limiter = rate_limiter
            self._rate_limit_config = holder

            logger.info(
                "Create simple limit: max_requests=%s/%ss",
                rate_limit_config.max_requests,
                rate_limit_config.window_size,
            )
        except Exception as e:
            logger.error("Failed to create simple rate limit: %s", e, exc_info=True)
            raise

    @staticmethod
    def _extract_tags_from_request(request: Request) -> dict:
        # "Extract tags from the request; the tag names are defined in olc.bean.dimension."
        dimension_dict = {
            "URL": request.url.path,
            "Method": request.method,
            "IP": request.client.host if request.client else "unknown",
        }
        return dimension_dict

    def _make_on_instance_refreshed(self):
        """Create on_instance_refreshed callback: cleanup and warmup HTTP pool on instance change."""
        tls_config = self.coordinator_config.infer_tls_config
        keepalive_expiry = self.coordinator_config.timeout_config.engine_client_keepalive_expiry
        pool = HTTPClientPool()

        async def _callback(active_endpoints: list[tuple[str, str]]) -> None:
            active_keys = pool.get_pool_keys_for_endpoints(active_endpoints, tls_config=tls_config)
            closed_count = await pool.cleanup_unused_clients(active_keys, preserve_inflight=True)
            if closed_count > 0:
                logger.info(
                    "HTTP pool cleanup on instance change: closed %d unused client(s), active=%d",
                    closed_count,
                    len(active_keys),
                )
            if active_endpoints:
                results = await pool.warmup_clients(
                    endpoints=active_endpoints,
                    tls_config=tls_config,
                    keepalive_expiry=keepalive_expiry,
                )
                new_count = sum(1 for v in results.values() if v)
                if new_count > 0:
                    logger.info(
                        "HTTP pool warmup on instance change: created %d new client(s)",
                        new_count,
                    )

        return _callback

    def _wire_agent_status_listener(self) -> None:
        """Attach the local state machine to the scheduler PUB fan-out (best-effort)."""
        if self._agent_status_machine is None or getattr(self, "_agent_status_listener_wired", False):
            return
        try:
            client = self._get_scheduler_client()
        except RuntimeError:
            return
        machine = self._agent_status_machine

        def _apply_state_event(session_id: str, state: str, epoch: int | None = None) -> None:
            machine.apply(
                session_id,
                state=state,
                epoch=epoch,
            )

        client.agent_status_state_listener = _apply_state_event
        self._agent_status_listener_wired = True

    async def _apply_kvc_lifecycle(
        self,
        session_id: str,
        state: str,
        epoch: int | None = None,
        *,
        previous_state: str | None = None,
        dispatch_action: bool = True,
        inband_edits: tuple[str, ...] | None = None,
    ) -> None:
        """Drive the KVC lifecycle controller for one applied status event.

        The sender is resolved lazily: the scheduler client connects after the
        inference server starts, and KVC must degrade (WARN) rather than fail
        the status report when it is unavailable.
        """
        manager = self._kvc_lifecycle
        if manager is None:
            return
        try:
            client = self._get_scheduler_client()
        except RuntimeError:
            logger.warning(
                "kvc lifecycle skipped: scheduler client unavailable: session_id=%s state=%s",
                session_id,
                state,
            )
            return
        manager.set_sender(client.send_session_manage_request)
        await manager.on_status(
            session_id,
            state,
            epoch=epoch,
            previous_state=previous_state,
            dispatch_action=dispatch_action,
            inband_edits=inband_edits,
        )

    async def _release_session_pins(self, session_id: str, epoch: int | None = None) -> None:
        """Release every role pin for session_id (local + fleet-wide PUB).

        Local drop first (the endpoint worker owns its own affinity table),
        then fan out via SchedulerServer PUB so every worker forgets the
        session (multi-worker pins). PUB is lossy by design (ZMQ does not
        queue): a missed event only leaves the pin for the normal
        stale/epoch/LRU fallback — affinity never fails a request.
        """
        client = self._scheduler_connection.get_client()
        if client is None:
            logger.warning(
                "session finalize: scheduler client unavailable, pins kept: session_id=%s",
                session_id,
            )
            return
        dropped = client.drop_session_pins(session_id)
        logger.info(
            "session finalize released session pins: session_id=%s dropped=%d",
            session_id,
            dropped,
        )
        await client.report_agent_status(session_id, "finalize", epoch)

    async def _forward_central_agent_status(
        self,
        session_id: str,
        state: str,
        epoch: int | None,
        dispatch_action: bool,
        inband_edits: tuple[str, ...],
    ) -> None:
        """Forward one in-band lifecycle event to the Obs single owner."""
        # Internal transport still speaks the legacy canonical state vocabulary;
        # the in-band protocol vocabulary is normalized here.
        canonical_state = {
            "start": "running",
            "append": "running",
            "compact": "running",
            "stop": "finalize",
        }.get(state, state)
        payload = {
            "session": {"session_id": session_id, "epoch": epoch},
            "agent_status": {"state": canonical_state},
            "dispatch_action": dispatch_action,
            "inband_edits": list(inband_edits),
        }
        host, port = self._central_agent_status_endpoint
        try:
            client = await HTTPClientPool().get_client(
                host,
                port,
                tls_config=self.coordinator_config.mgmt_tls_config,
            )
            response = await client.post(
                "/internal/agent-status",
                json=payload,
                timeout=2.0,
            )
            if response.status_code >= 400:
                logger.warning(
                    "central agent status in-band forward failed: session_id=%s state=%s status=%s",
                    session_id,
                    state,
                    response.status_code,
                )
        except Exception as e:  # noqa: BLE001 — lifecycle must not fail inference
            logger.warning(
                "central agent status in-band forward error: session_id=%s state=%s error=%s",
                session_id,
                state,
                e,
                exc_info=True,
            )

    def _ensure_central_agent_status_forwarder(self) -> asyncio.Queue:
        """Create the bounded queue and single worker lazily for the active loop."""
        loop = asyncio.get_running_loop()
        queue = getattr(self, "_central_agent_status_forward_queue", None)
        worker = getattr(self, "_central_agent_status_forward_worker", None)
        worker_loop = getattr(self, "_central_agent_status_forward_loop", None)
        if queue is not None and worker is not None and not worker.done() and worker_loop is loop:
            return queue
        queue_size = max(
            1,
            int(getattr(self, "_central_agent_status_forward_queue_size", _CENTRAL_AGENT_STATUS_FORWARD_QUEUE_SIZE)),
        )
        queue = asyncio.Queue(maxsize=queue_size)
        self._central_agent_status_forward_queue = queue
        self._central_agent_status_forward_loop = loop
        self._central_agent_status_forward_worker = loop.create_task(
            self._drain_central_agent_status_forwards(queue),
            name="central-agent-status-forward",
        )
        return queue

    async def _drain_central_agent_status_forwards(self, queue: asyncio.Queue) -> None:
        """Forward queued lifecycle events in order from one worker."""
        while True:
            session_id, state, epoch, dispatch_action, inband_edits = await queue.get()
            try:
                await self._forward_central_agent_status(
                    session_id,
                    state,
                    epoch,
                    dispatch_action,
                    inband_edits,
                )
            finally:
                queue.task_done()

    def _schedule_central_agent_status_forward(
        self,
        session_id: str,
        state: str,
        epoch: int | None,
        dispatch_action: bool,
        inband_edits: tuple[str, ...],
    ) -> None:
        """Enqueue best-effort central forwarding; one worker preserves event order."""
        if getattr(self, "_central_agent_status_forward_closing", False):
            logger.warning(
                "central agent status in-band forward skipped during shutdown: session_id=%s state=%s",
                session_id,
                state,
            )
            return
        queue = self._ensure_central_agent_status_forwarder()
        try:
            queue.put_nowait((session_id, state, epoch, dispatch_action, inband_edits))
        except asyncio.QueueFull:
            logger.warning(
                "central agent status in-band forward queue full; dropping event: session_id=%s state=%s",
                session_id,
                state,
            )

    async def _close_central_agent_status_forwarder(self) -> None:
        """Stop accepting events, drain queued forwards, then cancel the worker."""
        self._central_agent_status_forward_closing = True
        queue = getattr(self, "_central_agent_status_forward_queue", None)
        worker = getattr(self, "_central_agent_status_forward_worker", None)
        if worker is not None and not worker.done():
            if queue is not None:
                try:
                    await asyncio.wait_for(
                        queue.join(),
                        timeout=_CENTRAL_AGENT_STATUS_FORWARD_DRAIN_TIMEOUT_S,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "central agent status in-band forward drain timed out; cancelling worker: pending=%d",
                        queue.qsize(),
                    )
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        self._central_agent_status_forward_queue = None
        self._central_agent_status_forward_worker = None
        self._central_agent_status_forward_loop = None

    async def _on_agent_hint_state(self, agent_hint_info: Any) -> None:
        """Drive lifecycle state from the canonical in-band ``session.state``.

        The normalized protocol carries ``agent_hint.session.state`` in the request body.
        Resume/pause/stop/compact also produce a session-targeted
        ``context_management`` edit in the same request, so the engine action
        is in-band. This hook only updates the state machine / KVC ledger and
        releases pins on finalize; it skips the lifecycle manager's own action
        when the request already carries the management edit.
        """
        session_hint = getattr(agent_hint_info, "session_hint", None)
        state = getattr(session_hint, "state", None)
        if not isinstance(state, str) or not state:
            return
        session_id = getattr(agent_hint_info, "session_id", None)
        if not isinstance(session_id, str) or not session_id:
            return
        epoch = getattr(session_hint, "epoch", None)
        if isinstance(epoch, int) and not isinstance(epoch, bool):
            epoch = max(0, epoch)
        else:
            epoch = None
        context_management = getattr(agent_hint_info, "context_management", None)
        manage_request = bool(getattr(context_management, "manage_request", False))
        inband_edits: tuple[str, ...] = ()
        if manage_request:
            edit_types: list[str] = []
            for edit in getattr(context_management, "edits", None) or []:
                edit_type = getattr(edit, "type", None)
                if getattr(edit, "target", None) == "session" and edit_type in {"offload", "prefetch", "evict"}:
                    edit_types.append(edit_type)
            inband_edits = tuple(edit_types)

        dispatch_action = _dispatch_fallback_required(state, inband_edits)
        if getattr(self, "_central_agent_status", False):
            self._schedule_central_agent_status_forward(
                session_id,
                state,
                epoch,
                dispatch_action,
                inband_edits,
            )
            return
        self._wire_agent_status_listener()
        if self._agent_status_machine is None:
            # Affinity can be enabled without the in-band state machine/KVC lifecycle.
            # A terminal stop still releases the session pin in that mode.
            if state == "stop":
                await self._release_session_pins(session_id, epoch)
            return

        transition = self._agent_status_machine.apply(
            session_id,
            state,
            epoch=epoch,
        )
        if not transition.applied:
            logger.warning(
                "in-band agent state ignored: session_id=%s state=%s reason=%s",
                session_id,
                state,
                transition.reason,
            )
            return
        if getattr(self, "_kvc_lifecycle", None) is not None:
            await self._apply_kvc_lifecycle(
                session_id,
                transition.state,
                epoch,
                previous_state=transition.previous_state,
                dispatch_action=dispatch_action,
                inband_edits=inband_edits,
            )
        if transition.state == "finalize":
            await self._release_session_pins(session_id, epoch)

    def _apply_config_changes(self, new_config: CoordinatorConfig) -> None:
        """Apply Infer-specific config changes."""
        normalize_http_errors = new_config.inference_workers_config.normalize_http_errors
        if normalize_http_errors != self.normalize_http_errors:
            logger.warning(
                "inference_workers_config.normalize_http_errors changed from %s to %s and requires restarting "
                "Coordinator to take effect",
                self.normalize_http_errors,
                normalize_http_errors,
            )
        self._api_key_config = new_config.api_key_config
        # agent_status enabled gates the route at process start (route
        # registration is not hot-reloaded); TTL / capacity hot-reload here.
        if self._agent_status_machine is not None:
            self._agent_status_machine.update_limits(
                session_ttl_s=new_config.agent_status_config.session_ttl_s,
                max_sessions=new_config.agent_status_config.max_sessions,
            )
        self._infer_ssl_config = new_config.infer_tls_config
        rlc = new_config.rate_limit_config
        if self._rate_limit_config is not None:
            holder = self._rate_limit_config
            holder.skip_paths = rlc.skip_paths
            holder.error_message = rlc.error_message
            holder.error_status_code = rlc.error_status_code
            holder.enabled = rlc.enable_rate_limit
            holder.max_request_body_size = rlc.max_request_body_size
            # strict trust gate must follow hot-reloaded config: a rotated or
            # disabled token set must take effect immediately (middleware
            # live-reads the holder).
            holder.strict_priority_enabled = new_config.strict_priority_config.enabled
            holder.strict_priority_tokens = list(new_config.strict_priority_config.tokens)
            if holder.rate_limiter is not None:
                holder.rate_limiter.update_config(
                    max_requests=rlc.max_requests,
                    window_size=rlc.window_size,
                    priority_reserve_ratio=rlc.priority_reserve_ratio,
                )

    def _get_scheduler_client(self):
        """Return SchedulerClient used for scheduling (select_and_allocate, get_available_instances, etc.)."""
        client = self._scheduler_connection.get_client()
        if client is None:
            raise RuntimeError("SchedulerClient is not set; Scheduler process is required")
        return client

    async def _is_available(self) -> bool:
        """Whether the worker's scheduler view can route a request right now."""
        client = self._scheduler_connection.get_client()
        if client is None:
            return False
        decision = await evaluate_routing_availability(client, self.coordinator_config)
        return decision.available

    def _register_routes(self) -> None:
        @self._inference_app.post("/v1/completions")
        @self.timeout_handler()
        async def openai_completions(
            request: Request,
            request_manager: RequestManager = Depends(get_request_manager),
        ):
            self.verify_api_key(request)
            return await self._handle_openai_request(request, RequestType.OPENAI, request_manager)

        @self._inference_app.post("/v1/chat/completions")
        @self.timeout_handler()
        async def openai_chat_completions(
            request: Request,
            request_manager: RequestManager = Depends(get_request_manager),
        ):
            self.verify_api_key(request)
            response = await self._handle_openai_request(request, RequestType.OPENAI, request_manager)
            if request.headers.get("X-Motor-Upgrade-Probe") == "1" and os.environ.get("POD_IP"):
                response.headers["X-Motor-Coordinator-Pod-IP"] = os.environ["POD_IP"]
            return response

        @self._inference_app.post("/v1/responses")
        @self.timeout_handler()
        async def openai_responses(
            request: Request,
            request_manager: RequestManager = Depends(get_request_manager),
        ):
            self.verify_api_key(request)
            return await self._handle_responses_request(request, request_manager)

        @self._inference_app.post("/v1/messages")
        @self.timeout_handler()
        async def anthropic_messages(
            request: Request,
            request_manager: RequestManager = Depends(get_request_manager),
        ):
            self.verify_api_key(request)
            return await self._handle_anthropic_request(request, request_manager)

        @self._inference_app.post(COUNT_TOKENS_PATH)
        async def anthropic_count_tokens(request: Request) -> Response:
            self.verify_api_key(request)
            timeout = self.coordinator_config.count_tokens_config.timeout_seconds
            try:
                # HTTPcore shields connection cleanup from deadline cancellation in this scope.
                with fail_after(timeout):
                    response = await self._handle_anthropic_count_tokens(request)
                    # A deadline that elapsed during shielded cleanup still returns 504.
                    await checkpoint_if_cancelled()
                    return response
            except TimeoutError as exc:
                logger.warning("Count Tokens request exceeded its %s second deadline", timeout)
                raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, "Token count request timed out") from exc

        @self._inference_app.get("/v1/models")
        async def list_models():
            models = await self._build_models_metadata()
            if not models:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="AIGW model configuration is not available. Please configure aigw in user_config.json.",
                )
            return {"object": "list", "data": models}

    async def _build_models_metadata(self) -> list[dict[str, Any]]:
        base_model = self.coordinator_config.get_aigw_models()
        if not base_model and not self.coordinator_config.discover_registered_model:
            logger.warning("No AIGW models configured")
            return []
        scheduler = self._get_scheduler_client()
        p_instances = await scheduler.get_available_instances(PDRole.ROLE_P)
        d_instances = await scheduler.get_available_instances(PDRole.ROLE_D)
        if not base_model:
            # Standalone vLLM engines advertise their served model during registration.
            names = {instance.model_name for pool in (p_instances, d_instances) for instance in pool.values()}
            if len(names) != 1:
                return []
            base_model = {"id": names.pop(), "object": "model", "owned_by": "motor"}
        enriched = {
            **base_model,
            "p_instances_num": len(p_instances),
            "d_instances_num": len(d_instances),
            "created": self._service_start_timestamp,
        }
        return [enriched]

    async def _handle_anthropic_count_tokens(self, request: Request) -> Response:
        body = await request.body()
        data = _decode_inference_body(body)
        if not isinstance(data.get("model"), str):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "A JSON object with a model name is required",
            )
        _validate_anthropic_request(data, require_max_tokens=False, allow_empty_for_manage=False)
        state = request.app.state
        if is_obfuscation_enabled(
            getattr(state, "token_obfuscation_service", None),
            getattr(state, "image_obfuscation_service", None),
        ):
            raise HTTPException(
                status.HTTP_501_NOT_IMPLEMENTED,
                "Obfuscation does not support Anthropic token counting",
            )
        return await self._count_tokens_proxy.forward(
            self._scheduler_connection.get_client(),
            self.coordinator_config,
            data["model"],
            body,
            request.headers,
        )

    async def _handle_anthropic_request(
        self,
        request: Request,
        request_manager: RequestManager,
    ):
        try:
            body_json = _decode_inference_body(await request.body())
            _validate_anthropic_request(body_json)
            if not await self._is_available():
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Service is not available",
                )
            return await handle_request(
                request,
                self.coordinator_config,
                scheduler=self._get_scheduler_client(),
                request_manager=request_manager,
                request_json=body_json,
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Failed to process Anthropic request: %s", e, exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(e),
            ) from e

    async def _handle_openai_request(
        self,
        request: Request,
        request_type: RequestType,
        request_manager: RequestManager,
    ):
        try:
            body_json = _decode_inference_body(await request.body())
            _validate_openai_request(
                body_json,
                request_type,
                allow_empty_messages_for_manage=request.url.path.rstrip("/").endswith("/chat/completions"),
            )
            if not await self._is_available():
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Service is not available",
                )
            return await handle_request(
                request,
                self.coordinator_config,
                scheduler=self._get_scheduler_client(),
                request_manager=request_manager,
                request_json=body_json,
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Failed to process OpenAI request: %s", e, exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(e),
            ) from e

    async def _handle_responses_request(
        self,
        request: Request,
        request_manager: RequestManager,
    ):
        """Validate and transparently route a native Responses create request."""
        try:
            body_json = _decode_inference_body(await request.body())
            _validate_responses_request(body_json)
            if not await self._is_available():
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Service is not available",
                )
            return await handle_request(
                request,
                self.coordinator_config,
                scheduler=self._get_scheduler_client(),
                request_manager=request_manager,
                request_json=body_json,
            )
        except HTTPException:
            raise
        except Exception as error:
            logger.error("Failed to process Responses request: %s", error, exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(error),
            ) from error

    def _initialize_config(self, coordinator_config: CoordinatorConfig | None) -> None:
        if coordinator_config is None:
            try:
                coordinator_config = CoordinatorConfig.from_json(None)
                logger.info("CoordinatorConfig loaded from file/env")
            except Exception as e:
                logger.error("Failed to load CoordinatorConfig: %s", e)
                raise RuntimeError("Failed to initialize CoordinatorConfig") from e
        self.coordinator_config = coordinator_config

    def _log_configuration(self) -> None:
        logger.info(
            "Infer timeout: infer_timeout=%ss",
            self.coordinator_config.exception_config.infer_timeout,
        )
        logger.info(
            "API Key: enabled=%s, valid_keys_count=%s, header=%s",
            self._api_key_config.enable_api_key,
            len(self._api_key_config.valid_keys),
            self._api_key_config.header_name,
        )
        if self._infer_ssl_config.enable_tls:
            logger.info(
                "Infer SSL: cert_file=%s, key_file=%s",
                self._infer_ssl_config.cert_file,
                self._infer_ssl_config.key_file,
            )
