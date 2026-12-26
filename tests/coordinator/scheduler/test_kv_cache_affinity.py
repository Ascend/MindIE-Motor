# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 license for more details.

"""Tests for KvCacheAffinity"""

import unittest
from unittest.mock import Mock, patch
import json
import os
import tempfile
from pathlib import Path
import pytest
from copy import deepcopy

from motor.common.resources.instance import PDRole
from motor.config.coordinator import (
    CoordinatorConfig,
    CONTEXT_BUDGET_OFF,
    CONTEXT_BUDGET_ON,
    PolicyPluginConfig,
    SchedulerConfig,
    SchedulerType,
)
from motor.coordinator.scheduler.policy.kv_cache_affinity import (
    adapt_context_budget,
    KvCacheAffinityPolicy,
    TokenizerManager,
)
from motor.coordinator.models.request import RequestInfo
from motor.coordinator.models.cache_identity import CacheIdentity
from motor.coordinator.api_client.conductor_api_client import TENANT_ID
from motor.coordinator.scheduler.policy.utils import (
    preprocess_input,
    exchange_arguments,
    exchange_tool_content,
    exchange_tools,
    content_parts_to_string,
    preprocess_messages_for_standard,
    preprocess_messages_for_dsv4,
)
from motor.common.resources.endpoint import Endpoint, Workload
from motor.common.utils.singleton import ThreadSafeSingleton


def _reset_tokenizer_manager_singleton() -> None:
    """Drop any cached TokenizerManager singleton so each test gets a fresh one."""
    ThreadSafeSingleton._instances.pop(TokenizerManager, None)


def _make_endpoint(ep_id: int, active_tokens: float = 0.0) -> Endpoint:
    """Build a real Endpoint carrying a known workload for load-aware scoring tests."""
    return Endpoint(
        id=ep_id,
        ip="127.0.0.1",
        business_port="8000",
        workload=Workload(active_tokens=active_tokens),
    )


@patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
@patch.object(KvCacheAffinityPolicy, "_conductor_block_size", return_value=4)
def test_affinity_sends_resolved_identity_and_still_skips_short_prompts(_block_size, query):
    request = RequestInfo(
        req_id="identity",
        req_data={"model": "sql", "cache_salt": "session"},
        req_len=1,
        api="v1/completions",  # gitleaks:allow - public API route
        token_ids=[1, 2, 3, 4],
        cache_identity=CacheIdentity(schema_version=1, adapter={"kind": "lora", "name": "sql"}, cache_salt="session"),
    )
    query.return_value = {}
    assert KvCacheAffinityPolicy.select_endpoint_candidates_from_list([], request) is None
    query.assert_called_once_with([], [1, 2, 3, 4], cache_identity=request.cache_identity)
    query.reset_mock()
    request.token_ids = [1, 2]
    KvCacheAffinityPolicy.select_endpoint_candidates_from_list([], request)
    query.assert_not_called()


