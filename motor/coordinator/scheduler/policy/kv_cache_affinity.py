# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import json
import os
import random
import threading
import time
from pathlib import Path

from motor.common.resources.instance import Instance, PDRole
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.common.resources.endpoint import Endpoint, Workload
from motor.coordinator.domain import InstanceProvider
from motor.coordinator.domain.block_offset_translator import (
    _DSV4_ASSISTANT_MARKER,
    _DSV4_EOS_MARKER,
    _DSV4_USER_MARKER,
    attach_block_offsets,
)
from motor.coordinator.domain.responses_input import responses_scheduling_messages
from motor.coordinator.scheduler.policy.base import BaseSchedulingPolicy
from motor.config.coordinator import (
    AIGW_D_MAX_SEQLEN,
    AIGW_P_MAX_SEQLEN,
    CoordinatorConfig,
    CONTEXT_BUDGET_ON,
    KV_AFFINITY_MODE_LOAD_GATED,
    KV_AFFINITY_MODE_UNIFIED,
    SchedulerConfig,
)
from motor.common.logger import get_logger
from motor.coordinator.models.constants import OpenAIField
from motor.coordinator.models.request import RequestInfo
from motor.coordinator.api_client.conductor_api_client import (
    ConductorApiClient,
    TENANT_ID,
    conductor_instance_id,
)
from motor.coordinator.scheduler.policy.utils import (
    preprocess_input,
    preprocess_messages_for_dsv4,
    preprocess_messages_for_standard,
)

__all__ = ["KvCacheAffinityPolicy", "TokenizerManager", "adapt_context_budget"]

logger = get_logger(__name__)

# Endpoints kept by the load-gated mode when kv_affinity.load_gate_topn is left unset (0).
_DEFAULT_LOAD_GATE_TOPN = 2
_TOKENIZER_LOAD_RETRY_SECONDS = 30.0


def adapt_context_budget(
    req_info: RequestInfo,
    config: CoordinatorConfig,
) -> None:
    """Clamp the active output-token limit before routing, independent of scheduler type."""
    if config.context_budget_mode != CONTEXT_BUDGET_ON:
        return

    req_data = req_info.req_data
    parameters = (
        (OpenAIField.MAX_COMPLETION_TOKENS, OpenAIField.MAX_TOKENS)
        if OpenAIField.MESSAGES in req_data
        else (OpenAIField.MAX_TOKENS,)
    )
    for parameter in parameters:
        requested_tokens = req_data.get(parameter)
        if isinstance(requested_tokens, int) and not isinstance(requested_tokens, bool) and requested_tokens > 0:
            break
    else:
        return

    aigw_model = config.get_aigw_models() or {}
    context_limits = [
        value
        for value in (
            aigw_model.get(AIGW_P_MAX_SEQLEN),
            aigw_model.get(AIGW_D_MAX_SEQLEN),
        )
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
    ]
    if not context_limits:
        return

    token_ids = KvCacheAffinityPolicy._ensure_token_ids(req_info)
    if not token_ids:
        return

    max_model_len = min(context_limits)
    available_tokens = max_model_len - len(token_ids)
    if available_tokens < 1:
        return

    effective_tokens = min(requested_tokens, available_tokens)
    req_data[parameter] = effective_tokens
    if effective_tokens < requested_tokens:
        logger.info(
            "Context budget clamped req_id=%s parameter=%s requested=%d effective=%d prompt_tokens=%d max_model_len=%d",
            req_info.req_id,
            parameter,
            requested_tokens,
            effective_tokens,
            len(token_ids),
            max_model_len,
        )
    elif requested_tokens > 0:
        logger.info(
            "Request %s total tokens (%d input + %d output = %d) fits model max context length (%d); output field %s.",
            req_info.req_id,
            len(token_ids),
            requested_tokens,
            len(token_ids) + requested_tokens,
            max_model_len,
            parameter,
        )


