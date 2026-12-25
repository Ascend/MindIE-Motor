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
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
import yaml


DEPLOYER_ROOT = Path(__file__).resolve().parents[3] / "examples" / "deployer"
sys.path.insert(0, str(DEPLOYER_ROOT))

import lib.constant as C  # noqa: E402
import deploy as deploy_module  # noqa: E402
from lib.config_validator import (  # noqa: E402
    validate_deploy_mode_consistency,
    validate_only_instance_changed,
    validate_pd_hybrid_config,
)
from lib.generator import k8s_utils  # noqa: E402
from lib.generator.engine import apply_engine_ft_labels, generate_yaml_engine, validate_instance_nums  # noqa: E402
from lib.generator.infer_service import (  # noqa: E402
    generate_yaml_infer_service_set,
    update_infer_service_replicas_only,
    get_infer_role,
    _find_infer_service_set_doc,
)
from lib.utils import load_yaml  # noqa: E402
from lib.utils import set_env_to_shell  # noqa: E402


def make_pd_hybrid_user_config():
    return {
        C.MOTOR_DEPLOY_CONFIG: {
            C.CONFIG_JOB_ID: "pd-hybrid",
            C.IMAGE_NAME: "mindie:latest",
            C.HARDWARE_TYPE: C.HARDWARE_TYPE_800I_A3,
            C.HYBRID_INSTANCES_NUM: 1,
            C.SINGLE_HYBRID_INSTANCE_POD_NUM: 1,
            C.HYBRID_POD_NPU_NUM: 4,
        },
        "motor_coordinator_config": {},
        C.MOTOR_ENGINE_UNION_CONFIG: {
            C.ENGINE_TYPE: C.ENGINE_TYPE_VLLM,
            "model_config": {
                "model_name": "qwen3-8B",
                "model_path": "/mnt/weight/qwen3_8B",
                "npu_mem_utils": 0.9,
                "parallel_config": {"dp_size": 2, "tp_size": 2, "pp_size": 1},
            },
            C.ENGINE_CONFIG: {"max_model_len": 2048},
        },
    }


def make_pd_separation_user_config():
    return {
        C.MOTOR_DEPLOY_CONFIG: {
            C.CONFIG_JOB_ID: "pd-separate",
            C.IMAGE_NAME: "mindie:latest",
            C.HARDWARE_TYPE: C.HARDWARE_TYPE_800I_A3,
            C.P_INSTANCES_NUM: 1,
            C.D_INSTANCES_NUM: 1,
            C.SINGER_P_INSTANCES_NUM: 1,
            C.SINGER_D_INSTANCES_NUM: 1,
            C.P_POD_NPU_NUM: 4,
            C.D_POD_NPU_NUM: 4,
        },
        C.MOTOR_ENGINE_PREFILL_CONFIG: {},
        "motor_engine_decode_config": {},
    }


def make_deploy_paths(tmp_path):
    return {
        "controller_input_yaml": str(DEPLOYER_ROOT / "yaml_template" / "controller_template.yaml"),
        "controller_output_yaml": str(tmp_path / "mindie_motor_controller.yaml"),
        "coordinator_input_yaml": str(DEPLOYER_ROOT / "yaml_template" / "coordinator_template.yaml"),
        "coordinator_output_yaml": str(tmp_path / "mindie_motor_coordinator.yaml"),
        "engine_input_yaml": str(DEPLOYER_ROOT / "yaml_template" / "engine_template.yaml"),
        "engine_output_yaml": str(tmp_path / k8s_utils.g_engine_base_name),
        "kv_store_input_yaml": str(DEPLOYER_ROOT / "yaml_template" / "kv_cache_store_template.yaml"),
        "kv_store_output_yaml": str(tmp_path / "mindie_motor_kv_store.yaml"),
        "kv_conductor_input_yaml": str(DEPLOYER_ROOT / "yaml_template" / "kv_conductor_template.yaml"),
        "kv_conductor_output_yaml": str(tmp_path / "mindie_motor_kv_conductor.yaml"),
        "infer_service_input_yaml": str(DEPLOYER_ROOT / "yaml_template" / "infer_service_template.yaml"),
        "infer_service_output_yaml": str(tmp_path / "infer_service.yaml"),
        "single_container_input_yaml": str(DEPLOYER_ROOT / "yaml_template" / "single_container_template.yaml"),
        "single_container_output_yaml": str(tmp_path / "mindie_motor_single_container.yaml"),
        "mf_store_input_yaml": str(DEPLOYER_ROOT / "yaml_template" / "mf_store_template.yaml"),
        "mf_store_output_yaml": str(tmp_path / "mindie_motor_mf_store.yaml"),
    }


def enable_dp_scale_down(user_config, *engine_keys):
    user_config[C.MOTOR_CONTROLLER_CONFIG] = {
        C.FAULT_TOLERANCE_CONFIG: {
            C.ENABLE_FAULT_TOLERANCE: True,
            C.ENABLE_DP_SCALE_DOWN: True,
        }
    }
    for engine_key in engine_keys:
        user_config.setdefault(engine_key, {}).setdefault(C.ENGINE_CONFIG, {})[C.ENABLE_FAULT_TOLERANCE] = True


def assert_engine_ft_labels(labels, enabled):
    if enabled:
        assert labels[C.FAULT_SCHEDULING_LABEL] == C.FAULT_SCHEDULING_EXTERNAL_FORCE_POD_FAILED
        assert labels[C.POD_RESCHEDULING_LABEL] == C.POD_RESCHEDULING_ON
    else:
        assert labels[C.FAULT_SCHEDULING_LABEL] == "grace"
        assert C.POD_RESCHEDULING_LABEL not in labels


@pytest.mark.parametrize(
    "role,engine_key,ft_key",
    [
        (C.ROLE_ENCODE, C.MOTOR_ENGINE_ENCODE_CONFIG, C.ENABLE_FAULT_TOLERANCE),
        (C.ROLE_PREFILL, C.MOTOR_ENGINE_PREFILL_CONFIG, C.ENABLE_FAULT_TOLERANCE),
        (C.ROLE_DECODE, C.MOTOR_ENGINE_DECODE_CONFIG, C.ENABLE_FAULT_TOLERANCE),
        (C.ROLE_UNION, C.MOTOR_ENGINE_UNION_CONFIG, C.ENABLE_FAULT_TOLERANCE_KEBAB),
    ],
)
def test_apply_engine_ft_labels_supports_all_engine_roles(role, engine_key, ft_key):
    user_config = {
        C.MOTOR_CONTROLLER_CONFIG: {
            C.FAULT_TOLERANCE_CONFIG: {
                C.ENABLE_FAULT_TOLERANCE: True,
                C.ENABLE_DP_SCALE_DOWN: True,
            }
        },
        engine_key: {C.ENGINE_CONFIG: {ft_key: True}},
    }
    template = {C.METADATA: {C.LABELS: {C.FAULT_SCHEDULING_LABEL: "grace"}}}

    apply_engine_ft_labels(template, user_config, role)

    assert_engine_ft_labels(template[C.METADATA][C.LABELS], True)