class TestKvCacheAffinityPolicy(unittest.TestCase):
    """Test KvCacheAffinityPolicy Class"""

    def setUp(self):
        """Settings before the test"""
        self.mock_instance_provider = Mock()
        self.policy = KvCacheAffinityPolicy(self.mock_instance_provider)

    def test_init(self):
        """Test initialization."""
        self.assertEqual(self.policy._instance_provider, self.mock_instance_provider)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_from_list_with_messages(self, mock_tokenizer_manager, mock_query_conductor):
        """Test select_endpoint_from_list function - use messages"""
        # Preparing Test Data
        mock_instance = Mock()
        mock_instance.id = "instance-1"
        ep = _make_endpoint(1)
        mock_instance.endpoints = {"group": {1: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"messages": [{"role": "user", "content": "hello"}]}

        # Mock the return value of TokenizerManager.
        mock_tokenizer = Mock()
        mock_tokenizer.apply_chat_template.return_value = [1, 2, 3]
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Mock ConductorApiClient return value
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-instance-1": {"GPU": 100, "DP": {"1": 50}}}}

        # Performing the test (default mode = unified)
        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        # verification result
        self.assertIsNotNone(result)
        self.assertEqual(result[0].id, "instance-1")
        self.assertEqual(result[1].id, 1)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_from_list_with_prompt(self, mock_tokenizer_manager, mock_query_conductor):
        """Test select_endpoint_from_list function - 使用 prompt"""
        # Preparing Test Data
        mock_instance = Mock()
        mock_instance.id = "instance-2"
        ep = _make_endpoint(2)
        mock_instance.endpoints = {"group": {2: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        # Mock the return value of TokenizerManager.
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = [1, 2, 3]
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Mock ConductorApiClient return value
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-instance-2": {"GPU": 200, "DP": {"2": 100}}}}

        # Performing the test (default mode = unified)
        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        # verification result
        self.assertIsNotNone(result)
        self.assertEqual(result[0].id, "instance-2")
        self.assertEqual(result[1].id, 2)

    @patch.object(KvCacheAffinityPolicy, '_conductor_block_size', return_value=16)
    @patch('motor.coordinator.api_client.conductor_api_client.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_from_list_no_messages_or_prompt(
        self, mock_tokenizer_manager, mock_query_conductor, _mock_block_size
    ):
        """No messages/prompt -> empty token ids (< one block) -> fast path routes by load, no query."""
        # Preparing Test Data
        mock_instance = Mock()
        mock_instance.id = "instance-3"
        ep = _make_endpoint(1)
        mock_instance.endpoints = {"group": {1: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {}

        # Mock the return value of TokenizerManager.
        mock_tokenizer = Mock()
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Performing the test: sub-block prompt -> conductor is not consulted.
        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        # verification result: routed to the (only) endpoint by load, without a query.
        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 1)
        mock_query_conductor.assert_not_called()

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_from_list_no_tenant(self, mock_tokenizer_manager, mock_query_conductor):
        """Test select_endpoint_from_list function - 没有 tenant"""
        # Preparing Test Data
        mock_instance = Mock()
        mock_instance.id = "instance-4"
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        # Mock the return value of TokenizerManager. Prompt >= one block so the conductor is
        # actually queried (the sub-block fast path stays off) and the no-tenant fallback is hit.
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(2048))
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Mock ConductorApiClient return value（没有 tenant）
        mock_query_conductor.return_value = {}

        # Performing the test
        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        # verification result
        self.assertIsNone(result)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_from_list_no_instance_data(self, mock_tokenizer_manager, mock_query_conductor):
        """Tenant has no data for any of our instances: fall back to load_balance (return None)."""
        # Preparing Test Data
        mock_instance = Mock()
        mock_instance.id = "instance-5"
        ep = _make_endpoint(0)
        mock_instance.endpoints = {"group": {0: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        # Prompt >= one block so the conductor is queried (sub-block fast path off).
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(2048))
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Conductor reports only unrelated instances; none of ours appear in tenant.
        mock_query_conductor.return_value = {
            TENANT_ID: {"vllm-prefill-instance-6": {"GPU": 100, "DP": {"endpoint-1": 50}}}
        }

        # Performing the test
        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        # verification result
        self.assertIsNone(result)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_partial_tenant_includes_unindexed_instances(
        self, mock_tokenizer_manager, mock_query_conductor
    ):
        """Regression: partial tenant hit lets unindexed instances score as zero-match.

        Mirrors the P-node load imbalance: tenant only lists instances that already have KV
        blocks; the rest must still participate (matched_tokens=0) instead of being skipped.
        """
        ep_indexed = _make_endpoint(0, active_tokens=500.0)
        inst_indexed = Mock()
        inst_indexed.id = "indexed"
        inst_indexed.endpoints = {"group": {0: ep_indexed}}
        inst_indexed.get_all_endpoints.return_value = (ep_indexed,)

        ep_unindexed = _make_endpoint(0, active_tokens=0.0)
        inst_unindexed = Mock()
        inst_unindexed.id = "unindexed"
        inst_unindexed.endpoints = {"group": {0: ep_unindexed}}
        inst_unindexed.get_all_endpoints.return_value = (ep_unindexed,)

        instances = [inst_indexed, inst_unindexed]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(2048))
        mock_tokenizer_manager.return_value = mock_tokenizer

        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-indexed": {"DP": {"0": 100}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info, load_weight=1.0)

        self.assertIsNotNone(result)
        self.assertEqual(result[0].id, "unindexed")
        self.assertEqual(result[1].id, 0)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_from_list_no_selected_instance(self, mock_tokenizer_manager, mock_query_conductor):
        """Endpoint missing from the reported DP map still matches with zero prefix and is picked.

        With the zero-match fix, "conductor knows the instance but not this endpoint" is no
        longer a bail-out: the endpoint scores with matched_tokens=0 and can be selected.
        """
        # Preparing Test Data
        mock_instance = Mock()
        mock_instance.id = "instance-7"
        ep = _make_endpoint(0)
        mock_instance.endpoints = {"group": {0: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        # Prompt >= one block so the conductor is queried (sub-block fast path off).
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(2048))
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Mock the return value of ConductorApiClient.
        mock_query_conductor.return_value = {
            TENANT_ID: {"vllm-prefill-instance-7": {"GPU": 100, "DP": {"endpoint-1": 50}}}
        }

        # Performing the test
        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        # verification result
        self.assertIsNotNone(result)
        self.assertEqual(result[0].id, "instance-7")
        self.assertEqual(result[1].id, 0)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_empty_dp_selects_by_load(self, mock_tokenizer_manager, mock_query_conductor):
        """Empty DP (no cached prefix) no longer returns None: unified picks the endpoint by load."""
        # Preparing Test Data
        mock_instance = Mock()
        mock_instance.id = "instance-8"
        ep = _make_endpoint(1)
        mock_instance.endpoints = {"group": {1: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        # Mock the return value of TokenizerManager.
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = [1, 2, 3]
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Conductor reports the instance but no cached prefix for any endpoint.
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-instance-8": {"GPU": 100, "DP": {}}}}

        # Unified scoring still selects the (only) endpoint by load instead of bailing out.
        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 1)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_dpscoring_dict_format(self, mock_tokenizer_manager, mock_query_conductor):
        """New DpBlocks format: DP values are dicts with matched_tokens, not plain ints."""
        ep_a = _make_endpoint(0, active_tokens=50.0)
        ep_b = _make_endpoint(1, active_tokens=50.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer

        # New DpBlocks format: DP values are dicts with matched_tokens
        mock_query_conductor.return_value = {
            TENANT_ID: {
                "vllm-prefill-inst": {
                    "DP": {
                        "0": {"npu_blocks": 6, "cpu_blocks": 0, "disk_blocks": 0, "matched_tokens": 800},
                        "1": {"npu_blocks": 0, "cpu_blocks": 1, "disk_blocks": 0, "matched_tokens": 100},
                    }
                }
            }
        }

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info, load_weight=1.0)

        self.assertIsNotNone(result)
        # Both have equal load; ep 0 has longer cached prefix (800 > 100 tokens) → lower prefill cost → chosen.
        self.assertEqual(result[1].id, 0)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_single_http_endpoint_uses_best_engine_dp_match(self, mock_tokenizer_manager, mock_query_conductor):
        """SGLang: one HTTP port, conductor hit on DP>0 still picks that instance."""
        ep_hit = _make_endpoint(0, active_tokens=50.0)
        inst_hit = Mock()
        inst_hit.id = "hit"
        inst_hit.engine_type = "sglang"
        inst_hit.endpoints = {"group": {0: ep_hit}}
        inst_hit.get_all_endpoints.return_value = (ep_hit,)

        ep_miss = _make_endpoint(0, active_tokens=50.0)
        inst_miss = Mock()
        inst_miss.id = "miss"
        inst_miss.engine_type = "sglang"
        inst_miss.endpoints = {"group": {0: ep_miss}}
        inst_miss.get_all_endpoints.return_value = (ep_miss,)

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer

        mock_query_conductor.return_value = {
            TENANT_ID: {
                "sglang-prefill-hit": {
                    "DP": {
                        "0": {"npu_blocks": 0, "cpu_blocks": 0, "disk_blocks": 0, "matched_tokens": 0},
                        "5": {"npu_blocks": 6, "cpu_blocks": 0, "disk_blocks": 0, "matched_tokens": 800},
                    }
                },
                "sglang-prefill-miss": {
                    "DP": {
                        "0": {"npu_blocks": 0, "cpu_blocks": 0, "disk_blocks": 0, "matched_tokens": 0},
                    }
                },
            }
        }

        result = KvCacheAffinityPolicy.select_endpoint_from_list([inst_miss, inst_hit], mock_req_info, load_weight=0.0)

        self.assertIsNotNone(result)
        self.assertIs(result[0], inst_hit)
        self.assertEqual(result[1].id, 0)

    @patch.object(KvCacheAffinityPolicy, "_conductor_block_size", return_value=4)
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    def test_default_tier_weights_ignore_disk_blocks(
        self, mock_tokenizer_manager, mock_query_conductor, _mock_block_size
    ):
        """Default w_disk=0: Disk-only match does not beat empty NPU/CPU affinity."""
        ep_disk = _make_endpoint(0, active_tokens=50.0)
        ep_empty = _make_endpoint(1, active_tokens=50.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_disk, 1: ep_empty}}
        mock_instance.get_all_endpoints.return_value = (ep_disk, ep_empty)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(16))
        mock_tokenizer_manager.return_value = mock_tokenizer

        mock_query_conductor.return_value = {
            TENANT_ID: {
                "vllm-prefill-inst": {
                    "DP": {
                        "0": {
                            "npu_blocks": 0,
                            "cpu_blocks": 0,
                            "disk_blocks": 3,
                            "matched_tokens": 12,
                        },
                        "1": {
                            "npu_blocks": 0,
                            "cpu_blocks": 0,
                            "disk_blocks": 0,
                            "matched_tokens": 0,
                        },
                    }
                }
            }
        }

        # Affinity ties at 0 matched tokens under default w_disk=0; load also ties → stable first.
        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info, load_weight=0.0)
        self.assertIsNotNone(result)
        matched = KvCacheAffinityPolicy._weighted_matched_tokens(
            {
                "npu_blocks": 0,
                "cpu_blocks": 0,
                "disk_blocks": 3,
                "matched_tokens": 12,
            },
            block_size=4,
            w_npu=1.0,
            w_cpu=1.0,
            w_disk=0.0,
        )
        self.assertEqual(matched, 0)

    @patch.object(KvCacheAffinityPolicy, "_conductor_block_size", return_value=4)
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    def test_custom_cpu_weight_affects_affinity_ranking(
        self, mock_tokenizer_manager, mock_query_conductor, _mock_block_size
    ):
        """w_cpu=0.5 makes a longer CPU-only hit lose to a shorter NPU hit."""
        ep_npu = _make_endpoint(0, active_tokens=10.0)
        ep_cpu = _make_endpoint(1, active_tokens=10.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_npu, 1: ep_cpu}}
        mock_instance.get_all_endpoints.return_value = (ep_npu, ep_cpu)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        # isl=16; NPU exclusive 2 blocks → 8 tokens; CPU exclusive 3 → 0.5*3*4=6 tokens
        mock_tokenizer.encode.return_value = list(range(16))
        mock_tokenizer_manager.return_value = mock_tokenizer

        mock_query_conductor.return_value = {
            TENANT_ID: {
                "vllm-prefill-inst": {
                    "DP": {
                        "0": {
                            "npu_blocks": 2,
                            "cpu_blocks": 0,
                            "disk_blocks": 0,
                            "matched_tokens": 8,
                        },
                        "1": {
                            "npu_blocks": 0,
                            "cpu_blocks": 3,
                            "disk_blocks": 0,
                            "matched_tokens": 12,
                        },
                    }
                }
            }
        }

        result = KvCacheAffinityPolicy.select_endpoint_from_list(
            instances,
            mock_req_info,
            load_weight=0.0,
            w_npu=1.0,
            w_cpu=0.5,
            w_disk=0.0,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 0)

    def test_weighted_matched_tokens_fallback_without_blocks(self):
        """Legacy plain int / missing *_blocks falls back to matched_tokens."""
        self.assertEqual(
            KvCacheAffinityPolicy._weighted_matched_tokens(200, block_size=4, w_npu=1, w_cpu=1, w_disk=0),
            200,
        )
        self.assertEqual(
            KvCacheAffinityPolicy._weighted_matched_tokens(
                {"matched_tokens": 120},
                block_size=4,
                w_npu=1.0,
                w_cpu=1.0,
                w_disk=0.0,
            ),
            120,
        )

    def test_tier_hit_tokens_from_exclusive_blocks(self):
        """Per-medium block counts convert to HBM/CPU/Disk token hits."""
        self.assertEqual(
            KvCacheAffinityPolicy._tier_hit_tokens(
                {"npu_blocks": 6, "cpu_blocks": 1, "disk_blocks": 2, "matched_tokens": 800},
                block_size=128,
            ),
            (768, 128, 256),
        )

    def test_tier_hit_tokens_prefers_absolute_ends(self):
        """Same-prefix CPU replica is visible via cpu_end even when exclusive cpu_blocks is 0."""
        self.assertEqual(
            KvCacheAffinityPolicy._tier_hit_tokens(
                {
                    "npu_blocks": 16,
                    "cpu_blocks": 0,
                    "disk_blocks": 0,
                    "npu_end": 16,
                    "cpu_end": 16,
                    "disk_end": 0,
                    "matched_tokens": 65536,
                },
                block_size=4096,
            ),
            (65536, 65536, 0),
        )

    def test_tier_hit_tokens_remote_global_and_scattered_anchoring(self):
        """Bug #5, P2-1 & scattered anchoring: remote CPU/Disk global coverage and upstream-anchored local blocks."""
        r = self._dp_raw
        cases = [
            (r(cg=64), False, False, (0, 0, 0)),
            (r(cg=64), True, False, (0, 8192, 0)),
            (r(ne=2, ce=2, cg=3, dg=4), False, True, (256, 256, 1152)),
            (r(ne=2, ce=2, cg=3, dg=4), True, True, (256, 640, 1152)),
            (r(nb=10, cb=5, db=3, ne=10, ce=10, cg=10, dg=6), False, False, (1280, 1920, 2304)),
            (r(ne=10, ce=10), False, False, (1280, 1280, 0)),
        ]
        for raw, r_cpu, r_disk, exp in cases:
            self.assertEqual(
                KvCacheAffinityPolicy._tier_hit_tokens(raw, 128, include_remote_cpu=r_cpu, include_remote_disk=r_disk),
                exp,
            )

    def test_tier_hit_tokens_unavailable_without_blocks(self):
        """Legacy int / matched_tokens-only payloads omit tier breakdown."""
        self.assertIsNone(KvCacheAffinityPolicy._tier_hit_tokens(200, block_size=128))
        self.assertIsNone(
            KvCacheAffinityPolicy._tier_hit_tokens({"matched_tokens": 120}, block_size=128),
        )

    @patch.object(KvCacheAffinityPolicy, "_conductor_block_size", return_value=128)
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    def test_kv_affinity_debug_stashes_tier_hit_tokens(
        self, mock_tokenizer_manager, mock_query_conductor, _mock_block_size
    ):
        """Selection caches exclusive HBM/CPU/Disk hit tokens for the scheduled log."""
        ep = _make_endpoint(0, active_tokens=10.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer

        mock_query_conductor.return_value = {
            TENANT_ID: {
                "vllm-prefill-inst": {
                    "DP": {
                        "0": {"npu_blocks": 6, "cpu_blocks": 1, "disk_blocks": 0, "matched_tokens": 800},
                    }
                }
            }
        }

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info, load_weight=0.0)
        self.assertIsNotNone(result)
        debug = mock_req_info.kv_affinity_debug[(mock_instance.id, ep.id)]
        self.assertEqual(debug[3], (768, 128, 0))

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_mixed_dp_format_old_and_new(self, mock_tokenizer_manager, mock_query_conductor):
        """Backward-compat: old int format and new dict format both work, depending on conductor version."""
        ep_a = _make_endpoint(0, active_tokens=10.0)
        ep_b = _make_endpoint(1, active_tokens=50.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(500))
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Old conductor: plain int. The matched value is 200 tokens for both endpoints,
        # so affinity ties; then load breaks the tie → ep_a (load=10) wins.
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 200, "1": 200}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info, load_weight=1.0)
        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 0)  # lighter load

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_load_aware_breaks_tie_by_load(self, mock_tokenizer_manager, mock_query_conductor):
        """load_weight > 0: equally-matched endpoints are tie-broken by lighter workload."""
        ep_a = _make_endpoint(0, active_tokens=100.0)
        ep_b = _make_endpoint(1, active_tokens=10.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = [1, 2, 3]
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Both DP ranks fully cover the (3-token) prompt, so affinity ties and load decides.
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 3, "1": 3}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info, load_weight=1.0)

        self.assertIsNotNone(result)
        self.assertEqual(result[0].id, "inst")
        self.assertEqual(result[1].id, 1)  # the less-loaded endpoint

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_union_conductor_id(self, mock_tokenizer_manager, mock_query_conductor):
        """ROLE_U instances match conductor tenant keys with vllm-union-{id}."""
        ep = _make_endpoint(0, active_tokens=5.0)
        mock_instance = Mock()
        mock_instance.id = "union-1"
        mock_instance.role = PDRole.ROLE_U
        mock_instance.endpoints = {"group": {0: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = [1, 2, 3]
        mock_tokenizer_manager.return_value = mock_tokenizer

        mock_query_conductor.return_value = {TENANT_ID: {"vllm-union-union-1": {"DP": {"0": 3}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info, load_weight=1.0)

        self.assertIsNotNone(result)
        self.assertEqual(result[0].id, "union-1")
        self.assertEqual(result[1].id, 0)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_load_aware_prefers_more_match_when_load_equal(
        self, mock_tokenizer_manager, mock_query_conductor
    ):
        """load_weight > 0: with equal load, the better-matched endpoint still wins."""
        ep_a = _make_endpoint(0, active_tokens=50.0)
        ep_b = _make_endpoint(1, active_tokens=50.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))  # long prompt so match matters
        mock_tokenizer_manager.return_value = mock_tokenizer

        # Conductor reports per-DP hits in tokens: rank 0 has 800 of 1000 cached, rank 1 only 100.
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 800, "1": 100}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info, load_weight=1.0)

        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 0)  # endpoint with the longer cached prefix

    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    def test_hit_rate_threshold_zero_keeps_affinity_on_low_match(self, mock_tokenizer_manager, mock_query_conductor):
        """Default threshold 0 disables the gate: a low prefix hit still uses affinity ranking."""
        ep_a = _make_endpoint(0, active_tokens=50.0)
        ep_b = _make_endpoint(1, active_tokens=50.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 100, "1": 50}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(
            instances, mock_req_info, load_weight=0.0, hit_rate_threshold=0.0
        )
        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 0)

    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    def test_hit_rate_above_threshold_keeps_affinity(self, mock_tokenizer_manager, mock_query_conductor):
        """Best prefix hit rate above the threshold keeps affinity and prefers the longer match."""
        ep_a = _make_endpoint(0, active_tokens=50.0)
        ep_b = _make_endpoint(1, active_tokens=50.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 800, "1": 100}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(
            instances, mock_req_info, load_weight=0.0, hit_rate_threshold=0.5
        )
        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 0)

    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    def test_hit_rate_at_or_below_threshold_falls_back(self, mock_tokenizer_manager, mock_query_conductor):
        """Equal or lower than the threshold declines affinity so the caller can use load_balance."""
        ep_a = _make_endpoint(0, active_tokens=10.0)
        ep_b = _make_endpoint(1, active_tokens=50.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 500, "1": 100}}}}

        ranked = KvCacheAffinityPolicy.select_endpoint_candidates_from_list(
            instances, mock_req_info, load_weight=0.0, hit_rate_threshold=0.5, top_k=2
        )
        self.assertEqual(ranked, [])

        result = KvCacheAffinityPolicy.select_endpoint_from_list(
            instances, mock_req_info, load_weight=0.0, hit_rate_threshold=0.5
        )
        self.assertIsNone(result)

    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    def test_hit_rate_threshold_uses_best_endpoint_not_the_worst(self, mock_tokenizer_manager, mock_query_conductor):
        """The gate compares the cluster-best hit rate, not every endpoint individually."""
        ep_a = _make_endpoint(0, active_tokens=50.0)
        ep_b = _make_endpoint(1, active_tokens=50.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 800, "1": 50}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(
            instances, mock_req_info, load_weight=0.0, hit_rate_threshold=0.5
        )
        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 0)

    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    def test_load_gated_hit_rate_below_threshold_falls_back(self, mock_tokenizer_manager, mock_query_conductor):
        """load_gated uses the same hit-rate gate before the two-stage ranking."""
        from motor.config.coordinator import KV_AFFINITY_MODE_LOAD_GATED

        ep = _make_endpoint(0, active_tokens=10.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 100}}}}

        ranked = KvCacheAffinityPolicy.select_endpoint_candidates_from_list(
            instances,
            mock_req_info,
            mode=KV_AFFINITY_MODE_LOAD_GATED,
            hit_rate_threshold=0.5,
        )
        self.assertEqual(ranked, [])

    def test_folded_single_http_endpoint_records_longest_dp_rank(self):
        ep = _make_endpoint(0)
        raw, rank = KvCacheAffinityPolicy._matched_raw_for_endpoint(
            {
                "0": {"matched_tokens": 128},
                "12": {"matched_tokens": 1024},
            },
            ep,
            True,
        )
        self.assertEqual(rank, 12)
        self.assertEqual(raw["matched_tokens"], 1024)

    def test_folded_dp_rank_absent_when_nothing_matches(self):
        _raw, rank = KvCacheAffinityPolicy._matched_raw_for_endpoint({}, _make_endpoint(0), True)
        self.assertIsNone(rank)

    def test_multi_endpoint_does_not_fold_a_dp_rank(self):
        _raw, rank = KvCacheAffinityPolicy._matched_raw_for_endpoint(
            {"3": {"matched_tokens": 256}},
            _make_endpoint(3),
            False,
        )
        self.assertIsNone(rank)

    def test_remote_matched_blocks_use_local_farthest_end(self):
        """A local Disk prefix must not be counted again as remote CPU."""
        raw = {
            "npu_blocks": 0,
            "cpu_blocks": 0,
            "disk_blocks": 10,
            "npu_end": 0,
            "cpu_end": 0,
            "disk_end": 10,
            "cpu_global_hit": 9,
            "disk_global_hit": 1,
        }
        self.assertEqual(KvCacheAffinityPolicy._remote_matched_blocks(raw), (0, 0))

    @staticmethod
    def _dp_raw(nb=0, cb=0, db=0, ne=0, ce=0, de=0, cg=0, dg=0):
        return {
            "npu_blocks": nb,
            "cpu_blocks": cb,
            "disk_blocks": db,
            "npu_end": ne,
            "cpu_end": ce,
            "disk_end": de,
            "cpu_global_hit": cg,
            "disk_global_hit": dg,
        }

    def test_remote_matched_blocks_scattered_and_disjoint_tiers(self):
        """Scattered local CPU/Disk and Disk-under-CPU-global avoid double-counting and preserve remote blocks."""
        r, wmt = self._dp_raw, KvCacheAffinityPolicy._weighted_matched_tokens
        cases = [
            (r(cb=504, ce=2, cg=1000), (496, 0), (1.0, 1.0, 0.0, 0.5, 0.0), 752 * 128),
            (r(nb=3, cb=5, ne=3, cg=8), (3, 0), (1.0, 1.0, 0.0, 0.5, 0.0), int(round(9.5 * 128))),
            (r(db=8, de=8, cg=6, dg=6), (0, 4), (1.0, 1.0, 0.5, 0.5, 0.5), 6 * 128),
            (r(db=5, de=5, cg=3, dg=9), (0, 7), None, None),
            (r(cb=2, db=8, de=8, cg=10), (0, 0), None, None),
            (r(db=6, de=4, cg=10, dg=2), (6, 0), None, None),
        ]
        for raw, exp_remote, weights, exp_tok in cases:
            self.assertEqual(KvCacheAffinityPolicy._remote_matched_blocks(raw), exp_remote)
            if weights is not None:
                self.assertEqual(wmt(raw, 128, *weights), exp_tok)
        self.assertEqual(
            KvCacheAffinityPolicy._tier_hit_tokens(cases[0][0], 128, include_remote_cpu=False), (0, 504 * 128, 0)
        )
        self.assertEqual(
            wmt(cases[2][0], 128, 1.0, 1.0, 1.0, 1.0, 1.0),
            wmt(KvCacheAffinityPolicy._global_only_raw(6, 6), 128, 1.0, 1.0, 1.0, 1.0, 1.0),
        )

    def test_scattered_local_blocks_clamped_when_remote_tier_weight_disabled(self):
        """Scattered cross-node blocks clamp to contiguous local ends when the tier's remote weight is 0."""
        wmt = KvCacheAffinityPolicy._weighted_matched_tokens
        ssd = self._dp_raw(cb=2, db=4, cg=6, dg=4)
        self.assertEqual(wmt(ssd, 128, 1.0, 1.0, 1.0, 0.5, 0.0), int(round(4.0 * 128)))
        self.assertEqual(wmt(ssd, 128, 1.0, 1.0, 1.0, 1.0, 0.0), 6 * 128)

        ep = _make_endpoint(0)
        inst = Mock(id="obs-1", role=PDRole.ROLE_P, endpoints={"group": {0: ep}})
        inst.get_all_endpoints.return_value = (ep,)
        tenant = {
            "vllm-prefill-obs-1": {"cpu_global_hit": 8, "disk_global_hit": 0, "DP": {"0": self._dp_raw(cb=4, cg=8)}}
        }
        candidates, any_inst, routed = KvCacheAffinityPolicy._collect_load_candidates(
            [inst],
            tenant,
            isl=1024,
            overlap_credit=1.0,
            w_npu=1.0,
            w_cpu=1.0,
            w_disk=1.0,
            w_cpu_remote=0.0,
            w_disk_remote=0.0,
            block_size=128,
        )
        self.assertFalse(any_inst)
        self.assertEqual((candidates[0][1], candidates[0][6], routed), (0, 0, {}))

    def test_weighted_matched_tokens_adds_remote_credit(self):
        raw = {
            "npu_blocks": 2,
            "cpu_blocks": 0,
            "disk_blocks": 0,
            "npu_end": 2,
            "cpu_end": 2,
            "disk_end": 2,
            "cpu_global_hit": 9,
            "disk_global_hit": 0,
        }
        # 2 local NPU + 9 remote CPU at half weight = 6.5 blocks.
        self.assertEqual(
            KvCacheAffinityPolicy._weighted_matched_tokens(raw, 128, 1.0, 1.0, 0.0, 0.5, 0.0),
            832,
        )
        # Remote weights off -> local only (2 blocks).
        self.assertEqual(KvCacheAffinityPolicy._weighted_matched_tokens(raw, 128, 1.0, 1.0, 0.0), 256)

    def test_missing_multi_endpoint_dp_uses_instance_global_root(self):
        raw, rank = KvCacheAffinityPolicy._matched_raw_for_endpoint(
            {"2": {"matched_tokens": 128}},
            _make_endpoint(0),
            False,
            instance_global=(11, 4),
            remote_fold_weights=(1.0, 1.0),
        )
        self.assertIsNone(rank)
        self.assertEqual(raw["cpu_global_hit"], 11)
        self.assertEqual(raw["disk_global_hit"], 4)

    def test_fold_missing_single_endpoint_dp_uses_instance_global_root(self):
        raw, rank = KvCacheAffinityPolicy._matched_raw_for_endpoint(
            {},
            _make_endpoint(0),
            True,
            instance_global=(11, 0),
            remote_fold_weights=(1.0, 0.0),
        )
        self.assertEqual(rank, 0)
        self.assertEqual(raw["cpu_global_hit"], 11)

    def test_fold_ignores_instance_global_when_remote_disabled(self):
        _raw, rank = KvCacheAffinityPolicy._matched_raw_for_endpoint(
            {},
            _make_endpoint(0),
            True,
            instance_global=(11, 0),
            remote_fold_weights=(0.0, 0.0),
        )
        self.assertIsNone(rank)

    def test_collect_candidates_credits_absent_instance_via_tenant_global(self):
        ep = _make_endpoint(0)
        instance = Mock()
        instance.id = 1
        instance.role = PDRole.ROLE_P
        instance.endpoints = {"group": {0: ep}}
        instance.get_all_endpoints.return_value = (ep,)
        tenant = {
            "vllm-prefill-other": {
                "longest_matched": 1408,
                "cpu_global_hit": 11,
                "disk_global_hit": 0,
                "DP": {"0": {"matched_tokens": 0}},
            }
        }

        candidates, any_instance, _ = KvCacheAffinityPolicy._collect_load_candidates(
            [instance],
            tenant,
            isl=1600,
            overlap_credit=1.0,
            w_cpu_remote=0.5,
            block_size=128,
        )
        self.assertTrue(any_instance)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0][1], 704)  # 11 blocks * 0.5 * 128
        self.assertEqual(candidates[0][6], 1408)  # unweighted 11 blocks * 128

    def test_unweighted_prediction_ignores_disabled_remote_media(self):
        """The attribution prediction only counts enabled remote media."""
        ep = _make_endpoint(0)
        instance = Mock()
        instance.id = "inst"
        instance.role = PDRole.ROLE_P
        instance.endpoints = {"group": {0: ep}}
        instance.get_all_endpoints.return_value = (ep,)
        tenant = {
            "vllm-prefill-inst": {
                "DP": {
                    "0": {
                        "npu_blocks": 2,
                        "npu_end": 2,
                        "cpu_blocks": 0,
                        "cpu_end": 2,
                        "disk_blocks": 0,
                        "disk_end": 2,
                        "cpu_global_hit": 9,
                        "disk_global_hit": 0,
                    }
                }
            }
        }

        candidates, _, _ = KvCacheAffinityPolicy._collect_load_candidates(
            [instance],
            tenant,
            isl=2048,
            overlap_credit=1.0,
            block_size=128,
        )
        self.assertEqual(candidates[0][6], 256)  # local 2 blocks only

        candidates, _, _ = KvCacheAffinityPolicy._collect_load_candidates(
            [instance],
            tenant,
            isl=2048,
            overlap_credit=1.0,
            w_cpu_remote=0.5,
            block_size=128,
        )
        self.assertEqual(candidates[0][6], 1408)  # local 2 + remote 9 blocks

    def test_collect_candidates_keeps_fallback_when_remote_disabled(self):
        ep = _make_endpoint(0)
        instance = Mock()
        instance.id = 1
        instance.role = PDRole.ROLE_P
        instance.endpoints = {"group": {0: ep}}
        instance.get_all_endpoints.return_value = (ep,)
        tenant = {
            "vllm-prefill-other": {
                "longest_matched": 1408,
                "cpu_global_hit": 11,
                "disk_global_hit": 0,
                "DP": {"0": {"matched_tokens": 0}},
            }
        }

        _candidates, any_instance, _ = KvCacheAffinityPolicy._collect_load_candidates(
            [instance],
            tenant,
            isl=1600,
            overlap_credit=1.0,
            block_size=128,
        )
        self.assertFalse(any_instance)

    def test_fold_prefers_real_dp_over_synthetic_tie(self):
        """A real DP payload wins a tie against the synthetic instance-root row."""
        raw, rank = KvCacheAffinityPolicy._matched_raw_for_endpoint(
            {
                "1": {
                    "npu_blocks": 3,
                    "cpu_blocks": 0,
                    "disk_blocks": 0,
                    "npu_end": 3,
                    "cpu_end": 3,
                    "disk_end": 3,
                    "cpu_global_hit": 8,
                    "disk_global_hit": 0,
                }
            },
            _make_endpoint(0),
            True,
            instance_global=(11, 0),
            remote_fold_weights=(1.0, 0.0),
        )
        self.assertEqual(rank, 1)
        self.assertEqual(raw["npu_blocks"], 3)

    def test_fold_uses_configured_remote_weight(self):
        """The fold compares remote blocks at the configured discount, not 1.0."""
        dp0 = {
            "npu_blocks": 10,
            "npu_end": 10,
            "cpu_blocks": 0,
            "cpu_end": 10,
            "disk_blocks": 0,
            "disk_end": 10,
            "cpu_global_hit": 0,
            "disk_global_hit": 0,
        }
        dp1 = {
            "npu_blocks": 0,
            "npu_end": 0,
            "cpu_blocks": 0,
            "cpu_end": 0,
            "disk_blocks": 0,
            "disk_end": 0,
            "cpu_global_hit": 16,
            "disk_global_hit": 0,
        }
        raw, rank = KvCacheAffinityPolicy._matched_raw_for_endpoint(
            {"0": dp0, "1": dp1},
            _make_endpoint(0),
            True,
            remote_fold_weights=(0.5, 0.0),
        )
        self.assertEqual(rank, 0)
        self.assertEqual(raw["npu_blocks"], 10)

    def test_collect_candidates_fold_uses_remote_weight(self):
        """The caller passes the configured remote weights into the fold."""
        ep = _make_endpoint(0)
        instance = Mock()
        instance.id = "inst"
        instance.role = PDRole.ROLE_P
        instance.endpoints = {"group": {0: ep}}
        instance.get_all_endpoints.return_value = (ep,)
        tenant = {
            "vllm-prefill-inst": {
                "DP": {
                    "0": {
                        "npu_blocks": 10,
                        "npu_end": 10,
                        "cpu_blocks": 0,
                        "cpu_end": 10,
                        "disk_blocks": 0,
                        "disk_end": 10,
                        "cpu_global_hit": 0,
                        "disk_global_hit": 0,
                    },
                    "1": {
                        "npu_blocks": 0,
                        "npu_end": 0,
                        "cpu_blocks": 0,
                        "cpu_end": 0,
                        "disk_blocks": 0,
                        "disk_end": 0,
                        "cpu_global_hit": 16,
                        "disk_global_hit": 0,
                    },
                }
            }
        }

        _candidates, any_instance, routed = KvCacheAffinityPolicy._collect_load_candidates(
            [instance],
            tenant,
            isl=4096,
            overlap_credit=1.0,
            w_cpu_remote=0.5,
            block_size=128,
        )
        self.assertTrue(any_instance)
        self.assertEqual(routed[(instance.id, ep.id)], 0)

    def test_disabled_remote_medium_does_not_enable_fallback(self):
        """A non-zero global field for a zero-weight medium must not gate affinity."""
        ep = _make_endpoint(0)
        instance = Mock()
        instance.id = 1
        instance.role = PDRole.ROLE_P
        instance.endpoints = {"group": {0: ep}}
        instance.get_all_endpoints.return_value = (ep,)
        tenant = {
            "vllm-prefill-other": {
                "cpu_global_hit": 11,
                "disk_global_hit": 0,
                "DP": {"0": {"matched_tokens": 0}},
            }
        }

        _candidates, any_instance, _ = KvCacheAffinityPolicy._collect_load_candidates(
            [instance],
            tenant,
            isl=1600,
            overlap_credit=1.0,
            w_cpu_remote=0.0,
            w_disk_remote=0.5,
            block_size=128,
        )
        self.assertFalse(any_instance)

    def test_disabled_remote_medium_does_not_credit_instance_global(self):
        """A present instance's disabled-medium root hit is masked to zero."""
        ep = _make_endpoint(0)
        instance = Mock()
        instance.id = "inst"
        instance.role = PDRole.ROLE_P
        instance.endpoints = {"group": {0: ep}}
        instance.get_all_endpoints.return_value = (ep,)
        tenant = {"vllm-prefill-inst": {"cpu_global_hit": 11, "disk_global_hit": 0, "DP": {}}}

        candidates, any_instance, _ = KvCacheAffinityPolicy._collect_load_candidates(
            [instance],
            tenant,
            isl=1600,
            overlap_credit=1.0,
            w_cpu_remote=0.0,
            w_disk_remote=0.5,
            block_size=128,
        )
        self.assertTrue(any_instance)
        self.assertEqual(candidates[0][1], 0)

    def test_select_instance(self):
        """Test _select_instance function"""
        result = self.policy._select_instance()
        self.assertIsNone(result)

    def test_select_endpoint(self):
        """Test _select_endpoint function"""
        mock_instance = Mock()
        result = self.policy._select_endpoint(mock_instance)
        self.assertIsNone(result)


