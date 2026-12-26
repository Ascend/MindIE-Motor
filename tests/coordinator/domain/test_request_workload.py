# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Tests for policy-independent request workload estimation."""

from pathlib import Path

import pytest

from motor.common.resources.instance import PDRole
from motor.coordinator.domain import request_workload
from motor.coordinator.domain.request_workload import calculate_request_workload, get_request_token_length
from motor.coordinator.models.request import RequestInfo


class _FakeTokenizer:
    def __init__(self):
        self.chat_calls = []
        self.encode_calls = []

    def apply_chat_template(self, messages, tools=None, req_data=None):
        self.chat_calls.append((messages, tools, req_data))
        return [11, 12, 13]

    def encode(self, prompt):
        self.encode_calls.append(prompt)
        return [21, 22, 23, 24]


def _request(req_data=None, *, req_len=80, token_ids=None):
    return RequestInfo(
        req_id="req-workload",
        req_data=req_data or {},
        req_len=req_len,
        token_ids=token_ids,
        api="/v1/chat/completions",
    )


def test_cached_token_ids_skip_injected_tokenizer():
    request = _request(token_ids=[1] * 37)

    def fail_factory():
        raise AssertionError("tokenizer factory must not run for cached token IDs")

    workload = calculate_request_workload(
        PDRole.ROLE_P,
        request,
        tokenize=True,
        tokenizer_factory=fail_factory,
    )

    assert workload.active_tokens == 37.0


def test_render_path_without_token_ids_uses_heuristic_fallback():
    request = _request({"messages": [{"role": "user", "content": "hello"}]}, req_len=80)

    workload = calculate_request_workload(PDRole.ROLE_P, request, tokenize=True)

    assert request.token_ids is None
    assert workload.active_tokens == pytest.approx(80 / 4.0 * 0.0345 + 120.0745)


def test_injected_tokenizer_populates_chat_token_ids():
    tokenizer = _FakeTokenizer()
    request = _request({"messages": [{"role": "user", "content": "hello"}], "tools": [{"type": "function"}]})

    work_length = get_request_token_length(request, tokenizer_factory=lambda: tokenizer)
    workload = calculate_request_workload(
        PDRole.ROLE_U,
        request,
        tokenize=True,
        tokenizer_factory=_FakeTokenizer,
    )

    assert work_length == 3
    assert request.token_ids == [11, 12, 13]
    assert workload.active_tokens == 3.0
    assert len(tokenizer.chat_calls) == 1


def test_injected_tokenizer_populates_text_prompt_ids():
    tokenizer = _FakeTokenizer()
    request = _request({"prompt": "hello"}, req_len=80)

    work_length = get_request_token_length(request, tokenizer_factory=lambda: tokenizer)

    assert work_length == 4
    assert request.token_ids == [21, 22, 23, 24]
    assert tokenizer.encode_calls == ["hello"]


def test_prompt_token_ids_skip_injected_tokenizer():
    request = _request({"prompt": [1, 2, 3, 4, 5]}, token_ids=None)

    def fail_factory():
        raise AssertionError("tokenizer factory must not run for prompt token IDs")

    assert get_request_token_length(request, tokenizer_factory=fail_factory) == 5
    assert request.token_ids == [1, 2, 3, 4, 5]


def test_domain_workload_module_does_not_import_scheduler_policy():
    source = Path(request_workload.__file__).read_text(encoding="utf-8")

    assert "motor.coordinator.scheduler.policy" not in source
