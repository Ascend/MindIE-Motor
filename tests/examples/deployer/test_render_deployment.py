# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import json
import os
import runpy
import sys
from pathlib import Path

import pytest

import lib.constant as C
from lib.docker_utils import role_needs_docker_render
from lib.generator import k8s_utils
from lib.generator.coordinator import generate_yaml_coordinator
from lib.generator.infer_service import (
    _find_infer_service_set_doc,
    generate_yaml_infer_service_set,
    get_infer_role,
)
from lib.generator.render import (
    ASCEND_DRIVER_PATH,
    ASCEND_DRIVER_VOLUME_NAME,
    RENDER_CONTAINER_NAME,
    RUST_RENDER_LAUNCHER,
    build_docker_render_run_argv,
    build_render_exec_argv,
    configure_render_sidecar,
    is_render_enabled,
    render_runtime_env,
)
from lib.generator.single_container import generate_yaml_single_container
from lib.utils import load_yaml

DEPLOYER_ROOT = Path(__file__).resolve().parents[3] / "examples" / "deployer"
DEPLOYMENT_MODES = [
    ("multi", "coordinator_template.yaml", generate_yaml_coordinator),
    ("infer-service", "infer_service_template.yaml", generate_yaml_infer_service_set),
    (
        "single-container",
        "single_container_template.yaml",
        generate_yaml_single_container,
    ),
]


def _user_config(use_cpu_image=True):
    engine = {
        C.ENGINE_TYPE: C.ENGINE_TYPE_VLLM,
        C.ENGINE_CONFIG: {
            "model": "/mnt/weight/qwen",
            "served_model_name": "qwen",
            "max_model_len": 2048,
        },
    }
    return {
        C.MOTOR_DEPLOY_CONFIG: {
            C.CONFIG_JOB_ID: "render-test",
            C.IMAGE_NAME: "mindie-npu:test",
            C.HARDWARE_TYPE: C.HARDWARE_TYPE_800I_A3,
            C.WEIGHT_MOUNT_PATH: "/mnt/weight",
            C.P_INSTANCES_NUM: 1,
            C.D_INSTANCES_NUM: 1,
            C.SINGER_P_INSTANCES_NUM: 1,
            C.SINGER_D_INSTANCES_NUM: 1,
            C.P_POD_NPU_NUM: 1,
            C.D_POD_NPU_NUM: 1,
        },
        C.MOTOR_COORDINATOR_CONFIG: {
            C.RENDER_CONFIG: {
                "enable": True,
                "backend": "python",
                "endpoint": {"host": "127.0.0.1", "port": 8110},
                **({C.IMAGE_NAME: "vllm-render-cpu:test"} if use_cpu_image else {}),
            }
        },
        C.MOTOR_ENGINE_PREFILL_CONFIG: engine,
        C.MOTOR_ENGINE_DECODE_CONFIG: {
            C.ENGINE_TYPE: engine[C.ENGINE_TYPE],
            C.ENGINE_CONFIG: dict(engine[C.ENGINE_CONFIG]),
        },
    }


def _pod_spec(stale_sidecar=False):
    containers = [{C.NAME: "coordinator"}]
    volumes = []
    if stale_sidecar:
        containers.append({C.NAME: RENDER_CONTAINER_NAME, C.IMAGE: "stale"})
        volumes.append({C.NAME: ASCEND_DRIVER_VOLUME_NAME, C.HOST_PATH: {C.PATH: "/stale"}})
    return {C.CONTAINERS: containers, C.VOLUMES: volumes}


def _render_container(pod_spec):
    matches = [item for item in pod_spec[C.CONTAINERS] if item.get(C.NAME) == RENDER_CONTAINER_NAME]
    assert len(matches) == 1
    return matches[0]


def _render_arg(container, name):
    index = container["args"].index(name)
    return container["args"][index + 1]


