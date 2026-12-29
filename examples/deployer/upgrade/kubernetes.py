# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Kubernetes workload and management operations for upgrades."""

from __future__ import annotations

import http.client
import json
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from lib import constant as C
from lib.generator.k8s_utils import run_cmd_get_output
from lib.service_identity import qualify
from lib.utils import get_coordinator_service_name, logger

_RESUME_POLL_INTERVAL = 5


@dataclass(frozen=True)
class EngineWorkload:
    """Kubernetes workload that owns every Pod in one Motor instance."""

    kind: str
    name: str
    container: str
    pod_names: tuple[str, ...]
    image: str = ""
    job_name: str = ""
    pod_images: tuple[str, ...] = ()


class KubectlClient:
    """Small kubectl adapter used by the rolling-upgrade orchestrator."""

    def __init__(
        self, namespace: str, user_config: dict[str, Any] | None = None, config_dir: str | Path | None = None
    ) -> None:
        self.namespace = namespace
        self.user_config = user_config or {}
        self.config_dir = Path(config_dir) if config_dir else Path.cwd()

    def _resolve_credential(self, value: str) -> Path:
        path = Path(value)
        path = self.config_dir / path if not path.is_absolute() else path
        if not path.is_file():
            raise ValueError(f"Credential file is missing or not a regular file on the deployer: {path}")
        return path

    def _http_transport(self, component: str) -> tuple[str, dict, urllib.request.OpenerDirector]:
        user_config = self.user_config
        inference = component == "coordinator-inference"
        section_name = "motor_coordinator_config" if component.startswith("coordinator") else "motor_controller_config"
        section = user_config.get(section_name) or {}
        deploy_config = user_config.get("motor_deploy_config") or {}
        tls_key = "infer_tls_config" if inference else "mgmt_tls_config"
        common_tls = (deploy_config.get("tls_config") or {}).get(tls_key) or {}
        tls = section.get(tls_key) or common_tls
        headers = {"Content-Type": "application/json"}

        if component == "coordinator":
            api_key = section.get("mgmt_api_key_config") or {}
            if api_key.get("enable_api_key"):
                key_path = self._resolve_credential(str(api_key.get("api_key_file") or ""))
                headers["X-Motor-Management-Key"] = key_path.read_text(encoding="utf-8").strip()

        if inference:
            headers["Connection"] = "close"
        if component == "coordinator-inference":
            headers["X-Motor-Upgrade-Probe"] = "1"
            api_key = section.get("api_key_config") or {}
            if api_key.get("enable_api_key"):
                keys = sorted(api_key.get("valid_keys") or [])
                if not keys:
                    raise ValueError("No inference API key available for the upgrade probe")
                headers[api_key.get("header_name", "Authorization")] = api_key.get("key_prefix", "Bearer ") + keys[0]

        context = None
        scheme = "http"
        if tls.get("enable_tls"):
            scheme = "https"
            ca_file = self._resolve_credential(str(tls.get("ca_file") or ""))
            cert_file = self._resolve_credential(str(tls.get("cert_file") or ""))
            key_file = self._resolve_credential(str(tls.get("key_file") or ""))
            context = ssl.create_default_context(cafile=ca_file)
            password = None
            password_file = str(tls.get("passwd_file") or "").strip()
            if password_file:
                password_path = self._resolve_credential(password_file)
                password = password_path.read_text(encoding="utf-8").strip()
            try:
                context.load_cert_chain(certfile=cert_file, keyfile=key_file, password=password)
            except ssl.SSLError as error:
                raise ValueError(
                    f"Cannot load TLS certificate/key for {component}. Check the key and plaintext password file."
                ) from error

        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
        )
        return scheme, headers, opener

    @staticmethod
    def _http_url(scheme: str, host: str, port: int, path: str) -> str:
        address = f"[{host}]" if ":" in host else host
        return f"{scheme}://{address}:{port}{path}"

    def json(self, *args: str) -> dict[str, Any]:
        result = self._run("get", *args, "-o", "json", timeout=60)
        try:
            return json.loads(result)
        except json.JSONDecodeError as error:
            raise RuntimeError("kubectl returned invalid JSON") from error

    def patch_json(self, resource: str, operations: list[dict]) -> None:
        self._run("patch", resource, "--type=json", "-p", json.dumps(operations), timeout=60)

    def create_json(self, resource: dict) -> None:
        self._run("create", "-f", "-", stdin=json.dumps(resource), timeout=60)

    def serving_coordinators(self, service: str) -> list[tuple[str, str]]:
        slices = self.json("endpointslices", "-l", f"kubernetes.io/service-name={service}")
        return sorted(
            {
                (endpoint["targetRef"]["name"], address)
                for item in slices.get("items", [])
                for endpoint in item.get("endpoints", [])
                if endpoint.get("conditions", {}).get("ready") is True
                and endpoint.get("targetRef", {}).get("kind") == "Pod"
                for address in endpoint["addresses"]
            }
        )

    def probe_coordinator(
        self,
        pod: str,
        model: str,
        service: str | None,
        *,
        expected_ip: str = "",
    ) -> bool:
        api = (self.user_config.get(C.MOTOR_COORDINATOR_CONFIG) or {}).get("api_config") or {}
        listen_port = api.get("coordinator_api_infer_port", 1025)
        if service:
            spec = self.json("service", service)["spec"]
            host = spec["clusterIP"]
            port = next(
                (entry["port"] for entry in spec["ports"] if entry.get("targetPort") == listen_port),
                listen_port,
            )
        else:
            host, port = expected_ip or self._pod_ip(pod), listen_port
        return self._probe_inference(model, host, port, "coordinator-inference", expected_ip)

    def _probe_inference(self, model: str, host: str, port: int, component: str, expected_ip: str = "") -> bool:
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 4,
            "stream": False,
        }
        try:
            scheme, headers, opener = self._http_transport(component)
            url = self._http_url(scheme, host, port, "/v1/chat/completions")
            request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
            with opener.open(request, timeout=18) as response:
                if expected_ip and response.headers.get("X-Motor-Coordinator-Pod-IP") != expected_ip:
                    return False
                return bool(json.load(response).get("choices"))
        except (OSError, ValueError, http.client.HTTPException) as error:
            reason = getattr(error, "reason", error)
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise RuntimeError(
                    f"TLS verification failed for {host}: {getattr(reason, 'verify_message', str(reason))}"
                ) from error
            raise RuntimeError(f"Inference probe at {host}:{port} failed: {error}") from error

    def component_deployments(self, component: str) -> list[dict[str, Any]]:
        """Match workload Pod templates; InferServiceSet Deployments may lack an app label themselves."""
        app_label = qualify(f"mindie-motor-{component}")
        return [
            item
            for item in self.json("deployments.apps").get("items", [])
            if item.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {}).get("app") == app_label
        ]

    def controller_deployment(self) -> dict[str, Any]:
        items = self.component_deployments("controller")
        if len(items) != 1:
            raise RuntimeError(f"Expected exactly one Controller Deployment, found {len(items)}")
        return items[0]

    def controller_workload(self) -> EngineWorkload:
        deployment = self.controller_deployment()
        container = "mindie-motor-controller"
        image = next(c["image"] for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == container)
        return EngineWorkload("Deployment", deployment["metadata"]["name"], container, (), image)

    def _engine_container_names(self, _resource: dict) -> set[str]:
        return {C.ENGINE_TYPE_MINDIE_SERVER, *C.SERVER_BASE_NAME_MAP.values()}

    def discover_workload(self, instance: dict[str, Any]) -> EngineWorkload:
        endpoint_ips = {str(item.get("ip")) for item in instance.get("endpoints", []) if item.get("ip")}
        pods = self.json("pods").get("items", [])
        matched = [pod for pod in pods if pod.get("status", {}).get("podIP") in endpoint_ips]
        if not matched:
            raise RuntimeError(f"No Pods found for instance {instance.get('job_name')}")

        replica_sets = {
            item.get("metadata", {}).get("name"): item for item in self.json("replicasets.apps").get("items", [])
        }
        owners: set[tuple[str, str]] = set()
        for pod in matched:
            refs = pod.get("metadata", {}).get("ownerReferences", [])
            owner = next(
                (ref for ref in refs if ref.get("controller")),
                refs[0] if refs else None,
            )
            if owner is None:
                raise RuntimeError(f"Pod {pod.get('metadata', {}).get('name')} has no workload owner")
            kind, name = owner.get("kind"), owner.get("name")
            if kind == "ReplicaSet":
                rs = replica_sets.get(name, {})
                rs_refs = rs.get("metadata", {}).get("ownerReferences", [])
                deployment = next((ref for ref in rs_refs if ref.get("kind") == "Deployment"), None)
                if deployment is None:
                    raise RuntimeError(f"ReplicaSet {name} is not owned by a Deployment")
                kind, name = "Deployment", deployment.get("name")
            if kind not in ("Deployment", "StatefulSet") or not name:
                raise RuntimeError(f"Unsupported workload kind: {kind}")
            owners.add((kind, str(name)))
        if len(owners) != 1:
            raise RuntimeError(f"Pods for instance {instance.get('job_name')} do not share a workload owner")

        kind, name = owners.pop()
        resource = self.json(f"{kind.lower()}.apps", name)
        containers = resource.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        engine_names = self._engine_container_names(resource)
        engines = [container for container in containers if container.get("name") in engine_names]
        if len(engines) != 1:
            raise RuntimeError(f"Expected one Motor inference container in {kind}/{name}, found {len(engines)}")
        engine = engines[0]
        container_name = str(engine["name"])
        return EngineWorkload(
            kind=kind,
            name=name,
            container=container_name,
            pod_names=tuple(str(pod["metadata"]["name"]) for pod in matched),
            image=str(engine.get("image") or ""),
            job_name=str(instance.get("job_name", "")),
            pod_images=tuple(
                next(
                    (
                        str(item.get("image") or "")
                        for item in pod.get("spec", {}).get("containers", [])
                        if item.get("name") == container_name
                    ),
                    "",
                )
                for pod in matched
            ),
        )

    def deployment_pods(self, name: str) -> list[dict]:
        owners = {
            item["metadata"]["uid"]
            for item in self.json("replicasets.apps").get("items", [])
            if any(
                ref.get("controller") and ref["kind"] == "Deployment" and ref["name"] == name
                for ref in item["metadata"].get("ownerReferences", [])
            )
        }
        return [
            pod
            for pod in self.json("pods").get("items", [])
            if any(ref.get("controller") and ref["uid"] in owners for ref in pod["metadata"].get("ownerReferences", []))
        ]

    def pod_uids(self, workload: EngineWorkload) -> set[str]:
        if workload.kind == "Deployment":
            pods = self.deployment_pods(workload.name)
        else:
            pods = [
                pod
                for pod in self.json("pods").get("items", [])
                if any(
                    ref["kind"] == "StatefulSet" and ref["name"] == workload.name
                    for ref in pod["metadata"].get("ownerReferences", [])
                )
            ]
        return {pod["metadata"]["uid"] for pod in pods}

    def wait_pods_removed(self, old_uids: set[str], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            current = {pod["metadata"]["uid"] for pod in self.json("pods").get("items", [])}
            if old_uids.isdisjoint(current):
                return
            time.sleep(1)
        raise TimeoutError(f"Old Pods {sorted(old_uids)} did not terminate")

    def workload_image(self, workload: EngineWorkload) -> str:
        deployment = self.json("deployment.apps", workload.name)
        return next(
            c["image"] for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == workload.container
        )

    def start_replace(self, workload: EngineWorkload, image: str) -> None:
        """Trigger an in-place recreate without waiting, so one role can upgrade concurrently."""
        if workload.kind != "Deployment":
            raise RuntimeError("Rolling upgrade in multi_deployment mode requires Deployment workloads")
        resource = f"deployment.apps/{workload.name}"
        patch = {"spec": {"strategy": {"type": "Recreate", "rollingUpdate": None}}}
        self._run("patch", resource, "--type=merge", "-p", json.dumps(patch), timeout=60)
        self._run("set", "image", resource, f"{workload.container}={image}", timeout=60)

    def wait_replaced(self, workload: EngineWorkload, timeout: float) -> None:
        self.wait_deployment(workload.name, timeout)

    def wait_deployment(self, name: str, timeout: float) -> None:
        self._run("rollout", "status", f"deployment.apps/{name}", f"--timeout={max(1, int(timeout))}s", timeout=timeout)

    def ready_pod(self, component: str) -> str:
        selector = f"app={qualify(f'mindie-motor-{component}')}"
        items = self.json("pods", "-l", selector).get("items", [])
        for pod in items:
            conditions = pod.get("status", {}).get("conditions", [])
            if any(item.get("type") == "Ready" and item.get("status") == "True" for item in conditions):
                return str(pod["metadata"]["name"])
        raise RuntimeError(f"No ready {component} Pod found")

    def management_request(
        self,
        pod: str,
        component: str,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        section = self.user_config.get(f"motor_{component}_config") or {}
        port_key = "coordinator_api_mgmt_port" if component == "coordinator" else "controller_api_port"
        port = (section.get("api_config") or {}).get(port_key, 1026)
        host = self._pod_ip(pod)
        timeout = max(35, float((payload or {}).get("timeout_sec", 0)) + 5)
        logger.debug("Calling management API %s in %s Pod %s", path, component, pod)
        try:
            scheme, headers, opener = self._http_transport(component)
            request = urllib.request.Request(
                self._http_url(scheme, host, port, path),
                data=json.dumps(payload).encode() if payload is not None else None,
                headers=headers,
                method=method,
            )
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    raise RuntimeError("Management request deadline expired")
            with opener.open(request, timeout=timeout) as response:
                body = json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Call to {component} management API {path} failed: HTTP {error.code}: {detail}"
            ) from error
        except (OSError, ValueError, http.client.HTTPException) as error:
            reason = getattr(error, "reason", error)
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise RuntimeError(
                    f"TLS verification failed for {host}: {getattr(reason, 'verify_message', str(reason))}"
                ) from error
            raise RuntimeError(f"Call to {component} management API {path} failed: {error}") from error
        if not isinstance(body, dict):
            raise RuntimeError(f"{component} management API {path} returned an invalid response")
        return body

    def _pod_ip(self, pod: str) -> str:
        ip = self.json("pod", pod).get("status", {}).get("podIP")
        if not ip:
            raise RuntimeError(f"Pod {pod} has no IP address")
        return ip

    def _run(self, *args: str, timeout: float, stdin: str | None = None) -> str:
        try:
            return run_cmd_get_output(["kubectl", "-n", self.namespace, *args], timeout=timeout, stdin=stdin)
        except OSError as error:
            raise RuntimeError(f"Failed to execute kubectl: {error}") from error


@dataclass(frozen=True)
class InferEngineWorkload(EngineWorkload):
    role: str = ""
    instance_set: str = ""
    instance_set_uid: str = ""


class InferServiceSetClient(KubectlClient):
    """Update engine roles at the Operator's desired-state boundary."""

    _GROUP = "mindcluster.huawei.com"

    def __init__(self, namespace: str, user_config: dict, config_dir: str | Path | None) -> None:
        super().__init__(namespace, user_config, config_dir)
        self._infer_set: dict = {}
        self._replacements: dict[str, tuple[str, str]] = {}

    def workload_image(self, workload: EngineWorkload) -> str:
        if workload.kind == "Deployment":
            return super().workload_image(workload)
        current = self._current_set()
        _, image = self._role_image(current, workload.role, workload.container)
        return image

    @staticmethod
    def _owner(resource: dict, kind: str) -> dict:
        owners = [ref for ref in resource["metadata"].get("ownerReferences", []) if ref["kind"] == kind]
        if len(owners) != 1:
            raise RuntimeError(f"Cannot identify {kind} owner of {resource['metadata']['name']}")
        return owners[0]

    def _get_owner(self, resource: dict, kind: str) -> dict:
        owner = self._owner(resource, kind)
        parent = self.json(f"{kind.lower()}s.{self._GROUP}", owner["name"])
        if parent["metadata"]["uid"] != owner["uid"]:
            raise RuntimeError(f"{kind} {owner['name']} was replaced")
        return parent

    def _workload_owners(self, resource: dict) -> tuple[dict, dict]:
        instance_set = self._get_owner(resource, "InstanceSet")
        infer_service = self._get_owner(instance_set, "InferService")
        return instance_set, self._get_owner(infer_service, "InferServiceSet")

    def _engine_container_names(self, _resource: dict) -> set[str]:
        _, infer_set = self._workload_owners(_resource)
        # The generator names the inference container after its InferServiceSet.
        return {infer_set["metadata"]["name"]}

    @staticmethod
    def _container_path(spec: dict, name: str) -> tuple[int, str]:
        containers = spec["template"]["spec"]["containers"]
        matches = [
            (index, container["image"]) for index, container in enumerate(containers) if container["name"] == name
        ]
        if len(matches) != 1:
            raise RuntimeError(f"Expected exactly one engine container {name}")
        return matches[0]

    def _role_image(self, infer_set: dict, role: str, container: str) -> tuple[str, str]:
        roles = infer_set["spec"]["template"]["roles"]
        matches = [(index, item) for index, item in enumerate(roles) if item["name"] == role]
        if len(matches) != 1:
            raise RuntimeError(f"Expected exactly one InferServiceSet role {role}")
        index, item = matches[0]
        container_index, image = self._container_path(item["spec"], container)
        return f"/spec/template/roles/{index}/spec/template/spec/containers/{container_index}/image", image

    def _current_set(self) -> dict:
        current = self.json(f"inferserviceset.{self._GROUP}", self._infer_set["metadata"]["name"])
        if current["metadata"]["uid"] != self._infer_set["metadata"]["uid"]:
            raise RuntimeError("InferServiceSet was replaced during rolling upgrade")
        return current

    def _instance_set(self, workload: InferEngineWorkload) -> dict:
        instance_set = self.json(f"instanceset.{self._GROUP}", workload.instance_set)
        if instance_set["metadata"]["uid"] != workload.instance_set_uid:
            raise RuntimeError(f"InstanceSet {workload.instance_set} was replaced")
        return instance_set

    def _owned_pods(self, uid: str) -> list[dict]:
        return [
            pod
            for pod in self.json("pods").get("items", [])
            if any(
                ref.get("uid") == uid and ref.get("kind") == "StatefulSet"
                for ref in pod["metadata"].get("ownerReferences", [])
            )
        ]

    def _managed_instance_set(
        self, workload: EngineWorkload, resource: dict, role: str, *, check_image: bool = True
    ) -> dict:
        instance_set, infer_set = self._workload_owners(resource)
        if instance_set["spec"].get("scalingPolicy"):
            raise RuntimeError(f"Disable automatic scaling for InferServiceSet role {role} before rolling upgrade")
        if instance_set["spec"]["name"] != role or infer_set["spec"].get("replicas", 1) != 1:
            raise RuntimeError("InferServiceSet upgrade requires one InferService and matching workload roles")
        if self._infer_set and self._infer_set["metadata"]["uid"] != infer_set["metadata"]["uid"]:
            raise RuntimeError("Workloads belong to different InferServiceSets")
        self._infer_set = infer_set
        _, desired = self._role_image(infer_set, role, workload.container)
        _, propagated = self._container_path(instance_set["spec"]["spec"], workload.container)
        if check_image and (desired != workload.image or propagated != workload.image):
            raise RuntimeError(f"InferServiceSet, InstanceSet and workload images differ for {workload.name}")
        return instance_set

    def _managed_workload(
        self, workload: EngineWorkload, resource: dict, role: str, *, check_image=True
    ) -> InferEngineWorkload:
        instance_set = self._managed_instance_set(workload, resource, role, check_image=check_image)
        return InferEngineWorkload(
            **vars(workload),
            role=role,
            instance_set=instance_set["metadata"]["name"],
            instance_set_uid=instance_set["metadata"]["uid"],
        )

    def controller_workload(self) -> InferEngineWorkload:
        workload = super().controller_workload()
        return self._managed_workload(workload, self.json("deployment.apps", workload.name), "controller")

    def coordinator_service(self, deployments: list[dict], base: str) -> str:
        for deployment in deployments:
            self._coordinator_workload(deployment)
        return self.inference_service(base)

    def _coordinator_workload(self, deployment: dict, *, check_image: bool = True) -> InferEngineWorkload:
        name = deployment["metadata"]["name"]
        container = "mindie-motor-coordinator"
        _, current = self._container_path(deployment["spec"], container)
        workload = EngineWorkload("Deployment", name, container, (), image=current)
        return self._managed_workload(workload, deployment, "coordinator", check_image=check_image)

    def sync_coordinator_image(self, deployment: dict, image: str) -> None:
        self._sync_role_image(self._coordinator_workload(deployment, check_image=False), image)

    def discover_workload(self, instance: dict[str, Any]) -> InferEngineWorkload:
        workload = super().discover_workload(instance)
        if workload.kind != "StatefulSet":
            raise RuntimeError("InferServiceSet P/D upgrade requires StatefulSet workloads")
        stateful_set = self.json("statefulset.apps", workload.name)
        role = instance["role"]
        pods = self._owned_pods(stateful_set["metadata"]["uid"])
        if not pods or len(pods) != stateful_set["spec"].get("replicas", 1):
            raise RuntimeError(f"StatefulSet {workload.name} has an incomplete Pod set")
        workload = replace(
            workload,
            pod_names=tuple(pod["metadata"]["name"] for pod in pods),
            pod_images=tuple(
                next(c["image"] for c in pod["spec"]["containers"] if c["name"] == workload.container) for pod in pods
            ),
        )
        return self._managed_workload(workload, stateful_set, role)

    def validate_inventory(self, workloads: list[EngineWorkload]) -> None:
        expected: dict[str, set[str]] = {}
        for item in workloads:
            if isinstance(item, InferEngineWorkload):
                expected.setdefault(item.instance_set_uid, set()).add(item.name)
        actual: dict[str, set[str]] = {}
        for workload in self.json("statefulsets.apps").get("items", []):
            for owner in workload["metadata"].get("ownerReferences", []):
                if owner.get("uid") in expected:
                    actual.setdefault(owner["uid"], set()).add(workload["metadata"]["name"])
        if expected != actual or sum(map(len, expected.values())) != len(workloads):
            raise RuntimeError("InferServiceSet StatefulSet inventory does not match the registered P/D instances")

    def inference_service(self, base: str) -> str:
        return f"{base}-{self._infer_set['metadata']['name']}-0-coordinator"

    def _stateful_set(self, name: str) -> dict | None:
        items = self.json("statefulsets.apps", "--field-selector", f"metadata.name={name}")["items"]
        return next(iter(items), None)

    def _check_workload_owner(self, stateful_set: dict, workload: InferEngineWorkload) -> None:
        if self._owner(stateful_set, "InstanceSet")["uid"] != workload.instance_set_uid:
            raise RuntimeError(f"{workload.kind} {workload.name} changed owners")

    def _sync_role_image(self, workload: InferEngineWorkload, image: str) -> None:
        current = self._current_set()
        path, existing_image = self._role_image(current, workload.role, workload.container)
        if image != existing_image:
            self.patch_json(
                f"inferserviceset.{self._GROUP}/{current['metadata']['name']}",
                [
                    {
                        "op": "test",
                        "path": "/metadata/resourceVersion",
                        "value": current["metadata"]["resourceVersion"],
                    },
                    {"op": "replace", "path": path, "value": image},
                ],
            )
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            desired = self._container_path(self._instance_set(workload)["spec"]["spec"], workload.container)[1]
            if desired == image:
                break
            time.sleep(1)
        else:
            raise TimeoutError(f"InstanceSet {workload.instance_set} did not receive image {image}")

    def start_replace(self, workload: InferEngineWorkload, image: str) -> None:
        if workload.kind == "Deployment":
            deployment = self.json("deployment.apps", workload.name)
            self._check_workload_owner(deployment, workload)
            self._sync_role_image(workload, image)
            super().start_replace(workload, image)
            return
        stateful_set = self._stateful_set(workload.name)
        uid = stateful_set["metadata"]["uid"] if stateful_set else ""
        if stateful_set is not None:
            self._check_workload_owner(stateful_set, workload)
        self._sync_role_image(workload, image)
        self._replacements[workload.name] = (image, uid)
        stateful_set = self._stateful_set(workload.name)
        if (
            stateful_set is None
            or stateful_set["metadata"]["uid"] != uid
            or stateful_set["metadata"].get("deletionTimestamp")
        ):
            return
        self._check_workload_owner(stateful_set, workload)
        pods = [pod for pod in self._owned_pods(uid) if not pod["metadata"].get("deletionTimestamp")]
        if pods:
            pod = min(pods, key=lambda item: int(item["metadata"]["name"].rsplit("-", 1)[1]))["metadata"]
            self._run(
                "delete",
                "--raw",
                f"/api/v1/namespaces/{self.namespace}/pods/{pod['name']}",
                "-f",
                "-",
                stdin=json.dumps({"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": {"uid": pod["uid"]}}),
                timeout=60,
            )

    def wait_replaced(self, workload: InferEngineWorkload, timeout: float) -> None:
        image, old_uid = self._replacements[workload.name]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            stateful_set = self._stateful_set(workload.name)
            if stateful_set is not None:
                self._check_workload_owner(stateful_set, workload)
                uid = stateful_set["metadata"]["uid"]
                replicas = stateful_set["spec"].get("replicas", 1)
                status = stateful_set.get("status", {})
                if (
                    uid != old_uid
                    and replicas == len(workload.pod_names)
                    and not stateful_set["metadata"].get("deletionTimestamp")
                    and self._container_path(stateful_set["spec"], workload.container)[1] == image
                    and status.get("readyReplicas") == status.get("updatedReplicas") == replicas
                ):
                    pods = self._owned_pods(uid)
                    if len(pods) == replicas and all(
                        self.pod_matches_image(pod, workload.container, image) for pod in pods
                    ):
                        return
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        raise TimeoutError(f"StatefulSet {workload.name} did not rebuild and become ready with image {image}")

    @staticmethod
    def pod_matches_image(pod: dict, container: str, image: str) -> bool:
        return (
            not pod["metadata"].get("deletionTimestamp")
            and any(item["name"] == container and item["image"] == image for item in pod["spec"]["containers"])
            and any(
                status["name"] == container and status.get("ready") is True
                for status in pod.get("status", {}).get("containerStatuses", [])
            )
        )


class MotorManagementClient:
    """Reach management APIs from inside each Pod using its bound Pod IP."""

    def __init__(self, kube: KubectlClient) -> None:
        self.kube = kube

    def list_instances(self) -> list[dict[str, Any]]:
        response = self._request("coordinator", "GET", "/instances")
        instances = response.get("instances")
        if not isinstance(instances, list):
            raise RuntimeError("Coordinator /instances returned an invalid response")
        return instances

    def controller_tracks_instances(self, instance_ids: set[int]) -> bool:
        return all(
            self._request(
                "controller",
                "POST",
                "/controller/check_instance",
                {"instance_id": instance_id},
            ).get("exists")
            is True
            for instance_id in instance_ids
        )

    def quiesce(self, instance_id: int, timeout: float) -> None:
        self._request(
            "controller",
            "POST",
            f"/controller/instances/{instance_id}/quiesce",
            {"timeout_sec": timeout},
        )

    def release(self, instance_id: int, job_name: str) -> None:
        self._request("controller", "POST", f"/controller/instances/{instance_id}/release", {"job_name": job_name})

    def resume(self, instance_id: int) -> None:
        path = f"/controller/instances/{instance_id}/resume"
        self._request("controller", "POST", path)
        while True:
            status = self._request("controller", "GET", path)
            state = (status.get("data") or {}).get("state")
            if state == "active":
                return
            if state != "recovering":
                raise RuntimeError(f"Resume task for instance {instance_id} is temporarily unavailable")
            logger.info("Waiting for instance %d to resume request admission.", instance_id)
            time.sleep(_RESUME_POLL_INTERVAL)

    def drain_status(self, instance_id: int, *, deadline: float) -> dict[str, Any]:
        return self.kube.management_request(
            self.kube.ready_pod("controller"),
            "controller",
            "GET",
            f"/controller/instances/{instance_id}/drain-status",
            None,
            deadline=deadline,
        )

    def _request(
        self,
        component: str,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pod = self.kube.ready_pod(component)
        return self.kube.management_request(pod, component, method, path, payload)


def inference_service(kube: KubectlClient, user_config: dict) -> str:
    base = get_coordinator_service_name(user_config[C.MOTOR_DEPLOY_CONFIG])
    return kube.inference_service(base) if isinstance(kube, InferServiceSetClient) else base
