# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.

"""Docker 一键 / --create / --start 的必要契约。"""

# Leftover Popen is reaped in finally; with-statement would wait() too early.
# pylint: disable=consider-using-with

import os
import json
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

DEPLOYER_ROOT = Path(__file__).resolve().parents[3] / "examples" / "deployer"
sys.path.insert(0, str(DEPLOYER_ROOT))

import docker_deploy  # noqa: E402
import lib.constant as C  # noqa: E402
import lib.docker_utils as D  # noqa: E402
from lib import docker_commands  # noqa: E402
import lib.in_place_run as in_place_run  # noqa: E402
from lib.container_ipc import host_ipc_enabled  # noqa: E402


def _pd_config():
    return {
        "motor_deploy_config": {
            "p_instances_num": 1,
            "d_instances_num": 1,
            "p_pod_npu_num": 1,
            "d_pod_npu_num": 1,
            "single_p_instance_pod_num": 1,
            "single_d_instance_pod_num": 1,
            "image_name": "img",
            "hardware_type": "800I_A3",
            "deploy_mode": "single_container",
        },
        "motor_coordinator_config": {"api_config": {}},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {"tensor_parallel_size": 1, "data_parallel_size": 1, "pipeline_parallel_size": 1},
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {"tensor_parallel_size": 1, "data_parallel_size": 1, "pipeline_parallel_size": 1},
        },
    }


def _parse(*argv):
    with patch.object(sys, "argv", ["docker_deploy.py", *argv]):
        return docker_deploy.parse_arguments()


def _probe_config(*services):
    config = _pd_config()
    config["motor_controller_config"] = {"api_config": {"controller_api_port": 2026}}
    config["motor_coordinator_config"] = {
        "api_config": {"coordinator_api_mgmt_port": 1026},
        "port_allocator_config": {"enable": False},
    }
    config["motor_deploy_config"]["service_discovery_config"] = {
        "probe_ips": {service: ["192.0.2.11"] for service in services},
    }
    return config


@pytest.mark.parametrize("service", ["controller", "coordinator"])
@pytest.mark.parametrize("value", ["192.0.2.11,192.0.2.12", ""])
def test_show_commands_rejects_cli_candidates_without_printing_direct_commands(service, value, capsys):
    with patch.object(sys, "argv", ["docker_deploy.py", "--show-commands", f"--{service}-probe-ips", value]):
        with pytest.raises(SystemExit) as exc:
            docker_deploy.main()
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert "cannot be combined" in output.err
    assert "service_discovery_config.probe_ips" in output.err


@pytest.mark.parametrize("use_probe", [False, True])
def test_show_commands_preserves_json_candidates_and_legacy_direct_targets(tmp_path, capsys, use_probe):
    config = _probe_config("controller", "coordinator") if use_probe else _pd_config()
    config["motor_deploy_config"]["deploy_mode"] = "infer_service_set"
    path = tmp_path / "user_config.json"
    original = json.dumps(config)
    path.write_text(original, encoding="utf-8")
    with patch.object(sys, "argv", ["docker_deploy.py", "--show-commands", "--config_dir", str(tmp_path)]):
        with pytest.raises(SystemExit) as exc:
            docker_deploy.main()
    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert "--role" in output
    assert ("--controller-ip" in output) is not use_probe
    assert ("--coordinator-ip" in output) is not use_probe
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("service", ["controller", "coordinator"])
def test_cli_target_parameters_are_mutually_exclusive_even_for_create(service):
    with pytest.raises(SystemExit):
        _parse("--create", "--" + service + "-ip", "192.0.2.11", "--" + service + "-probe-ips", "192.0.2.11")


@pytest.mark.parametrize("service", ["controller", "coordinator"])
@pytest.mark.parametrize("sources", ["cli_both", "cli_direct_json_probe", "cli_probe_json_probe"])
def test_probe_inputs_reject_multiple_sources_even_with_identical_addresses(service, sources):
    config = _probe_config(service) if "json" in sources else _probe_config()
    args = {}
    if sources != "cli_probe_json_probe":
        args[service + "_ip"] = "192.0.2.11"
    if sources != "cli_direct_json_probe":
        args[service + "_probe_ips"] = "192.0.2.11"
    with pytest.raises(ValueError, match="cannot be combined|conflicts with JSON"):
        D.resolve_probe_inputs(config, **args)


@pytest.mark.parametrize("value", ["", ",", "192.0.2.11,"])
def test_explicit_empty_cli_candidates_never_fall_back(value):
    with pytest.raises(ValueError, match="nonempty"):
        D.resolve_probe_inputs(_probe_config(), controller_probe_ips=value)


def test_cli_candidates_reach_only_generated_config_and_forward_to_inner_command(tmp_path):
    config = _probe_config()
    original = json.dumps(config)
    source = tmp_path / "user_config.json"
    source.write_text(original, encoding="utf-8")
    (tmp_path / "env.json").write_text("{}", encoding="utf-8")
    args = _parse(
        "--config_dir",
        str(tmp_path),
        "--controller-probe-ips",
        "192.0.2.11,192.0.2.12",
        "--coordinator-probe-ips",
        "192.0.2.21",
    )
    resolved, probe_ips = docker_deploy._resolve_probe_inputs(args, config)
    assert probe_ips == {"controller": ["192.0.2.11", "192.0.2.12"], "coordinator": ["192.0.2.21"]}
    assert json.dumps(config) == original
    inner = shlex.split(docker_deploy.build_in_place_inner_command(args, str(DEPLOYER_ROOT)))
    assert inner[inner.index("--controller-probe-ips") + 1] == "192.0.2.11,192.0.2.12"
    assert inner[inner.index("--coordinator-probe-ips") + 1] == "192.0.2.21"
    destination = tmp_path / "configmap"

    def copy_and_override(_deployer, directory, source_file, _env_file, *, before_render):
        Path(directory).mkdir()
        copied = Path(directory) / "user_config.json"
        shutil.copyfile(source_file, copied)
        shutil.copyfile(tmp_path / "env.json", Path(directory) / "env.json")
        before_render(copied)

    with patch.object(D, "prepare_rendered_local_configmap", side_effect=copy_and_override):
        D.prepare_configmap(
            str(DEPLOYER_ROOT),
            str(destination),
            str(source),
            "unused-env.json",
            discovery_config=resolved["motor_deploy_config"]["service_discovery_config"],
            render_host="192.0.2.30",
            container_name="motor-ha",
        )
    assert source.read_text(encoding="utf-8") == original
    environment = json.loads((destination / "env.json").read_text(encoding="utf-8"))
    assert environment["motor_common_env"]["COMPUTE_UNIT_LOG_SUBPATH"] == "motor-ha"
    copied = json.loads((destination / "user_config.json").read_text(encoding="utf-8"))
    assert copied["motor_coordinator_config"]["render_config"]["endpoint"]["host"] == "192.0.2.30"
    assert D.configured_probe_ips(copied) == {
        "controller": ["192.0.2.11", "192.0.2.12"],
        "coordinator": ["192.0.2.21"],
    }


