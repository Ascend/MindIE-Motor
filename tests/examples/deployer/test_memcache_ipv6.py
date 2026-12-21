# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from motor.node_manager.core.services.memcache.standalone import validate_provider_config

DEPLOYER_ROOT = Path(__file__).resolve().parents[3] / "examples" / "deployer"
META_SERVICE_PATH = DEPLOYER_ROOT / "startup" / "roles" / "kv_store_backends" / "memcache" / "memcache_meta_service.py"


def _load_meta_service(monkeypatch):
    captured = SimpleNamespace(config=None)

    class FakeMetaConfig:
        pass

    class FakeMetaService:
        @staticmethod
        def setup(config):
            captured.config = config

        @staticmethod
        def main():
            pass

    monkeypatch.setitem(
        sys.modules,
        "memcache_hybrid",
        SimpleNamespace(MetaService=FakeMetaService, MetaConfig=FakeMetaConfig),
    )
    spec = importlib.util.spec_from_file_location("memcache_meta_service", META_SERVICE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, captured


def test_meta_service_brackets_ipv6_urls(monkeypatch):
    module, captured = _load_meta_service(monkeypatch)
    monkeypatch.setenv("POD_IP", "2001:db8::8")
    monkeypatch.setenv("KV_CACHE_STORE_PORT", "50088")
    monkeypatch.setenv("MMC_CONFIG_STORE_URL", "tcp://0.0.0.0:50089")
    monkeypatch.setenv("MMC_METRICS_URL", "http://0.0.0.0:50090")

    module.main()

    assert captured.config.meta_service_url == "tcp://[2001:db8::8]:50088"
    assert captured.config.config_store_url == "tcp://[2001:db8::8]:50089"
    assert captured.config.metrics_url == "http://[2001:db8::8]:50090"


def test_sync_mmc_local_config_brackets_ipv6_master(tmp_path):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available")

    configmap_path = tmp_path / "configmap"
    config_path = tmp_path / "config"
    configmap_path.mkdir()
    config_path.mkdir()
    source_config = DEPLOYER_ROOT / "startup" / "roles" / "kv_store_backends" / "memcache" / "mmc-local-inprocess.conf"
    (configmap_path / "kv_store_backends.memcache.mmc-local-inprocess.conf").write_text(
        source_config.read_text(encoding="utf-8"), encoding="utf-8"
    )

    env = os.environ | {
        "CONFIGMAP_PATH": str(configmap_path),
        "CONFIG_PATH": str(config_path),
        "KVS_MASTER_SERVICE": "2001:db8::9",
    }
    result = subprocess.run(
        [
            bash,
            "-c",
            'source "$1"; sync_mmc_local_config; cat "$MMC_LOCAL_CONFIG_PATH"',
            "bash",
            str(DEPLOYER_ROOT / "startup" / "common.sh"),
        ],
        env=env,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "tcp://[2001:db8::9]:50088" in result.stdout
    assert "tcp://[2001:db8::9]:50089" in result.stdout


def _local_values(conf, key):
    return re.findall(rf"(?m)^[ \t]*ock\.mmc\.local_service\.{key}[ \t]*=[ \t]*(.*)$", conf)


def _check_provider_config(paths, expected_error):
    if expected_error:
        with pytest.raises(ValueError, match=expected_error):
            validate_provider_config(*paths)
    else:
        validate_provider_config(*paths)


@pytest.mark.parametrize(
    ("hardware", "mode", "template_kind", "worker_dram", "provider_dram", "protocol"),
    [
        ("Ascend950", "standalone", "stock", "0GB", "0GB", "device_urma"),
        ("Ascend950", "env-standalone", "stock", "0GB", "0GB", "device_urma"),
        ("Ascend950", "standalone", "legacy", "0GB", "0GB", "device_urma"),
        ("Ascend950-Pod16", "standalone", "stock", "0GB", "0GB", "device_urma"),
        ("Ascend950", "standalone", "pinned", "0GB", "37GB", "host_shm:device_urma"),
        ("Ascend950", "standalone", "pinned", "0GB", "37GB", "device_urma"),
        ("Ascend950", "standalone", "pinned", "0GB", "37GB", "device_sdma"),
        ("Ascend950", "standalone", "pinned", "37GB", "2GB", "device_urma"),
        ("Ascend950", "standalone", "pinned", "0GB", "0GB", "device_urma"),
        ("Ascend950", "standalone", "bad-mode", "0GB", "2GB", "device_urma"),
        ("Ascend950", "standalone", "missing-mode", "0GB", "2GB", "host_shm:device_urma"),
        ("Ascend950", "standalone", "mismatch", "0GB", "2GB", "device_urma"),
        ("Ascend950", "standalone", "duplicate", "0GB", "2GB", "device_urma"),
        ("Ascend950", "standalone", "missing-protocol", "0GB", "2GB", "device_urma"),
        ("Ascend950", "standalone", "custom-address", "0GB", "2GB", "device_urma"),
        ("Ascend950", "standalone", "mismatch-address", "0GB", "2GB", "device_urma"),
        ("Ascend950", "inprocess", "stock", "3GB", "0GB", "device_sdma"),
        ("Ascend950", "inprocess", "pinned", "3GB", "37GB", "device_urma"),
        ("Ascend950", "inprocess", "pinned", "3GB", "37GB", "device_rdma"),
        ("Ascend950-Pod16", "inprocess", "pinned", "3GB", "37GB", "device_ub_rtp"),
        ("Ascend950", "inprocess", "pinned", "3GB", "37GB", "device_uboe"),
        ("800I_A3", "standalone", "stock", "0GB", "0GB", "device_sdma"),
        ("800I_A3", "standalone", "pinned", "0GB", "37GB", "device_sdma"),
        ("800I_A2", "inprocess", "stock", "0GB", "0GB", "device_sdma"),
        ("800I_A2", "standalone", "pinned", "0GB", "37GB", "device_rdma"),
    ],
)
def test_render_memcache_pool_ownership(
    tmp_path, monkeypatch, hardware, mode, template_kind, worker_dram, provider_dram, protocol
):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available")
    config = tmp_path / "model.json"
    settings = {
        "motor_deploy_config": {"hardware_type": hardware},
        "kv_cache_store_config": {} if mode == "env-standalone" else {"local_service_mode": mode},
    }
    config.write_text(json.dumps(settings), encoding="utf-8")
    output = tmp_path / "conf"
    sources = {}
    standalone = hardware.startswith("Ascend950") and mode in {"standalone", "env-standalone"}
    custom = template_kind not in {"stock", "legacy"}
    for template in ("mmc-local-inprocess.conf", "mmc-local-standalone.conf"):
        src = (META_SERVICE_PATH.parent / template).read_text(encoding="utf-8")
        if template_kind == "legacy":
            src = src.replace(
                "ock.mmc.local_service.protocol = device_sdma",
                "## A5 standalone protocol default\nock.mmc.local_service.protocol = host_shm:device_urma",
            )
            if template == "mmc-local-standalone.conf":
                # Old ConfigMaps can still carry the marker that used to trigger a 2GB override.
                src = src.replace(
                    "ock.mmc.local_service.dram.size = 0GB",
                    "## A5 standalone provider DRAM default\nock.mmc.local_service.dram.size = 0GB",
                )
        elif custom:
            src = re.sub(
                r"(?m)^ock\.mmc\.local_service\.protocol = .+$",
                f"ock.mmc.local_service.protocol = {protocol}",
                src,
            )
            if template == "mmc-local-standalone.conf":
                src = re.sub(
                    r"(?m)^ock\.mmc\.local_service\.dram\.size = .+$",
                    f"ock.mmc.local_service.dram.size = {provider_dram}",
                    src,
                )
            elif standalone:
                src = src.replace("local_service.dram.size = 0GB", f"local_service.dram.size = {worker_dram}")
            if standalone and protocol == "host_shm:device_urma" and template_kind != "missing-mode":
                src += "\nock.mmc.local_service.deployment_mode = standalone\n"
            if template_kind == "bad-mode":
                src += "\nock.mmc.local_service.deployment_mode = inprocess\n"
            if template_kind == "duplicate":
                src += (
                    "\n ock.mmc.local_service.protocol\t= device_rdma\n"
                    "ock.mmc.local_service.deployment_mode=inprocess\n\tock.mmc.local_service.deployment_mode = mixed\n"
                )
            if template_kind == "missing-protocol":
                src = src.replace("ock.mmc.local_service.protocol = device_urma", "# protocol intentionally omitted")
            if template_kind == "mismatch" and template == "mmc-local-standalone.conf":
                src = src.replace("protocol = device_urma", "protocol = host_shm:device_urma")
            if template_kind == "custom-address":
                src = src.replace("tcp://mindie-motor-kvs-master:", "tcp://data-net:")
                src = src.replace("backend_id = <POD_IP>", "backend_id = custom-id")
            if template_kind == "mismatch-address" and template == "mmc-local-standalone.conf":
                src = src.replace("tcp://mindie-motor-kvs-master:50088", "tcp://other-net:50088")
        path = tmp_path / f"kv_store_backends.memcache.{template}"
        path.write_text(src, encoding="utf-8")
        sources[path] = src
    env = os.environ | {
        "CONFIGMAP_PATH": tmp_path.as_posix(),
        "CONFIG_PATH": output.as_posix(),
        "KVS_MASTER_SERVICE": "meta",
        "POD_IP": "192.0.2.8",
        "MMC_A5_INPROCESS_DRAM_SIZE": "3GB",
        "MMC_LOCAL_SERVICE_MODE": "inprocess" if mode == "standalone" else "standalone",
    }
    script = (
        'source "$1"; USER_CONFIG_PATH="$2"; sync_mmc_local_config || exit 1; '
        'test "$MMC_LOCAL_CONFIG_PATH" = "$CONFIG_PATH/mmc-local-inprocess.conf"'
    )
    if os.name == "nt":
        env["TEST_PYTHON"] = Path(sys.executable).as_posix()
        # Git Bash hands command substitutions to native Windows Python with CRLF output.
        script = 'set -o pipefail; python3() { "$TEST_PYTHON" "$@" | tr -d "\\r"; }; ' + script
    monkeypatch.setenv("ASCEND_LOCAL_COMM_RES", '{"version":"1.3"}')
    for key in ("ASCEND_GLOBAL_RESOURCE_CONFIG", "ASCEND_LOCAL_COMM_RES_PATH", "MF_HYBM_RDMA_USE_HCOMM"):
        monkeypatch.delenv(key, raising=False)
    expected_error = None
    if template_kind == "mismatch-address":
        expected_error = "same ock.mmc.meta_service_url"
    elif standalone and provider_dram == "0GB":
        expected_error = "positive provider DRAM budget"
    elif standalone and worker_dram != "0GB":
        expected_error = "zero worker DRAM"
    previous = None
    for _ in range(2):
        result = subprocess.run(
            [
                bash,
                "-c",
                script,
                "bash",
                (DEPLOYER_ROOT / "startup/common.sh").as_posix(),
                config.as_posix(),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        paths = [output / f"mmc-local-{name}.conf" for name in ("inprocess", "standalone")]
        rendered = [path.read_text(encoding="utf-8") for path in paths]
        if standalone:
            _check_provider_config(paths, expected_error)
        for source, conf, dram in zip(sources.values(), rendered, (worker_dram, provider_dram)):
            assert _local_values(conf, "protocol") == ["device_urma" if standalone else protocol]
            assert _local_values(conf, "deployment_mode") == (["standalone"] if standalone else [])
            if standalone:
                assert conf.splitlines().count("ock.mmc.local_service.hbm.size = 0GB") == 1
            assert f"ock.mmc.local_service.dram.size = {dram}" in conf
            for host, port in re.findall(r"tcp://([^/\s:]+):(\d+)", source):
                host = "meta" if host == "mindie-motor-kvs-master" else host
                assert f"tcp://{host}:{port}" in conf
            assert _local_values(conf, "backend_id") == [
                "custom-id" if template_kind == "custom-address" else env["POD_IP"]
            ]
        if previous is not None:
            assert rendered == previous
        previous = rendered
    assert all(path.read_text(encoding="utf-8") == original for path, original in sources.items())
