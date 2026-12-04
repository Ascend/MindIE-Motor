# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Stateless native-engine protocol mapping for PD requests."""

import hashlib
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Protocol

from motor.common.constants import CHAT_COMPLETION_PREFIX, COMPLETION_PREFIX
from motor.coordinator.render.models import TokenizedRequest

NATIVE_GENERATE_API = "inference/v1/generate"
VLLM_GENERATE_REQUEST_PREFIX = "generate-tokens-"


class CoordinationMode(str, Enum):
    HANDOFF = "handoff"
    BOOTSTRAP = "bootstrap"
    TRIGGER = "trigger"


def trim_vllm_engine_request_id(request_id: str) -> str:
    """Strip vLLM/OpenAI prefixes so Coordinator can look up the original req_id."""
    value = str(request_id or "").strip()
    value = value.removeprefix(VLLM_GENERATE_REQUEST_PREFIX)
    if value.startswith(CHAT_COMPLETION_PREFIX):
        return value.removeprefix(CHAT_COMPLETION_PREFIX)
    if value.startswith(COMPLETION_PREFIX):
        completion_id = value.removeprefix(COMPLETION_PREFIX)
        original_request_id, separator, completion_index = completion_id.rpartition("-")
        if separator and completion_index.isdigit():
            return original_request_id
    return value


@dataclass(frozen=True)
class EngineEndpointMetadata:
    host: str
    bootstrap_port: int | None = None


@dataclass(frozen=True)
class LegContext:
    engine_request_id: str
    pair_id: str
    attempt_seq: int
    api: str
    endpoint: EngineEndpointMetadata
    peer_endpoint: EngineEndpointMetadata | None = None


@dataclass(frozen=True)
class EngineRequest:
    api: str
    body: dict[str, Any]


class EnginePhase(str, Enum):
    PREFILL = "prefill"
    DECODE = "decode"


@dataclass(frozen=True)
class GenerationConstraint:
    max_tokens: int | None = None
    min_tokens: int | None = None
    stream: bool = False


@dataclass(frozen=True)
class KVTransferDescriptor:
    params: Mapping[str, Any]


@dataclass(frozen=True)
class EngineLegSpec:
    context: LegContext
    phase: EnginePhase
    generation: GenerationConstraint = field(default_factory=GenerationConstraint)
    kv_transfer: KVTransferDescriptor | None = None


@dataclass(frozen=True)
class PrefillMetadata:
    handoff_ticket: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None


class EngineProtocolError(RuntimeError):
    """A native engine response or request cannot satisfy the PD contract."""

    def __init__(self, *, engine_type: str, phase: str, message: str) -> None:
        self.engine_type = engine_type
        self.phase = phase
        self.message = message
        super().__init__(f"{engine_type} {phase} protocol error: {message}")


class PDProtocolAdapter(Protocol):
    engine_type: str
    coordination_mode: CoordinationMode
    internal_response_fields: frozenset[str]

    def build_prefill_request(
        self,
        request: Mapping[str, Any],
        context: LegContext,
    ) -> EngineRequest: ...

    def parse_prefill_response(
        self,
        response: dict[str, Any],
    ) -> PrefillMetadata: ...

    def build_decode_request(
        self,
        request: Mapping[str, Any],
        context: LegContext,
        prefill: PrefillMetadata | None,
    ) -> EngineRequest: ...

    def inject_request_id(self, body: dict[str, Any], request_id: str) -> None: ...

    def build_abort_request(self, context: LegContext) -> EngineRequest | None: ...