def test_start_entry_merges_cli_candidates_before_identity_and_configmap_render(tmp_path):
    source = tmp_path / "user_config.json"
    original = json.dumps(_probe_config())
    source.write_text(original, encoding="utf-8")
    (tmp_path / "env.json").write_text("{}", encoding="utf-8")
    args = _parse(
        "--start",
        "--config_dir",
        str(tmp_path),
        "--role",
        "coordinator,controller",
        "--pod-ip",
        "192.0.2.10",
        "--nic-name",
        "eth0",
        "--controller-probe-ips",
        "192.0.2.11",
        "--coordinator-probe-ips",
        "192.0.2.21",
    )
    with (
        patch.object(docker_deploy, "default_in_place_workspace", return_value=str(tmp_path / "workspace")),
        patch.object(docker_deploy, "preflight", return_value=True),
        patch.object(D, "ip_from_nic", return_value="192.0.2.10"),
        patch.object(D, "prepare_configmap") as render_config,
        patch.object(D, "render_start_motor_sh", return_value="#!/bin/bash\n"),
    ):
        params, _workspace, identity = docker_deploy._prepare_and_render(args, str(DEPLOYER_ROOT))
    assert identity.controller_ip == identity.coordinator_ip == ""
    assert render_config.call_args.kwargs["discovery_config"]["probe_ips"] == params.probe_ips
    assert params.probe_ips == {"controller": ["192.0.2.11"], "coordinator": ["192.0.2.21"]}
    assert source.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("service", ["controller", "coordinator"])
def test_generated_engine_and_kv_commands_do_not_conflict_with_json_candidates(service):
    config = _probe_config(service)
    config["motor_deploy_config"]["deploy_mode"] = "pd_separation"
    config["kv_cache_store_config"] = {"enabled": True}
    text = docker_commands.render(config, "/config", "/docker_deploy.py")
    assert "motor-kvs" in text
    assert "--" + service + "-ip" not in text
    other = "coordinator" if service == "controller" else "controller"
    assert "--" + other + "-ip" in text


@pytest.mark.parametrize("in_container", [False, True])
def test_probe_commands_preserve_conductor_address_without_fixed_control_targets(in_container):
    config = _probe_config("controller", "coordinator")
    config["motor_deploy_config"]["deploy_mode"] = "pd_separation"
    config["kv_conductor_config"] = {"http_server_port": 13333}
    config["motor_coordinator_config"]["scheduler_config"] = {"prefill_scheduler_type": "kv_cache_affinity"}
    text = docker_commands.render(config, "/config", "/docker_deploy.py", in_container=in_container)
    assert "--controller-ip" not in text
    assert "--coordinator-ip" not in text
    assert "--kv-conductor-ip" in text
    assert ("--role kv_conductor" in text) is in_container


@pytest.mark.parametrize("source", ["cli", "json", "direct"])
def test_auto_conductor_sidecar_preserves_probe_sources_and_direct_defaults(tmp_path, source):
    services = ("controller", "coordinator")
    config = _probe_config(*services) if source == "json" else _probe_config()
    config["motor_deploy_config"]["deploy_mode"] = "pd_separation"
    config["kv_conductor_config"] = {"http_server_port": 13333}
    original = json.dumps(config)
    config_path = tmp_path / "user_config.json"
    config_path.write_text(original, encoding="utf-8")
    (tmp_path / "env.json").write_text("{}", encoding="utf-8")
    flags = []
    if source == "cli":
        for service in services:
            flags += [f"--{service}-probe-ips", "192.0.2.11"]
    args = _parse(
        "--config_dir",
        str(tmp_path),
        "--role",
        "coordinator,controller",
        "--container-name",
        "motor-controls",
        "--pod-ip",
        "192.0.2.10",
        "--nic-name",
        "eth0",
        *flags,
    )

    with patch.object(D, "ip_from_nic", return_value="192.0.2.10"):
        argv = docker_deploy._build_kv_conductor_run_argv(args, str(DEPLOYER_ROOT))
    inner = shlex.split(argv[-1])
    sidecar = _parse(*inner[2:])
    _, probe_ips = docker_deploy._resolve_probe_inputs(sidecar, config)

    assert argv[argv.index("--name") + 1] == D.docker_kv_conductor_container_name()
    assert sidecar.role == D.ROLE_KV_CONDUCTOR and sidecar.start
    assert sidecar.pod_ip == "192.0.2.10"
    for service in services:
        if source == "direct":
            assert getattr(sidecar, f"{service}_ip") == "192.0.2.10"
            assert service not in probe_ips
        else:
            assert getattr(sidecar, f"{service}_ip") is None
            assert probe_ips[service] == ["192.0.2.11"]
        assert (f"--{service}-probe-ips" in inner) is (source == "cli")
    assert config_path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("hardware_type", "protocol", "devices", "role", "kv_config", "provider_lock"),
    [
        ("Ascend950", "uboe:device", "2,7", "prefill", {"local_service_mode": "standalone"}, True),
        ("Ascend950", "ub_ctp:device", "2,7", "prefill", {"local_service_mode": "inprocess"}, False),
        (
            "Ascend950",
            "roce:device",
            "2,7",
            "decode",
            {"backend": "mooncake", "local_service_mode": "standalone"},
            False,
        ),
        ("Ascend950-Pod16", "ub_rtp:device", "8,15", "decode", {"local_service_mode": "standalone"}, True),
        ("Ascend950-Pod16", "ub_rtp:device", "8,15", "decode", {}, False),
    ],
)
@pytest.mark.parametrize("start_service", [False, True])
def test_a5_docker_create_maps_only_selected_npus(
    tmp_path, hardware_type, protocol, devices, role, kv_config, provider_lock, start_service
):
    user_path = tmp_path / "user.json"
    user_path.write_text(json.dumps({C.KV_CACHE_STORE_CONFIG: kv_config}), encoding="utf-8")
    env_path = tmp_path / "env.json"
    env_path.write_text(
        json.dumps(
            {
                "motor_engine_prefill_env": {
                    "ASCEND_GLOBAL_RESOURCE_CONFIG": json.dumps({"comm_resource_config.protocol_desc": [protocol]}),
                }
            }
        ),
        encoding="utf-8",
    )
    args = SimpleNamespace(config_dir=None, user_config_path=None, env_config_path=None, role=role, devices=devices)
    with (
        patch.object(
            docker_deploy,
            "resolve_enter_env",
            return_value={"NAME": "motor-a5", "IMAGE": "img", "EXAMPLES": str(tmp_path), "WEIGHT": ""},
        ),
        patch.object(docker_deploy, "resolve_config_paths", return_value=(str(user_path), str(env_path))),
        patch.object(docker_deploy, "_validate_host_create"),
        patch.object(docker_deploy, "_validate_one_click_identity"),
        patch.object(D, "require_pod_ip_and_nic"),
        patch.object(D, "validate_attached_npu_count"),
        patch.object(docker_deploy, "_hardware_type_from_args", return_value=hardware_type),
        patch.object(docker_deploy, "_dshm_size_from_args", return_value=None),
        patch.object(docker_deploy, "_require_host_binds"),
        patch.object(docker_deploy, "_require_a5_host_devices") as validate_devices,
        patch.object(docker_deploy, "_replace_occupied_host_containers"),
        patch.object(docker_deploy, "_ensure_kv_conductor_sidecar_on_host", return_value=(0, None)),
        patch.object(docker_deploy, "_ensure_render_sidecar_on_host", return_value=(0, None)),
        patch.object(docker_deploy, "build_in_place_inner_command", return_value="run-test"),
        patch.object(os, "execvpe") as execute,
    ):
        docker_deploy._run_enter(args, str(DEPLOYER_ROOT), start_service=start_service)

    validate_devices.assert_called_once()
    command = execute.call_args.args[1][2]
    path = "/run/mindie-motor/memcache"
    assert command.count(f"-v {path}:{path}") == int(provider_lock)
    assert "--privileged" not in command
    assert "--net=host" in command
    assert "--device /dev/ummu" in command
    assert "--device /dev/uburma" in command
    assert f"-e ASCEND_VISIBLE_DEVICES={devices}" in command
    assert f"-e {C.A5_DOCKER_PHYSICAL_IDS_ENV}={devices}" in command
    mapped_ids = [
        card_id
        for line in command.splitlines()
        if (card_id := docker_deploy._enter_davinci_id(line.strip().rstrip("\\").strip())) is not None
    ]
    assert mapped_ids == [int(card_id) for card_id in devices.split(",")]


