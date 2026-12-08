# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import ipaddress
import json
import logging
import subprocess
import sys
import time

logger = logging.getLogger(__name__)


def confirm_inference_port(old_port: int, candidate: int, reader=None) -> None:
    prompt = (
        f"Coordinator 推理端口 {old_port} 已被占用，是否使用新端口 {candidate}？输入 y 确认，其他输入将取消部署 [y/n]："
    )
    if reader is None and not sys.stdin.isatty():
        raise RuntimeError(f"{prompt}当前没有交互终端，已取消部署。")
    try:
        answer = input(prompt) if reader is None else reader(prompt)
    except EOFError:
        answer = None
    if (answer or "").strip().lower() != "y":
        raise RuntimeError("未确认新的 Coordinator 推理端口，已取消部署。")
    logger.info("已确认 Coordinator 推理端口：%d", candidate)


def _kubectl_items(kubectl_output, resource, *args):
    try:
        raw = kubectl_output("get", resource, *args, "-o", "json", timeout=5)
        return json.loads(raw)["items"]
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Cannot list %s %s: %s", resource, " ".join(args), exc)
        return None


def _local_endpoint_families(namespace, name, service_port, kubectl_output):
    """Find nodes with a ready endpoint for this exact Service port and address family."""
    slices = _kubectl_items(
        kubectl_output, "endpointslices.discovery.k8s.io", "-n", namespace, "-l", f"kubernetes.io/service-name={name}"
    )
    if slices is None:
        return None
    families = {}
    for item in slices:
        if not any(
            (p.get("name") or "") == (service_port.get("name") or "")
            and p.get("protocol", "TCP") == service_port.get("protocol", "TCP")
            and p.get("port")
            for p in item.get("ports") or []
        ):
            continue
        for endpoint in item.get("endpoints") or []:
            condition = endpoint.get("conditions") or {}
            node = endpoint.get("nodeName")
            if node and condition.get("ready") is not False and not condition.get("terminating"):
                families.setdefault(node, set()).add(item["addressType"])
    return families


def _select_node_address(namespace, spec, local_families, kubectl_output):
    """Prefer a Coordinator node and restrict Local traffic to routable endpoint families."""
    selector = ",".join(f"{k}={v}" for k, v in spec.get("selector", {}).items())
    items = _kubectl_items(kubectl_output, "pods", "-n", namespace, "-l", selector) if selector else []
    pods = [
        pod
        for pod in items or []
        if pod.get("spec", {}).get("nodeName")
        and not pod.get("metadata", {}).get("deletionTimestamp")
        and pod.get("status", {}).get("phase") not in ("Failed", "Succeeded")
    ]
    pods.sort(
        key=lambda p: not any(
            c["type"] == "Ready" and c["status"] == "True" for c in p.get("status", {}).get("conditions", [])
        )
    )
    nodes = _kubectl_items(kubectl_output, "nodes") or []
    by_name = {node["metadata"]["name"]: node for node in nodes}
    preferred = [pod["spec"]["nodeName"] for pod in pods]
    if local_families is not None:
        preferred = [name for name in preferred if name in local_families]
        preferred.extend(sorted(local_families))
    else:
        preferred.extend(
            sorted(
                name
                for name, node in by_name.items()
                if any(
                    c["type"] == "Ready" and c["status"] == "True" for c in node.get("status", {}).get("conditions", [])
                )
            )
        )

    families = spec.get("ipFamilies", [])
    for name in dict.fromkeys(preferred):
        conditions = by_name.get(name, {}).get("status", {}).get("conditions", [])
        if any(c["type"] == "Ready" and c["status"] != "True" for c in conditions):
            continue
        addresses = by_name.get(name, {}).get("status", {}).get("addresses", [])
        candidates = [
            entry["address"] for kind in ("ExternalIP", "InternalIP") for entry in addresses if entry["type"] == kind
        ]
        for pod in pods:
            if pod["spec"]["nodeName"] == name:
                status = pod.get("status", {})
                candidates.extend(entry.get("ip") for entry in status.get("hostIPs") or [])
                candidates.append(status.get("hostIP"))
        for candidate in candidates:
            try:
                address = ipaddress.ip_address(candidate)
            except ValueError:
                continue
            family = f"IPv{address.version}"
            if families and family not in families:
                continue
            if local_families is not None and family not in local_families[name]:
                continue
            if address.is_loopback or address.is_unspecified or address.is_multicast or address.is_link_local:
                continue
            return str(address)
    return None


def nodeport_address(namespace, name, spec, port, kubectl_output):
    """Return a node address for this Service, or None when it cannot be determined."""
    local = spec.get("externalTrafficPolicy") == "Local"
    # Scheduling and EndpointSlice publication can finish after the Service is created.
    for attempt in range(10 if local else 1):
        if attempt:
            time.sleep(1)
        families = _local_endpoint_families(namespace, name, port, kubectl_output) if local else None
        if local and families is None:
            return None
        if local and not families:
            continue
        address = _select_node_address(namespace, spec, families, kubectl_output)
        if address:
            return address
    return None


def inference_port_summary(
    namespace, name, kubectl_output, *, service_port=1025, fallback_port=None, wait_for_service=False
):
    """Describe the actual allocation, consulting a fallback port or callback only when needed."""
    if not name:
        return "本次部署未生成 Coordinator 推理 Service。"
    try:
        # InferServiceSet creates its child Service asynchronously after kubectl apply.
        for attempt in range(15 if wait_for_service else 1):
            if attempt:
                time.sleep(1)
            raw = kubectl_output("get", "service", name, "-n", namespace, "--ignore-not-found", "-o", "json", timeout=3)
            if raw:
                break
        if not raw:
            raise ValueError("Service has not appeared yet")
        spec = json.loads(raw)["spec"]
        ports = spec["ports"]
        port = next((p for p in ports if p["port"] == service_port and p.get("protocol", "TCP") == "TCP"), None)
        if port is None and len(ports) == 1 and ports[0].get("protocol", "TCP") == "TCP":
            port = ports[0]
        if port is None:
            raise ValueError("cannot identify the inference port on this Service")
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Could not read the inference port for Service %s/%s: %s", namespace, name, exc)
        requested_port = fallback_port() if callable(fallback_port) else fallback_port
        if requested_port:
            return f"配置的推理 NodePort：{requested_port}（尚未确认实际分配结果）。"
        return f"推理端口待确认，请执行 kubectl -n {namespace} get svc {name}"

    if port.get("nodePort"):
        nodeport = port["nodePort"]
        address = nodeport_address(namespace, name, spec, port, kubectl_output)
        if address:
            host = f"[{address}]" if ":" in address else address
            return f"Coordinator 推理端口：{nodeport}（节点 IP：{host}）"
        return f"Coordinator 推理 NodePort 已分配：{nodeport}（节点 IP 暂不可用）。"
    return (
        f"集群内推理端口：{port['port']} "
        f"（{spec.get('type', 'ClusterIP')}，未分配 NodePort）。"
        f"请求地址：{name}.{namespace}.svc:{port['port']}/v1/chat/completions"
    )
