# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""CCAE Reporter deployment decoupling: startup, K8s and Docker paths."""

import json
import sys
from pathlib import Path

import pytest
import yaml

DEPLOYER_ROOT = Path(__file__).resolve().parents[3] / "examples" / "deployer"
sys.path.insert(0, str(DEPLOYER_ROOT))

import deploy as deploy_module  # noqa: E402
import docker_deploy  # noqa: E402
import lib.constant as C  # noqa: E402
import lib.docker_commands as docker_commands  # noqa: E402
import lib.docker_utils as D  # noqa: E402
from lib.ccae import ccae_reporter_enabled  # noqa: E402
from lib.generator import k8s_utils  # noqa: E402
from lib.prepare_utils import configmap_assets  # noqa: E402

CONTROL_SCRIPTS = (
    "controller.sh",
    "coordinator.sh",
    "coordinator_controller.sh",
    "all_combine_in_single_container.sh",
)


def _config(north_name="ccae_reporter", mode=C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML):
    config = {
        C.MOTOR_DEPLOY_CONFIG: {
            C.CONFIG_JOB_ID: "ccae-decouple",
            C.IMAGE_NAME: "mindie:latest",
            C.HARDWARE_TYPE: C.HARDWARE_TYPE_800I_A3,
            C.P_INSTANCES_NUM: 1,
            C.D_INSTANCES_NUM: 1,
            C.SINGER_P_INSTANCES_NUM: 1,
            C.SINGER_D_INSTANCES_NUM: 1,
            C.P_POD_NPU_NUM: 1,
            C.D_POD_NPU_NUM: 1,
            C.DEPLOY_MODE_CONFIG_KEY: mode,
        },
        C.MOTOR_COORDINATOR_CONFIG: {"api_config": {"coordinator_obs_port": 1027}},
        C.MOTOR_CONTROLLER_CONFIG: {"api_config": {"controller_api_port": 2026, "observability_api_port": 2027}},
        C.MOTOR_ENGINE_PREFILL_CONFIG: {
            C.ENGINE_TYPE: C.ENGINE_TYPE_VLLM,
            C.ENGINE_CONFIG: {"model": "/mnt/weight/qwen", "max_model_len": 2048},
        },
        C.MOTOR_ENGINE_DECODE_CONFIG: {
            C.ENGINE_TYPE: C.ENGINE_TYPE_VLLM,
            C.ENGINE_CONFIG: {"model": "/mnt/weight/qwen", "max_model_len": 2048},
        },
    }
    if north_name is not None:
        config[C.NORTH_CONFIG] = {"name": north_name, "ip": "192.0.2.1", "port": 31948}
    return config


def _paths(tmp_path):
    template = DEPLOYER_ROOT / "yaml_template"
    stems = "controller coordinator engine kv_store kv_conductor infer_service".split()
    stems += "single_container mf_store storage_pvc ccae_reporter".split()
    paths = {}
    for stem in stems:
        template_name = "kv_cache_store" if stem == "kv_store" else stem
        output = {"engine": k8s_utils.g_engine_base_name, "infer_service": "infer_service.yaml"}.get(
            stem, f"mindie_motor_{stem}.yaml"
        )
        paths[f"{stem}_input_yaml"] = str(template / f"{template_name}_template.yaml")
        paths[f"{stem}_output_yaml"] = str(tmp_path / output)
    return paths


def _dry_run(tmp_path, monkeypatch, config):
    paths = _paths(tmp_path)
    monkeypatch.setattr(deploy_module, "get_deploy_paths", lambda: paths)
    k8s_utils.g_generate_yaml_list = []
    deploy_module.deploy_services(config, env_config_path=None, dry_run=True)
    return paths, list(k8s_utils.g_generate_yaml_list)


def _docs(path):
    with open(path, encoding="utf-8") as handle:
        return [doc for doc in yaml.safe_load_all(handle) if doc]


def _env(container):
    return {item[C.NAME]: item.get(C.VALUE) for item in container.get(C.ENV, [])}


def test_startup_scripts_and_role_contract():
    roles = DEPLOYER_ROOT / "startup" / "roles"
    for name in CONTROL_SCRIPTS:
        assert "ccae_reporter" not in (roles / name).read_text(encoding="utf-8")
    boot = (DEPLOYER_ROOT / "startup" / "boot.sh").read_text(encoding="utf-8")
    role = (roles / "ccae_reporter.sh").read_text(encoding="utf-8")
    assert '"ccae_reporter")' in boot and 'source "$SCRIPT_DIR/ccae_reporter.sh"' in boot
    assert 'exec "${motor_launch[@]}" python3 -m ccae_reporter.run' in role
    assert "CCAE_REPORTER_LOG_UPLOAD" in role
    assert "ccae_reporter.sh" in (name for _source, name in configmap_assets(DEPLOYER_ROOT))


def test_reporter_enabled_only_for_exact_name():
    assert ccae_reporter_enabled(_config()) is True
    assert ccae_reporter_enabled(_config(north_name="ccae")) is False
    assert ccae_reporter_enabled(_config(north_name=None)) is False
    assert ccae_reporter_enabled({}) is False


