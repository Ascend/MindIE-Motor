# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import io
import json
import os
import tempfile
import urllib.error
from argparse import Namespace
from unittest.mock import patch

import pytest

from motor.coordinator import register


def _args(**kwargs) -> Namespace:
    values = {
        "action": "set",
        "prefill": ["10.0.0.1:8000"],
        "decode": ["10.0.0.2:8000"],
        "ids": [],
        "model_name": None,
        "engine_type": "vllm",
        "no_health_check": True,
        "kv_events_port": [],
        "bootstrap_port": [],
    }
    values.update(kwargs)
    return Namespace(**values)


def _models_body(*ids: str) -> str:
    return json.dumps({"data": [{"id": model_id} for model_id in ids]})


def test_parse_args_defaults_to_set():
    args = register.parse_args(["--prefill", "10.0.0.1:8000"])
    assert args.action == "set"
    assert args.prefill == ["10.0.0.1:8000"]


@pytest.mark.parametrize("port_field", ["kv_events_port", "kv_replay_port"])
def test_parse_args_accepts_one_kv_events_port_per_instance_group(port_field):
    args = register.parse_args(
        [
            "--prefill",
            "10.0.0.1:8000",
            "--prefill",
            "10.0.0.1:8001",
            f"--{port_field.replace('_', '-')}",
            "5557",
            f"--{port_field.replace('_', '-')}",
            "6557",
        ]
    )

    assert getattr(args, port_field) == [5557, 6557]


@pytest.mark.parametrize("port_field", ["kv_events_port", "kv_replay_port"])
def test_parse_args_rejects_kv_events_port_count_mismatch(port_field):
    with pytest.raises(SystemExit):
        register.parse_args(
            [
                "--prefill",
                "10.0.0.1:8000",
                "--prefill",
                "10.0.0.1:8001",
                f"--{port_field.replace('_', '-')}",
                "5557",
            ]
        )


@pytest.mark.parametrize("port_field", ["kv_events_port", "kv_replay_port"])
def test_parse_args_does_not_require_kv_events_port_for_decode_group(port_field):
    args = register.parse_args(
        [
            "--prefill",
            "10.0.0.1:8000",
            "--decode",
            "10.0.0.2:8000",
            f"--{port_field.replace('_', '-')}",
            "5557",
        ]
    )

    assert getattr(args, port_field) == [5557]


@pytest.mark.parametrize("port_field", ["kv_events_port", "kv_replay_port"])
def test_parse_args_accepts_kv_ports_for_both_prefill_and_decode_groups(port_field, capsys):
    flag = f"--{port_field.replace('_', '-')}"
    args = register.parse_args(
        ["--prefill", "10.0.0.1:8000", "--decode", "10.0.0.2:8000", flag, "5557", flag, "5567", "--no-health-check"]
    )
    assert getattr(args, port_field) == [5557, 5567]
    instances = register.build_instances(args, "test-model")
    assert [(i["role"], next(iter(i["endpoints"].values()))[0][port_field]) for i in instances] == [
        ("prefill", 5557),
        ("decode", 5567),
    ]
    with pytest.raises(SystemExit):
        register.parse_args(
            [
                "--prefill",
                "10.0.0.1:8000",
                "--prefill",
                "10.0.0.2:8000",
                "--decode",
                "10.0.0.3:8000",
                flag,
                "5557",
                "--no-health-check",
            ]
        )
    err = capsys.readouterr().err
    assert "got 1" in err and "expected 2 (--prefill only) or 3 (--prefill + --decode)" in err


def test_parse_args_accepts_one_bootstrap_port_per_instance_group():
    args = register.parse_args(
        [
            "--engine-type",
            "sglang",
            "--prefill",
            "10.0.0.1:8000",
            "--prefill",
            "10.0.0.1:8001",
            "--bootstrap-port",
            "9100",
            "--bootstrap-port",
            "9200",
        ]
    )

    assert args.engine_type == "sglang"
    assert args.bootstrap_port == [9100, 9200]


def test_parse_args_rejects_bootstrap_port_count_mismatch():
    with pytest.raises(SystemExit):
        register.parse_args(
            [
                "--engine-type",
                "sglang",
                "--prefill",
                "10.0.0.1:8000",
                "--prefill",
                "10.0.0.1:8001",
                "--bootstrap-port",
                "9100",
            ]
        )