def test_a5_docker_start_converts_selected_physical_cards_to_container_indices(monkeypatch):
    monkeypatch.setenv(C.A5_DOCKER_PHYSICAL_IDS_ENV, "2,4,7")
    assert D._device_env_lines("7,2") == [
        'export ASCEND_VISIBLE_DEVICES="7,2"',
        'export ASCEND_RT_VISIBLE_DEVICES="0,2"',
        'export MOTOR_START_DEVICES="7,2"',
    ]
    with pytest.raises(ValueError, match="must be a subset"):
        D._device_env_lines("2,3")


def test_a5_device_preflight_rejects_missing_and_regular_files():
    template = "\n".join(f"--device=/dev/{name}" for name in ("davinci3", "davinci_manager", "ummu", "uburma"))
    host_modes = {"/dev/davinci3": stat.S_IFCHR, "/dev/davinci_manager": stat.S_IFREG, "/dev/ummu": stat.S_IFDIR}

    def device_stat(path):
        if path not in host_modes:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_mode=host_modes[path])

    with patch.object(docker_deploy, "os", SimpleNamespace(stat=device_stat)):
        with pytest.raises(ValueError, match=r"/dev/davinci_manager, /dev/uburma"):
            docker_deploy._require_a5_host_devices(template)


class DockerDeployTests(unittest.TestCase):
    def test_host_ipc_config_and_shared_memory_options(self):
        self.assertFalse(host_ipc_enabled({}))
        for value in (0, "0", False, "false", 1, "1", True, "true"):
            enabled = str(value).lower() in {"1", "true"}
            self.assertEqual(host_ipc_enabled({"motor_common_env": {"MOTOR_ENABLE_IPC_HOST": value}}), enabled)
            for template in (C.ENTER_DOCKER_RUN_A2, C.ENTER_DOCKER_RUN_A3, C.ENTER_DOCKER_RUN_A5):
                command = docker_deploy.apply_enter_shm(template, "32Gi", ipc_host=enabled)
                self.assertEqual("--ipc=host" in command, enabled)
                self.assertEqual("--shm-size=32g" in command, not enabled)
                if enabled:
                    self.assertNotIn("--shm-size", command)
        self.assertEqual(docker_deploy.apply_enter_shm(C.ENTER_DOCKER_RUN_A3, None), C.ENTER_DOCKER_RUN_A3)
        for value in (None, "host", "yes", 2):
            with self.assertRaisesRegex(ValueError, "MOTOR_ENABLE_IPC_HOST"):
                host_ipc_enabled({"motor_common_env": {"MOTOR_ENABLE_IPC_HOST": value}})

    def test_create_reads_host_ipc_from_selected_env_json(self):
        with tempfile.TemporaryDirectory() as directory:
            config_dir = Path(directory)
            (config_dir / "user_config.json").write_text(json.dumps(_pd_config()), encoding="utf-8")
            args = type(
                "Args",
                (),
                {
                    "config_dir": directory,
                    "user_config_path": None,
                    "env_config_path": None,
                    "role": "prefill",
                    "devices": None,
                },
            )()
            for enabled in (0, 1):
                (config_dir / "env.json").write_text(
                    json.dumps({"motor_common_env": {"MOTOR_ENABLE_IPC_HOST": enabled}}), encoding="utf-8"
                )
                with (
                    patch.object(
                        docker_deploy,
                        "resolve_enter_env",
                        return_value={
                            "NAME": "test",
                            "IMAGE": "img",
                            "EXAMPLES": directory,
                            "WEIGHT": "/w",
                        },
                    ),
                    patch.object(docker_deploy, "_validate_host_create"),
                    patch.object(docker_deploy, "_replace_occupied_host_containers"),
                    patch.object(docker_deploy, "_hardware_type_from_args", return_value="800I_A3"),
                    patch.object(docker_deploy, "_dshm_size_from_args", return_value="32Gi"),
                    patch.object(D, "validate_attached_npu_count"),
                    patch.object(docker_deploy, "_require_host_binds"),
                    patch.object(docker_deploy, "_ensure_render_sidecar_on_host", return_value=(0, None)),
                    patch.object(os, "execvpe") as execute,
                ):
                    docker_deploy._run_enter(args, str(DEPLOYER_ROOT))
                command = execute.call_args.args[1][2]
                self.assertEqual("--ipc=host" in command, bool(enabled))
                self.assertEqual("--shm-size=32g" in command, not enabled)

    def test_import_without_yaml(self):
        script = (
            "import sys\n"
            "sys.modules['yaml'] = None\n"
            f"sys.path.insert(0, {str(DEPLOYER_ROOT)!r})\n"
            "import docker_deploy\n"
            "import lib.docker_utils\n"
            "assert 'lib.utils' not in sys.modules\n"
        )
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cli_create_start_and_roles(self):
        created = _parse("--config_dir", "/mnt/motor", "--container-name", "motor-ctrl", "--create")
        self.assertTrue(created.create)
        self.assertFalse(created.start)

        started = _parse(
            "--config_dir",
            "/mnt/motor",
            "--role",
            "prefill",
            "--instance-name",
            "p0",
            "--start",
            "--pod-ip",
            "10.0.0.1",
            "--nic-name",
            "eth0",
        )
        self.assertTrue(started.start)
        self.assertEqual(started.job_name, "p0")
        self.assertEqual(
            _parse("--config_dir", "/mnt/motor", "--role", "coordinator,controller").role, "coordinator_controller"
        )
        self.assertEqual(_parse("--config_dir", "/mnt/motor", "--role", "render").role, "render")
        self.assertEqual(_parse("--config_dir", "/mnt/motor", "--role", "kv_conductor").role, "kv_conductor")
        self.assertEqual(
            _parse("--config_dir", "/mnt/motor", "--kv-conductor-ip", "10.0.0.1").kv_conductor_ip, "10.0.0.1"
        )

        with patch.object(sys, "stderr"):
            with self.assertRaises(SystemExit):
                _parse("--config_dir", "/mnt/motor", "--role", "coordinator,controller,prefill", "--start")

    def test_templates_and_devices(self):
        a2, ctrl = C.ENTER_DOCKER_RUN_A2, C.ENTER_DOCKER_RUN_CTRL
        a3, a5_pod16 = C.ENTER_DOCKER_RUN_A3, C.ENTER_DOCKER_RUN_A5_POD16
        self.assertIn("--device /dev/davinci7", a2)
        self.assertNotIn("--device", ctrl)
        self.assertIs(docker_deploy.enter_docker_run_template("prefill", "800I_A2"), a2)
        self.assertIs(docker_deploy.enter_docker_run_template("coordinator_controller", "800I_A2"), ctrl)
        self.assertIs(docker_deploy.enter_docker_run_template("kv_conductor", "800I_A2"), ctrl)
        self.assertIs(docker_deploy.enter_docker_run_template("render", "800I_A2"), ctrl)
        # Render is no-NPU even on 16-card A5-Pod16; engine roles must not fall through to A3.
        self.assertIs(docker_deploy.enter_docker_run_template("render", "Ascend950-Pod16"), ctrl)
        self.assertIs(docker_deploy.enter_docker_run_template("prefill", "Ascend950-Pod16"), a5_pod16)
        self.assertIs(docker_deploy.enter_docker_run_template("prefill", "800I_A3"), a3)
        filtered = docker_deploy.apply_enter_devices(a2, "0,3", attach_npu=True)
        self.assertIn("--device /dev/davinci0", filtered)
        self.assertNotIn("--device /dev/davinci1", filtered)

    def test_one_click_refuses_existing_name(self):
        command = docker_deploy.attach_one_click_command(
            C.ENTER_DOCKER_RUN_A2, "python3 /opt/examples/deployer/docker_deploy.py --start"
        )
        self.assertIn("--start", command)
        self.assertIn("exec bash", command)
        args = type(
            "A",
            (),
            {
                "config_dir": "/mnt/motor",
                "container_name": "motor-p0",
                "role": None,
                "devices": None,
                "pod_ip": "10.0.0.8",
                "nic_name": "eth0",
            },
        )()
        with (
            patch.object(
                docker_deploy,
                "resolve_enter_env",
                return_value={"NAME": "motor-p0", "IMAGE": "img", "WEIGHT": "/w", "EXAMPLES": "/e"},
            ),
            patch.object(D, "docker_available", return_value=True),
            patch.object(D, "image_exists", return_value=True),
            patch.object(D, "container_exists", return_value=True),
            patch.object(docker_deploy, "_hardware_type_from_args", return_value="800I_A2"),
            patch.object(docker_deploy, "enter_docker_run_template", return_value=C.ENTER_DOCKER_RUN_CTRL),
            patch.object(docker_deploy, "_dshm_size_from_args", return_value=None),
            patch.object(docker_deploy, "apply_enter_devices", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "insert_create_binds", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "apply_enter_weight", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "apply_enter_shm", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "_require_host_binds"),
            patch.object(docker_deploy, "_occupied_host_containers", return_value=["motor-p0"]),
            patch.object(sys.stdin, "isatty", return_value=False),
            patch.object(D, "remove_container") as remove,
            patch.object(os, "execvpe") as execvpe,
            patch.object(docker_deploy, "_ensure_render_sidecar_on_host") as ensure_render,
        ):
            self.assertEqual(docker_deploy._run_enter(args, "/tmp/deployer"), 1)
        execvpe.assert_not_called()
        ensure_render.assert_not_called()
        remove.assert_not_called()

    def test_signal_services_only_kills_mocked_pids(self):
        leftover = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "vllm serve leftover"])
        unrelated = subprocess.Popen(["sleep", "30"])
        try:
            with (
                patch.object(in_place_run, "_in_docker", return_value=True),
                patch.object(in_place_run, "_iter_pids", return_value=[leftover.pid]),
            ):
                in_place_run._signal_services(signal.SIGKILL, {os.getpid(), os.getppid(), 1})
            leftover.wait(timeout=2)
            self.assertIsNotNone(leftover.returncode)
            self.assertIsNone(unrelated.poll())
        finally:
            for proc in (leftover, unrelated):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)

    def test_run_in_place_reaps_orphan_from_iter_pids(self):
        leftover = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "vllm serve leftover"])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                start = os.path.join(tmp, "start_motor.sh")
                log_path = os.path.join(tmp, "run.log")
                Path(start).write_text("#!/bin/bash\necho motor-ok\nexit 0\n", encoding="utf-8")
                os.chmod(start, 0o755)
                with (
                    patch.object(in_place_run, "_in_docker", return_value=True),
                    patch.object(in_place_run, "_iter_pids", return_value=[leftover.pid]),
                ):
                    rc = in_place_run.run_in_place(start, log_path, "restart-cmd")
                self.assertEqual(rc, 0)
            leftover.wait(timeout=2)
            self.assertIsNotNone(leftover.returncode)
        finally:
            if leftover.poll() is None:
                leftover.kill()
                leftover.wait(timeout=2)