@pytest.mark.parametrize(
    "controller_ft,engine_ft",
    [
        ({C.ENABLE_FAULT_TOLERANCE: True, C.ENABLE_DP_SCALE_DOWN: False}, True),
        ({C.ENABLE_FAULT_TOLERANCE: False, C.ENABLE_DP_SCALE_DOWN: True}, True),
        ({C.ENABLE_FAULT_TOLERANCE: True, C.ENABLE_DP_SCALE_DOWN: True}, False),
        (None, True),
    ],
)
def test_apply_engine_ft_labels_requires_both_controller_and_engine_gates(controller_ft, engine_ft):
    user_config = {
        C.MOTOR_ENGINE_UNION_CONFIG: {C.ENGINE_CONFIG: {C.ENABLE_FAULT_TOLERANCE: engine_ft}},
    }
    if controller_ft is not None:
        user_config[C.MOTOR_CONTROLLER_CONFIG] = {C.FAULT_TOLERANCE_CONFIG: controller_ft}
    template = {C.METADATA: {C.LABELS: {C.FAULT_SCHEDULING_LABEL: "grace"}}}

    apply_engine_ft_labels(template, user_config, C.ROLE_UNION)

    assert_engine_ft_labels(template[C.METADATA][C.LABELS], False)


def configure_memcache_migration(config, migration=True, scale_in=True):
    config[C.MOTOR_CONTROLLER_CONFIG] = {C.FAULT_TOLERANCE_CONFIG: {"enable_kv_migration": migration}}
    config[C.KV_CACHE_STORE_CONFIG] = {
        C.KV_STORE_BACKEND: C.MMC_STORE_BACKEND,
        C.MMC_LOCAL_SERVICE_CONFIG_KEY: "standalone",
        C.MMC_ENABLE_KV_DRAIN_ON_SCALE_IN: scale_in,
    }


@pytest.mark.parametrize("migration,scale_in", [(True, True), (False, True), (True, False), (False, False)])
def test_single_container_scale_in_drain_requires_a_separate_target_pod(tmp_path, monkeypatch, migration, scale_in):
    monkeypatch.setattr(k8s_utils, "g_kv_store_enabled", False)
    config = make_pd_separation_user_config()
    configure_memcache_migration(config, migration, scale_in)
    paths = make_deploy_paths(tmp_path)
    if migration and scale_in:
        with pytest.raises(ValueError, match="single_container"):
            deploy_module.deploy_services_single_container(paths, config, dry_run=True)
    else:
        deploy_module.deploy_services_single_container(paths, config, dry_run=True)
        assert Path(paths["single_container_output_yaml"]).is_file()


@pytest.mark.parametrize("mode", ["deployment", "infer"])
@pytest.mark.parametrize(
    "enabled,budget,override,expected",
    [(False, 30, 13, 13), (True, 30, None, 60), (True, 12.5, None, 43), (True, 30, 90, 90)],
)
def test_scale_in_pod_grace_covers_migration_budget(tmp_path, monkeypatch, mode, enabled, budget, override, expected):
    from lib.generator.kv_cache_store import normalize_kv_cache_store_config

    config = make_pd_hybrid_user_config()
    configure_memcache_migration(config, migration=enabled)
    config[C.MOTOR_CONTROLLER_CONFIG][C.FAULT_TOLERANCE_CONFIG]["kv_migration_timeout_sec"] = budget
    field = "terminationGracePeriodSeconds"
    if override is not None:
        config[C.MOTOR_ENGINE_UNION_CONFIG][C.TEMPLATE_SPEC_SNAKE] = {C.SPEC: {C.TEMPLATE: {C.SPEC: {field: override}}}}
    monkeypatch.setattr(k8s_utils, "g_kv_store_enabled", True)
    monkeypatch.setattr(k8s_utils, "g_mmc_enable_scale_in_drain", False)
    monkeypatch.setattr(k8s_utils, "g_generate_yaml_list", [])
    normalize_kv_cache_store_config(config)
    paths = make_deploy_paths(tmp_path)
    if mode == "deployment":
        generate_yaml_engine(paths["engine_input_yaml"], paths["engine_output_yaml"], config)
        workload = load_yaml(k8s_utils.g_generate_yaml_list[0], True)
    else:
        generate_yaml_infer_service_set(paths["infer_service_input_yaml"], paths["infer_service_output_yaml"], config)
        doc = _find_infer_service_set_doc(load_yaml(paths["infer_service_output_yaml"], False))
        workload = get_infer_role(doc, C.ROLE_UNION)
    assert workload[C.SPEC][C.TEMPLATE][C.SPEC][field] == expected


@pytest.mark.parametrize("mode", [C.DEPLOY_MODE_INFER_SERVICE_SET, C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML])
def test_zero_decode_requires_rbg(mode):
    deploy = {C.DEPLOY_MODE_CONFIG_KEY: mode, C.P_INSTANCES_NUM: 1, C.D_INSTANCES_NUM: 0}
    with pytest.raises(ValueError, match=C.D_INSTANCES_NUM):
        validate_instance_nums({C.MOTOR_DEPLOY_CONFIG: deploy})
    deploy[C.D_INSTANCES_NUM] = 1
    validate_instance_nums({C.MOTOR_DEPLOY_CONFIG: deploy})
    deploy.update({C.DEPLOY_MODE_CONFIG_KEY: C.DEPLOY_MODE_RBG, C.D_INSTANCES_NUM: 0})
    validate_instance_nums({C.MOTOR_DEPLOY_CONFIG: deploy})


def test_validate_pd_hybrid_config_accepts_union_schema():
    user_config = make_pd_hybrid_user_config()

    validate_pd_hybrid_config(user_config)
    validate_instance_nums(user_config)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda cfg: cfg[C.MOTOR_DEPLOY_CONFIG].__setitem__(C.P_INSTANCES_NUM, 1),
        lambda cfg: cfg.__setitem__(C.MOTOR_ENGINE_PREFILL_CONFIG, {}),
        lambda cfg: cfg.__setitem__("motor_engine_decode_config", {}),
        lambda cfg: cfg[C.MOTOR_DEPLOY_CONFIG].__setitem__("engine_topology", "pd_hybrid"),
    ],
)
def test_validate_pd_hybrid_config_rejects_mixed_schema(mutate):
    user_config = make_pd_hybrid_user_config()
    mutate(user_config)

    with pytest.raises(ValueError):
        validate_pd_hybrid_config(user_config)


