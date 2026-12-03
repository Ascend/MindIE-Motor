# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from motor.common.resources import AgentCapability, Instance, NodeManagerInfo, PDRole


def _instance() -> Instance:
    return Instance(job_name="pd-decode-0", model_name="test-model", id=1, role=PDRole.ROLE_D)


def test_node_manager_info_defaults_to_full_capabilities() -> None:
    """Native NodeManagers keep every Controller callback by default."""
    node_mgr = NodeManagerInfo(pod_ip="10.0.0.1", port="1027")

    assert node_mgr.agent_type == "node_manager"
    assert set(node_mgr.capabilities) == {
        AgentCapability.STATUS,
        AgentCapability.STOP,
        AgentCapability.ENGINE_RESTART,
        AgentCapability.ENGINE_FT,
    }


def test_external_agent_defaults_to_status_only() -> None:
    """An external agent without explicit capabilities can only be probed."""
    instance = _instance()
    instance.add_node_mgr("10.0.0.1", "1027", agent_type="external")

    node_mgr = instance.get_node_managers()[0]

    assert node_mgr.agent_type == "external"
    assert node_mgr.capabilities == [AgentCapability.STATUS]


def test_add_node_mgr_upserts_capabilities_for_same_agent() -> None:
    """Re-registration refreshes capabilities instead of appending a duplicate."""
    instance = _instance()
    instance.add_node_mgr("10.0.0.1", "1027", agent_type="external")
    instance.add_node_mgr(
        "10.0.0.1",
        "1027",
        agent_type="external",
        capabilities=[AgentCapability.STATUS, AgentCapability.STOP],
    )

    node_managers = instance.get_node_managers()

    assert len(node_managers) == 1
    assert set(node_managers[0].capabilities) == {AgentCapability.STATUS, AgentCapability.STOP}


def test_add_node_mgr_preserves_learned_device_num_on_minimal_update() -> None:
    """A re-registration that omits device_num must not erase the learned topology."""
    instance = _instance()
    instance.add_node_mgr("10.0.0.1", "1027", device_num=8, agent_type="external")
    instance.add_node_mgr("10.0.0.1", "1027", agent_type="external")

    node_managers = instance.get_node_managers()

    assert len(node_managers) == 1
    assert node_managers[0].device_num == 8


def test_instance_supports_capability_requires_every_node() -> None:
    """A recovery action fans out to the whole instance, so one gap is enough."""
    instance = _instance()
    instance.add_node_mgr("10.0.0.1", "1027", agent_type="external")
    instance.add_node_mgr(
        "10.0.0.2",
        "1027",
        agent_type="external",
        capabilities=[AgentCapability.STATUS, AgentCapability.STOP],
    )

    assert instance.supports_capability(AgentCapability.STATUS) is True
    assert instance.supports_capability(AgentCapability.STOP) is False


def test_instance_without_nodes_supports_nothing() -> None:
    instance = _instance()

    assert instance.supports_capability(AgentCapability.STATUS) is False