class KvCacheAffinityPolicy(BaseSchedulingPolicy):
    """
    KvCache Affinity Scheduler Policy implementation.
    Selects instances and endpoints in a kvcache-affinity fashion.
    """

    def __init__(self, instance_provider: InstanceProvider):
        super().__init__(instance_provider=instance_provider)

        logger.info("KvCacheAffinityPolicy started.")

    @staticmethod
    def select_endpoint_candidates_from_list(
        instances: list[Instance],
        req_info: RequestInfo,
        mode: str = KV_AFFINITY_MODE_UNIFIED,
        overlap_credit: float = 1.0,
        prefill_load_scale: float = 1.0,
        load_weight: float = 1.0,
        load_gate_topn: int = 0,
        w_npu: float = 1.0,
        w_cpu: float = 1.0,
        w_disk: float = 0.0,
        w_cpu_remote: float = 0.0,
        w_disk_remote: float = 0.0,
        hit_rate_threshold: float = 0.0,
        top_k: int = 1,
    ) -> list[tuple[Instance, Endpoint, float]] | None:
        """
        Rank prefill (instance, endpoint) candidates by KV-cache prefix affinity, best first.

        Returns up to ``top_k`` ``(instance, endpoint, score)`` tuples ordered best-first (lower
        score = better), or ``None`` / ``[]`` to let the caller fall back. ``None`` means the
        conductor result is unusable; ``[]`` means affinity declined the request (hit rate at or
        below ``hit_rate_threshold``) and the caller should use load_balance without treating it
        as a conductor failure. The worker proposes this ranked set to the scheduler; the
        scheduler may re-pick among them by its authoritative (fresh) workload ledger -- so
        spreading a burst across the top candidates is the scheduler's job, not a client-local
        in-flight overlay.

        Two modes, chosen explicitly by ``mode``:

        * ``"unified"`` (default): a single score that fuses affinity and live load.
          Every reported endpoint is scored by
          ``prefill_load_scale * max(0, isl - overlap_credit * matched_tokens)
          + load_weight * workload_score`` (all terms in token units); the lowest scores win. With
          ``load_weight == 0`` this degenerates to pure prefix-affinity (longest prefix wins).
        * ``"load_gated"``: a two-stage "load first, affinity second" selection. Only the
          ``load_gate_topn`` least-loaded endpoints survive (defaulting to 2 when unset), and among
          those the longest cached prefixes rank first. A *hard* load bound -- affinity can never
          pull the request onto an endpoint outside the least-loaded set.

        Fast path: a prompt shorter than one KV block can never produce a cached-prefix hit (the
        conductor indexer hashes only whole blocks), so the blocking conductor round-trip is
        skipped and the ranking runs against an all-zero match map -- identical to what an all-zero
        conductor response would yield, but without the network call.

        :param instances: candidate prefill instances.
        :param req_info: request whose prompt/messages drive the conductor prefix query.
        :param mode: ``"unified"`` (default) or ``"load_gated"``; unknown values fall back to
            ``"unified"``.
        :param overlap_credit: how much a cached prefix discounts prefill work (default 1.0).
        :param prefill_load_scale: weight of the (discounted) prefill cost (default 1.0).
        :param load_weight: weight of the endpoint's current workload in the unified score
            (default 1.0); 0 makes the unified score affinity-only.
        :param load_gate_topn: number of least-loaded endpoints kept by the ``"load_gated"`` mode
            before the affinity ranking; 0 (default) falls back to 2. Ignored by ``"unified"``.
        :param w_npu: weight for exclusive NPU matched blocks (default 1.0).
        :param w_cpu: weight for exclusive local CPU matched blocks (default 1.0).
        :param w_disk: weight for exclusive local Disk matched blocks (default 0.0).
        :param w_cpu_remote: weight for pool-global CPU blocks beyond the local
            coverage (default 0.0, so shared-pool hits do not affect scoring).
        :param w_disk_remote: weight for pool-global Disk blocks beyond the local
            coverage (default 0.0).
        :param hit_rate_threshold: require ``max(matched_tokens) / prompt_tokens`` strictly
            greater than this value before keeping affinity routing. ``0`` (default) disables
            the gate. Values in ``(0, 1]`` fall back to load_balance when the best prefix hit
            rate is at or below the threshold.
        :param top_k: maximum number of ranked candidates to return (>=1).
        :returns: best-first ``[(instance, endpoint, score), ...]``, ``[]`` to fall back to
            load_balance after a low hit rate, or ``None`` when the conductor result is missing.
        """
        encoded_ids = KvCacheAffinityPolicy._ensure_token_ids(req_info)

        block_size = KvCacheAffinityPolicy._conductor_block_size()
        if block_size > 0 and len(encoded_ids) < block_size:
            # Sub-block prompt: the indexer hashes only whole blocks, so a query can only ever
            # report a zero match. Skip the blocking HTTP round-trip and rank against an all-zero
            # match map -- identical to what the conductor would return for this prompt, but
            # without the network cost.
            tenant = {conductor_instance_id(inst): {"DP": {}} for inst in instances}
        else:
            rsp = ConductorApiClient.query_conductor(instances, encoded_ids, cache_identity=req_info.cache_identity)
            tenant = rsp.get(TENANT_ID, None)
            if tenant is None:
                logger.warning(
                    "kv_cache_affinity: conductor query returned no tenant data (tenant_id=%s, instances=%d)",
                    TENANT_ID,
                    len(instances),
                )
                return None

        if mode == KV_AFFINITY_MODE_LOAD_GATED:
            topn = load_gate_topn if (load_gate_topn and load_gate_topn > 0) else _DEFAULT_LOAD_GATE_TOPN
            return KvCacheAffinityPolicy._select_load_gated(
                instances,
                tenant,
                len(encoded_ids),
                overlap_credit,
                topn,
                top_k,
                req_info=req_info,
                w_npu=w_npu,
                w_cpu=w_cpu,
                w_disk=w_disk,
                w_cpu_remote=w_cpu_remote,
                w_disk_remote=w_disk_remote,
                block_size=block_size,
                hit_rate_threshold=hit_rate_threshold,
            )

        # "unified" (default); unknown modes fall through here too.
        return KvCacheAffinityPolicy._select_with_load(
            instances,
            tenant,
            len(encoded_ids),
            overlap_credit,
            prefill_load_scale,
            load_weight,
            top_k,
            req_info=req_info,
            w_npu=w_npu,
            w_cpu=w_cpu,
            w_disk=w_disk,
            w_cpu_remote=w_cpu_remote,
            w_disk_remote=w_disk_remote,
            block_size=block_size,
            hit_rate_threshold=hit_rate_threshold,
        )

    @staticmethod
    def select_endpoint_from_list(
        instances: list[Instance],
        req_info: RequestInfo,
        mode: str = KV_AFFINITY_MODE_UNIFIED,
        overlap_credit: float = 1.0,
        prefill_load_scale: float = 1.0,
        load_weight: float = 1.0,
        load_gate_topn: int = 0,
        w_npu: float = 1.0,
        w_cpu: float = 1.0,
        w_disk: float = 0.0,
        w_cpu_remote: float = 0.0,
        w_disk_remote: float = 0.0,
        hit_rate_threshold: float = 0.0,
    ) -> tuple[Instance, Endpoint] | None:
        """
        Single-result convenience wrapper over :meth:`select_endpoint_candidates_from_list`.

        Returns the best ``(instance, endpoint)`` or ``None``. Prefer the candidates method when
        the scheduler should be allowed to re-pick among the top candidates by fresh load.
        """
        ranked = KvCacheAffinityPolicy.select_endpoint_candidates_from_list(
            instances,
            req_info,
            mode=mode,
            overlap_credit=overlap_credit,
            prefill_load_scale=prefill_load_scale,
            load_weight=load_weight,
            load_gate_topn=load_gate_topn,
            w_npu=w_npu,
            w_cpu=w_cpu,
            w_disk=w_disk,
            w_cpu_remote=w_cpu_remote,
            w_disk_remote=w_disk_remote,
            hit_rate_threshold=hit_rate_threshold,
            top_k=1,
        )
        if not ranked:
            return None
        instance, endpoint, _score = ranked[0]
        return (instance, endpoint)

    @staticmethod
    def unhit_prefill_workload(
        req_info: RequestInfo | None,
        instance_id: int,
        endpoint_id: int,
        overlap_credit: float = 1.0,
    ) -> "Workload | None":
        """
        Compute the prefill workload that a kv_cache_affinity allocation adds to an endpoint:
        only the *unhit* (cache-missed) prefix tokens, never the full input length.

        When a request's prompt prefix is already cached on the endpoint, only the tail that is
        NOT cached does real prefill work. Charging the full input would over-state the endpoint
        load and skew load-aware scheduling -- the whole point of KV affinity is that a cached
        prefix is cheap. The unhit token count comes from the affinity debug stashed at selection
        time (``(matched_tokens, load_cost, prefill_cost, tier_hit)``); ``prefill_cost`` is used
        when available (unified mode), otherwise ``isl - overlap_credit * matched_tokens``.

        Returns None when the request carries no affinity info for this endpoint, so callers can
        fall back to the demand workload.
        """
        debug = getattr(req_info, "kv_affinity_debug", None)
        if not isinstance(debug, dict):
            return None
        rec = debug.get((instance_id, endpoint_id))
        if not isinstance(rec, (tuple, list)) or len(rec) < 2:
            return None
        matched_tokens = rec[0]
        prefill_cost = rec[2] if len(rec) > 2 else None
        if prefill_cost is not None:
            unhit = max(0.0, float(prefill_cost))
        else:
            token_ids = getattr(req_info, "token_ids", None)
            isl = len(token_ids) if isinstance(token_ids, list) and token_ids else 0
            unhit = max(0.0, isl - overlap_credit * float(matched_tokens))
        return Workload(active_kv_cache=unhit, active_tokens=unhit)

    @staticmethod
    def _ensure_token_ids(req_info: RequestInfo) -> list[int]:
        """
        Tokenize the prompt once and cache it on ``req_info.token_ids`` for reuse.

        The same token ids feed context budgeting, the conductor prefix query, prefill cost,
        and workload accounting. Returns the cached list when already present so a request is
        tokenized at most once.
        """
        cached = getattr(req_info, "token_ids", None)
        engine_cached = getattr(req_info, "engine_token_ids", None)
        if isinstance(engine_cached, list):
            return engine_cached
        if isinstance(cached, list):
            return cached
        encoded_ids: list[int] = []
        messages = req_info.req_data.get(OpenAIField.MESSAGES, None)
        tools = req_info.req_data.get(OpenAIField.TOOLS, None)
        is_responses_request = req_info.effective_entry_api() == "v1/responses"
        if messages is None and is_responses_request:
            messages = responses_scheduling_messages(req_info.req_data)
        try:
            if messages is not None:
                tokenizer_manager = TokenizerManager()
                encoded_ids = tokenizer_manager.apply_chat_template(messages, tools, req_data=req_info.req_data)
                if not is_responses_request and getattr(req_info, "_hint_block_offsets_attached", False) is not True:
                    attach_block_offsets(req_info, messages, tools, tokenizer=tokenizer_manager.tokenizer)
            else:
                prompt = req_info.req_data.get(OpenAIField.PROMPT, None)
                if isinstance(prompt, str):
                    encoded_ids = TokenizerManager().encode(prompt)
                elif (
                    isinstance(prompt, list)
                    and prompt
                    and all(isinstance(token_id, int) and not isinstance(token_id, bool) for token_id in prompt)
                ):
                    encoded_ids = prompt.copy()
                elif prompt is not None:
                    logger.info(
                        "kv_cache_affinity: unsupported prompt type %s; falling back to load_balance",
                        type(prompt).__name__,
                    )
        except Exception as e:
            logger.warning("kv_cache_affinity tokenization failed; falling back to load_balance: %s", e)
            encoded_ids = []
        if not isinstance(encoded_ids, list) or any(
            not isinstance(token_id, int) or isinstance(token_id, bool) for token_id in encoded_ids
        ):
            logger.warning("kv_cache_affinity tokenizer returned invalid token ids; falling back to load_balance")
            encoded_ids = []
        try:
            req_info.token_ids = encoded_ids
        except Exception as e:  # pragma: no cover - req_info may be immutable in some callers
            logger.debug("Could not cache token_ids on req_info: %s", e)
        logger.debug(
            "kv_affinity tokenize ok: msgs=%d tools=%d encoded_ids=%d",
            len(messages) if isinstance(messages, list) else 0,
            len(tools) if isinstance(tools, list) else 0,
            len(encoded_ids),
        )
        return encoded_ids

    @staticmethod
    def _conductor_block_size() -> int:
        """
        Configured KV block size (tokens per block); 0 when unknown so the fast path stays off.

        Used to skip the conductor round-trip for prompts shorter than one block (which can never
        hit a cached prefix). Defensive on purpose: any config hiccup returns 0, which disables the
        skip (no behavior change) rather than raising on the selection hot path.
        """
        try:
            bs = int(ConductorApiClient.coordinator_config.scheduler_config.kv_conductor_config.block_size)
            return bs if bs > 0 else 0
        except Exception as e:  # pragma: no cover - config shape guard
            logger.debug("Could not read conductor block_size: %s", e)
            return 0

    @staticmethod
    def _global_only_raw(cpu_global_hit: int, disk_global_hit: int) -> dict:
        """Synthetic DP payload for a DP that only has pool-global coverage.

        A DP absent from the conductor response has no local HBM/CPU/Disk
        coverage; the shared pool's instance-root hit is its entire match.
        """
        return {
            "npu_blocks": 0,
            "cpu_blocks": 0,
            "disk_blocks": 0,
            "npu_end": 0,
            "cpu_end": 0,
            "disk_end": 0,
            "cpu_global_hit": int(cpu_global_hit),
            "disk_global_hit": int(disk_global_hit),
        }

    @staticmethod
    def _remote_matched_blocks(matched_raw: object) -> tuple[int, int]:
        """Derive disjoint remote CPU/Disk blocks from local ends, local counts, and global hits.

        The conductor reports pool-global hits exclusive against NPU (CPU) and
        max(NPU, global CPU) (Disk), while ``cpu_blocks`` / ``disk_blocks`` may
        include scattered locally owned blocks inside the global prefix (and
        non-overlapping local contiguous Disk coverage below ``cpu_global_end``).
        Bound remote counts by both the unreached tail beyond ``local_end`` and
        the remaining global budget after subtracting locally owned blocks so no
        local block is double-counted as remote and local Disk under remote CPU
        does not erase remote Disk beyond ``cpu_global_end``.
        """
        if not isinstance(matched_raw, dict):
            return 0, 0
        cpu_global = int(matched_raw.get("cpu_global_hit", 0) or 0)
        disk_global = int(matched_raw.get("disk_global_hit", 0) or 0)
        if cpu_global <= 0 and disk_global <= 0:
            return 0, 0
        npu_end = matched_raw.get("npu_end")
        cpu_end = matched_raw.get("cpu_end")
        disk_end = matched_raw.get("disk_end")
        if npu_end is None or cpu_end is None or disk_end is None:
            return 0, 0
        npu_end = int(npu_end or 0)
        cpu_end_i = int(cpu_end or 0)
        disk_end_i = int(disk_end or 0)
        local_end = max(npu_end, cpu_end_i, disk_end_i)
        cpu_blocks = int(matched_raw.get("cpu_blocks", 0) or 0)
        disk_blocks = int(matched_raw.get("disk_blocks", 0) or 0)
        cpu_global_end = npu_end + cpu_global
        disk_global_end = max(npu_end, cpu_global_end) + disk_global
        local_disk_below_cpu_global = min(
            disk_blocks,
            max(0, min(disk_end_i, cpu_global_end) - max(npu_end, cpu_end_i)),
        )
        cpu_remote = min(
            max(0, cpu_global_end - local_end),
            max(0, cpu_global - cpu_blocks),
            max(0, cpu_global_end - (npu_end + cpu_blocks + local_disk_below_cpu_global)),
        )
        disk_remote = min(
            max(0, disk_global_end - max(local_end, cpu_global_end)),
            max(0, disk_global_end - (npu_end + cpu_blocks + disk_blocks + cpu_remote)),
        )
        return cpu_remote, disk_remote

    @staticmethod
    def _has_non_scattered_dp_entry(dp_map: object) -> bool:
        """Return True if ``dp_map`` has legacy rows or at least one contiguous local hit.

        When ``global_hit=true`` is enabled for observability only (both remote
        weights are 0), the conductor may still emit a DP row with all ``*_end``
        equal to 0 solely for scattered cross-node blocks. Ignore such rows when
        deciding whether affinity has local signal so scheduling still falls
        back cleanly to ``load_balance``.
        """
        if not isinstance(dp_map, dict) or not dp_map:
            return True
        for raw in dp_map.values():
            if not isinstance(raw, dict):
                return True
            if "npu_end" not in raw and "cpu_end" not in raw and "disk_end" not in raw:
                return True
            if (
                int(raw.get("npu_end", 0) or 0) > 0
                or int(raw.get("cpu_end", 0) or 0) > 0
                or int(raw.get("disk_end", 0) or 0) > 0
            ):
                return True
        return False

    @staticmethod
    def _matched_raw_for_endpoint(
        dp_map: dict,
        endpoint: Endpoint,
        fold_engine_dps: bool,
        instance_global: tuple[int, int] = (0, 0),
        remote_fold_weights: tuple[float, float] = (0.0, 0.0),
    ) -> tuple[object, int | None]:
        """Return the conductor DP payload and, when folded, the winning DP rank.

        When the instance exposes a single HTTP port, take the best match
        across every engine DP the conductor reported and return that rank so
        the SGLang prefill request can be pinned. Multi-endpoint instances keep
        the 1:1 ``endpoint.id`` mapping and return no rank.

        DPs absent from the response still share the pool: substitute a
        synthetic payload carrying the instance-level root hit. When the
        instance has no local entry at all, ``dp_map`` is empty and the folded
        endpoint id is the only rank, which is fine because any DP can fetch a
        shared-pool prefix. A missing DP has no local HBM/CPU/Disk context, so
        the root is already its maximum; do not borrow another DP's
        tail-seeding result, which would over-credit the cold DP.

        Real DP payloads win ties against the synthetic instance-root payload:
        the synthetic row has no local HBM/CPU/Disk context, so pinning to a
        real DP with an equal score is always at least as good.
        """

        def _raw_for(rank_key: str) -> object:
            raw = dp_map.get(rank_key, 0)
            if not isinstance(raw, dict):
                if instance_global[0] > 0 or instance_global[1] > 0:
                    return KvCacheAffinityPolicy._global_only_raw(*instance_global)
                return raw
            if "cpu_global_hit" not in raw and "disk_global_hit" not in raw:
                raw = dict(raw)
                raw["cpu_global_hit"] = int(instance_global[0])
                raw["disk_global_hit"] = int(instance_global[1])
            return raw

        if not fold_engine_dps:
            return _raw_for(f"{endpoint.id}"), None
        best_raw: object = 0
        best_tokens = -1
        best_rank: int | None = None
        for rank_key in dp_map:
            candidate_raw = _raw_for(rank_key)
            tokens = KvCacheAffinityPolicy._weighted_matched_tokens(
                candidate_raw, 1, 1.0, 1.0, 1.0, *remote_fold_weights
            )
            if tokens > best_tokens:
                best_tokens = tokens
                best_raw = candidate_raw
                try:
                    best_rank = int(rank_key)
                except (TypeError, ValueError):
                    best_rank = None
        if best_tokens <= 0:
            # No real DP matched. Fall back to the instance-root hit, which
            # applies to every DP; the folded endpoint id is the pin target.
            if instance_global[0] > 0 or instance_global[1] > 0:
                best_raw = KvCacheAffinityPolicy._global_only_raw(*instance_global)
                best_rank = (
                    endpoint.id
                    if KvCacheAffinityPolicy._weighted_matched_tokens(best_raw, 1, 1.0, 1.0, 1.0, *remote_fold_weights)
                    > 0
                    else None
                )
            else:
                best_raw = 0
                best_rank = None
        return best_raw, best_rank

    @staticmethod
    def _weighted_matched_tokens(
        matched_raw: object,
        block_size: int,
        w_npu: float,
        w_cpu: float,
        w_disk: float,
        w_cpu_remote: float = 0.0,
        w_disk_remote: float = 0.0,
    ) -> int:
        """
        Score a DP match for affinity.

        Prefer exclusive ``*_blocks`` × tier weights × ``block_size``. When a
        lower tier's remote weight is disabled (``<= 0``) and ``*_end`` fields
        are present, clamp that tier back to strict local contiguous coverage so
        scattered cross-node blocks sitting behind unreachable remote gaps are
        never credited. When remote weights are enabled, add disjoint remote
        blocks at their own weights. Fall back to conductor ``matched_tokens``
        (or a plain int) when blocks are unavailable.
        """
        if isinstance(matched_raw, dict):
            npu = matched_raw.get("npu_blocks")
            cpu = matched_raw.get("cpu_blocks")
            disk = matched_raw.get("disk_blocks")
            if npu is not None or cpu is not None or disk is not None:
                if block_size > 0:
                    npu_val = int(npu or 0)
                    cpu_val = int(cpu or 0)
                    disk_val = int(disk or 0)
                    npu_end = matched_raw.get("npu_end")
                    cpu_end = matched_raw.get("cpu_end")
                    disk_end = matched_raw.get("disk_end")
                    if npu_end is not None and cpu_end is not None and disk_end is not None:
                        npu_e = int(npu_end or 0)
                        cpu_e = int(cpu_end or 0)
                        disk_e = int(disk_end or 0)
                        if w_cpu_remote <= 0:
                            cpu_val = min(cpu_val, max(0, cpu_e - npu_e))
                        if w_disk_remote <= 0:
                            disk_val = min(disk_val, max(0, disk_e - max(npu_e, cpu_e)))
                    effective = float(npu_val) * w_npu + float(cpu_val) * w_cpu + float(disk_val) * w_disk
                    if w_cpu_remote > 0 or w_disk_remote > 0:
                        cpu_remote, disk_remote = KvCacheAffinityPolicy._remote_matched_blocks(matched_raw)
                        effective += float(cpu_remote) * w_cpu_remote + float(disk_remote) * w_disk_remote
                    return int(round(effective * block_size))
            return int(matched_raw.get("matched_tokens", 0) or 0)
        return int(matched_raw or 0)

    @staticmethod
    def _tier_hit_tokens(
        matched_raw: object,
        block_size: int,
        include_remote_cpu: bool = False,
        include_remote_disk: bool = False,
    ) -> tuple[int, int, int] | None:
        """Return cumulative HBM/CPU/Disk hit tokens for the scheduled log.

        Prefer absolute ``*_end`` coverage so a same-prefix CPU replica is visible
        even when exclusive ``cpu_blocks`` is 0, and anchor non-zero scattered
        ``cpu_blocks`` / ``disk_blocks`` on top of upstream tier coverage end.
        When shared-pool remote weights are active, reflect ``cpu_global_hit`` /
        ``disk_global_hit`` beyond local coverage so operators do not misread
        cross-node L2 hits as 0. Fall back to exclusive ``*_blocks``. Scoring
        still uses exclusive blocks via ``_weighted_matched_tokens``.
        """
        if not isinstance(matched_raw, dict) or block_size <= 0:
            return None
        npu_end = matched_raw.get("npu_end")
        cpu_end = matched_raw.get("cpu_end")
        disk_end = matched_raw.get("disk_end")
        if npu_end is not None or cpu_end is not None or disk_end is not None:
            npu_cov = int(npu_end or 0)
            cpu_blocks = int(matched_raw.get("cpu_blocks", 0) or 0)
            disk_blocks = int(matched_raw.get("disk_blocks", 0) or 0)
            cpu_cov = max(int(cpu_end or 0), npu_cov + cpu_blocks) if cpu_blocks > 0 else int(cpu_end or 0)
            disk_cov = (
                max(int(disk_end or 0), max(npu_cov, cpu_cov) + disk_blocks) if disk_blocks > 0 else int(disk_end or 0)
            )
            cpu_global = int(matched_raw.get("cpu_global_hit", 0) or 0)
            if include_remote_cpu and cpu_global > 0:
                cpu_cov = max(cpu_cov, npu_cov + cpu_global)
            if include_remote_disk:
                disk_global = int(matched_raw.get("disk_global_hit", 0) or 0)
                if disk_global > 0:
                    cpu_global_base = max(cpu_cov, npu_cov + max(0, cpu_global))
                    disk_cov = max(disk_cov, max(npu_cov, cpu_global_base) + disk_global)
            return (
                npu_cov * block_size,
                cpu_cov * block_size,
                disk_cov * block_size,
            )
        npu = matched_raw.get("npu_blocks")
        cpu = matched_raw.get("cpu_blocks")
        disk = matched_raw.get("disk_blocks")
        if npu is None and cpu is None and disk is None:
            return None
        return (
            int(npu or 0) * block_size,
            int(cpu or 0) * block_size,
            int(disk or 0) * block_size,
        )

    @staticmethod
    def _collect_load_candidates(
        instances: list[Instance],
        tenant: dict,
        isl: int,
        overlap_credit: float,
        w_npu: float = 1.0,
        w_cpu: float = 1.0,
        w_disk: float = 0.0,
        w_cpu_remote: float = 0.0,
        w_disk_remote: float = 0.0,
        block_size: int = 0,
        req_info: RequestInfo | None = None,
    ) -> tuple[
        list[tuple[float, int, float, Instance, Endpoint, tuple[int, int, int] | None, int]],
        bool,
        dict,
    ]:
        """
        Build the per-endpoint scoring tuples shared by the load-aware selection modes.

        Each candidate is ``(load_cost, matched_tokens, prefill_cost, instance, endpoint,
        tier_hit_tokens, unweighted_matched_tokens)`` where ``load_cost`` is the SHM-reported
        live workload, ``matched_tokens`` is the tier-weighted affinity match capped at the
        prompt, ``tier_hit_tokens`` is ``(hbm, cpu, disk)`` exclusive hit token counts when the
        conductor reports per-medium blocks, and ``unweighted_matched_tokens`` is the coverage
        used for predicted-vs-actual attribution. Returns ``(candidates, any_instance,
        routed_dp_ranks)``;
        ``any_instance`` is True when the conductor tenant map contains at least one of *our*
        instances, or when pool-global remote matching is enabled and the tenant reports a
        shared-pool hit (fall back to load_balance otherwise). Instances absent from a partial
        tenant map are scored as zero-match rather than skipped, so they can still win on load
        when other instances already have KV indexes; with remote weights enabled their
        synthetic payload carries the tenant-root global hit.
        """
        candidates: list[tuple[float, int, float, Instance, Endpoint, tuple[int, int, int] | None, int]] = []
        routed_dp_ranks: dict[tuple, int] = {}
        remote_enabled = w_cpu_remote > 0 or w_disk_remote > 0
        tenant_global = (
            KvCacheAffinityPolicy._tenant_global_hits(tenant, w_cpu_remote, w_disk_remote) if remote_enabled else (0, 0)
        )
        any_instance = remote_enabled and (tenant_global[0] > 0 or tenant_global[1] > 0)
        # Fold with the configured remote weights, so the pinned DP maximizes
        # the same objective as the final matched_tokens score. A disabled
        # remote tier contributes 0 and cannot pull the pin onto another DP.
        remote_fold_weights = (w_cpu_remote, w_disk_remote)
        for instance in instances:
            # The conductor tenant map is index-driven: instances with no cached KV blocks
            # are absent. Treat absence as "zero match" instead of skipping, otherwise an
            # instance can never be picked (no blocks -> not in map -> never scored ->
            # never gets blocks), locking all traffic onto the already-indexed instances.
            instance_data = tenant.get(conductor_instance_id(instance))
            if instance_data is None:
                instance_data = {"DP": {}}
                instance_global = tenant_global
            else:
                if remote_enabled or KvCacheAffinityPolicy._has_non_scattered_dp_entry(instance_data.get("DP")):
                    any_instance = True
                instance_global = (
                    (
                        int(instance_data.get("cpu_global_hit", tenant_global[0]) or 0) if w_cpu_remote > 0 else 0,
                        int(instance_data.get("disk_global_hit", tenant_global[1]) or 0) if w_disk_remote > 0 else 0,
                    )
                    if remote_enabled
                    else (0, 0)
                )
            dp_map = instance_data.get("DP", {})
            # get_all_endpoints() is the canonical accessor: it flattens the per-DP map and
            # already excludes headless endpoints / respects enable_multi_endpoints.
            endpoints = list(instance.get_all_endpoints())
            # SGLang (and any single-HTTP / multi-DP engine) publishes one ZMQ
            # stream per engine DP. Fold those ranks onto the only routable
            # HTTP endpoint so instance pick can see hits on DP>0.
            fold_engine_dps = len(endpoints) == 1
            for ep in endpoints:
                matched_raw, folded_rank = KvCacheAffinityPolicy._matched_raw_for_endpoint(
                    dp_map,
                    ep,
                    fold_engine_dps,
                    instance_global,
                    remote_fold_weights,
                )
                matched = KvCacheAffinityPolicy._weighted_matched_tokens(
                    matched_raw,
                    block_size,
                    w_npu,
                    w_cpu,
                    w_disk,
                    w_cpu_remote,
                    w_disk_remote,
                )
                # Cap at the prompt length as a safety bound, since a matched prefix
                # cannot be longer than the prompt itself.
                matched_tokens = min(matched, isl) if isl > 0 else 0
                # Unweighted coverage is the prediction compared with the
                # engine's actual cached tokens; the weighted value above is a
                # scheduling score and must not be used for prediction-mismatch
                # attribution. Remote media count at 1.0 only when their remote
                # weight is enabled; a disabled medium must not inflate the
                # prediction and trigger false mismatches.
                unweighted = KvCacheAffinityPolicy._weighted_matched_tokens(
                    matched_raw,
                    block_size,
                    1.0,
                    1.0,
                    1.0,
                    1.0 if w_cpu_remote > 0 else 0.0,
                    1.0 if w_disk_remote > 0 else 0.0,
                )
                unweighted_tokens = min(unweighted, isl) if isl > 0 else 0
                if fold_engine_dps and folded_rank is not None and matched_tokens > 0:
                    routed_dp_ranks[(instance.id, ep.id)] = folded_rank
                prefill_cost = max(0.0, isl - overlap_credit * matched_tokens)
                load_cost = ep.workload.calculate_workload_score()
                tier_hit = KvCacheAffinityPolicy._tier_hit_tokens(
                    matched_raw,
                    block_size,
                    include_remote_cpu=w_cpu_remote > 0,
                    include_remote_disk=w_disk_remote > 0,
                )
                candidates.append((load_cost, matched_tokens, prefill_cost, instance, ep, tier_hit, unweighted_tokens))
        KvCacheAffinityPolicy._set_routed_dp_ranks(req_info, routed_dp_ranks)
        return candidates, any_instance, routed_dp_ranks

    @staticmethod
    def _tenant_global_hits(
        tenant: dict,
        w_cpu_remote: float = 1.0,
        w_disk_remote: float = 1.0,
    ) -> tuple[int, int]:
        """Largest enabled pool-root CPU/Disk hit across the tenant's instances.

        The pool-global root walk is shared by every instance, so the maximum
        is a safe fallback for candidate instances absent from the sparse
        response. Media whose remote weight is zero are reported as 0 so they
        cannot enable the fallback or win the fold.
        """
        cpu = 0
        disk = 0
        for instance_data in tenant.values():
            if not isinstance(instance_data, dict):
                continue
            cpu = max(cpu, int(instance_data.get("cpu_global_hit", 0) or 0))
            disk = max(disk, int(instance_data.get("disk_global_hit", 0) or 0))
        return (cpu if w_cpu_remote > 0 else 0, disk if w_disk_remote > 0 else 0)

    @staticmethod
    def _hit_rate_below_threshold(
        raw: list[tuple[float, int, float, Instance, Endpoint, tuple[int, int, int] | None, int]],
        isl: int,
        hit_rate_threshold: float,
    ) -> bool:
        """True when affinity should yield to load_balance because prefix hit rate is too low.

        ``hit_rate_threshold <= 0`` disables the gate. Otherwise the best endpoint's
        tier-weighted ``matched_tokens / prompt_tokens`` must be strictly greater than
        the threshold; equal or lower values fall back.
        """
        if hit_rate_threshold <= 0.0:
            return False
        if isl <= 0 or not raw:
            logger.debug(
                "kv_cache_affinity: empty prompt or candidates; hit_rate_threshold=%.4f, falling back to load_balance",
                hit_rate_threshold,
            )
            return True
        max_matched = max(matched_tokens for (_load, matched_tokens, _prefill, _inst, _ep, _tier, _unweighted) in raw)
        hit_rate = max_matched / float(isl)
        if hit_rate > hit_rate_threshold:
            return False
        logger.debug(
            "kv_cache_affinity: max hit_rate=%.4f <= threshold=%.4f; falling back to load_balance",
            hit_rate,
            hit_rate_threshold,
        )
        return True

    @staticmethod
    def _stash_affinity_debug(
        req_info: RequestInfo | None,
        raw: list[tuple[float, int, float, Instance, Endpoint, tuple[int, int, int] | None, int]],
        with_prefill: bool = False,
    ) -> None:
        """
        Cache per-endpoint
        ``(matched_tokens, load_cost, prefill_cost, tier_hit_tokens, unweighted_matched_tokens)``
        on ``req_info``. The last element is the unweighted coverage used for
        predicted-vs-actual attribution; the first remains the scheduling score.

        Two consumers:
        * the worker's final allocation log, which reports the KV-affinity prefix hit and load of
          the endpoint the scheduler actually committed (may differ from the worker's top-1 after
          the scheduler's fresh-ledger re-pick);
        * unified-mode :meth:`AsyncSchedulerClient.select_and_allocate`, which forwards every
          endpoint's affinity-discounted ``prefill_cost`` to the scheduler so it can re-rank all of
          them by its own fresh load (``prefill_load_scale * prefill_cost + load_weight * load``) --
          a global selection with no fixed top-k.

        ``prefill_cost`` is stored only when ``with_prefill`` is set; it is None otherwise (e.g.
        load_gated, whose hard load bound must not be relaxed into a soft unified score on the
        scheduler). Best-effort: never fail selection over a debug cache.
        """
        if req_info is None:
            return
        try:
            req_info.kv_affinity_debug = {
                (instance.id, ep.id): (
                    matched_tokens,
                    load_cost,
                    prefill_cost if with_prefill else None,
                    tier_hit,
                    unweighted_tokens,
                )
                for (
                    load_cost,
                    matched_tokens,
                    prefill_cost,
                    instance,
                    ep,
                    tier_hit,
                    unweighted_tokens,
                ) in raw
            }
        except Exception as e:  # pragma: no cover - req_info may be immutable in some callers
            logger.debug("Could not cache kv_affinity_debug on req_info: %s", e)

    @staticmethod
    def _set_routed_dp_ranks(req_info: RequestInfo | None, ranks: dict | None) -> None:
        """Remember which engine DP holds the folded prefix hit. Empty clears the pin."""
        if req_info is None:
            return
        try:
            req_info.kv_routed_dp_rank = ranks or None
        except Exception as e:  # pragma: no cover - req_info may be immutable in some callers
            logger.debug("Could not cache kv_routed_dp_rank on req_info: %s", e)

    @staticmethod
    def _select_with_load(
        instances: list[Instance],
        tenant: dict,
        isl: int,
        overlap_credit: float,
        prefill_load_scale: float,
        load_weight: float,
        top_k: int = 1,
        req_info: RequestInfo | None = None,
        w_npu: float = 1.0,
        w_cpu: float = 1.0,
        w_disk: float = 0.0,
        w_cpu_remote: float = 0.0,
        w_disk_remote: float = 0.0,
        block_size: int = 0,
        hit_rate_threshold: float = 0.0,
    ) -> list[tuple[Instance, Endpoint, float]] | None:
        """
        Unified cost: score every reported endpoint by affinity-discounted prefill
        work plus live workload, and return the ``top_k`` lowest-scoring (best) candidates. An
        endpoint with no cached prefix can still rank high when it is far less loaded, which avoids
        herding onto a single hot-prefix endpoint. With ``load_weight == 0`` the score is
        affinity-only (longest prefix wins). Equal-score ties are broken uniformly at random so
        equal-load requests spread across nodes instead of always landing on the first one.
        """
        raw, any_instance, _routed = KvCacheAffinityPolicy._collect_load_candidates(
            instances,
            tenant,
            isl,
            overlap_credit,
            w_npu=w_npu,
            w_cpu=w_cpu,
            w_disk=w_disk,
            w_cpu_remote=w_cpu_remote,
            w_disk_remote=w_disk_remote,
            block_size=block_size,
            req_info=req_info,
        )
        if not any_instance:
            logger.warning("kv_cache_affinity(load-aware): no instance data")
            return None
        if not raw:
            logger.warning("kv_cache_affinity(load-aware): no endpoint selected")
            return None
        if KvCacheAffinityPolicy._hit_rate_below_threshold(raw, isl, hit_rate_threshold):
            KvCacheAffinityPolicy._set_routed_dp_ranks(req_info, None)
            return []

        # Each candidate: (score, instance, endpoint, matched_tokens); lower score is better.
        candidates = [
            (prefill_load_scale * prefill_cost + load_weight * load_cost, instance, ep, matched_tokens)
            for (load_cost, matched_tokens, prefill_cost, instance, ep, _tier_hit, _unweighted) in raw
        ]
        from motor.coordinator.scheduler.allocate_arbitration import log_all_affinity_candidates_enabled

        if log_all_affinity_candidates_enabled():
            # Env switch: the worker fast path logs EVERY candidate's unified cost, mirroring the
            # authoritative re-rank's "kv_affinity global candidate" log so both paths show it.
            for (
                load_cost,
                _matched_tokens,
                prefill_cost,
                instance,
                ep,
                _tier_hit,
                _unweighted,
            ) in raw:
                instance_role = instance.role
                logger.info(
                    "kv_affinity global candidate req_id=%s role=%s point=%s-%s "
                    "prefill_cost=%.2f fresh_load=%.2f combined=%.2f",
                    getattr(req_info, "req_id", None),
                    instance_role.value if hasattr(instance_role, "value") else instance_role,
                    instance.id,
                    ep.id,
                    prefill_cost,
                    load_cost,
                    prefill_load_scale * prefill_cost + load_weight * load_cost,
                )
        ranked = sorted(candidates, key=lambda c: (c[0], random.random()))[: max(1, top_k)]  # nosec B311 -- 并列随机打散
        top_score, top_inst, top_ep, top_matched = ranked[0]
        top_tier = next(
            (
                tier
                for (_load, matched, _prefill, instance, ep, tier, _unweighted) in raw
                if instance.id == top_inst.id and ep.id == top_ep.id
            ),
            None,
        )
        # DEBUG, not INFO: this is only the worker's *proposal*. The request's real destination is
        # decided by the scheduler's authoritative re-pick and logged once at INFO ("scheduled ...")
        # in AsyncSchedulerClient.select_and_allocate. Emitting this at INFO misleads load analysis.
        logger.debug(
            "select_endpoint(load-aware): role=%s %s-%s matched:%s hbm:%s cpu:%s disk:%s score:%.2f (top%d of %d)",
            top_inst.role,
            top_inst.id,
            top_ep.id,
            top_matched,
            top_tier[0] if top_tier else None,
            top_tier[1] if top_tier else None,
            top_tier[2] if top_tier else None,
            top_score,
            len(ranked),
            len(candidates),
        )
        KvCacheAffinityPolicy._stash_affinity_debug(req_info, raw, with_prefill=True)
        return [(inst, ep, score) for (score, inst, ep, _matched) in ranked]

    @staticmethod
    def _select_load_gated(
        instances: list[Instance],
        tenant: dict,
        isl: int,
        overlap_credit: float,
        load_gate_topn: int,
        top_k: int = 1,
        req_info: RequestInfo | None = None,
        w_npu: float = 1.0,
        w_cpu: float = 1.0,
        w_disk: float = 0.0,
        w_cpu_remote: float = 0.0,
        w_disk_remote: float = 0.0,
        block_size: int = 0,
        hit_rate_threshold: float = 0.0,
    ) -> list[tuple[Instance, Endpoint, float]] | None:
        """
        Two-stage "load first, affinity second" ranking: keep only the ``load_gate_topn``
        least-loaded endpoints, then rank them by longest cached prefix (tie -> lighter load),
        returning the best ``top_k``.

        This gives a *hard* load bound (the choice can never escape the least-loaded set) while
        still exploiting KV-cache affinity as the tie-break inside that set. Equal-score ties are
        broken uniformly at random so equal-load requests spread across nodes instead of always
        landing on the first one.
        """
        raw, any_instance, _routed = KvCacheAffinityPolicy._collect_load_candidates(
            instances,
            tenant,
            isl,
            overlap_credit,
            w_npu=w_npu,
            w_cpu=w_cpu,
            w_disk=w_disk,
            w_cpu_remote=w_cpu_remote,
            w_disk_remote=w_disk_remote,
            block_size=block_size,
            req_info=req_info,
        )
        if not any_instance:
            logger.warning("kv_cache_affinity(load-gated): no instance data")
            return None
        if not raw:
            logger.warning("kv_cache_affinity(load-gated): no endpoint selected")
            return None
        if KvCacheAffinityPolicy._hit_rate_below_threshold(raw, isl, hit_rate_threshold):
            KvCacheAffinityPolicy._set_routed_dp_ranks(req_info, None)
            return []

        # Candidate is (load_cost, matched_tokens, prefill_cost, instance, endpoint).
        # Stage 1: keep the N least-loaded endpoints (ties broken at random).
        topn = max(1, load_gate_topn)
        gated = sorted(raw, key=lambda c: (c[0], random.random()))[:topn]  # nosec B311 -- 并列随机打散
        # Stage 2: rank the least-loaded by longest cached prefix; tie -> lighter load, then random.
        ranked = sorted(gated, key=lambda c: (-c[1], c[0], random.random()))[: max(1, top_k)]  # nosec B311
        top_load, top_matched, _prefill, top_inst, top_ep, top_tier, _unweighted = ranked[0]
        # DEBUG, not INFO: worker proposal only; see _select_with_load / "scheduled ..." for the
        # authoritative destination the scheduler committed.
        logger.debug(
            "select_endpoint(load-gated): role=%s %s-%s matched:%s hbm:%s cpu:%s disk:%s load:%.2f "
            "(top%d of %d gated, %d total)",
            top_inst.role,
            top_inst.id,
            top_ep.id,
            top_matched,
            top_tier[0] if top_tier else None,
            top_tier[1] if top_tier else None,
            top_tier[2] if top_tier else None,
            top_load,
            len(ranked),
            topn,
            len(raw),
        )
        KvCacheAffinityPolicy._stash_affinity_debug(req_info, raw)
        return [(inst, ep, load_cost) for (load_cost, _m, _p, inst, ep, _tier, _unweighted) in ranked]

    def _select_instance(self, _: PDRole = None) -> Instance | None:
        """
        Select an instance with the least workload.
        """
        return None

    def _select_endpoint(self, _: Instance) -> Endpoint | None:
        """
        Select an endpoint with the least workload from the given instance.
        """
        return None

    def select_instance_and_endpoint_from_list(
        self,
        instances: list[Instance],
        role: PDRole | None = None,
        req_info: RequestInfo | None = None,
    ):
        """Select within a compatible subset, using affinity for prefill and load for other roles."""
        if role == PDRole.ROLE_P and req_info is not None:
            selected = KvCacheAffinityPolicy.select_endpoint_from_list(instances, req_info)
            if selected is not None:
                return selected
        from motor.coordinator.scheduler.policy.load_balance import LoadBalancePolicy

        return LoadBalancePolicy.select_endpoint_from_list(instances, role)