class TestKvCacheAffinityTokenizationUtils(unittest.TestCase):
    def test_content_parts_to_string_extracts_refusal_and_thinking(self):
        content = [
            {"type": "text", "text": "hello"},
            {"type": "refusal", "refusal": "I'm sorry"},
            {"type": "thinking", "thinking": "step1"},
            {"type": "thinking", "reasoning_content": "step2"},
            {"type": "image_url", "image_url": {"url": "x"}},
        ]
        s = content_parts_to_string(content)
        self.assertEqual(
            s,
            "hello\nI'm sorry\nstep1\nstep2\n[Unsupported image_url]",
        )

    def test_preprocess_messages_for_standard_flattens_and_copies(self):
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": [{"type": "refusal", "refusal": "no"}]},
        ]
        processed = preprocess_messages_for_standard(messages)
        self.assertIsNot(processed, messages)
        self.assertEqual(processed[0]["content"], "hi")
        self.assertEqual(processed[1]["content"], "no")
        # Original input must remain unchanged (deepcopy semantics).
        self.assertIsInstance(messages[0]["content"], list)

    def test_preprocess_messages_for_standard_coerces_tool_call_arguments(self):
        messages = [
            {
                "role": "assistant",
                "content": "ok",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "foo", "arguments": '{"a": 1}'},
                    }
                ],
            }
        ]
        processed = preprocess_messages_for_standard(messages)
        self.assertIsInstance(processed[0]["tool_calls"][0]["function"]["arguments"], dict)
        self.assertEqual(processed[0]["tool_calls"][0]["function"]["arguments"], {"a": 1})
        self.assertEqual(messages[0]["tool_calls"][0]["function"]["arguments"], '{"a": 1}')

    def test_preprocess_messages_for_standard_pops_empty_tool_calls(self):
        messages = [{"role": "assistant", "content": "ok", "tool_calls": []}]
        processed = preprocess_messages_for_standard(messages)
        self.assertNotIn("tool_calls", processed[0])
        self.assertEqual(messages[0]["tool_calls"], [])

    def test_preprocess_messages_for_standard_flattens_tool_role_list_content(self):
        messages = [
            {
                "role": "tool",
                "content": [{"type": "text", "text": "Weather data"}],
                "tool_call_id": "call_1",
            }
        ]
        processed = preprocess_messages_for_standard(messages)
        self.assertEqual(processed[0]["content"], "Weather data")
        self.assertIsInstance(messages[0]["content"], list)

    def test_preprocess_messages_for_dsv4_flattens_messages_and_sorts_tools(self):
        messages = [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "foo", "arguments": "{\"a\": 1}"},
                    }
                ],
            }
        ]
        tools = [
            {
                "type": "function",
                "function": {"parameters": {}, "description": "d", "name": "foo"},
            }
        ]
        processed_messages, processed_tools = preprocess_messages_for_dsv4(messages, tools)
        self.assertEqual(processed_messages[0]["content"], "ok")
        self.assertIsInstance(processed_messages[0]["tool_calls"][0]["function"]["arguments"], dict)
        # Tools should be a copy and function keys should be sorted by priority (name, description, parameters).
        self.assertIsNot(processed_tools, tools)
        self.assertEqual(list(processed_tools[0]["function"].keys()), ["name", "description", "parameters"])