def test_output_host_binds_are_created_but_data_is_not():
    """Output binds are safe to create; the input data path remains mandatory."""
    template = (
        "  -v /root/ascend/log:/root/ascend/log \\\n"
        "  -v /root/.cache:/root/.cache \\\n"
        "  -v /var/coredump:/var/coredump \\\n"
        "  -v /var/log:/var/log \\\n"
        "  -v /data:/data \\\n"
    )
    with (
        patch.object(docker_deploy.os, "makedirs") as make_dirs,
        patch.object(docker_deploy.os.path, "exists", return_value=True),
    ):
        docker_deploy._require_host_binds(template)
    assert [entry.args[0] for entry in make_dirs.call_args_list] == [
        "/root/ascend/log",
        "/root/.cache",
        "/var/coredump",
        "/var/log",
    ]
    assert all(entry.kwargs == {"exist_ok": True} for entry in make_dirs.call_args_list)


def test_output_host_bind_create_failure_is_reported():
    template = "  -v /var/coredump:/var/coredump \\\n"
    with patch.object(docker_deploy.os, "makedirs", side_effect=PermissionError("denied")):
        with pytest.raises(ValueError, match="Failed to create host bind directory /var/coredump"):
            docker_deploy._require_host_binds(template)


def test_driver_bind_falls_back_to_standard_driver_directory():
    with patch.object(docker_deploy.os.path, "isdir", side_effect=lambda path: path == "/usr/local/Ascend/driver"):
        command = docker_deploy.apply_driver_bind_fallback(C.ENTER_DOCKER_RUN_KVS)
    assert "-v /driver:/driver" not in command
    assert "-v /usr/local/Ascend/driver:/usr/local/Ascend/driver" in command


def test_driver_bind_is_kept_when_compatibility_directory_exists():
    with patch.object(docker_deploy.os.path, "isdir", return_value=True):
        command = docker_deploy.apply_driver_bind_fallback(C.ENTER_DOCKER_RUN_KVS)
    assert "-v /driver:/driver" in command


def test_driver_bind_fallback_does_not_hide_missing_driver():
    template = "  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver \\\n  -v /driver:/driver \\\n"
    with patch.object(docker_deploy.os.path, "isdir", return_value=False):
        command = docker_deploy.apply_driver_bind_fallback(template)
    assert "-v /driver:/driver" in command
    with patch.object(docker_deploy.os.path, "exists", return_value=False):
        with pytest.raises(ValueError, match="/driver"):
            docker_deploy._require_host_binds(command)


def _multi_pod_pd_config():
    """P: dp=2/tp=8 two containers; D: dp=8/tp=4 four containers."""
    return {
        "motor_deploy_config": {
            "p_instances_num": 1,
            "d_instances_num": 1,
            "single_p_instance_pod_num": 2,
            "single_d_instance_pod_num": 4,
            "p_pod_npu_num": 8,
            "d_pod_npu_num": 8,
            "image_name": "img",
            "hardware_type": "800I_A2",
        },
        "motor_controller_config": {},
        "motor_coordinator_config": {},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {
                "data_parallel_size": 2,
                "tensor_parallel_size": 8,
                "pipeline_parallel_size": 1,
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {
                "data_parallel_size": 8,
                "tensor_parallel_size": 4,
                "pipeline_parallel_size": 1,
            },
        },
    }