@pytest.mark.parametrize("dedicated_image,backend", [(True, None), (False, "rust")])
def test_rust_render_launch_is_consistent_across_deployment_modes(dedicated_image, backend):
    config = _user_config(dedicated_image)
    render = config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]
    render.pop("backend")
    if backend is not None:
        render["backend"] = backend
    for section in (C.MOTOR_ENGINE_PREFILL_CONFIG, C.MOTOR_ENGINE_DECODE_CONFIG):
        config[section][C.ENGINE_CONFIG].update(
            {"trust_remote_code": True, "enable_auto_tool_choice": True, "dtype": "bfloat16"}
        )
    render["launch_args"] = {
        "model": "/mnt/render/qwen",
        "served-model-name": "qwen",
        "max_model_len": 4096,
        "default_chat_template_kwargs": {"enable_thinking": False},
    }
    pod = _pod_spec(stale_sidecar=True)
    configure_render_sidecar(pod, config)
    container = _render_container(pod)
    assert container["command"] == ["python3", "-c"]
    assert container["args"][:3] == [RUST_RENDER_LAUNCHER, "render", "/mnt/render/qwen"]
    assert _render_arg(container, "--max-model-len") == "4096"
    assert _render_arg(container, "--dtype") == "bfloat16"
    assert json.loads(_render_arg(container, "--default-chat-template-kwargs")) == {"enable_thinking": False}
    assert not {
        "--renderer-num-workers",
        "--trust-remote-code",
        "--enable-auto-tool-choice",
        "--disable-access-log-for-endpoints",
        "--hf-overrides",
    }.intersection(container["args"])
    env = {item[C.NAME]: item[C.VALUE] for item in container[C.ENV]}
    assert {"VLLM_MLA_DISABLE", "VLLM_PLUGINS"}.isdisjoint(env)
    assert ASCEND_DRIVER_VOLUME_NAME not in {item[C.NAME] for item in pod[C.VOLUMES]}
    exec_argv = build_render_exec_argv(config)
    assert exec_argv == [*container["command"], *container["args"]]
    docker = build_docker_render_run_argv("render-test", config)
    assert docker[-len(exec_argv) :] == exec_argv
    assert not any(ASCEND_DRIVER_PATH in arg for arg in docker)


@pytest.mark.parametrize(
    "backend,launch_args,error",
    [
        ("other", {}, "backend"),
        ("rust", {"renderer-num-workers": 4}, "renderer_num_workers"),
        ("rust", {"hf_overrides": {"quantization_config": None}}, "hf_overrides"),
        ("rust", {"enable_auto_tool_choice": True}, "enable_auto_tool_choice"),
        ("rust", {"allowed_media_domains": ["example.com"]}, "allowed_media_domains"),
        ("python", {"tool_strict_level": "auto"}, "tool_strict_level"),
        ("rust", {"typo": 1}, "typo"),
    ],
)
def test_render_rejects_arguments_for_wrong_backend(backend, launch_args, error):
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG].update({"backend": backend, "launch_args": launch_args})
    with pytest.raises(ValueError, match=error):
        build_render_exec_argv(config)


def test_rust_render_rejects_derender_execution_mode():
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG].update(backend="rust", enable_token_only_decode=True)
    with pytest.raises(ValueError, match="Derender"):
        build_render_exec_argv(config)