class TestTokenizerManagerDsv4(unittest.TestCase):
    def _make_manager(
        self,
        tokenizer: Mock,
        *,
        is_dsv4: bool,
        engine_type: str = "vllm",
        vllm_dsv4_tokenizer: bool = True,
    ) -> TokenizerManager:
        # Bypass singleton init (which tries to load real tokenizers / config).
        manager = TokenizerManager.__new__(TokenizerManager)
        manager.tokenizer = tokenizer
        manager._is_dsv4 = is_dsv4
        manager._vllm_dsv4_tokenizer = vllm_dsv4_tokenizer
        manager.engine_type = engine_type
        manager.openai_standard = os.environ.get("OPENAI_STANDARD", "STANDARD")
        return manager

    def test_build_dsv4_chat_template_kwargs(self):
        build = TokenizerManager._build_dsv4_chat_template_kwargs

        self.assertEqual(build(None), {"tokenize": True, "drop_thinking": True})

        req_data = {"reasoning_effort": "none"}
        self.assertEqual(
            build(req_data),
            {"tokenize": True, "drop_thinking": True, "reasoning_effort": "none", "enable_thinking": False},
        )

        req_data = {"reasoning_effort": "medium", "chat_template_kwargs": {"foo": 1}}
        self.assertEqual(
            build(req_data),
            {
                "tokenize": True,
                "drop_thinking": True,
                "reasoning_effort": "medium",
                "foo": 1,
                "enable_thinking": True,
            },
        )

        # If caller already supplied enable_thinking, we must not override it.
        req_data = {
            "reasoning_effort": "none",
            "chat_template_kwargs": {"enable_thinking": True},
        }
        self.assertEqual(
            build(req_data),
            {"tokenize": True, "drop_thinking": True, "reasoning_effort": "none", "enable_thinking": True},
        )

    def test_build_standard_chat_template_kwargs(self):
        build = TokenizerManager._build_standard_chat_template_kwargs
        self.assertEqual(
            build(None, tokenize=True),
            {"add_generation_prompt": True, "tokenize": True, "return_dict": False},
        )
        self.assertEqual(
            build(None, tokenize=False),
            {"add_generation_prompt": True, "tokenize": False},
        )
        req_data = {
            "reasoning_effort": "none",
            "chat_template_kwargs": {"foo": 1},
            "continue_final_message": True,
        }
        kwargs = build(req_data, tokenize=True)
        self.assertFalse(kwargs["add_generation_prompt"])
        self.assertTrue(kwargs["continue_final_message"])
        self.assertEqual(kwargs["foo"], 1)
        self.assertEqual(kwargs["reasoning_effort"], "none")
        self.assertFalse(kwargs["enable_thinking"])

        thinking_kwargs = build({"thinking": {"type": "disabled"}}, tokenize=True)
        self.assertFalse(thinking_kwargs["enable_thinking"])

    def test_apply_chat_template_dsv4_passes_preprocessed_inputs_and_kwargs(self):
        tokenizer = Mock()
        tokenizer.apply_chat_template.return_value = [1, 2, 3]
        manager = self._make_manager(tokenizer, is_dsv4=True)

        messages = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
        tools = [{"type": "function", "function": {"parameters": {}, "description": "d", "name": "foo"}}]
        req_data = {"reasoning_effort": "none"}

        out = manager._apply_chat_template_dsv4(messages, tools, req_data)
        self.assertEqual(out, [1, 2, 3])

        _args, kwargs = tokenizer.apply_chat_template.call_args
        self.assertEqual(kwargs["reasoning_effort"], "none")
        self.assertEqual(kwargs["enable_thinking"], False)
        self.assertEqual(kwargs["tokenize"], True)
        self.assertEqual(kwargs["drop_thinking"], True)
        # Messages content should be flattened to string before reaching tokenizer.
        self.assertEqual(_args[0][0]["content"], "hi")
        # Tools should be forwarded (and preprocessed) as well.
        self.assertEqual(kwargs["tools"][0]["function"]["name"], "foo")

    def test_apply_chat_template_dsv4_encodes_string_result(self):
        tokenizer = Mock()
        tokenizer.apply_chat_template.return_value = "PROMPT"
        tokenizer.encode.return_value = [9, 9]
        manager = self._make_manager(tokenizer, is_dsv4=True)

        out = manager._apply_chat_template_dsv4([{"role": "user", "content": "hi"}], None, None)
        self.assertEqual(out, [9, 9])
        tokenizer.encode.assert_called_once_with("PROMPT", add_special_tokens=False)

    def test_apply_chat_template_dsv4_primary_failure_fail_closed(self):
        tokenizer = Mock()
        tokenizer.apply_chat_template.side_effect = RuntimeError("boom")
        manager = self._make_manager(tokenizer, is_dsv4=True)

        out = manager.apply_chat_template([{"role": "user", "content": "hi"}], None, None)
        self.assertEqual(out, [])
        self.assertEqual(tokenizer.apply_chat_template.call_count, 1)

    def test_apply_chat_template_dsv4_encodes_markers_without_chat_template(self):
        tokenizer = Mock()
        tokenizer.chat_template = None
        tokenizer.encode.return_value = [11, 22, 33]
        manager = self._make_manager(tokenizer, is_dsv4=True, vllm_dsv4_tokenizer=False)

        out = manager._apply_chat_template_dsv4([{"role": "user", "content": "hi"}], None, None)
        self.assertEqual(out, [11, 22, 33])
        tokenizer.apply_chat_template.assert_not_called()
        encoded = tokenizer.encode.call_args[0][0]
        self.assertEqual(encoded, "<｜User｜>hi<｜Assistant｜>")

    def test_apply_chat_template_dsv4_sglang_uses_sglang_encoder(self):
        """SGLang keeps its own encoder even when the vLLM tokenizer loaded."""
        tokenizer = Mock()
        tokenizer.apply_chat_template.return_value = [1, 2, 3]
        tokenizer.encode.return_value = [9, 9]
        manager = self._make_manager(tokenizer, is_dsv4=True, engine_type="sglang")
        self.assertTrue(manager._vllm_dsv4_tokenizer)

        out = manager._apply_chat_template_dsv4([{"role": "user", "content": "hi"}], None, None)

        self.assertEqual(out, [9, 9])
        tokenizer.apply_chat_template.assert_not_called()
        self.assertEqual(
            tokenizer.encode.call_args[0][0],
            "<｜begin▁of▁sentence｜><｜User｜>hi<｜Assistant｜></think>",
        )

    def test_encode_dsv4_messages_vllm_multiturn_keeps_assistant_marker(self):
        tokenizer = Mock()
        tokenizer.chat_template = None
        tokenizer.encode.return_value = [1]
        manager = self._make_manager(tokenizer, is_dsv4=True, engine_type="vllm")

        manager._encode_dsv4_messages(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "q2"},
            ]
        )
        encoded = tokenizer.encode.call_args[0][0]
        self.assertEqual(
            encoded,
            "<｜User｜>sys<｜User｜>q1<｜Assistant｜>a1<｜end▁of▁sentence｜><｜User｜>q2<｜Assistant｜>",
        )
        self.assertNotIn("</think>", encoded)

    def test_encode_dsv4_messages_matches_sglang_multiturn(self):
        tokenizer = Mock()
        tokenizer.chat_template = None
        tokenizer.encode.return_value = [1]
        manager = self._make_manager(tokenizer, is_dsv4=True, engine_type="sglang")

        manager._encode_dsv4_messages(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "q2"},
            ]
        )
        encoded = tokenizer.encode.call_args[0][0]
        self.assertEqual(
            encoded,
            "<｜begin▁of▁sentence｜>sys<｜User｜>q1<｜Assistant｜></think>a1"
            "<｜end▁of▁sentence｜><｜User｜>q2<｜Assistant｜></think>",
        )

    def test_deepseek_tokenizer_mode_from_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = tmp_path / "config.json"

            cfg.write_text(json.dumps({"model_type": "deepseek_v41"}), encoding="utf-8")
            self.assertEqual(TokenizerManager._deepseek_tokenizer_mode(str(tmp_path)), "deepseek_v41")

            cfg.write_text(json.dumps({"architectures": ["DeepseekV41ForCausalLM"]}), encoding="utf-8")
            self.assertEqual(TokenizerManager._deepseek_tokenizer_mode(str(tmp_path)), "deepseek_v41")

            cfg.write_text(json.dumps({"model_type": "deepseek_v4"}), encoding="utf-8")
            self.assertEqual(TokenizerManager._deepseek_tokenizer_mode(str(tmp_path)), "deepseek_v4")

            cfg.write_text(json.dumps({"architectures": ["DeepseekV4ForCausalLM"]}), encoding="utf-8")
            self.assertEqual(TokenizerManager._deepseek_tokenizer_mode(str(tmp_path)), "deepseek_v4")

        with tempfile.TemporaryDirectory() as tmp2:
            self.assertIsNone(TokenizerManager._deepseek_tokenizer_mode(tmp2))

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_load_aware_no_instance_data(self, mock_tokenizer_manager, mock_query_conductor):
        """load_weight > 0: tenant has no data for our instances, fall back (return None)."""
        mock_instance = Mock()
        mock_instance.id = "inst"
        ep = _make_endpoint(0)
        mock_instance.endpoints = {"group": {0: ep}}
        mock_instance.get_all_endpoints.return_value = (ep,)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        # Prompt >= one block so the conductor is queried (sub-block fast path off).
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(2048))
        mock_tokenizer_manager.return_value = mock_tokenizer

        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-other": {"DP": {"0": 1}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info, load_weight=1.0)

        self.assertIsNone(result)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_candidates_returns_topk_ranked_by_score(self, mock_tokenizer_manager, mock_query_conductor):
        """select_endpoint_candidates_from_list returns up to top_k candidates ranked best-first."""
        # Equal cached prefix on all -> affinity ties -> ranked purely by load ascending.
        ep_a = _make_endpoint(0, active_tokens=100.0)
        ep_b = _make_endpoint(1, active_tokens=10.0)
        ep_c = _make_endpoint(2, active_tokens=50.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b, 2: ep_c}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b, ep_c)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}

        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = [1, 2, 3]
        mock_tokenizer_manager.return_value = mock_tokenizer

        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 3, "1": 3, "2": 3}}}}

        ranked = KvCacheAffinityPolicy.select_endpoint_candidates_from_list(
            instances, mock_req_info, load_weight=1.0, top_k=2
        )

        self.assertIsNotNone(ranked)
        self.assertEqual(len(ranked), 2)
        # Best-first by load: ep_b (10) then ep_c (50); ep_a (100) drops off at top_k=2.
        self.assertEqual([ep.id for _inst, ep, _score in ranked], [1, 2])

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_default_mode_is_unified_and_load_aware(self, mock_tokenizer_manager, mock_query_conductor):
        """With no mode/knobs, the default is unified scoring with load_weight=1.0 (load-aware)."""
        # Equal cached prefix on both endpoints -> affinity ties -> load (default weight 1.0) decides.
        ep_a = _make_endpoint(0, active_tokens=100.0)
        ep_b = _make_endpoint(1, active_tokens=10.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = [1, 2, 3]
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 3, "1": 3}}}}

        # No mode, no load params -> defaults (unified, load_weight=1.0) -> the lighter endpoint wins.
        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 1)

    @patch.object(KvCacheAffinityPolicy, '_conductor_block_size', return_value=16)
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_short_prompt_skips_conductor_and_routes_by_load(
        self, mock_tokenizer_manager, mock_query_conductor, _mock_block_size
    ):
        """A prompt shorter than one block skips the conductor query and selects by load."""
        ep_a = _make_endpoint(0, active_tokens=100.0)
        ep_b = _make_endpoint(1, active_tokens=10.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hi"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = [1, 2, 3]  # 3 tokens < block_size (16)
        mock_tokenizer_manager.return_value = mock_tokenizer

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        # No network round-trip, and the all-zero match map leaves load to decide -> lighter wins.
        mock_query_conductor.assert_not_called()
        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 1)

    @patch.object(KvCacheAffinityPolicy, '_conductor_block_size', return_value=16)
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_full_block_prompt_still_queries_conductor(
        self, mock_tokenizer_manager, mock_query_conductor, _mock_block_size
    ):
        """A prompt of at least one block still consults the conductor (fast path not taken)."""
        ep_a = _make_endpoint(0, active_tokens=100.0)
        ep_b = _make_endpoint(1, active_tokens=100.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep_a, 1: ep_b}}
        mock_instance.get_all_endpoints.return_value = (ep_a, ep_b)
        instances = [mock_instance]

        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hi"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(32))  # 32 tokens >= block_size (16)
        mock_tokenizer_manager.return_value = mock_tokenizer
        # ep_a has the longer cached prefix; with equal load it must win, proving the query ran.
        mock_query_conductor.return_value = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 16, "1": 0}}}}

        result = KvCacheAffinityPolicy.select_endpoint_from_list(instances, mock_req_info)

        mock_query_conductor.assert_called_once()
        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 0)

    @staticmethod
    def _three_endpoint_instance():
        """One instance, three endpoints with distinct (load, affinity) profiles for gating tests."""
        # id: (active_tokens=load, matched tokens)
        #   0 -> highest affinity (1000) but highest load (100)
        #   1 -> lowest load (10), modest affinity (500)
        #   2 -> 2nd lowest load (20), high affinity (800)
        ep0 = _make_endpoint(0, active_tokens=100.0)
        ep1 = _make_endpoint(1, active_tokens=10.0)
        ep2 = _make_endpoint(2, active_tokens=20.0)
        mock_instance = Mock()
        mock_instance.id = "inst"
        mock_instance.endpoints = {"group": {0: ep0, 1: ep1, 2: ep2}}
        mock_instance.get_all_endpoints.return_value = (ep0, ep1, ep2)
        conductor = {TENANT_ID: {"vllm-prefill-inst": {"DP": {"0": 1000, "1": 500, "2": 800}}}}
        return [mock_instance], conductor

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_load_gated_picks_best_affinity_among_least_loaded(
        self, mock_tokenizer_manager, mock_query_conductor
    ):
        """load_gate_topn=2: choose among the 2 least-loaded endpoints, then the longest prefix."""
        instances, conductor = self._three_endpoint_instance()
        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = conductor

        result = KvCacheAffinityPolicy.select_endpoint_from_list(
            instances, mock_req_info, mode="load_gated", load_gate_topn=2
        )

        # 2 least-loaded are ep1(10) and ep2(20); ep0 (highest affinity) is gated out by load.
        # Among the survivors ep2 has the longer prefix (800 > 500) -> chosen.
        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 2)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_load_gated_topn1_is_pure_lowest_load(self, mock_tokenizer_manager, mock_query_conductor):
        """load_gate_topn=1: the gate alone decides -> the single least-loaded endpoint wins."""
        instances, conductor = self._three_endpoint_instance()
        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = conductor

        result = KvCacheAffinityPolicy.select_endpoint_from_list(
            instances, mock_req_info, mode="load_gated", load_gate_topn=1
        )

        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 1)  # lowest load, affinity irrelevant

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_endpoint_load_gated_ignores_load_weight(self, mock_tokenizer_manager, mock_query_conductor):
        """In load_gated mode the gate decides; load_weight (a unified-only knob) is ignored."""
        instances, conductor = self._three_endpoint_instance()
        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = conductor

        # The unified score would pick ep0 (0 + 100 = 100, vs ep1 510, ep2 220). load_gated must
        # still pick ep2 regardless of load_weight, proving the mode selection wins.
        result = KvCacheAffinityPolicy.select_endpoint_from_list(
            instances, mock_req_info, mode="load_gated", load_weight=1.0, load_gate_topn=2
        )

        self.assertIsNotNone(result)
        self.assertEqual(result[1].id, 2)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_select_candidates_load_gated_returns_topk_within_gate(self, mock_tokenizer_manager, mock_query_conductor):
        """load_gated top_k ranks within the least-loaded set by longest prefix, best-first."""
        instances, conductor = self._three_endpoint_instance()
        mock_req_info = Mock()
        mock_req_info.req_data = {"prompt": "hello"}
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = list(range(1000))
        mock_tokenizer_manager.return_value = mock_tokenizer
        mock_query_conductor.return_value = conductor

        # 2 least-loaded are ep1(load 10, matched 500) and ep2(load 20, matched 800); ep0 (load
        # 100) is gated out. Within the gate, rank by matched desc -> ep2 then ep1.
        ranked = KvCacheAffinityPolicy.select_endpoint_candidates_from_list(
            instances, mock_req_info, mode="load_gated", load_gate_topn=2, top_k=2
        )

        self.assertIsNotNone(ranked)
        self.assertEqual([ep.id for _inst, ep, _score in ranked], [2, 1])

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_ensure_token_ids_caches_and_reuses(self, mock_tokenizer_manager):
        """_ensure_token_ids tokenizes once, caches on req_info, and reuses on later calls."""
        mock_tokenizer = Mock()
        mock_tokenizer.encode.return_value = [7, 8, 9]
        mock_tokenizer_manager.return_value = mock_tokenizer

        req = Mock()
        req.req_data = {"prompt": "hi"}
        req.token_ids = None  # not yet tokenized

        ids1 = KvCacheAffinityPolicy._ensure_token_ids(req)
        self.assertEqual(ids1, [7, 8, 9])
        self.assertEqual(req.token_ids, [7, 8, 9])  # cached on req_info for load accounting
        mock_tokenizer.encode.assert_called_once()

        # Second call hits the cache -> tokenizer is not invoked again.
        ids2 = KvCacheAffinityPolicy._ensure_token_ids(req)
        self.assertEqual(ids2, [7, 8, 9])
        mock_tokenizer.encode.assert_called_once()

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_responses_input_is_tokenized_without_changing_native_body(self, mock_tokenizer_manager):
        """Responses uses a scheduling-only message view while preserving engine input."""
        tokenizer_manager = Mock()
        tokenizer_manager.apply_chat_template.return_value = [11, 12, 13]
        mock_tokenizer_manager.return_value = tokenizer_manager
        native_body = {
            "model": "qwen3",
            "instructions": "Answer briefly.",
            "input": "Hello",
        }
        req = Mock()
        req.req_data = native_body.copy()
        req.token_ids = None
        req.effective_entry_api.return_value = "v1/responses"

        ids = KvCacheAffinityPolicy._ensure_token_ids(req)

        self.assertEqual(ids, [11, 12, 13])
        tokenizer_manager.apply_chat_template.assert_called_once_with(
            [
                {"role": "system", "content": "Answer briefly."},
                {"role": "user", "content": "Hello"},
            ],
            None,
            req_data=native_body,
        )
        self.assertEqual(req.req_data, native_body)

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_ensure_token_ids_prefers_obfuscated_engine_tokens(self, mock_tokenizer_manager):
        """KV Conductor must hash the same physical token IDs that entered the protected model."""
        req = Mock()
        req.req_data = {"prompt": "hi"}
        req.token_ids = [7, 8, 9]
        req.engine_token_ids = [107, 108, 109]

        self.assertEqual(KvCacheAffinityPolicy._ensure_token_ids(req), [107, 108, 109])
        mock_tokenizer_manager.assert_not_called()

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.attach_block_offsets')
    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager')
    def test_ensure_token_ids_attaches_chat_block_offsets(self, mock_tokenizer_manager, mock_attach_block_offsets):
        """Chat tokenization must keep the server-side block-offset translation wired in."""
        messages = [{"role": "user", "content": "hi"}]
        tools = [{"type": "function", "function": {"name": "lookup"}}]
        tokenizer_manager = mock_tokenizer_manager.return_value
        tokenizer_manager.apply_chat_template.return_value = [7, 8, 9]
        tokenizer_manager.tokenizer = object()

        req = Mock()
        req.req_data = {"messages": messages, "tools": tools}
        req.token_ids = None

        token_ids = KvCacheAffinityPolicy._ensure_token_ids(req)

        self.assertEqual(token_ids, [7, 8, 9])
        mock_attach_block_offsets.assert_called_once_with(
            req,
            messages,
            tools,
            tokenizer=tokenizer_manager.tokenizer,
        )