class VllmProtocolAdapter:
    engine_type = "vllm"
    coordination_mode = CoordinationMode.HANDOFF
    internal_response_fields = frozenset({"kv_transfer_params"})

    @staticmethod
    def inject_render_prompt_tokens(
        body: dict[str, Any],
        api: str,
        tokenized_requests: Sequence[TokenizedRequest],
    ) -> bool:
        """Reuse one Render prompt through vLLM's native request shape."""
        if len(tokenized_requests) != 1:
            return False
        prompt_token_ids = list(tokenized_requests[0].physical_prompt_token_ids)
        normalized_api = api.strip("/")
        if normalized_api in {"v1/chat/completions", "v1/messages"}:
            kv_transfer_params = body.get("kv_transfer_params")
            if kv_transfer_params is None:
                kv_transfer_params = {}
            elif not isinstance(kv_transfer_params, dict):
                return False
            else:
                kv_transfer_params = dict(kv_transfer_params)
            kv_transfer_params["prompt_token_ids"] = prompt_token_ids
            body["kv_transfer_params"] = kv_transfer_params
            return True
        if normalized_api == "v1/completions":
            body["prompt"] = prompt_token_ids
            return True
        return False

    def build_prefill_request(
        self,
        request: Mapping[str, Any],
        context: LegContext,
    ) -> EngineRequest:
        body = deepcopy(dict(request))
        self.inject_request_id(body, context.engine_request_id)
        body["stream"] = False
        body.pop("stream_options", None)
        is_responses = context.api.strip("/") == "v1/responses"
        if is_responses:
            # The prefill leg must finish synchronously so the Coordinator can
            # receive the KV handoff ticket before dispatching decode. Responses
            # uses max_output_tokens rather than the Completions budget fields.
            body["background"] = False
            body["max_output_tokens"] = 1
            body.pop("max_tokens", None)
            body["min_tokens"] = 1
            body.pop("max_completion_tokens", None)
        else:
            body["max_tokens"] = 1
            body["min_tokens"] = 1
        if "max_completion_tokens" in body and not is_responses:
            body["max_completion_tokens"] = 1
        body["kv_transfer_params"] = {
            "do_remote_decode": True,
            "do_remote_prefill": False,
            "remote_engine_id": None,
            "remote_block_ids": None,
            "remote_host": None,
            "remote_port": None,
        }
        return EngineRequest(api=context.api, body=body)

    def build_tokenized_request(
        self,
        prompt_token_ids: list[int],
        metadata: Mapping[str, Any],
        leg: EngineLegSpec,
    ) -> EngineRequest:
        """Build one native token-only request from a topology-neutral engine leg."""
        return self._build_tokenized_generate_request(
            prompt_token_ids,
            metadata,
            leg.context,
            phase=leg.phase.value,
            kv_transfer_params=leg.kv_transfer.params if leg.kv_transfer is not None else None,
            max_tokens=leg.generation.max_tokens,
            min_tokens=leg.generation.min_tokens,
            stream=leg.generation.stream,
        )

    def _build_tokenized_generate_request(
        self,
        prompt_token_ids: list[int],
        metadata: Mapping[str, Any],
        context: LegContext,
        *,
        phase: str,
        kv_transfer_params: Mapping[str, Any] | None = None,
        max_tokens: int | None = None,
        min_tokens: int | None = None,
        stream: bool = False,
    ) -> EngineRequest:
        body = deepcopy(dict(metadata))
        sampling_params = body.get("sampling_params")
        if kv_transfer_params is None:
            if not isinstance(sampling_params, dict):
                raise EngineProtocolError(
                    engine_type=self.engine_type,
                    phase=phase,
                    message="Render metadata is missing sampling_params",
                )
            sampling_params = deepcopy(sampling_params)
            body.pop("kv_transfer_params", None)
        else:
            sampling_params = self._with_kv_transfer_params(
                sampling_params,
                kv_transfer_params,
                phase=phase,
            )
            body["kv_transfer_params"] = deepcopy(dict(kv_transfer_params))
        # Older Rust Render emits null instead of omitting unset numeric sampling fields.
        for sampling_field in (
            "presence_penalty",
            "frequency_penalty",
            "repetition_penalty",
            "temperature",
            "top_p",
            "top_k",
            "min_p",
        ):
            if sampling_params.get(sampling_field) is None:
                sampling_params.pop(sampling_field, None)
        if max_tokens is not None:
            sampling_params["max_tokens"] = max_tokens
        if min_tokens is not None:
            sampling_params["min_tokens"] = min_tokens
        body["sampling_params"] = sampling_params
        body["request_id"] = context.engine_request_id
        body["token_ids"] = list(prompt_token_ids)
        body["stream"] = stream
        return EngineRequest(api=NATIVE_GENERATE_API, body=body)

    def _with_kv_transfer_params(
        self,
        sampling_params: Any,
        kv_transfer_params: Mapping[str, Any],
        *,
        phase: str,
    ) -> dict[str, Any]:
        if not isinstance(sampling_params, dict):
            raise EngineProtocolError(
                engine_type=self.engine_type,
                phase=phase,
                message="Render metadata is missing sampling_params",
            )
        updated = deepcopy(sampling_params)
        extra_args = updated.get("extra_args")
        if extra_args is None:
            extra_args = {}
        elif not isinstance(extra_args, dict):
            raise EngineProtocolError(
                engine_type=self.engine_type,
                phase=phase,
                message="Render metadata has invalid sampling_params.extra_args",
            )
        else:
            extra_args = deepcopy(extra_args)
        extra_args["kv_transfer_params"] = deepcopy(dict(kv_transfer_params))
        updated["extra_args"] = extra_args
        return updated

    def validate_tokenized_decode_response(self, response: dict[str, Any]) -> dict[str, Any]:
        """Validate the GenerateResponse fields consumed by Derender."""
        choices = response.get("choices")
        if not isinstance(choices, list):
            raise EngineProtocolError(
                engine_type=self.engine_type,
                phase="decode",
                message="Token-only response has invalid choices",
            )
        for choice in choices:
            token_ids = choice.get("token_ids") if isinstance(choice, dict) else None
            if not isinstance(token_ids, list) or any(
                not isinstance(token_id, int) or isinstance(token_id, bool) or token_id < 0 for token_id in token_ids
            ):
                raise EngineProtocolError(
                    engine_type=self.engine_type,
                    phase="decode",
                    message="Token-only response has invalid token_ids",
                )
        return deepcopy(response)

    def parse_prefill_response(
        self,
        response: dict[str, Any],
    ) -> PrefillMetadata:
        kv_params = response.get("kv_transfer_params")
        if not isinstance(kv_params, dict) or not kv_params:
            raise EngineProtocolError(
                engine_type=self.engine_type,
                phase="prefill",
                message="Missing kv_transfer_params",
            )
        if kv_params.get("do_remote_prefill") is not True:
            raise EngineProtocolError(
                engine_type=self.engine_type,
                phase="prefill",
                message="do_remote_prefill must be true",
            )
        usage = response.get("usage")
        return PrefillMetadata(
            handoff_ticket=deepcopy(kv_params),
            usage=deepcopy(usage) if isinstance(usage, dict) else None,
        )

    def build_decode_request(
        self,
        request: Mapping[str, Any],
        context: LegContext,
        prefill: PrefillMetadata | None,
    ) -> EngineRequest:
        if prefill is None or not prefill.handoff_ticket:
            raise EngineProtocolError(
                engine_type=self.engine_type,
                phase="decode",
                message="Missing handoff ticket",
            )
        body = deepcopy(dict(request))
        self.inject_request_id(body, context.engine_request_id)
        body["kv_transfer_params"] = deepcopy(prefill.handoff_ticket)
        return EngineRequest(api=context.api, body=body)

    def inject_request_id(self, body: dict[str, Any], request_id: str) -> None:
        body.pop("rid", None)
        body["request_id"] = request_id

    def build_trigger_decode_request(
        self,
        request: Mapping[str, Any],
        context: LegContext,
        metaserver_url: str,
    ) -> EngineRequest:
        body = deepcopy(dict(request))
        self.inject_request_id(body, context.engine_request_id)
        body["kv_transfer_params"] = {
            "do_remote_decode": False,
            "do_remote_prefill": True,
            "metaserver": metaserver_url,
        }
        return EngineRequest(api=context.api, body=body)

    def build_trigger_prefill_request(
        self,
        request: Mapping[str, Any],
        context: LegContext,
        kv_transfer_params: Mapping[str, Any],
    ) -> EngineRequest:
        body = deepcopy(dict(request))
        self.inject_request_id(body, context.engine_request_id)
        body["stream"] = False
        body["max_tokens"] = 1
        body["min_tokens"] = 1
        body.pop("stream_options", None)
        if "max_completion_tokens" in body:
            body["max_completion_tokens"] = 1
        params = deepcopy(dict(kv_transfer_params))
        params["do_remote_decode"] = True
        params["do_remote_prefill"] = False
        params.pop("metaserver", None)
        body["kv_transfer_params"] = params
        return EngineRequest(api=context.api, body=body)

    def build_abort_request(self, context: LegContext) -> EngineRequest | None:
        del context


