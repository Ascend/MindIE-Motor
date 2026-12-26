# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
import time
import hashlib
import pytest
from unittest.mock import MagicMock, patch

from motor.common.resources import (
    DeviceInfo,
    Endpoint,
    EndpointStatus,
    Instance,
    InsStatus,
    ParallelConfig,
    ReadOnlyInstance,
)
from motor.common.resources.instance import FtCapabilitySnapshot
from motor.common.resources.http_msg_spec import (
    AdoptDeviceInfo,
    AdoptEndpointSpec,
    AdoptInstanceMsg,
    RegisterMsg,
    ReregisterMsg,
)
from motor.controller.core.instance_assembler import (
    AdoptConflict,
    AdoptRejected,
    AssembleInstanceMetadata,
    InstanceAssembler,
    RegisterStatus,
)
from motor.common.etcd.persistent_state import PersistentState
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.controller.core import InstanceManager
from motor.config.controller import ControllerConfig
from motor.controller.fault_tolerance.instance_circuit_breaker import InstanceCircuitBreaker


@pytest.fixture
def test_config():
    """Test configuration fixture"""
    dp = 4
    tp = 2
    role = "prefill"
    pod_ip1 = "127.0.0.1"
    pod_ip2 = "127.0.0.2"
    parallel_config = ParallelConfig(dp_size=dp, tp_size=tp, local_world_size=tp, world_size=dp * tp)
    return {
        'dp': dp,
        'tp': tp,
        'role': role,
        'pod_ip1': pod_ip1,
        'pod_ip2': pod_ip2,
        'parallel_config': parallel_config,
    }


def _cleanup_singletons():
    """Clean up singleton instances to ensure test isolation"""
    singletons_to_cleanup = [InstanceAssembler, InstanceManager, InstanceCircuitBreaker]

    for singleton_cls in singletons_to_cleanup:
        if singleton_cls in ThreadSafeSingleton._instances:
            instance = ThreadSafeSingleton._instances[singleton_cls]
            try:
                if hasattr(instance, 'stop'):
                    instance.stop()
            except Exception:
                pass  # Ignore errors during cleanup
            del ThreadSafeSingleton._instances[singleton_cls]


@pytest.fixture(autouse=True)
def cleanup_singletons():
    """Auto cleanup singletons before and after each test"""
    _cleanup_singletons()
    yield
    _cleanup_singletons()


@pytest.fixture
def mock_config():
    """Mock controller config"""
    config = ControllerConfig()
    # Disable ETCD persistence for most tests to avoid complexity
    config.etcd_config.enable_etcd_persistence = False
    config.instance_config.instance_assemble_timeout = 1.0  # Fast timeout for tests
    config.instance_config.instance_assembler_check_interval = 0.1
    config.instance_config.instance_assembler_cmd_send_interval = 0.1
    config.instance_config.send_cmd_retry_times = 3
    return config


@pytest.fixture
def instance_assembler(mock_config):
    """Setup mock assembler with threading mocked to prevent actual thread starts"""
    with patch('threading.Thread') as mock_thread_class:
        mock_thread = MagicMock()
        mock_thread_class.return_value = mock_thread

        with patch('motor.controller.core.instance_assembler.EtcdClient') as mock_etcd_class:
            mock_etcd = MagicMock()
            mock_etcd_class.return_value = mock_etcd

            assembler = InstanceAssembler(mock_config)
            yield assembler


# Helper functions for test data creation
def create_register_msg(job_name: str, pod_ip: str, config: dict, **kwargs) -> RegisterMsg:
    """Create a RegisterMsg with common defaults"""
    defaults = {
        'model_name': "test_model",
        'role': config['role'],
        'business_port': ["8080", "8084"],
        'nm_port': "8088",
        'parallel_config': config['parallel_config'],
        'enable_multi_endpoints': True,
        'device_num': 2 * config['tp'],  # device count based on tp size
    }
    defaults.update(kwargs)

    return RegisterMsg(job_name=job_name, pod_ip=pod_ip, **defaults)


def create_dp_rank_msg(job_name: str, pod_ip: str, dp_size: int = 2, nnodes: int = 1) -> RegisterMsg:
    """RegisterMsg for a single-node DP group: one endpoint (one DP rank) per pod."""
    return RegisterMsg(
        job_name=job_name,
        model_name="test_model",
        role="prefill",
        pod_ip=pod_ip,
        business_port=["8080"],
        nm_port="8088",
        parallel_config=ParallelConfig(dp_size=dp_size, tp_size=1, local_world_size=1, world_size=dp_size),
        enable_multi_endpoints=True,
        device_num=1,
        nnodes=nnodes,
    )


def create_multi_rank_msg(job_name: str, pod_ip: str, dp_size: int = 4, ranks_per_pod: int = 2) -> RegisterMsg:
    """RegisterMsg for a single-node DP group whose pod owns several DP ranks."""
    return RegisterMsg(
        job_name=job_name,
        model_name="test_model",
        role="prefill",
        pod_ip=pod_ip,
        business_port=[str(8080 + 4 * index) for index in range(ranks_per_pod)],
        nm_port="8088",
        parallel_config=ParallelConfig(
            dp_size=dp_size,
            tp_size=ranks_per_pod,
            local_world_size=ranks_per_pod,
            world_size=dp_size * ranks_per_pod,
        ),
        enable_multi_endpoints=True,
        device_num=ranks_per_pod * ranks_per_pod,
    )


def create_reregister_msg(job_name: str, pod_ip: str, instance_id: int, config: dict, endpoints: list) -> ReregisterMsg:
    """Create a ReregisterMsg with common defaults"""
    # Convert endpoints dict to list if needed
    if isinstance(endpoints, dict):
        endpoints_list = list(endpoints.values())
    else:
        endpoints_list = endpoints

    return ReregisterMsg(
        job_name=job_name,
        model_name="test_model",
        instance_id=instance_id,
        role=config['role'],
        pod_ip=pod_ip,
        nm_port="8088",
        parallel_config=config['parallel_config'],
        endpoints=endpoints_list,
        enable_multi_endpoints=True,
    )


def create_adopt_msg(
    job_name: str,
    pod_ip: str,
    config: dict,
    ports: tuple[str, ...] = ("8080", "8084"),
    **kwargs,
) -> AdoptInstanceMsg:
    """Create a third-party adoption message with Controller-allocated endpoint ids."""
    defaults = {
        "model_name": "test_model",
        "role": config["role"],
        "parallel_config": config["parallel_config"],
        "agent_port": "8088",
        "agent_type": "external",
        "node_rank": 0,
        "endpoints": [AdoptEndpointSpec(business_port=port) for port in ports],
    }
    defaults.update(kwargs)
    return AdoptInstanceMsg(job_name=job_name, pod_ip=pod_ip, **defaults)


def test_build_endpoints_preserves_bootstrap_port(instance_assembler, test_config):
    msg = create_register_msg(
        "native-transfer",
        test_config["pod_ip1"],
        test_config,
        bootstrap_port=9100,
    )

    endpoints = instance_assembler._build_multi_endpoints(msg, [0, 1])

    assert endpoints
    for endpoint in endpoints.values():
        assert endpoint.bootstrap_port == 9100


def test_build_multi_endpoints_slices_physical_device_ids_per_dp(instance_assembler, test_config):
    """Each DP endpoint owns only its TP/PP device slice from physical_device_ids."""
    msg = create_register_msg(
        "decode",
        test_config["pod_ip1"],
        test_config,
        physical_device_ids=["14", "15", "6", "7"],
    )

    endpoints = instance_assembler._build_multi_endpoints(msg, [0, 1])

    assert [[device.device_id for device in endpoint.device_infos] for endpoint in endpoints.values()] == [
        ["14", "15"],
        ["6", "7"],
    ]
    assert list(endpoints.keys()) == [endpoint.id for endpoint in endpoints.values()] == [0, 1]


def test_build_multi_endpoints_keys_by_global_id(instance_assembler, test_config):
    """Pod endpoint maps are keyed by global Endpoint.id, not the local 0..n-1 index."""
    msg = create_register_msg(test_config.get("job_name", "decode"), test_config["pod_ip1"], test_config)
    endpoints = instance_assembler._build_multi_endpoints(msg, [4, 5])
    assert list(endpoints.keys()) == [4, 5]
    assert [ep.id for ep in endpoints.values()] == [4, 5]


def test_build_single_endpoint_keys_by_global_id(instance_assembler, test_config):
    msg = create_register_msg(test_config.get("job_name", "decode"), test_config["pod_ip1"], test_config)
    endpoints = instance_assembler._build_single_endpoint(msg, 3)
    assert list(endpoints.keys()) == [3]
    assert endpoints[3].id == 3


def test_build_endpoints_keep_reported_kv_event_ports(instance_assembler, test_config):
    msg = create_register_msg(
        test_config.get("job_name", "decode"),
        test_config["pod_ip1"],
        test_config,
        kv_events_port=5557,
        kv_replay_port=6667,
    )
    single = instance_assembler._build_single_endpoint(msg, 0)
    assert single[0].kv_events_port == 5557
    assert single[0].kv_replay_port == 6667
    multi = instance_assembler._build_multi_endpoints(msg, [0, 1])
    assert multi[0].kv_events_port == 5557
    assert multi[1].kv_events_port == 5558
    assert multi[1].kv_replay_port == 6668


def register_instance_with_pods(assembler: InstanceAssembler, job_name: str, config: dict, pod_count: int = 2) -> bool:
    """Register pods for an instance and return whether assembly is complete"""
    pod_ips = [f"127.0.0.{i + 1}" for i in range(pod_count)]

    for pod_ip in pod_ips:
        msg = create_register_msg(job_name, pod_ip, config)
        result = assembler.register(msg)
        assert result == 0

    # Try to assemble with mocked endpoint health check
    if job_name in assembler.instances:
        metadata = assembler.instances[job_name]
        with patch.object(assembler, '_filter_abnormal_endpoints'):
            assembler._assemble_instance(metadata)
        return metadata.register_status == RegisterStatus.ASSEMBLED

    return False


def create_assembled_instance(assembler: InstanceAssembler, job_name: str, config: dict) -> AssembleInstanceMetadata:
    """Create and assemble a complete instance"""
    success = register_instance_with_pods(assembler, job_name, config)
    assert success, f"Failed to assemble instance {job_name}"
    return assembler.instances[job_name]


# ===== Basic Functionality Tests =====


def test_initialization(mock_config):
    """Test InstanceAssembler initialization"""
    with patch('threading.Thread'):
        with patch('motor.controller.core.instance_assembler.EtcdClient'):
            assembler = InstanceAssembler(mock_config)

            assert assembler.etcd_config is mock_config.etcd_config
            assert assembler.ins_id_cnt == 1
            assert len(assembler.instances) == 0
            assert not assembler.stop_event.is_set()
            assert assembler._data_version == 0


def test_singleton_behavior(mock_config):
    """Test singleton pattern prevents re-initialization"""
    with patch('threading.Thread'), patch('motor.controller.core.instance_assembler.EtcdClient'):
        assembler1 = InstanceAssembler(mock_config)
        original_timeout = assembler1.instance_assemble_timeout

        # Create a different config and try to create another instance
        different_config = ControllerConfig()
        different_config.instance_config.instance_assemble_timeout = 999
        assembler2 = InstanceAssembler(different_config)

        # Should return the same instance
        assert assembler1 is assembler2
        # Config should not be changed by second initialization
        assert assembler1.instance_assemble_timeout == original_timeout


def test_init_with_none_config():
    """Test initialization with None config uses default"""
    with patch('threading.Thread'), patch('motor.controller.core.instance_assembler.EtcdClient'):
        assembler = InstanceAssembler(config=None)
        assert assembler.instance_assemble_timeout is not None
        assert hasattr(assembler, 'instance_assemble_timeout')


def test_register_new_instance(instance_assembler, test_config):
    """Registration retains the Pod UID for identity-scoped recovery."""
    job_name = "test_job"
    msg = create_register_msg(job_name, test_config['pod_ip1'], test_config, pod_uid="original-pod-uid")

    result = instance_assembler.register(msg)

    assert result == 0
    assert job_name in instance_assembler.instances
    metadata = instance_assembler.instances[job_name]
    assert metadata.register_status == RegisterStatus.NOT_REGISTERED  # Initial state
    assert metadata.instance.job_name == job_name
    assert metadata.instance.id == 1  # First instance
    assert instance_assembler.ins_id_cnt == 2
    # Verify endpoints and node managers were added
    assert len(metadata.instance.endpoints) == 1
    assert len(metadata.instance.node_managers) == 1
    assert metadata.instance.node_managers[0].pod_uid == "original-pod-uid"
    # Restarting with migration disabled preserves the member and deduplicates after model validation.
    metadata.instance.add_node_mgr(msg.pod_ip, msg.nm_port, str(msg.device_num))
    members = metadata.instance.model_dump()["node_managers"]
    assert len(members) == 1
    assert members[0]["pod_ip"] == msg.pod_ip
    assert members[0]["port"] == msg.nm_port
    assert members[0]["device_num"] == msg.device_num
    assert "pod_uid" not in members[0]


def test_register_existing_instance(instance_assembler, test_config):
    """Test registering additional pods to existing instance"""
    job_name = "test_job"

    # First registration
    msg1 = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    result1 = instance_assembler.register(msg1)
    assert result1 == 0
    assert len(instance_assembler.instances) == 1

    # Second registration to same instance
    msg2 = create_register_msg(job_name, test_config['pod_ip2'], test_config)
    result2 = instance_assembler.register(msg2)
    assert result2 == 0

    # Should still be only one instance entry
    assert len(instance_assembler.instances) == 1
    metadata = instance_assembler.instances[job_name]
    assert len(metadata.instance.endpoints) == 2  # Two pods registered


def endpoint_ids(metadata: AssembleInstanceMetadata) -> list[int]:
    """Endpoint ids currently held by an assembling instance."""
    return sorted(
        endpoint.id for pod_endpoints in metadata.instance.endpoints.values() for endpoint in pod_endpoints.values()
    )


def test_register_replacement_pod_reclaims_missing_dp_rank(instance_assembler):
    """A pod recreated with a new IP must never receive a DP rank >= dp_size.

    Failure sequence: the rank-0 pod dies and is recreated with a new IP while its old
    endpoint still occupies the roster. Counting endpoints handed the replacement rank 1
    and the surviving peer rank 2, so the DP=2 instance assembled as ranks 1 and 2.
    """
    job_name = "dp2_replacement"
    dead_ip, replacement_ip, peer_ip = "127.0.0.1", "127.0.0.11", "127.0.0.2"

    assert instance_assembler.register(create_dp_rank_msg(job_name, dead_ip)) == 0
    metadata = instance_assembler.instances[job_name]
    assert endpoint_ids(metadata) == [0]

    assert instance_assembler.register(create_dp_rank_msg(job_name, replacement_ip)) == 0
    assert endpoint_ids(metadata) == [0, 1]

    # Every DP rank is taken: the peer is rejected instead of receiving rank 2.
    assert instance_assembler.register(create_dp_rank_msg(job_name, peer_ip)) == -1

    def query_status(node_mgr):
        if node_mgr.pod_ip == dead_ip:
            raise RuntimeError("connection refused")
        return {"status": "ok"}

    with patch('motor.controller.core.instance_assembler.NodeManagerApiClient.query_status', side_effect=query_status):
        with patch('motor.controller.core.instance_assembler.InstanceManager') as mock_im_class:
            mock_im_class.return_value = MagicMock()
            instance_assembler._assemble_instance(metadata)
            assert metadata.register_status != RegisterStatus.ASSEMBLED

        # The dead pod is filtered; the rejected peer retries and takes the freed rank.
        assert instance_assembler.register(create_dp_rank_msg(job_name, peer_ip)) == 0
        assert endpoint_ids(metadata) == [0, 1]

        with patch('motor.controller.core.instance_assembler.InstanceManager') as mock_im_class:
            mock_im_class.return_value = MagicMock()
            instance_assembler._assemble_instance(metadata)
            mock_im_class.return_value.add_instance.assert_called_once()

    assert metadata.register_status == RegisterStatus.ASSEMBLED
    assert endpoint_ids(metadata) == [0, 1]


def test_register_fills_lowest_free_dp_rank(instance_assembler):
    """A pod takes the lowest free DP rank instead of the endpoint count."""
    job_name = "dp3_hole"
    victim_ip, survivor_ip, newcomer_ip = "127.0.0.1", "127.0.0.2", "127.0.0.3"

    assert instance_assembler.register(create_dp_rank_msg(job_name, victim_ip, dp_size=3)) == 0
    assert instance_assembler.register(create_dp_rank_msg(job_name, survivor_ip, dp_size=3)) == 0
    metadata = instance_assembler.instances[job_name]
    assert endpoint_ids(metadata) == [0, 1]

    def query_status(node_mgr):
        if node_mgr.pod_ip == victim_ip:
            raise RuntimeError("connection refused")
        return {"status": "ok"}

    with patch('motor.controller.core.instance_assembler.NodeManagerApiClient.query_status', side_effect=query_status):
        instance_assembler._filter_abnormal_endpoints(metadata)

    assert instance_assembler.register(create_dp_rank_msg(job_name, newcomer_ip, dp_size=3)) == 0
    assert endpoint_ids(metadata) == [0, 1]


def test_register_multi_rank_pod_takes_lowest_free_block(instance_assembler):
    """A pod owning several endpoints takes the lowest free block of DP ranks and reuses it."""
    job_name = "dp4_multi_rank"
    dead_ip, survivor_ip, newcomer_ip = "127.0.0.1", "127.0.0.2", "127.0.0.3"

    assert instance_assembler.register(create_multi_rank_msg(job_name, dead_ip)) == 0
    metadata = instance_assembler.instances[job_name]
    assert endpoint_ids(metadata) == [0, 1]

    assert instance_assembler.register(create_multi_rank_msg(job_name, survivor_ip)) == 0
    assert endpoint_ids(metadata) == [0, 1, 2, 3]

    # All four ranks are taken: another two-rank pod is rejected instead of overflowing.
    assert instance_assembler.register(create_multi_rank_msg(job_name, newcomer_ip)) == -1

    def query_status(node_mgr):
        if node_mgr.pod_ip == dead_ip:
            raise RuntimeError("connection refused")
        return {"status": "ok"}

    with patch('motor.controller.core.instance_assembler.NodeManagerApiClient.query_status', side_effect=query_status):
        instance_assembler._filter_abnormal_endpoints(metadata)

    # The freed two-rank block is reused as a block, keeping the rank set canonical.
    assert instance_assembler.register(create_multi_rank_msg(job_name, newcomer_ip)) == 0
    assert endpoint_ids(metadata) == [0, 1, 2, 3]


def test_register_multi_rank_pod_duplicate_keeps_block(instance_assembler):
    """A duplicate registration of a multi-rank pod keeps its endpoint block."""
    job_name = "dp4_multi_rank_duplicate"
    pod_ip = "127.0.0.2"

    assert instance_assembler.register(create_multi_rank_msg(job_name, pod_ip)) == 0
    metadata = instance_assembler.instances[job_name]
    assert endpoint_ids(metadata) == [0, 1]

    assert instance_assembler.register(create_multi_rank_msg(job_name, pod_ip)) == 0
    assert endpoint_ids(metadata) == [0, 1]
    assert metadata.instance.get_endpoints_num() == 2


def test_rejected_registration_does_not_refresh_register_timestamp(instance_assembler):
    """A rejected retry must not extend the assemble timeout of a stuck instance."""
    job_name = "dp2_reject_timestamp"
    dead_ip, replacement_ip, peer_ip = "127.0.0.1", "127.0.0.11", "127.0.0.2"

    assert instance_assembler.register(create_dp_rank_msg(job_name, dead_ip)) == 0
    assert instance_assembler.register(create_dp_rank_msg(job_name, replacement_ip)) == 0
    metadata = instance_assembler.instances[job_name]

    time.sleep(0.01)
    timestamp_before_rejection = metadata.register_timestamp
    assert instance_assembler.register(create_dp_rank_msg(job_name, peer_ip)) == -1
    assert metadata.register_timestamp == timestamp_before_rejection

    # A duplicate from an already registered pod still refreshes it (the pod is alive).
    time.sleep(0.01)
    assert instance_assembler.register(create_dp_rank_msg(job_name, replacement_ip)) == 0
    assert metadata.register_timestamp > timestamp_before_rejection