class TestKvAffinityFallbackConsolidation(unittest.TestCase):
    """Consolidated kv_cache_affinity -> load_balance -> round_robin fallback chain (#5)."""

    _AFFINITY = (
        "motor.coordinator.scheduler.runtime.builtin_endpoint_policy."
        "KvCacheAffinityPolicy.select_endpoint_candidates_from_list"
    )
    _RR = "motor.coordinator.scheduler.runtime.builtin_endpoint_policy.RoundRobinPolicy.select_instance_from_list"

    @staticmethod
    def _make_client():
        from motor.coordinator.scheduler.runtime.scheduler_client import (
            AsyncSchedulerClient,
            SchedulerClientConfig,
        )

        return AsyncSchedulerClient(SchedulerClientConfig(scheduler_type="kv_cache_affinity"))

    def test_invalid_mode_warns_and_falls_back_to_unified(self):
        """An invalid kv_affinity.mode logs a warning and falls back to unified (not silent)."""
        from motor.coordinator.scheduler.runtime.scheduler_client import (
            AsyncSchedulerClient,
            SchedulerClientConfig,
        )
        from motor.config.coordinator import KV_AFFINITY_MODE_UNIFIED

        from motor.config.coordinator import KvAffinityConfig

        with patch("motor.coordinator.scheduler.runtime.scheduler_client.logger.warning") as warn:
            client = AsyncSchedulerClient(
                SchedulerClientConfig(
                    scheduler_type="kv_cache_affinity",
                    kv_affinity=KvAffinityConfig(mode="bogus"),
                )
            )
        self.assertEqual(client._kv_affinity_mode, KV_AFFINITY_MODE_UNIFIED)
        self.assertTrue(
            any("kv_affinity.mode" in str(c.args[0]) for c in warn.call_args_list),
            "expected a warning mentioning kv_affinity.mode",
        )

    def test_remote_weights_are_read_and_clamped(self):
        from motor.coordinator.scheduler.runtime.scheduler_client import (
            AsyncSchedulerClient,
            SchedulerClientConfig,
        )
        from motor.config.coordinator import KvAffinityConfig

        client = AsyncSchedulerClient(
            SchedulerClientConfig(
                scheduler_type="kv_cache_affinity",
                kv_affinity=KvAffinityConfig(w_cpu_remote=-1.0, w_disk_remote=0.5),
            )
        )
        self.assertEqual(client._kv_affinity_w_cpu_remote, 0.0)
        self.assertEqual(client._kv_affinity_w_disk_remote, 0.5)

    def test_prefill_affinity_hit_uses_affinity(self):
        """ROLE_P with a conductor match returns the ranked affinity candidates, no fallback."""
        from motor.coordinator.scheduler.runtime.zmq_protocol import (
            CANDIDATE_POLICY_KV_CACHE_AFFINITY,
        )

        client = self._make_client()
        inst, ep = Mock(), Mock()
        req = Mock()
        req.req_data = {"prompt": "x"}
        ranked = [(inst, ep, 0.0)]
        with patch(self._AFFINITY, return_value=ranked):
            cands, policy = client._select_endpoint_candidates_from_list_with_policy(
                [Mock()], PDRole.ROLE_P, req, top_k=1
            )
        self.assertEqual(policy, CANDIDATE_POLICY_KV_CACHE_AFFINITY)
        self.assertEqual(cands, ranked)

    def test_prefill_affinity_miss_falls_back_to_load_balance(self):
        """ROLE_P with no conductor match falls through to the single load_balance fallback."""
        from motor.coordinator.scheduler.runtime.zmq_protocol import CANDIDATE_POLICY_LOAD_BALANCE

        client = self._make_client()
        inst, ep = Mock(), Mock()
        req = Mock()
        req.req_data = {"prompt": "x"}
        with (
            patch(self._AFFINITY, return_value=None),
            patch(
                "motor.coordinator.scheduler.runtime.builtin_endpoint_policy._LoadBalance._rank_candidates",
                return_value=[(inst, ep, 1.0)],
            ) as lb,
        ):
            cands, policy = client._select_endpoint_candidates_from_list_with_policy(
                [Mock()], PDRole.ROLE_P, req, top_k=1
            )
        self.assertEqual(policy, CANDIDATE_POLICY_LOAD_BALANCE)
        self.assertEqual(cands, [(inst, ep, 1.0)])
        lb.assert_called_once()

    def test_prefill_low_hit_rate_falls_back_to_load_balance_without_conductor_warning(self):
        """Affinity declining on hit_rate_threshold returns [] and falls back without a conductor warning."""
        from motor.coordinator.scheduler.runtime.zmq_protocol import CANDIDATE_POLICY_LOAD_BALANCE

        client = self._make_client()
        inst, ep = Mock(), Mock()
        req = Mock()
        req.req_data = {"prompt": "x"}
        with (
            patch(self._AFFINITY, return_value=[]),
            patch(
                "motor.coordinator.scheduler.runtime.builtin_endpoint_policy._LoadBalance._rank_candidates",
                return_value=[(inst, ep, 1.0)],
            ) as lb,
            patch("motor.coordinator.scheduler.runtime.builtin_endpoint_policy.logger.warning") as warn,
        ):
            cands, policy = client._select_endpoint_candidates_from_list_with_policy(
                [Mock()], PDRole.ROLE_P, req, top_k=1
            )
        self.assertEqual(policy, CANDIDATE_POLICY_LOAD_BALANCE)
        self.assertEqual(cands, [(inst, ep, 1.0)])
        lb.assert_called_once()
        self.assertFalse(
            any("no conductor match" in str(call.args[0]) for call in warn.call_args_list),
            "low hit-rate fallback must not be logged as a conductor failure",
        )

    def test_client_clamps_hit_rate_threshold(self):
        """Scheduler client stores kv_affinity.hit_rate_threshold clamped to [0, 1]."""
        from motor.coordinator.scheduler.runtime.scheduler_client import (
            AsyncSchedulerClient,
            SchedulerClientConfig,
        )
        from motor.config.coordinator import KvAffinityConfig

        client = AsyncSchedulerClient(
            SchedulerClientConfig(
                scheduler_type="kv_cache_affinity",
                kv_affinity=KvAffinityConfig(hit_rate_threshold=0.35),
            )
        )
        self.assertEqual(client._kv_affinity_hit_rate_threshold, 0.35)

        clamped = AsyncSchedulerClient(
            SchedulerClientConfig(
                scheduler_type="kv_cache_affinity",
                kv_affinity=KvAffinityConfig(hit_rate_threshold=1.5),
            )
        )
        self.assertEqual(clamped._kv_affinity_hit_rate_threshold, 1.0)

        req = Mock()
        req.req_data = {"prompt": "x"}
        with patch(self._AFFINITY, return_value=[(Mock(), Mock(), 0.0)]) as affinity:
            client._select_endpoint_candidates_from_list_with_policy([Mock()], PDRole.ROLE_P, req, top_k=1)
        self.assertEqual(affinity.call_args.kwargs["hit_rate_threshold"], 0.35)

    def test_non_prefill_role_uses_load_balance_without_affinity(self):
        """Non-prefill roles never consult conductor affinity; they use the same fallback path."""
        from motor.coordinator.scheduler.runtime.zmq_protocol import CANDIDATE_POLICY_LOAD_BALANCE

        client = self._make_client()
        inst, ep = Mock(), Mock()
        req = Mock()
        req.req_data = {}
        with (
            patch(self._AFFINITY) as affinity,
            patch(
                "motor.coordinator.scheduler.runtime.builtin_endpoint_policy._LoadBalance._rank_candidates",
                return_value=[(inst, ep, 2.0)],
            ),
        ):
            cands, policy = client._select_endpoint_candidates_from_list_with_policy(
                [Mock()], PDRole.ROLE_D, req, top_k=1
            )
        affinity.assert_not_called()
        self.assertEqual(policy, CANDIDATE_POLICY_LOAD_BALANCE)
        self.assertEqual(cands, [(inst, ep, 2.0)])

    def test_load_balance_empty_falls_back_to_round_robin(self):
        """When load_balance yields nothing, the chain ends at round_robin (unchanged behavior)."""
        from motor.coordinator.scheduler.runtime.zmq_protocol import CANDIDATE_POLICY_ROUND_ROBIN

        client = self._make_client()
        inst, ep = Mock(), Mock()
        req = Mock()
        req.req_data = {"prompt": "x"}
        with (
            patch(self._AFFINITY, return_value=None),
            patch(
                "motor.coordinator.scheduler.runtime.builtin_endpoint_policy._LoadBalance._rank_candidates",
                return_value=[],
            ),
            patch(self._RR, return_value=(inst, 1)),
            patch.object(client, "_select_endpoint_for_instance", return_value=(inst, ep)),
        ):
            cands, policy = client._select_endpoint_candidates_from_list_with_policy(
                [Mock()], PDRole.ROLE_P, req, top_k=1
            )
        self.assertEqual(policy, CANDIDATE_POLICY_ROUND_ROBIN)
        self.assertEqual(cands, [(inst, ep, 0.0)])