def test_generate_yaml_engine_creates_hybrid_workload(tmp_path, monkeypatch):
    user_config = make_pd_hybrid_user_config()
    enable_dp_scale_down(user_config, C.MOTOR_ENGINE_UNION_CONFIG)
    input_yaml = DEPLOYER_ROOT / "yaml_template" / "engine_template.yaml"
    output_base = tmp_path / "mindie_server"
    k8s_utils.g_generate_yaml_list = []

    generate_yaml_engine(str(input_yaml), str(output_base), user_config)

    assert len(k8s_utils.g_generate_yaml_list) == 1
    output_file = k8s_utils.g_generate_yaml_list[0]
    assert output_file.endswith("_u0.yaml")
    with open(output_file, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    container = data[C.SPEC][C.TEMPLATE][C.SPEC][C.CONTAINERS][0]
    env = {item[C.NAME]: item[C.VALUE] for item in container[C.ENV] if C.VALUE in item}
    node_selector = data[C.SPEC][C.TEMPLATE][C.SPEC][C.NODE_SELECTOR]
    assert_engine_ft_labels(data[C.SPEC][C.TEMPLATE][C.METADATA][C.LABELS], True)
    assert env[C.ENV_ROLE] == C.ROLE_UNION
    mounts = {item[C.NAME]: item[C.MOUNT_PATH] for item in container[C.VOLUME_MOUNTS]}
    volumes = {item[C.NAME]: item for item in data[C.SPEC][C.TEMPLATE][C.SPEC][C.VOLUMES]}
    assert mounts[C.CACHE_PATH] == C.DEFAULT_CACHE_MOUNT_PATH
    assert volumes[C.CACHE_PATH][C.HOST_PATH]["path"] == C.DEFAULT_CACHE_MOUNT_PATH
    assert volumes[C.CACHE_PATH][C.HOST_PATH]["type"] == "DirectoryOrCreate"
    assert data[C.SPEC][C.REPLICAS] == 1
    assert container[C.RESOURCES][C.REQUESTS][C.ASCEND_910_NPU_NUM] == 4
    assert container[C.RESOURCES][C.LIMITS][C.ASCEND_910_NPU_NUM] == 4
    # A2/A3 share "accelerator", so accelerator-type stays (stub value from conftest)
    assert node_selector == {C.ACCELERATOR: C.ACCELERATOR_910, C.ACCELERATOR_TYPE: C.ACCELERATOR_TYPE_A3}


def test_hybrid_node_selector_applied_to_union_engine(tmp_path, monkeypatch):
    """hybrid_node_selector 应作用于 multi_deployment 模式生成的 union(u) 实例。"""
    user_config = make_pd_hybrid_user_config()
    user_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_NODE_SELECTOR] = {"kubernetes.io/hostname": "work-19"}
    input_yaml = DEPLOYER_ROOT / "yaml_template" / "engine_template.yaml"
    output_base = tmp_path / "mindie_server"
    k8s_utils.g_generate_yaml_list = []

    generate_yaml_engine(str(input_yaml), str(output_base), user_config)

    output_file = next(path for path in k8s_utils.g_generate_yaml_list if path.endswith("_u0.yaml"))
    with open(output_file, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    node_selector = data[C.SPEC][C.TEMPLATE][C.SPEC][C.NODE_SELECTOR]
    assert node_selector == {
        C.ACCELERATOR: C.ACCELERATOR_910,
        C.ACCELERATOR_TYPE: C.ACCELERATOR_TYPE_A3,
        "kubernetes.io/hostname": "work-19",
    }


def test_hybrid_node_selector_applied_to_infer_service_union_role(tmp_path, monkeypatch):
    """infer_service_set 模式同样要把 hybrid_node_selector 落到 union 角色上。"""
    user_config = make_pd_hybrid_user_config()
    user_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_NODE_SELECTOR] = {"kubernetes.io/hostname": "work-19"}
    user_config.setdefault("motor_coordinator_config", {})
    output = tmp_path / "infer_service.yaml"
    k8s_utils.g_generate_yaml_list = []

    generate_yaml_infer_service_set(
        str(DEPLOYER_ROOT / "yaml_template" / "infer_service_template.yaml"),
        str(output),
        user_config,
    )

    infer_doc = _find_infer_service_set_doc(load_yaml(str(output), False))
    union = get_infer_role(infer_doc, C.ROLE_UNION)
    assert union[C.SPEC][C.TEMPLATE][C.SPEC][C.NODE_SELECTOR] == {
        C.ACCELERATOR: C.ACCELERATOR_910,
        C.ACCELERATOR_TYPE: C.ACCELERATOR_TYPE_A3,
        "kubernetes.io/hostname": "work-19",
    }


def test_deploy_services_dry_run_uses_infer_service_set_for_hybrid(tmp_path, monkeypatch):
    user_config = make_pd_hybrid_user_config()
    monkeypatch.setattr(deploy_module, "get_deploy_paths", lambda: make_deploy_paths(tmp_path))
    k8s_utils.g_generate_yaml_list = []

    deploy_module.deploy_services(user_config, env_config_path=None, dry_run=True)

    assert any(path.endswith("infer_service.yaml") for path in k8s_utils.g_generate_yaml_list)
    assert not any(path.endswith("_u0.yaml") for path in k8s_utils.g_generate_yaml_list)


def test_deploy_services_dry_run_uses_multi_deployment_when_explicit(tmp_path, monkeypatch):
    user_config = make_pd_hybrid_user_config()
    user_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML
    monkeypatch.setattr(deploy_module, "get_deploy_paths", lambda: make_deploy_paths(tmp_path))
    k8s_utils.g_generate_yaml_list = []

    deploy_module.deploy_services(user_config, env_config_path=None, dry_run=True)

    assert any(path.endswith("_u0.yaml") for path in k8s_utils.g_generate_yaml_list)


@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.parametrize(
    "mode", [C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML, C.DEPLOY_MODE_INFER_SERVICE_SET, C.DEPLOY_MODE_SINGLE_CONTAINER]
)
def test_deploy_services_host_ipc_matches_selected_env_across_k8s_modes(tmp_path, monkeypatch, mode, hybrid):
    config = make_pd_hybrid_user_config() if hybrid else make_pd_separation_user_config()
    config[C.MOTOR_DEPLOY_CONFIG].update({C.DEPLOY_MODE_CONFIG_KEY: mode, C.DSHM_SIZE: "32Gi"})
    if mode == C.DEPLOY_MODE_SINGLE_CONTAINER and hybrid:
        config[C.MOTOR_DEPLOY_CONFIG].update({C.P_POD_NPU_NUM: 4, C.D_POD_NPU_NUM: 0})
    monkeypatch.setattr(deploy_module, "get_deploy_paths", lambda: make_deploy_paths(tmp_path))
    monkeypatch.setattr(deploy_module, "resolve_nodeports_for_yaml_files", lambda *_a, **_k: None)
    monkeypatch.setattr(k8s_utils, "g_host_ipc_enabled", False)
    env_path = tmp_path / "env.json"

    def pod_specs(value):
        if isinstance(value, dict):
            if C.CONTAINERS in value:
                yield value
            else:
                for child in value.values():
                    yield from pod_specs(child)
        elif isinstance(value, list):
            for child in value:
                yield from pod_specs(child)

    # Repeated generation must reset the option, rather than retain the last deployment's setting.
    for common_env in ({"MOTOR_ENABLE_IPC_HOST": 1}, {"MOTOR_ENABLE_IPC_HOST": 0}, {}):
        env_path.write_text(json.dumps({"motor_common_env": common_env}), encoding="utf-8")
        deploy_module.deploy_services(config, str(env_path), dry_run=True)
        enabled = common_env.get("MOTOR_ENABLE_IPC_HOST", 0) == 1
        engine_pods = []
        for output in tmp_path.glob("*.yaml"):
            for pod in pod_specs(load_yaml(str(output), False)):
                shm = next((v for v in pod.get(C.VOLUMES, []) if v[C.NAME] == C.DSHM_VOLUME), None)
                if shm is None and not pod.get("hostIPC", False):
                    # Control-plane Pods have neither host IPC nor the engine shared-memory volume.
                    continue
                # InferServiceSet retains disabled roles in its template; only active roles are rendered.
                if (
                    mode == C.DEPLOY_MODE_INFER_SERVICE_SET
                    and (shm or {}).get(C.EMPTY_DIR, {}).get(C.SIZE_LIMIT) == "256Gi"
                ):
                    continue
                engine_pods.append(pod)
                assert pod.get("hostIPC", False) is enabled
                mounts = pod[C.CONTAINERS][0][C.VOLUME_MOUNTS]
                if enabled:
                    assert shm is None
                    assert not any(m[C.MOUNT_PATH] == "/dev/shm" or m[C.NAME] == C.DSHM_VOLUME for m in mounts)
                else:
                    assert any(m[C.MOUNT_PATH] == "/dev/shm" for m in mounts)
                    assert shm[C.EMPTY_DIR][C.SIZE_LIMIT] == "32Gi"
                    assert C.HOST_PATH not in shm
        assert len(engine_pods) == (1 if hybrid or mode == C.DEPLOY_MODE_SINGLE_CONTAINER else 2)