def test_register_duplicate_pod_keeps_endpoint_ids(instance_assembler):
    """A duplicate registration from the same pod keeps its endpoint ids and count."""
    job_name = "dp2_duplicate"
    pod_ip = "127.0.0.2"

    assert instance_assembler.register(create_dp_rank_msg(job_name, pod_ip)) == 0
    metadata = instance_assembler.instances[job_name]
    assert endpoint_ids(metadata) == [0]

    assert instance_assembler.register(create_dp_rank_msg(job_name, pod_ip)) == 0
    assert endpoint_ids(metadata) == [0]
    assert metadata.instance.get_endpoints_num() == 1


def test_register_cross_node_pcp_keeps_count_based_endpoint_ids(instance_assembler):
    """Cross-node PCP numbers endpoints as node indices; dp_size must not cap them."""
    job_name = "pcp_nodes"

    for pod_ip in ["127.0.0.1", "127.0.0.2", "127.0.0.3", "127.0.0.4"]:
        assert instance_assembler.register(create_dp_rank_msg(job_name, pod_ip, dp_size=2, nnodes=2)) == 0

    metadata = instance_assembler.instances[job_name]
    assert endpoint_ids(metadata) == [0, 1, 2, 3]


def test_register_rejects_inconsistent_ft_capability(instance_assembler, test_config):
    capability = FtCapabilitySnapshot(
        enabled=True,
        scale_down_supported=True,
        external_lb=True,
    )
    first = create_register_msg(
        "test_job",
        test_config["pod_ip1"],
        test_config,
        ft_capability=capability,
    )
    assert instance_assembler.register(first) == 0

    second = create_register_msg(
        "test_job",
        test_config["pod_ip2"],
        test_config,
        ft_capability=FtCapabilitySnapshot(),
    )

    assert instance_assembler.register(second) == -1
    metadata = instance_assembler.instances["test_job"]
    assert metadata.instance.ft_capability == capability
    assert not metadata.instance.has_node_mgr(test_config["pod_ip2"])


def _seed_scaled_down_instance(test_config: dict, capability: FtCapabilitySnapshot) -> Instance:
    """ACTIVE instance missing the high DP ranks, ready for a replacement pod."""
    from motor.controller.fault_tolerance.engine_recovery.runtime import FtPhase, get_ft_runtime_store

    instance = Instance(
        job_name="test_job",
        model_name="test_model",
        id=11,
        role=test_config["role"],
        status=InsStatus.ACTIVE,
        parallel_config=test_config["parallel_config"],
        ft_capability=capability,
        enable_multi_endpoints=True,
    )
    instance.add_node_mgr(test_config["pod_ip1"], "8088", device_num=2 * test_config["tp"])
    instance.add_endpoints(
        test_config["pod_ip1"],
        {
            0: Endpoint(id=0, ip=test_config["pod_ip1"], business_port="8080"),
            1: Endpoint(id=1, ip=test_config["pod_ip1"], business_port="8084"),
        },
    )
    InstanceManager().add_instance(instance)
    store = get_ft_runtime_store()
    store.set_persist_callback(None)
    store.clear()
    store.transition(
        instance.id,
        phase=FtPhase.SCALED_DOWN_RUNNING,
        original_dp_ranks=[0, 1, 2, 3],
    )
    return instance


def _enable_scale_up(instance_assembler) -> None:
    instance_assembler.enable_dp_scale_up = True


def test_join_assembled_rejected_when_scale_up_disabled(instance_assembler, test_config):
    """Scale-up off: an assembled instance rejects a replacement and a repeat register."""
    capability = FtCapabilitySnapshot(enabled=True, scale_down_supported=True, external_lb=True)
    instance = _seed_scaled_down_instance(test_config, capability)
    replacement = create_register_msg(
        "test_job",
        test_config["pod_ip2"],
        test_config,
        ft_capability=capability.model_copy(),
    )
    repeat = create_register_msg(
        "test_job",
        test_config["pod_ip1"],
        test_config,
        ft_capability=capability.model_copy(),
    )

    reregister = create_reregister_msg(
        "test_job",
        test_config["pod_ip2"],
        instance_id=instance.id,
        config=test_config,
        endpoints=[Endpoint(id=2, ip=test_config["pod_ip2"], business_port="8080")],
    )
    reregister.ft_capability = capability.model_copy()

    assert instance_assembler.register(replacement) == -1
    assert instance_assembler.register(repeat) == -1
    assert instance_assembler.reregister(reregister) == -1
    assert not instance.has_node_mgr(test_config["pod_ip2"])
    assert test_config["pod_ip2"] not in instance.endpoints


def test_reregister_join_rejects_inconsistent_ft_capability(instance_assembler, test_config):
    _enable_scale_up(instance_assembler)
    capability = FtCapabilitySnapshot(enabled=True, scale_down_supported=True, external_lb=True)
    instance = _seed_scaled_down_instance(test_config, capability)
    msg = create_reregister_msg(
        "test_job",
        test_config["pod_ip2"],
        instance_id=instance.id,
        config=test_config,
        endpoints=[Endpoint(id=2, ip=test_config["pod_ip2"], business_port="8080")],
    )
    msg.ft_capability = FtCapabilitySnapshot()

    assert instance_assembler.reregister(msg) == -1
    assert not instance.has_node_mgr(test_config["pod_ip2"])
    assert test_config["pod_ip2"] not in instance.endpoints


def test_reregister_join_accepts_matching_ft_capability(instance_assembler, test_config):
    """A scaled-down instance accepts a reregistered pod that carries endpoints."""
    _enable_scale_up(instance_assembler)
    capability = FtCapabilitySnapshot(enabled=True, scale_down_supported=True, external_lb=True)
    instance = _seed_scaled_down_instance(test_config, capability)
    msg = create_reregister_msg(
        "test_job",
        test_config["pod_ip2"],
        instance_id=instance.id,
        config=test_config,
        endpoints=[
            Endpoint(id=8, ip=test_config["pod_ip2"], business_port="18000"),
            Endpoint(id=9, ip=test_config["pod_ip2"], business_port="18002"),
        ],
    )
    msg.ft_capability = capability.model_copy()
    msg.device_num = 2 * test_config["tp"]
    msg.pod_uid = "joined-pod-uid"

    with patch.object(instance_assembler, "_send_replacement_start_command", return_value=True):
        assert instance_assembler.reregister(msg) == 0

    joined = instance.endpoints[test_config["pod_ip2"]]
    joined_manager = next(nm for nm in instance.get_node_managers() if nm.pod_ip == test_config["pod_ip2"])
    assert joined_manager.pod_uid == "joined-pod-uid"
    assert set(joined) == {2, 3}
    assert joined[2].business_port == "18000"
    assert joined[3].business_port == "18002"


def test_recovery_roster_survives_controller_restart(instance_assembler, test_config):
    """A restarted Controller keeps the Pod that replaced a scaled-down rank."""
    import json

    from motor.controller.fault_tolerance.engine_recovery.runtime import FtPhase, get_ft_runtime_store
    from motor.controller.fault_tolerance.pod_lifecycle import PodLifecycle

    class MemoryEtcd:
        """In-memory stand-in for the ETCD prefix used by persist/restore."""

        def __init__(self):
            self.store = {}
            self.writes = 0

        def persist_data(self, key_prefix, data):
            self.store[key_prefix] = json.loads(json.dumps(data))
            self.writes += 1
            return True

        def restore_data(self, key_prefix, model_class=None):
            raw = self.store.get(key_prefix)
            if not raw:
                return None
            if model_class is None:
                return raw
            return {key: model_class(**value) for key, value in raw.items()}

    old_ip = "10.0.0.1"
    survivor_ip = "10.0.0.2"
    new_ip = "10.0.0.3"
    capability = FtCapabilitySnapshot(enabled=True, scale_down_supported=True, external_lb=True)
    instance = Instance(
        job_name="test_job",
        model_name="test_model",
        id=11,
        role=test_config["role"],
        status=InsStatus.ACTIVE,
        parallel_config=test_config["parallel_config"],
        ft_capability=capability,
        enable_multi_endpoints=True,
    )
    for ip, ranks in ((old_ip, (0, 1)), (survivor_ip, (2, 3))):
        instance.add_node_mgr(ip, "8088", device_num=2 * test_config["tp"])
        instance.add_endpoints(
            ip,
            {
                rank: Endpoint(
                    id=rank,
                    ip=ip,
                    business_port="8080" if rank % 2 == 0 else "8084",
                    status=EndpointStatus.NORMAL,
                )
                for rank in ranks
            },
        )

    config = ControllerConfig()
    config.etcd_config.enable_etcd_persistence = True
    manager = InstanceManager(config)
    memory = MemoryEtcd()
    manager.etcd_client = memory
    manager.add_instance(instance)
    assert manager.persist_data() is True
    writes_after_old_roster = memory.writes

    now = time.time()
    for pod_endpoints in instance.endpoints.values():
        for endpoint in pod_endpoints.values():
            endpoint.status = EndpointStatus.NORMAL
            endpoint.hb_timestamp = now
    assert manager._handle_state_transition(instance) is True
    assert instance.status == InsStatus.ACTIVE
    assert memory.writes == writes_after_old_roster

    store = get_ft_runtime_store()
    store.set_persist_callback(None)
    store.clear()
    store.transition(instance.id, phase=FtPhase.SCALED_DOWN_RUNNING, original_dp_ranks=[0, 1, 2, 3])
    with patch("motor.controller.fault_tolerance.pod_lifecycle.NodeManagerApiClient.stop", return_value=True):
        PodLifecycle.stop_recyclable_pods(instance, [old_ip])

    _enable_scale_up(instance_assembler)
    msg = create_register_msg(
        "test_job",
        new_ip,
        test_config,
        ft_capability=capability.model_copy(),
        business_port=["18000", "18002"],
    )
    with patch.object(instance_assembler, "_send_replacement_start_command", return_value=True):
        assert instance_assembler.register(msg) == 0

    def roster_of(target):
        return {(endpoint.ip, endpoint.id) for endpoint in target.get_all_endpoints(include_headless=True)}

    expected = {(survivor_ip, 2), (survivor_ip, 3), (new_ip, 0), (new_ip, 1)}
    assert roster_of(instance) == expected
    assert manager.restore_data() is True
    restored = manager.get_instance(instance.id)
    assert restored is not None
    assert restored.status == InsStatus.ACTIVE
    assert roster_of(restored) == expected


def test_replacement_start_command_uses_registered_device_ids(instance_assembler, test_config):
    """A cross-server joiner starts with its own physical device ids."""
    from motor.controller.api_client.node_manager_api_client import NodeManagerApiClient

    _enable_scale_up(instance_assembler)
    capability = FtCapabilitySnapshot(enabled=True, scale_down_supported=True, external_lb=True)
    instance = _seed_scaled_down_instance(test_config, capability)
    survivor = instance.endpoints[test_config["pod_ip1"]][0]
    survivor.device_infos = [
        DeviceInfo(device_id="0", rank_id="0"),
        DeviceInfo(device_id="1", rank_id="1"),
    ]
    instance.endpoints[test_config["pod_ip1"]][1].device_infos = [
        DeviceInfo(device_id="2", rank_id="2"),
        DeviceInfo(device_id="3", rank_id="3"),
    ]
    joiner_ip = "10.0.0.9"
    msg = create_register_msg(
        "test_job",
        joiner_ip,
        test_config,
        ft_capability=capability.model_copy(),
        physical_device_ids=["4", "5", "6", "7"],
        nm_port="9000",
    )
    captured = {}

    def capture(_node_mgr, start_cmd):
        captured["cmd"] = start_cmd
        return True

    with patch.object(NodeManagerApiClient, "send_start_command", side_effect=capture):
        assert instance_assembler.register(msg) == 0

    cmd = captured["cmd"]
    assert not hasattr(cmd, "ranktable")
    assert [device.device_id for endpoint in cmd.endpoints for device in endpoint.device_infos] == [
        "4",
        "5",
        "6",
        "7",
    ]
    assert cmd.extra_env == {"VLLM_ELASTIC_EP_SCALE_UP_LAUNCH": "1"}


def test_register_already_assembled_instance(instance_assembler, test_config):
    """Test registering to an already assembled instance returns -1"""
    job_name = "test_job"

    # Create and assemble complete instance
    metadata = create_assembled_instance(instance_assembler, job_name, test_config)

    # For new registration, instance stays in assembler with ASSEMBLED status waiting for start command
    # Only when start command is sent successfully, it gets removed
    assert job_name in instance_assembler.instances
    assert metadata.register_status == RegisterStatus.ASSEMBLED

    # Mock successful start command to remove it from assembler
    def stop_sleep(*args, **kwargs):
        raise RuntimeError("Stop iteration")

    with patch(
        'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command', return_value=True
    ):
        with patch.object(instance_assembler.work_condition, 'wait', side_effect=stop_sleep):
            try:
                instance_assembler._start_commmand_sender()
            except RuntimeError as e:
                if "Stop iteration" not in str(e):
                    raise

    # Now instance should be removed from assembler
    assert job_name not in instance_assembler.instances

    # Now try to register again - should return -1 since the instance is fully managed (ACTIVE)
    InstanceManager().get_instance_by_job_name(job_name).update_instance_status(InsStatus.ACTIVE)
    msg = create_register_msg(job_name, "127.0.0.3", test_config)
    result = instance_assembler.register(msg)
    assert result == -1


def test_reregister_new_instance(instance_assembler, test_config):
    """Test reregistering a new instance"""
    job_name = "test_reregister"

    # Build endpoints for reregister
    reg_msg = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    endpoints = instance_assembler._build_single_endpoint(reg_msg, 0)

    msg = create_reregister_msg(
        job_name, test_config['pod_ip1'], instance_id=5, config=test_config, endpoints=endpoints
    )
    msg.pod_uid = "pod-uid-after-controller-restart"
    result = instance_assembler.reregister(msg)

    assert result == 0
    assert job_name in instance_assembler.instances
    metadata = instance_assembler.instances[job_name]
    assert metadata.register_status == RegisterStatus.NOT_REGISTERED  # Initial state
    assert metadata.is_reregister is True
    assert metadata.instance.id == 5
    assert metadata.instance.node_managers[0].pod_uid == "pod-uid-after-controller-restart"
    assert instance_assembler.ins_id_cnt == 6  # instance_id + 1


def test_reregister_already_assembled_instance(instance_assembler, test_config):
    """Test reregistering to an already assembled instance returns -1"""
    job_name = "test_reregister"

    # First reregister and assemble (multi-endpoint mode: 2 pods × 2 endpoints = 4 endpoints)
    reg_msg = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    endpoints = instance_assembler._build_multi_endpoints(reg_msg, [0, 1])
    msg = create_reregister_msg(
        job_name, test_config['pod_ip1'], instance_id=0, config=test_config, endpoints=endpoints
    )
    result = instance_assembler.reregister(msg)
    assert result == 0

    # Register second pod to complete assembly
    reg_msg2 = create_register_msg(job_name, test_config['pod_ip2'], test_config)
    endpoints2 = instance_assembler._build_multi_endpoints(reg_msg2, [2, 3])
    msg2 = create_reregister_msg(
        job_name, test_config['pod_ip2'], instance_id=0, config=test_config, endpoints=endpoints2
    )
    result2 = instance_assembler.reregister(msg2)
    assert result2 == 0

    # Assemble the instance (mock endpoint filtering for reregistration)
    metadata = instance_assembler.instances[job_name]
    with patch.object(instance_assembler, '_filter_abnormal_endpoints'):
        instance_assembler._assemble_instance(metadata)

    # Verify instance is assembled and moved to InstanceManager
    assert job_name not in instance_assembler.instances

    # Try to reregister again
    InstanceManager().get_instance_by_job_name(job_name).update_instance_status(InsStatus.ACTIVE)
    msg3 = create_reregister_msg(job_name, "127.0.0.3", instance_id=0, config=test_config, endpoints=endpoints)
    result3 = instance_assembler.reregister(msg3)
    assert result3 == -1


def test_eval_register_status(instance_assembler, test_config):
    """Test _eval_register_status for different scenarios"""
    job_name_new = "test_new"
    job_name_assembling = "test_assembling"
    job_name_active = "test_active"
    job_name_adopted = "test_adopted"
    job_name_inactive_native = "test_inactive_native"

    # Test NOT_REGISTERED
    status = instance_assembler._eval_register_status(job_name_new)
    assert status == RegisterStatus.NOT_REGISTERED

    # Test ASSEMBLING
    msg = create_register_msg(job_name_assembling, test_config['pod_ip1'], test_config)
    instance_assembler.register(msg)
    status = instance_assembler._eval_register_status(job_name_assembling)
    assert status == RegisterStatus.ASSEMBLING

    # ACTIVE native instance owns the job_name
    active = Instance(job_name=job_name_active, model_name="test_model", id=101, role=test_config["role"])
    active.status = InsStatus.ACTIVE
    InstanceManager().add_instance(active)
    assert instance_assembler._eval_register_status(job_name_active) == RegisterStatus.ASSEMBLED

    # Adopted instance owns the job_name in every live state
    adopted = Instance(
        job_name=job_name_adopted,
        model_name="test_model",
        id=102,
        role=test_config["role"],
        status=InsStatus.INITIAL,
    )
    adopted.add_node_mgr("127.0.0.10", "8088", agent_type="external")
    InstanceManager().add_instance(adopted)
    assert instance_assembler._eval_register_status(job_name_adopted) == RegisterStatus.ASSEMBLED

    # Native INACTIVE instance keeps the historical reassembly path
    native_inactive = Instance(
        job_name=job_name_inactive_native,
        model_name="test_model",
        id=103,
        role=test_config["role"],
        status=InsStatus.INACTIVE,
    )
    native_inactive.add_node_mgr("127.0.0.11", "8088")
    InstanceManager().add_instance(native_inactive)
    assert instance_assembler._eval_register_status(job_name_inactive_native) == RegisterStatus.NOT_REGISTERED


def test_assembly_incomplete_instance(instance_assembler, test_config):
    """Test assembly of incomplete instance (not enough endpoints)"""
    job_name = "test_incomplete"

    # Register only one pod
    msg = create_register_msg(job_name, test_config['pod_ip1'], test_config, business_port=["8080"])
    instance_assembler.register(msg)

    metadata = instance_assembler.instances[job_name]
    original_status = metadata.register_status

    # Try to assemble (mock endpoint filtering)
    with patch.object(instance_assembler, '_filter_abnormal_endpoints'):
        instance_assembler._assemble_instance(metadata)

    # Should remain in assembling state
    assert metadata.register_status == original_status
    assert job_name in instance_assembler.instances


def test_assembly_complete_instance_new_registration(instance_assembler, test_config):
    """Test assembly of complete instance (new registration)"""
    job_name = "test_complete_new"

    # Create assembled instance
    metadata = create_assembled_instance(instance_assembler, job_name, test_config)

    # Should be assembled but still in instances (waiting for start command)
    assert metadata.register_status == RegisterStatus.ASSEMBLED
    assert job_name in instance_assembler.instances

    # Verify instance was added to InstanceManager
    instance_manager = InstanceManager()
    assert instance_manager.has_instance_by_job_name(job_name)


def test_assembly_complete_instance_reregistration(instance_assembler, test_config):
    """Test assembly of complete instance (reregistration)"""
    job_name = "test_complete_reregister"

    # Build endpoints for reregistration (multi-endpoint mode: 2 pods × 2 endpoints = 4 endpoints)
    reg_msg1 = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    reg_msg2 = create_register_msg(job_name, test_config['pod_ip2'], test_config)

    endpoints1 = instance_assembler._build_multi_endpoints(reg_msg1, [0, 1])
    endpoints2 = instance_assembler._build_multi_endpoints(reg_msg2, [2, 3])

    # Reregister both pods
    msg1 = create_reregister_msg(job_name, test_config['pod_ip1'], 0, config=test_config, endpoints=endpoints1)
    msg2 = create_reregister_msg(job_name, test_config['pod_ip2'], 0, config=test_config, endpoints=endpoints2)

    instance_assembler.reregister(msg1)
    instance_assembler.reregister(msg2)

    metadata = instance_assembler.instances[job_name]
    assert metadata.is_reregister is True

    # Assemble (mock endpoint filtering for reregistration)
    with patch.object(instance_assembler, '_filter_abnormal_endpoints'):
        instance_assembler._assemble_instance(metadata)

    # For reregistration, instance should be removed from assembler after assembly
    assert job_name not in instance_assembler.instances

    # Verify instance was added to InstanceManager
    instance_manager = InstanceManager()
    assert instance_manager.has_instance_by_job_name(job_name)