def test_parse_args_rejects_bootstrap_port_without_sglang():
    with pytest.raises(SystemExit):
        register.parse_args(["--prefill", "10.0.0.1:8000", "--bootstrap-port", "9100"])


def test_parse_args_sglang_requires_bootstrap_port():
    with pytest.raises(SystemExit):
        register.parse_args(["--engine-type", "sglang", "--prefill", "10.0.0.1:8000"])


def test_parse_args_sglang_requires_bootstrap_port_for_add_prefill():
    with pytest.raises(SystemExit):
        register.parse_args(["add", "--engine-type", "sglang", "--prefill", "10.0.0.1:8000"])


def test_parse_args_sglang_decode_only_add_does_not_require_bootstrap_port():
    args = register.parse_args(["add", "--engine-type", "sglang", "--decode", "10.0.0.3:8000"])

    assert args.action == "add"
    assert args.engine_type == "sglang"
    assert args.prefill == []
    assert args.bootstrap_port == []


def test_parse_args_sglang_decode_only_set_does_not_require_bootstrap_port():
    args = register.parse_args(["--engine-type", "sglang", "--decode", "10.0.0.3:8000"])

    assert args.action == "set"
    assert args.prefill == []
    assert args.bootstrap_port == []


def test_parse_args_sglang_del_without_bootstrap_port_is_accepted():
    args = register.parse_args(["del", "--engine-type", "sglang", "--prefill", "10.0.0.1:8000"])

    assert args.action == "del"
    assert args.bootstrap_port == []


def test_parse_args_sglang_del_with_bootstrap_port_is_accepted():
    args = register.parse_args(
        ["del", "--engine-type", "sglang", "--prefill", "10.0.0.1:8000", "--bootstrap-port", "9100"]
    )

    assert args.action == "del"
    assert args.bootstrap_port == [9100]


def test_parse_args_rejects_bootstrap_port_out_of_range():
    with pytest.raises(SystemExit):
        register.parse_args(["--engine-type", "sglang", "--prefill", "10.0.0.1:8000", "--bootstrap-port", "70000"])


def test_parse_args_del_requires_target():
    with pytest.raises(SystemExit):
        register.parse_args(["del"])


def test_parse_args_list():
    args = register.parse_args(["list"])
    assert args.action == "list"


def test_parse_args_list_rejects_endpoints():
    with pytest.raises(SystemExit):
        register.parse_args(["list", "--prefill", "10.0.0.1:8000"])


def test_parse_args_id_only_for_del():
    with pytest.raises(SystemExit):
        register.parse_args(["--prefill", "10.0.0.1:8000", "--id", "1"])


def test_derive_instance_id_is_stable_and_role_scoped():
    group = "10.0.0.1:8000,10.0.0.1:8001"
    first = register.derive_instance_id("prefill", group)
    assert first == register.derive_instance_id("prefill", group)
    assert first == register.derive_instance_id("prefill", "10.0.0.1:8001,10.0.0.1:8000")
    assert first != register.derive_instance_id("prefill", "10.0.0.1:8000")
    assert first != register.derive_instance_id("decode", group)
    assert first != register.derive_instance_id("prefill", "10.0.0.9:8000")
    assert 0x40000000 <= first <= 0x7FFFFFFF


def test_build_instances_canonicalizes_reordered_endpoint_group():
    first = register.build_instances(
        _args(prefill=["10.0.0.2:8001,10.0.0.1:8000"], decode=[]),
        "Qwen3-8B",
    )[0]
    reordered = register.build_instances(
        _args(prefill=["10.0.0.1:8000,10.0.0.2:8001"], decode=[]),
        "Qwen3-8B",
    )[0]

    assert first == reordered
    assert first["job_name"] == "Qwen3-8B-prefill-10.0.0.1-8000"
    assert first["endpoints"]["10.0.0.1"][0]["id"] == 0
    assert first["endpoints"]["10.0.0.2"][1]["id"] == 1


def test_build_instances_rejects_crc32_collision_within_request():
    args = _args(
        prefill=["10.2.126.188:8516", "10.3.57.36:8236"],
        decode=[],
    )

    with pytest.raises(SystemExit, match="duplicate instance ID"):
        register.build_instances(args, "Qwen3-8B")