@pytest.mark.parametrize("backend", [None, "python"])
def test_coordinator_only_uses_selected_backend_and_matches_contract(tmp_path, monkeypatch, backend):
    from lib.generator.render import RENDER_BACKEND_LAUNCH_ARGS

    launcher = _coordinator_only_launcher(tmp_path)
    assert launcher["BACKEND_ARGS"] == RENDER_BACKEND_LAUNCH_ARGS
    config = {
        "render_config": {
            "enable": True,
            "endpoint": {"host": "::1", "port": 8110},
            "launch_args": {"model": str(tmp_path), "served-model-name": ["model", "alias"], "max_model_len": 4096},
        }
    }
    if backend is not None:
        config["render_config"]["backend"] = backend
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["render-launcher", str(path)])
    calls = []
    monkeypatch.setattr("os.execvp", lambda *args: calls.append(args))
    monkeypatch.delenv("MOTOR_RENDER_BIND_HOST", raising=False)
    monkeypatch.delenv("MOTOR_RENDER_BIND_PORT", raising=False)
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setenv("VLLM_CACHE_ROOT", str(tmp_path / "cache"))
    monkeypatch.setattr("importlib.util.find_spec", lambda _: None)
    launcher["main"]()
    assert len(calls) == 1
    executable, argv = calls[0]
    assert "--model" not in argv and argv.count("--served-model-name") == 1
    if backend == "python":
        assert executable == "python3"
        assert argv[3:6] == ["launch", "render", str(tmp_path)]
        assert argv[argv.index("--renderer-num-workers") + 1] == "4"
        assert json.loads(argv[argv.index("--hf-overrides") + 1]) == {"quantization_config": None}
        return
    assert executable == "vllm-rs"
    assert argv[:3] == [executable, "render", str(tmp_path)]
    assert argv[3:6] == ["--served-model-name", "model", "alias"]
    for name, value in {"--host": "::1", "--port": "8110", "--max-model-len": "4096"}.items():
        assert argv[argv.index(name) + 1] == value
    config["render_config"]["launch_args"]["hf_overrides"] = {"quantization_config": None}
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(SystemExit, match="2"):
        launcher["main"]()
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("render_config", "scheduler_config", "engines", "expected"),
    [
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"prefill": "vllm", "decode": "vllm"}, True),
        ({"enable": False}, {"prefill_scheduler_type": "kv_cache_affinity"}, {"union": "vllm"}, False),
        (None, {"prefill_scheduler_type": "load_balance"}, {"union": "vllm"}, False),
        (None, {"scheduler_type": "KV_CACHE_AFFINITY"}, {"union": "vllm"}, True),
        (None, {"prefill_scheduler_type": "Kv_Cache_Affinity"}, {"prefill": "vllm", "decode": "vllm"}, True),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"prefill": "sglang"}, False),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"union": "mindie-llm"}, False),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"union": "mindie-server"}, False),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"prefill": "vllm", "decode": "sglang"}, False),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {}, False),
        ({"enable": True}, {"prefill_scheduler_type": "load_balance"}, {"union": "vllm"}, True),
    ],
)
def test_render_enable_defaults_to_prefill_kv_affinity(render_config, scheduler_config, engines, expected):
    config = _user_config()
    coordinator_config = {"scheduler_config": scheduler_config}
    if render_config is not None:
        coordinator_config[C.RENDER_CONFIG] = render_config
    config[C.MOTOR_COORDINATOR_CONFIG] = coordinator_config
    engine_config = config.pop(C.MOTOR_ENGINE_PREFILL_CONFIG)[C.ENGINE_CONFIG]
    config.pop(C.MOTOR_ENGINE_DECODE_CONFIG)
    if "union" in engines:
        config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 1
    for role, engine in engines.items():
        config[f"motor_engine_{role}_config"] = {C.ENGINE_TYPE: engine, C.ENGINE_CONFIG: dict(engine_config)}

    assert is_render_enabled(config) is expected
    pod_spec = _pod_spec()
    configure_render_sidecar(pod_spec, config)
    assert any(item.get(C.NAME) == RENDER_CONTAINER_NAME for item in pod_spec[C.CONTAINERS]) is expected


def test_cpu_render_uses_dedicated_image_without_ascend_runtime():
    pod_spec = _pod_spec(stale_sidecar=True)
    pod_spec[C.CONTAINERS][0][C.VOLUME_MOUNTS] = [{"name": "mnt", "mountPath": "/mnt"}]
    pod_spec[C.VOLUMES].append({"name": "mnt", "hostPath": {"path": "/mnt"}})
    configure_render_sidecar(pod_spec, _user_config())

    container = _render_container(pod_spec)
    assert container[C.IMAGE] == "vllm-render-cpu:test"
    assert container[C.PORTS][0]["containerPort"] == 8110
    assert _render_arg(container, "--renderer-num-workers") == "4"
    assert json.loads(_render_arg(container, "--hf-overrides")) == {"quantization_config": None}
    assert {"name": "mnt", "mountPath": "/mnt", "readOnly": True} in container[C.VOLUME_MOUNTS]
    assert {"name": "mnt", "hostPath": {"path": "/mnt"}} in pod_spec[C.VOLUMES]
    assert C.ASCEND_910_NPU_NUM not in container[C.RESOURCES][C.REQUESTS]
    assert container["command"] == ["vllm"]
    env = {item[C.NAME]: item[C.VALUE] for item in container[C.ENV]}
    assert env["VLLM_MLA_DISABLE"] == "1"
    assert "VLLM_PLUGINS" not in env
    assert ASCEND_DRIVER_VOLUME_NAME not in {item[C.NAME] for item in pod_spec[C.VOLUMES]}


