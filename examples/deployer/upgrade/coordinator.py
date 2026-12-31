# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Coordinator handoff through the existing Kubernetes inference Service."""

from __future__ import annotations

import json
import time
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Any, Callable

from lib import constant as C
from lib.generator.coordinator import dual_active_enabled, dual_active_strategy
from lib.utils import get_coordinator_service_name, logger, resolve_model_name

_ROUTE = "motor-coordinator-upgrade"
_REPLICA = "motor-coordinator-replica"
_READY_TIMEOUT = 1200
_PRESTOP_COMMAND = ["python3", "-m", "motor.coordinator.process.connection_drain"]
_TERMINATION_GRACE = 600
_MIN_READY_SECONDS = 15


class CoordinatorUpgrade:
    """Transfer serving traffic before draining and replacing Coordinator Pods."""

    def __init__(
        self,
        kube: Any,
        config: dict,
        image: str,
        *,
        resolve_service: Callable[[list[dict], str], str] | None = None,
        sync_image: Callable[[dict, str], None] | None = None,
    ) -> None:
        self.kube = kube
        self.config = config
        self.image = image
        self.service = get_coordinator_service_name(config[C.MOTOR_DEPLOY_CONFIG])
        self._resolve_service = resolve_service
        self._sync_image = sync_image
        self.deployment = {}
        self.deployments: list[dict] = []
        self.selector = {}
        self.bridge = ""
        self.mutated = False
        self.model = ""
        self._native_replacements: list[dict] = []
        self._original_changed = False
        coordinator = config.get(C.MOTOR_COORDINATOR_CONFIG, {})
        self.ha = bool(coordinator.get(C.STANDBY_CONFIG, {}).get(C.ENABLE_MASTER_STANDBY, False))
        self.dual_active = dual_active_enabled(coordinator)

    def precheck(self) -> bool:
        deployments = self.kube.component_deployments("coordinator")
        if not deployments or ((self.ha or self.dual_active) and len(deployments) != 1):
            raise RuntimeError(f"Unexpected Coordinator Deployment count: {len(deployments)}.")
        if self._resolve_service is not None:
            self.service = self._resolve_service(deployments, self.service)
        self.deployments = deployments
        self.deployment = deployments[0]
        name = self.deployment["metadata"]["name"]
        self.bridge = name[:55].rstrip("-") + "-bridge"
        service = self.kube.json("service", self.service)
        self.selector = service["spec"].get("selector", {})
        if _ROUTE in self.selector:
            raise RuntimeError(f"Service {self.service} has an unfinished Coordinator handoff.")
        members_by_deployment = {item["metadata"]["name"]: self._pods(item["metadata"]["name"]) for item in deployments}
        images = {
            f"Deployment/{item['metadata']['name']}": self._container(item["spec"]["template"])["image"]
            for item in deployments
        }
        images.update(
            (f"Pod/{pod['metadata']['name']}", self._container(pod)["image"])
            for members in members_by_deployment.values()
            for pod in members
        )
        if len(set(images.values())) != 1:
            detail = ", ".join(f"{resource}={image}" for resource, image in sorted(images.items()))
            raise RuntimeError(f"Coordinator images are inconsistent; rolling upgrade is blocked: {detail}")
        if self.image in images.values():
            return False
        if (
            not self.selector
            or service["spec"].get("clusterIP") in (None, "", "None")
            or service["spec"].get("publishNotReadyAddresses")
            or service["spec"].get("externalTrafficPolicy") == "Local"
            or service["spec"].get("internalTrafficPolicy") == "Local"
        ):
            raise RuntimeError("Coordinator handoff requires a Service with cluster-wide Ready endpoints.")
        for deployment in deployments:
            template = deployment["spec"]["template"]
            if any(template["metadata"]["labels"].get(k) != v for k, v in self.selector.items()):
                raise RuntimeError("Inference Service does not select the Coordinator Deployment.")
            members = members_by_deployment[deployment["metadata"]["name"]]
            ready = self._ready(members)
            replicas = deployment["spec"].get("replicas", 1)
            wrong_size = len(members) != replicas or (self.dual_active and replicas != 2)
            if wrong_size or not ready or (not self.ha and len(ready) != len(members)):
                raise RuntimeError("Coordinator Deployment is not stable.")
            if not all(self._has_prestop(pod) for pod in members):
                raise RuntimeError(
                    "Coordinator rolling upgrade requires the current Pods to have the preStop hook "
                    "and at least 600 seconds of termination grace."
                )
        self._check_node_capacity(members_by_deployment)
        if self.ha and self.kube.json("configmaps", "--field-selector", f"metadata.name={self.bridge}").get("items"):
            raise RuntimeError(
                f"Coordinator bridge ConfigMap {self.bridge} already exists; reconcile the last handoff."
            )
        return True

    def _check_node_capacity(self, members: dict[str, list[dict]]) -> None:
        """Detect the default hostname anti-affinity conflict before starting a surge Pod."""
        hostname = "kubernetes.io/hostname"
        for deployment in self.deployments:
            template = deployment["spec"]["template"]
            app = template["metadata"]["labels"].get("app")
            affinity = template["spec"].get("affinity", {}).get("podAntiAffinity", {})
            terms = affinity.get("requiredDuringSchedulingIgnoredDuringExecution", [])
            if not any(
                term.get("topologyKey") == hostname
                and any(
                    expr.get("key") == "app" and expr.get("operator") == "In" and app in expr.get("values", [])
                    for expr in term.get("labelSelector", {}).get("matchExpressions", [])
                )
                for term in terms
            ):
                continue
            try:
                nodes = self.kube.json("nodes")["items"]
            except RuntimeError as error:
                logger.warning("Cannot check Coordinator node capacity: %s", error)
                return
            available = {
                node["metadata"]["name"]
                for node in nodes
                if not node.get("spec", {}).get("unschedulable")
                and any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"])
            }
            if self.dual_active:
                if len(available) < 2:
                    raise RuntimeError("Dual-active Coordinator upgrade requires two schedulable nodes.")
                continue
            occupied = {
                pod["spec"].get("nodeName")
                for pods in members.values()
                for pod in pods
                if pod["metadata"].get("labels", {}).get("app") == app
            }
            if not available - occupied:
                raise RuntimeError("Coordinator upgrade requires an additional schedulable node for Pod anti-affinity.")

    def rollback(self, progress: Callable[[str], None], expected_jobs: set[str]) -> None:
        """Restore the original group before removing any temporary Coordinator."""
        self.image = self._container(self.deployment["spec"]["template"])["image"]
        progress("restoring Coordinator")
        if not self.ha:
            for deployment in reversed(self._native_replacements):
                self._update_deployment(deployment)
                self._verify_native_rollout(deployment["metadata"]["name"])
            return
        name = self.deployment["metadata"]["name"]
        replicas = self.deployment["spec"].get("replicas", 1)
        if self._original_changed:
            self._update_deployment(self.deployment, parallel=replicas)
        self._wait_verified(name, expected_jobs, replicas=replicas)
        selector = self.kube.json("service", self.service)["spec"]["selector"]
        if selector != self.selector:
            self._route(selector, self.selector)
        self._delete_bridge()
        self._wait(self._probe_service, "original Coordinator serving traffic")

    def run(self, progress: Callable[[str], None], expected_jobs: set[str]) -> None:
        self.model = resolve_model_name(self.config[C.MOTOR_ENGINE_PREFILL_CONFIG], default="")
        if not self.model:
            raise RuntimeError("Coordinator upgrade requires a configured model")
        self._sync_readiness_probe()
        if self.ha:
            self._run_ha(progress, expected_jobs)
        else:
            self._run_native(progress)

    def _sync_readiness_probe(self) -> None:
        probe = (Path(__file__).resolve().parents[1] / "probe" / "probe.py").read_text(encoding="utf-8")
        configmaps = {
            next(
                volume["configMap"]["name"]
                for volume in deployment["spec"]["template"]["spec"]["volumes"]
                if volume["name"] == "motor-config"
            )
            for deployment in self.deployments
        }
        for name in sorted(configmaps):
            self.kube.patch_json(f"configmap/{name}", [{"op": "add", "path": "/data/probe.py", "value": probe}])

    def _run_native(self, progress: Callable[[str], None]) -> None:
        for deployment in self.deployments:
            progress("rolling Coordinator Deployment")
            self.mutated = True
            self._native_replacements.append(deployment)
            self._update_deployment(deployment)
            self._verify_native_rollout(deployment["metadata"]["name"])

    def _verify_native_rollout(self, deployment: str) -> None:
        self.kube.wait_deployment(deployment, _READY_TIMEOUT)
        if self._container(self.kube.json("deployment", deployment)["spec"]["template"])["image"] != self.image:
            raise RuntimeError(f"Coordinator Deployment {deployment} did not reach the target image")
        self._wait(self._probe_service, f"Coordinator Deployment {deployment} serving traffic")

    @classmethod
    def _set_prestop(cls, template: dict) -> None:
        template["spec"]["terminationGracePeriodSeconds"] = _TERMINATION_GRACE
        lifecycle = cls._container(template).setdefault("lifecycle", {})
        lifecycle["preStop"] = {"exec": {"command": _PRESTOP_COMMAND}}

    @classmethod
    def _has_prestop(cls, pod: dict) -> bool:
        hook = cls._container(pod).get("lifecycle", {}).get("preStop", {})
        return (
            hook.get("exec", {}).get("command") == _PRESTOP_COMMAND
            and pod["spec"].get("terminationGracePeriodSeconds", 0) >= _TERMINATION_GRACE
        )

    def _update_deployment(self, deployment: dict, *, parallel: int = 1) -> None:
        name = deployment["metadata"]["name"]
        if self._sync_image is not None:
            self._sync_image(deployment, self.image)
        deployment = self.kube.json("deployment", name)
        template = deepcopy(deployment["spec"]["template"])
        template["metadata"]["labels"].pop(_ROUTE, None)
        self._container(template)["image"] = self.image
        self._set_prestop(template)
        self.kube.patch_json(
            f"deployment/{name}",
            [
                {"op": "test", "path": "/metadata/resourceVersion", "value": deployment["metadata"]["resourceVersion"]},
                {"op": "replace", "path": "/spec/template", "value": template},
                {"op": "add", "path": "/spec/minReadySeconds", "value": _MIN_READY_SECONDS},
                {
                    "op": "add",
                    "path": "/spec/strategy",
                    "value": dual_active_strategy()
                    if self.dual_active
                    else {
                        "type": "RollingUpdate",
                        "rollingUpdate": {"maxSurge": parallel, "maxUnavailable": parallel if self.ha else 0},
                    },
                },
            ],
        )

    def _run_ha(self, progress: Callable[[str], None], expected_jobs: set[str]) -> None:
        name = self.deployment["metadata"]["name"]
        replicas = self.deployment["spec"].get("replicas", 1)
        old = self._pods(name)
        old_ready = self._ready(old)
        progress("preparing temporary Coordinator")
        self.mutated = True
        for pod in old:
            self._label(pod, "original")
        self._route(self.selector, {**self.selector, _ROUTE: "original"})
        self._create_bridge()
        bridge = self._wait_verified(self.bridge, expected_jobs)
        self._expose_target([bridge], bridge, old_ready)
        self._retire_sources(old, [bridge])

        progress("rolling original Coordinator group outside the inference Service")
        self._original_changed = True
        self._update_deployment(self.deployment, parallel=replicas)
        replacement = self._wait_verified(name, expected_jobs, replicas=replicas)
        replacements = self._pods(name)
        self._expose_target(replacements, replacement, [bridge])
        self._retire_sources([bridge], replacements)
        progress("draining temporary Coordinator")
        self._delete_bridge()
        self._route({**self.selector, _ROUTE: "original"}, self.selector)

    def _expose_target(self, target_pods: list[dict], target: dict, serving: list[dict]) -> None:
        for pod in target_pods:
            self._label(pod, "original")
        self._wait_endpoints({self._uid(pod) for pod in [*self._ready(target_pods), *serving]})
        self._wait(
            partial(self._probe, target, via_service=True),
            f"Coordinator {target['metadata']['name']} receiving Service traffic",
        )

    def _retire_sources(self, sources: list[dict], target_pods: list[dict]) -> None:
        for pod in sources:
            self._label(pod, "retired")
        self._wait_endpoints({self._uid(pod) for pod in self._ready(target_pods)})

    def _create_bridge(self) -> None:
        source = self.deployment
        name = self.bridge
        spec = deepcopy(source["spec"])
        spec["replicas"] = 1
        template = spec["template"]
        labels = template["metadata"]["labels"]
        labels.pop(_ROUTE, None)
        labels[_REPLICA] = name
        spec["selector"] = {"matchLabels": {_REPLICA: name}}
        self._container(template)["image"] = self.image
        self._set_prestop(template)
        self._isolate_bridge_config(template)
        self.kube.create_json(
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": name, "labels": {**source["metadata"].get("labels", {}), _REPLICA: name}},
                "spec": spec,
            }
        )

    def _isolate_bridge_config(self, template: dict) -> None:
        volume = next(volume for volume in template["spec"]["volumes"] if volume["name"] == "motor-config")
        configmap = self.kube.json("configmap", volume["configMap"]["name"])
        data = deepcopy(configmap["data"])
        config = json.loads(data["user_config.json"])
        coordinator = config.setdefault(C.MOTOR_COORDINATOR_CONFIG, {})
        coordinator.setdefault(C.STANDBY_CONFIG, {})[C.ENABLE_MASTER_STANDBY] = False
        data["user_config.json"] = json.dumps(config, ensure_ascii=False)
        self.kube.create_json(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {
                    "name": self.bridge,
                    "labels": {**self.deployment["metadata"].get("labels", {}), _REPLICA: self.bridge},
                },
                "data": data,
            }
        )
        volume["configMap"]["name"] = self.bridge

    def _delete_bridge(self) -> None:
        self.kube._run(
            "delete",
            "deployment",
            self.bridge,
            "--ignore-not-found",
            "--cascade=foreground",
            timeout=_READY_TIMEOUT,
        )
        self.kube._run("delete", "configmap", self.bridge, "--ignore-not-found", timeout=60)

    def _pods(self, deployment: str) -> list[dict]:
        return self.kube.deployment_pods(deployment)

    @staticmethod
    def _uid(resource: dict) -> str:
        return resource["metadata"]["uid"]

    @staticmethod
    def _container(template: dict) -> dict:
        return next(c for c in template["spec"]["containers"] if c["name"] == "mindie-motor-coordinator")

    @staticmethod
    def _ready(pods: list[dict]) -> list[dict]:
        return [
            pod
            for pod in pods
            if not pod["metadata"].get("deletionTimestamp")
            and any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", []))
        ]

    def _label(self, pod: dict, value: str) -> None:
        self.kube.patch_json(
            f"pod/{pod['metadata']['name']}",
            [
                {"op": "test", "path": "/metadata/uid", "value": self._uid(pod)},
                {"op": "add", "path": f"/metadata/labels/{_ROUTE}", "value": value},
            ],
        )

    def _route(self, current: dict, target: dict) -> None:
        self.kube.patch_json(
            f"service/{self.service}",
            [
                {"op": "test", "path": "/spec/selector", "value": current},
                {"op": "replace", "path": "/spec/selector", "value": target},
            ],
        )

    def _wait_endpoints(self, expected: set[str]) -> None:
        def converged() -> bool:
            slices = self.kube.json("endpointslices", "-l", f"kubernetes.io/service-name={self.service}")
            actual = {
                endpoint.get("targetRef", {}).get("uid")
                for item in slices["items"]
                for endpoint in item.get("endpoints", [])
                if endpoint["conditions"].get("ready") is not False
            }
            return actual == expected

        self._wait(converged, f"Service {self.service} endpoints to converge")

    def _probe(self, pod: dict, via_service: bool = False) -> bool:
        return self.kube.probe_coordinator(
            pod["metadata"]["name"],
            self.model,
            self.service if via_service else None,
            expected_ip=pod["status"]["podIP"],
        )

    def _probe_service(self) -> bool:
        return self.kube.probe_coordinator("", self.model, self.service)

    def _wait_verified(self, deployment: str, jobs: set[str], replicas: int = 1) -> dict:
        def verified() -> dict | None:
            pods = self._pods(deployment)
            if len(pods) != replicas or any(
                pod["status"].get("phase") != "Running" or self._container(pod)["image"] != self.image for pod in pods
            ):
                return None
            ready = self._ready(pods)
            expected_ready = 1 if self.ha and deployment != self.bridge else replicas
            if len(ready) != expected_ready:
                return None
            if expected_ready != replicas:
                for pod in pods:
                    if pod not in ready:
                        self.kube.management_request(pod["metadata"]["name"], "coordinator", "GET", "/liveness", None)
            response = self.kube.management_request(
                ready[0]["metadata"]["name"], "coordinator", "GET", "/instances", None
            )
            active = {
                item["job_name"]
                for item in response["instances"]
                if item.get("pool") == "available" and item.get("status") == "active"
            }
            return ready[0] if jobs <= active else None

        return self._wait(verified, f"Coordinator Deployment {deployment} to become ready")

    @staticmethod
    def _wait(check: Callable, description: str, timeout: float = _READY_TIMEOUT) -> Any:
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                result = check()
                if result and time.monotonic() < deadline:
                    return result
            except RuntimeError as error:
                last_error = error
            time.sleep(min(2, max(0, deadline - time.monotonic())))
        raise TimeoutError(f"Timed out waiting for {description}") from last_error
