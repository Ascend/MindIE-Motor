# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Controller replacement and verification."""

from __future__ import annotations

import time
from typing import Callable

from lib.service_identity import qualify
from lib.utils import logger
from upgrade.kubernetes import KubectlClient, MotorManagementClient

_INSTANCE_READY_TIMEOUT = 1200


class ControllerUpgrade:
    """Replace the Controller in place and verify that it has recovered its roster."""

    def __init__(self, kube: KubectlClient, management: MotorManagementClient, image: str) -> None:
        self.kube = kube
        self.management = management
        self.image = image
        self.original = kube.controller_workload()
        self.mutated = False

    def run(self, progress: Callable[[str, int], None], expected_jobs: set[str]) -> bool:
        if self.original.image == self.image:
            logger.info("Controller already uses the target image %s. Skipping upgrade.", self.image)
            progress("Controller already uses the target image", 1)
            return False
        self.mutated = True
        progress("replacing Controller", 0)
        self._replace(self.image, expected_jobs)
        logger.info("Controller upgrade completed. Controller is ready on image %s.", self.image)
        progress("Controller recovered", 1)
        return True

    def rollback(self, progress: Callable[[str, int], None], expected_jobs: set[str]) -> None:
        progress("restoring Controller", 0)
        self._replace(self.original.image, expected_jobs)

    def _replace(self, image: str, expected_jobs: set[str]) -> None:
        self.kube.start_replace(self.original, image)
        self._wait_recovered(self.original.name, image, expected_jobs)

    def _wait_recovered(self, name: str, image: str, expected_jobs: set[str]) -> None:
        """Wait for all replicas to be updated and for the serving Controller to track the full roster."""
        deadline = time.monotonic() + _INSTANCE_READY_TIMEOUT
        last_reason = "Recovery has not been checked"
        while time.monotonic() < deadline:
            try:
                reason = self._recovery_pending_reason(name, image, expected_jobs)
            except RuntimeError as error:
                reason = str(error)
            if reason is None:
                return
            if reason != last_reason:
                logger.info("Waiting for Controller %s to recover: %s", name, reason)
                last_reason = reason
            time.sleep(1)
        raise TimeoutError(
            f"Controller {name} did not recover with image {image} within {_INSTANCE_READY_TIMEOUT}s: {last_reason}"
        )

    def _recovery_pending_reason(self, name: str, image: str, expected_jobs: set[str]) -> str | None:
        deployment = self.kube.json("deployments.apps", name)
        spec = deployment["spec"]
        replicas = spec.get("replicas", 1)
        current_image = next(
            c["image"] for c in spec["template"]["spec"]["containers"] if c["name"] == "mindie-motor-controller"
        )
        if current_image != image:
            return f"Deployment image {current_image} has not changed to {image}"
        pods = self.kube.json("pods", "-l", f"app={qualify('mindie-motor-controller')}").get("items", [])
        current_pods = [
            pod
            for pod in pods
            if not pod["metadata"].get("deletionTimestamp")
            and any(
                container["name"] == "mindie-motor-controller" and container["image"] == image
                for container in pod.get("spec", {}).get("containers", [])
            )
            and any(
                container["name"] == "mindie-motor-controller" and container.get("state", {}).get("running") is not None
                for container in pod.get("status", {}).get("containerStatuses", [])
            )
        ]
        if len(current_pods) != replicas:
            return f"Found {len(current_pods)} running Controller Pods with target image; expected {replicas}"

        for pod in current_pods:
            self.kube.management_request(pod["metadata"]["name"], "controller", "GET", "/liveness", None)
        active = {
            str(item["job_name"]): int(item["id"])
            for item in self.management.list_instances()
            if item.get("status") == "active" and item.get("pool") == "available"
        }
        missing = expected_jobs - active.keys()
        if missing:
            return f"Coordinator instances are not active and available: {sorted(missing)}"
        instance_ids = {active[job] for job in expected_jobs}
        if not self.management.controller_tracks_instances(instance_ids):
            return f"Controller /controller/check_instance has not confirmed all instance IDs: {sorted(instance_ids)}"
        return None
