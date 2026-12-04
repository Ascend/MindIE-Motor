# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from copy import deepcopy

import pytest

from motor.coordinator.render.models import TokenizedRequest, TokenizerSource
from motor.coordinator.router.adapters.pd_protocol import (
    ADAPTERS,
    NATIVE_GENERATE_API,
    CoordinationMode,
    EngineEndpointMetadata,
    EngineLegSpec,
    EnginePhase,
    EngineProtocolError,
    GenerationConstraint,
    KVTransferDescriptor,
    LegContext,
    PrefillMetadata,
    SglangProtocolAdapter,
    VllmProtocolAdapter,
)


def _endpoint(host: str, port: int | None = None) -> EngineEndpointMetadata:
    return EngineEndpointMetadata(
        host=host,
        bootstrap_port=port,
    )


def _context(
    *,
    endpoint: EngineEndpointMetadata | None = None,
    peer_endpoint: EngineEndpointMetadata | None = None,
    attempt_seq: int = 2,
    api: str = "/v1/chat/completions",
) -> LegContext:
    return LegContext(
        engine_request_id="engine-1",
        pair_id="pair-1",
        attempt_seq=attempt_seq,
        api=api,
        endpoint=endpoint or _endpoint("prefill.local", 8998),
        peer_endpoint=peer_endpoint,
    )


def test_adapter_registry_is_static():
    assert ADAPTERS["vllm"].coordination_mode is CoordinationMode.HANDOFF
    assert ADAPTERS["sglang"].coordination_mode is CoordinationMode.BOOTSTRAP

    with pytest.raises(TypeError):
        ADAPTERS["other"] = VllmProtocolAdapter()


def test_vllm_prefill_request_matches_native_handoff_contract_without_mutation():
    adapter = VllmProtocolAdapter()
    request = {
        "model": "sql@v1",
        "cache_salt": "session",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": 128,
        "max_completion_tokens": 96,
        "request_id": "client-request-id",
        "rid": "wrong-engine-id",
        "extra": {"nested": [1, 2]},
    }
    original = deepcopy(request)

    engine_request = adapter.build_prefill_request(request, _context())

    assert request == original
    assert engine_request.api == "/v1/chat/completions"
    assert engine_request.body["request_id"] == "engine-1"
    assert engine_request.body["model"] == "sql@v1"
    assert engine_request.body["cache_salt"] == "session"
    assert "rid" not in engine_request.body
    assert engine_request.body["stream"] is False
    assert engine_request.body["max_tokens"] == 1
    assert engine_request.body["max_completion_tokens"] == 1
    assert engine_request.body["min_tokens"] == 1
    assert "stream_options" not in engine_request.body
    assert engine_request.body["kv_transfer_params"] == {
        "do_remote_decode": True,
        "do_remote_prefill": False,
        "remote_engine_id": None,
        "remote_block_ids": None,
        "remote_host": None,
        "remote_port": None,
    }
    engine_request.body["extra"]["nested"].append(3)
    assert request == original


def test_vllm_prefill_does_not_add_max_completion_tokens():
    request = {"max_tokens": 32}

    body = VllmProtocolAdapter().build_prefill_request(request, _context()).body

    assert "max_completion_tokens" not in body


@pytest.mark.parametrize("min_tokens", [None, 0, 2])
def test_vllm_responses_prefill_requires_one_token_without_mutating_client_request(min_tokens: int | None):
    request = {
        "max_output_tokens": 32,
        "max_tokens": 16,
        "max_completion_tokens": 8,
        "stream": True,
        "background": True,
    }
    if min_tokens is not None:
        request["min_tokens"] = min_tokens
    original = deepcopy(request)

    body = (
        VllmProtocolAdapter()
        .build_prefill_request(
            request,
            _context(api="/v1/responses"),
        )
        .body
    )

    assert request == original
    assert body["max_output_tokens"] == 1
    assert body["background"] is False
    assert body["stream"] is False
    assert "max_tokens" not in body
    assert body["min_tokens"] == 1
    assert "max_completion_tokens" not in body


