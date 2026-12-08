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
import subprocess

import pytest

import deploy
from lib import inference_endpoint


def node(name, *addresses):
    return {
        "metadata": {"name": name},
        "status": {
            "addresses": [{"type": "InternalIP", "address": ip} for ip in addresses],
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }


def pod(node_name, *host_ips):
    return {
        "metadata": {"name": f"coordinator-{node_name}"},
        "spec": {"nodeName": node_name},
        "status": {"conditions": [{"type": "Ready", "status": "True"}], "hostIPs": [{"ip": ip} for ip in host_ips]},
    }


def endpoint_slice(node_name, *, family="IPv4", port_name=None, conditions=None, protocol="TCP"):
    return {
        "addressType": family,
        "ports": [{"name": port_name, "protocol": protocol, "port": 1025}],
        "endpoints": [{"nodeName": node_name, "conditions": conditions or {}}],
    }


@pytest.fixture
def api(monkeypatch):
    data = {
        "service": {
            "spec": {
                "selector": {"app": "shared"},
                "ipFamilies": ["IPv4", "IPv6"],
                "externalTrafficPolicy": "Local",
                "ports": [{"port": 1025, "nodePort": 31555}],
            }
        },
        "endpointslices.discovery.k8s.io": {"items": []},
        "nodes": {"items": [node("a", "10.0.0.1"), node("b", "10.0.0.2", "2001:db8::2")]},
        "pods": {"items": [pod("a"), pod("b")]},
    }
    calls = []

    def read(verb, resource, *args, timeout):
        assert verb == "get"
        calls.append(resource)
        if resource == "service":
            assert args[:3] == ("infer", "-n", "test-ns")
        if resource in ("endpointslices.discovery.k8s.io", "pods"):
            assert args[args.index("-n") + 1] == "test-ns"
            selector = args[args.index("-l") + 1]
            assert selector == (
                "kubernetes.io/service-name=infer" if resource.startswith("endpointslices") else "app=shared"
            )
        payload = data[resource]
        if isinstance(payload, Exception):
            raise payload
        return json.dumps(payload)

    monkeypatch.setattr(deploy, "_kubectl_output", read)
    monkeypatch.setattr(inference_endpoint.time, "sleep", lambda _: None)
    return data, calls


def summary():
    return deploy._inference_port_summary("test-ns", "infer")


def test_local_selects_exact_service_port_family_despite_shared_pod_selector(api):
    data, _ = api
    data["service"]["spec"]["ports"] = [
        {"name": "datagram", "port": 1025, "protocol": "UDP", "nodePort": 31111},
        {"name": "infer", "port": 1025, "protocol": "TCP", "nodePort": 31555},
    ]
    data["endpointslices.discovery.k8s.io"]["items"] = [
        endpoint_slice("a", port_name="observation"),
        endpoint_slice("a", port_name="infer", protocol="UDP"),
        endpoint_slice("b", port_name="infer", family="IPv6", conditions={"ready": True}),
    ]
    assert summary() == "Coordinator 推理端口：31555（节点 IP：[2001:db8::2]）"


@pytest.mark.parametrize("conditions", [{"ready": False}, {"ready": True, "terminating": True}])
def test_local_does_not_advertise_a_node_with_no_available_endpoint(api, conditions):
    data, _ = api
    data["endpointslices.discovery.k8s.io"]["items"] = [endpoint_slice("b", conditions=conditions)]
    assert summary() == "Coordinator 推理 NodePort 已分配：31555（节点 IP 暂不可用）。"


def test_local_handles_missing_ready_and_unnamed_port(api):
    data, _ = api
    data["endpointslices.discovery.k8s.io"]["items"] = [endpoint_slice("b")]
    assert summary() == "Coordinator 推理端口：31555（节点 IP：10.0.0.2）"


def test_local_cannot_list_slices(api):
    data, _ = api
    data["endpointslices.discovery.k8s.io"] = subprocess.CalledProcessError(1, "kubectl")
    assert summary() == "Coordinator 推理 NodePort 已分配：31555（节点 IP 暂不可用）。"


def test_cluster_uses_secondary_host_ip_with_restricted_node_access(api):
    data, calls = api
    data["service"]["spec"].update(externalTrafficPolicy="Cluster", ipFamilies=["IPv6"])
    data["nodes"] = RuntimeError("forbidden")
    data["pods"]["items"] = [pod("a", "10.0.0.1", "fe80::1", "ff02::1", "2001:db8::a")]
    assert summary() == "Coordinator 推理端口：31555（节点 IP：[2001:db8::a]）"
    assert "endpointslices.discovery.k8s.io" not in calls


def test_udp_only_cannot_be_an_http_inference_port(api):
    data, calls = api
    data["service"]["spec"]["ports"][0]["protocol"] = "UDP"
    assert "kubectl -n test-ns get svc infer" in summary()
    assert "nodes" not in calls