class SglangProtocolAdapter:
    engine_type = "sglang"
    coordination_mode = CoordinationMode.BOOTSTRAP
    internal_response_fields = frozenset({"bootstrap_host", "bootstrap_port", "bootstrap_room", "routed_dp_rank"})

    def build_prefill_request(
        self,
        request: Mapping[str, Any],
        context: LegContext,
    ) -> EngineRequest:
        engine_request = self._build_request(request, context, context.endpoint, phase="prefill")
        engine_request.body["stream"] = False
        engine_request.body.pop("stream_options", None)
        return engine_request

    def parse_prefill_response(
        self,
        response: dict[str, Any],
    ) -> PrefillMetadata:
        usage = response.get("usage")
        return PrefillMetadata(usage=deepcopy(usage) if isinstance(usage, dict) else None)

    def build_decode_request(
        self,
        request: Mapping[str, Any],
        context: LegContext,
        prefill: PrefillMetadata | None,
    ) -> EngineRequest:
        del prefill
        if context.peer_endpoint is None:
            raise EngineProtocolError(
                engine_type=self.engine_type,
                phase="decode",
                message="Missing prefill endpoint metadata",
            )
        return self._build_request(request, context, context.peer_endpoint, phase="decode")

    def inject_request_id(self, body: dict[str, Any], request_id: str) -> None:
        body.pop("request_id", None)
        body["rid"] = request_id

    def build_abort_request(self, context: LegContext) -> EngineRequest | None:
        return EngineRequest(api="abort_request", body={"rid": context.engine_request_id})

    def _build_request(
        self,
        request: Mapping[str, Any],
        context: LegContext,
        prefill_endpoint: EngineEndpointMetadata,
        *,
        phase: str,
    ) -> EngineRequest:
        self._validate_prefill_endpoint(prefill_endpoint, phase=phase)
        body = deepcopy(dict(request))
        self.inject_request_id(body, context.engine_request_id)
        body.update(
            {
                "bootstrap_host": prefill_endpoint.host,
                "bootstrap_port": prefill_endpoint.bootstrap_port,
                "bootstrap_room": self._stable_bootstrap_room(context.pair_id, context.attempt_seq),
            }
        )
        return EngineRequest(api=context.api, body=body)

    @classmethod
    def _validate_prefill_endpoint(cls, endpoint: EngineEndpointMetadata, *, phase: str) -> None:
        if not endpoint.host:
            raise EngineProtocolError(
                engine_type=cls.engine_type,
                phase=phase,
                message="Missing prefill bootstrap host",
            )
        port = endpoint.bootstrap_port
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise EngineProtocolError(
                engine_type=cls.engine_type,
                phase=phase,
                message="Missing or invalid prefill bootstrap port",
            )

    @staticmethod
    def _stable_bootstrap_room(pair_id: str, attempt_seq: int) -> int:
        raw = f"{pair_id}:{attempt_seq}".encode("utf-8")
        digest = hashlib.blake2b(raw, digest_size=8).digest()
        return int.from_bytes(digest, "big") & ((1 << 63) - 1)


ADAPTERS: Mapping[str, PDProtocolAdapter] = MappingProxyType(
    {
        VllmProtocolAdapter.engine_type: VllmProtocolAdapter(),
        SglangProtocolAdapter.engine_type: SglangProtocolAdapter(),
    }
)