def test_resolve_model_name_from_first_engine():
    with patch.object(
        register,
        "http_json",
        return_value=(200, _models_body("Qwen3-8B")),
    ) as mocked:
        name = register.resolve_model_name(_args())
    assert name == "Qwen3-8B"
    mocked.assert_called_once()
    assert mocked.call_args.args[1] == "http://10.0.0.1:8000/v1/models"


def test_resolve_model_name_skips_unreachable_engine():
    def fake_http(_method, url, **_kwargs):
        if "10.0.0.1" in url:
            raise OSError("down")
        return 200, _models_body("from-decode")

    with patch.object(register, "http_json", side_effect=fake_http):
        assert register.resolve_model_name(_args()) == "from-decode"


def test_build_instances_del_by_endpoint_skips_probe():
    args = _args(action="del", decode=[], ids=[], no_health_check=False)
    instances = register.build_instances(args, None)
    assert len(instances) == 1
    assert instances[0]["id"] == register.derive_instance_id("prefill", "10.0.0.1:8000")
    assert instances[0]["role"] == "prefill"


def test_build_instances_keeps_all_dp_endpoints_when_probe_passes():
    args = _args(prefill=["10.0.0.1:8000,10.0.0.1:8001"], decode=[], no_health_check=False)
    with patch.object(register, "probe_endpoint", return_value=True):
        instances = register.build_instances(args, "Qwen3-8B")
    assert len(instances) == 1
    assert list(instances[0]["endpoints"]["10.0.0.1"]) == [0, 1]


@pytest.mark.parametrize("port_field", ["kv_events_port", "kv_replay_port"])
def test_build_instances_assigns_explicit_kv_events_ports_per_instance_and_dp(port_field):
    args = _args(
        prefill=["10.0.0.1:8000,10.0.0.1:8001", "10.0.0.1:9000"],
        decode=["10.0.0.2:8000"],
        **{port_field: [5557, 6557]},
    )

    instances = register.build_instances(args, "Qwen3-8B")

    first_endpoints = instances[0]["endpoints"]["10.0.0.1"]
    second_endpoints = instances[1]["endpoints"]["10.0.0.1"]
    assert first_endpoints[0][port_field] == 5557
    assert first_endpoints[1][port_field] == 5558
    assert second_endpoints[0][port_field] == 6557
    assert port_field not in instances[2]["endpoints"]["10.0.0.2"][0]

    setattr(args, port_field, [7557, 8557])
    assert [i["id"] for i in register.build_instances(args, "Qwen3-8B")] == [i["id"] for i in instances]


def test_build_instances_assigns_shared_bootstrap_port_per_sglang_prefill_group():
    args = _args(
        engine_type="sglang",
        prefill=["10.0.0.1:8000,10.0.0.1:8001", "10.0.0.1:9000"],
        decode=["10.0.0.2:8000"],
        bootstrap_port=[9100, 9200],
    )

    instances = register.build_instances(args, "Qwen3-8B")

    first_endpoints = instances[0]["endpoints"]["10.0.0.1"]
    second_endpoints = instances[1]["endpoints"]["10.0.0.1"]
    assert instances[0]["engine_type"] == "sglang"
    assert first_endpoints[0]["bootstrap_port"] == 9100
    assert first_endpoints[1]["bootstrap_port"] == 9100
    assert second_endpoints[0]["bootstrap_port"] == 9200
    assert "bootstrap_port" not in instances[2]["endpoints"]["10.0.0.2"][0]