@patch('motor.controller.core.instance_assembler.NodeManagerApiClient.query_status')
def test_assembly_timeout(mock_query_status, instance_assembler, test_config):
    """Test instance assembly timeout"""
    job_name = "test_timeout"

    # Mock NodeManagerApiClient.query_status to avoid network calls
    mock_query_status.return_value = {"status": True}

    # Set short timeout for faster test execution
    instance_assembler.instance_assemble_timeout = 0.05

    # Register incomplete instance
    msg = create_register_msg(job_name, test_config['pod_ip1'], test_config, business_port=["8080"])
    instance_assembler.register(msg)

    time.sleep(0.06)

    # Try to assemble - should remove timed out instance
    metadata = instance_assembler.instances[job_name]
    instance_assembler._assemble_instance(metadata)

    # Instance should be removed due to timeout
    assert job_name not in instance_assembler.instances


def test_send_start_command_success(instance_assembler, test_config):
    """Test successful start command sending"""
    job_name = "test_start_success"

    # Create assembled instance
    metadata = create_assembled_instance(instance_assembler, job_name, test_config)

    # Mock successful API calls
    with patch(
        'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command'
    ) as mock_send:
        mock_send.return_value = True

        result = instance_assembler._send_start_command(metadata)

        assert result is True
        # Should be called for each node manager
        assert mock_send.call_count == len(metadata.instance.node_managers)