def test_boot_script_routes_union_role_to_engine(tmp_path):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available")

    startup_root = DEPLOYER_ROOT / "startup"
    boot_path = tmp_path / "boot.sh"
    common_path = tmp_path / "common.sh"
    engine_path = tmp_path / "engine.sh"
    patch_path = tmp_path / "patch_apply_shuffle_safetensors.py"

    boot_path.write_text((startup_root / "boot.sh").read_text(encoding="utf-8"), encoding="utf-8")
    common_path.write_text("set_common_env() { :; }\n", encoding="utf-8")
    engine_path.write_text('echo "engine-entry:$ROLE"\n', encoding="utf-8")
    patch_path.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n", encoding="utf-8")

    run_env = os.environ.copy()
    run_env["ROLE"] = "union"
    result = subprocess.run(
        [bash, str(boot_path)],
        env=run_env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "engine-entry:union" in result.stdout


def test_set_env_to_shell_generates_union_env_function_for_hybrid(tmp_path, monkeypatch):
    common_path = tmp_path / "common.sh"
    controller_path = tmp_path / "controller.sh"
    coordinator_path = tmp_path / "coordinator.sh"
    engine_path = tmp_path / "engine.sh"
    kv_pool_path = tmp_path / "kv_pool.sh"
    kv_conductor_path = tmp_path / "kv_conductor.sh"
    mf_store_path = tmp_path / "mf_store.sh"
    single_container_path = tmp_path / "single_container.sh"

    for path in [
        common_path,
        controller_path,
        coordinator_path,
        engine_path,
        kv_pool_path,
        kv_conductor_path,
        mf_store_path,
        single_container_path,
    ]:
        path.write_text("", encoding="utf-8")

    env_config_path = tmp_path / "env.json"
    env_config = {
        "motor_common_env": {"BASE_KEY": "base"},
        "motor_engine_union_env": {"UNION_ONLY_KEY": "union"},
        "motor_engine_prefill_env": {"PREFILL_ONLY_KEY": "prefill"},
        "motor_engine_decode_env": {"DECODE_ONLY_KEY": "decode"},
        "motor_controller_env": {},
        "motor_coordinator_env": {},
        "motor_kv_cache_store_env": {},
        "motor_kv_conductor_env": {},
        "motor_mf_store_env": {},
    }
    env_config_path.write_text(json.dumps(env_config), encoding="utf-8")

    monkeypatch.setattr(C, "COMMON_SHELL_PATH", str(common_path))
    monkeypatch.setattr(C, "CONTROLLER_SHELL_PATH", str(controller_path))
    monkeypatch.setattr(C, "COORDINATOR_SHELL_PATH", str(coordinator_path))
    monkeypatch.setattr(C, "ENGINE_SHELL_PATH", str(engine_path))
    monkeypatch.setattr(C, "KV_CACHE_STORE_SHELL_PATH", str(kv_pool_path))
    monkeypatch.setattr(C, "KV_CONDUCTOR_SHELL_PATH", str(kv_conductor_path))
    monkeypatch.setattr(C, "MF_STORE_SHELL_PATH", str(mf_store_path))
    monkeypatch.setattr(C, "SINGLE_CONTAINER_SHELL_PATH", str(single_container_path))

    set_env_to_shell(
        make_pd_hybrid_user_config(),
        str(env_config_path),
        C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML,
    )

    engine_shell = engine_path.read_text(encoding="utf-8")
    assert "function set_union_env()" in engine_shell
    assert 'export UNION_ONLY_KEY="union"' in engine_shell


def test_validate_only_instance_changed_allows_hybrid_instance_count_change():
    baseline_config = make_pd_hybrid_user_config()
    current_config = make_pd_hybrid_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 2

    validate_only_instance_changed(current_config, baseline_config)


def test_validate_only_instance_changed_ignores_deploy_mode_when_current_omits_it():
    """ConfigMap baseline may inject deploy_mode while local user_config omits it."""
    baseline_config = make_pd_hybrid_user_config()
    baseline_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_INFER_SERVICE_SET
    current_config = make_pd_hybrid_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG].pop(C.DEPLOY_MODE_CONFIG_KEY, None)
    current_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 2

    validate_only_instance_changed(current_config, baseline_config)


def test_validate_only_instance_changed_allows_pd_separation_when_current_omits_deploy_mode():
    baseline_config = make_pd_separation_user_config()
    baseline_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_INFER_SERVICE_SET
    current_config = make_pd_separation_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG].pop(C.DEPLOY_MODE_CONFIG_KEY, None)
    current_config[C.MOTOR_DEPLOY_CONFIG][C.P_INSTANCES_NUM] = 2

    validate_only_instance_changed(current_config, baseline_config)