@pytest.mark.parametrize("min_tokens", [None, 0, 2])
def test_vllm_responses_decode_preserves_client_lifecycle_fields(min_tokens: int | None):
    request = {"max_output_tokens": 32, "background": True, "stream": True}
    if min_tokens is not None:
        request["min_tokens"] = min_tokens
    original = deepcopy(request)
    ticket = {"do_remote_prefill": True, "remote_host": "10.0.0.1"}

    body = (
        VllmProtocolAdapter()
        .build_decode_request(
            request,
            _context(api="/v1/responses"),
            PrefillMetadata(handoff_ticket=ticket),
        )
        .body
    )

    assert request == original
    assert body["background"] is True
    assert body["stream"] is True
    assert body["max_output_tokens"] == 32
    assert body.get("min_tokens") == min_tokens
    assert ("min_tokens" in body) == ("min_tokens" in original)
    assert body["kv_transfer_params"] == ticket


def _token_metadata():
    return {
        "request_id": "render-request",
        "model": "glm",
        "sampling_params": {
            "max_tokens": 8,
            "temperature": 0.2,
            "extra_args": {"render_flag": "keep"},
        },
        "features": {"mm_hashes": {"image": ["hash"]}},
        "kv_transfer_params": {"stale": True},
    }


PREFILL_KV = {"do_remote_decode": True, "do_remote_prefill": False}
DECODE_KV = {"do_remote_prefill": True, "remote_host": "10.0.0.1"}


@pytest.mark.parametrize(
    ("builder", "expected_kv", "expected_max_tokens"),
    [
        (
            lambda a, t, m, c: a.build_tokenized_request(
                t,
                m,
                EngineLegSpec(
                    context=c,
                    phase=EnginePhase.PREFILL,
                    generation=GenerationConstraint(max_tokens=1, min_tokens=1),
                    kv_transfer=KVTransferDescriptor(PREFILL_KV),
                ),
            ),
            PREFILL_KV,
            1,
        ),
        (
            lambda a, t, m, c: a.build_tokenized_request(
                t,
                m,
                EngineLegSpec(
                    context=c,
                    phase=EnginePhase.DECODE,
                    kv_transfer=KVTransferDescriptor(DECODE_KV),
                ),
            ),
            DECODE_KV,
            8,
        ),
        (
            lambda a, t, m, c: a.build_tokenized_request(
                t,
                m,
                EngineLegSpec(context=c, phase=EnginePhase.DECODE),
            ),
            None,
            8,
        ),
    ],
)
def test_vllm_tokenized_builders_preserve_metadata_and_shape(builder, expected_kv, expected_max_tokens):
    metadata = _token_metadata()
    metadata.update(model="sql@v1", cache_salt="session")
    metadata["sampling_params"].update(top_k=0, seed=None, logprobs=None)
    original = deepcopy(metadata)
    request = builder(VllmProtocolAdapter(), [10, 20], metadata, _context())

    assert metadata == original
    assert request.api == NATIVE_GENERATE_API
    assert request.body["request_id"] == "engine-1"
    assert request.body["token_ids"] == [10, 20]
    assert request.body["stream"] is False
    assert request.body["sampling_params"]["max_tokens"] == expected_max_tokens
    assert request.body["sampling_params"]["extra_args"]["render_flag"] == "keep"
    assert request.body["sampling_params"]["temperature"] == 0.2
    assert request.body["sampling_params"]["top_k"] == 0
    assert request.body["features"] == metadata["features"]
    assert request.body["model"] == "sql@v1"
    assert request.body["cache_salt"] == "session"
    if expected_max_tokens == 1:
        assert request.body["sampling_params"]["min_tokens"] == 1
    if expected_kv is None:
        assert "kv_transfer_params" not in request.body
        assert "kv_transfer_params" not in request.body["sampling_params"]["extra_args"]
    else:
        assert request.body["kv_transfer_params"] == expected_kv
        assert request.body["sampling_params"]["extra_args"]["kv_transfer_params"] == expected_kv

    null_fields = (
        "presence_penalty",
        "frequency_penalty",
        "repetition_penalty",
        "temperature",
        "top_p",
        "top_k",
        "min_p",
    )
    metadata["sampling_params"].update(dict.fromkeys(null_fields))
    original = deepcopy(metadata)
    params = builder(VllmProtocolAdapter(), [10, 20], metadata, _context()).body["sampling_params"]
    assert set(null_fields).isdisjoint(params)
    assert params["seed"] is None and params["logprobs"] is None
    assert metadata == original