class DockerRenderLifecycleTests(unittest.TestCase):
    def test_coordinator_create_binds_docker_sock(self):
        args = type(
            "A",
            (),
            {
                "config_dir": "",
                "user_config_path": "",
                "env_config_path": "",
                "role": "coordinator",
            },
        )()
        paths = docker_deploy.extra_create_bind_paths(args, "/examples")
        self.assertIn(D.DOCKER_SOCK, paths)

    def test_prefill_create_binds_skips_docker_sock(self):
        args = type(
            "A",
            (),
            {
                "config_dir": "",
                "user_config_path": "",
                "env_config_path": "",
                "role": "prefill",
            },
        )()
        paths = docker_deploy.extra_create_bind_paths(args, "/examples")
        self.assertNotIn(D.DOCKER_SOCK, paths)

    def test_drop_duplicate_weight_mount_when_destination_exists(self):
        template = '  -v /data:/data \\\n  -v "$WEIGHT:$WEIGHT:ro" \\\n  "$IMAGE" bash\n'
        result = docker_deploy.drop_duplicate_bind_mounts(template, {"WEIGHT": "/data"})
        self.assertEqual(result.count("-v "), 1)
        self.assertIn("-v /data:/data", result)
        self.assertNotIn("WEIGHT", result)

    def test_keep_weight_mount_when_it_is_a_subdirectory(self):
        template = '  -v /data:/data \\\n  -v "$WEIGHT:$WEIGHT:ro" \\\n'
        result = docker_deploy.drop_duplicate_bind_mounts(template, {"WEIGHT": "/data/models"})
        self.assertEqual(result.count("-v "), 2)
        self.assertIn("$WEIGHT", result)

    def test_drop_duplicate_mount_ignores_trailing_slash(self):
        template = "  -v /data:/data \\\n  -v /data/:/data/:ro \\\n"
        result = docker_deploy.drop_duplicate_bind_mounts(template, {})
        self.assertEqual(result.count("-v "), 1)

    def test_decode_docker_log_frames_strips_headers(self):
        payload = b"hello\n"
        frame = bytes([1, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload
        self.assertEqual(D.decode_docker_log_frames(frame + frame), b"hello\nhello\n")
        self.assertEqual(D.decode_docker_log_frames(frame[:6]), b"")

    def test_render_log_follow_uses_docker_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "docker-render.log")
            follow = D.RenderLogFollow("motor-cc-vllm-render", path, "1710000000")

            class _Proc:
                def poll(self):
                    return 0

                def wait(self, timeout=None):
                    return 0

            with (
                patch.object(D, "docker_available", return_value=True),
                patch.object(D.subprocess, "Popen", return_value=_Proc()) as popen,
            ):
                follow.start()
                popen.assert_called_once()
                self.assertEqual(
                    popen.call_args.args[0],
                    ["docker", "logs", "-f", "--since", "1710000000", "motor-cc-vllm-render"],
                )
                follow.stop()
                follow.stop()
            self.assertTrue(os.path.isfile(path))

    def test_render_log_follow_records_missing_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "docker-render.log")
            follow = D.RenderLogFollow("motor-cc-vllm-render", path, "1710000000")
            with (
                patch.object(D, "docker_available", return_value=False),
                patch.object(os.path, "exists", return_value=False),
            ):
                follow.start()
                follow.stop()
            text = Path(path).read_text(encoding="utf-8")
        self.assertIn("not available", text)

    def test_restart_docker_render_sidecar_uses_cli(self):
        with (
            patch.object(D, "docker_available", return_value=True),
            patch.object(D, "container_exists", return_value=True),
            patch.object(D, "_docker") as docker,
        ):
            docker.return_value = subprocess.CompletedProcess(["docker"], 0, "", "")
            self.assertEqual(D.restart_docker_render_sidecar("motor-cc"), "motor-cc-vllm-render")
        docker.assert_called_once_with("restart", "-t", "5", "motor-cc-vllm-render")

    def test_stop_docker_render_sidecar_uses_cli(self):
        with (
            patch.object(D, "docker_available", return_value=True),
            patch.object(D, "container_exists", return_value=True),
            patch.object(D, "_docker") as docker,
        ):
            docker.return_value = subprocess.CompletedProcess(["docker"], 0, "", "")
            D.stop_docker_render_sidecar("motor-cc")
        docker.assert_called_once_with("stop", "-t", "5", "motor-cc-vllm-render")

    def test_restart_docker_render_sidecar_missing_container(self):
        with (
            patch.object(D, "docker_available", return_value=True),
            patch.object(D, "container_exists", return_value=False),
        ):
            with self.assertRaisesRegex(ValueError, "not found"):
                D.restart_docker_render_sidecar("motor-cc")

    def test_restart_docker_render_sidecar_uses_unix_api(self):
        with (
            patch.object(D, "docker_available", return_value=False),
            patch.object(D, "_render_container_present", return_value=True),
            patch.object(os.path, "exists", return_value=True),
            patch.object(D, "_docker_http", return_value=(204, b"")) as http,
        ):
            D.restart_docker_render_sidecar("motor-cc")
        method, path = http.call_args.args[:2]
        self.assertEqual(method, "POST")
        self.assertIn("motor-cc-vllm-render", path)
        self.assertIn("/restart", path)

    def test_remove_docker_render_sidecar_uses_cli(self):
        with (
            patch.object(D, "docker_available", return_value=True),
            patch.object(D, "container_exists", return_value=True),
            patch.object(D, "_docker") as docker,
        ):
            docker.return_value = subprocess.CompletedProcess(["docker"], 0, "", "")
            D.remove_docker_render_sidecar("motor-cc")
        docker.assert_called_once_with("rm", "-f", "motor-cc-vllm-render")

    def test_attach_render_create_rollback_only_if_main_missing(self):
        wrapped = docker_deploy.attach_render_create_rollback(
            'docker run -it --name "$NAME" "$IMAGE" bash\n',
            "motor-cc",
            "motor-cc-vllm-render",
        )
        self.assertIn("docker inspect motor-cc", wrapped)
        self.assertIn("docker rm -f motor-cc-vllm-render", wrapped)
        self.assertIn("docker_run_status", wrapped)

    def test_run_enter_skips_main_when_render_create_fails(self):
        args = type(
            "A",
            (),
            {
                "config_dir": "/mnt/motor",
                "user_config_path": None,
                "env_config_path": None,
                "container_name": "motor-cc",
                "role": "coordinator",
                "devices": None,
                "pod_ip": "10.0.0.8",
                "nic_name": "eth0",
            },
        )()
        with (
            patch.object(
                docker_deploy,
                "resolve_enter_env",
                return_value={"NAME": "motor-cc", "IMAGE": "img", "WEIGHT": "/w", "EXAMPLES": "/e"},
            ),
            patch.object(D, "docker_available", return_value=True),
            patch.object(D, "container_exists", return_value=False),
            patch.object(D, "image_exists", return_value=True),
            patch.object(docker_deploy, "_hardware_type_from_args", return_value="800I_A2"),
            patch.object(docker_deploy, "enter_docker_run_template", return_value=C.ENTER_DOCKER_RUN_CTRL),
            patch.object(docker_deploy, "_dshm_size_from_args", return_value=None),
            patch.object(docker_deploy, "apply_enter_devices", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "insert_create_binds", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "apply_enter_weight", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "apply_enter_shm", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "_require_host_binds"),
            patch.object(docker_deploy, "_ensure_kv_conductor_sidecar_on_host", return_value=(0, None)),
            patch.object(docker_deploy, "_ensure_render_sidecar_on_host", return_value=(1, None)),
            patch.object(os, "execvpe") as execvpe,
            patch.object(D, "remove_docker_render_sidecar") as remove_render,
        ):
            self.assertEqual(docker_deploy._run_enter(args, "/tmp/deployer", start_service=False), 1)
        execvpe.assert_not_called()
        remove_render.assert_not_called()

    def test_run_enter_removes_render_if_exec_fails(self):
        args = type(
            "A",
            (),
            {
                "config_dir": "/mnt/motor",
                "user_config_path": None,
                "env_config_path": None,
                "container_name": "motor-cc",
                "role": "coordinator",
                "devices": None,
                "pod_ip": "10.0.0.8",
                "nic_name": "eth0",
            },
        )()
        with (
            patch.object(
                docker_deploy,
                "resolve_enter_env",
                return_value={"NAME": "motor-cc", "IMAGE": "img", "WEIGHT": "/w", "EXAMPLES": "/e"},
            ),
            patch.object(D, "docker_available", return_value=True),
            patch.object(D, "container_exists", return_value=False),
            patch.object(D, "image_exists", return_value=True),
            patch.object(docker_deploy, "_hardware_type_from_args", return_value="800I_A2"),
            patch.object(docker_deploy, "enter_docker_run_template", return_value=C.ENTER_DOCKER_RUN_CTRL),
            patch.object(docker_deploy, "_dshm_size_from_args", return_value=None),
            patch.object(docker_deploy, "apply_enter_devices", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "insert_create_binds", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "apply_enter_weight", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "apply_enter_shm", side_effect=lambda t, *_a, **_k: t),
            patch.object(docker_deploy, "resolve_config_paths", return_value=("user.json", "env.json")),
            patch.object(docker_deploy, "read_json", return_value={}),
            patch.object(docker_deploy, "_require_host_binds"),
            patch.object(docker_deploy, "_ensure_kv_conductor_sidecar_on_host", return_value=(0, None)),
            patch.object(
                docker_deploy,
                "_ensure_render_sidecar_on_host",
                return_value=(0, "motor-cc-vllm-render"),
            ),
            patch.object(docker_deploy, "attach_render_create_rollback", side_effect=lambda cmd, *_a: cmd),
            patch.object(os, "execvpe", side_effect=OSError("exec failed")),
            patch.object(D, "remove_docker_render_sidecar") as remove_render,
        ):
            self.assertEqual(docker_deploy._run_enter(args, "/tmp/deployer", start_service=False), 1)
        remove_render.assert_called_once_with("motor-cc")

    def test_run_in_place_calls_on_stop(self):
        called: list[int] = []
        with tempfile.TemporaryDirectory() as tmp:
            start = os.path.join(tmp, "start_motor.sh")
            log_path = os.path.join(tmp, "run.log")
            Path(start).write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
            os.chmod(start, 0o755)
            with patch.object(in_place_run, "_in_docker", return_value=False):
                rc = in_place_run.run_in_place(
                    start,
                    log_path,
                    "restart-cmd",
                    on_stop=lambda: called.append(1),
                )
            self.assertEqual(rc, 0)
        self.assertEqual(called, [1])