def test_k8s_multi_deployment_creates_reporter_only_when_enabled(tmp_path, monkeypatch):
    disabled, generated = _dry_run(tmp_path, monkeypatch, _config(north_name=None))
    assert not Path(disabled["ccae_reporter_output_yaml"]).exists()
    assert all("ccae_reporter" not in path for path in generated)

    paths, generated = _dry_run(tmp_path, monkeypatch, _config())
    assert paths["ccae_reporter_output_yaml"] in generated
    docs = _docs(paths["ccae_reporter_output_yaml"])
    services = {doc[C.METADATA][C.NAME]: doc for doc in docs if doc[C.KIND] == C.SERVICE}
    reporter = next(doc for doc in docs if doc[C.KIND] == "Deployment")
    controller_service = services[C.CCAE_REPORTER_CONTROLLER_SERVICE]
    controller_ports = {port["name"]: port for port in controller_service["spec"]["ports"]}
    assert (
        controller_ports["api"]["port"],
        controller_ports["api"]["targetPort"],
        controller_ports["observability"]["port"],
        controller_ports["observability"]["targetPort"],
    ) == (1026, 2026, 1027, 2027)
    assert controller_service["spec"]["selector"] == {C.APP: "mindie-motor-controller"}
    coordinator_service = services[C.CCAE_REPORTER_COORDINATOR_SERVICE]
    assert coordinator_service["spec"]["ports"][0]["port"] == 1027

    container = reporter[C.SPEC][C.TEMPLATE][C.SPEC][C.CONTAINERS][0]
    env = _env(container)
    assert env[C.ENV_ROLE] == C.ROLE_CCAE_REPORTER
    assert env[C.ENV_CONTROLLER_SERVICE_HOST].startswith("mindie-motor-ccae-reporter-controller.")
    assert env[C.ENV_CONTROLLER_API_PORT] == "1026" and env[C.ENV_COORDINATOR_OBS_PORT] == "1027"
    assert env[C.ENV_CCAE_REPORTER_LOG_UPLOAD] == "0"
    assert C.ASCEND_910_NPU_NUM not in json.dumps(container[C.RESOURCES])
    for name in ("mindie_motor_controller.yaml", "mindie_motor_coordinator.yaml"):
        assert "ccae_reporter" not in (tmp_path / name).read_text(encoding="utf-8")


def _docker_config(north_name="ccae_reporter", mode=C.DEPLOY_MODE_INFER_SERVICE_SET):
    config = _config(north_name=north_name, mode=mode)
    config[C.MOTOR_DEPLOY_CONFIG][C.WEIGHT_MOUNT_PATH] = "/mnt/weight"
    for section in (C.MOTOR_ENGINE_PREFILL_CONFIG, C.MOTOR_ENGINE_DECODE_CONFIG):
        config[section][C.ENGINE_CONFIG].update(
            {"data_parallel_size": 1, "tensor_parallel_size": 1, "pipeline_parallel_size": 1}
        )
    return config


def test_docker_reporter_contract():
    assert D.normalize_docker_role("ccae_reporter") == C.ROLE_CCAE_REPORTER
    assert D.is_supported_docker_role(C.ROLE_CCAE_REPORTER)
    with pytest.raises(ValueError):
        D.normalize_docker_role("ccae_reporter,controller")
    assert (
        docker_deploy.enter_docker_run_template(C.ROLE_CCAE_REPORTER, C.HARDWARE_TYPE_800I_A3)
        is C.ENTER_DOCKER_RUN_CTRL
    )

    config = _docker_config()
    identity = D.resolve_runtime_identity(
        {},
        role=C.ROLE_CCAE_REPORTER,
        user_config=config,
        job_name=None,
        pod_ip=None,
        coordinator_ip="10.0.0.2",
        controller_ip="10.0.0.1",
        kv_store_ip=None,
        kv_store_enabled=False,
    )
    script = D.render_start_motor_sh(
        D.derive_params(config, probe_ips={}),
        "/mnt/configmap",
        identity=identity,
        container_name="motor-ccae-reporter",
    )
    for line in (
        "export ROLE=ccae_reporter",
        'export CONTROLLER_SERVICE_HOST="10.0.0.1"',
        'export CONTROLLER_API_PORT="2026"',
        'export CCAE_REPORTER_LOG_UPLOAD="0"',
    ):
        assert line in script
    assert "CCAE_REPORTER_IDENTITY" not in script


def test_docker_commands_include_reporter_only_when_enabled():
    default = docker_commands.render(_docker_config(north_name=None), "/cfg", "/p/docker_deploy.py")
    assert "ccae_reporter" not in default
    text = docker_commands.render(_docker_config(), "/cfg", "/p/docker_deploy.py")
    assert "--role ccae_reporter" in text and "--container-name motor-ccae-reporter" in text
    single = docker_commands.render(_docker_config(mode=C.DEPLOY_MODE_SINGLE_CONTAINER), "/cfg", "/p/docker_deploy.py")
    assert "--container-name motor-single" in single
    assert "--container-name motor-ccae-reporter" in single