@pytest.mark.parametrize(
    ("hf_overrides", "expected"),
    [
        ({"model_type": "custom"}, {"quantization_config": None, "model_type": "custom"}),
        ({"quantization_config": {"quant_method": "fp8"}}, {"quantization_config": {"quant_method": "fp8"}}),
        ('{"model_type":"custom"}', {"model_type": "custom"}),
        (None, None),
    ],
)
def test_render_launch_args_are_serialized(hf_overrides, expected):
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["launch_args"] = {
        "renderer_num_workers": 7,
        "enable_auto_tool_choice": True,
        "tool_call_parser": "hermes",
        "default_chat_template_kwargs": {"enable_thinking": False},
        "allowed_media_domains": ["images.example.com", "media.example.com"],
        "reasoning_parser": None,
        "hf_overrides": hf_overrides,
    }
    pod_spec = _pod_spec()

    configure_render_sidecar(pod_spec, config)

    args = _render_container(pod_spec)["args"]
    assert _render_arg(_render_container(pod_spec), "--renderer-num-workers") == "7"
    assert "--enable-auto-tool-choice" in args
    assert _render_arg(_render_container(pod_spec), "--tool-call-parser") == "hermes"
    assert _render_arg(_render_container(pod_spec), "--default-chat-template-kwargs") == ('{"enable_thinking":false}')
    domains_index = args.index("--allowed-media-domains")
    assert args[domains_index + 1 : domains_index + 3] == ["images.example.com", "media.example.com"]
    assert "--reasoning-parser" not in args
    assert "--unused-flag" not in args
    if expected is None:
        assert "--hf-overrides" not in args
    else:
        assert json.loads(_render_arg(_render_container(pod_spec), "--hf-overrides")) == expected
    assert config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["launch_args"]["hf_overrides"] == hf_overrides


def test_render_inherits_engine_launch_args_with_user_overrides():
    config = _user_config()
    prefill = config[C.MOTOR_ENGINE_PREFILL_CONFIG][C.ENGINE_CONFIG]
    decode = config[C.MOTOR_ENGINE_DECODE_CONFIG][C.ENGINE_CONFIG]
    prefill.update(
        {
            "tokenizer-mode": "deepseek_v4",
            "tool-call-parser": "engine-parser",
            "enable-auto-tool-choice": True,
            "trust-remote-code": True,
            "tensor_parallel_size": 8,
        }
    )
    decode.update(
        {
            "tokenizer_mode": "deepseek_v4",
            "tool_call_parser": "engine-parser",
            "enable_auto_tool_choice": True,
            "trust_remote_code": True,
            "max_model_len": 4096,
        }
    )
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["launch_args"] = {
        "tool_call_parser": "user-parser",
        "enable_auto_tool_choice": False,
    }

    pod_spec = _pod_spec()
    configure_render_sidecar(pod_spec, config)

    container = _render_container(pod_spec)
    args = container["args"]
    assert _render_arg(container, "--tokenizer-mode") == "deepseek_v4"
    assert _render_arg(container, "--tool-call-parser") == "user-parser"
    assert _render_arg(container, "--max-model-len") == "2048"
    assert "--trust-remote-code" in args
    assert "--enable-auto-tool-choice" not in args
    assert "--tensor-parallel-size" not in args


def test_render_follows_decode_frontend_args_and_rejects_prompt_conflict():
    config = _user_config()
    config[C.MOTOR_ENGINE_PREFILL_CONFIG][C.ENGINE_CONFIG]["reasoning-parser"] = "prefill-parser"
    config[C.MOTOR_ENGINE_DECODE_CONFIG][C.ENGINE_CONFIG]["reasoning_parser"] = "decode-parser"
    config[C.MOTOR_ENGINE_PREFILL_CONFIG][C.ENGINE_CONFIG]["tokenizer-mode"] = "prefill-mode"
    config[C.MOTOR_ENGINE_DECODE_CONFIG][C.ENGINE_CONFIG]["tokenizer_mode"] = "decode-mode"

    with pytest.raises(ValueError, match="tokenizer_mode conflicts"):
        configure_render_sidecar(_pod_spec(), config)

    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["launch_args"] = {"tokenizer_mode": "user-mode"}
    pod_spec = _pod_spec()
    configure_render_sidecar(pod_spec, config)
    container = _render_container(pod_spec)
    assert _render_arg(container, "--reasoning-parser") == "decode-parser"
    assert _render_arg(container, "--tokenizer-mode") == "user-mode"


def test_render_inherits_union_engine_launch_args():
    config = _user_config()
    config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 1
    union = config.pop(C.MOTOR_ENGINE_PREFILL_CONFIG)
    config.pop(C.MOTOR_ENGINE_DECODE_CONFIG)
    union[C.ENGINE_CONFIG]["reasoning-parser"] = "glm45"
    config[C.MOTOR_ENGINE_UNION_CONFIG] = union

    pod_spec = _pod_spec()
    configure_render_sidecar(pod_spec, config)

    assert _render_arg(_render_container(pod_spec), "--reasoning-parser") == "glm45"