def test_validate_deploy_mode_consistency_allows_omitted_when_baseline_has_infer_service_set():
    baseline_deploy = make_pd_hybrid_user_config()[C.MOTOR_DEPLOY_CONFIG]
    baseline_deploy[C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_INFER_SERVICE_SET
    current_deploy = make_pd_hybrid_user_config()[C.MOTOR_DEPLOY_CONFIG]
    current_deploy.pop(C.DEPLOY_MODE_CONFIG_KEY, None)

    validate_deploy_mode_consistency(current_deploy, baseline_deploy)


def test_validate_deploy_mode_consistency_rejects_explicit_mode_change():
    baseline_deploy = make_pd_hybrid_user_config()[C.MOTOR_DEPLOY_CONFIG]
    baseline_deploy[C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_INFER_SERVICE_SET
    current_deploy = make_pd_hybrid_user_config()[C.MOTOR_DEPLOY_CONFIG]
    current_deploy[C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML

    with pytest.raises(ValueError, match=C.DEPLOY_MODE_CONFIG_KEY):
        validate_deploy_mode_consistency(current_deploy, baseline_deploy)


def test_validate_only_instance_changed_rejects_hybrid_non_instance_change():
    baseline_config = make_pd_hybrid_user_config()
    current_config = make_pd_hybrid_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_POD_NPU_NUM] = 8

    validate_only_instance_changed(current_config, baseline_config)


def test_validate_only_instance_changed_allows_pd_separation_instance_count_change():
    baseline_config = make_pd_separation_user_config()
    current_config = make_pd_separation_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG][C.P_INSTANCES_NUM] = 2

    validate_only_instance_changed(current_config, baseline_config)


def test_validate_only_instance_changed_rejects_pd_separation_non_instance_change():
    baseline_config = make_pd_separation_user_config()
    current_config = make_pd_separation_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG][C.P_POD_NPU_NUM] = 8

    validate_only_instance_changed(current_config, baseline_config)


def test_handle_update_config_rejects_hybrid_instance_count_change(monkeypatch):
    baseline_config = make_pd_hybrid_user_config()
    current_config = make_pd_hybrid_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 2
    monkeypatch.setattr(deploy_module, "get_baseline_config_from_configmap", lambda _: baseline_config)

    with pytest.raises(ValueError, match=C.HYBRID_INSTANCES_NUM):
        deploy_module.handle_update_config(current_config)


def test_infer_serviceset_cli_scale_in_updates_config_before_applying_replicas(tmp_path, monkeypatch):
    monkeypatch.setattr(k8s_utils, "g_kv_store_enabled", False)
    baseline = make_pd_hybrid_user_config()
    user_config = make_pd_hybrid_user_config()
    for config, count in ((baseline, 2), (user_config, 1)):
        config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_INFER_SERVICE_SET
        config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = count
        configure_memcache_migration(config)
    paths = make_deploy_paths(tmp_path)
    Path(paths["infer_service_output_yaml"]).write_text("kind: InferServiceSet\n", encoding="utf-8")
    monkeypatch.setattr(deploy_module, "get_baseline_config_from_configmap", lambda _: baseline)
    monkeypatch.setattr(deploy_module, "get_deploy_paths", lambda: paths)
    monkeypatch.setattr(deploy_module, "set_env_to_shell", lambda *_: None)
    monkeypatch.setattr(
        deploy_module,
        "update_infer_service_replicas_only",
        lambda output, *_: k8s_utils.g_generate_yaml_list.append(output),
    )
    monkeypatch.setattr(k8s_utils, "resolve_nodeports_for_yaml_files", lambda *_: None)
    calls = []

    def update_config(job_id, user_config, effective_deploy_mode):
        calls.append((job_id, user_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM], effective_deploy_mode))

    monkeypatch.setattr(k8s_utils, "create_motor_config_configmap", update_config)
    monkeypatch.setattr(k8s_utils, "safe_exec_cmd", calls.append)
    monkeypatch.setattr(k8s_utils, "run_cmd_get_output", lambda *_: pytest.fail("Unexpected kubectl command"))
    deploy_module.handle_update_instance_num(user_config)
    assert calls == [
        ("pd-hybrid", 1, C.DEPLOY_MODE_INFER_SERVICE_SET),
        ["kubectl", "apply", "-f", paths["infer_service_output_yaml"], "-n", "pd-hybrid"],
    ]