class TestTokenizerManagerFunction(unittest.TestCase):
    """Test TokenizerManager class"""

    def setUp(self):
        _reset_tokenizer_manager_singleton()

    def tearDown(self):
        _reset_tokenizer_manager_singleton()

    @patch('motor.config.coordinator.CoordinatorConfig')
    def test_init_with_model_path(self, mock_config_class):
        """Test tokenizer manager"""
        mock_config = Mock()
        mock_config.scheduler_config.kv_conductor_config.conductor_service = "test_service"
        mock_config.scheduler_config.kv_conductor_config.model_path = "/path/to/model"
        mock_config.scheduler_config.kv_conductor_config.engine_type = "vllm"
        mock_config.tracer_config.endpoint = ""
        mock_config_class.return_value = mock_config

        # Mock tokenizer
        mock_tokenizer = Mock()
        mock_tokenizer.apply_chat_template.return_value = [1, 2, 3]
        mock_tokenizer.encode.return_value = [4, 5, 6]
        transformers_mod = Mock()
        transformers_mod.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

        # Create TokenizerManager
        with patch.dict("sys.modules", {"transformers": transformers_mod}):
            with patch.object(TokenizerManager, "_deepseek_tokenizer_mode", return_value=None):
                tokenizer_manager = TokenizerManager(mock_config)

        # Verifying Initialization
        self.assertTrue(hasattr(tokenizer_manager, '_initialized'))
        self.assertEqual(tokenizer_manager.tokenizer, mock_tokenizer)

        # Performing the test
        result = tokenizer_manager.apply_chat_template([{"role": "user", "content": "hello"}])

        # verification result
        self.assertEqual(result, [1, 2, 3])

        # Performing the test
        result = tokenizer_manager.encode("hello")

        # verification result
        self.assertEqual(result, [4, 5, 6])

        # Set tokenizer None
        tokenizer_manager.tokenizer = None

        # Performing the test
        result = tokenizer_manager.apply_chat_template([{"role": "user", "content": "hello"}])

        # verification result
        self.assertEqual(result, [])

        # Performing the test
        result = tokenizer_manager.encode("hello")

        # verification result
        self.assertEqual(result, [])

    def test_external_affinity_loads_tokenizer_from_engine_model_path(self):
        """External affinity owns token accounting without depending on the scheduler type."""
        mock_config = Mock()
        mock_config.scheduler_config = SchedulerConfig(
            prefill_scheduler_type=SchedulerType.ROUND_ROBIN,
            policy_plugin=[PolicyPluginConfig(role=["prefill"], name="mindagent.motor_affinity")],
        )
        mock_config.engine_model_paths = ["/path/from/engine"]
        mock_config.tracer_config.endpoint = ""
        mock_config.render_config.enable = False
        mock_config.context_budget_mode = CONTEXT_BUDGET_OFF
        mock_tokenizer = Mock()
        transformers_mod = Mock()
        transformers_mod.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

        with (
            patch.dict("sys.modules", {"transformers": transformers_mod}),
            patch.object(TokenizerManager, "_deepseek_tokenizer_mode", return_value=None),
        ):
            manager = TokenizerManager(mock_config)

        self.assertEqual(manager.model_path, "/path/from/engine")
        self.assertIs(manager.tokenizer, mock_tokenizer)
        transformers_mod.AutoTokenizer.from_pretrained.assert_called_once_with(
            "/path/from/engine",
            trust_remote_code=True,
        )

    def test_external_affinity_render_enabled_does_not_preload_tokenizer(self):
        mock_config = Mock()
        mock_config.scheduler_config = SchedulerConfig(
            prefill_scheduler_type=SchedulerType.ROUND_ROBIN,
            policy_plugin=[PolicyPluginConfig(role=["prefill"], name="mindagent.motor_affinity")],
        )
        mock_config.engine_model_paths = ["/path/from/engine"]
        mock_config.tracer_config.endpoint = ""
        mock_config.render_config.enable = True
        mock_config.context_budget_mode = CONTEXT_BUDGET_OFF

        with patch.object(TokenizerManager, "get_tokenizer") as load_tokenizer:
            manager = TokenizerManager(mock_config)

        load_tokenizer.assert_not_called()
        self.assertEqual(manager.model_path, "/path/from/engine")
        self.assertIsNone(manager.tokenizer)

    def test_builtin_rebalance_loads_tokenizer_without_policy_plugin(self):
        mock_config = Mock()
        mock_config.scheduler_config = SchedulerConfig(
            prefill_scheduler_type=SchedulerType.ROUND_ROBIN,
            session_affinity_rebalance={
                "enabled": True,
                "budget": 1000,
                "state_dir": "/dev/shm",
            },
        )
        mock_config.engine_model_paths = ["/path/from/engine"]
        mock_config.tracer_config.endpoint = ""
        mock_config.render_config.enable = False
        mock_config.context_budget_mode = CONTEXT_BUDGET_OFF
        mock_tokenizer = Mock()
        transformers_mod = Mock()
        transformers_mod.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

        with (
            patch.dict("sys.modules", {"transformers": transformers_mod}),
            patch.object(TokenizerManager, "_deepseek_tokenizer_mode", return_value=None),
        ):
            manager = TokenizerManager(mock_config)

        self.assertEqual(manager.model_path, "/path/from/engine")
        self.assertIs(manager.tokenizer, mock_tokenizer)

    def _mock_tokenizer_config(self, engine_type: str):
        mock_config = Mock()
        mock_config.scheduler_config.kv_conductor_config.conductor_service = "test_service"
        mock_config.scheduler_config.kv_conductor_config.model_path = "/path/to/model"
        mock_config.scheduler_config.kv_conductor_config.engine_type = engine_type
        mock_config.tracer_config.endpoint = ""
        return mock_config

    def _install_dsv4_module(self, mock_tokenizer):
        import types

        registry_mod = types.ModuleType("vllm.tokenizers.registry")
        tokenizer_registry = Mock()
        tokenizer_registry.load_tokenizer.return_value = mock_tokenizer
        setattr(registry_mod, "TokenizerRegistry", tokenizer_registry)
        return (
            {
                "vllm": types.ModuleType("vllm"),
                "vllm.tokenizers": types.ModuleType("vllm.tokenizers"),
                "vllm.tokenizers.registry": registry_mod,
            },
            tokenizer_registry,
        )

    @patch('motor.config.coordinator.CoordinatorConfig')
    def test_dsv4_tokenizer_used_for_sglang_engine(self, mock_config_class):
        """DeepSeek V4 chat template is engine-agnostic; SGLang must use it too."""
        mock_config = self._mock_tokenizer_config("sglang")
        mock_config_class.return_value = mock_config
        mock_tokenizer = Mock()
        modules, tokenizer_registry = self._install_dsv4_module(mock_tokenizer)
        with patch.dict("sys.modules", modules):
            with patch.object(TokenizerManager, "_deepseek_tokenizer_mode", return_value="deepseek_v4"):
                manager = TokenizerManager(mock_config)

        self.assertIs(manager.tokenizer, mock_tokenizer)
        self.assertTrue(manager._is_dsv4)
        self.assertTrue(manager._vllm_dsv4_tokenizer)
        tokenizer_registry.load_tokenizer.assert_called_once_with(
            "deepseek_v4", "/path/to/model", trust_remote_code=True
        )

    @patch('motor.config.coordinator.CoordinatorConfig')
    def test_dsv4_tokenizer_used_for_vllm_engine(self, mock_config_class):
        mock_config = self._mock_tokenizer_config("vllm")
        mock_config_class.return_value = mock_config
        mock_tokenizer = Mock()
        modules, tokenizer_registry = self._install_dsv4_module(mock_tokenizer)
        with patch.dict("sys.modules", modules):
            with patch.object(TokenizerManager, "_deepseek_tokenizer_mode", return_value="deepseek_v4"):
                manager = TokenizerManager(mock_config)

        self.assertIs(manager.tokenizer, mock_tokenizer)
        self.assertTrue(manager._is_dsv4)
        self.assertTrue(manager._vllm_dsv4_tokenizer)
        tokenizer_registry.load_tokenizer.assert_called_once_with(
            "deepseek_v4", "/path/to/model", trust_remote_code=True
        )

    @patch('motor.config.coordinator.CoordinatorConfig')
    def test_dsv4_tokenizer_falls_back_without_vllm(self, mock_config_class):
        """Missing vllm TokenizerRegistry must not crash SGLang coordinators."""
        mock_config = self._mock_tokenizer_config("sglang")
        mock_config_class.return_value = mock_config
        mock_tokenizer = Mock()
        transformers_mod = Mock()
        transformers_mod.AutoTokenizer.from_pretrained.return_value = mock_tokenizer
        with patch.dict(
            "sys.modules",
            {
                "vllm": None,
                "vllm.tokenizers": None,
                "vllm.tokenizers.registry": None,
                "transformers": transformers_mod,
            },
        ):
            with patch.object(TokenizerManager, "_deepseek_tokenizer_mode", return_value="deepseek_v4"):
                manager = TokenizerManager(mock_config)

        self.assertIs(manager.tokenizer, mock_tokenizer)
        self.assertTrue(manager._is_dsv4)
        self.assertFalse(manager._vllm_dsv4_tokenizer)
        transformers_mod.AutoTokenizer.from_pretrained.assert_called_once()

    @patch('motor.config.coordinator.CoordinatorConfig')
    def test_dsv4_tokenizer_retries_after_load_failure(self, mock_config_class):
        """A transient load failure must retry, not permanently fall back to AutoTokenizer."""
        mock_config = self._mock_tokenizer_config("vllm")
        mock_config_class.return_value = mock_config

        mock_tokenizer = Mock()
        import types

        registry_mod = types.ModuleType("vllm.tokenizers.registry")
        tokenizer_registry = Mock()
        # First load is a transient failure; the next attempt succeeds.
        tokenizer_registry.load_tokenizer.side_effect = [OSError("transient"), mock_tokenizer]
        setattr(registry_mod, "TokenizerRegistry", tokenizer_registry)
        transformers_mod = Mock()
        transformers_mod.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

        with patch.dict(
            "sys.modules",
            {
                "vllm": types.ModuleType("vllm"),
                "vllm.tokenizers": types.ModuleType("vllm.tokenizers"),
                "vllm.tokenizers.registry": registry_mod,
                "transformers": transformers_mod,
            },
        ):
            with patch.object(TokenizerManager, "_deepseek_tokenizer_mode", return_value="deepseek_v4"):
                manager = TokenizerManager(mock_config)

                # __init__'s eager load hit the transient failure: no AutoTokenizer fallback.
                self.assertIsNone(manager.tokenizer)
                transformers_mod.AutoTokenizer.from_pretrained.assert_not_called()

                # Clear the cooldown and retry: the vLLM tokenizer now loads.
                manager._next_load_attempt_at = 0.0
                tokenizer = manager.get_tokenizer()
                self.assertIs(tokenizer, mock_tokenizer)
                self.assertTrue(manager._vllm_dsv4_tokenizer)


class TestTokenizerManagerInitialize(unittest.TestCase):
    """Test TokenizerManager class"""

    def setUp(self):
        """Test setting"""
        _reset_tokenizer_manager_singleton()

    def tearDown(self):
        _reset_tokenizer_manager_singleton()

    @patch('motor.coordinator.scheduler.policy.kv_cache_affinity.CoordinatorConfig')
    def test_init_with_empty_conductor_service(self, mock_config_class):
        """Test initialize - null conductor_service"""
        mock_config = Mock()
        mock_config.scheduler_config.kv_conductor_config.conductor_service = ""
        mock_config_class.return_value = mock_config

        # Create TokenizerManager
        tokenizer_manager = TokenizerManager(mock_config)

        # Verifying Initialization
        self.assertTrue(hasattr(tokenizer_manager, '_initialized'))
        self.assertIsNone(tokenizer_manager.tokenizer)

    def test_singleton_pattern(self):
        """Test singleton instance"""
        # First creation
        instance1 = TokenizerManager()

        # Second creation
        instance2 = TokenizerManager()

        # Verify that the instances are the same.
        self.assertIs(instance1, instance2)


