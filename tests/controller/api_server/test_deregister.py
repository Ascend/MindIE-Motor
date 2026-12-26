# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from unittest.mock import patch

from fastapi.testclient import TestClient

from motor.config.controller import ControllerConfig
from motor.controller.api_server import controller_api


@patch("motor.controller.api_server.controller_api.InstanceManager")
def test_deregister_single_container_only(manager, monkeypatch):
    path = "/controller/deregister"
    body = {"job_name": "p0"}
    monkeypatch.delenv("MOTOR_SINGLE_MANAGER", raising=False)
    assert TestClient(controller_api.ControllerAPI(ControllerConfig()).app).post(path, json=body).status_code == 404
    monkeypatch.setenv("MOTOR_SINGLE_MANAGER", "management.py")
    client = TestClient(controller_api.ControllerAPI(ControllerConfig()).app)
    assert client.post(path, json={}).status_code == 422
    manager.return_value.deregister.assert_not_called()
    manager.return_value.deregister.return_value = False
    assert client.post(path, json=body).status_code == 409
    manager.return_value.deregister.assert_called_once_with("p0")
    manager.return_value.deregister.return_value = True
    assert client.post(path, json=body).json() == {"removed": True}