def _affinity_pd_config(*, conductor=True, affinity=True, single=False, store=False):
    cfg = _pd_config()
    cfg["motor_deploy_config"]["deploy_mode"] = "single_container" if single else "infer_service_set"
    if affinity:
        cfg["motor_coordinator_config"]["scheduler_config"] = {"prefill_scheduler_type": "kv_cache_affinity"}
    if conductor:
        cfg["kv_conductor_config"] = {"http_server_port": 13333}
    if store:
        cfg["kv_cache_store_config"] = {"port": 50088}
    return cfg


class DockerKvConductorTests(unittest.TestCase):
    def test_role_is_underscore_and_singleton(self):
        self.assertEqual(D.ROLE_KV_CONDUCTOR, "kv_conductor")
        self.assertIn("kv_conductor", D.DOCKER_MULTI_ROLES)
        self.assertNotEqual(D.ROLE_KV_CONDUCTOR, C.ROLE_KV_CONDUCTOR)
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            D.normalize_docker_role("kv_conductor,coordinator")
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            D.normalize_docker_role("kv_conductor,kv_store")

    def test_validate_fail_closed_without_conductor(self):
        with self.assertRaisesRegex(ValueError, "http_server_port"):
            D.validate_docker_kv_conductor(_affinity_pd_config(conductor=False, affinity=True))

    def test_validate_accepts_single_container(self):
        D.validate_docker_kv_conductor(_affinity_pd_config(single=True))
        with self.assertLogs("lib.docker_utils", level="WARNING") as captured:
            D.validate_docker_kv_conductor(_affinity_pd_config(conductor=True, affinity=False, single=True))
        self.assertTrue(any("kv_cache_affinity" in line for line in captured.output))

    def test_validate_warns_when_scheduler_is_not_affinity(self):
        with self.assertLogs("lib.docker_utils", level="WARNING") as captured:
            D.validate_docker_kv_conductor(_affinity_pd_config(affinity=False))
        self.assertTrue(any("kv_cache_affinity" in line for line in captured.output))

    def test_validate_accepts_multi_container_affinity(self):
        D.validate_docker_kv_conductor(_affinity_pd_config())
        self.assertTrue(docker_deploy._validate_topology(_affinity_pd_config()))

    def test_derive_params_reads_conductor_port(self):
        params = D.derive_params(_affinity_pd_config(), probe_ips={})
        self.assertTrue(params.kv_conductor_enabled)
        self.assertEqual(params.kv_conductor_port, 13333)
        disabled = D.derive_params(_pd_config(), probe_ips={})
        self.assertFalse(disabled.kv_conductor_enabled)

    def test_identity_defaults_conductor_ip_from_coordinator(self):
        with patch.object(D, "ip_from_nic", return_value="10.0.0.2"):
            kvc = D.resolve_runtime_identity(
                {},
                role="kv_conductor",
                job_name=None,
                pod_ip="10.0.0.2",
                coordinator_ip="10.0.0.1",
                controller_ip="10.0.0.1",
                kv_store_ip=None,
                kv_store_enabled=False,
                nic_name="eth0",
                kv_conductor_enabled=True,
            )
            self.assertEqual(kvc.role, "kv_conductor")
            self.assertEqual(kvc.kv_conductor_ip, "10.0.0.2")
            self.assertFalse(kvc.attach_npu)
            prefill = D.resolve_runtime_identity(
                {},
                role="prefill",
                job_name="p0",
                pod_ip="10.0.0.2",
                coordinator_ip="10.0.0.1",
                controller_ip="10.0.0.1",
                kv_store_ip=None,
                kv_store_enabled=False,
                nic_name="eth0",
                kv_conductor_enabled=True,
            )
            self.assertEqual(prefill.kv_conductor_ip, "10.0.0.1")
            explicit = D.resolve_runtime_identity(
                {},
                role="prefill",
                job_name="p0",
                pod_ip="10.0.0.2",
                coordinator_ip="10.0.0.1",
                controller_ip="10.0.0.1",
                kv_store_ip=None,
                kv_store_enabled=False,
                nic_name="eth0",
                kv_conductor_ip="10.0.0.9",
                kv_conductor_enabled=True,
            )
            self.assertEqual(explicit.kv_conductor_ip, "10.0.0.9")
            with self.assertRaisesRegex(ValueError, "http_server_port is missing"):
                D.resolve_runtime_identity(
                    {},
                    role="prefill",
                    job_name="p0",
                    pod_ip="10.0.0.2",
                    coordinator_ip="10.0.0.1",
                    controller_ip="10.0.0.1",
                    kv_store_ip=None,
                    kv_store_enabled=False,
                    nic_name="eth0",
                    kv_conductor_ip="10.0.0.1",
                    kv_conductor_enabled=False,
                )

    def test_start_script_exports_conductor_service(self):
        params = D.derive_params(_affinity_pd_config(), probe_ips={})
        identity = D.DockerRuntimeIdentity(
            role="kv_conductor",
            job_name="",
            pod_ip="10.0.0.2",
            coordinator_ip="10.0.0.1",
            controller_ip="10.0.0.1",
            kv_store_ip="",
            host_network=True,
            attach_npu=False,
            kv_conductor_ip="10.0.0.2",
            nic_name="eth0",
        )
        with patch.object(D, "ip_from_nic", return_value="10.0.0.2"):
            script = D.render_start_motor_sh(params, "/ws/kvc/configmap", identity=identity)
            prefill = D.render_start_motor_sh(
                params,
                "/ws/p0/configmap",
                identity=D.DockerRuntimeIdentity(
                    role="prefill",
                    job_name="p0",
                    pod_ip="10.0.0.2",
                    coordinator_ip="10.0.0.1",
                    controller_ip="10.0.0.1",
                    kv_store_ip="",
                    host_network=True,
                    attach_npu=True,
                    kv_conductor_ip="10.0.0.2",
                    nic_name="eth0",
                ),
            )
        self.assertIn("export ROLE=kv_conductor", script)
        self.assertIn('export KV_CONDUCTOR_SERVICE="10.0.0.2"', script)
        self.assertIn('export KV_CONDUCTOR_PORT="13333"', script)
        self.assertIn('export KV_CONDUCTOR_SERVICE="10.0.0.2"', prefill)
        self.assertNotIn("KV_CONDUCTOR_PORT", prefill)

    def test_single_container_start_script_exports_conductor(self):
        params = D.derive_params(_affinity_pd_config(single=True), probe_ips={})
        with patch.object(D, "ip_from_nic", return_value="10.0.0.8"):
            script = D.render_start_motor_sh(
                params,
                "/ws/single/configmap",
                pod_ip="10.0.0.8",
                nic_name="eth0",
            )
        self.assertIn("export ROLE=SINGLE_CONTAINER", script)
        self.assertIn('export KV_CONDUCTOR_SERVICE="10.0.0.8"', script)
        self.assertIn('export KV_CONDUCTOR_PORT="13333"', script)
        self.assertIn('export POD_IP="10.0.0.8"', script)

    def test_single_container_start_script_points_pool_at_pod_ip(self):
        params = D.derive_params(_affinity_pd_config(single=True, store=True), probe_ips={})
        with patch.object(D, "ip_from_nic", return_value="10.0.0.8"):
            script = D.render_start_motor_sh(
                params,
                "/ws/single/configmap",
                pod_ip="10.0.0.8",
                nic_name="eth0",
            )
        self.assertIn('export KVS_MASTER_SERVICE="10.0.0.8"', script)
        self.assertNotIn("mindie-motor-kvs-master", script)
        self.assertIn('export KV_CONDUCTOR_SERVICE="10.0.0.8"', script)
        self.assertIn('export KV_STORE_BACKEND="memcache"', script)

        shell = (
            Path(D.__file__)
            .resolve()
            .parents[1]
            .joinpath("startup", "roles", "all_combine_in_single_container.sh")
            .read_text(encoding="utf-8")
        )
        master_at = shell.index('export KVS_MASTER_SERVICE="$POD_IP"')
        coordinator_at = shell.index("motor.coordinator.main")
        self.assertLess(master_at, coordinator_at)

        plain = D.derive_params(_pd_config(), probe_ips={})
        with patch.object(D, "ip_from_nic", return_value="10.0.0.8"):
            bare = D.render_start_motor_sh(
                plain,
                "/ws/single/configmap",
                pod_ip="10.0.0.8",
                nic_name="eth0",
            )
        self.assertNotIn("KV_CONDUCTOR_SERVICE", bare)
        self.assertNotIn("KV_CONDUCTOR_PORT", bare)

    def test_ports_include_conductor(self):
        cfg = _affinity_pd_config()
        params = D.derive_params(cfg, probe_ips={})
        identity = D.DockerRuntimeIdentity(
            role="kv_conductor",
            job_name="",
            pod_ip="10.0.0.2",
            coordinator_ip="10.0.0.1",
            controller_ip="10.0.0.1",
            kv_store_ip="",
            host_network=True,
            attach_npu=False,
            kv_conductor_ip="10.0.0.2",
        )
        ports = dict(docker_deploy._ports_to_check(cfg, params, identity, in_place=True))
        self.assertEqual(ports["kv-conductor"], 13333)

    def test_single_container_ports_include_conductor(self):
        cfg = _affinity_pd_config(single=True)
        params = D.derive_params(cfg, probe_ips={})
        ports = dict(docker_deploy._ports_to_check(cfg, params, None, in_place=True))
        self.assertEqual(ports["kv-conductor"], 13333)
        self.assertEqual(ports["render"], 8100)

        bare_cfg = _pd_config()
        bare_ports = dict(
            docker_deploy._ports_to_check(bare_cfg, D.derive_params(bare_cfg, probe_ips={}), None, in_place=True)
        )
        self.assertNotIn("kv-conductor", bare_ports)
        self.assertNotIn("render", bare_ports)

    def test_single_container_start_script_exports_render(self):
        params = D.derive_params(_affinity_pd_config(single=True), probe_ips={})
        self.assertTrue(params.render_enabled)
        self.assertEqual(params.render_port, 8100)
        with patch.object(D, "ip_from_nic", return_value="10.0.0.8"):
            script = D.render_start_motor_sh(
                params,
                "/ws/single/configmap",
                pod_ip="10.0.0.8",
                nic_name="eth0",
                deployer_dir="/ws/deployer",
            )
        self.assertIn('export RENDER_PORT="8100"', script)
        self.assertIn(f'export MOTOR_DEPLOYER_DIR="{os.path.abspath("/ws/deployer")}"', script)

        disabled = _affinity_pd_config(single=True)
        disabled["motor_coordinator_config"]["render_config"] = {"enable": False}
        off = D.derive_params(disabled, probe_ips={})
        self.assertFalse(off.render_enabled)
        with patch.object(D, "ip_from_nic", return_value="10.0.0.8"):
            bare = D.render_start_motor_sh(
                off,
                "/ws/single/configmap",
                pod_ip="10.0.0.8",
                nic_name="eth0",
                deployer_dir="/ws/deployer",
            )
        self.assertNotIn("RENDER_PORT", bare)

        shell = (
            Path(D.__file__).resolve().parents[1].joinpath("startup", "roles", "all_combine_in_single_container.sh")
        ).read_text(encoding="utf-8")
        self.assertLess(shell.index("exec_render_in_place"), shell.index("motor.node_manager.main"))
        self.assertIn('if [ -n "${RENDER_PORT:-}" ]', shell)

    def test_isolate_start_devices_skips_conductor(self):
        self.assertEqual(D.isolate_start_devices("kv_conductor", "0,1"), "")
        self.assertEqual(D.isolate_start_devices("prefill", "0,1"), "0,1")


