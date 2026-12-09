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
from pathlib import Path
from subprocess import CompletedProcess

import pytest

import deploy
from lib import config_validator, nodeport_allocator, utils
from lib import constant as C
from lib.generator import k8s_utils
from lib.generator.infer_service import _find_infer_service_set_doc, update_infer_service_replicas_only


REPO_ROOT = Path(__file__).resolve().parents[3]
PROFILES = REPO_ROOT / "model_configs/vllm/models/deepseek_v4.1_flash/A5"


def _generated_roles(manifest):
    infer_service_set = _find_infer_service_set_doc(utils.load_yaml(str(manifest), False))
    roles = {role["name"]: role for role in infer_service_set["spec"]["template"]["roles"]}
    return infer_service_set["metadata"], roles


@pytest.mark.parametrize(
    ("profile", "prefill_chip"),
    [
        ("epd_dt_pod", "Ascend950DT"),
        ("epd_pr_dt_server", "Ascend950PR"),
        ("epd_pr_dt_pod", "Ascend950PR"),
    ],
)
def test_a5_epd_profile_dry_run_and_encode_replica_update(monkeypatch, tmp_path, profile, prefill_chip):
    profile_dir = PROFILES / profile
    user_config = json.loads((profile_dir / "user_config.json").read_text(encoding="utf-8"))
    deployment = user_config["motor_deploy_config"]
    monkeypatch.chdir(REPO_ROOT / "examples" / "deployer")
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(tmp_path))
    monkeypatch.setattr(k8s_utils, "g_generate_yaml_list", [])
    monkeypatch.setattr(nodeport_allocator, "collect_cluster_nodeports", dict)
    monkeypatch.setattr(
        k8s_utils, "run_cmd_get_output", lambda *args, **kwargs: pytest.fail(f"unexpected kubectl call: {args}")
    )
    monkeypatch.setattr(
        deploy.sys, "argv", ["deploy.py", "--config_dir", str(profile_dir), "--skip-check", "--dry-run"]
    )

    deploy.main()

    engine_script = tmp_path / "engine.sh"
    engine_script.write_text(Path(C.ENGINE_SHELL_PATH).read_text(encoding="utf-8"), encoding="utf-8")
    render_env = utils.update_shell_safely

    def render_engine_env(script, *args):
        if script == C.ENGINE_SHELL_PATH:
            render_env(engine_script, *args)

    monkeypatch.setattr(utils, "update_shell_safely", render_engine_env)
    utils.set_env_to_shell(user_config, profile_dir / "env.json", C.DEPLOY_MODE_INFER_SERVICE_SET)
    shell = engine_script.read_text(encoding="utf-8")
    manifest = tmp_path / "infer_service.yaml"
    metadata, roles = _generated_roles(manifest)
    assert metadata["namespace"] == deployment["job_id"]
    assert roles["union"]["replicas"] == 0
    for name, chip, npu_count, image, hccl_buffer in (
        ("encode", prefill_chip, 1, "<ENCODE_IMAGE>", 512),
        ("prefill", prefill_chip, 4, "<MOTOR_IMAGE>", 512),
        ("decode", "Ascend950DT", 8, "<MOTOR_IMAGE>", 1024),
    ):
        assert roles[name]["replicas"] == roles[name]["spec"]["replicas"] == 1
        pod = roles[name]["spec"]["template"]["spec"]
        container = pod["containers"][0]
        assert pod["nodeSelector"][C.NPU_CHIP_NAME_LABEL] == chip
        assert container["resources"]["requests"][C.ASCEND_950_NPU_NUM] == npu_count
        assert container["resources"]["limits"][C.ASCEND_950_NPU_NUM] == npu_count
        assert container["image"] == image
        role_env = shell.split(f"function set_{name}_env() {{\n", 1)[1].split("\n}", 1)[0]
        assert f"    export HCCL_BUFFSIZE={hccl_buffer}" in role_env.splitlines()
        if name in ("prefill", "decode"):
            assert '    export HCCL_OP_EXPANSION_MODE="CCU_SCHED"' in role_env.splitlines()
        assert r'    export ASCEND_LOCAL_COMM_RES="{\"version\":\"1.3\"}"' in role_env.splitlines()
        assert "ASCEND_LOCAL_COMM_RES_PATH=" not in role_env
        assert not pod.get("hostIPC", False)
        volumes = {volume["name"]: volume for volume in pod["volumes"]}
        assert volumes[C.DSHM_VOLUME]["emptyDir"] == {"medium": "Memory", "sizeLimit": "512Gi"}
        mounts = {mount["mountPath"]: mount["name"] for mount in container["volumeMounts"]}
        assert mounts["/dev/shm"] == C.DSHM_VOLUME  # nosec B108 - compare container mount target

    configmap_commands = []
    monkeypatch.setattr(k8s_utils, "apply_configmap", configmap_commands.append)
    k8s_utils.create_motor_config_configmap(metadata["namespace"], user_config, C.DEPLOY_MODE_INFER_SERVICE_SET)
    assert len(configmap_commands) == 1
    prefix = "--from-file=user_config.json="
    config_path = next(Path(arg.removeprefix(prefix)) for arg in configmap_commands[0] if arg.startswith(prefix))
    runtime_config = json.loads(config_path.read_text(encoding="utf-8"))
    assert runtime_config[C.MOTOR_CONTROLLER_CONFIG]["fault_tolerance_config"]["enable_scale_p2d"] is False
    epd = runtime_config[C.MOTOR_COORDINATOR_CONFIG]["epd_config"]
    assert epd["enabled"] is True and epd["strict"] is True
    assert epd["max_images"] == 1 and epd["meta_codec"] == "base64-tensor"
    prefill_config = runtime_config[C.MOTOR_ENGINE_PREFILL_CONFIG]["engine_config"]
    consumer = prefill_config["ec-transfer-config"]
    encode_config = runtime_config[C.MOTOR_ENGINE_ENCODE_CONFIG]["engine_config"]
    decode_config = runtime_config[C.MOTOR_ENGINE_DECODE_CONFIG]["engine_config"]
    producer = encode_config["ec-transfer-config"]
    prefill_kv, decode_kv = prefill_config["kv_transfer_config"], decode_config["kv_transfer_config"]
    assert encode_config["max_model_len"] == prefill_config["max_model_len"] == decode_config["max_model_len"] == 8192
    assert encode_config["max-num-batched-tokens"] >= encode_config["max_model_len"]
    assert producer["ec_connector"] == consumer["ec_connector"] == "ECMooncakeConnector"
    assert (producer["ec_role"], consumer["ec_role"]) == ("ec_producer", "ec_consumer")
    assert (prefill_kv["kv_role"], decode_kv["kv_role"]) == ("kv_producer", "kv_consumer")
    assert (prefill_kv["kv_port"], decode_kv["kv_port"]) == ("36010", "36020")
    assert epd["consumer_ec_port"] == consumer["ec_port"] == 19019
    prefill_parallel = (prefill_config["data_parallel_size"], prefill_config["tensor_parallel_size"])
    assert (epd["p_dp_size"], epd["p_tp_size"]) == prefill_parallel == (4, 1)
    (service,) = roles["prefill"]["services"]
    service_spec = service["spec"]
    assert service_spec["clusterIP"] == "None"
    prefill_labels = roles["prefill"]["spec"]["template"]["metadata"]["labels"]
    assert service_spec["selector"].items() <= prefill_labels.items()
    for name in ("encode", "decode"):
        assert not service_spec["selector"].items() <= roles[name]["spec"]["template"]["metadata"]["labels"].items()
    ec_fqdn = f"{service['name']}-{metadata['name']}-0-prefill.{metadata['namespace']}.svc.cluster.local"
    assert epd["consumer_ec_ip"] == consumer["ec_ip"] == ec_fqdn
    ports = [(port["port"], port["targetPort"]) for port in service_spec["ports"]]
    assert ports == [(port, port) for port in range(19019, 19023)]

    update_infer_service_replicas_only(str(manifest), {**deployment, "e_instances_num": 2}, user_config)
    _, scaled = _generated_roles(manifest)
    assert scaled == {**roles, "encode": {**roles["encode"], "replicas": 2}}


@pytest.mark.parametrize("missing", ["Ascend950PR", "Ascend950DT"])
def test_a5_heterogeneous_epd_preflight_rejects_missing_chip_pool(monkeypatch, missing):
    user_config = json.loads((PROFILES / "epd_pr_dt_server/user_config.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(config_validator.shutil, "which", lambda _binary: "kubectl")

    def get_nodes(command, **_kwargs):
        assert command[1:4] == ["get", "nodes", "-l"]
        stdout = "" if f"{C.NPU_CHIP_NAME_LABEL}={missing}" in command[4] else "node/mock\n"
        return CompletedProcess(command, 0, stdout=stdout)

    monkeypatch.setattr(config_validator.subprocess, "run", get_nodes)

    with pytest.raises(RuntimeError, match=rf"No node in cluster matches nodeSelector.*{missing}"):
        config_validator.validate_node_selectors(user_config)