def test_vllm_tokenized_request_requires_render_sampling_params():
    leg = EngineLegSpec(
        context=_context(),
        phase=EnginePhase.PREFILL,
        generation=GenerationConstraint(max_tokens=1, min_tokens=1),
        kv_transfer=KVTransferDescriptor(PREFILL_KV),
    )

    with pytest.raises(EngineProtocolError, match="missing sampling_params"):
        VllmProtocolAdapter().build_tokenized_request([10], {}, leg)


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"choices": "invalid"},
        {"choices": [{}]},
        {"choices": [{"token_ids": [1, True]}]},
    ],
)
def test_vllm_tokenized_decode_rejects_invalid_generate_response(response):
    with pytest.raises(EngineProtocolError, match="invalid"):
        VllmProtocolAdapter().validate_tokenized_decode_response(response)


def test_vllm_prefill_response_returns_copied_ticket_and_usage():
    response = {
        "kv_transfer_params": {
            "do_remote_prefill": True,
            "remote_host": "10.0.0.1",
            "connector_private": {"blocks": [1, 2]},
        },
        "usage": {"prompt_tokens": 8, "details": {"cached_tokens": 4}},
    }

    metadata = VllmProtocolAdapter().parse_prefill_response(response)

    assert metadata.handoff_ticket == response["kv_transfer_params"]
    assert metadata.usage == response["usage"]
    response["kv_transfer_params"]["connector_private"]["blocks"].append(3)
    response["usage"]["details"]["cached_tokens"] = 0
    assert metadata.handoff_ticket["connector_private"]["blocks"] == [1, 2]
    assert metadata.usage["details"]["cached_tokens"] == 4


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({}, "Missing kv_transfer_params"),
        ({"kv_transfer_params": {}}, "Missing kv_transfer_params"),
        ({"kv_transfer_params": {"do_remote_prefill": False}}, "do_remote_prefill must be true"),
    ],
)
def test_vllm_prefill_response_rejects_invalid_handoff(response, message):
    with pytest.raises(EngineProtocolError, match=message) as exc_info:
        VllmProtocolAdapter().parse_prefill_response(response)

    assert exc_info.value.engine_type == "vllm"
    assert exc_info.value.phase == "prefill"


def test_vllm_decode_restores_original_generation_budget_and_copies_ticket():
    adapter = VllmProtocolAdapter()
    request = {
        "model": "sql@v1",
        "cache_salt": "session",
        "stream": True,
        "max_tokens": 128,
        "max_completion_tokens": 96,
        "extra": {"nested": [1]},
    }
    original = deepcopy(request)
    ticket = {"do_remote_prefill": True, "remote_host": "10.0.0.1", "private": {"blocks": [7]}}

    engine_request = adapter.build_decode_request(
        request,
        _context(),
        PrefillMetadata(handoff_ticket=ticket),
    )

    assert request == original
    assert engine_request.body["request_id"] == "engine-1"
    assert engine_request.body["stream"] is True
    assert engine_request.body["max_tokens"] == 128
    assert engine_request.body["max_completion_tokens"] == 96
    assert engine_request.body["model"] == "sql@v1"
    assert engine_request.body["cache_salt"] == "session"
    assert engine_request.body["kv_transfer_params"] == ticket
    engine_request.body["kv_transfer_params"]["private"]["blocks"].append(8)
    assert ticket["private"]["blocks"] == [7]


@pytest.mark.parametrize("metadata", [None, PrefillMetadata(), PrefillMetadata(handoff_ticket={})])
def test_vllm_decode_requires_handoff_ticket(metadata):
    with pytest.raises(EngineProtocolError, match="Missing handoff ticket") as exc_info:
        VllmProtocolAdapter().build_decode_request({}, _context(), metadata)

    assert exc_info.value.phase == "decode"


def test_vllm_declares_internal_response_field():
    assert VllmProtocolAdapter.internal_response_fields == frozenset({"kv_transfer_params"})