class TestExchangeArguments:
    """Test exchange_arguments function"""

    def test_valid_tool_call_arguments_string(self):
        """Test: Valid tool call parameter string converted to JSON object"""
        message = {"tool_calls": [{"function": {"arguments": '{"city": "Beijing", "temperature": 25}'}}]}
        exchange_arguments(message)

        arguments = message["tool_calls"][0]["function"]["arguments"]
        assert isinstance(arguments, dict)
        assert arguments == {"city": "Beijing", "temperature": 25}

    def test_no_tool_calls_key(self):
        """Test: message not have tool_calls key"""
        message = {"role": "user", "content": "Hello"}
        original = deepcopy(message)
        exchange_arguments(message)
        assert message == original

    def test_tool_calls_missing_function(self):
        """Test: tool_calls not have function key"""
        message = {"tool_calls": [{"id": "call_123", "type": "function"}]}
        original = deepcopy(message)
        exchange_arguments(message)
        assert message == original

    def test_arguments_already_dict(self):
        """Test: arguments is dict"""
        message = {"tool_calls": [{"function": {"arguments": {"city": "Shanghai"}}}]}
        exchange_arguments(message)
        assert message["tool_calls"][0]["function"]["arguments"] == {"city": "Shanghai"}

    @pytest.mark.parametrize("arguments", ['{"resource":"{"kind":1}"}', "[1]", "42", "null", '"x"', [1], True])
    def test_invalid_arguments_become_empty_objects(self, arguments):
        calls = [{"function": {"arguments": arguments}}, {"function": {"arguments": '{"count": 2}'}}]
        exchange_arguments({"tool_calls": calls})
        assert calls[0]["function"]["arguments"] == {}
        assert calls[1]["function"]["arguments"] == {"count": 2}

    def test_multiple_tool_calls(self):
        """Test: multiple tool calls"""
        message = {
            "tool_calls": [
                {"function": {"arguments": '{"tool": "tool1", "value": 1}'}},
                {"function": {"arguments": '{"tool": "tool2", "value": 2}'}},
            ]
        }
        exchange_arguments(message)

        for i, tool in enumerate(message["tool_calls"]):
            assert isinstance(tool["function"]["arguments"], dict)
            assert tool["function"]["arguments"]["tool"] == f"tool{i + 1}"
            assert tool["function"]["arguments"]["value"] == i + 1

    def test_empty_tool_calls_are_dropped(self):
        message = {"role": "assistant", "content": "ok", "tool_calls": []}
        exchange_arguments(message)
        assert "tool_calls" not in message

    def test_missing_or_empty_arguments_become_empty_dict(self):
        message = {
            "tool_calls": [
                {"type": "function", "function": {"name": "a"}},
                {"type": "function", "function": {"name": "b", "arguments": ""}},
                {"type": "function", "function": {"name": "c", "arguments": None}},
            ]
        }
        exchange_arguments(message)
        for item in message["tool_calls"]:
            assert item["function"]["arguments"] == {}

    def test_tool_calls_string_is_ignored(self):
        message = {"tool_calls": "not-a-list"}
        original = deepcopy(message)
        exchange_arguments(message)
        assert message == original


class TestExchangeToolContent:
    """Test exchange_tool_content function"""

    def test_tool_role_with_string_content(self):
        """vLLM keeps tool-role string content as a plain string."""
        message = {"role": "tool", "content": "Tool execution result"}
        original = deepcopy(message)
        exchange_tool_content(message)
        assert message == original

    def test_tool_role_with_dict_content(self):
        """Test: role is tool, content is dict"""
        message = {"role": "tool", "content": {"type": "image", "data": "base64data"}}
        original = deepcopy(message)
        exchange_tool_content(message)
        assert message["content"] == original["content"]

    def test_no_role_key(self):
        """Test: message not haverolekey"""
        message = {"content": "Some content"}
        original = deepcopy(message)
        exchange_tool_content(message)
        assert message == original

    def test_role_not_tool(self):
        """Test: role is not tool"""
        message = {"role": "user", "content": "User message"}
        original = deepcopy(message)
        exchange_tool_content(message)
        assert message == original

    def test_no_content_key(self):
        """Test: message not havecontentkey"""
        message = {"role": "tool", "tool_call_id": "call_123"}
        original = deepcopy(message)
        exchange_tool_content(message)
        assert message == original

    def test_empty_string_content(self):
        """Empty string stays an empty string (vLLM does not wrap it)."""
        message = {"role": "tool", "content": ""}
        exchange_tool_content(message)
        assert message["content"] == ""

    def test_tool_role_list_of_text_parts_joins_to_string(self):
        message = {
            "role": "tool",
            "content": [{"type": "text", "text": "Weather data"}, {"type": "text", "text": "25C"}],
        }
        exchange_tool_content(message)
        assert message["content"] == "Weather data\n25C"

    def test_tool_role_list_with_non_text_is_kept(self):
        message = {
            "role": "tool",
            "content": [{"type": "tool_reference", "name": "get_weather"}],
        }
        original = deepcopy(message)
        exchange_tool_content(message)
        assert message == original


class TestExchangeTools:
    """Test exchange_tools function"""

    def test_sort_tool_fields_by_priority(self):
        """Test: Sort tool fields by priority"""
        tool = {
            "function": {"parameters": {"type": "object"}, "description": "Test tool description", "name": "test_tool"}
        }
        exchange_tools(tool)

        function_keys = list(tool["function"].keys())
        assert function_keys == ["name", "description", "parameters"]

    def test_partial_fields(self):
        """Test: Only some fields — missing ones are filled with None for affinity matching."""
        tool = {"function": {"parameters": {"type": "object"}, "name": "partial_tool"}}
        exchange_tools(tool)

        function_keys = list(tool["function"].keys())
        assert function_keys == ["name", "description", "parameters"]
        assert tool["function"]["description"] is None

    def test_no_function_key(self):
        """Test: tool not have function key"""
        tool = {"type": "custom", "id": "tool_123"}
        original = deepcopy(tool)
        exchange_tools(tool)
        assert tool == original

    def test_unknown_fields(self):
        """Test: Case with unknown fields"""
        tool = {"function": {"name": "test", "custom_field": "value", "description": "desc", "another_field": 123}}
        exchange_tools(tool)

        function_keys = list(tool["function"].keys())

        assert function_keys[0] == "name"
        assert function_keys[1] == "description"

    def test_all_priority_fields(self):
        """Test: Includes all priority fields"""
        tool = {
            "function": {
                "extra": "extra_value",
                "name": "test",
                "description": "desc",
                "parameters": {"type": "object"},
            }
        }
        exchange_tools(tool)

        function_keys = list(tool["function"].keys())
        assert function_keys[:3] == ["name", "description", "parameters"]


class TestPreprocessInput:
    """Test preprocess_input function"""

    def test_basic_message_processing(self):
        """Test: basic message processing"""
        messages = [
            {"role": "user", "content": "What's the weather?"},
            {"role": "assistant", "tool_calls": [{"function": {"arguments": '{"city": "Beijing"}'}}]},
            {"role": "tool", "content": "Weather data"},
        ]

        processed_messages, processed_tools = preprocess_input(messages)

        # test tool_calls arguments exchange
        assert isinstance(processed_messages[1]["tool_calls"][0]["function"]["arguments"], dict)
        # vLLM keeps tool-role string content as a plain string
        assert processed_messages[2]["content"] == "Weather data"
        assert processed_tools is None

    def test_with_tools(self):
        "Test: List of included tools"
        messages = [{"role": "user", "content": "Call a tool"}]
        tools = [{"function": {"parameters": {"type": "object"}, "description": "Test tool", "name": "test_tool"}}]

        processed_messages, processed_tools = preprocess_input(messages, tools)

        assert processed_tools is not None
        assert list(processed_tools[0]["function"].keys()) == ["name", "description", "parameters"]

    def test_deep_copy_messages(self):
        """Test: Original message will not be modified"""
        original_messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "tool_calls": [{"function": {"arguments": '{"key": "value"}'}}]},
        ]

        processed_messages, _ = preprocess_input(original_messages)

        assert isinstance(original_messages[1]["tool_calls"][0]["function"]["arguments"], str)
        assert isinstance(processed_messages[1]["tool_calls"][0]["function"]["arguments"], dict)

    def test_deep_copy_tools(self):
        """Test: The original tool list will not be modified"""
        original_tools = [{"function": {"parameters": {"type": "object"}, "description": "desc", "name": "tool"}}]

        _, processed_tools = preprocess_input([{"role": "user", "content": "hi"}], original_tools)

        original_keys = list(original_tools[0]["function"].keys())
        assert original_keys == ["parameters", "description", "name"]

        processed_keys = list(processed_tools[0]["function"].keys())
        assert processed_keys == ["name", "description", "parameters"]

    def test_empty_messages(self):
        """Test: Empty message list"""
        messages = []
        processed_messages, processed_tools = preprocess_input(messages)

        assert processed_messages == []
        assert processed_tools is None

    def test_none_tools(self):
        """Test: tools is None"""
        messages = [{"role": "user", "content": "test"}]
        processed_messages, processed_tools = preprocess_input(messages, None)

        assert processed_messages == messages
        assert processed_tools is None

    def test_empty_tools_list(self):
        """Test: Empty tools list"""
        messages = [{"role": "user", "content": "test"}]
        processed_messages, processed_tools = preprocess_input(messages, [])

        assert processed_messages == messages
        assert processed_tools is None

    def test_complex_scenario(self):
        """Test: Complex Scenario - Multiple messages and multiple tools"""
        messages = [
            {"role": "system", "content": "You are a helpful assistant"},
            {"role": "user", "content": "Get weather and time"},
            {
                "role": "assistant",
                "tool_calls": [
                    {"function": {"arguments": '{"city": "Beijing"}'}},
                    {"function": {"arguments": '{"timezone": "UTC"}'}},
                ],
            },
            {"role": "tool", "content": "Weather: 25°C"},
            {"role": "tool", "content": "Time: 14:00"},
        ]

        tools = [
            {"function": {"parameters": {}, "description": "Weather tool", "name": "get_weather"}},
            {"function": {"parameters": {}, "description": "Time tool", "name": "get_time"}},
        ]

        processed_messages, processed_tools = preprocess_input(messages, tools)

        # test message processe
        for tool_call in processed_messages[2]["tool_calls"]:
            assert isinstance(tool_call["function"]["arguments"], dict)

        for msg in processed_messages[3:]:
            if msg["role"] == "tool":
                assert isinstance(msg["content"], str)
                assert "type" not in msg["content"]

        # test tool processe
        for tool in processed_tools:
            assert list(tool["function"].keys())[0] == "name"


# -----------------------------------------------------------------------------
# Tools-aware tokenize: standard / non-standard / fallback paths
# -----------------------------------------------------------------------------


def _build_tokenizer_manager(
    *,
    openai_standard: str = "STANDARD",
    apply_chat_template_side_effect=None,
    encode_side_effect=None,
):
    """Construct a TokenizerManager whose internal tokenizer is a Mock.

    Avoids hitting transformers / disk; the returned ``mock_tokenizer`` is the
    same instance assigned to ``manager.tokenizer``.
    """
    _reset_tokenizer_manager_singleton()
    config = Mock()
    config.tracer_config.endpoint = ""
    config.scheduler_config.kv_conductor_config.conductor_service = "stub-conductor"
    config.scheduler_config.kv_conductor_config.model_path = ""

    with patch.dict("os.environ", {"OPENAI_STANDARD": openai_standard}, clear=False):
        manager = TokenizerManager(config)

    mock_tokenizer = Mock()
    if apply_chat_template_side_effect is not None:
        mock_tokenizer.apply_chat_template.side_effect = apply_chat_template_side_effect
    else:
        mock_tokenizer.apply_chat_template.return_value = []
    if encode_side_effect is not None:
        mock_tokenizer.encode.side_effect = encode_side_effect
    else:
        mock_tokenizer.encode.return_value = []
    manager.tokenizer = mock_tokenizer
    manager.openai_standard = openai_standard
    return manager, mock_tokenizer