def test_handle_update_instance_num_scales_hybrid_instances(tmp_path, monkeypatch):
    monkeypatch.setattr(k8s_utils, "get_existing_engine_instance_indices", lambda *_: {0})
    baseline_config = make_pd_hybrid_user_config()
    current_config = make_pd_hybrid_user_config()
    baseline_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML
    current_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML
    current_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 3
    commands = []
    configmap_calls = []
    monkeypatch.setattr(deploy_module, "get_baseline_config_from_configmap", lambda _: baseline_config)
    monkeypatch.setattr(deploy_module, "get_deploy_paths", lambda: make_deploy_paths(tmp_path))
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(tmp_path))
    monkeypatch.setattr(
        k8s_utils,
        "create_motor_config_configmap",
        lambda *_args, **kwargs: configmap_calls.append(kwargs),
    )
    monkeypatch.setattr(k8s_utils, "safe_exec_cmd", commands.append)
    monkeypatch.setattr(k8s_utils, "g_host_ipc_enabled", False)
    env_path = tmp_path / "env.json"
    env_path.write_text(
        json.dumps(
            {
                "motor_common_env": {
                    "MOTOR_ENABLE_IPC_HOST": 1,
                    "VLLM_MOONCAKE_ABORT_REQUEST_TIMEOUT": 321,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(deploy_module, "set_env_to_shell", lambda *_a: None)

    deploy_module.handle_update_instance_num(current_config, str(env_path))

    assert any(path.endswith("_u2.yaml") for path in k8s_utils.g_generate_yaml_list)
    for output in k8s_utils.g_generate_yaml_list:
        pod = load_yaml(output, True)[C.SPEC][C.TEMPLATE][C.SPEC]
        assert pod["hostIPC"] is True
        assert not any(v[C.NAME] == C.DSHM_VOLUME for v in pod[C.VOLUMES])
        assert not any(m[C.MOUNT_PATH] == "/dev/shm" for m in pod[C.CONTAINERS][0][C.VOLUME_MOUNTS])
    assert commands == [
        ["kubectl", "apply", "-f", str(tmp_path / "vllm_u1.yaml"), "-n", "pd-hybrid"],
        ["kubectl", "apply", "-f", str(tmp_path / "vllm_u2.yaml"), "-n", "pd-hybrid"],
    ]
    assert current_config[C.MOTOR_COORDINATOR_CONFIG]["exception_config"]["decode_first_token_timeout"] == 321
    assert configmap_calls[0]["user_config"] is current_config


def test_elastic_distributed_engine_deploy_scales_out_hybrid_instances(tmp_path, monkeypatch):
    monkeypatch.setattr(k8s_utils, "get_existing_engine_instance_indices", lambda *_: {0})
    deploy_config = make_pd_hybrid_user_config()[C.MOTOR_DEPLOY_CONFIG]
    baseline_deploy_config = make_pd_hybrid_user_config()[C.MOTOR_DEPLOY_CONFIG]
    deploy_config[C.HYBRID_INSTANCES_NUM] = 3
    baseline_deploy_config[C.HYBRID_INSTANCES_NUM] = 1
    commands = []
    monkeypatch.setattr(k8s_utils, "safe_exec_cmd", commands.append)
    monkeypatch.setattr(k8s_utils, "g_engine_base_name", "mindie_server")

    k8s_utils.elastic_distributed_engine_deploy(deploy_config, baseline_deploy_config, str(tmp_path))

    assert commands == [
        [
            "kubectl",
            "apply",
            "-f",
            str(tmp_path / "mindie_server_u1.yaml"),
            "-n",
            "pd-hybrid",
        ],
        [
            "kubectl",
            "apply",
            "-f",
            str(tmp_path / "mindie_server_u2.yaml"),
            "-n",
            "pd-hybrid",
        ],
    ]


def test_elastic_distributed_engine_deploy_scales_in_hybrid_instances(tmp_path, monkeypatch):
    monkeypatch.setattr(k8s_utils, "get_existing_engine_instance_indices", lambda *_: {0, 1, 2})
    monkeypatch.setattr(k8s_utils, "get_pending_engine_instance_indices", lambda *_: set())
    monkeypatch.setattr(k8s_utils, "g_kv_store_enabled", False)
    deploy_config = make_pd_hybrid_user_config()[C.MOTOR_DEPLOY_CONFIG]
    baseline_deploy_config = make_pd_hybrid_user_config()[C.MOTOR_DEPLOY_CONFIG]
    deploy_config[C.HYBRID_INSTANCES_NUM] = 1
    baseline_deploy_config[C.HYBRID_INSTANCES_NUM] = 3
    yaml_to_remove = tmp_path / "mindie_server_u2.yaml"
    yaml_to_remove.write_text("kind: Deployment\n", encoding="utf-8")
    commands = []
    monkeypatch.setattr(k8s_utils, "safe_exec_cmd", commands.append)
    monkeypatch.setattr(k8s_utils, "g_engine_base_name", "mindie_server")

    k8s_utils.elastic_distributed_engine_deploy(deploy_config, baseline_deploy_config, str(tmp_path))

    assert commands == [
        [
            "kubectl",
            "delete",
            "deployment",
            "mindie_server-u2",
            "-n",
            "pd-hybrid",
            "--ignore-not-found=true",
        ],
        [
            "kubectl",
            "delete",
            "deployment",
            "mindie_server-u1",
            "-n",
            "pd-hybrid",
            "--ignore-not-found=true",
        ],
    ]
    assert not yaml_to_remove.exists()


def test_generate_yaml_infer_service_set_configures_union_for_hybrid(tmp_path, monkeypatch):
    user_config = make_pd_hybrid_user_config()
    enable_dp_scale_down(user_config, C.MOTOR_ENGINE_UNION_CONFIG)
    paths = make_deploy_paths(tmp_path)
    k8s_utils.g_generate_yaml_list = []
    monkeypatch.setattr(k8s_utils, "g_controller_service", "ctrl.pd-hybrid.svc.cluster.local")
    monkeypatch.setattr(k8s_utils, "g_coordinator_service", "coord.pd-hybrid.svc.cluster.local")

    generate_yaml_infer_service_set(
        paths["infer_service_input_yaml"],
        paths["infer_service_output_yaml"],
        user_config,
    )

    all_docs = load_yaml(paths["infer_service_output_yaml"], False)
    infer_doc = _find_infer_service_set_doc(all_docs)
    union_role = get_infer_role(infer_doc, C.ROLE_UNION)
    prefill_role = get_infer_role(infer_doc, C.ROLE_PREFILL)
    decode_role = get_infer_role(infer_doc, C.ROLE_DECODE)

    assert union_role[C.REPLICAS] == 1
    assert prefill_role[C.REPLICAS] == 0
    assert decode_role[C.REPLICAS] == 0
    container = union_role[C.SPEC][C.TEMPLATE][C.SPEC][C.CONTAINERS][0]
    env = {item[C.NAME]: item[C.VALUE] for item in container[C.ENV] if C.VALUE in item}
    assert env[C.ENV_ROLE] == C.ROLE_UNION
    assert_engine_ft_labels(union_role[C.SPEC][C.TEMPLATE][C.METADATA][C.LABELS], True)


@pytest.mark.parametrize(
    ("hardware", "kv", "expected_roles"),
    [
        ("Ascend950", {"backend": "memcache", "local_service_mode": "standalone"}, {"prefill", "decode"}),
        ("Ascend950-Pod16", {"backend": "memcache"}, {"decode"}),
        ("Ascend950", {"backend": "memcache", "local_service_mode": "inprocess"}, set()),
        ("Ascend950", {"backend": "mooncake", "local_service_mode": "standalone"}, set()),
        ("Ascend950", {"mode": "separated", "backend": "memcache", "local_service_mode": "standalone"}, set()),
        ("Ascend950", {}, set()),
        ("800I_A3", {"backend": "memcache", "local_service_mode": "standalone"}, set()),
        ("800I_A2", {"backend": "memcache", "local_service_mode": "standalone"}, set()),
    ],
)
def test_provider_lock_in_generated_engine_pods(tmp_path, monkeypatch, hardware, kv, expected_roles):
    config = make_pd_separation_user_config()
    config[C.MOTOR_DEPLOY_CONFIG][C.HARDWARE_TYPE] = hardware
    config[C.KV_CACHE_STORE_CONFIG] = kv
    monkeypatch.setattr(k8s_utils, "g_generate_yaml_list", [])
    monkeypatch.setattr(k8s_utils, "g_engine_env_config", {})
    monkeypatch.setattr(k8s_utils, "g_host_ipc_enabled", False)
    env_path = tmp_path / "env.json"
    env_path.write_text(json.dumps({"motor_engine_decode_env": {"MMC_LOCAL_SERVICE_MODE": "standalone"}}))
    deploy_module.update_host_ipc_from_env(str(env_path))
    paths = make_deploy_paths(tmp_path)
    generate_yaml_engine(paths["engine_input_yaml"], paths["engine_output_yaml"], config)
    engine_pods = [load_yaml(path, True)[C.SPEC][C.TEMPLATE][C.SPEC] for path in k8s_utils.g_generate_yaml_list]
    generate_yaml_infer_service_set(paths["infer_service_input_yaml"], paths["infer_service_output_yaml"], config)
    infer = _find_infer_service_set_doc(load_yaml(paths["infer_service_output_yaml"], False))
    infer_pods = [get_infer_role(infer, role)[C.SPEC][C.TEMPLATE][C.SPEC] for role in ("prefill", "decode")]
    path = "/run/mindie-motor/memcache"
    for pods in (engine_pods, infer_pods):
        assert len(pods) == 2
        for pod in pods:
            container = pod[C.CONTAINERS][0]
            role = next(item[C.VALUE] for item in container[C.ENV] if item[C.NAME] == C.ENV_ROLE)
            volumes = [v for v in pod[C.VOLUMES] if v.get(C.HOST_PATH, {}).get(C.PATH) == path]
            mounts = [m for m in container[C.VOLUME_MOUNTS] if m[C.MOUNT_PATH] == path]
            if role in expected_roles:
                assert volumes == [
                    {C.NAME: "memcache-provider", C.HOST_PATH: {C.PATH: path, "type": "DirectoryOrCreate"}}
                ]
                assert mounts == [{C.NAME: "memcache-provider", C.MOUNT_PATH: path}]
            else:
                assert not volumes and not mounts


def test_generate_yaml_infer_service_set_zeros_union_for_pd_separation(tmp_path, monkeypatch):
    user_config = make_pd_separation_user_config()
    enable_dp_scale_down(user_config, C.MOTOR_ENGINE_PREFILL_CONFIG)
    paths = make_deploy_paths(tmp_path)
    k8s_utils.g_generate_yaml_list = []
    monkeypatch.setattr(k8s_utils, "g_controller_service", "ctrl.pd-separate.svc.cluster.local")
    monkeypatch.setattr(k8s_utils, "g_coordinator_service", "coord.pd-separate.svc.cluster.local")

    generate_yaml_infer_service_set(
        paths["infer_service_input_yaml"],
        paths["infer_service_output_yaml"],
        user_config,
    )

    all_docs = load_yaml(paths["infer_service_output_yaml"], False)
    infer_doc = _find_infer_service_set_doc(all_docs)
    union_role = get_infer_role(infer_doc, C.ROLE_UNION)
    prefill_role = get_infer_role(infer_doc, C.ROLE_PREFILL)
    decode_role = get_infer_role(infer_doc, C.ROLE_DECODE)

    assert union_role[C.REPLICAS] == 0
    assert prefill_role[C.REPLICAS] == 1
    assert decode_role[C.REPLICAS] == 1
    assert_engine_ft_labels(prefill_role[C.SPEC][C.TEMPLATE][C.METADATA][C.LABELS], True)
    assert_engine_ft_labels(decode_role[C.SPEC][C.TEMPLATE][C.METADATA][C.LABELS], False)


def test_update_infer_service_replicas_only_updates_union_for_hybrid(tmp_path):
    user_config = make_pd_hybrid_user_config()
    paths = make_deploy_paths(tmp_path)
    k8s_utils.g_generate_yaml_list = []
    generate_yaml_infer_service_set(
        paths["infer_service_input_yaml"],
        paths["infer_service_output_yaml"],
        user_config,
    )

    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    deploy_config[C.HYBRID_INSTANCES_NUM] = 3
    update_infer_service_replicas_only(paths["infer_service_output_yaml"], deploy_config, user_config)

    all_docs = load_yaml(paths["infer_service_output_yaml"], False)
    infer_doc = _find_infer_service_set_doc(all_docs)
    assert get_infer_role(infer_doc, C.ROLE_UNION)[C.REPLICAS] == 3


def test_handle_update_instance_num_scales_hybrid_via_crd_when_current_omits_deploy_mode(tmp_path, monkeypatch):
    """Scale succeeds when baseline has injected deploy_mode but local user_config omits it."""
    baseline_config = make_pd_hybrid_user_config()
    baseline_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_INFER_SERVICE_SET
    current_config = make_pd_hybrid_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG].pop(C.DEPLOY_MODE_CONFIG_KEY, None)
    current_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 2
    commands = []
    paths = make_deploy_paths(tmp_path)
    monkeypatch.setattr(deploy_module, "get_baseline_config_from_configmap", lambda _: baseline_config)
    monkeypatch.setattr(deploy_module, "get_deploy_paths", lambda: paths)
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(tmp_path))
    monkeypatch.setattr(k8s_utils, "create_motor_config_configmap", lambda *_a, **_k: None)
    monkeypatch.setattr(k8s_utils, "safe_exec_cmd", commands.append)
    monkeypatch.setattr(k8s_utils, "g_controller_service", "ctrl.pd-hybrid.svc.cluster.local")
    monkeypatch.setattr(k8s_utils, "g_coordinator_service", "coord.pd-hybrid.svc.cluster.local")

    generate_yaml_infer_service_set(
        paths["infer_service_input_yaml"],
        paths["infer_service_output_yaml"],
        baseline_config,
    )

    deploy_module.handle_update_instance_num(current_config)

    assert commands == [
        [
            "kubectl",
            "apply",
            "-f",
            paths["infer_service_output_yaml"],
            "-n",
            "pd-hybrid",
        ]
    ]
    all_docs = load_yaml(paths["infer_service_output_yaml"], False)
    infer_doc = _find_infer_service_set_doc(all_docs)
    assert get_infer_role(infer_doc, C.ROLE_UNION)[C.REPLICAS] == 2


@pytest.mark.parametrize("env_log_root", [None, "/new/log"])
def test_handle_update_instance_num_scales_hybrid_via_crd(tmp_path, monkeypatch, env_log_root):
    baseline_config = make_pd_hybrid_user_config()
    current_config = make_pd_hybrid_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 2
    commands = []
    paths = make_deploy_paths(tmp_path)
    monkeypatch.setattr(deploy_module, "get_baseline_config_from_configmap", lambda _: baseline_config)
    monkeypatch.setattr(deploy_module, "get_deploy_paths", lambda: paths)
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(tmp_path))
    monkeypatch.setattr(k8s_utils, "create_motor_config_configmap", lambda *_a, **_k: None)
    monkeypatch.setattr(k8s_utils, "safe_exec_cmd", commands.append)
    monkeypatch.setattr(k8s_utils, "g_controller_service", "ctrl.pd-hybrid.svc.cluster.local")
    monkeypatch.setattr(k8s_utils, "g_coordinator_service", "coord.pd-hybrid.svc.cluster.local")
    monkeypatch.setattr(deploy_module, "set_env_to_shell", lambda *_args: None)

    generate_yaml_infer_service_set(
        paths["infer_service_input_yaml"],
        paths["infer_service_output_yaml"],
        baseline_config,
    )
    deploy_module._apply_log_mounts_to_files([paths["infer_service_output_yaml"]], "/saved/log")
    before = _find_infer_service_set_doc(load_yaml(paths["infer_service_output_yaml"], False))
    before_specs = {role["name"]: deepcopy(role["spec"]) for role in before["spec"]["template"]["roles"]}
    env_path = None
    if env_log_root is not None:
        env_path = str(tmp_path / "env.json")
        Path(env_path).write_text(
            json.dumps({"motor_common_env": {"MOTOR_LOG_ROOT_PATH": env_log_root}}), encoding="utf-8"
        )

    deploy_module.handle_update_instance_num(current_config, env_path)

    assert commands == [
        [
            "kubectl",
            "apply",
            "-f",
            paths["infer_service_output_yaml"],
            "-n",
            "pd-hybrid",
        ]
    ]
    all_docs = load_yaml(paths["infer_service_output_yaml"], False)
    infer_doc = _find_infer_service_set_doc(all_docs)
    assert get_infer_role(infer_doc, C.ROLE_UNION)[C.REPLICAS] == 2
    assert {role["name"]: role["spec"] for role in infer_doc["spec"]["template"]["roles"]} == before_specs


def test_handle_update_instance_num_regenerates_kv_conductor_when_infer_yaml_missing(tmp_path, monkeypatch):
    """Full InferServiceSet regen on scale must honor kv_conductor_config."""
    baseline_config = make_pd_hybrid_user_config()
    baseline_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_INFER_SERVICE_SET
    baseline_config[C.KV_CONDUCTOR_CONFIG] = {C.KV_CONDUCTOR_PORT: 14444}
    baseline_config["motor_nodemanger_config"] = {"logging_config": {"host_log_dir": "/host/engine"}}
    current_config = make_pd_hybrid_user_config()
    current_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] = C.DEPLOY_MODE_INFER_SERVICE_SET
    current_config[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 2
    current_config[C.KV_CONDUCTOR_CONFIG] = {C.KV_CONDUCTOR_PORT: 14444}
    current_config["motor_nodemanger_config"] = {"logging_config": {"host_log_dir": "/host/engine"}}
    paths = make_deploy_paths(tmp_path)
    monkeypatch.setattr(k8s_utils, "g_kv_conductor_enabled", False)
    monkeypatch.setattr(deploy_module, "get_baseline_config_from_configmap", lambda _: baseline_config)
    monkeypatch.setattr(deploy_module, "get_deploy_paths", lambda: paths)
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(tmp_path))
    monkeypatch.setattr(k8s_utils, "create_motor_config_configmap", lambda *_a, **_k: None)
    monkeypatch.setattr(k8s_utils, "resolve_nodeports_for_yaml_files", lambda *_a, **_k: None)
    monkeypatch.setattr(k8s_utils, "safe_exec_cmd", lambda *_a, **_k: None)

    deploy_module.handle_update_instance_num(current_config)

    assert k8s_utils.g_kv_conductor_enabled is True
    infer_doc = _find_infer_service_set_doc(load_yaml(paths["infer_service_output_yaml"], False))
    assert get_infer_role(infer_doc, C.ROLE_UNION)[C.REPLICAS] == 2
    conductor_role = get_infer_role(infer_doc, C.ROLE_KV_CONDUCTOR)
    union_spec = get_infer_role(infer_doc, C.ROLE_UNION)[C.SPEC][C.TEMPLATE][C.SPEC]
    log_volume = next(volume for volume in union_spec["volumes"] if volume["name"] == "plog-path")
    assert log_volume["hostPath"]["path"] == "/host/engine"
    assert conductor_role[C.REPLICAS] == 1
    coordinator_container = get_infer_role(infer_doc, C.COORDINATOR)[C.SPEC][C.TEMPLATE][C.SPEC][C.CONTAINERS][0]
    coordinator_env = {item[C.NAME] for item in coordinator_container.get(C.ENV, [])}
    assert C.ENV_KV_CONDUCTOR_SERVICE in coordinator_env