def test_main_dry_run_sglang_with_bootstrap_port(capsys):
    register.main(
        [
            "--engine-type",
            "sglang",
            "--prefill",
            "10.0.0.1:8000",
            "--decode",
            "10.0.0.2:8000",
            "--bootstrap-port",
            "9100",
            "--dry-run",
            "--no-health-check",
            "--model-name",
            "Qwen3-8B",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["event"] == "set"
    prefill_instance = next(instance for instance in payload["instances"] if instance["role"] == "prefill")
    decode_instance = next(instance for instance in payload["instances"] if instance["role"] == "decode")
    assert prefill_instance["engine_type"] == "sglang"
    assert prefill_instance["endpoints"]["10.0.0.1"]["0"]["bootstrap_port"] == 9100
    assert "bootstrap_port" not in decode_instance["endpoints"]["10.0.0.2"]["0"]


def test_build_instances_refuses_partial_dp_group_when_probe_fails():
    args = _args(prefill=["10.0.0.1:8000,10.0.0.1:8001"], decode=[], no_health_check=False)

    def fake_probe(_ip, port, _model_name):
        return port != "8001"

    with patch.object(register, "probe_endpoint", side_effect=fake_probe):
        with pytest.raises(SystemExit, match="10.0.0.1:8001"):
            register.build_instances(args, "Qwen3-8B")


def test_build_instances_del_by_endpoint_carries_registered_bootstrap_port():
    args = _args(
        action="del",
        engine_type="sglang",
        prefill=["10.0.0.1:8000,10.0.0.1:8001"],
        decode=[],
        bootstrap_port=[9100],
    )

    instances = register.build_instances(args, None)

    endpoints = instances[0]["endpoints"]["10.0.0.1"]
    assert instances[0]["engine_type"] == "sglang"
    assert endpoints[0]["bootstrap_port"] == 9100
    assert endpoints[1]["bootstrap_port"] == 9100


def test_main_del_by_endpoint_for_sglang_submits_registered_identity(capsys):
    def fake_http(method, url, body=None, timeout=10, headers=None):
        if url.endswith("/liveness"):
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            return 200, json.dumps(
                {
                    "count": 1,
                    "instances": [
                        {
                            "id": 77,
                            "role": "prefill",
                            "job_name": "Qwen3-8B-prefill-10.0.0.1-8000",
                            "model_name": "Qwen3-8B",
                            "engine_type": "sglang",
                            "endpoints": [
                                {"id": 0, "ip": "10.0.0.1", "business_port": "8000", "bootstrap_port": 9100},
                                {"id": 1, "ip": "10.0.0.1", "business_port": "8001", "bootstrap_port": 9100},
                            ],
                        }
                    ],
                }
            )
        if url.endswith("/instances/refresh"):
            assert method == "POST"
            instance = body["instances"][0]
            assert instance["id"] == 77
            assert instance["engine_type"] == "sglang"
            assert instance["endpoints"]["10.0.0.1"][0]["bootstrap_port"] == 9100
            assert instance["endpoints"]["10.0.0.1"][1]["bootstrap_port"] == 9100
            return 200, '{"status":"success"}'
        if url.endswith("/readiness"):
            return 200, '{"ready":true}'
        raise AssertionError(f"unexpected {method} {url}")

    with patch.object(register, "http_json", side_effect=fake_http):
        register.main(
            [
                "del",
                "--engine-type",
                "sglang",
                "--prefill",
                "10.0.0.1:8000,10.0.0.1:8001",
                "--bootstrap-port",
                "9100",
            ]
        )

    assert "Qwen3-8B-prefill-10.0.0.1-8000(prefill/77)" in capsys.readouterr().out


def test_main_del_by_endpoint_for_sglang_autofills_registered_bootstrap_port(capsys):
    def fake_http(method, url, body=None, timeout=10, headers=None):
        if url.endswith("/liveness"):
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            return 200, json.dumps(
                {
                    "count": 1,
                    "instances": [
                        {
                            "id": 77,
                            "role": "prefill",
                            "job_name": "Qwen3-8B-prefill-10.0.0.1-8000",
                            "model_name": "Qwen3-8B",
                            "engine_type": "sglang",
                            "endpoints": [
                                {"id": 0, "ip": "10.0.0.1", "business_port": "8000", "bootstrap_port": 9100},
                                {"id": 1, "ip": "10.0.0.1", "business_port": "8001", "bootstrap_port": 9100},
                            ],
                        }
                    ],
                }
            )
        if url.endswith("/instances/refresh"):
            assert method == "POST"
            instance = body["instances"][0]
            assert instance["id"] == 77
            assert instance["engine_type"] == "sglang"
            assert instance["endpoints"]["10.0.0.1"][0]["bootstrap_port"] == 9100
            assert instance["endpoints"]["10.0.0.1"][1]["bootstrap_port"] == 9100
            return 200, '{"status":"success"}'
        if url.endswith("/readiness"):
            return 200, '{"ready":true}'
        raise AssertionError(f"unexpected {method} {url}")

    with patch.object(register, "http_json", side_effect=fake_http):
        register.main(
            [
                "del",
                "--engine-type",
                "sglang",
                "--prefill",
                "10.0.0.1:8000,10.0.0.1:8001",
            ]
        )

    assert "Qwen3-8B-prefill-10.0.0.1-8000(prefill/77)" in capsys.readouterr().out


def test_main_del_by_endpoint_autofills_engine_type_and_port(capsys):
    def fake_http(method, url, body=None, timeout=10, headers=None):
        if url.endswith("/liveness"):
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            return 200, json.dumps(
                {
                    "count": 1,
                    "instances": [
                        {
                            "id": 77,
                            "role": "prefill",
                            "job_name": "Qwen3-8B-prefill-10.0.0.1-8000",
                            "model_name": "Qwen3-8B",
                            "engine_type": "sglang",
                            "endpoints": [
                                {"id": 0, "ip": "10.0.0.1", "business_port": "8000", "bootstrap_port": 9100},
                            ],
                        }
                    ],
                }
            )
        if url.endswith("/instances/refresh"):
            assert method == "POST"
            instance = body["instances"][0]
            assert instance["id"] == 77
            assert instance["engine_type"] == "sglang"
            assert instance["endpoints"]["10.0.0.1"][0]["bootstrap_port"] == 9100
            return 200, '{"status":"success"}'
        if url.endswith("/readiness"):
            return 200, '{"ready":true}'
        raise AssertionError(f"unexpected {method} {url}")

    with patch.object(register, "http_json", side_effect=fake_http):
        register.main(["del", "--prefill", "10.0.0.1:8000"])

    assert "Qwen3-8B-prefill-10.0.0.1-8000(prefill/77)" in capsys.readouterr().out


def test_main_del_by_endpoint_ipv6_replays_registered_ip_and_port(capsys):
    """CLI must normalize bracketed IPv6 and replay the registered IP/port spelling."""

    def fake_http(method, url, body=None, timeout=10, headers=None):
        if url.endswith("/liveness"):
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            return 200, json.dumps(
                {
                    "count": 1,
                    "instances": [
                        {
                            "id": 77,
                            "role": "prefill",
                            "job_name": "Qwen3-8B-prefill-2001:0db8::10-8000",
                            "model_name": "Qwen3-8B",
                            "engine_type": "sglang",
                            "endpoints": [
                                {
                                    "id": 0,
                                    "ip": "2001:0db8::10",
                                    "business_port": "8000",
                                    "bootstrap_port": 9100,
                                },
                            ],
                        }
                    ],
                }
            )
        if url.endswith("/instances/refresh"):
            assert method == "POST"
            instance = body["instances"][0]
            assert instance["id"] == 77
            endpoint = instance["endpoints"]["2001:db8::10"][0]
            assert endpoint["ip"] == "2001:0db8::10"
            assert endpoint["bootstrap_port"] == 9100
            return 200, '{"status":"success"}'
        if url.endswith("/readiness"):
            return 200, '{"ready":true}'
        raise AssertionError(f"unexpected {method} {url}")

    with patch.object(register, "http_json", side_effect=fake_http):
        register.main(["del", "--prefill", "[2001:db8::10]:8000"])

    assert "prefill/77" in capsys.readouterr().out


def test_fill_del_endpoint_metadata_skips_unexposed_field_but_keeps_explicit_port():
    """An older Coordinator omits bootstrap_port; explicit values must pass through untouched."""
    instance = {"endpoints": {"10.0.0.1": {"0": {"ip": "10.0.0.1", "business_port": "8000", "bootstrap_port": 9100}}}}
    existing = {"endpoints": [{"id": 0, "ip": "10.0.0.1", "business_port": "8000", "headless": False}]}

    register._fill_del_endpoint_metadata(instance, existing)

    assert instance["endpoints"]["10.0.0.1"]["0"]["bootstrap_port"] == 9100


def test_fill_del_endpoint_metadata_autofills_exposed_registered_port():
    instance = {"endpoints": {"10.0.0.1": {"0": {"ip": "10.0.0.1", "business_port": "8000"}}}}
    existing = {"endpoints": [{"ip": "10.0.0.1", "business_port": "8000", "bootstrap_port": 9100}]}

    register._fill_del_endpoint_metadata(instance, existing)

    assert instance["endpoints"]["10.0.0.1"]["0"]["bootstrap_port"] == 9100


def test_fill_del_endpoint_metadata_leaves_explicit_null_registration_alone():
    instance = {"endpoints": {"10.0.0.1": {"0": {"ip": "10.0.0.1", "business_port": "8000"}}}}
    existing = {"endpoints": [{"ip": "10.0.0.1", "business_port": "8000", "bootstrap_port": None}]}

    register._fill_del_endpoint_metadata(instance, existing)

    assert "bootstrap_port" not in instance["endpoints"]["10.0.0.1"]["0"]


def test_main_del_by_endpoint_accepts_explicit_port_when_response_omits_field(capsys):
    """Legacy GET /instances has no bootstrap_port key; do not reject a valid explicit value."""

    def fake_http(method, url, body=None, timeout=10, headers=None):
        if url.endswith("/liveness"):
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            return 200, json.dumps(
                {
                    "count": 1,
                    "instances": [
                        {
                            "id": 77,
                            "role": "prefill",
                            "job_name": "Qwen3-8B-prefill-10.0.0.1-8000",
                            "model_name": "Qwen3-8B",
                            "engine_type": "sglang",
                            "endpoints": [{"id": 0, "ip": "10.0.0.1", "business_port": "8000"}],
                        }
                    ],
                }
            )
        if url.endswith("/instances/refresh"):
            assert method == "POST"
            endpoint = body["instances"][0]["endpoints"]["10.0.0.1"][0]
            assert endpoint["bootstrap_port"] == 9100
            return 200, '{"status":"success"}'
        if url.endswith("/readiness"):
            return 200, '{"ready":true}'
        raise AssertionError(f"unexpected {method} {url}")

    with patch.object(register, "http_json", side_effect=fake_http):
        register.main(["del", "--engine-type", "sglang", "--prefill", "10.0.0.1:8000", "--bootstrap-port", "9100"])

    assert "Qwen3-8B-prefill-10.0.0.1-8000(prefill/77)" in capsys.readouterr().out


def test_main_del_by_endpoint_rejects_conflicting_bootstrap_port():
    def fake_http(method, url, body=None, timeout=10, headers=None):
        if url.endswith("/liveness"):
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            return 200, json.dumps(
                {
                    "count": 1,
                    "instances": [
                        {
                            "id": 77,
                            "role": "prefill",
                            "job_name": "Qwen3-8B-prefill-10.0.0.1-8000",
                            "model_name": "Qwen3-8B",
                            "engine_type": "sglang",
                            "endpoints": [
                                {"id": 0, "ip": "10.0.0.1", "business_port": "8000", "bootstrap_port": 9100},
                            ],
                        }
                    ],
                }
            )
        raise AssertionError(f"unexpected {method} {url}")

    with (
        patch.object(register, "http_json", side_effect=fake_http),
        pytest.raises(SystemExit, match="bootstrap_port mismatch"),
    ):
        register.main(
            [
                "del",
                "--engine-type",
                "sglang",
                "--prefill",
                "10.0.0.1:8000",
                "--bootstrap-port",
                "9200",
            ]
        )


def test_build_instances_normalizes_engine_type_in_payload():
    args = _args(
        engine_type="SGLang",
        prefill=["10.0.0.1:8000"],
        decode=[],
    )

    instances = register.build_instances(args, "Qwen3-8B")

    assert instances[0]["engine_type"] == "sglang"


def test_parse_endpoint_accepts_bracketed_ipv6():
    assert register.parse_endpoint("[2001:db8::10]:8000") == ("2001:db8::10", "8000")


def test_main_rejects_unknown_engine_type_before_any_request():
    with patch.object(register, "http_json") as mocked:
        with pytest.raises(SystemExit):
            register.main(["--engine-type", "sglnag", "--prefill", "10.0.0.1:8000", "--decode", "10.0.0.2:8000"])
    mocked.assert_not_called()


def test_probe_endpoint_rejects_empty_model_list(capsys):
    with patch.object(register, "http_json", return_value=(200, _models_body())):
        assert register.probe_endpoint("10.0.0.1", "8000", "Qwen3-8B") is False
    assert "returned no models" in capsys.readouterr().err


def test_build_instances_explicit_model_rejects_empty_model_list():
    args = _args(prefill=["10.0.0.1:8000"], decode=[], no_health_check=False)
    with patch.object(register, "http_json", return_value=(200, _models_body())):
        with pytest.raises(SystemExit, match="probe failed"):
            register.build_instances(args, "Qwen3-8B")


def test_build_instances_no_health_check_skips_empty_model_list():
    args = _args(prefill=["10.0.0.1:8000"], decode=[], no_health_check=True)
    with patch.object(register, "http_json") as mocked:
        instances = register.build_instances(args, "Qwen3-8B")
    assert len(instances) == 1
    mocked.assert_not_called()


def test_main_dry_run_add_event(capsys):
    with patch.object(register, "http_json", return_value=(200, _models_body("Qwen3-8B"))):
        register.main(["add", "--prefill", "10.0.0.1:8000", "--dry-run", "--no-health-check"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["event"] == "add"
    assert payload["instances"][0]["id"] == register.derive_instance_id("prefill", "10.0.0.1:8000")


def test_main_dry_run_del_by_id(capsys):
    register.main(["del", "--id", "42", "--dry-run"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["event"] == "del"
    assert payload["instances"][0]["id"] == 42


def test_main_del_by_id_submits_registered_identity(capsys):
    registered = {
        "count": 1,
        "instances": [
            {
                "id": 42,
                "role": "decode",
                "job_name": "Qwen3-8B-decode-10.0.0.2-8000",
                "model_name": "Qwen3-8B",
                "engine_type": "vllm",
                "endpoints": [],
            }
        ],
    }

    def fake_http(method, url, body=None, timeout=10):
        if url.endswith("/liveness"):
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            return 200, json.dumps(registered)
        if url.endswith("/instances/refresh"):
            assert method == "POST"
            instance = body["instances"][0]
            assert instance["role"] == "decode"
            assert instance["job_name"] == "Qwen3-8B-decode-10.0.0.2-8000"
            assert instance["model_name"] == "Qwen3-8B"
            return 200, '{"status":"success"}'
        if url.endswith("/readiness"):
            return 200, '{"ready":true}'
        raise AssertionError(f"unexpected {method} {url}")

    with patch.object(register, "http_json", side_effect=fake_http):
        register.main(["del", "--id", "42"])

    assert "Qwen3-8B-decode-10.0.0.2-8000(decode/42)" in capsys.readouterr().out


def test_main_list(capsys):
    listed = {"count": 1, "instances": [{"id": 1, "role": "prefill"}]}

    def fake_http(method, url, body=None, timeout=10):
        if url.endswith("/liveness"):
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            assert method == "GET"
            assert body is None
            return 200, json.dumps(listed)
        raise AssertionError(f"unexpected {method} {url}")

    with patch.object(register, "http_json", side_effect=fake_http):
        register.main(["list"])
    assert json.loads(capsys.readouterr().out) == listed


def test_main_list_sends_management_api_key_from_file(capsys):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as key_file:
        key_file.write("register-management-key\n")
        api_key_file = key_file.name
    listed = {"count": 0, "instances": []}

    def fake_http(method, url, body=None, timeout=10, headers=None):
        if url.endswith("/liveness"):
            assert headers is None
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            assert method == "GET"
            assert body is None
            assert headers == {"X-Motor-Management-Key": "register-management-key"}
            return 200, json.dumps(listed)
        raise AssertionError(f"unexpected {method} {url}")

    try:
        with patch.object(register, "http_json", side_effect=fake_http):
            register.main(["list", "--mgmt-api-key-file", api_key_file])
        assert json.loads(capsys.readouterr().out) == listed
    finally:
        os.remove(api_key_file)


def test_main_refresh_http_error_exits_with_status():
    err = urllib.error.HTTPError(
        url="http://127.0.0.1:1026/instances/refresh",
        code=400,
        msg="Bad Request",
        hdrs=None,
        fp=io.BytesIO(b'{"detail":"invalid instance"}'),
    )

    def fake_http(method, url, body=None, timeout=10):
        if url.endswith("/liveness"):
            return 200, '{"status":"ok"}'
        if url.endswith("/instances"):
            return 200, '{"count":0,"instances":[]}'
        if url.endswith("/instances/refresh"):
            raise err
        raise AssertionError(f"unexpected {method} {url}")

    with patch.object(register, "http_json", side_effect=fake_http):
        with pytest.raises(SystemExit, match=r"HTTP 400.*invalid instance"):
            register.main(["--prefill", "10.0.0.1:8000", "--no-health-check", "--model-name", "Qwen3-8B"])


def test_prepare_endpoint_delete_uses_registered_instance_id():
    instances = register.build_instances(
        _args(action="del", prefill=["10.0.0.1:8000"], decode=[]),
        None,
    )
    registered = [
        {
            "id": 77,
            "role": "prefill",
            "job_name": "Qwen3-8B-prefill-10.0.0.1-8000",
            "model_name": "Qwen3-8B",
            "endpoints": [
                {"id": 0, "ip": "10.0.0.1", "business_port": "8000", "headless": False},
            ],
        }
    ]

    register._prepare_instances_for_refresh("del", instances, registered)

    assert instances[0]["id"] == 77
    assert instances[0]["job_name"] == "Qwen3-8B-prefill-10.0.0.1-8000"
    assert instances[0]["model_name"] == "Qwen3-8B"


def test_prepare_endpoint_delete_matches_reordered_group():
    instances = register.build_instances(
        _args(action="del", prefill=["10.0.0.1:8001,10.0.0.1:8000"], decode=[]),
        None,
    )
    registered = [
        {
            "id": 77,
            "role": "prefill",
            "job_name": "Qwen3-8B-prefill-10.0.0.1-8000",
            "model_name": "Qwen3-8B",
            "endpoints": [
                {"id": 0, "ip": "10.0.0.1", "business_port": "8000", "headless": False},
                {"id": 1, "ip": "10.0.0.1", "business_port": "8001", "headless": False},
            ],
        }
    ]

    register._prepare_instances_for_refresh("del", instances, registered)

    assert instances[0]["id"] == 77


def test_prepare_id_delete_uses_registered_identity():
    instances = register.build_instances(_args(action="del", prefill=[], decode=[], ids=[77]), None)
    registered = [
        {
            "id": 77,
            "role": "decode",
            "job_name": "Qwen3-8B-decode-10.0.0.2-8000",
            "model_name": "Qwen3-8B",
            "engine_type": "vllm",
            "endpoints": [],
        }
    ]

    register._prepare_instances_for_refresh("del", instances, registered)

    assert instances[0]["role"] == "decode"
    assert instances[0]["job_name"] == "Qwen3-8B-decode-10.0.0.2-8000"
    assert instances[0]["model_name"] == "Qwen3-8B"
    assert instances[0]["engine_type"] == "vllm"


def test_prepare_id_delete_rejects_unknown_id():
    instances = register.build_instances(_args(action="del", prefill=[], decode=[], ids=[77]), None)

    with pytest.raises(SystemExit, match="no registered instance with ID 77"):
        register._prepare_instances_for_refresh("del", instances, [])


@pytest.mark.parametrize(
    "argv",
    [
        "list --kv-replay-port 6667",
        "del --id 1 --kv-replay-port 6667",
        "--prefill 10.0.0.1:8000 --kv-replay-port 0",
        "--prefill 10.0.0.1:8000 --kv-replay-port 65536",
    ],
)
def test_reject_invalid_replay_port_arguments(argv):
    with pytest.raises(SystemExit):
        register.parse_args(argv.split())


def test_replay_port_dp_range_must_fit_before_registering():
    args = _args(prefill=["10.0.0.1:8000,10.0.0.1:8001"], kv_replay_port=[65535])
    with pytest.raises(SystemExit, match="KV-replay port range"):
        register.build_instances(args, "model")


@pytest.mark.parametrize("action", ["set", "add"])
@pytest.mark.parametrize("capability", [None, "concurrent_engine_sync", "prefill_handoff_decode"])
def test_registration_declares_selected_capability_for_each_instance(action, capability, capsys):
    argv = [
        action,
        "--prefill",
        "10.0.0.1:7100",
        "--decode",
        "10.0.0.2:7200",
        "--model-name",
        "qwen",
        "--no-health-check",
        "--dry-run",
    ]
    if capability:
        argv.extend(["--dispatch-capability", capability])
    register.main(argv)
    instances = json.loads(capsys.readouterr().out)["instances"]
    assert [instance["role"] for instance in instances] == ["prefill", "decode"]
    for instance in instances:
        if capability:
            assert instance["dispatch_capabilities"] == [capability]
        else:
            assert "dispatch_capabilities" not in instance


@pytest.mark.parametrize(
    "argv",
    [
        ["list"],
        ["del", "--id", "1"],
        ["add", "--decode", "10.0.0.2:7200", "--engine-type", "sglang"],
    ],
)
def test_dispatch_capability_requires_vllm_set_or_add(argv):
    with pytest.raises(SystemExit):
        register.parse_args([*argv, "--dispatch-capability", "concurrent_engine_sync"])
