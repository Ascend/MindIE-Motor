# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Policy-independent request workload estimation for external placement plugins."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from motor.common.logger import get_logger
from motor.common.resources.endpoint import Workload
from motor.common.resources.instance import PDRole
from motor.coordinator.domain.workload_calculator import calculate_demand_workload
from motor.coordinator.models.constants import OpenAIField
from motor.coordinator.models.request import RequestInfo

logger = get_logger(__name__)


class RequestTokenizer(Protocol):
    """Minimal tokenizer contract injected by the scheduler layer."""

    def apply_chat_template(
        self,
        messages: list,
        tools: list | None = None,
        req_data: dict | None = None,
    ) -> list[int]: ...

    def encode(self, prompt: str) -> list[int]: ...


def _is_token_id_sequence(prompt) -> bool:
    return isinstance(prompt, (list, tuple)) and all(isinstance(token_id, int) for token_id in prompt)


def get_request_token_length(
    req_info: RequestInfo | None,
    *,
    tokenizer_factory: Callable[[], RequestTokenizer] | None = None,
) -> int | None:
    """Return the cached prompt length, optionally tokenizing via an injected factory."""
    if req_info is None:
        logger.warning("request tokenization failed, req_info is None")
        return None

    cached_ids = getattr(req_info, "token_ids", None)
    if isinstance(cached_ids, list) and cached_ids:
        return len(cached_ids)

    req_data = req_info.req_data or {}
    messages = req_data.get(OpenAIField.MESSAGES)
    tools = req_data.get(OpenAIField.TOOLS)
    prompt = req_data.get(OpenAIField.PROMPT) if messages is None else None
    if _is_token_id_sequence(prompt):
        if not prompt:
            return None
        req_info.token_ids = list(prompt)
        return len(req_info.token_ids)

    if messages is None and prompt is None:
        return None
    if tokenizer_factory is None:
        logger.debug(
            "request tokenization skipped req_id=%s has_messages=%s has_prompt=%s",
            req_info.req_id,
            messages is not None,
            prompt is not None,
        )
        return None

    encoded_ids: list[int] = []
    tokenizer_manager = None
    try:
        tokenizer_manager = tokenizer_factory()
        if tokenizer_manager is None:
            return None
        if messages is not None:
            encoded_ids = tokenizer_manager.apply_chat_template(messages, tools, req_data=req_data)
        elif prompt is not None:
            encoded_ids = tokenizer_manager.encode(prompt)
    except Exception as error:  # noqa: BLE001
        logger.warning(
            "request tokenization failed req_id=%s error=%s",
            req_info.req_id,
            error,
            exc_info=True,
        )
        return None

    if encoded_ids:
        req_info.token_ids = encoded_ids
        return len(encoded_ids)

    logger.warning(
        "request tokenization unavailable req_id=%s keys=%s has_messages=%s has_prompt=%s tokenizer_ready=%s",
        req_info.req_id,
        sorted(str(key) for key in req_data),
        messages is not None,
        req_data.get(OpenAIField.PROMPT) is not None,
        getattr(tokenizer_manager, "tokenizer", None) is not None,
    )
    return None


def calculate_request_workload(
    role: PDRole,
    req_info: RequestInfo,
    *,
    tokenize: bool = False,
    tokenizer_factory: Callable[[], RequestTokenizer] | None = None,
) -> Workload:
    """Calculate one consistent workload independent of the placement policy.

    Prefill and union roles reuse cached prompt token IDs, or use the injected
    tokenizer factory when local tokenization is enabled. When token IDs are
    unavailable, ``calculate_demand_workload`` supplies the existing non-zero
    heuristic fallback.
    """
    if tokenize and role in (PDRole.ROLE_P, PDRole.ROLE_U):
        get_request_token_length(req_info, tokenizer_factory=tokenizer_factory)
    return calculate_demand_workload(role, req_info)