def test_vllm_pd_hybrid_sample_is_valid():
    sample_path = (
        DEPLOYER_ROOT.parent.parent / "model_configs" / "vllm" / "pd_hybrid" / "qwen3_8b" / "A3" / "user_config.json"
    )
    with open(sample_path, "r", encoding="utf-8") as f:
        user_config = json.load(f)

    validate_pd_hybrid_config(user_config)
    validate_instance_nums(user_config)
    assert user_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] == C.DEPLOY_MODE_INFER_SERVICE_SET


def test_sglang_pd_hybrid_sample_is_valid() -> None:
    sample_path = (
        DEPLOYER_ROOT.parent.parent / "model_configs" / "sglang" / "pd_hybrid" / "qwen3_8b" / "A3" / "user_config.json"
    )
    with open(sample_path, "r", encoding="utf-8") as f:
        user_config = json.load(f)

    validate_pd_hybrid_config(user_config)
    validate_instance_nums(user_config)
    assert user_config[C.MOTOR_ENGINE_UNION_CONFIG][C.ENGINE_TYPE] == C.ENGINE_TYPE_SGLANG
    assert user_config[C.MOTOR_DEPLOY_CONFIG][C.DEPLOY_MODE_CONFIG_KEY] == C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML


@pytest.mark.parametrize(
    "fast_recovery,scale_down,expected",
    [
        (False, False, "grace"),
        (True, False, C.FAULT_SCHEDULING_EXTERNAL_FORCE_POD_FAILED),
        (True, True, C.FAULT_SCHEDULING_EXTERNAL_FORCE_POD_FAILED),
    ],
)
def test_hbm_fast_recovery_labels_preserve_scale_down_and_default_policy(fast_recovery, scale_down, expected):
    config = {
        C.MOTOR_CONTROLLER_CONFIG: {
            C.FAULT_TOLERANCE_CONFIG: {
                C.ENABLE_FAULT_TOLERANCE: True,
                "enable_fast_recovery": fast_recovery,
                C.ENABLE_DP_SCALE_DOWN: scale_down,
            }
        },
        C.MOTOR_ENGINE_PREFILL_CONFIG: {C.ENGINE_CONFIG: {C.ENABLE_FAULT_TOLERANCE: True}},
    }
    template = {C.METADATA: {C.LABELS: {C.FAULT_SCHEDULING_LABEL: "grace"}}}
    apply_engine_ft_labels(template, config, C.ROLE_PREFILL)
    assert template[C.METADATA][C.LABELS][C.FAULT_SCHEDULING_LABEL] == expected