class TestApplyChatTemplateStandard(unittest.TestCase):
    """STANDARD-path apply_chat_template must include ``tools`` in the rendered tokens."""

    def setUp(self) -> None:
        _reset_tokenizer_manager_singleton()

    def tearDown(self) -> None:
        _reset_tokenizer_manager_singleton()

    def test_standard_path_passes_tools(self) -> None:
        """tools must be forwarded to tokenizer.apply_chat_template on standard path."""
        manager, mock_tokenizer = _build_tokenizer_manager(openai_standard="STANDARD")
        mock_tokenizer.apply_chat_template.return_value = [11, 22, 33, 44]

        messages = [{"role": "user", "content": "hi"}]
        tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}]

        result = manager.apply_chat_template(messages, tools)

        self.assertEqual(result, [11, 22, 33, 44])
        mock_tokenizer.apply_chat_template.assert_called_once()
        _, kwargs = mock_tokenizer.apply_chat_template.call_args
        self.assertIn("tools", kwargs)
        self.assertEqual(kwargs["tools"], tools)
        self.assertTrue(kwargs.get("add_generation_prompt"))
        self.assertTrue(kwargs.get("tokenize"))

    def test_standard_path_no_tools(self) -> None:
        """When no tools provided, standard path still works and forwards tools=None."""
        manager, mock_tokenizer = _build_tokenizer_manager(openai_standard="STANDARD")
        mock_tokenizer.apply_chat_template.return_value = [1, 2]

        messages = [{"role": "user", "content": "hi"}]
        result = manager.apply_chat_template(messages)
        self.assertEqual(result, [1, 2])
        _, kwargs = mock_tokenizer.apply_chat_template.call_args
        self.assertIsNone(kwargs.get("tools"))

    def test_standard_path_coerces_tool_call_argument_strings(self) -> None:
        manager, mock_tokenizer = _build_tokenizer_manager(openai_standard="STANDARD")
        mock_tokenizer.apply_chat_template.return_value = [1, 2, 3]
        messages = [
            {
                "role": "assistant",
                "content": "ok",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "foo", "arguments": '{"a": 1}'},
                    }
                ],
            }
        ]
        tools = [{"type": "function", "function": {"name": "foo", "parameters": {}}}]
        result = manager.apply_chat_template(messages, tools)
        self.assertEqual(result, [1, 2, 3])
        _, kwargs = mock_tokenizer.apply_chat_template.call_args
        conversation = kwargs["conversation"]
        self.assertEqual(conversation[0]["tool_calls"][0]["function"]["arguments"], {"a": 1})
        self.assertEqual(messages[0]["tool_calls"][0]["function"]["arguments"], '{"a": 1}')

    def test_standard_path_forwards_chat_template_kwargs(self) -> None:
        manager, mock_tokenizer = _build_tokenizer_manager(openai_standard="STANDARD")
        mock_tokenizer.apply_chat_template.return_value = [1]
        req_data = {
            "chat_template_kwargs": {"enable_thinking": False, "foo": 1},
            "reasoning_effort": "none",
        }
        manager.apply_chat_template([{"role": "user", "content": "hi"}], None, req_data)
        _, kwargs = mock_tokenizer.apply_chat_template.call_args
        self.assertFalse(kwargs.get("enable_thinking"))
        self.assertEqual(kwargs.get("reasoning_effort"), "none")
        self.assertEqual(kwargs.get("foo"), 1)
        self.assertTrue(kwargs.get("tokenize"))
        self.assertTrue(kwargs.get("add_generation_prompt"))

    def test_standard_path_maps_thinking_type_to_enable_thinking(self) -> None:
        manager, mock_tokenizer = _build_tokenizer_manager(openai_standard="STANDARD")
        mock_tokenizer.apply_chat_template.return_value = [1]
        manager.apply_chat_template(
            [{"role": "user", "content": "hi"}],
            None,
            {"thinking": {"type": "enabled"}},
        )
        _, kwargs = mock_tokenizer.apply_chat_template.call_args
        self.assertTrue(kwargs.get("enable_thinking"))

    def test_standard_exception_fallback_still_passes_tools(self) -> None:
        """If primary STANDARD raises, fallback uses preprocess (tokenize=False) and keeps tools."""
        side_effects = [RuntimeError("first failure"), "rendered prompt"]
        manager, mock_tokenizer = _build_tokenizer_manager(
            openai_standard="STANDARD",
            apply_chat_template_side_effect=side_effects,
        )
        mock_tokenizer.encode.return_value = [9, 9, 9, 9]

        messages = [{"role": "user", "content": "hi"}]
        tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
        # The pipeline exchanges tools (missing fields filled with None) before the tokenizer call.
        exchanged_tools = [{"type": "function", "function": {"name": "f", "description": None, "parameters": {}}}]
        result = manager.apply_chat_template(messages, tools)
        self.assertEqual(result, [9, 9, 9, 9])

        self.assertEqual(mock_tokenizer.apply_chat_template.call_count, 2)
        first_kwargs = mock_tokenizer.apply_chat_template.call_args_list[0].kwargs
        second_kwargs = mock_tokenizer.apply_chat_template.call_args_list[1].kwargs
        # Primary STANDARD path passes tools through untouched; the preprocess fallback exchanges them.
        self.assertEqual(first_kwargs.get("tools"), tools)
        self.assertTrue(first_kwargs.get("tokenize"))
        self.assertEqual(second_kwargs.get("tools"), exchanged_tools)
        self.assertFalse(second_kwargs.get("tokenize", True))
        mock_tokenizer.encode.assert_called_once_with("rendered prompt")

    def test_total_failure_returns_empty_list(self) -> None:
        """Both primary and fallback failing -> empty list (let scheduler fall back to LB)."""
        side_effects = [RuntimeError("first"), RuntimeError("second")]
        manager, mock_tokenizer = _build_tokenizer_manager(
            openai_standard="STANDARD",
            apply_chat_template_side_effect=side_effects,
        )
        result = manager.apply_chat_template(
            [{"role": "user", "content": "hi"}],
            [{"type": "function", "function": {"name": "f"}}],
        )
        self.assertEqual(result, [])
        self.assertEqual(mock_tokenizer.apply_chat_template.call_count, 2)

    def test_non_standard_path_uses_preprocess(self) -> None:
        """Non-standard path keeps using the preprocess pipeline (tokenize=False then encode)."""
        manager, mock_tokenizer = _build_tokenizer_manager(openai_standard="DEEPSEEK")
        mock_tokenizer.apply_chat_template.return_value = "rendered prompt"
        mock_tokenizer.encode.return_value = [5, 6, 7]

        messages = [{"role": "user", "content": "hi"}]
        tools = [{"type": "function", "function": {"name": "f"}}]
        exchanged_tools = [{"type": "function", "function": {"name": "f", "description": None, "parameters": None}}]
        result = manager.apply_chat_template(messages, tools)

        self.assertEqual(result, [5, 6, 7])
        # Non-standard path calls apply_chat_template with tokenize=False, then encodes the string.
        _, kwargs = mock_tokenizer.apply_chat_template.call_args
        self.assertFalse(kwargs.get("tokenize", True))
        self.assertEqual(kwargs.get("tools"), exchanged_tools)
        mock_tokenizer.encode.assert_called_once_with("rendered prompt")

    def test_non_standard_exception_fallback_to_standard_path_keeps_tools(self) -> None:
        """If preprocess pipeline raises, we fall back to the tools-aware standard path."""
        # First call (non-standard, tokenize=False) raises; second call (standard, tokenize=True) returns ids.
        side_effects = [RuntimeError("preprocess broken"), [42, 43, 44]]
        manager, mock_tokenizer = _build_tokenizer_manager(
            openai_standard="DEEPSEEK",
            apply_chat_template_side_effect=side_effects,
        )

        messages = [{"role": "user", "content": "hi"}]
        tools = [{"type": "function", "function": {"name": "f"}}]
        exchanged_tools = [{"type": "function", "function": {"name": "f", "description": None, "parameters": None}}]
        result = manager.apply_chat_template(messages, tools)
        self.assertEqual(result, [42, 43, 44])
        self.assertEqual(mock_tokenizer.apply_chat_template.call_count, 2)
        # Both invocations must carry tools: first via preprocess (exchanged), fallback standard passes raw.
        call_args_list = mock_tokenizer.apply_chat_template.call_args_list
        self.assertEqual(call_args_list[0].kwargs.get("tools"), exchanged_tools)
        self.assertEqual(call_args_list[1].kwargs.get("tools"), tools)


class TestApplyChatTemplateRenamed(unittest.TestCase):
    """The misspelled method must be removed (no alias kept)."""

    def setUp(self) -> None:
        _reset_tokenizer_manager_singleton()

    def tearDown(self) -> None:
        _reset_tokenizer_manager_singleton()

    def test_correct_method_name_exists(self) -> None:
        manager, _ = _build_tokenizer_manager()
        self.assertTrue(hasattr(manager, "_apply_chat_template_with_preprocess"))

    def test_misspelled_method_name_removed(self) -> None:
        manager, _ = _build_tokenizer_manager()
        self.assertFalse(hasattr(manager, "_apply_chat_template_with_preproces"))


class TestKvCacheAffinityWithToolsEndToEnd(unittest.TestCase):
    """End-to-end: tokens sent to conductor must reflect tools when present."""

    def setUp(self) -> None:
        _reset_tokenizer_manager_singleton()

    def tearDown(self) -> None:
        _reset_tokenizer_manager_singleton()

    def _stub_tokenizer_client(self, ids_with_tools, ids_without_tools):
        """Patch TokenizerManager().apply_chat_template so it differentiates tools/no-tools."""

        def _apply(*args, **kwargs):
            tools = kwargs.get("tools")
            if tools is None and len(args) >= 2:
                tools = args[1]
            return ids_with_tools if tools else ids_without_tools

        patcher = patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
        mock_client_cls = patcher.start()
        self.addCleanup(patcher.stop)
        mock_client_cls.return_value.apply_chat_template.side_effect = _apply
        return mock_client_cls

    @patch.object(KvCacheAffinityPolicy, "_conductor_block_size", return_value=16)
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    def test_query_conductor_receives_tokens_including_tools(self, mock_query, _mock_block_size) -> None:
        ids_with_tools = list(range(20))
        ids_without_tools = list(range(5))
        self._stub_tokenizer_client(ids_with_tools, ids_without_tools)

        instance = Mock()
        instance.id = 1
        ep = _make_endpoint(0)
        instance.endpoints = {"pod-0": {0: ep}}
        instance.get_all_endpoints.return_value = (ep,)

        mock_query.return_value = {
            TENANT_ID: {
                "vllm-prefill-1": {
                    "longest_matched": 20,
                    "DP": {"0": 1},
                }
            }
        }

        req_info = Mock()
        req_info.req_data = {
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {"type": "function", "function": {"name": "search_order"}},
                {"type": "function", "function": {"name": "refund"}},
            ],
        }

        result = KvCacheAffinityPolicy.select_endpoint_from_list([instance], req_info)
        self.assertIsNotNone(result)
        mock_query.assert_called_once()
        sent_instances, sent_ids = mock_query.call_args[0]
        self.assertEqual(sent_instances, [instance])
        self.assertEqual(sent_ids, ids_with_tools)
        self.assertGreater(len(sent_ids), len(ids_without_tools))

    @patch.object(KvCacheAffinityPolicy, "_conductor_block_size", return_value=0)
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.ConductorApiClient.query_conductor")
    def test_tokenize_total_failure_falls_back_to_empty_ids(self, mock_query, _mock_block_size) -> None:
        """If both tokenize attempts fail, encoded_ids must be [] and conductor queried with []."""
        patcher = patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
        mock_client_cls = patcher.start()
        self.addCleanup(patcher.stop)
        mock_client_cls.return_value.apply_chat_template.side_effect = RuntimeError("boom")

        instance = Mock()
        instance.id = 1
        ep = _make_endpoint(0)
        instance.endpoints = {"pod-0": {0: ep}}
        instance.get_all_endpoints.return_value = (ep,)
        mock_query.return_value = {}

        req_info = Mock()
        req_info.req_data = {
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "f"}}],
        }
        result = KvCacheAffinityPolicy.select_endpoint_from_list([instance], req_info)
        self.assertIsNone(result)
        mock_query.assert_called_once()
        sent_instances, sent_ids = mock_query.call_args[0]
        self.assertEqual(sent_ids, [])


def _context_budget_config(scheduler_type: SchedulerType = SchedulerType.KV_CACHE_AFFINITY):
    config = CoordinatorConfig()
    config.scheduler_config.scheduler_type = scheduler_type
    config.context_budget_mode = CONTEXT_BUDGET_ON
    config.aigw_model = {"p_max_seqlen": 16, "d_max_seqlen": 20}
    return config


def _context_budget_request(req_data: dict, token_count: int = 5) -> RequestInfo:
    return RequestInfo(
        req_id="context-budget",
        req_data=req_data,
        req_len=token_count,
        token_ids=list(range(token_count)),
        api="/v1/chat/completions" if "messages" in req_data else "/v1/completions",
    )


def test_context_budget_clamps_only_active_chat_field():
    req_info = _context_budget_request(
        {
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 50,
            "max_completion_tokens": 20,
        }
    )

    adapt_context_budget(req_info, _context_budget_config())

    assert req_info.req_data["max_completion_tokens"] == 11
    assert req_info.req_data["max_tokens"] == 50


@pytest.mark.parametrize(
    "scheduler_type",
    [
        SchedulerType.LOAD_BALANCE,
        SchedulerType.ROUND_ROBIN,
        SchedulerType.KV_CACHE_AFFINITY,
    ],
)
def test_context_budget_clamps_completion_max_tokens(scheduler_type):
    req_info = _context_budget_request({"prompt": "hello", "max_tokens": 50})

    adapt_context_budget(req_info, _context_budget_config(scheduler_type))

    assert req_info.req_data["max_tokens"] == 11


def test_load_balance_context_budget_tokenizes_when_token_ids_are_missing():
    req_info = RequestInfo(
        req_id="context-budget",
        req_data={"prompt": "hello", "max_tokens": 50},
        req_len=5,
        api="/v1/completions",
    )

    with patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager") as mock_client_cls:
        mock_client_cls.return_value.encode.return_value = list(range(5))
        adapt_context_budget(req_info, _context_budget_config(SchedulerType.LOAD_BALANCE))

    assert req_info.token_ids == list(range(5))
    mock_client_cls.return_value.encode.assert_called_once_with("hello")


def test_context_budget_is_disabled_by_default():
    req_info = _context_budget_request({"prompt": "hello", "max_tokens": 50})
    config = _context_budget_config()
    config.context_budget_mode = "off"

    adapt_context_budget(req_info, config)

    assert req_info.req_data["max_tokens"] == 50


def test_context_budget_leaves_exhausted_prompt_to_engine_validation():
    req_info = _context_budget_request(
        {"prompt": "hello", "max_tokens": 8},
        token_count=16,
    )

    adapt_context_budget(req_info, _context_budget_config())

    assert req_info.req_data["max_tokens"] == 8


def test_select_with_load_logs_all_candidates_when_enabled(monkeypatch, caplog):
    """快路径 unified 亲和评分：开启开关后打印每个候选的 prefill_cost/fresh_load/combined。"""
    ep1 = _make_endpoint(11, active_tokens=3.0)
    ep2 = _make_endpoint(12, active_tokens=5.0)
    inst = Mock()
    inst.id = 1
    inst.role = PDRole.ROLE_P
    raw = [
        (3.0, 4, 1.0, inst, ep1, None, 4),
        (5.0, 2, 3.0, inst, ep2, None, 2),
    ]
    req_info = Mock()
    req_info.req_id = "req-kva"

    monkeypatch.setenv("KV_AFFINITY_LOG_ALL_CANDIDATES", "1")
    with (
        patch.object(KvCacheAffinityPolicy, "_collect_load_candidates", return_value=(raw, True, {})),
        caplog.at_level("INFO", logger="motor.coordinator.scheduler.policy.kv_cache_affinity"),
    ):
        KvCacheAffinityPolicy._select_with_load([inst], {}, 10, 1.0, 1.0, 1.0, req_info=req_info)

    messages = [rec.getMessage() for rec in caplog.records if "kv_affinity global candidate" in rec.getMessage()]
    assert len(messages) == 2
    assert any("req_id=req-kva" in m and "point=1-11" in m and "combined=4.00" in m for m in messages)
    assert any("point=1-12" in m and "prefill_cost=3.00" in m and "combined=8.00" in m for m in messages)


class TestEnsureTokenIdsSkipsDuplicateOffsets(unittest.TestCase):
    """Dispatch may already have translated hint offsets; the policy must not redo it."""

    def _req_info(self) -> RequestInfo:
        return RequestInfo(
            req_id="r-1",
            req_data={"messages": [{"role": "user", "content": "hi"}]},
            req_len=1,
            api="/v1/chat/completions",
        )

    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.attach_block_offsets")
    def test_skips_attach_when_dispatch_already_did_it(self, mock_attach, mock_tokenizer_manager):
        req_info = self._req_info()
        req_info._hint_block_offsets_attached = True
        mock_tokenizer_manager.return_value.apply_chat_template.return_value = [1, 2, 3]

        KvCacheAffinityPolicy._ensure_token_ids(req_info)

        mock_attach.assert_not_called()

    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager")
    @patch("motor.coordinator.scheduler.policy.kv_cache_affinity.attach_block_offsets")
    def test_attaches_when_dispatch_did_not_run(self, mock_attach, mock_tokenizer_manager):
        req_info = self._req_info()
        mock_tokenizer_manager.return_value.apply_chat_template.return_value = [1, 2, 3]

        KvCacheAffinityPolicy._ensure_token_ids(req_info)

        mock_attach.assert_called_once()