def test_send_start_command_partial_failure(instance_assembler, test_config):
    """Test start command with partial failure"""
    job_name = "test_start_partial_failure"

    # Create assembled instance
    metadata = create_assembled_instance(instance_assembler, job_name, test_config)

    # Mock partial failure
    call_count = 0

    def side_effect(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return call_count == 1  # First call succeeds, second fails

    with patch(
        'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command'
    ) as mock_send:
        mock_send.side_effect = side_effect

        result = instance_assembler._send_start_command(metadata)

        assert result is False  # Should return False if any fails
        assert mock_send.call_count == len(metadata.instance.node_managers)


def test_send_start_command_master_and_node_rank_follow_dp_rank(instance_assembler):
    """DP master is the pod owning rank 0, even when it registered after rank 1.

    Reschedule sequence: the faulty pod's extra registration holds rank 0, the healthy
    slot's replacement registers while that dead endpoint is still in the roster (so it
    takes rank 1), the filter drops the dead pod, and the faulty slot's replacement then
    takes the freed rank 0. Registration order is [rank 1, rank 0].
    """
    job_name = "dp2_master_by_rank"
    dead_ip, rank1_ip, rank0_ip = "127.0.0.1", "127.0.0.2", "127.0.0.12"

    assert instance_assembler.register(create_dp_rank_msg(job_name, dead_ip)) == 0
    metadata = instance_assembler.instances[job_name]
    assert instance_assembler.register(create_dp_rank_msg(job_name, rank1_ip)) == 0
    assert endpoint_ids(metadata) == [0, 1]

    # The assembler loop already filtered the dead pod before this registration.
    metadata.instance.del_endpoints(dead_ip)
    metadata.instance.del_node_mgr(dead_ip, "8088")
    assert instance_assembler.register(create_dp_rank_msg(job_name, rank0_ip)) == 0
    assert endpoint_ids(metadata) == [0, 1]

    sent = {}

    def capture_call(node_mgr, start_cmd_msg):
        sent[node_mgr.pod_ip] = (start_cmd_msg.master_dp_ip, start_cmd_msg.node_rank)
        return True

    with patch(
        'motor.controller.core.instance_assembler.NodeManagerApiClient.send_start_command', side_effect=capture_call
    ):
        assert instance_assembler._send_start_command(metadata)

    assert sent[rank0_ip] == (rank0_ip, 0)
    assert sent[rank1_ip] == (rank0_ip, 1)


def test_send_start_command_no_endpoints(instance_assembler, test_config):
    """Test start command when some node managers have no endpoints"""
    # Create instance with node managers but only one has endpoints
    instance = Instance(
        job_name="test_no_endpoints",
        model_name="test_model",
        id=1,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )

    # Add node managers
    instance.add_node_mgr("127.0.0.1", "8088")
    instance.add_node_mgr("127.0.0.2", "8089")

    # Only add endpoints for first node manager
    reg_msg = create_register_msg("test", "127.0.0.1", test_config)
    pod_endpoints = instance_assembler._build_single_endpoint(reg_msg, 0)
    instance.add_endpoints("127.0.0.1", pod_endpoints)

    metadata = AssembleInstanceMetadata(instance=instance)

    with patch(
        'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command'
    ) as mock_send:
        mock_send.return_value = True

        result = instance_assembler._send_start_command(metadata)

        assert result is True
        # Should only be called for node manager with endpoints
        assert mock_send.call_count == 1


def test_start_command_sender_success(instance_assembler, test_config):
    """Test _start_command_sender removes instance after successful start"""
    job_name = "test_sender_success"

    # Create assembled instance
    create_assembled_instance(instance_assembler, job_name, test_config)

    # Mock successful send
    def stop_sleep(*args, **kwargs):
        raise RuntimeError("Stop iteration")

    with patch(
        'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command'
    ) as mock_send:
        mock_send.return_value = True

        # Mock work_condition.wait to stop after one iteration
        with patch.object(instance_assembler.work_condition, 'wait', side_effect=stop_sleep):
            try:
                instance_assembler._start_commmand_sender()
            except RuntimeError as e:
                if "Stop iteration" not in str(e):
                    raise

        # Instance should be removed after successful start command
        assert job_name not in instance_assembler.instances


def test_start_command_sender_retry(instance_assembler, test_config):
    """Test _start_command_sender retries on failure"""
    job_name = "test_sender_retry"

    # Create assembled instance
    create_assembled_instance(instance_assembler, job_name, test_config)

    # Mock failed send
    def stop_sleep(*args, **kwargs):
        raise RuntimeError("Stop iteration")

    with patch(
        'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command'
    ) as mock_send:
        mock_send.return_value = False

        # Mock work_condition.wait to stop after one iteration
        with patch.object(instance_assembler.work_condition, 'wait', side_effect=stop_sleep):
            try:
                instance_assembler._start_commmand_sender()
            except RuntimeError as e:
                if "Stop iteration" not in str(e):
                    raise

        # Instance should still be there with incremented retry count
        assert job_name in instance_assembler.instances
        assert instance_assembler.instances[job_name].start_command_send_times == 1


def test_start_command_sender_max_retries(instance_assembler, test_config):
    """Test _start_command_sender removes instance after max retries"""
    job_name = "test_sender_max_retries"

    # Set max retries to 2 (so we can see the retry count increment)
    instance_assembler.send_cmd_retry_times = 2

    # Create assembled instance
    create_assembled_instance(instance_assembler, job_name, test_config)

    # Mock failed sends
    def stop_sleep(*args, **kwargs):
        raise RuntimeError("Stop iteration")

    with patch(
        'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command'
    ) as mock_send:
        mock_send.return_value = False

        # First attempt - should increment retry count
        with patch.object(instance_assembler.work_condition, 'wait', side_effect=stop_sleep):
            try:
                instance_assembler._start_commmand_sender()
            except RuntimeError as e:
                if "Stop iteration" not in str(e):
                    raise

        # Should still be there after first failure, retry count incremented
        assert job_name in instance_assembler.instances
        assert instance_assembler.instances[job_name].start_command_send_times == 1

        # Second attempt - should remove instance since max retries (2) reached
        with patch.object(instance_assembler.work_condition, 'wait', side_effect=stop_sleep):
            try:
                instance_assembler._start_commmand_sender()
            except RuntimeError as e:
                if "Stop iteration" not in str(e):
                    raise

        # Instance should be removed after max retries
        assert job_name not in instance_assembler.instances


def test_persist_data_disabled(mock_config):
    """Test persist_data when ETCD persistence is disabled"""
    # Create assembler with persistence disabled
    mock_config.etcd_config.enable_etcd_persistence = False

    with patch('threading.Thread'), patch('motor.controller.core.instance_assembler.EtcdClient') as mock_etcd_class:
        mock_etcd = MagicMock()
        mock_etcd.persist_data.return_value = True
        mock_etcd_class.return_value = mock_etcd

        assembler = InstanceAssembler(mock_config)

        result = assembler.persist_data()
        # persist_data always calls etcd_client.persist_data regardless of enable_etcd_persistence flag
        assert result is True


def test_persist_data_enabled(instance_assembler, test_config):
    """Test persist_data when ETCD persistence is enabled"""
    # etcd persistence is already enabled in the config used for initialization

    # Create some test data
    create_assembled_instance(instance_assembler, "test_job", test_config)

    # Reset mock to clear previous calls
    instance_assembler.etcd_client.persist_data.reset_mock()

    instance_assembler.persist_data()

    # Verify persist was called on etcd_client
    instance_assembler.etcd_client.persist_data.assert_called_once()
    args, kwargs = instance_assembler.etcd_client.persist_data.call_args
    assert "/controller/instance_assembler" in args[0]
    assert "state" in args[1]


def test_restore_data_disabled(instance_assembler, test_config):
    """Test restore_data when ETCD persistence is disabled"""
    # Disable persistence
    instance_assembler.etcd_config.enable_etcd_persistence = False

    # Mock ETCD to return None (no data when persistence is disabled)
    with patch.object(instance_assembler.etcd_client, 'restore_data', return_value=None):
        result = instance_assembler.restore_data()
        assert result is True


def test_restore_data_enabled(instance_assembler, test_config):
    """Test restore_data when ETCD persistence is enabled"""
    # etcd persistence is already enabled in the config used for initialization

    # Mock ETCD returning some data (new format: single PersistentState)
    state = PersistentState(
        data={"ins_id_cnt": 5, "instances": {}},
        version=1,
        timestamp=time.time(),
        checksum="",  # Will be calculated
    )
    state.checksum = state.calculate_checksum()

    mock_persistent_states = {"state": state}

    with patch.object(instance_assembler.etcd_client, 'restore_data', return_value=mock_persistent_states):
        result = instance_assembler.restore_data()

        assert result is True
        assert instance_assembler.ins_id_cnt == 5


def test_checksum_calculation(instance_assembler, test_config):
    """Test checksum calculation for data integrity"""
    # Create test metadata
    metadata = create_assembled_instance(instance_assembler, "test_checksum", test_config)

    # Create a persistent state to test checksum calculation
    metadata_data = metadata.model_dump(mode='json')

    state = PersistentState(data=metadata_data, version=1, timestamp=time.time(), checksum="")

    checksum = state.calculate_checksum()

    assert isinstance(checksum, str)
    assert len(checksum) > 0

    # Same data should produce same checksum
    checksum2 = state.calculate_checksum()
    assert checksum == checksum2


def test_ins_id_cnt_checksum(instance_assembler):
    """Test checksum calculation for ins_id_cnt"""
    instance_assembler.ins_id_cnt = 42

    # Create a persistent state for ins_id_cnt
    ins_id_cnt_data = {"ins_id_cnt": instance_assembler.ins_id_cnt}
    state = PersistentState(data=ins_id_cnt_data, version=1, timestamp=time.time(), checksum="")

    checksum = state.calculate_checksum()

    assert isinstance(checksum, str)
    assert len(checksum) > 0

    # Same value should produce same checksum
    checksum2 = state.calculate_checksum()
    assert checksum == checksum2


def test_persist_data_exception_handling(instance_assembler, test_config):
    """Test persist_data exception handling"""
    # Create test data
    create_assembled_instance(instance_assembler, "test_persist_exception", test_config)

    # Mock etcd_client.persist_data to raise an exception
    with patch.object(instance_assembler.etcd_client, 'persist_data', side_effect=Exception("ETCD connection failed")):
        result = instance_assembler.persist_data()

        assert result is False


def test_restore_data_exception_handling(instance_assembler):
    """Test restore_data exception handling"""
    # Mock etcd_client.restore_data to raise an exception
    with patch.object(instance_assembler.etcd_client, 'restore_data', side_effect=Exception("ETCD connection failed")):
        result = instance_assembler.restore_data()

        assert result is False


def test_restore_data_invalid_checksum(instance_assembler):
    """Test restore_data with invalid checksum (corrupted data)"""
    # Create mock persistent state with invalid checksum (new format: single PersistentState)
    mock_persistent_states = {
        "state": PersistentState(
            data={"ins_id_cnt": 5, "instances": {}},
            version=1,
            timestamp=time.time(),
            checksum="invalid_checksum",  # Wrong checksum
        )
    }

    with patch.object(instance_assembler.etcd_client, 'restore_data', return_value=mock_persistent_states):
        result = instance_assembler.restore_data()

        assert result is False  # Should fail because checksum validation fails
        assert instance_assembler.ins_id_cnt == 1  # Should not restore invalid data


def test_restore_data_reconstruction_exception(instance_assembler):
    """Test restore_data with reconstruction exception"""
    # Mock AssembleInstanceMetadata.model_validate to raise an exception
    with patch('motor.controller.core.instance_assembler.AssembleInstanceMetadata.model_validate') as mock_validate:
        mock_validate.side_effect = Exception("Metadata validation failed")

        # Mock persistent state (new format: single PersistentState)
        metadata_data = {
            "instance": {
                "job_name": "test_instance",
                "model_name": "test_model",
                "id": 0,
                "role": "prefill",
                "parallel_config": {
                    "dp_size": 1,
                    "pcp_size": 1,
                    "tp_size": 1,
                    "ep_size": 1,
                    "pp_size": 1,
                    "world_size": 1,
                },
                "endpoints": {},
                "node_managers": [],
            },
            "register_status": "NOT_REGISTERED",
            "start_command_send_times": 0,
            "register_timestamp": time.time(),
            "is_reregister": False,
        }

        state = PersistentState(
            data={"ins_id_cnt": 1, "instances": {"test_instance": metadata_data}},
            version=1,
            timestamp=time.time(),
            checksum="",  # Will be calculated
        )
        state.checksum = state.calculate_checksum()

        mock_persistent_states = {"state": state}

        with patch.object(instance_assembler.etcd_client, 'restore_data', return_value=mock_persistent_states):
            result = instance_assembler.restore_data()

            assert result is True  # Should succeed but skip problematic instance
            assert len(instance_assembler.instances) == 0  # Should not restore invalid instance


def test_checksum_calculation_exception_handling(instance_assembler, test_config):
    """Test checksum calculation exception handling"""
    # Create test metadata
    metadata = create_assembled_instance(instance_assembler, "test_checksum_exception", test_config)

    # Create a persistent state to test checksum calculation
    metadata_data = metadata.model_dump(mode='json')

    state = PersistentState(data=metadata_data, version=1, timestamp=time.time(), checksum="")

    # Mock hashlib.sha256 to raise an exception
    with patch.object(hashlib, 'sha256', side_effect=Exception("Hash calculation failed")):
        checksum = state.calculate_checksum()

        assert checksum == ""  # Should return empty string on exception


def test_ins_id_cnt_checksum_exception_handling(instance_assembler):
    """Test ins_id_cnt checksum calculation exception handling"""
    instance_assembler.ins_id_cnt = 42

    # Create a persistent state for ins_id_cnt
    ins_id_cnt_data = {"ins_id_cnt": instance_assembler.ins_id_cnt}
    state = PersistentState(data=ins_id_cnt_data, version=1, timestamp=time.time(), checksum="")

    # Mock hashlib.sha256 to raise an exception
    with patch.object(hashlib, 'sha256', side_effect=Exception("Hash calculation failed")):
        checksum = state.calculate_checksum()

        assert checksum == ""  # Should return empty string on exception


def test_persistent_state_is_valid_method():
    """Test PersistentState.is_valid method"""
    # Create a valid state
    valid_state = PersistentState(
        data={"test": "data"},
        version=1,
        timestamp=time.time(),
        checksum="",  # Will be calculated
    )

    # Manually set correct checksum
    valid_state.checksum = valid_state.calculate_checksum()
    assert valid_state.is_valid() is True

    # Create invalid state with wrong checksum
    invalid_state = PersistentState(data={"test": "data"}, version=1, timestamp=time.time(), checksum="wrong_checksum")
    assert invalid_state.is_valid() is False


def test_restore_data_with_type_conversion():
    """Test restoration with string-formatted data from ETCD (type conversion)"""
    # Simulate metadata data as it would come from ETCD - nested format with all values as strings
    etcd_string_metadata = {
        "instance": {
            "job_name": "test_type_conversion",
            "model_name": "test_model",
            "id": "208",  # int as string
            "role": "prefill",
            "parallel_config": None,
            "endpoints": {},  # dict
            "node_managers": [],  # list
        },
        "register_status": "ASSEMBLED",  # enum value as string from ETCD
        "start_command_send_times": "0",  # int as string
        "register_timestamp": str(time.time()),  # float as string
        "is_reregister": "False",  # bool as string
    }

    # Mock persistent state with string-formatted metadata (new format: single PersistentState)
    persistent_state = PersistentState(
        data={"ins_id_cnt": 1, "instances": {"test_type_conversion": etcd_string_metadata}},
        version=1,
        timestamp=time.time(),
        checksum="",  # Will be calculated
    )
    persistent_state.checksum = persistent_state.calculate_checksum()

    mock_persistent_states = {"state": persistent_state}

    with patch('motor.controller.core.instance_assembler.EtcdClient') as mock_etcd_class:
        mock_client = MagicMock()
        mock_client.restore_data.return_value = mock_persistent_states
        mock_etcd_class.return_value = mock_client

        # Create assembler with ETCD enabled
        config = ControllerConfig()
        config.etcd_config.enable_etcd_persistence = True

        with patch('threading.Thread'):
            assembler = InstanceAssembler(config)
            result = assembler.restore_data()

        # Should succeed - Pydantic should handle type conversion
        assert result is True
        assert "test_type_conversion" in assembler.instances

        metadata = assembler.instances["test_type_conversion"]
        assert metadata.instance.id == 208  # string "208" converted to int 208
        assert metadata.register_status == RegisterStatus.ASSEMBLED  # string "ASSEMBLED" converted to enum
        assert metadata.start_command_send_times == 0  # string "0" converted to int 0
        assert metadata.is_reregister is True  # restore_data overrides to True for Controller restart recovery


def test_restore_data_with_invalid_enum_value():
    """Test restoration fails gracefully with invalid enum values in metadata"""
    # Simulate corrupted metadata with invalid enum value (nested format)
    corrupted_metadata = {
        "instance": {
            "job_name": "test_invalid_enum",
            "model_name": "test_model",
            "id": "209",
            "role": "prefill",
            "parallel_config": None,
            "endpoints": {},
            "node_managers": [],
        },
        "register_status": "999",  # Invalid enum value as string
        "start_command_send_times": "0",
        "register_timestamp": str(time.time()),
        "is_reregister": "False",
    }

    # Mock persistent state (new format: single PersistentState)
    persistent_state = PersistentState(
        data={"ins_id_cnt": 1, "instances": {"test_invalid_enum": corrupted_metadata}},
        version=1,
        timestamp=time.time(),
        checksum="",  # Will be calculated
    )
    persistent_state.checksum = persistent_state.calculate_checksum()

    mock_persistent_states = {"state": persistent_state}

    with patch('motor.controller.core.instance_assembler.EtcdClient') as mock_etcd_class:
        mock_client = MagicMock()
        mock_client.restore_data.return_value = mock_persistent_states
        mock_etcd_class.return_value = mock_client

        # Create assembler with ETCD enabled
        config = ControllerConfig()
        config.etcd_config.enable_etcd_persistence = True

        with patch('threading.Thread'):
            assembler = InstanceAssembler(config)

            # This should succeed (data restoration succeeds) but metadata reconstruction fails
            result = assembler.restore_data()
            assert result is True

            # Instance should not be restored due to validation error
            assert "test_invalid_enum" not in assembler.instances


def test_start_method(mock_config):
    """Test start method starts threads"""
    with patch('threading.Thread') as mock_thread_class:
        with patch('motor.controller.core.instance_assembler.EtcdClient'):
            assembler = InstanceAssembler(mock_config)

            assembler.start()

            # Verify two threads were created and started
            assert mock_thread_class.call_count == 2
            assert mock_thread_class.return_value.start.call_count == 2


def test_stop_method(mock_config):
    """Test stop method sets stop event and joins threads"""
    with patch('threading.Thread') as mock_thread_class:
        with patch('motor.controller.core.instance_assembler.EtcdClient'):
            mock_thread1 = MagicMock()
            mock_thread2 = MagicMock()
            mock_thread1.is_alive.return_value = True
            mock_thread2.is_alive.return_value = True
            mock_thread_class.side_effect = [mock_thread1, mock_thread2]

            assembler = InstanceAssembler(mock_config)
            assembler.start()  # Start to initialize threads

            assembler.stop()

            # Verify stop event is set
            assert assembler.stop_event.is_set()

            # Verify threads were joined
            mock_thread1.join.assert_called_once()
            mock_thread2.join.assert_called_once()


def test_instances_assembler_loop_stop_event(instance_assembler, test_config):
    """Test _instances_assembler_loop respects stop event"""
    # Set stop event
    instance_assembler.stop_event.set()

    # Mock work_condition.wait to raise RuntimeError when stop event is set
    def stop_sleep(*args, **kwargs):
        raise RuntimeError("Stop iteration")

    with patch.object(instance_assembler.work_condition, 'wait', side_effect=stop_sleep):
        try:
            instance_assembler._instances_assembler_loop()
        except RuntimeError as e:
            if "Stop iteration" not in str(e):
                raise

    # Should exit without processing


def test_multiple_instances_registration(instance_assembler, test_config):
    """Test registering multiple instances"""
    num_instances = 5

    for i in range(num_instances):
        job_name = f"perf_test_{i}"
        success = register_instance_with_pods(instance_assembler, job_name, test_config)
        assert success

    assert len(instance_assembler.instances) == num_instances

    # Verify all instances have unique IDs
    ids = [metadata.instance.id for metadata in instance_assembler.instances.values()]
    assert len(set(ids)) == num_instances


def test_ins_id_cnt_increment(instance_assembler, test_config):
    """Test ins_id_cnt increments correctly"""
    initial_cnt = instance_assembler.ins_id_cnt

    # Register first instance
    register_instance_with_pods(instance_assembler, "job1", test_config)
    assert instance_assembler.ins_id_cnt == initial_cnt + 1

    # Register second instance
    register_instance_with_pods(instance_assembler, "job2", test_config)
    assert instance_assembler.ins_id_cnt == initial_cnt + 2


def test_update_config(instance_assembler):
    """Test update_config method updates configuration and recreates ETCD client"""
    # Create new config with different ETCD settings
    new_config = ControllerConfig()
    new_config.etcd_config.etcd_hosts = ["new-etcd-host"]
    new_config.etcd_config.etcd_port = 2380
    new_config.etcd_config.etcd_timeout = 30.0
    new_config.etcd_config.enable_etcd_persistence = True
    new_config.fault_tolerance_config.enable_dp_scale_up = True

    with patch('motor.controller.core.instance_assembler.EtcdClient') as mock_etcd_class:
        mock_client = MagicMock()
        mock_etcd_class.return_value = mock_client

        # Clear the mock call history to track new calls
        mock_etcd_class.reset_mock()

        # Update config
        instance_assembler.update_config(new_config)

        # Verify config was updated
        assert instance_assembler.etcd_config is new_config.etcd_config
        assert instance_assembler.etcd_config.etcd_hosts == ["new-etcd-host"]
        assert instance_assembler.etcd_config.etcd_port == 2380
        assert instance_assembler.etcd_config.etcd_timeout == 30.0
        assert instance_assembler.enable_dp_scale_up is True

        # Verify ETCD client constructor was called with new config
        mock_etcd_class.assert_called_once_with(
            etcd_config=new_config.etcd_config, tls_config=new_config.etcd_tls_config
        )


# ===== Persistence and Recovery Tests =====


def test_persist_and_restore_data_success(instance_assembler, test_config):
    """Test successful persist and restore of instance assembler data"""
    # Create test instance
    metadata = create_assembled_instance(instance_assembler, "test_persist", test_config)

    # Enable persistence in config
    instance_assembler.etcd_config.enable_etcd_persistence = True

    # Mock successful ETCD operations
    with patch.object(instance_assembler.etcd_client, 'persist_data', return_value=True) as mock_persist:
        with patch.object(instance_assembler.etcd_client, 'restore_data') as mock_restore:
            # Persist data
            persist_result = instance_assembler.persist_data()
            assert persist_result is True

            # Verify persist was called
            mock_persist.assert_called_once()
            args, kwargs = mock_persist.call_args
            assert "/controller/instance_assembler" in args[0]

            # Create mock persistent state for restore (new format: single PersistentState)
            metadata_data = metadata.model_dump(mode='json')
            assembler_data = {"ins_id_cnt": instance_assembler.ins_id_cnt, "instances": {"test_persist": metadata_data}}

            assembler_state = PersistentState(data=assembler_data, version=1, timestamp=time.time(), checksum="")
            assembler_state.checksum = assembler_state.calculate_checksum()
            mock_persistent_states = {"state": assembler_state}

            mock_restore.return_value = mock_persistent_states

            # Create new assembler instance for restore test
            with patch('threading.Thread'), patch('motor.controller.core.instance_assembler.EtcdClient'):
                # Create a mock config similar to the original
                new_config = ControllerConfig()
                new_config.etcd_config.enable_etcd_persistence = True
                new_config.instance_config.instance_assemble_timeout = 1.0
                new_config.instance_config.instance_assembler_check_interval = 0.1
                new_config.instance_config.instance_assembler_cmd_send_interval = 0.1
                new_config.instance_config.send_cmd_retry_times = 3
                new_assembler = InstanceAssembler(new_config)

                # Restore data
                restore_result = new_assembler.restore_data()
                assert restore_result is True

                # Verify data was restored
                assert new_assembler.ins_id_cnt == instance_assembler.ins_id_cnt
                assert "test_persist" in new_assembler.instances
                restored_metadata = new_assembler.instances["test_persist"]
                assert restored_metadata.instance.job_name == metadata.instance.job_name
                assert restored_metadata.register_status == metadata.register_status


def test_persist_data_with_checksum_validation(instance_assembler, test_config):
    """Test that persisted data includes correct checksums"""
    # Create test instance
    create_assembled_instance(instance_assembler, "test_checksum", test_config)

    # Enable persistence
    instance_assembler.etcd_config.enable_etcd_persistence = True

    with patch.object(instance_assembler.etcd_client, 'persist_data', return_value=True) as mock_persist:
        # Persist data
        result = instance_assembler.persist_data()
        assert result is True

        # Verify the data passed to persist_data
        args, kwargs = mock_persist.call_args
        persisted_data = args[1]

        assert "state" in persisted_data

        # Get the PersistentState data
        state_data = persisted_data["state"]
        assert "checksum" in state_data
        assert len(state_data["checksum"]) > 0

        # Verify the data structure
        assert "data" in state_data
        assert "ins_id_cnt" in state_data["data"]
        assert "instances" in state_data["data"]
        assert "test_checksum" in state_data["data"]["instances"]

        # Verify checksum is valid by reconstructing the state
        state = PersistentState(**state_data)
        assert state.is_valid()


def test_restore_data_with_invalid_checksum(instance_assembler, test_config):
    """Test restore skips data with invalid checksums"""
    # Create mock persistent state with invalid checksum (new format: single PersistentState)
    mock_persistent_states = {
        "state": PersistentState(
            data={"ins_id_cnt": 5, "instances": {}},
            version=1,
            timestamp=time.time(),
            checksum="invalid_checksum",  # Wrong checksum
        )
    }

    with patch.object(instance_assembler.etcd_client, 'restore_data', return_value=mock_persistent_states):
        result = instance_assembler.restore_data()

        # Should fail because checksum validation fails
        assert result is False
        assert instance_assembler.ins_id_cnt == 1  # Should not restore invalid data


def test_persistence_disabled_in_config(instance_assembler, test_config):
    """Test that persistence is properly disabled when config flag is False"""
    # Ensure persistence is disabled
    instance_assembler.etcd_config.enable_etcd_persistence = False

    # Create test instance
    create_assembled_instance(instance_assembler, "test_disabled", test_config)

    # Register should not call persist (only called when enable_persistence is True)
    with patch.object(instance_assembler.etcd_client, 'persist_data', return_value=True) as mock_persist:
        # Try to persist manually - should still work but not be called from register
        result = instance_assembler.persist_data()
        assert result is True  # persist_data always calls etcd_client.persist_data regardless of flag

        # But register should not call persist when disabled
        msg = create_register_msg("test_register_disabled", test_config['pod_ip1'], test_config)
        instance_assembler.register(msg)

        # persist_data should not have been called again (only once from manual call above)
        assert mock_persist.call_count == 1


def test_persist_empty_state(instance_assembler):
    """Test persisting when no instances exist"""
    # Enable persistence
    instance_assembler.etcd_config.enable_etcd_persistence = True

    with patch.object(instance_assembler.etcd_client, 'persist_data', return_value=True) as mock_persist:
        result = instance_assembler.persist_data()
        assert result is True

        # Verify data was persisted
        args, kwargs = mock_persist.call_args
        persisted_data = args[1]

        assert "state" in persisted_data

        # Verify state data
        assembler_data = persisted_data["state"]
        assert assembler_data["data"]["ins_id_cnt"] == instance_assembler.ins_id_cnt
        assert len(assembler_data["data"]["instances"]) == 0  # Empty instances
        assert assembler_data["version"] >= 1
        assert assembler_data["timestamp"] > 0
        assert len(assembler_data["checksum"]) > 0


def test_restore_no_data_available(instance_assembler):
    """Test restore when no data is available in ETCD"""
    with patch.object(instance_assembler.etcd_client, 'restore_data', return_value=None):
        result = instance_assembler.restore_data()

        # Should succeed with empty state
        assert result is True
        assert len(instance_assembler.instances) == 0
        assert instance_assembler.ins_id_cnt == 1  # Default value


def test_filter_abnormal_endpoints_all_normal(instance_assembler, test_config):
    """Test _filter_abnormal_endpoints filters endpoints when all node managers report normal status"""
    # Create instance with node managers
    instance = Instance(
        job_name="test_filter_normal",
        model_name="test_model",
        id=1,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )

    # Add node managers
    instance.add_node_mgr("127.0.0.1", "8088")
    instance.add_node_mgr("127.0.0.2", "8088")

    # Mock NodeManagerApiClient.query_status to return normal status
    with patch('motor.controller.core.instance_assembler.NodeManagerApiClient.query_status') as mock_query_status:
        mock_query_status.return_value = {"status": True}

        instance_assembler._filter_abnormal_endpoints(AssembleInstanceMetadata(instance=instance))

        # Verify query_status was called for each node manager
        assert mock_query_status.call_count == 2


def test_filter_abnormal_endpoints_with_abnormal(instance_assembler, test_config):
    """Test _filter_abnormal_endpoints does not filter endpoints when node managers are reachable"""
    # Create instance with node managers
    instance = Instance(
        job_name="test_filter_abnormal",
        model_name="test_model",
        id=1,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )

    # Add node managers and endpoints
    instance.add_node_mgr("127.0.0.1", "8088")
    instance.add_node_mgr("127.0.0.2", "8088")

    # Add endpoints for both nodes
    endpoints1 = {1: Endpoint(id=1, ip="127.0.0.1", business_port="1001")}
    endpoints2 = {2: Endpoint(id=2, ip="127.0.0.2", business_port="1002")}
    instance.add_endpoints("127.0.0.1", endpoints1)
    instance.add_endpoints("127.0.0.2", endpoints2)

    # Mock NodeManagerApiClient.query_status - both are reachable (no exceptions)
    with patch('motor.controller.core.instance_assembler.NodeManagerApiClient.query_status') as mock_query_status:
        # Both calls succeed, regardless of status content
        mock_query_status.side_effect = [{"status": True}, {"status": False}]

        instance_assembler._filter_abnormal_endpoints(AssembleInstanceMetadata(instance=instance))

        # No endpoints should be removed since both node managers are reachable
        assert instance.get_endpoints_num() == 2  # Both endpoints remain
        assert "127.0.0.1" in instance.endpoints
        assert "127.0.0.2" in instance.endpoints
        assert len(instance.node_managers) == 2  # Both node managers remain


def test_filter_abnormal_endpoints_invalid_response(instance_assembler, test_config):
    """Test _filter_abnormal_endpoints does not filter endpoints when node manager responds (even with invalid response)"""
    # Create instance with node managers
    instance = Instance(
        job_name="test_filter_invalid",
        model_name="test_model",
        id=1,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )

    # Add node manager and endpoints
    instance.add_node_mgr("127.0.0.1", "8088")
    endpoints = {1: Endpoint(id=1, ip="127.0.0.1", business_port="1001")}
    instance.add_endpoints("127.0.0.1", endpoints)

    # Mock NodeManagerApiClient.query_status to return invalid response but no exception
    with patch('motor.controller.core.instance_assembler.NodeManagerApiClient.query_status') as mock_query_status:
        mock_query_status.return_value = {"invalid": "response"}  # No 'status' field, but call succeeds

        instance_assembler._filter_abnormal_endpoints(AssembleInstanceMetadata(instance=instance))

        # No endpoints should be removed since node manager is reachable
        assert instance.get_endpoints_num() == 1
        assert len(instance.node_managers) == 1


def test_filter_abnormal_endpoints_connection_error(instance_assembler, test_config):
    """Test _filter_abnormal_endpoints filters endpoints when connection to node manager fails"""
    # Create instance with node managers
    instance = Instance(
        job_name="test_filter_error",
        model_name="test_model",
        id=1,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )

    # Add node manager and endpoints
    instance.add_node_mgr("127.0.0.1", "8088")
    endpoints = {1: Endpoint(id=1, ip="127.0.0.1", business_port="1001")}
    instance.add_endpoints("127.0.0.1", endpoints)

    # Mock NodeManagerApiClient.query_status to raise exception
    with patch('motor.controller.core.instance_assembler.NodeManagerApiClient.query_status') as mock_query_status:
        mock_query_status.side_effect = Exception("Connection failed")

        instance_assembler._filter_abnormal_endpoints(AssembleInstanceMetadata(instance=instance))

        # Verify endpoints were removed due to connection failure
        assert instance.get_endpoints_num() == 0
        assert len(instance.node_managers) == 0


def test_filter_abnormal_endpoints_mixed_scenarios(instance_assembler, test_config):
    """Test _filter_abnormal_endpoints with mixed reachable/unreachable node managers"""
    # Create instance with multiple node managers
    instance = Instance(
        job_name="test_filter_mixed",
        model_name="test_model",
        id=1,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )

    # Add node managers and endpoints
    instance.add_node_mgr("127.0.0.1", "8088")  # Will be reachable
    instance.add_node_mgr("127.0.0.2", "8088")  # Will fail connection

    endpoints1 = {1: Endpoint(id=1, ip="127.0.0.1", business_port="1001")}
    endpoints2 = {2: Endpoint(id=2, ip="127.0.0.2", business_port="1002")}
    instance.add_endpoints("127.0.0.1", endpoints1)
    instance.add_endpoints("127.0.0.2", endpoints2)

    # Mock NodeManagerApiClient.query_status - first succeeds, second fails
    with patch('motor.controller.core.instance_assembler.NodeManagerApiClient.query_status') as mock_query_status:
        mock_query_status.side_effect = [{"status": True}, Exception("Connection failed")]

        instance_assembler._filter_abnormal_endpoints(AssembleInstanceMetadata(instance=instance))

        # Only unreachable node manager's endpoints should be removed
        assert instance.get_endpoints_num() == 1
        assert "127.0.0.1" in instance.endpoints  # Reachable node manager's endpoints remain
        assert "127.0.0.2" not in instance.endpoints  # Unreachable node manager's endpoints removed
        assert len(instance.node_managers) == 1  # Only unreachable node manager removed


def test_filter_abnormal_endpoints_no_node_managers(instance_assembler, test_config, caplog):
    """Test _filter_abnormal_endpoints handles case when instance has no node managers"""
    # Create instance without node managers
    instance = Instance(
        job_name="test_filter_no_managers",
        model_name="test_model",
        id=1,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )

    with caplog.at_level('WARNING'):
        instance_assembler._filter_abnormal_endpoints(AssembleInstanceMetadata(instance=instance))

    # Method should complete without error when no node managers
    assert "No node managers found for instance test_filter_no_managers(id:1), cannot filter endpoints" in caplog.text


def test_assemble_instance_with_abnormal_endpoints(instance_assembler, test_config):
    """Test _assemble_instance when abnormal endpoints are removed leaving insufficient endpoints"""
    # Create instance with only enough endpoints (= dp_size)
    instance = Instance(
        job_name="test_assemble_abnormal",
        model_name="test_model",
        id=1,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],  # dp=4
    )

    # Add exactly dp_size endpoints
    for i in range(1, 5):
        pod_ip = f"127.0.0.{i}"
        endpoints = {i: Endpoint(id=i, ip=pod_ip, business_port=f"100{i}")}
        instance.add_endpoints(pod_ip, endpoints)
        instance.add_node_mgr(pod_ip, "8088")

    # Create metadata
    metadata = AssembleInstanceMetadata(instance=instance, register_timestamp=time.time())

    # Mock _filter_abnormal_endpoints to remove some endpoints (simulate abnormal detection)
    def mock_filter(metadata_to_filter):
        instance_to_filter = metadata_to_filter.instance
        # Remove 2 endpoints, leaving only 2 which is less than dp_size=4
        if "127.0.0.1" in instance_to_filter.endpoints:
            instance_to_filter.del_endpoints("127.0.0.1")
        if "127.0.0.2" in instance_to_filter.endpoints:
            instance_to_filter.del_endpoints("127.0.0.2")

    with patch.object(instance_assembler, '_filter_abnormal_endpoints', side_effect=mock_filter):
        instance_assembler._assemble_instance(metadata)

        # Should not be assembled because not enough endpoints remain after filtering
        assert metadata.register_status != RegisterStatus.ASSEMBLED


def test_assemble_instance_with_healthy_endpoints(instance_assembler, test_config):
    """Test _assemble_instance when endpoints are enough and all healthy"""
    # Create instance with enough endpoints (>= dp_size)
    instance = Instance(
        job_name="test_assemble_healthy",
        model_name="test_model",
        id=1,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],  # dp=4
    )

    # Add exactly dp_size endpoints
    for i in range(1, 5):
        pod_ip = f"127.0.0.{i}"
        endpoints = {i: Endpoint(id=i, ip=pod_ip, business_port=f"100{i}")}
        instance.add_endpoints(pod_ip, endpoints)
        instance.add_node_mgr(pod_ip, "8088")

    # Create metadata
    metadata = AssembleInstanceMetadata(instance=instance, register_timestamp=time.time())

    # Mock _filter_abnormal_endpoints (no return value needed)
    # Mock InstanceManager.add_instance
    with (
        patch.object(instance_assembler, '_filter_abnormal_endpoints'),
        patch('motor.controller.core.instance_assembler.InstanceManager') as mock_im_class,
    ):
        mock_im = MagicMock()
        mock_im_class.return_value = mock_im

        instance_assembler._assemble_instance(metadata)

        # Should be assembled because all endpoints are healthy
        assert metadata.register_status == RegisterStatus.ASSEMBLED
        # InstanceManager.add_instance should be called
        mock_im.add_instance.assert_called_once_with(instance)