@pytest.mark.parametrize("fast_recovery", [False, True])
@pytest.mark.parametrize("hybrid", [False, True])
def test_engine_ft_fast_recovery_selects_external_force_pod_failed(tmp_path, fast_recovery, hybrid):
    config = make_pd_hybrid_user_config() if hybrid else make_pd_separation_user_config()
    config[C.MOTOR_CONTROLLER_CONFIG] = {C.FAULT_TOLERANCE_CONFIG: {"enable_fast_recovery": fast_recovery}}
    for engine_key in (C.MOTOR_ENGINE_PREFILL_CONFIG, C.MOTOR_ENGINE_DECODE_CONFIG, C.MOTOR_ENGINE_UNION_CONFIG):
        if engine_key in config:
            config[engine_key].setdefault(C.ENGINE_CONFIG, {})[C.ENABLE_FAULT_TOLERANCE] = True
    paths = make_deploy_paths(tmp_path)
    generate_yaml_infer_service_set(paths["infer_service_input_yaml"], paths["infer_service_output_yaml"], config)
    document = _find_infer_service_set_doc(load_yaml(paths["infer_service_output_yaml"], False))
    roles = [C.ROLE_UNION] if hybrid else [C.ROLE_PREFILL, C.ROLE_DECODE]
    expected = C.FAULT_SCHEDULING_EXTERNAL_FORCE_POD_FAILED if fast_recovery else "grace"
    for name in roles:
        role = get_infer_role(document, name)
        assert role[C.SPEC][C.TEMPLATE][C.METADATA][C.LABELS][C.FAULT_SCHEDULING_LABEL] == expected
        # Role metadata is what InstanceSet and the PodGroup inherit.
        role_labels = role.get(C.METADATA, {}).get(C.LABELS, {})
        assert role_labels.get(C.FAULT_SCHEDULING_LABEL) == (
            C.FAULT_SCHEDULING_EXTERNAL_FORCE_POD_FAILED if fast_recovery else None
        )
        # The delayed ClusterD filter is not part of this fault model.
        assert "huawei.com/schedule.filter.faultCode" not in role.get(C.METADATA, {}).get(C.ANNOTATIONS, {})
