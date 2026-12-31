# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import threading
import time

from kubernetes import client, config

from motor.common.logger import get_logger

logger = get_logger(__name__)


class K8sClient:
    """Kubernetes client wrapper for common operations"""

    def __init__(self):
        self.v1 = None
        self._policy_lock = threading.Lock()
        self._policy_cache: dict[tuple[str, str | None], tuple[float, str | None]] = {}
        try:
            # Try to load in-cluster config (for Pod environment)
            config.load_incluster_config()
            self.v1 = client.CoreV1Api()
            logger.info("Loaded in-cluster Kubernetes config")
        except Exception as e:
            try:
                config.load_kube_config()
                self.v1 = client.CoreV1Api()
                logger.info("Loaded kubeconfig")
            except Exception as e2:
                logger.warning("Failed to load Kubernetes config: %s, %s", e, e2)

    def get_node_hostname_by_pod_ip(self, pod_ip: str) -> str | None:
        """Get Kubernetes node hostname (nodeName) by Pod IP"""
        if self.v1 is None:
            logger.warning("Kubernetes client not available, cannot get node hostname")
            return None

        try:
            # Find Pod by IP and return its nodeName
            pods = self.v1.list_pod_for_all_namespaces(field_selector=f"status.podIP={pod_ip}")
            for pod in pods.items:
                node_name = getattr(pod.spec, "node_name", None)
                if node_name:
                    return node_name
            logger.warning("Pod with IP %s not found in Kubernetes cluster", pod_ip)
            return None
        except Exception as e:
            logger.error("Error getting node hostname for Pod IP %s: %s", pod_ip, e)
            return None

    def get_fault_scheduling(self, pod_ip: str, pod_uid: str | None = None) -> str | None:
        """Cache by Pod identity for 30s (5s on failure); None is unknown, empty means no label."""
        if self.v1 is None:
            return None
        key = (pod_ip, pod_uid)
        with self._policy_lock:
            now = time.monotonic()
            self._policy_cache = {key: item for key, item in self._policy_cache.items() if item[0] > now}
            cached = self._policy_cache.get(key)
            if cached is not None:
                return cached[1]
            mode = self._read_fault_scheduling(pod_ip, pod_uid)
            self._policy_cache[key] = (time.monotonic() + (5 if mode is None else 30), mode)
            return mode

    def _read_fault_scheduling(self, pod_ip: str, pod_uid: str | None) -> str | None:
        try:
            pods = self.v1.list_pod_for_all_namespaces(field_selector=f"status.podIP={pod_ip}", _request_timeout=5)
            for pod in pods.items:
                if pod_uid and pod.metadata.uid != pod_uid:
                    continue
                return (pod.metadata.labels or {}).get("fault-scheduling", "")
        except Exception as error:
            logger.warning("Cannot read fault scheduling for Pod IP %s: %s", pod_ip, error)
        return None

    def list_pod_ips(
        self,
        namespace: str,
        label_selector: str | None = None,
        name_prefix: str | None = None,
        *,
        pod_revisions: dict[str, tuple] | None = None,
    ) -> list[str]:
        """List running pods. Optionally capture live pod/container identities from the same response."""
        if self.v1 is None:
            logger.warning("Kubernetes client not available, cannot list pod IPs")
            return []
        if not namespace:
            logger.warning("Skip cluster-wide pod IP listing; namespace is empty")
            return []
        try:
            kwargs = {"_request_timeout": 5} if pod_revisions is not None else {}
            pods = self.v1.list_namespaced_pod(namespace, label_selector=label_selector or None, **kwargs)
            ips: list[str] = []
            for pod in pods.items:
                name = getattr(getattr(pod, "metadata", None), "name", "") or ""
                if name_prefix and not name.startswith(name_prefix):
                    continue
                status = getattr(pod, "status", None)
                phase = getattr(status, "phase", "")
                if phase and phase != "Running":
                    continue
                ip = getattr(status, "pod_ip", None) or getattr(status, "podIP", None)
                if ip:
                    if pod_revisions is not None:
                        if pod.metadata.deletion_timestamp:
                            continue
                        # Pod IPs may be reused. Container restarts can even keep the same Pod UID.
                        containers = tuple(sorted((c.name, c.restart_count) for c in (status.container_statuses or ())))
                        pod_revisions[ip] = (pod.metadata.uid, containers)
                    ips.append(ip)
            return ips
        except Exception as e:
            logger.warning("Failed to list pod IPs namespace=%s: %s", namespace, e)
            return []

    def is_available(self) -> bool:
        """Check if Kubernetes client is available and initialized"""
        return self.v1 is not None
