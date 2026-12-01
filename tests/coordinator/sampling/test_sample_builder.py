# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from __future__ import annotations

import json
import logging

import motor.coordinator.router.precision_sample.sample_builder as sample_builder_mod
from motor.coordinator.router.precision_sample.sample_builder import (
    build_decode_sample,
)


def _import_build_decode_sample():
    # Same bootstrap pattern as other router tests; see
    # ``tests/coordinator/sampling/test_precision_logprob_cache.py`` for
    # why this indirection is needed.
    return build_decode_sample


def test_build_decode_sample_passes_topk_logprobs_through() -> None:
    bds = _import_build_decode_sample()
    request_info = {
        "cached_prompt_token_ids": [101, 102],
        "cached_output_token_ids": [201, 202, 203],
        "cached_logprobs": [-0.1, -0.2, -0.3],
        "cached_topk_logprobs": [{201: -0.1}, {202: -0.2}, {203: -0.3}],
    }
    sample = bds(
        p_instance_id=1,
        d_instance_id=2,
        request_info=request_info,
        req_id="req-1",
        model="m",
    )
    assert sample.topk_logprobs == [{201: -0.1}, {202: -0.2}, {203: -0.3}]
    assert len(sample.topk_logprobs) == len(sample.output_token_ids)
    assert sample.extra["model"] == "m"


def test_build_decode_sample_uses_safe_structures_instead_of_text() -> None:
    bds = _import_build_decode_sample()
    request_info = {
        "cached_prompt_token_ids": [101, 102],
        "cached_output_token_ids": [201],
        "cached_logprobs": [-0.1],
        "cached_output_text_chunks": ["secret answer"],
    }
    sample = bds(
        p_instance_id=1,
        d_instance_id=2,
        request_info=request_info,
        req_id="req-structure",
        request_structure='{"type": "dict"}',
    )

    assert sample.request_structure == '{"type": "dict"}'
    assert "secret answer" not in sample.output_structure
    assert json.loads(sample.output_structure) == {"type": "stream_text", "chunks": 1, "length": 13}


def test_build_decode_sample_warns_on_length_mismatch(caplog) -> None:
    bds = _import_build_decode_sample()
    request_info = {
        "cached_output_token_ids": [201, 202, 203],
        "cached_topk_logprobs": [{201: -0.1}],  # only 1 of 3
    }
    with caplog.at_level(logging.WARNING, logger=sample_builder_mod.logger.name):
        sample = bds(
            p_instance_id=None,
            d_instance_id=2,
            request_info=request_info,
            req_id="req-mismatch",
        )
    # Sample is still built (checker will fail-open); we just want the
    # mismatch surfaced for ops.
    assert len(sample.topk_logprobs) == 1
    assert len(sample.output_token_ids) == 3
    assert any("topk_logprobs len=1 != output_token_ids len=3" in r.message for r in caplog.records)


def test_build_decode_sample_no_topk_no_warning() -> None:
    """Completion path or empty topk should not trigger a spurious warning."""
    bds = _import_build_decode_sample()
    request_info = {
        "cached_output_token_ids": [201, 202],
        # no cached_topk_logprobs at all
    }
    sample = bds(
        p_instance_id=1,
        d_instance_id=2,
        request_info=request_info,
        req_id="req-no-topk",
    )
    assert not sample.topk_logprobs
    assert sample.output_token_ids == [201, 202]


def test_empty_samples_have_independent_defaults() -> None:
    first = build_decode_sample(None, 2, {}, "empty-1")
    second = build_decode_sample(None, 2, {}, "empty-2")

    assert first.p_instance_id is None
    assert first.d_instance_id == 2
    assert first.req_id == "empty-1"
    assert first.prompt_token_ids == first.output_token_ids == first.logprobs == first.topk_logprobs == []
    assert first.trace_headers == {}
    assert first.extra == {"model": ""}
    assert json.loads(first.output_structure) == {"type": "stream_text", "chunks": 0, "length": 0}
    first.prompt_token_ids.append(98)
    first.output_token_ids.append(99)
    first.logprobs.append(-0.25)
    first.topk_logprobs.append({99: -0.25})
    first.trace_headers["traceparent"] = "sample-trace"
    first.extra["model"] = "changed"
    assert second.prompt_token_ids == []
    assert second.output_token_ids == []
    assert second.logprobs == []
    assert second.topk_logprobs == []
    assert second.trace_headers == {}
    assert second.extra == {"model": ""}


def test_sample_preserves_routing_trace_and_unicode_output_shape() -> None:
    trace_headers = {"traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"}
    sample = build_decode_sample(
        1,
        2,
        {
            "cached_prompt_token_ids": [3],
            "cached_output_token_ids": [4, 5],
            "cached_logprobs": [-0.25, -0.5],
            "cached_output_text_chunks": ["你好", "🌍"],
        },
        "sample-1",
        model="test-model",
        d_infer_base_url="http://localhost:8080",
        trace_headers=trace_headers,
        request_structure='{"type":"chat"}',
    )

    assert sample.prompt_token_ids == [3]
    assert sample.output_token_ids == [4, 5]
    assert sample.logprobs == [-0.25, -0.5]
    assert sample.extra == {"model": "test-model", "d_infer_base_url": "http://localhost:8080"}
    assert sample.trace_headers == {"traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"}
    assert sample.request_structure == '{"type":"chat"}'
    assert json.loads(sample.output_structure) == {"type": "stream_text", "chunks": 2, "length": 3}