@pytest.mark.parametrize("num_workers", [0, True, "4"])
def test_render_rejects_invalid_renderer_worker_count(num_workers):
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["launch_args"] = {"renderer_num_workers": num_workers}

    with pytest.raises(ValueError, match="renderer_num_workers"):
        configure_render_sidecar(_pod_spec(), config)


@pytest.mark.parametrize(
    ("launch_args", "error"),
    [
        ([], "must be an object"),
        ({"port": 8200}, "managed by Motor"),
        ({"Port": 8200}, "managed by Motor"),
        ({"served-model-name": "other"}, "must match"),
        ({"custom": object()}, "must be null, bool, string, number, object, or array"),
        ({"custom": [object()]}, "contains an unsupported value"),
    ],
)
def test_render_rejects_invalid_launch_args(launch_args, error):
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["launch_args"] = launch_args

    with pytest.raises(ValueError, match=error):
        configure_render_sidecar(_pod_spec(), config)


def test_docker_render_run_argv_uses_launch_args():
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["launch_args"] = {
        "renderer_num_workers": 3,
        "enable_auto_tool_choice": True,
        "allowed_media_domains": ["images.example.com", "media.example.com"],
    }

    argv = build_docker_render_run_argv("motor-cc-vllm-render", config)

    assert argv is not None
    assert argv[:3] == ["docker", "run", "-d"]
    assert "--renderer-num-workers" in argv
    assert argv[argv.index("--renderer-num-workers") + 1] == "3"
    assert "--enable-auto-tool-choice" in argv
    assert "VLLM_MLA_DISABLE=1" in argv
    assert "/mnt:/mnt:ro" in argv
    domains_index = argv.index("--allowed-media-domains")
    assert argv[domains_index + 1 : domains_index + 3] == ["images.example.com", "media.example.com"]
    assert "--host" in argv
    assert argv[argv.index("--port") + 1] == "8110"


def test_docker_render_skips_weight_bind_already_mounted():
    config = _user_config()
    config[C.MOTOR_DEPLOY_CONFIG][C.WEIGHT_MOUNT_PATH] = "/root/.cache"
    argv = build_docker_render_run_argv("motor-cc-vllm-render", config)
    assert argv is not None
    binds = [argv[index + 1] for index, arg in enumerate(argv) if arg == "-v"]
    assert binds.count("/root/.cache:/root/.cache") == 1
    assert "/root/.cache:/root/.cache:ro" not in binds


def test_docker_render_exec_argv_matches_run_command():
    config = _user_config()
    argv = build_docker_render_run_argv("motor-cc-vllm-render", config)
    exec_argv = build_render_exec_argv(config)
    assert argv is not None
    assert argv[-len(exec_argv) :] == exec_argv
    assert role_needs_docker_render("render") is False
    assert role_needs_docker_render("prefill") is False
    assert role_needs_docker_render("coordinator") is True
    assert role_needs_docker_render(None) is False
    split_config = {C.MOTOR_DEPLOY_CONFIG: {C.P_INSTANCES_NUM: 1, C.D_INSTANCES_NUM: 1}}
    assert role_needs_docker_render("coordinator_controller", split_config) is False
    assert role_needs_docker_render("coordinator", split_config) is True
    assert render_runtime_env(True, "python")["VLLM_MLA_DISABLE"] == "1"
    disabled = _user_config()
    disabled[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["enable"] = False
    with pytest.raises(ValueError, match="enable is false"):
        build_render_exec_argv(disabled)


def test_disabled_render_removes_stale_sidecar_and_driver_mount():
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["enable"] = False
    pod_spec = _pod_spec(stale_sidecar=True)

    configure_render_sidecar(pod_spec, config)

    assert [item[C.NAME] for item in pod_spec[C.CONTAINERS]] == ["coordinator"]
    assert pod_spec[C.VOLUMES] == []


def test_ascend_render_inherits_service_image_and_mounts_driver_without_requesting_npu():
    pod_spec = _pod_spec()
    configure_render_sidecar(pod_spec, _user_config(use_cpu_image=False))

    container = _render_container(pod_spec)
    assert container[C.IMAGE] == "mindie-npu:test"
    assert C.ASCEND_910_NPU_NUM not in container[C.RESOURCES][C.REQUESTS]
    assert container["command"] == ["/bin/bash", "-c"]
    assert "sitecustomize.py" in container["args"][0]
    assert "PYTHONPATH" in container["args"][0]
    assert "CpuPlatform" in container["args"][3]
    assert "vllm.triton_utils" in container["args"][3]
    assert container["args"][4:6] == ["launch", "render"]
    assert json.loads(_render_arg(container, "--hf-overrides")) == {"quantization_config": None}
    env = {item[C.NAME]: item[C.VALUE] for item in container[C.ENV]}
    assert env["VLLM_MLA_DISABLE"] == "1"
    assert env["VLLM_PLUGINS"] == ""
    assert env["TORCH_DEVICE_BACKEND_AUTOLOAD"] == "0"
    assert env["VLLM_CACHE_ROOT"] == "/tmp/vllm-render-cache"
    assert env["TRITON_CACHE_DIR"] == "/tmp/vllm-render-cache/triton"
    assert ASCEND_DRIVER_VOLUME_NAME in {item[C.NAME] for item in pod_spec[C.VOLUMES]}
    assert ASCEND_DRIVER_VOLUME_NAME in {item[C.NAME] for item in container[C.VOLUME_MOUNTS]}


@pytest.mark.parametrize("image_name", [123, "   "])
def test_render_rejects_invalid_image_name(image_name):
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG][C.IMAGE_NAME] = image_name
    with pytest.raises(ValueError, match="image_name"):
        configure_render_sidecar(_pod_spec(), config)