class DockerPreflightLayoutTests(unittest.TestCase):
    def test_multi_pod_layout_uses_pod_npu_not_world(self):
        cfg = _multi_pod_pd_config()
        D.validate_pod_layouts(cfg)
        self.assertEqual(D.container_npu_count(cfg, "prefill"), 8)
        self.assertEqual(D.container_npu_count(cfg, "decode"), 8)

    def test_layout_mismatch_raises(self):
        cfg = _multi_pod_pd_config()
        cfg["motor_deploy_config"]["p_pod_npu_num"] = 4
        with self.assertRaisesRegex(ValueError, "prefill"):
            D.validate_pod_layouts(cfg)


@pytest.mark.parametrize("name", [None, "", []])
def test_vllm_model_name_defaults_to_model(name):
    section = {
        "engine_type": "vllm",
        "engine_config": {"model": "/weights/model", "served_model_name": name},
        "model_config": {"model_name": "legacy"},
    }

    assert D.resolve_model_name(section) == "/weights/model"


@pytest.mark.parametrize("role,container_name", [(None, "motor-test"), ("prefill", "motor-test"), ("prefill", "")])
def test_docker_preparation_sets_compute_identity_and_preserves_input(tmp_path, monkeypatch, role, container_name):
    monkeypatch.setattr(D.socket, "gethostname", lambda: "existing-container")
    user = _pd_config()
    user["motor_deploy_config"]["deploy_mode"] = "infer_service_set" if role else "single_container"
    user["motor_deploy_config"]["job_id"] = "native-log-test"
    user_file, env_file = tmp_path / "user_config.json", tmp_path / "env.json"
    user_file.write_text(json.dumps(user))
    environment = {
        "motor_common_env": {"MOTOR_LOG_ROOT_PATH": "/container/native"},
        "motor_engine_decode_env": {"MOTOR_LOG_ROOT_PATH": "/decode/native"},
    }
    env_file.write_text(json.dumps(environment))
    before = (user_file.read_bytes(), env_file.read_bytes())
    workspace = tmp_path / "configmap"
    D.prepare_configmap(
        str(DEPLOYER_ROOT),
        str(workspace),
        str(user_file),
        str(env_file),
        role=role,
        container_name=container_name,
    )
    prepared = json.loads((workspace / "env.json").read_text())
    assert prepared["motor_common_env"]["MOTOR_LOG_ROOT_PATH"] == "/container/native"
    assert prepared["motor_engine_decode_env"] == environment["motor_engine_decode_env"]
    assert prepared["motor_common_env"]["COMPUTE_UNIT_LOG_SUBPATH"] == (container_name or "existing-container")
    assert (user_file.read_bytes(), env_file.read_bytes()) == before


