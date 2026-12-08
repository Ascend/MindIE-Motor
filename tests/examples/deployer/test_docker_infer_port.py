# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.

import os
import select
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

import docker_deploy as deploy
from lib.motor_infer_listener import wait_for_listener


@pytest.mark.parametrize("reserved_by", ["mgmt", "worker", "render", "kv-conductor"])
def test_configured_infer_conflicts_before_any_process_listens(monkeypatch, reserved_by):
    port = 23000
    cfg = {
        "motor_coordinator_config": {
            "api_config": {
                "coordinator_api_infer_port": port,
                "coordinator_api_mgmt_port": port if reserved_by == "mgmt" else 1026,
            },
            "inference_workers_config": {"worker_metaserver_base_port": port if reserved_by == "worker" else 12000},
        }
    }
    params = SimpleNamespace(
        deploy_mode="infer_service_set",
        infer_container_port=port,
        render_port=port,
        render_enabled=reserved_by == "render",
        kv_conductor_port=port,
        kv_conductor_enabled=reserved_by == "kv-conductor",
    )
    identity = SimpleNamespace(role="coordinator", pod_ip="127.0.0.1", kv_conductor_ip="127.0.0.1")
    args = SimpleNamespace(start=True, render_ip="127.0.0.1")
    prompts = []
    monkeypatch.delenv("MOTOR_CONFIRMED_INFER_PORT", raising=False)
    monkeypatch.setattr(deploy.D, "port_in_use", lambda _port: False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "y")
    assert deploy.preflight(cfg, params, identity, args=args)
    expected = port + (4 if reserved_by == "worker" else 1)
    assert params.infer_container_port == args.confirmed_infer_port == expected
    assert len(prompts) == 1 and "[y/n]" in prompts[0] and str(expected) in prompts[0]


@pytest.mark.parametrize("inherited", ["12002", "0", "65536", "9" * 4301])
def test_invalid_or_reserved_host_confirmation_stops(monkeypatch, inherited):
    monkeypatch.setenv("MOTOR_CONFIRMED_INFER_PORT", inherited)
    monkeypatch.setattr(deploy.D, "port_in_use", lambda _port: False)
    assert deploy._select_infer_port({}, 1025, set(), SimpleNamespace(start=True)) is None


def test_last_port_wraps_to_first_available_nonprivileged_port(monkeypatch):
    monkeypatch.setattr(deploy.D, "port_in_use", lambda port: port in (65535, 1024))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "Y")
    assert deploy._select_infer_port({}, 65535, {1025}, None) == 1026


@pytest.mark.parametrize("response", ["n", "", "EOF", "no-tty"])
def test_conflict_requires_explicit_interactive_confirmation(monkeypatch, response):
    monkeypatch.setattr(deploy.D, "port_in_use", lambda port: port == 1025)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: response != "no-tty")

    def answer(_prompt):
        assert response != "no-tty"
        if response == "EOF":
            raise EOFError
        return response

    monkeypatch.setattr("builtins.input", answer)
    assert deploy._select_infer_port({}, 1025, set(), None) is None


def test_port_claimed_after_confirmation_stops(monkeypatch):
    occupied = {1025}
    monkeypatch.setattr(deploy.D, "port_in_use", occupied.__contains__)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def confirm(_prompt):
        occupied.add(1026)
        return "y"

    monkeypatch.setattr("builtins.input", confirm)
    assert deploy._select_infer_port({}, 1025, set(), None) is None


def test_in_place_start_keeps_confirmed_port_if_original_becomes_free(monkeypatch):
    monkeypatch.setenv("MOTOR_CONFIRMED_INFER_PORT", "1027")
    monkeypatch.setattr(deploy.D, "port_in_use", lambda _port: False)
    assert deploy._select_infer_port({}, 1025, set(), SimpleNamespace(start=True)) == 1027


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc socket ownership")
def test_listener_with_same_port_on_other_interface_cannot_supply_readiness():
    # The child inherits only the owner's socket. A foreign process serves the
    # same port on another loopback address in the same network namespace.
    with socket.socket() as owner, socket.socket() as foreign:
        owner.bind(("127.0.0.1", 0))
        port = owner.getsockname()[1]
        foreign.bind(("127.0.0.2", port))
        foreign.listen()
        owner.listen()
        with subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, pass_fds=(owner.fileno(),)
        ) as child:
            try:
                owner.close()
                assert wait_for_listener(child.pid, "127.0.0.1", port, 1)
                assert not wait_for_listener(child.pid, "127.0.0.2", port, 0.1)
            finally:
                child.stdin.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc socket ownership")
def test_wildcard_listener_and_unrelated_reuseport_workers():
    with socket.socket() as owner, socket.socket() as foreign:
        for sock in (owner, foreign):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        owner.bind(("0.0.0.0", 0))
        owner.listen()
        port = owner.getsockname()[1]
        assert wait_for_listener(os.getpid(), "127.0.0.2", port, 1)
        foreign.bind(("0.0.0.0", port))
        foreign.listen()
        with subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, pass_fds=(owner.fileno(),)
        ) as child:
            try:
                assert not wait_for_listener(child.pid, "127.0.0.1", port, 0.1)
            finally:
                child.stdin.close()


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not socket.has_dualstack_ipv6(), reason="dual-stack Linux TCP socket tables"
)
def test_mapped_ipv6_destination_precedes_ipv4_wildcard():
    with socket.socket() as wildcard, socket.socket(socket.AF_INET6) as exact:
        wildcard.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        exact.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        exact.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        wildcard.bind(("0.0.0.0", 0))
        port = wildcard.getsockname()[1]
        exact.bind(("::ffff:127.0.0.2", port))
        exact.listen()
        wildcard.listen()
        with socket.create_connection(("127.0.0.2", port), timeout=1):
            assert select.select([wildcard, exact], [], [], 1)[0] == [exact]
            exact.accept()[0].close()
        with subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, pass_fds=(wildcard.fileno(),)
        ) as child:
            try:
                assert wait_for_listener(child.pid, "127.0.0.1", port, 1)
                assert not wait_for_listener(child.pid, "127.0.0.2", port, 0.1)
            finally:
                child.stdin.close()


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not socket.has_dualstack_ipv6(), reason="dual-stack Linux TCP socket tables"
)
def test_dual_stack_wildcard_serves_ipv4():
    with socket.socket(socket.AF_INET6) as listener:
        listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        listener.bind(("::", 0))
        listener.listen()
        assert wait_for_listener(os.getpid(), "127.0.0.1", listener.getsockname()[1], 1)