def test_render_rejects_mismatched_prefill_and_decode_service_names():
    config = _user_config()
    config[C.MOTOR_ENGINE_DECODE_CONFIG][C.ENGINE_CONFIG]["served_model_name"] = "other"
    with pytest.raises(ValueError, match="must match"):
        configure_render_sidecar(_pod_spec(), config)


@pytest.mark.parametrize(("mode", "template", "generator"), DEPLOYMENT_MODES)
def test_deployment_mode_adds_render_to_coordinator_pod(tmp_path, monkeypatch, mode, template, generator):
    for setting in (
        "g_kv_store_enabled",
        "g_kv_conductor_enabled",
        "g_mf_store_enabled",
    ):
        monkeypatch.setattr(k8s_utils, setting, False)
    output = tmp_path / f"{mode}.yaml"
    generator(str(DEPLOYER_ROOT / "yaml_template" / template), str(output), _user_config())

    documents = load_yaml(str(output), False)
    if mode == "infer-service":
        document = _find_infer_service_set_doc(documents)
        pod_spec = get_infer_role(document, C.COORDINATOR)[C.SPEC][C.TEMPLATE][C.SPEC]
    else:
        pod_spec = documents[0][C.SPEC][C.TEMPLATE][C.SPEC]
    assert _render_container(pod_spec)[C.IMAGE] == "vllm-render-cpu:test"


@pytest.mark.parametrize("name", [None, "", []])
def test_render_uses_model_when_served_model_name_is_empty(name):
    from lib.generator.render import resolve_render_model

    config = _user_config()
    for key in (C.MOTOR_ENGINE_PREFILL_CONFIG, C.MOTOR_ENGINE_DECODE_CONFIG):
        config[key][C.ENGINE_CONFIG]["served_model_name"] = name
        config[key]["model_config"] = {"model_name": "legacy"}
    assert resolve_render_model(config) == ("/mnt/weight/qwen", ["/mnt/weight/qwen"])


@pytest.mark.parametrize(("host", "bind"), [("localhost", "0.0.0.0"), ("127.0.0.1", "0.0.0.0"), ("::1", "::")])
def test_sidecar_binds_for_endpoint_address_family(host, bind):
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["endpoint"]["host"] = host
    pod = _pod_spec()
    configure_render_sidecar(pod, config)
    assert _render_arg(_render_container(pod), "--host") == bind


def test_remote_docker_endpoint_does_not_relax_sidecar_policy():
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["endpoint"]["host"] = "10.1.2.3"
    argv = build_docker_render_run_argv("render", config)
    assert argv[argv.index("--host") + 1] == "0.0.0.0"
    with pytest.raises(ValueError, match="localhost"):
        configure_render_sidecar(_pod_spec(), config)