def test_sglang_prefill_and_decode_share_prefill_bootstrap_address_and_room():
    adapter = SglangProtocolAdapter()
    prefill_endpoint = _endpoint("prefill.local", 8998)
    decode_endpoint = _endpoint("decode.local", 8999)
    request = {
        "model": "glm",
        "messages": [{"role": "user", "content": "hello"}],
        "request_id": "wrong-engine-id",
        "rid": "client-request-id",
    }
    original = deepcopy(request)
    prefill_context = _context(endpoint=prefill_endpoint, peer_endpoint=decode_endpoint)
    decode_context = _context(endpoint=decode_endpoint, peer_endpoint=prefill_endpoint)

    prefill = adapter.build_prefill_request(request, prefill_context)
    decode = adapter.build_decode_request(request, decode_context, None)

    assert request == original
    assert prefill.body["rid"] == "engine-1"
    assert decode.body["rid"] == "engine-1"
    assert "request_id" not in prefill.body
    assert "request_id" not in decode.body
    assert prefill.body["stream"] is False
    for body in (prefill.body, decode.body):
        assert body["bootstrap_host"] == "prefill.local"
        assert body["bootstrap_port"] == 8998
    assert prefill.body["bootstrap_room"] == decode.body["bootstrap_room"]
    prefill.body["messages"][0]["content"] = "changed"
    assert request == original


def test_sglang_bootstrap_room_is_stable_per_attempt():
    adapter = SglangProtocolAdapter()

    first = adapter.build_prefill_request({}, _context(attempt_seq=2)).body["bootstrap_room"]
    repeated = adapter.build_prefill_request({}, _context(attempt_seq=2)).body["bootstrap_room"]
    retried = adapter.build_prefill_request({}, _context(attempt_seq=3)).body["bootstrap_room"]

    assert first == repeated
    assert first != retried
    assert 0 <= first < 1 << 63


@pytest.mark.parametrize(
    "endpoint",
    [
        EngineEndpointMetadata(host="", bootstrap_port=8998),
        _endpoint("prefill.local"),
        _endpoint("prefill.local", 0),
        _endpoint("prefill.local", 65536),
    ],
)
def test_sglang_prefill_rejects_invalid_bootstrap_endpoint(endpoint):
    with pytest.raises(EngineProtocolError) as exc_info:
        SglangProtocolAdapter().build_prefill_request({}, _context(endpoint=endpoint))

    assert exc_info.value.engine_type == "sglang"
    assert exc_info.value.phase == "prefill"


def test_sglang_decode_requires_prefill_endpoint():
    with pytest.raises(EngineProtocolError, match="Missing prefill endpoint metadata") as exc_info:
        SglangProtocolAdapter().build_decode_request({}, _context(), None)

    assert exc_info.value.phase == "decode"


def test_sglang_prefill_response_copies_usage_without_handoff_ticket():
    response = {"usage": {"prompt_tokens": 8, "details": {"cached_tokens": 4}}}

    metadata = SglangProtocolAdapter().parse_prefill_response(response)

    assert metadata.handoff_ticket is None
    assert metadata.usage == response["usage"]
    response["usage"]["details"]["cached_tokens"] = 0
    assert metadata.usage["details"]["cached_tokens"] == 4


def test_sglang_declares_internal_response_fields():
    assert SglangProtocolAdapter.internal_response_fields == frozenset(
        {"bootstrap_host", "bootstrap_port", "bootstrap_room", "routed_dp_rank"}
    )


def test_sglang_abort_uses_native_request_id():
    request = SglangProtocolAdapter().build_abort_request(_context())

    assert request.api == "abort_request"
    assert request.body == {"rid": "engine-1"}


@pytest.mark.parametrize("port", [None, True, False, "8998", 8998.0, -1, 0, 65536])
@pytest.mark.parametrize("phase", ["prefill", "decode"])
def test_sglang_rejects_invalid_bootstrap_port_on_both_legs(port, phase):
    """Do not send malformed bootstrap metadata to either engine, even on Decode."""
    adapter = SglangProtocolAdapter()
    endpoint = _endpoint("prefill.local", port)
    request = {"messages": [{"role": "user", "content": "hello"}]}
    original = deepcopy(request)

    with pytest.raises(EngineProtocolError, match="invalid prefill bootstrap port") as exc_info:
        if phase == "prefill":
            adapter.build_prefill_request(request, _context(endpoint=endpoint))
        else:
            adapter.build_decode_request(request, _context(peer_endpoint=endpoint), None)

    assert exc_info.value.engine_type == "sglang"
    assert exc_info.value.phase == phase
    assert request == original