def _reporter_config(*, probe=False):
    config = _probe_config("controller", "coordinator") if probe else _pd_config()
    config["north_config"] = {"name": "ccae_reporter"}
    config["motor_deploy_config"]["deploy_mode"] = "infer_service_set"
    return config


def test_ccae_reporter_identity_requires_direct_ips_without_probe():
    with pytest.raises(ValueError, match="--controller-ip"):
        D.resolve_runtime_identity(
            {},
            role="ccae_reporter",
            job_name=None,
            pod_ip=None,
            coordinator_ip="192.0.2.21",
            controller_ip=None,
            kv_store_ip=None,
            kv_store_enabled=False,
            user_config=_reporter_config(),
        )


def test_ccae_reporter_identity_accepts_probe_without_direct_ips():
    identity = D.resolve_runtime_identity(
        {"controller": ["192.0.2.11"], "coordinator": ["192.0.2.21"]},
        role="ccae_reporter",
        job_name=None,
        pod_ip=None,
        coordinator_ip=None,
        controller_ip=None,
        kv_store_ip=None,
        kv_store_enabled=False,
        user_config=_reporter_config(probe=True),
    )
    assert identity.role == "ccae_reporter"
    assert identity.controller_ip == ""
    assert identity.coordinator_ip == ""


def test_show_commands_ccae_reporter_follows_probe_contract(tmp_path, capsys):
    config = _reporter_config(probe=True)
    path = tmp_path / "user_config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    with patch.object(sys, "argv", ["docker_deploy.py", "--show-commands", "--config_dir", str(tmp_path)]):
        with pytest.raises(SystemExit) as exc:
            docker_deploy.main()
    assert exc.value.code == 0
    output = capsys.readouterr().out
    reporter_line = next(line for line in output.splitlines() if "--role ccae_reporter" in line)
    assert "--controller-ip" not in reporter_line
    assert "--coordinator-ip" not in reporter_line


def test_ccae_reporter_start_script_omits_hosts_when_probe_enabled():
    config = _reporter_config(probe=True)
    probe_ips = D.configured_probe_ips(config)
    params = D.derive_params(config, probe_ips=probe_ips)
    identity = D.resolve_runtime_identity(
        probe_ips,
        role="ccae_reporter",
        job_name=None,
        pod_ip=None,
        coordinator_ip=None,
        controller_ip=None,
        kv_store_ip=None,
        kv_store_enabled=False,
        user_config=config,
    )
    script = D.render_start_motor_sh(params, "/tmp/configmap", identity=identity)
    assert "CONTROLLER_SERVICE_HOST" not in script
    assert "COORDINATOR_SERVICE_HOST" not in script
    assert "CONTROLLER_API_PORT" in script


def _reporter_config(*, probe=False):
    config = _probe_config("controller", "coordinator") if probe else _pd_config()
    config["north_config"] = {"name": "ccae_reporter"}
    config["motor_deploy_config"]["deploy_mode"] = "infer_service_set"
    return config


def test_ccae_reporter_identity_requires_direct_ips_without_probe():
    with pytest.raises(ValueError, match="--controller-ip"):
        D.resolve_runtime_identity(
            {},
            role="ccae_reporter",
            job_name=None,
            pod_ip=None,
            coordinator_ip="192.0.2.21",
            controller_ip=None,
            kv_store_ip=None,
            kv_store_enabled=False,
            user_config=_reporter_config(),
        )


def test_ccae_reporter_identity_accepts_probe_without_direct_ips():
    identity = D.resolve_runtime_identity(
        {"controller": ["192.0.2.11"], "coordinator": ["192.0.2.21"]},
        role="ccae_reporter",
        job_name=None,
        pod_ip=None,
        coordinator_ip=None,
        controller_ip=None,
        kv_store_ip=None,
        kv_store_enabled=False,
        user_config=_reporter_config(probe=True),
    )
    assert identity.role == "ccae_reporter"
    assert identity.controller_ip == ""
    assert identity.coordinator_ip == ""


def test_show_commands_ccae_reporter_follows_probe_contract(tmp_path, capsys):
    config = _reporter_config(probe=True)
    path = tmp_path / "user_config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    with patch.object(sys, "argv", ["docker_deploy.py", "--show-commands", "--config_dir", str(tmp_path)]):
        with pytest.raises(SystemExit) as exc:
            docker_deploy.main()
    assert exc.value.code == 0
    output = capsys.readouterr().out
    reporter_line = next(line for line in output.splitlines() if "--role ccae_reporter" in line)
    assert "--controller-ip" not in reporter_line
    assert "--coordinator-ip" not in reporter_line


def test_ccae_reporter_start_script_omits_hosts_when_probe_enabled():
    config = _reporter_config(probe=True)
    probe_ips = D.configured_probe_ips(config)
    params = D.derive_params(config, probe_ips=probe_ips)
    identity = D.resolve_runtime_identity(
        probe_ips,
        role="ccae_reporter",
        job_name=None,
        pod_ip=None,
        coordinator_ip=None,
        controller_ip=None,
        kv_store_ip=None,
        kv_store_enabled=False,
        user_config=config,
    )
    script = D.render_start_motor_sh(params, "/tmp/configmap", identity=identity)
    assert "CONTROLLER_SERVICE_HOST" not in script
    assert "COORDINATOR_SERVICE_HOST" not in script
    assert "CONTROLLER_API_PORT" in script