def test_render_reuses_coordinator_mounts_without_adding_input_hostpaths():
    config = _user_config()
    config[C.MOTOR_ENGINE_PREFILL_CONFIG][C.ENGINE_CONFIG]["tokenizer"] = "/shared/tokenizer"
    config[C.MOTOR_ENGINE_DECODE_CONFIG][C.ENGINE_CONFIG]["model"] = "/other-host/qwen"
    render = config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]
    render["launch_args"] = {"model": "/shared/qwen", "chat_template": "/image/chat.jinja"}
    pod = _pod_spec()
    mount = {"name": "shared-models", "mountPath": "/shared", "subPath": "models"}
    pod[C.CONTAINERS][0][C.VOLUME_MOUNTS] = [mount]
    pod[C.VOLUMES] = [{"name": "shared-models", "persistentVolumeClaim": {"claimName": "models"}}]
    configure_render_sidecar(pod, config)
    container = _render_container(pod)
    assert {**mount, "readOnly": True} in container[C.VOLUME_MOUNTS]
    assert mount.get("readOnly") is None
    assert {volume["hostPath"]["path"] for volume in pod[C.VOLUMES] if "hostPath" in volume} == {"/mnt", "/mnt/weight"}
    assert container["args"][2] == "/shared/qwen"
    argv = build_docker_render_run_argv("render", config)
    assert all(not arg.startswith(("/shared:", "/shared/", "/image/")) for arg in argv if ":ro" in arg)
    render["launch_args"]["served_model_name"] = "wrong-model"
    with pytest.raises(ValueError, match="must match"):
        configure_render_sidecar(_pod_spec(), config)


@pytest.mark.parametrize(
    ("names", "missing"),
    [("qwen", None), (["qwen", "alias"], None), ("qwen", "model"), ("qwen", "served_model_name")],
)
def test_coordinator_only_requires_local_model_inputs(tmp_path, names, missing):
    resolve_model = _coordinator_only_launcher(tmp_path)["resolve_model"]
    launch_args = {"model": str(tmp_path), "served_model_name": names}
    if missing:
        del launch_args[missing]
        with pytest.raises(SystemExit) as error:
            resolve_model(launch_args)
        assert error.value.code == 2
    else:
        assert resolve_model(launch_args) == (str(tmp_path), [names] if isinstance(names, str) else names)


def _coordinator_only_launcher(tmp_path):
    script = (DEPLOYER_ROOT / "coordinator-only.sh").read_text(encoding="utf-8")
    source = script.split("cat >\"$launcher\" <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    launcher = tmp_path / "render-launcher.py"
    launcher.write_text(source, encoding="utf-8")
    return runpy.run_path(str(launcher))


@pytest.mark.parametrize(
    ("render", "auto", "field"),
    [
        ({"enable": True}, False, "launch_args.model"),
        ({"enabled": True}, False, "enable"),
        ({}, True, "launch_args.model"),
        ({"enable": False}, True, "enable"),
    ],
)
def test_coordinator_only_resolves_enable_before_requiring_local_model(
    tmp_path, monkeypatch, capsys, render, auto, field
):
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG] = render
    config[C.MOTOR_COORDINATOR_CONFIG]["scheduler_config"] = {
        "prefill_scheduler_type": "kv_cache_affinity" if auto else "load_balance",
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["render-launcher", str(path)])
    with pytest.raises(SystemExit) as error:
        _coordinator_only_launcher(tmp_path)["main"]()
    assert error.value.code == 2
    assert f"render_config.{field}" in capsys.readouterr().err


@pytest.mark.parametrize("name", [123, 0, [123]])
def test_render_invalid_service_name_identifies_render_config(name):
    config = _user_config()
    config[C.MOTOR_COORDINATOR_CONFIG][C.RENDER_CONFIG]["launch_args"] = {"served_model_name": name}
    with pytest.raises(ValueError, match=r"render_config\.launch_args\.served_model_name"):
        configure_render_sidecar(_pod_spec(), config)


def test_render_preserves_hyphenated_alias_list():
    from lib.generator.render import resolve_render_model

    config = _user_config()
    for key in (C.MOTOR_ENGINE_PREFILL_CONFIG, C.MOTOR_ENGINE_DECODE_CONFIG):
        config[key][C.ENGINE_CONFIG] = {"model": "/weights/model", "served-model-name": ["glm", "glm-pro"]}
    assert resolve_render_model(config) == ("/weights/model", ["glm", "glm-pro"])