@pytest.mark.parametrize("port", [1, 65535])
def test_sglang_bootstrap_port_boundaries_preserve_decode_generation(port):
    """Valid ports and IPv6 hosts survive mapping; only Prefill disables streaming."""
    adapter = SglangProtocolAdapter()
    endpoint = _endpoint("2001:db8::1", port)
    request = {
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": 32,
        "max_completion_tokens": 16,
        "messages": [{"role": "user", "content": "hello"}],
    }
    original = deepcopy(request)
    prefill = adapter.build_prefill_request(request, _context(endpoint=endpoint))
    decode = adapter.build_decode_request(request, _context(peer_endpoint=endpoint), None)

    assert prefill.body["stream"] is False
    assert "stream_options" not in prefill.body
    assert decode.body["stream"] is True
    assert decode.body["stream_options"] == {"include_usage": True}
    for body in (prefill.body, decode.body):
        assert body["bootstrap_port"] == port
        assert body["bootstrap_host"] == endpoint.host
        assert body["max_tokens"] == 32
        assert body["max_completion_tokens"] == 16
    decode.body["messages"][0]["content"] = "changed"
    decode.body["stream_options"]["include_usage"] = False
    assert request == original


@pytest.mark.parametrize("usage", [None, [], "invalid", 0])
def test_sglang_prefill_response_ignores_non_mapping_usage(usage):
    metadata = SglangProtocolAdapter().parse_prefill_response({"usage": usage})

    assert metadata.usage is None
    assert metadata.handoff_ticket is None


def test_vllm_does_not_claim_an_unverified_abort_endpoint():
    assert VllmProtocolAdapter().build_abort_request(_context()) is None


def test_trim_vllm_engine_request_id_strips_openai_prefixes():
    from motor.coordinator.router.adapters.pd_protocol import trim_vllm_engine_request_id

    assert trim_vllm_engine_request_id("chatcmpl-abc") == "abc"
    assert trim_vllm_engine_request_id("cmpl-abc-0") == "abc"
    assert trim_vllm_engine_request_id("cmpl-abc-1") == "abc"
    assert trim_vllm_engine_request_id("cmpl-abc-12") == "abc"
    assert trim_vllm_engine_request_id("generate-tokens-abc#p0") == "abc#p0"
    assert trim_vllm_engine_request_id("generate-tokens-chatcmpl-abc") == "abc"
    assert trim_vllm_engine_request_id("raw-id") == "raw-id"


@pytest.mark.parametrize("api", ["v1/chat/completions", "v1/messages"])
def test_vllm_trigger_decode_request_keeps_generation_and_sets_metaserver(api):
    adapter = VllmProtocolAdapter()
    request = {
        "model": "glm",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
        "max_tokens": 128,
        "rid": "wrong",
    }
    original = deepcopy(request)

    engine_request = adapter.build_trigger_decode_request(
        request, _context(api=api), "http://127.0.0.1:12000/v1/metaserver"
    )

    assert request == original
    assert engine_request.body["request_id"] == "engine-1"
    assert engine_request.body["stream"] is True
    assert engine_request.body["max_tokens"] == 128
    assert engine_request.body["kv_transfer_params"] == {
        "do_remote_decode": False,
        "do_remote_prefill": True,
        "metaserver": "http://127.0.0.1:12000/v1/metaserver",
    }

    ticket = deepcopy(engine_request.body["kv_transfer_params"])
    assert adapter.inject_render_prompt_tokens(
        engine_request.body,
        api,
        [
            TokenizedRequest(prompt_token_ids=[10, 20], tokenizer_source=TokenizerSource.RENDER),
        ],
    )
    assert engine_request.body["kv_transfer_params"] == {**ticket, "prompt_token_ids": [10, 20]}
    assert request == original


def test_vllm_trigger_prefill_request_uses_decode_kv_params():
    adapter = VllmProtocolAdapter()
    request = {"model": "glm", "messages": [], "stream": True, "max_tokens": 32, "max_completion_tokens": 16}
    kv_params = {
        "request_id": "engine-1",
        "do_remote_decode": True,
        "remote_block_ids": [1, 2],
        "remote_host": "10.0.0.2",
        "metaserver": "http://ignored",
    }

    engine_request = adapter.build_trigger_prefill_request(request, _context(), kv_params)

    assert engine_request.body["stream"] is False
    assert engine_request.body["max_tokens"] == 1
    assert engine_request.body["min_tokens"] == 1
    assert engine_request.body["max_completion_tokens"] == 1
    assert engine_request.body["kv_transfer_params"]["do_remote_decode"] is True
    assert engine_request.body["kv_transfer_params"]["do_remote_prefill"] is False
    assert engine_request.body["kv_transfer_params"]["remote_block_ids"] == [1, 2]
    assert "metaserver" not in engine_request.body["kv_transfer_params"]