def test_is_endpoints_enough_multi_endpoint_disabled():
    """Test is_endpoints_enough when enable_multi_endpoints is False"""
    # Test case 1: Not enough node managers
    instance1 = Instance(
        job_name="test_not_enough_nodes",
        model_name="test_model",
        id=1,
        role="both",
        parallel_config=ParallelConfig(world_size=16),  # world_size=16
        enable_multi_endpoints=False,
    )
    instance1.add_node_mgr("127.0.0.1", "8080", device_num=8)  # 1 node with 8 devices
    assert instance1.is_endpoints_enough() is False  # Need 2 nodes (16/8=2)

    # Test case 2: Enough node managers
    instance2 = Instance(
        job_name="test_enough_nodes",
        model_name="test_model",
        id=2,
        role="both",
        parallel_config=ParallelConfig(world_size=16),  # world_size=16
        enable_multi_endpoints=False,
    )
    instance2.add_node_mgr("127.0.0.1", "8080", device_num=8)
    instance2.add_node_mgr("127.0.0.2", "8081", device_num=8)  # 2 nodes with 8 devices each
    assert instance2.is_endpoints_enough() is True  # Have 2 nodes (16/8=2)

    # Test case 3: World size not divisible by device_num (should use ceiling)
    instance3 = Instance(
        job_name="test_ceiling_nodes",
        model_name="test_model",
        id=3,
        role="both",
        parallel_config=ParallelConfig(world_size=20),  # world_size=20
        enable_multi_endpoints=False,
    )
    instance3.add_node_mgr("127.0.0.1", "8080", device_num=8)
    instance3.add_node_mgr("127.0.0.2", "8081", device_num=8)
    instance3.add_node_mgr("127.0.0.3", "8082", device_num=8)  # 3 nodes with 8 devices each
    assert instance3.is_endpoints_enough() is True  # Need 3 nodes (ceil(20/8)=3)

    # Test case 4: Multi-endpoint enabled (should check dp_size)
    instance4 = Instance(
        job_name="test_multi_endpoint",
        model_name="test_model",
        id=4,
        role="both",
        parallel_config=ParallelConfig(dp_size=4, tp_size=1, pp_size=1),
        enable_multi_endpoints=True,
    )
    # Add 2 endpoints (less than dp_size=4)
    endpoints = {
        0: Endpoint(id=0, ip="127.0.0.1", business_port="8000"),
        1: Endpoint(id=1, ip="127.0.0.1", business_port="8001"),
    }
    instance4.add_endpoints("127.0.0.1", endpoints)
    assert instance4.is_endpoints_enough() is False  # Need 4 endpoints

    # Add more endpoints to reach dp_size
    endpoints2 = {
        2: Endpoint(id=2, ip="127.0.0.2", business_port="8002"),
        3: Endpoint(id=3, ip="127.0.0.2", business_port="8003"),
    }
    instance4.add_endpoints("127.0.0.2", endpoints2)
    assert instance4.is_endpoints_enough() is True  # Have 4 endpoints


def test_get_all_endpoints_multi_endpoint_disabled():
    """Test get_all_endpoints when enable_multi_endpoints is False"""
    # Test case 1: Multi-endpoint disabled - should only return endpoint with id=0
    instance1 = Instance(
        job_name="test_single_endpoint",
        model_name="test_model",
        id=1,
        role="both",
        parallel_config=ParallelConfig(dp_size=2, tp_size=1, pp_size=1),
        enable_multi_endpoints=False,
    )

    # Add multiple endpoints
    endpoints = {
        0: Endpoint(id=0, ip="127.0.0.1", business_port="8000"),
        1: Endpoint(id=1, ip="127.0.0.1", business_port="8001"),
        2: Endpoint(id=2, ip="127.0.0.1", business_port="8002"),
    }
    instance1.add_endpoints("127.0.0.1", endpoints)

    all_eps = instance1.get_all_endpoints()
    assert len(all_eps) == 1  # Only 1 endpoint
    assert all_eps[0].id == 0  # Only endpoint with id=0

    # Test case 2: Multi-endpoint enabled - should return all endpoints
    instance2 = Instance(
        job_name="test_all_endpoints",
        model_name="test_model",
        id=2,
        role="both",
        parallel_config=ParallelConfig(dp_size=3, tp_size=1, pp_size=1),
        enable_multi_endpoints=True,
    )

    instance2.add_endpoints("127.0.0.1", endpoints)
    all_eps2 = instance2.get_all_endpoints()
    assert len(all_eps2) == 3  # All 3 endpoints
    assert {ep.id for ep in all_eps2} == {0, 1, 2}

    # Test case 3: Multiple pods with multi-endpoint disabled
    instance3 = Instance(
        job_name="test_multi_pods",
        model_name="test_model",
        id=3,
        role="both",
        parallel_config=ParallelConfig(dp_size=2, tp_size=1, pp_size=1),
        enable_multi_endpoints=False,
    )

    # Add endpoints from multiple pods
    endpoints_pod1 = {
        0: Endpoint(id=0, ip="127.0.0.1", business_port="8000"),
        1: Endpoint(id=1, ip="127.0.0.1", business_port="8001"),
    }
    endpoints_pod2 = {
        2: Endpoint(id=2, ip="127.0.0.2", business_port="8002"),
        3: Endpoint(id=3, ip="127.0.0.2", business_port="8003"),
    }
    instance3.add_endpoints("127.0.0.1", endpoints_pod1)
    instance3.add_endpoints("127.0.0.2", endpoints_pod2)

    all_eps3 = instance3.get_all_endpoints()
    assert len(all_eps3) == 1  # Only 1 endpoint (id=0)
    assert all_eps3[0].id == 0


def test_assemble_instance_multi_endpoint_disabled(instance_assembler):
    """Test _assemble_instance when enable_multi_endpoints is False"""
    # Create instance with enable_multi_endpoints=False
    instance = Instance(
        job_name="test_assemble_multi_disabled",
        model_name="test_model",
        id=1,
        role="both",
        parallel_config=ParallelConfig(world_size=16),  # world_size=16
        enable_multi_endpoints=False,
    )

    # Add node managers with device_num
    instance.add_node_mgr("127.0.0.1", "8080", device_num=8)
    instance.add_node_mgr("127.0.0.2", "8081", device_num=8)

    # Add endpoints (only id=0 for each pod)
    endpoints1 = {0: Endpoint(id=0, ip="127.0.0.1", business_port="8000")}
    endpoints2 = {0: Endpoint(id=0, ip="127.0.0.2", business_port="8000")}
    instance.add_endpoints("127.0.0.1", endpoints1)
    instance.add_endpoints("127.0.0.2", endpoints2)

    # Create metadata
    metadata = AssembleInstanceMetadata(instance=instance, register_timestamp=time.time())

    # Mock _filter_abnormal_endpoints and InstanceManager
    with (
        patch.object(instance_assembler, '_filter_abnormal_endpoints'),
        patch('motor.controller.core.instance_assembler.InstanceManager') as mock_im_class,
    ):
        mock_im = MagicMock()
        mock_im_class.return_value = mock_im

        instance_assembler._assemble_instance(metadata)

        # Should be assembled because we have enough node managers
        assert metadata.register_status == RegisterStatus.ASSEMBLED
        mock_im.add_instance.assert_called_once_with(instance)


def test_assemble_instance_multi_endpoint_disabled_not_enough_nodes(instance_assembler):
    """Test _assemble_instance when enable_multi_endpoints is False but not enough nodes"""
    # Create instance with enable_multi_endpoints=False
    instance = Instance(
        job_name="test_assemble_not_enough",
        model_name="test_model",
        id=1,
        role="both",
        parallel_config=ParallelConfig(world_size=16),  # world_size=16
        enable_multi_endpoints=False,
    )

    # Add only 1 node manager (need 2 for world_size=16 with device_num=8)
    instance.add_node_mgr("127.0.0.1", "8080", device_num=8)

    # Add endpoint
    endpoints = {0: Endpoint(id=0, ip="127.0.0.1", business_port="8000")}
    instance.add_endpoints("127.0.0.1", endpoints)

    # Create metadata
    metadata = AssembleInstanceMetadata(instance=instance, register_timestamp=time.time())

    # Mock _filter_abnormal_endpoints
    with patch.object(instance_assembler, '_filter_abnormal_endpoints'):
        instance_assembler._assemble_instance(metadata)

        # Should NOT be assembled because not enough node managers
        assert metadata.register_status != RegisterStatus.ASSEMBLED


# ===== D2D Weight Transfer Tests =====


def _make_mock_readonly_instance(
    job_name: str,
    role: str,
    ips: list[str],
    *,
    endpoint_id: int = 0,
    endpoint_ids: list[int] | None = None,
):
    """Create a ReadOnlyInstance wrapping a real Instance (required by upstream merge)."""
    inst = Instance(
        job_name=job_name,
        model_name="test",
        id=abs(hash(job_name)) % 1_000_000,
        role=role,
        parallel_config=ParallelConfig(),
    )
    for idx, ip in enumerate(ips):
        ep_id = endpoint_ids[idx] if endpoint_ids is not None else endpoint_id
        inst.add_endpoints(
            f"pod-{job_name}-{idx}",
            {0: Endpoint(id=ep_id, ip=ip, business_port="8000")},
        )
    return ReadOnlyInstance(inst)


def _make_mock_peer_instance_cross_node(job_name: str, role: str, ip_by_rank: dict[int, str]):
    """Peer instance with one pod per DP rank (cross-node DP topology)."""
    inst = Instance(
        job_name=job_name,
        model_name="test",
        id=abs(hash(job_name)) % 1_000_000,
        role=role,
        parallel_config=ParallelConfig(),
    )
    for dp_rank, ip in ip_by_rank.items():
        inst.add_endpoints(
            f"pod-{job_name}-{dp_rank}",
            {0: Endpoint(id=dp_rank, ip=ip, business_port="8000")},
        )
    return ReadOnlyInstance(inst)