class TokenizerManager(ThreadSafeSingleton):
    """Tokenizer shared directly by KV affinity and context-budget routing."""

    # Whether the vLLM DeepseekV4Tokenizer (apply_chat_template exposed as a method,
    # not a chat_template string) was loaded. Class-level default keeps the
    # _apply_chat_template_dsv4 gate from raising AttributeError on managers built
    # via __new__ (tests); __init__ always sets it, so production is unaffected.
    _vllm_dsv4_tokenizer = False
    _warned_marker_fallback = False

    def __init__(self, config: CoordinatorConfig | None = None):
        if hasattr(self, "_initialized"):
            return
        self._initialized = True
        self.config_lock = threading.RLock()
        if config is None:
            config = CoordinatorConfig()

        self.endpoint = config.tracer_config.endpoint
        self.tokenizer = None
        self._is_dsv4 = False
        self._vllm_dsv4_tokenizer = False
        self._next_load_attempt_at = 0.0
        scheduler_config = getattr(config, "scheduler_config", None)
        kv_config = getattr(scheduler_config, "kv_conductor_config", None) if scheduler_config else None
        if kv_config is None:
            kv_config = getattr(config, "prefill_kv_event_config", None)
        render_enabled = bool(getattr(getattr(config, "render_config", None), "enable", False))
        affinity_enabled = isinstance(scheduler_config, SchedulerConfig) and scheduler_config.uses_kv_cache_affinity()
        dynamic_bucket_enabled = (
            isinstance(scheduler_config, SchedulerConfig) and scheduler_config.uses_dynamic_bucket()
        )
        external_affinity_enabled = isinstance(scheduler_config, SchedulerConfig) and (
            bool(scheduler_config.policy_plugin)
            or bool(getattr(getattr(scheduler_config, "session_affinity_rebalance", None), "enabled", False))
        )
        eager_load = bool(
            (kv_config and getattr(kv_config, "conductor_service", ""))
            or affinity_enabled
            or dynamic_bucket_enabled
            or (external_affinity_enabled and not render_enabled)
            or (config.context_budget_mode == CONTEXT_BUDGET_ON and not render_enabled)
        )
        needs_tokenizer = eager_load or render_enabled
        if not needs_tokenizer:
            logger.info(
                "Token-based scheduling, external scheduling, context budget, and Render are disabled. "
                "disable TokenizerManager!"
            )
            return

        os.environ["TORCH_DEVICE_BACKEND_AUTOLOAD"] = "0"
        model_path = getattr(kv_config, "model_path", "") if kv_config else ""
        model_path = model_path.strip() if isinstance(model_path, str) else ""
        if not model_path:
            engine_model_paths = getattr(config, "engine_model_paths", None)
            if isinstance(engine_model_paths, (list, tuple)) and len(engine_model_paths) == 1:
                model_path_value = next(iter(engine_model_paths))
                if isinstance(model_path_value, str):
                    model_path = model_path_value.strip()
        self.model_path = model_path
        if external_affinity_enabled and not render_enabled and not self.model_path:
            logger.warning(
                "External scheduling or session-affinity rebalance is enabled but no unique tokenizer "
                "model_path is available; "
                "request workload accounting will use the heuristic fallback"
            )
        self.engine_type = str(getattr(kv_config, "engine_type", "vllm") or "vllm").strip().lower()
        self.openai_standard = os.environ.get("OPENAI_STANDARD", "STANDARD")
        if eager_load:
            self.get_tokenizer()
        logger.info(
            "TokenizerManager init.(model_path:%s, is_dsv4:%s, lazy_load:%s, openai_standard:%s)",
            self.model_path,
            self._is_dsv4,
            not eager_load,
            self.openai_standard,
        )

    def get_tokenizer(self):
        """Load the local tokenizer lazily and retry transient failures after a cooldown."""
        if self.tokenizer is not None:
            return self.tokenizer
        if time.monotonic() < self._next_load_attempt_at:
            return None
        with self.config_lock:
            if self.tokenizer is not None:
                return self.tokenizer
            if time.monotonic() < self._next_load_attempt_at:
                return None
            if not getattr(self, "model_path", ""):
                return None
            try:
                dsv4_mode = self._deepseek_tokenizer_mode(self.model_path)
                if dsv4_mode is not None:
                    try:
                        from vllm.tokenizers.registry import TokenizerRegistry  # pylint: disable=import-error,no-name-in-module
                    except ImportError:
                        # Only a missing vLLM tokenizer module degrades here. A real
                        # load failure (transient I/O, unregistered mode, ...) must
                        # bubble to the outer handler so it retries after the cooldown
                        # instead of pinning the coordinator to hand-built markers.
                        logger.warning(
                            "DeepSeek %s tokenizer unavailable for engine_type=%s; falling back to AutoTokenizer",
                            dsv4_mode,
                            self.engine_type,
                        )
                        from transformers import AutoTokenizer

                        self.tokenizer = AutoTokenizer.from_pretrained(self.model_path, trust_remote_code=True)
                        self._is_dsv4 = True
                        self._vllm_dsv4_tokenizer = False
                    else:
                        self.tokenizer = TokenizerRegistry.load_tokenizer(
                            dsv4_mode, self.model_path, trust_remote_code=True
                        )
                        self._is_dsv4 = True
                        self._vllm_dsv4_tokenizer = True
                else:
                    from transformers import AutoTokenizer

                    self.tokenizer = AutoTokenizer.from_pretrained(self.model_path, trust_remote_code=True)
                    self._vllm_dsv4_tokenizer = False
            except Exception as exc:
                self._next_load_attempt_at = time.monotonic() + _TOKENIZER_LOAD_RETRY_SECONDS
                logger.warning(
                    "Tokenizer load failed; retrying in %.0fs: %s",
                    _TOKENIZER_LOAD_RETRY_SECONDS,
                    exc,
                )
                return None
            self._next_load_attempt_at = 0.0
            return self.tokenizer

    def apply_chat_template(self, messages: list, tools: list | None = None, req_data: dict | None = None) -> list[int]:
        if self.get_tokenizer() is None:
            return []
        try:
            if self._is_dsv4:
                return self._apply_chat_template_dsv4(messages, tools, req_data)
            if self.openai_standard != "STANDARD":
                return self._apply_chat_template_with_preprocess(messages, tools, req_data)
            return self._apply_chat_template_standard(messages, tools, req_data)
        except Exception as exc:
            if self._is_dsv4:
                logger.error("kv_affinity dsv4 tokenize failed; returning []: %s", exc)
                return []
            logger.warning("kv_affinity primary tokenize path failed: %s; trying fallback", exc)
            return self._safe_fallback_encode(messages, tools, req_data)

    def encode(self, prompt: str) -> list[int]:
        tokenizer = self.get_tokenizer()
        return [] if tokenizer is None else tokenizer.encode(prompt)

    @staticmethod
    def _read_model_config_dict(model_path: str) -> dict | None:
        try:
            with open(Path(model_path) / "config.json", encoding="utf-8") as file:
                data = json.load(file)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError) as exc:
            logger.debug("Could not read config.json from %s: %s", model_path, exc)
            return None

    @staticmethod
    def _deepseek_tokenizer_mode(model_path: str) -> str | None:
        config_dict = TokenizerManager._read_model_config_dict(model_path)
        if not config_dict:
            return None
        model_type = config_dict.get("model_type")
        architectures = config_dict.get("architectures") or []
        if model_type == "deepseek_v41" or "DeepseekV41ForCausalLM" in architectures:
            return "deepseek_v41"
        if model_type == "deepseek_v4" or "DeepseekV4ForCausalLM" in architectures:
            return "deepseek_v4"
        return None

    @staticmethod
    def _build_dsv4_chat_template_kwargs(req_data: dict | None) -> dict:
        kwargs: dict = {"tokenize": True, "drop_thinking": True}
        if not req_data:
            return kwargs
        reasoning_effort = req_data.get("reasoning_effort")
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        chat_template_kwargs = req_data.get("chat_template_kwargs") or {}
        if isinstance(chat_template_kwargs, dict):
            kwargs.update(chat_template_kwargs)
        if reasoning_effort is not None and "enable_thinking" not in kwargs:
            kwargs["enable_thinking"] = reasoning_effort != "none"
        return kwargs

    @staticmethod
    def _build_standard_chat_template_kwargs(req_data: dict | None, *, tokenize: bool) -> dict:
        kwargs: dict = {"add_generation_prompt": True, "tokenize": tokenize}
        if tokenize:
            kwargs["return_dict"] = False
        if not req_data:
            return kwargs
        if isinstance(req_data.get("add_generation_prompt"), bool):
            kwargs["add_generation_prompt"] = req_data["add_generation_prompt"]
        if req_data.get("continue_final_message"):
            kwargs["continue_final_message"] = True
            kwargs["add_generation_prompt"] = False
        if req_data.get("documents") is not None:
            kwargs["documents"] = req_data["documents"]
        template_kwargs = req_data.get("chat_template_kwargs") or {}
        if isinstance(template_kwargs, dict):
            reserved = {
                "tokenize",
                "return_dict",
                "conversation",
                "tools",
                "add_generation_prompt",
                "continue_final_message",
            }
            kwargs.update({key: value for key, value in template_kwargs.items() if key not in reserved})
        reasoning_effort = req_data.get("reasoning_effort")
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
            kwargs.setdefault("enable_thinking", reasoning_effort != "none")
        thinking = req_data.get("thinking")
        if isinstance(thinking, dict) and "enable_thinking" not in kwargs:
            if thinking.get("type") == "enabled":
                kwargs["enable_thinking"] = True
            elif thinking.get("type") == "disabled":
                kwargs["enable_thinking"] = False
        return kwargs

    def _apply_chat_template_dsv4(self, messages: list, tools: list | None, req_data: dict | None) -> list[int]:
        messages, tools = preprocess_messages_for_dsv4(messages, tools)
        if self._vllm_dsv4_tokenizer and not self._is_sglang_engine():
            result = self.tokenizer.apply_chat_template(
                messages, tools=tools, **self._build_dsv4_chat_template_kwargs(req_data)
            )
            return result if isinstance(result, list) else self.tokenizer.encode(result, add_special_tokens=False)

        # SGLang deployments must keep their own marker encoder: the vLLM
        # apply_chat_template output does not match SGLang's stored KV tokens. For
        # vLLM without the DeepseekV4Tokenizer, the hand-built markers below cannot
        # reproduce the engine's tokenization (BOS / reasoning-effort prompt /
        # <think> markers / reasoning are all lost), so prefix queries will miss.
        # Warn once instead of on every request on this per-request path.
        if not self._is_sglang_engine() and not self._warned_marker_fallback:
            logger.warning(
                "kv_affinity dsv4 tokenize using hand-built markers (vLLM DeepseekV4Tokenizer "
                "not loaded); tokens will not match the engine and prefix hits will miss"
            )
            self._warned_marker_fallback = True
        return self._encode_dsv4_messages(messages)

    def _is_sglang_engine(self) -> bool:
        return str(getattr(self, "engine_type", "vllm") or "vllm").strip().lower() == "sglang"

    def _encode_dsv4_messages(self, messages: list) -> list[int]:
        """Hand-built markers used only when the tokenizer has no chat_template.

        SGLang's chat encoder differs from the historical vLLM marker string.
        Keep the vLLM string unless this coordinator is configured for SGLang,
        so a vLLM deploy that also lacks ``chat_template`` still queries
        Conductor with the same tokens as before.
        """
        if self._is_sglang_engine():
            return self._encode_dsv4_messages_sglang(messages)
        return self._encode_dsv4_messages_vllm(messages)

    def _encode_dsv4_messages_vllm(self, messages: list) -> list[int]:
        """DeepSeek V4 chat markers when the vLLM tokenizer / chat_template is absent."""
        parts: list[str] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            content = message.get("content") or ""
            if not isinstance(content, str):
                content = str(content)
            if role in ("user", "system", "developer"):
                parts.append(f"{_DSV4_USER_MARKER}{content}")
            elif role == "assistant":
                parts.append(f"{_DSV4_ASSISTANT_MARKER}{content}{_DSV4_EOS_MARKER}")
            elif role == "tool":
                parts.append(f"{_DSV4_USER_MARKER}{content}")
        if not messages or (isinstance(messages[-1], dict) and messages[-1].get("role") != "assistant"):
            parts.append(_DSV4_ASSISTANT_MARKER)
        return self.tokenizer.encode("".join(parts), add_special_tokens=False)

    def _encode_dsv4_messages_sglang(self, messages: list) -> list[int]:
        """Match SGLang ``encoding_dsv4`` chat mode when no chat_template is set.

        A user turn that starts generation, or that is followed by an assistant
        reply, is closed with ``<｜Assistant｜></think>``. The historical
        assistant text is ``{content}<｜end▁of▁sentence｜>`` and does not repeat
        that marker. Closing the assistant message with the marker instead
        shifts the first 128-token block whenever the preceding user text is
        shorter than one block, so Conductor reports no prefix hit.
        """
        normalized = [message for message in messages if isinstance(message, dict)]
        parts: list[str] = ["<｜begin▁of▁sentence｜>"]
        generation_close = f"{_DSV4_ASSISTANT_MARKER}</think>"
        for index, message in enumerate(normalized):
            role = message.get("role")
            content = message.get("content") or ""
            if not isinstance(content, str):
                content = str(content)
            next_role = normalized[index + 1].get("role") if index + 1 < len(normalized) else None
            if role == "system":
                parts.append(content)
                continue
            if role in ("user", "developer", "tool"):
                parts.append(f"{_DSV4_USER_MARKER}{content}")
                if next_role is None or next_role in ("assistant", "latest_reminder"):
                    parts.append(generation_close)
                continue
            if role == "assistant":
                parts.append(f"{content}{_DSV4_EOS_MARKER}")
        if not normalized:
            parts.append(generation_close)
        return self.tokenizer.encode("".join(parts), add_special_tokens=False)

    def _apply_chat_template_standard(self, messages: list, tools: list | None, req_data: dict | None) -> list[int]:
        return self.tokenizer.apply_chat_template(
            conversation=preprocess_messages_for_standard(messages),
            tools=tools,
            **self._build_standard_chat_template_kwargs(req_data, tokenize=True),
        )

    def _apply_chat_template_with_preprocess(
        self, messages: list, tools: list | None, req_data: dict | None
    ) -> list[int]:
        messages, tools = preprocess_input(messages, tools)
        prompt = self.tokenizer.apply_chat_template(
            conversation=messages,
            tools=tools,
            **self._build_standard_chat_template_kwargs(req_data, tokenize=False),
        )
        return self.tokenizer.encode(prompt)

    def _safe_fallback_encode(self, messages: list, tools: list | None, req_data: dict | None) -> list[int]:
        try:
            if self.openai_standard == "STANDARD":
                return self._apply_chat_template_with_preprocess(messages, tools, req_data)
            return self._apply_chat_template_standard(messages, tools, req_data)
        except Exception as exc:
            logger.error("kv_affinity tokenize failed on both primary and fallback paths; returning []: %s", exc)
            return []