def test_collect_d2d_peer_ips_queries_active_only(instance_assembler, test_config):
    """_collect_d2d_peer_ips only queries ACTIVE instances from InstanceManager."""
    instance = Instance(
        job_name="current_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )
    metadata = AssembleInstanceMetadata(instance=instance)

    with patch.object(InstanceManager(), 'get_instances', return_value=[]) as mock_get:
        instance_assembler._collect_d2d_peer_ips(metadata, [Endpoint(id=0, ip="127.0.0.1", business_port="8000")])
        mock_get.assert_called_once_with({InsStatus.ACTIVE})


def test_collect_d2d_peer_ips_matches_dp_rank(instance_assembler, test_config):
    """_collect_d2d_peer_ips collects only peer endpoints with matching id."""
    instance = Instance(
        job_name="current_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )
    metadata = AssembleInstanceMetadata(instance=instance)

    mock_peer = _make_mock_peer_instance_cross_node(
        "peer_job",
        test_config['role'],
        {0: "10.0.0.1", 1: "10.0.0.2", 2: "10.0.0.3", 3: "10.0.0.4"},
    )
    ep0 = Endpoint(id=0, ip="127.0.0.1", business_port="8000")
    ep2 = Endpoint(id=2, ip="127.0.0.1", business_port="8000")
    ep5 = Endpoint(id=5, ip="127.0.0.1", business_port="8000")

    with patch.object(InstanceManager(), 'get_instances', return_value=[mock_peer]):
        assert instance_assembler._collect_d2d_peer_ips(metadata, [ep0]) == ["0:10.0.0.1"]
        assert instance_assembler._collect_d2d_peer_ips(metadata, [ep2]) == ["2:10.0.0.3"]
        assert instance_assembler._collect_d2d_peer_ips(metadata, [ep5]) is None


def test_collect_d2d_peer_ips_active_same_role(instance_assembler, test_config):
    """_collect_d2d_peer_ips collects IPs from same-role ACTIVE peer instances."""
    instance = Instance(
        job_name="current_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )
    metadata = AssembleInstanceMetadata(instance=instance)

    mock_peer = _make_mock_readonly_instance("peer_job", test_config['role'], ["10.0.0.1", "10.0.0.2"])
    ep0 = Endpoint(id=0, ip="127.0.0.1", business_port="8000")

    with patch.object(InstanceManager(), 'get_instances', return_value=[mock_peer]):
        result = instance_assembler._collect_d2d_peer_ips(metadata, [ep0])
        assert set(result) == {"0:10.0.0.1", "0:10.0.0.2"}


def test_collect_d2d_peer_ips_excludes_own_job_name(instance_assembler, test_config):
    """_collect_d2d_peer_ips excludes instances with the same job_name (self)."""
    instance = Instance(
        job_name="my_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )
    metadata = AssembleInstanceMetadata(instance=instance)

    mock_self = _make_mock_readonly_instance("my_job", test_config['role'], ["10.0.0.1"])
    mock_peer = _make_mock_readonly_instance("other_job", test_config['role'], ["10.0.0.2"])
    ep0 = Endpoint(id=0, ip="127.0.0.1", business_port="8000")

    with patch.object(InstanceManager(), 'get_instances', return_value=[mock_self, mock_peer]):
        result = instance_assembler._collect_d2d_peer_ips(metadata, [ep0])
        assert result == ["0:10.0.0.2"]


def test_collect_d2d_peer_ips_excludes_different_role(instance_assembler, test_config):
    """_collect_d2d_peer_ips excludes instances with a different role."""
    instance = Instance(
        job_name="current_job",
        model_name="test",
        id=99,
        role="prefill",
        parallel_config=test_config['parallel_config'],
    )
    metadata = AssembleInstanceMetadata(instance=instance)

    mock_same = _make_mock_readonly_instance("peer_prefill", "prefill", ["10.0.0.1"])
    mock_diff = _make_mock_readonly_instance("peer_decode", "decode", ["10.0.0.2"])
    ep0 = Endpoint(id=0, ip="127.0.0.1", business_port="8000")

    with patch.object(InstanceManager(), 'get_instances', return_value=[mock_same, mock_diff]):
        result = instance_assembler._collect_d2d_peer_ips(metadata, [ep0])
        assert result == ["0:10.0.0.1"]


def test_collect_d2d_peer_ips_deduplicates(instance_assembler, test_config):
    """_collect_d2d_peer_ips deduplicates IPs across multiple peer instances."""
    instance = Instance(
        job_name="current_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )
    metadata = AssembleInstanceMetadata(instance=instance)

    mock_peer1 = _make_mock_readonly_instance("peer1", test_config['role'], ["10.0.0.1", "10.0.0.2"])
    mock_peer2 = _make_mock_readonly_instance("peer2", test_config['role'], ["10.0.0.2", "10.0.0.3"])
    ep0 = Endpoint(id=0, ip="127.0.0.1", business_port="8000")

    with patch.object(InstanceManager(), 'get_instances', return_value=[mock_peer1, mock_peer2]):
        result = instance_assembler._collect_d2d_peer_ips(metadata, [ep0])
        assert set(result) == {"0:10.0.0.1", "0:10.0.0.2", "0:10.0.0.3"}


def test_collect_d2d_peer_ips_no_peers(instance_assembler, test_config):
    """_collect_d2d_peer_ips returns None when no peer instances exist."""
    instance = Instance(
        job_name="current_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )
    metadata = AssembleInstanceMetadata(instance=instance)
    ep0 = Endpoint(id=0, ip="127.0.0.1", business_port="8000")

    with patch.object(InstanceManager(), 'get_instances', return_value=[]):
        result = instance_assembler._collect_d2d_peer_ips(metadata, [ep0])
        assert result is None


def test_send_start_command_with_d2d_enabled(instance_assembler, test_config):
    """_send_start_command includes rank-aligned d2d_peer_ips when D2D is enabled."""
    instance = Instance(
        job_name="d2d_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )
    instance.add_node_mgr("127.0.0.1", "8088")
    instance.add_node_mgr("127.0.0.2", "8088")
    reg_msg = create_register_msg("d2d_job", "127.0.0.1", test_config)
    pod_endpoints = instance_assembler._build_single_endpoint(reg_msg, 0)
    instance.add_endpoints("127.0.0.1", pod_endpoints)
    reg_msg2 = create_register_msg("d2d_job", "127.0.0.2", test_config)
    pod_endpoints2 = instance_assembler._build_single_endpoint(reg_msg2, 1)
    instance.add_endpoints("127.0.0.2", pod_endpoints2)

    metadata = AssembleInstanceMetadata(instance=instance)

    mock_peer = _make_mock_peer_instance_cross_node(
        "peer_job",
        test_config['role'],
        {0: "10.0.0.1", 1: "10.0.0.2"},
    )

    with (
        patch.object(instance_assembler, '_is_d2d_enabled_for_role', return_value=True),
        patch.object(InstanceManager(), 'get_instances', return_value=[mock_peer]),
        patch(
            'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command'
        ) as mock_send,
    ):
        mock_send.return_value = True

        result = instance_assembler._send_start_command(metadata)

        assert result is True
        assert mock_send.call_count == 2
        first_msg = mock_send.call_args_list[0][0][1]
        second_msg = mock_send.call_args_list[1][0][1]
        assert first_msg.d2d_peer_ips == ["0:10.0.0.1"]
        assert second_msg.d2d_peer_ips == ["1:10.0.0.2"]


def test_send_start_command_with_d2d_disabled(instance_assembler, test_config):
    """_send_start_command does not populate d2d_peer_ips when D2D is disabled."""
    instance = Instance(
        job_name="d2d_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )
    instance.add_node_mgr("127.0.0.1", "8088")
    reg_msg = create_register_msg("d2d_job", "127.0.0.1", test_config)
    pod_endpoints = instance_assembler._build_single_endpoint(reg_msg, 0)
    instance.add_endpoints("127.0.0.1", pod_endpoints)

    metadata = AssembleInstanceMetadata(instance=instance)

    mock_peer = _make_mock_readonly_instance("peer_job", test_config['role'], ["10.0.0.1"])

    with (
        patch.object(instance_assembler, '_is_d2d_enabled_for_role', return_value=False),
        patch.object(InstanceManager(), 'get_instances', return_value=[mock_peer]),
        patch(
            'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command'
        ) as mock_send,
    ):
        mock_send.return_value = True

        instance_assembler._send_start_command(metadata)

        called_msg = mock_send.call_args[0][1]
        assert called_msg.d2d_peer_ips is None


def test_send_start_command_with_d2d_enabled_no_peers(instance_assembler, test_config):
    """_send_start_command omits d2d_peer_ips when D2D is enabled but no peers found."""
    instance = Instance(
        job_name="d2d_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
    )
    instance.add_node_mgr("127.0.0.1", "8088")
    reg_msg = create_register_msg("d2d_job", "127.0.0.1", test_config)
    pod_endpoints = instance_assembler._build_single_endpoint(reg_msg, 0)
    instance.add_endpoints("127.0.0.1", pod_endpoints)

    metadata = AssembleInstanceMetadata(instance=instance)

    with (
        patch.object(instance_assembler, '_is_d2d_enabled_for_role', return_value=True),
        patch.object(InstanceManager(), 'get_instances', return_value=[]),
        patch(
            'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command'
        ) as mock_send,
    ):
        mock_send.return_value = True

        instance_assembler._send_start_command(metadata)

        called_msg = mock_send.call_args[0][1]
        assert called_msg.d2d_peer_ips is None


def test_collect_d2d_peer_ips_includes_headless(instance_assembler, test_config):
    """_collect_d2d_peer_ips includes headless peer endpoints for CP cross-node."""
    instance = Instance(
        job_name="current_job",
        model_name="test",
        id=99,
        role=test_config['role'],
        parallel_config=test_config['parallel_config'],
        enable_multi_endpoints=True,
    )
    metadata = AssembleInstanceMetadata(instance=instance)

    # Peer with both master (id=0) and slave (id=1, headless) endpoints
    mock_peer = Instance(
        job_name="peer_job",
        model_name="test",
        id=88,
        role=test_config['role'],
        parallel_config=ParallelConfig(),
        enable_multi_endpoints=True,
    )
    mock_peer.add_endpoints(
        "10.0.0.1",
        {0: Endpoint(id=0, ip="10.0.0.1", business_port="8000")},
    )
    mock_peer.add_endpoints(
        "10.0.0.2",
        {0: Endpoint(id=1, ip="10.0.0.2", business_port="8000", headless=True)},
    )
    ro_peer = ReadOnlyInstance(mock_peer)

    ep0 = Endpoint(id=0, ip="127.0.0.1", business_port="8000")
    ep1 = Endpoint(id=1, ip="127.0.0.1", business_port="8000")

    with patch.object(InstanceManager(), 'get_instances', return_value=[ro_peer]):
        # Master endpoint (id=0) matches peer's non-headless endpoint
        assert instance_assembler._collect_d2d_peer_ips(metadata, [ep0]) == ["0:10.0.0.1"]
        # Slave endpoint (id=1) matches peer's headless endpoint
        assert instance_assembler._collect_d2d_peer_ips(metadata, [ep1]) == ["1:10.0.0.2"]


def test_cross_node_pcp_assembly_waits_for_all_nodes(instance_assembler):
    """Test that nnodes > 1 waits for all nodes before assembling"""
    instance = Instance(
        job_name="test_pcp_wait",
        model_name="test_model",
        id=1,
        role="prefill",
        parallel_config=ParallelConfig(dp_size=1, tp_size=4),
        enable_multi_endpoints=True,
    )

    # Add only 1 node manager (nnodes=2, need 2)
    instance.add_node_mgr("127.0.0.1", "8080", device_num=8)
    endpoints = {0: Endpoint(id=0, ip="127.0.0.1", business_port="8000")}
    instance.add_endpoints("127.0.0.1", endpoints)

    metadata = AssembleInstanceMetadata(
        instance=instance,
        register_timestamp=time.time(),
        nnodes=2,
    )

    with patch.object(instance_assembler, '_filter_abnormal_endpoints'):
        instance_assembler._assemble_instance(metadata)

        # Should NOT be assembled because only 1/2 nodes registered
        assert metadata.register_status != RegisterStatus.ASSEMBLED

    # Add second node manager
    instance.add_node_mgr("127.0.0.2", "8080", device_num=8)
    endpoints2 = {0: Endpoint(id=1, ip="127.0.0.2", business_port="8000")}
    instance.add_endpoints("127.0.0.2", endpoints2)

    with patch.object(instance_assembler, '_filter_abnormal_endpoints'):
        instance_assembler._assemble_instance(metadata)

        # Should be assembled now with 2/2 nodes
        assert metadata.register_status == RegisterStatus.ASSEMBLED


def test_nnodes_default_backward_compatible(instance_assembler):
    """Test that nnodes=1 (default) uses existing is_endpoints_enough logic"""
    instance = Instance(
        job_name="test_nnodes_default",
        model_name="test_model",
        id=1,
        role="prefill",
        parallel_config=ParallelConfig(dp_size=2, tp_size=4),
        enable_multi_endpoints=True,
    )

    # Add 1 node manager with 1 endpoint
    instance.add_node_mgr("127.0.0.1", "8080", device_num=8)
    endpoints = {0: Endpoint(id=0, ip="127.0.0.1", business_port="8000")}
    instance.add_endpoints("127.0.0.1", endpoints)

    # nnodes=1 (default) — should use is_endpoints_enough()
    # With dp_size=2 and only 1 endpoint, is_endpoints_enough returns False
    metadata = AssembleInstanceMetadata(
        instance=instance,
        register_timestamp=time.time(),
        nnodes=1,
    )

    with patch.object(instance_assembler, '_filter_abnormal_endpoints'):
        instance_assembler._assemble_instance(metadata)
        # Should NOT be assembled: dp_size=2, only 1 endpoint
        assert metadata.register_status != RegisterStatus.ASSEMBLED


def test_cross_node_pcp_assembly_extra_nodes(instance_assembler):
    """Test that node_managers > nnodes still assembles (tolerant)"""
    instance = Instance(
        job_name="test_pcp_extra",
        model_name="test_model",
        id=1,
        role="prefill",
        parallel_config=ParallelConfig(dp_size=1, tp_size=4),
        enable_multi_endpoints=True,
    )

    # Add 3 node managers when nnodes=2
    for ip_suffix in ["1", "2", "3"]:
        instance.add_node_mgr(f"127.0.0.{ip_suffix}", "8080", device_num=8)
        endpoints = {0: Endpoint(id=int(ip_suffix) - 1, ip=f"127.0.0.{ip_suffix}", business_port="8000")}
        instance.add_endpoints(f"127.0.0.{ip_suffix}", endpoints)

    metadata = AssembleInstanceMetadata(
        instance=instance,
        register_timestamp=time.time(),
        nnodes=2,
    )

    with patch.object(instance_assembler, '_filter_abnormal_endpoints'):
        instance_assembler._assemble_instance(metadata)
        # Should be assembled: 3 >= 2
        assert metadata.register_status == RegisterStatus.ASSEMBLED


def test_cross_node_pcp_with_dp_waits_for_all_groups(instance_assembler):
    """DP=4, PCP nnodes=2: needs dp*nnodes=8 nodes, not just 2."""
    instance = Instance(
        job_name="test_pcp_dp_combo",
        model_name="test_model",
        id=1,
        role="prefill",
        parallel_config=ParallelConfig(dp_size=4, tp_size=16, pcp_size=2),
        enable_multi_endpoints=True,
    )

    # Add 7 node managers (1 short of 8)
    for i in range(7):
        instance.add_node_mgr(f"10.0.0.{i + 1}", "8080", device_num=16)
        instance.add_endpoints(
            f"10.0.0.{i + 1}",
            {0: Endpoint(id=i, ip=f"10.0.0.{i + 1}", business_port="8000")},
        )

    metadata = AssembleInstanceMetadata(instance=instance, nnodes=2)

    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
        # 7 < dp(4)*nnodes(2)=8 → not ready
        assert metadata.register_status != RegisterStatus.ASSEMBLED

    # Add the 8th node
    instance.add_node_mgr("10.0.0.8", "8080", device_num=16)
    instance.add_endpoints("10.0.0.8", {0: Endpoint(id=7, ip="10.0.0.8", business_port="8000")})

    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
        # 8 >= 8 → ready
        assert metadata.register_status == RegisterStatus.ASSEMBLED


def test_send_start_command_assigns_node_rank(instance_assembler):
    """Test that _send_start_command assigns node_rank by registration order"""
    instance = Instance(
        job_name="test_node_rank",
        model_name="test_model",
        id=1,
        role="prefill",
        parallel_config=ParallelConfig(dp_size=1, tp_size=4),
        enable_multi_endpoints=True,
    )

    # Add 3 node managers in registration order
    instance.add_node_mgr("10.0.0.2", "8080", device_num=8)
    instance.add_node_mgr("10.0.0.1", "8080", device_num=8)
    instance.add_node_mgr("10.0.0.3", "8080", device_num=8)

    # Add endpoints for each
    instance.add_endpoints("10.0.0.2", {0: Endpoint(id=0, ip="10.0.0.2", business_port="8000")})
    instance.add_endpoints("10.0.0.1", {0: Endpoint(id=0, ip="10.0.0.1", business_port="8000")})
    instance.add_endpoints("10.0.0.3", {0: Endpoint(id=0, ip="10.0.0.3", business_port="8000")})

    metadata = AssembleInstanceMetadata(instance=instance, nnodes=3)

    sent_msgs = []

    def capture_call(node_mgr, start_cmd_msg):
        sent_msgs.append((node_mgr.pod_ip, start_cmd_msg.node_rank))
        return True

    with patch(
        'motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command',
        side_effect=capture_call,
    ):
        instance_assembler._send_start_command(metadata)

    # Verify 3 calls
    assert len(sent_msgs) == 3

    # Registration order: 10.0.0.2→rank 0 (first), 10.0.0.1→rank 1, 10.0.0.3→rank 2
    assert sent_msgs[0] == ("10.0.0.2", 0)
    assert sent_msgs[1] == ("10.0.0.1", 1)
    assert sent_msgs[2] == ("10.0.0.3", 2)


def test_send_start_command_node_rank_modulo_for_dp_pcp(instance_assembler):
    """DP=2, nnodes=2, 4 nodes: node_rank = registration_index % nnodes (0,1,0,1)."""
    instance = Instance(
        job_name="test_node_rank_mod",
        model_name="test_model",
        id=1,
        role="prefill",
        parallel_config=ParallelConfig(dp_size=2, tp_size=4, pcp_size=2),
        enable_multi_endpoints=True,
    )

    for i in range(4):
        instance.add_node_mgr(f"10.0.0.{i + 1}", "8080", device_num=8)
        instance.add_endpoints(
            f"10.0.0.{i + 1}",
            {0: Endpoint(id=i, ip=f"10.0.0.{i + 1}", business_port="8000")},
        )

    metadata = AssembleInstanceMetadata(instance=instance, nnodes=2)

    sent_ranks = {}

    def capture_call(node_mgr, start_cmd_msg):
        sent_ranks[node_mgr.pod_ip] = start_cmd_msg.node_rank
        return True

    with patch(
        "motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command",
        side_effect=capture_call,
    ):
        instance_assembler._send_start_command(metadata)

    # node_rank = registration_index % 2 → 0,1,0,1
    assert sent_ranks["10.0.0.1"] == 0
    assert sent_ranks["10.0.0.2"] == 1
    assert sent_ranks["10.0.0.3"] == 0
    assert sent_ranks["10.0.0.4"] == 1


def test_register_msg_nnodes_stored_in_metadata(instance_assembler, test_config):
    """Test that nnodes from RegisterMsg is stored in AssembleInstanceMetadata"""
    job_name = "test_nnodes_stored"
    msg = create_register_msg(
        job_name,
        test_config['pod_ip1'],
        test_config,
        nnodes=3,
    )
    result = instance_assembler.register(msg)
    assert result == 0
    metadata = instance_assembler.instances[job_name]
    assert metadata.nnodes == 3, f"Expected nnodes=3, got {metadata.nnodes}"


def test_deregister_allows_immediate_registration_by_job_name(instance_assembler, test_config, mock_config):
    manager = InstanceManager(mock_config)
    msg = create_dp_rank_msg("p0", test_config["pod_ip1"], dp_size=1)
    assert instance_assembler.register(msg) == 0
    instance = instance_assembler.instances.pop("p0").instance
    manager.add_instance(instance)
    instance.update_instance_status(InsStatus.ACTIVE)
    assert instance_assembler.register(msg) == -1
    assert not manager.deregister("d0")
    with patch.object(manager, "notify") as notify:
        assert manager.deregister("p0")
        notify.assert_called_once()
    assert instance.status == InsStatus.DELETED
    assert instance_assembler.register(msg) == 0


def test_deregister_rejects_shared_instance(instance_assembler, test_config, mock_config):
    manager = InstanceManager(mock_config)
    msg = create_dp_rank_msg("p0", test_config["pod_ip1"], dp_size=1)
    instance_assembler.register(msg)
    instance = instance_assembler.instances.pop("p0").instance
    manager.add_instance(instance)
    instance.nnodes = 2
    assert not manager.deregister("p0")
    instance.nnodes = 1
    instance.add_node_mgr(test_config["pod_ip2"], "8088")
    assert not manager.deregister("p0")
    assert manager.find_instance(instance.id) is instance


def test_register_msg_nnodes_default(instance_assembler, test_config):
    """Test that nnodes defaults to 1 when not specified"""
    job_name = "test_nnodes_default_reg"
    msg = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    result = instance_assembler.register(msg)
    assert result == 0
    metadata = instance_assembler.instances[job_name]
    assert metadata.nnodes == 1, f"Expected default nnodes=1, got {metadata.nnodes}"


def test_reregister_preserves_nnodes(instance_assembler, test_config):
    """Test that reregister NOT_REGISTERED path preserves nnodes from ReregisterMsg."""
    job_name = "test_reregister_nnodes"
    config = test_config.copy()

    # Simulate first registration
    register_msg = create_register_msg(job_name, config['pod_ip1'], config, nnodes=2)
    result = instance_assembler.register(register_msg)
    assert result == 0
    assert instance_assembler.instances[job_name].nnodes == 2

    # Clear instances to simulate Controller restart
    instance_assembler.instances.clear()

    # Reregister with nnodes
    endpoint = Endpoint(id=0, ip=config['pod_ip1'], business_port="8000")
    reregister_msg = ReregisterMsg(
        job_name=job_name,
        model_name="test_model",
        instance_id=1,
        role=config['role'],
        pod_ip=config['pod_ip1'],
        nm_port="8088",
        parallel_config=config['parallel_config'],
        endpoints=[endpoint],
        enable_multi_endpoints=True,
        nnodes=2,
    )
    result = instance_assembler.reregister(reregister_msg)
    assert result == 0
    assert instance_assembler.instances[job_name].nnodes == 2


# ===== Headless Endpoint Marking Tests (Cross-Node PCP) =====


def test_cross_node_pcp_marks_slave_endpoints_headless(instance_assembler):
    """When nnodes > 1, slave node endpoints (node_rank > 0) are marked headless."""
    instance = Instance(
        job_name="test_headless_marking",
        model_name="test_model",
        id=1,
        role="prefill",
        parallel_config=ParallelConfig(dp_size=1, tp_size=4),
        enable_multi_endpoints=True,
    )

    # First registered = master (10.0.0.10), second = slave (10.0.0.2)
    instance.add_node_mgr("10.0.0.10", "8080", device_num=8)
    instance.add_node_mgr("10.0.0.2", "8080", device_num=8)

    # Add endpoints for both
    instance.add_endpoints("10.0.0.10", {0: Endpoint(id=0, ip="10.0.0.10", business_port="8000")})
    instance.add_endpoints("10.0.0.2", {0: Endpoint(id=0, ip="10.0.0.2", business_port="8000")})

    metadata = AssembleInstanceMetadata(instance=instance, nnodes=2)

    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)

    assert metadata.register_status == RegisterStatus.ASSEMBLED

    # First registered (10.0.0.10) = master, should NOT be headless
    eps_master = instance.get_endpoints("10.0.0.10")
    for ep in eps_master.values():
        assert ep.headless is False, f"Master endpoint {ep.ip} should not be headless"

    # Second registered (10.0.0.2) = slave, should be headless
    eps_slave = instance.get_endpoints("10.0.0.2")
    for ep in eps_slave.values():
        assert ep.headless is True, f"Slave endpoint {ep.ip} should be headless"

    # get_all_endpoints should only return the master
    all_eps = instance.get_all_endpoints()
    assert len(all_eps) == 1
    assert all_eps[0].ip == "10.0.0.10"


def test_cross_node_pcp_reregister_preserves_headless(instance_assembler):
    """Re-registration uses node_rank from ReregisterMsg, not registration order."""
    # Simulate slave re-registering first after Controller restart
    slave_endpoint = Endpoint(id=0, ip="10.0.0.200", business_port="8000")
    master_endpoint = Endpoint(id=1, ip="10.0.0.1", business_port="8000")

    # Slave (node_rank=1) re-registers first
    slave_msg = ReregisterMsg(
        job_name="test_reregister_headless",
        model_name="test_model",
        instance_id=1,
        role="prefill",
        pod_ip="10.0.0.200",
        nm_port="8088",
        parallel_config=ParallelConfig(dp_size=1, tp_size=4),
        endpoints=[slave_endpoint],
        nnodes=2,
        node_rank=1,
    )
    instance_assembler.reregister(slave_msg)

    # Master (node_rank=0) re-registers second
    master_msg = ReregisterMsg(
        job_name="test_reregister_headless",
        model_name="test_model",
        instance_id=1,
        role="prefill",
        pod_ip="10.0.0.1",
        nm_port="8088",
        parallel_config=ParallelConfig(dp_size=1, tp_size=4),
        endpoints=[master_endpoint],
        nnodes=2,
        node_rank=0,
    )
    instance_assembler.reregister(master_msg)

    metadata = instance_assembler.instances["test_reregister_headless"]
    assert metadata.nnodes == 2
    assert metadata.is_reregister is True

    # Slave endpoint should be headless (node_rank=1), master should not
    eps_slave = metadata.instance.get_endpoints("10.0.0.200")
    for ep in eps_slave.values():
        assert ep.headless is True

    eps_master = metadata.instance.get_endpoints("10.0.0.1")
    for ep in eps_master.values():
        assert ep.headless is False


def test_cross_node_pcp_no_headless_when_nnodes_is_one(instance_assembler):
    """When nnodes=1, no endpoints are marked headless."""
    instance = Instance(
        job_name="test_no_headless_nnodes1",
        model_name="test_model",
        id=1,
        role="prefill",
        parallel_config=ParallelConfig(dp_size=2, tp_size=4),
        enable_multi_endpoints=True,
    )

    instance.add_node_mgr("10.0.0.1", "8080", device_num=8)
    instance.add_node_mgr("10.0.0.2", "8080", device_num=8)
    instance.add_endpoints("10.0.0.1", {0: Endpoint(id=0, ip="10.0.0.1", business_port="8000")})
    instance.add_endpoints("10.0.0.2", {0: Endpoint(id=1, ip="10.0.0.2", business_port="8000")})

    metadata = AssembleInstanceMetadata(instance=instance, nnodes=1)

    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)

    assert metadata.register_status == RegisterStatus.ASSEMBLED

    # No endpoints should be headless
    for ep in instance.get_all_endpoints():
        assert ep.headless is False


def test_reregister_does_not_mark_headless_when_nnodes_is_one(instance_assembler):
    """Multi-pod DP (nnodes=1) keeps endpoints routable even when node_rank is the pod index."""
    endpoints_pod0 = [
        Endpoint(id=0, ip="10.244.204.243", business_port="10000"),
        Endpoint(id=1, ip="10.244.204.243", business_port="10002"),
        Endpoint(id=2, ip="10.244.204.243", business_port="10004"),
        Endpoint(id=3, ip="10.244.204.243", business_port="10006"),
    ]
    endpoints_pod1 = [
        Endpoint(id=4, ip="10.244.66.149", business_port="10000"),
        Endpoint(id=5, ip="10.244.66.149", business_port="10002"),
        Endpoint(id=6, ip="10.244.66.149", business_port="10004"),
        Endpoint(id=7, ip="10.244.66.149", business_port="10006"),
    ]

    msg0 = ReregisterMsg(
        job_name="test_reregister_nnodes1_headless",
        model_name="test_model",
        instance_id=1,
        role="decode",
        pod_ip="10.244.204.243",
        nm_port="8088",
        parallel_config=ParallelConfig(dp_size=8, tp_size=2),
        endpoints=endpoints_pod0,
        nnodes=1,
        node_rank=0,
        enable_multi_endpoints=True,
    )
    msg1 = ReregisterMsg(
        job_name="test_reregister_nnodes1_headless",
        model_name="test_model",
        instance_id=1,
        role="decode",
        pod_ip="10.244.66.149",
        nm_port="8088",
        parallel_config=ParallelConfig(dp_size=8, tp_size=2),
        endpoints=endpoints_pod1,
        nnodes=1,
        node_rank=1,
        enable_multi_endpoints=True,
    )
    assert instance_assembler.reregister(msg0) == 0
    assert instance_assembler.reregister(msg1) == 0

    instance = instance_assembler.instances["test_reregister_nnodes1_headless"].instance
    all_eps = instance.get_all_endpoints()
    assert {ep.id for ep in all_eps} == {0, 1, 2, 3, 4, 5, 6, 7}
    assert all(ep.headless is False for ep in all_eps)


def test_register_records_snapshot_dp_master_ip_when_is_master(instance_assembler, test_config):
    """Register with is_master=True records snapshot_dp_master_ip on instance metadata."""
    job_name = "test_snapshot_master_register"
    slave_msg = create_register_msg(job_name, "10.0.0.2", test_config, is_master=False)
    master_msg = create_register_msg(job_name, "10.0.0.1", test_config, is_master=True)

    assert instance_assembler.register(slave_msg) == 0
    assert instance_assembler.register(master_msg) == 0

    metadata = instance_assembler.instances[job_name]
    assert metadata.snapshot_dp_master_ip == "10.0.0.1"


def test_send_start_command_uses_snapshot_dp_master_ip(instance_assembler, test_config):
    """Start command uses snapshot_dp_master_ip instead of first registered node."""
    job_name = "test_snapshot_master_start"
    metadata = create_assembled_instance(instance_assembler, job_name, test_config)
    metadata.snapshot_dp_master_ip = "10.0.0.99"

    with patch(
        "motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command"
    ) as mock_send:
        mock_send.return_value = True
        assert instance_assembler._send_start_command(metadata) is True

        master_ips = {call.args[1].master_dp_ip for call in mock_send.call_args_list}
        assert master_ips == {"10.0.0.99"}


# ===== Register/Reregister Isolation Tests =====


def test_register_rejected_when_reregister_assembling(instance_assembler, test_config):
    """register should be rejected when an ASSEMBLING instance was created by reregister.

    Scenario: one pod already called reregister (creating an ASSEMBLING instance with
    is_reregister=True), then another pod calls register. The register should be
    rejected because register and reregister pods must not be assembled together.
    """
    job_name = "test_register_rejected"

    # First, create an ASSEMBLING instance via reregister
    reg_msg = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    endpoints = instance_assembler._build_multi_endpoints(reg_msg, [0, 1])
    rereg_msg = create_reregister_msg(
        job_name, test_config['pod_ip1'], instance_id=10, config=test_config, endpoints=endpoints
    )
    result = instance_assembler.reregister(rereg_msg)
    assert result == 0
    assert job_name in instance_assembler.instances
    assert instance_assembler.instances[job_name].is_reregister is True

    # Now try to register a second pod — should be rejected
    msg = create_register_msg(job_name, test_config['pod_ip2'], test_config)
    result = instance_assembler.register(msg)
    assert result == -1

    # Verify the instance is still there with only one pod
    assert job_name in instance_assembler.instances
    metadata = instance_assembler.instances[job_name]
    assert metadata.is_reregister is True
    assert len(metadata.instance.endpoints) == 1  # Only the reregister pod


def test_reregister_rejected_when_register_assembling(instance_assembler, test_config):
    """reregister should be rejected when an ASSEMBLING instance was created by register.

    Scenario: one pod already called register (creating an ASSEMBLING instance with
    is_reregister=False), then another pod calls reregister (e.g. because it got 503
    and thinks Controller restarted). The reregister should be rejected because
    register and reregister pods must not be assembled together.
    """
    job_name = "test_reregister_rejected"

    # First, create an ASSEMBLING instance via register
    msg = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    result = instance_assembler.register(msg)
    assert result == 0
    assert job_name in instance_assembler.instances
    assert instance_assembler.instances[job_name].is_reregister is False

    # Now try to reregister a second pod — should be rejected
    reg_msg2 = create_register_msg(job_name, test_config['pod_ip2'], test_config)
    endpoints = instance_assembler._build_multi_endpoints(reg_msg2, [2, 3])
    rereg_msg = create_reregister_msg(
        job_name, test_config['pod_ip2'], instance_id=0, config=test_config, endpoints=endpoints
    )
    result = instance_assembler.reregister(rereg_msg)
    assert result == -1

    # Verify the instance is still there with only one pod
    assert job_name in instance_assembler.instances
    metadata = instance_assembler.instances[job_name]
    assert metadata.is_reregister is False
    assert len(metadata.instance.endpoints) == 1  # Only the register pod


def test_register_rejected_when_reregister_assembling_new_instance(instance_assembler, test_config):
    """register creates a new instance ID when rejected by reregister assembly.

    When register is rejected due to an ongoing reregister assembly, the register
    pod should receive -1. When the reregister assembly completes or times out,
    a subsequent register for the same job_name should be able to create a fresh
    instance.
    """
    job_name = "test_register_after_reject"

    # Create an ASSEMBLING instance via reregister
    reg_msg = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    endpoints = instance_assembler._build_multi_endpoints(reg_msg, [0, 1])
    rereg_msg = create_reregister_msg(
        job_name, test_config['pod_ip1'], instance_id=10, config=test_config, endpoints=endpoints
    )
    result = instance_assembler.reregister(rereg_msg)
    assert result == 0

    # register from another pod should be rejected
    msg = create_register_msg(job_name, test_config['pod_ip2'], test_config)
    result = instance_assembler.register(msg)
    assert result == -1

    # Remove the reregister instance (simulating timeout/cleanup)
    del instance_assembler.instances[job_name]

    # Now register should succeed — fresh instance, new ID
    msg2 = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    result = instance_assembler.register(msg2)
    assert result == 0
    assert job_name in instance_assembler.instances
    # ins_id_cnt was 10+1 from reregister, then incremented by this register
    assert instance_assembler.instances[job_name].is_reregister is False


# ===== Controller Restart Recovery Tests =====


def test_restore_data_sets_is_reregister_true(instance_assembler, test_config):
    """After Controller restart, restore_data marks all instances as is_reregister=True.

    Before restart, the instance was created by register (is_reregister=False).
    After restart, all pods will call reregister to rejoin, so restored instances
    must have is_reregister=True to avoid being rejected by the reregister check.
    """
    job_name = "test_restore_sets_reregister"

    # Create an instance via register (is_reregister=False)
    metadata = create_assembled_instance(instance_assembler, job_name, test_config)
    assert metadata.is_reregister is False

    # Enable persistence and mock restore
    instance_assembler.etcd_config.enable_etcd_persistence = True

    with patch.object(instance_assembler.etcd_client, 'restore_data') as mock_restore:
        metadata_data = metadata.model_dump(mode='json')
        assembler_data = {
            "ins_id_cnt": instance_assembler.ins_id_cnt,
            "instances": {job_name: metadata_data},
        }
        state = PersistentState(data=assembler_data, version=1, timestamp=time.time(), checksum="")
        state.checksum = state.calculate_checksum()
        mock_restore.return_value = {"state": state}

        # Simulate Controller restart: create new assembler, restore
        with patch('threading.Thread'), patch('motor.controller.core.instance_assembler.EtcdClient'):
            new_config = ControllerConfig()
            new_config.etcd_config.enable_etcd_persistence = True
            new_config.instance_config.instance_assemble_timeout = 1.0
            new_config.instance_config.instance_assembler_check_interval = 0.1
            new_config.instance_config.instance_assembler_cmd_send_interval = 0.1
            new_config.instance_config.send_cmd_retry_times = 3
            new_assembler = InstanceAssembler(new_config)

            # Restore data — should mark is_reregister=True
            restore_result = new_assembler.restore_data()
            assert restore_result is True

            # Verify restored instance has is_reregister=True
            assert job_name in new_assembler.instances
            restored_metadata = new_assembler.instances[job_name]
            assert restored_metadata.is_reregister is True


def test_reregister_succeeds_after_controller_restart(instance_assembler, test_config):
    """Controller restart: restore + reregister + assemble completes successfully.

    Full recovery path:
    1. Pre-restart: instance created by register, ASSEMBLING (1 pod, not enough)
    2. Controller restarts → restore_data → is_reregister=True
    3. Pod calls reregister → accepted (is_reregister matches)
    4. A second pod also calls reregister → instance completes assembly
    """
    job_name = "test_reregister_after_restart"

    # Step 1: Pre-restart — one pod registered via register, instance is ASSEMBLING
    msg = create_register_msg(job_name, test_config['pod_ip1'], test_config)
    result = instance_assembler.register(msg)
    assert result == 0
    assert instance_assembler.instances[job_name].is_reregister is False

    # Persist the ASSEMBLING instance (not yet assembled)
    metadata = instance_assembler.instances[job_name]
    instance_assembler.etcd_config.enable_etcd_persistence = True

    with patch.object(instance_assembler.etcd_client, 'restore_data') as mock_restore:
        metadata_data = metadata.model_dump(mode='json')
        assembler_data = {
            "ins_id_cnt": instance_assembler.ins_id_cnt,
            "instances": {job_name: metadata_data},
        }
        state = PersistentState(data=assembler_data, version=1, timestamp=time.time(), checksum="")
        state.checksum = state.calculate_checksum()
        mock_restore.return_value = {"state": state}

        # Step 2: Simulate Controller restart — new assembler, restore data
        with patch('threading.Thread'), patch('motor.controller.core.instance_assembler.EtcdClient'):
            new_config = ControllerConfig()
            new_config.etcd_config.enable_etcd_persistence = True
            new_config.instance_config.instance_assemble_timeout = 1.0
            new_config.instance_config.instance_assembler_check_interval = 0.1
            new_config.instance_config.instance_assembler_cmd_send_interval = 0.1
            new_config.instance_config.send_cmd_retry_times = 3
            new_assembler = InstanceAssembler(new_config)

            assert new_assembler.restore_data() is True
            assert new_assembler.instances[job_name].is_reregister is True

            # Step 3: Pod 1 calls reregister → should succeed (returns 0, not -1)
            reg_msg = create_register_msg(job_name, test_config['pod_ip1'], test_config)
            endpoints = new_assembler._build_multi_endpoints(reg_msg, [0, 1])
            rereg_msg1 = create_reregister_msg(
                job_name,
                test_config['pod_ip1'],
                instance_id=1,
                config=test_config,
                endpoints=endpoints,
            )
            result1 = new_assembler.reregister(rereg_msg1)
            assert result1 == 0

            # Step 4: Pod 2 calls reregister → instance gets enough endpoints → assembly completes
            reg_msg2 = create_register_msg(job_name, test_config['pod_ip2'], test_config)
            endpoints2 = new_assembler._build_multi_endpoints(reg_msg2, [2, 3])
            rereg_msg2 = create_reregister_msg(
                job_name,
                test_config['pod_ip2'],
                instance_id=1,
                config=test_config,
                endpoints=endpoints2,
            )
            result2 = new_assembler.reregister(rereg_msg2)
            assert result2 == 0

            # Assembly should complete (instance moved to InstanceManager)
            metadata_after = new_assembler.instances[job_name]
            with patch.object(new_assembler, '_filter_abnormal_endpoints'):
                new_assembler._assemble_instance(metadata_after)

            # For reregister, instance is popped from assembler after assembly
            assert job_name not in new_assembler.instances

            # Verify instance is in InstanceManager
            im = InstanceManager()
            assert im.has_instance_by_job_name(job_name)


def test_register_keeps_master_when_existing_master_node_alive(instance_assembler, test_config):
    """A conflicting is_master is ignored while the recorded master node is still registered."""
    job_name = "test_snapshot_master_keep"
    master_msg = create_register_msg(job_name, "10.0.0.1", test_config, is_master=True)
    assert instance_assembler.register(master_msg) == 0

    conflicting_msg = create_register_msg(job_name, "10.0.0.2", test_config, is_master=True)
    assert instance_assembler.register(conflicting_msg) == 0

    metadata = instance_assembler.instances[job_name]
    assert metadata.snapshot_dp_master_ip == "10.0.0.1"


def test_register_new_master_overrides_stale_snapshot_dp_master_ip(instance_assembler, test_config):
    """A new is_master overrides a stale snapshot_dp_master_ip whose node is no longer registered."""
    job_name = "test_snapshot_master_override"
    slave_msg = create_register_msg(job_name, "10.0.0.2", test_config, is_master=False)
    assert instance_assembler.register(slave_msg) == 0

    metadata = instance_assembler.instances[job_name]
    metadata.snapshot_dp_master_ip = "10.0.0.99"  # stale master whose node is gone

    master_msg = create_register_msg(job_name, "10.0.0.1", test_config, is_master=True)
    assert instance_assembler.register(master_msg) == 0

    assert metadata.snapshot_dp_master_ip == "10.0.0.1"


def test_assemble_clears_stale_snapshot_dp_master_ip(instance_assembler, test_config):
    """Assembly clears snapshot_dp_master_ip when the recorded master node was filtered out."""
    job_name = "test_snapshot_master_stale_clear"
    msg = create_register_msg(job_name, "10.0.0.2", test_config, is_master=False)
    assert instance_assembler.register(msg) == 0

    metadata = instance_assembler.instances[job_name]
    metadata.snapshot_dp_master_ip = "10.0.0.99"  # node no longer registered

    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)

    assert metadata.snapshot_dp_master_ip is None


def test_send_start_command_returns_false_when_no_endpoints(instance_assembler):
    """No node manager has endpoints -> start must fail, not fake success."""
    instance = Instance(
        job_name="test_no_endpoints",
        model_name="test_model",
        id=1,
        role="prefill",
        parallel_config=ParallelConfig(dp_size=1, tp_size=4),
        enable_multi_endpoints=True,
    )
    # Node manager registered but no endpoints were ever attached.
    instance.add_node_mgr("127.0.0.1", "8080", device_num=8)

    metadata = AssembleInstanceMetadata(
        instance=instance,
        register_timestamp=time.time(),
        nnodes=1,
    )
    metadata.register_status = RegisterStatus.ASSEMBLED

    with (
        patch.object(instance_assembler, "_is_d2d_enabled_for_role", return_value=False),
        patch(
            "motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command"
        ) as mock_send,
    ):
        result = instance_assembler._send_start_command(metadata)

    assert result is False
    mock_send.assert_not_called()


def test_send_start_command_fails_when_cross_node_partial_endpoints(instance_assembler, test_config):
    """nnodes>1: missing endpoints on any required node manager must fail start."""
    instance = Instance(
        job_name="test_cross_node_partial_endpoints",
        model_name="test_model",
        id=1,
        role=test_config["role"],
        parallel_config=test_config["parallel_config"],
        enable_multi_endpoints=True,
    )
    instance.add_node_mgr("127.0.0.1", "8088")
    instance.add_node_mgr("127.0.0.2", "8089")

    # Only the first node manager has endpoints; the second is required for PP/PCP.
    reg_msg = create_register_msg("test_cross_node_partial_endpoints", "127.0.0.1", test_config)
    pod_endpoints = instance_assembler._build_single_endpoint(reg_msg, 0)
    instance.add_endpoints("127.0.0.1", pod_endpoints)

    metadata = AssembleInstanceMetadata(
        instance=instance,
        register_timestamp=time.time(),
        nnodes=2,
    )
    metadata.register_status = RegisterStatus.ASSEMBLED

    with (
        patch.object(instance_assembler, "_is_d2d_enabled_for_role", return_value=False),
        patch(
            "motor.controller.api_client.node_manager_api_client.NodeManagerApiClient.send_start_command"
        ) as mock_send,
    ):
        mock_send.return_value = True
        result = instance_assembler._send_start_command(metadata)

    assert result is False
    # Must not report success after only a subset of required nodes were started.
    assert mock_send.call_count <= 1


@pytest.mark.parametrize("physical_ids", [["4", "5", "6", "7"], ["14", "15", "6", "7"]])
def test_registration_preserves_physical_ownership(instance_assembler, test_config, physical_ids):
    """Hardware faults must match the actual DP devices, also after re-registration."""
    from motor.controller.fault_tolerance.strategy.engine_ft.dp_scaling.topology import FaultNormalizer
    from motor.controller.fault_tolerance.fault_types import FaultInfo

    msg = create_register_msg("decode", test_config["pod_ip1"], test_config, physical_device_ids=physical_ids)
    endpoints = instance_assembler._build_multi_endpoints(msg, [0, 1])
    assert [[d.device_id for d in e.device_infos] for e in endpoints.values()] == [physical_ids[:2], physical_ids[2:]]
    instance = MagicMock(endpoints={msg.pod_ip: endpoints})
    assert FaultNormalizer.hardware_fault_affects_instance(instance, msg.pod_ip, FaultInfo(npu_name="npu-6"))
    assert not FaultNormalizer.hardware_fault_affects_instance(instance, msg.pod_ip, FaultInfo(npu_name="npu-0"))
    ranks, keys = FaultNormalizer.hardware_dp_ranks(instance, [("uce", msg.pod_ip, FaultInfo(npu_name="npu-6"))])
    assert (ranks, keys) == ({1}, {"uce"})
    reregister = create_reregister_msg("decode", msg.pod_ip, 5, test_config, endpoints)
    assert [d.device_id for e in reregister.endpoints for d in e.device_infos] == physical_ids


@pytest.mark.parametrize("ids", [["6"], ["4", "5", "6", "6"], ["4", "5", "6", "bad"]])
def test_registration_rejects_incomplete_physical_mapping(test_config, ids):
    with pytest.raises(ValueError, match="physical_device_ids"):
        create_register_msg("decode", test_config["pod_ip1"], test_config, physical_device_ids=ids)


def test_adopt_new_instance_allocates_ids_and_constructs_device_infos(instance_assembler, test_config):
    """Minimal ip+port adoption: Controller allocates ids and device ownership."""
    msg = create_adopt_msg("adopt-new", test_config["pod_ip1"], test_config)

    response = instance_assembler.adopt(msg)

    assert response.state == "assembling"
    assert response.instance_id == 1
    assert response.already_managed is False
    assert [endpoint.id for endpoint in response.endpoints] == [0, 1]
    assert [endpoint.ip for endpoint in response.endpoints] == [test_config["pod_ip1"]] * 2

    metadata = instance_assembler.instances["adopt-new"]
    assert metadata.is_reregister is True
    endpoints = metadata.instance.get_endpoints(test_config["pod_ip1"])
    assert [device.device_id for device in endpoints[0].device_infos] == ["0", "1"]
    assert [device.rank_id for device in endpoints[0].device_infos] == ["0", "1"]
    assert [device.device_id for device in endpoints[1].device_infos] == ["2", "3"]
    assert [device.rank_id for device in endpoints[1].device_infos] == ["2", "3"]


def test_adopt_two_nodes_assembles_without_start_command(instance_assembler, test_config):
    job_name = "adopt-two-nodes"
    first = instance_assembler.adopt(create_adopt_msg(job_name, test_config["pod_ip1"], test_config))
    second = instance_assembler.adopt(create_adopt_msg(job_name, test_config["pod_ip2"], test_config, node_rank=1))

    assert [endpoint.id for endpoint in first.endpoints] == [0, 1]
    assert [endpoint.id for endpoint in second.endpoints] == [2, 3]

    metadata = instance_assembler.instances[job_name]
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        with patch("motor.controller.core.instance_assembler.NodeManagerApiClient.send_start_command") as send_start:
            instance_assembler._assemble_instance(metadata)
            send_start.assert_not_called()

    instance = InstanceManager().get_instance_by_job_name(job_name)
    assert instance is not None
    assert instance.get_endpoints_num() == 4
    assert job_name not in instance_assembler.instances


def test_adopt_allocates_instance_id_skipping_managed_instances(instance_assembler, test_config):
    existing = Instance(
        job_name="native",
        model_name="test_model",
        id=1,
        role=test_config["role"],
        parallel_config=test_config["parallel_config"],
    )
    InstanceManager().add_instance(existing)

    response = instance_assembler.adopt(create_adopt_msg("adopt-skip", test_config["pod_ip1"], test_config))

    assert response.instance_id == 2


def test_adopt_active_same_topology_is_idempotent(instance_assembler, test_config):
    job_name = "adopt-idempotent"
    parallel_config = ParallelConfig(dp_size=2, tp_size=2)
    instance_assembler.adopt(
        create_adopt_msg(job_name, test_config["pod_ip1"], test_config, parallel_config=parallel_config)
    )
    metadata = instance_assembler.instances[job_name]
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
    instance = InstanceManager().get_instance_by_job_name(job_name)
    instance.update_instance_status(InsStatus.ACTIVE)

    again = instance_assembler.adopt(
        create_adopt_msg(job_name, test_config["pod_ip1"], test_config, parallel_config=parallel_config)
    )

    assert again.already_managed is True
    assert again.state == "active"
    assert [endpoint.id for endpoint in again.endpoints] == [0, 1]


def test_adopt_active_changed_endpoints_conflicts(instance_assembler, test_config):
    job_name = "adopt-active-conflict"
    parallel_config = ParallelConfig(dp_size=2, tp_size=2)
    instance_assembler.adopt(
        create_adopt_msg(job_name, test_config["pod_ip1"], test_config, parallel_config=parallel_config)
    )
    metadata = instance_assembler.instances[job_name]
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
    instance = InstanceManager().get_instance_by_job_name(job_name)
    instance.update_instance_status(InsStatus.ACTIVE)

    with pytest.raises(AdoptConflict, match="endpoints changed"):
        instance_assembler.adopt(
            create_adopt_msg(
                job_name,
                test_config["pod_ip1"],
                test_config,
                parallel_config=parallel_config,
                ports=("8080", "9999"),
            )
        )


def test_adopt_rejects_instance_id_owned_by_another_job(instance_assembler, test_config):
    existing = Instance(
        job_name="native",
        model_name="test_model",
        id=5,
        role=test_config["role"],
        parallel_config=test_config["parallel_config"],
    )
    InstanceManager().add_instance(existing)

    with pytest.raises(AdoptConflict, match="already belongs"):
        instance_assembler.adopt(create_adopt_msg("adopt-conflict", test_config["pod_ip1"], test_config, instance_id=5))


def test_adopt_inactive_reuses_managed_instance(instance_assembler, test_config):
    job_name = "adopt-inactive"
    parallel_config = ParallelConfig(dp_size=2, tp_size=2)
    instance_assembler.adopt(
        create_adopt_msg(job_name, test_config["pod_ip1"], test_config, parallel_config=parallel_config)
    )
    metadata = instance_assembler.instances[job_name]
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
    instance = InstanceManager().get_instance_by_job_name(job_name)
    instance.update_instance_status(InsStatus.INACTIVE)

    again = instance_assembler.adopt(
        create_adopt_msg(job_name, test_config["pod_ip1"], test_config, parallel_config=parallel_config)
    )

    assert again.already_managed is True
    assert again.state == "inactive"
    assert again.instance_id == instance.id
    assert InstanceManager().get_instance_by_job_name(job_name).id == instance.id


def test_adopt_explicit_device_infos_override_keeps_physical_ids(instance_assembler, test_config):
    msg = create_adopt_msg(
        "adopt-device-override",
        test_config["pod_ip1"],
        test_config,
        endpoints=[
            AdoptEndpointSpec(
                ip=test_config["pod_ip1"],
                business_port="8080",
                device_infos=[
                    AdoptDeviceInfo(device_id="4", rank_id="99"),
                    AdoptDeviceInfo(device_id="5", rank_id="99"),
                ],
            )
        ],
    )

    instance_assembler.adopt(msg)

    metadata = instance_assembler.instances["adopt-device-override"]
    endpoints = metadata.instance.get_endpoints(test_config["pod_ip1"])
    assert [device.device_id for device in endpoints[0].device_infos] == ["4", "5"]
    assert [device.rank_id for device in endpoints[0].device_infos] == ["0", "1"]


def test_adopt_rejects_device_num_not_divisible_by_endpoint_count(instance_assembler, test_config):
    msg = create_adopt_msg("adopt-bad-device-num", test_config["pod_ip1"], test_config, device_num=3)

    with pytest.raises(AdoptRejected, match="not divisible"):
        instance_assembler.adopt(msg)


def test_adopt_rejects_native_assembling_instance(instance_assembler, test_config):
    job_name = "adopt-native-conflict"
    instance_assembler.register(create_register_msg(job_name, test_config["pod_ip1"], test_config))

    with pytest.raises(AdoptConflict, match="native registration"):
        instance_assembler.adopt(create_adopt_msg(job_name, test_config["pod_ip2"], test_config))


def test_adopt_requires_explicit_endpoint_ids_for_engine_ft(instance_assembler, test_config):
    with pytest.raises(ValueError, match="endpoints\\[\\].id is required"):
        create_adopt_msg(
            "adopt-ft",
            test_config["pod_ip1"],
            test_config,
            agent_capabilities=["engine_ft"],
            ft_capability={"enabled": True},
        )


def test_adopt_endpoint_ip_override_is_kept(instance_assembler, test_config):
    """An explicit endpoint ip overrides the default pod_ip."""
    msg = create_adopt_msg(
        "adopt-ip-override",
        test_config["pod_ip1"],
        test_config,
        endpoints=[
            AdoptEndpointSpec(ip="127.0.0.9", business_port="8080"),
        ],
    )

    response = instance_assembler.adopt(msg)

    assert response.endpoints[0].ip == "127.0.0.9"
    metadata = instance_assembler.instances["adopt-ip-override"]
    assert metadata.instance.get_endpoints(test_config["pod_ip1"])[0].ip == "127.0.0.9"


def test_register_creates_native_agent_and_adopt_creates_external_agent(instance_assembler, test_config):
    """The adopt route is external-only, so agent_type also identifies its origin."""
    instance_assembler.register(create_register_msg("origin-native", test_config["pod_ip1"], test_config))
    native = instance_assembler.instances["origin-native"].instance
    assert native.has_native_agent() is True
    assert native.has_external_agent() is False

    instance_assembler.adopt(create_adopt_msg("origin-adopted", test_config["pod_ip2"], test_config))
    adopted = instance_assembler.instances["origin-adopted"].instance
    assert adopted.has_external_agent() is True
    assert adopted.has_native_agent() is False


def test_adopt_rejects_native_managed_instance(instance_assembler, test_config):
    """An instance owned by NodeManager must not be taken over by the adopt route."""
    native = Instance(
        job_name="native-managed",
        model_name="test_model",
        id=1,
        role=test_config["role"],
        parallel_config=test_config["parallel_config"],
    )
    native.add_node_mgr(test_config["pod_ip1"], "8088")
    InstanceManager().add_instance(native)

    with pytest.raises(AdoptConflict, match="native registration"):
        instance_assembler.adopt(create_adopt_msg("native-managed", test_config["pod_ip1"], test_config))


def test_native_register_and_reregister_reject_adopted_managed_instance(instance_assembler, test_config):
    """The legacy native routes must not join an externally adopted instance."""
    job_name = "adopted-managed"
    parallel_config = ParallelConfig(dp_size=2, tp_size=2)
    instance_assembler.adopt(
        create_adopt_msg(job_name, test_config["pod_ip1"], test_config, parallel_config=parallel_config)
    )
    metadata = instance_assembler.instances[job_name]
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
    instance = InstanceManager().get_instance_by_job_name(job_name)
    instance.update_instance_status(InsStatus.ACTIVE)
    instance_assembler.enable_dp_scale_up = True

    register = create_register_msg(job_name, test_config["pod_ip1"], test_config, parallel_config=parallel_config)
    assert instance_assembler.register(register) == -1

    reregister = create_reregister_msg(
        job_name,
        test_config["pod_ip1"],
        instance_id=instance.id,
        config=test_config,
        endpoints=[Endpoint(id=0, ip=test_config["pod_ip1"], business_port="8080")],
    )
    reregister.parallel_config = parallel_config
    assert instance_assembler.reregister(reregister) == -1


def test_native_reregister_rejects_adopted_assembling_instance(instance_assembler, test_config):
    """reregister previously accepted any is_reregister assembly; origin must block adopted ones."""
    job_name = "adopted-assembling"
    response = instance_assembler.adopt(create_adopt_msg(job_name, test_config["pod_ip1"], test_config))

    reregister = create_reregister_msg(
        job_name,
        test_config["pod_ip2"],
        instance_id=response.instance_id,
        config=test_config,
        endpoints=[Endpoint(id=2, ip=test_config["pod_ip2"], business_port="8080")],
    )

    assert instance_assembler.reregister(reregister) == -1
    assert not instance_assembler.instances[job_name].instance.has_node_mgr(test_config["pod_ip2"])


def _seed_adopted_two_pod_instance(instance_assembler, test_config):
    job_name = "adopt-replacement"
    first = instance_assembler.adopt(create_adopt_msg(job_name, test_config["pod_ip1"], test_config))
    instance_assembler.adopt(create_adopt_msg(job_name, test_config["pod_ip2"], test_config))
    metadata = instance_assembler.instances[job_name]
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
    instance = InstanceManager().get_instance_by_job_name(job_name)
    instance.update_instance_status(InsStatus.INACTIVE)
    return job_name, first.instance_id, instance


def test_adopt_inactive_replaces_stale_pod_by_endpoint_ids(instance_assembler, test_config):
    """A replacement pod reporting the lost pod's DP ranks removes the stale pod."""
    job_name, instance_id, instance = _seed_adopted_two_pod_instance(instance_assembler, test_config)
    replacement_ip = "127.0.0.3"

    response = instance_assembler.adopt(
        create_adopt_msg(
            job_name,
            replacement_ip,
            test_config,
            instance_id=instance_id,
            endpoints=[
                AdoptEndpointSpec(id=2, business_port="18000"),
                AdoptEndpointSpec(id=3, business_port="18002"),
            ],
        )
    )

    assert response.state == "inactive"
    remaining_pods = {node_mgr.pod_ip for node_mgr in instance.get_node_managers()}
    assert remaining_pods == {test_config["pod_ip1"], replacement_ip}
    assert dict(instance.get_endpoints(test_config["pod_ip2"])) == {}
    assert set(instance.get_endpoints(replacement_ip)) == {2, 3}


def test_adopt_inactive_keeps_other_pods_without_endpoint_overlap(instance_assembler, test_config):
    """Without an endpoint-id overlap the Controller cannot infer a replacement and keeps the roster."""
    job_name = "adopt-keep-roster"
    instance = Instance(
        job_name=job_name,
        model_name="test_model",
        id=7,
        role=test_config["role"],
        status=InsStatus.INACTIVE,
        parallel_config=ParallelConfig(dp_size=4, tp_size=2),
    )
    instance.add_node_mgr(test_config["pod_ip1"], "8088", agent_type="external")
    instance.add_endpoints(
        test_config["pod_ip1"],
        {
            0: Endpoint(id=0, ip=test_config["pod_ip1"], business_port="8080"),
            1: Endpoint(id=1, ip=test_config["pod_ip1"], business_port="8084"),
        },
    )
    InstanceManager().add_instance(instance)
    new_pod = "127.0.0.4"

    instance_assembler.adopt(
        create_adopt_msg(
            job_name,
            new_pod,
            test_config,
            instance_id=instance.id,
            parallel_config=ParallelConfig(dp_size=4, tp_size=2),
            endpoints=[
                AdoptEndpointSpec(id=2, business_port="18000"),
                AdoptEndpointSpec(id=3, business_port="18002"),
            ],
        )
    )

    remaining_pods = {node_mgr.pod_ip for node_mgr in instance.get_node_managers()}
    assert remaining_pods == {test_config["pod_ip1"], new_pod}
    assert set(instance.get_endpoints(new_pod)) == {2, 3}


def _adopt(instance_assembler, job_name, pod_ip, config, **kwargs):
    return instance_assembler.adopt(create_adopt_msg(job_name, pod_ip, config, **kwargs))


def _spec(port, device_ids, **kwargs):
    devices = [AdoptDeviceInfo(device_id=device_id) for device_id in device_ids]
    return AdoptEndpointSpec(business_port=port, device_infos=devices, **kwargs)


def _assemble_managed(instance_assembler, job_name: str):
    metadata = instance_assembler.instances[job_name]
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
    return InstanceManager().get_instance_by_job_name(job_name)


def test_adopt_readopt_inherits_ft_capability_when_omitted(instance_assembler, test_config):
    """A minimal idempotent replay must not turn an FT-enabled adopt into a 409."""
    job, pod = "adopt-ft-inherit", test_config["pod_ip1"]
    parallel_config = ParallelConfig(dp_size=2, tp_size=2)
    ft_capability = FtCapabilitySnapshot(enabled=True, scale_down_supported=True, external_lb=True)
    _adopt(
        instance_assembler,
        job,
        pod,
        test_config,
        parallel_config=parallel_config,
        agent_capabilities=["status", "engine_ft"],
        ft_capability=ft_capability,
        endpoints=[AdoptEndpointSpec(id=0, business_port="8080"), AdoptEndpointSpec(id=1, business_port="8084")],
    )
    instance = _assemble_managed(instance_assembler, job)
    instance.update_instance_status(InsStatus.ACTIVE)

    again = _adopt(instance_assembler, job, pod, test_config, parallel_config=parallel_config)

    assert again.already_managed is True
    assert instance.ft_capability == ft_capability


def test_adopt_active_readopt_preserves_runtime_state(instance_assembler, test_config):
    job, pod = "adopt-active-state", test_config["pod_ip1"]
    cfg = ParallelConfig(dp_size=2, tp_size=2)
    _adopt(
        instance_assembler,
        job,
        pod,
        test_config,
        parallel_config=cfg,
        device_num=4,
        endpoints=[
            _spec("8080", [4, 5], bootstrap_port=9100, kv_events_port=9200),
            _spec("8084", [6, 7], kv_replay_port=9300),
        ],
    )
    instance = _assemble_managed(instance_assembler, job)
    instance.update_instance_status(InsStatus.ACTIVE)
    for ep in instance.get_endpoints(pod).values():
        ep.status, ep.hb_timestamp, ep.workload.active_tokens = EndpointStatus.NORMAL, 123.0, 7

    again = _adopt(instance_assembler, job, pod, test_config, parallel_config=cfg)
    eps = instance.get_endpoints(pod)
    assert again.already_managed
    assert (eps[0].bootstrap_port, eps[0].kv_events_port, eps[1].kv_replay_port) == (9100, 9200, 9300)
    assert [[dev.device_id for dev in ep.device_infos] for ep in eps.values()] == [["4", "5"], ["6", "7"]]
    assert all(
        (ep.status, ep.hb_timestamp, ep.workload.active_tokens) == (EndpointStatus.NORMAL, 123.0, 7)
        for ep in eps.values()
    )
    assert instance.get_node_managers()[0].device_num == 4


def test_adopt_assembling_replacement_reuses_stale_endpoint_ids(instance_assembler, test_config):
    job, pod1, pod2 = "adopt-replacement", test_config["pod_ip1"], test_config["pod_ip2"]
    first = _adopt(instance_assembler, job, pod1, test_config)
    _adopt(instance_assembler, job, pod2, test_config)
    _adopt(
        instance_assembler,
        job,
        "127.0.0.3",
        test_config,
        instance_id=first.instance_id,
        endpoints=[AdoptEndpointSpec(id=2, business_port="18000"), AdoptEndpointSpec(id=3, business_port="18002")],
    )
    instance = instance_assembler.instances[job].instance
    assert {nm.pod_ip for nm in instance.get_node_managers()} == {pod1, "127.0.0.3"}
    assert not instance.get_endpoints(pod2) and set(instance.get_endpoints("127.0.0.3")) == {2, 3}


def test_register_does_not_duplicate_non_active_adopted_instance(instance_assembler, test_config):
    job, pod1, pod2 = "adopt-initial-owner", test_config["pod_ip1"], test_config["pod_ip2"]
    cfg = ParallelConfig(dp_size=2, tp_size=2)
    _adopt(instance_assembler, job, pod1, test_config, parallel_config=cfg)
    managed = _assemble_managed(instance_assembler, job)
    instance_assembler.enable_dp_scale_up = True

    assert instance_assembler.register(create_register_msg(job, pod2, test_config, parallel_config=cfg)) == -1
    assert [i.id for i in InstanceManager().get_instances() if i.job_name == job] == [managed.id]


def test_adopt_active_topology_conflicts(instance_assembler, test_config):
    job, pod1, pod2 = "adopt-topology", test_config["pod_ip1"], test_config["pod_ip2"]
    cfg = ParallelConfig(dp_size=1, tp_size=2)
    first = _adopt(
        instance_assembler, job, pod1, test_config, parallel_config=cfg, nnodes=2, node_rank=0, ports=("8080",)
    )
    _adopt(
        instance_assembler,
        job,
        pod2,
        test_config,
        parallel_config=cfg,
        nnodes=2,
        node_rank=1,
        ports=("8084",),
        instance_id=first.instance_id,
    )
    instance = _assemble_managed(instance_assembler, job)
    instance.update_instance_status(InsStatus.ACTIVE)
    assert instance.get_endpoints(pod2)[1].headless

    with pytest.raises(AdoptConflict, match="endpoints changed"):
        _adopt(instance_assembler, job, pod2, test_config, parallel_config=cfg, nnodes=2, node_rank=0, ports=("8084",))


def test_adopt_all_headless_assembly_is_rejected(instance_assembler, test_config):
    job, pod1, pod2 = "adopt-all-headless", test_config["pod_ip1"], test_config["pod_ip2"]
    cfg = ParallelConfig(dp_size=1, tp_size=2)
    first = _adopt(
        instance_assembler, job, pod1, test_config, parallel_config=cfg, nnodes=2, node_rank=1, ports=("8080",)
    )
    _adopt(
        instance_assembler,
        job,
        pod2,
        test_config,
        parallel_config=cfg,
        nnodes=2,
        node_rank=1,
        ports=("8084",),
        instance_id=first.instance_id,
    )
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(instance_assembler.instances[job])

    assert job not in instance_assembler.instances
    assert InstanceManager().get_instance_by_job_name(job) is None


def test_adopt_assembly_timeout_follows_latest_adoption(instance_assembler, test_config):
    job, pod = "adopt-timeout", test_config["pod_ip1"]
    _adopt(instance_assembler, job, pod, test_config, parallel_config=ParallelConfig(dp_size=4, tp_size=2))
    metadata = instance_assembler.instances[job]
    metadata.register_timestamp, metadata.last_seen_timestamp = time.time() - 10, time.time()
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
    assert job in instance_assembler.instances

    metadata.last_seen_timestamp = time.time() - 10
    with patch.object(instance_assembler, "_filter_abnormal_endpoints"):
        instance_assembler._assemble_instance(metadata)
    assert job not in instance_assembler.instances


@pytest.mark.parametrize("outcomes, expected_count", [([False, True], 1), ([False] * 3, 0)])
def test_restart_window_sender_retry(instance_assembler, mock_config, test_config, outcomes, expected_count):
    assembler = instance_assembler
    # An existing job is deployed before enabling the feature.
    old = create_assembled_instance(assembler, "existing-job", test_config)
    assembler.instances.pop("existing-job")
    mock_config.fault_tolerance_config.instance_circuit_breaker_window = 5
    assembler.update_config(mock_config)
    replacement = old.model_copy(update={"instance": old.instance.model_copy(update={"id": old.instance.id + 1})})
    assembler.instances["existing-job"] = replacement
    with (
        patch.object(assembler, "_send_start_command", side_effect=outcomes) as dispatch,
        patch.object(
            assembler.work_condition,
            "wait",
            side_effect=lambda **kwargs: assembler.stop_event.set() if dispatch.call_count == len(outcomes) else None,
        ),
        patch.object(
            assembler.instance_circuit_breaker,
            "record_instance_start",
            wraps=assembler.instance_circuit_breaker.record_instance_start,
        ) as record,
    ):
        assembler._start_commmand_sender()
    assert dispatch.call_count == len(outcomes)
    assert record.call_count == expected_count
    history = assembler.instance_circuit_breaker.last_restart_instances
    if expected_count:
        assert isinstance(history["existing-job"], float)
    else:
        assert not history


def test_restart_window_enable_during_dispatch(instance_assembler, mock_config, test_config):
    assembler = instance_assembler
    create_assembled_instance(assembler, "in-flight", test_config)

    def enable_window(metadata):
        mock_config.fault_tolerance_config.instance_circuit_breaker_window = 15
        assembler.update_config(mock_config)
        return True

    with (
        patch.object(assembler, "_send_start_command", side_effect=enable_window),
        patch.object(assembler.work_condition, "wait", side_effect=lambda **kwargs: assembler.stop_event.set()),
    ):
        assembler._start_commmand_sender()
    assert isinstance(assembler.instance_circuit_breaker.last_restart_instances["in-flight"], float)


def test_restart_window_registers_baseline_after_reopening(instance_assembler, mock_config, test_config):
    assembler = instance_assembler
    old = create_assembled_instance(assembler, "retry-job", test_config)
    assembler.instances.pop("retry-job")
    mock_config.fault_tolerance_config.instance_circuit_breaker_window = 5
    assembler.update_config(mock_config)
    assembler.instances["retry-job"] = old
    with patch.object(assembler, "_send_start_command", side_effect=[False, True]) as dispatch:

        def after_attempt(**kwargs):
            if dispatch.call_count == 1:
                for window in (0, 5):
                    mock_config.fault_tolerance_config.instance_circuit_breaker_window = window
                    assembler.update_config(mock_config)
            else:
                assembler.stop_event.set()

        with patch.object(assembler.work_condition, "wait", side_effect=after_attempt):
            assembler._start_commmand_sender()

    assert dispatch.call_count == 2
    assert isinstance(assembler.instance_circuit_breaker.last_restart_instances["retry-job"], float)
