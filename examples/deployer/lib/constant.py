# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import os
import re
from pathlib import Path

GREEN = '\033[32m'
RESET = '\033[0m'

E_INSTANCES_NUM = "e_instances_num"
P_INSTANCES_NUM = "p_instances_num"
D_INSTANCES_NUM = "d_instances_num"
HYBRID_INSTANCES_NUM = "hybrid_instances_num"
SINGLE_HYBRID_INSTANCE_POD_NUM = "single_hybrid_instance_pod_num"
HYBRID_POD_NPU_NUM = "hybrid_pod_npu_num"
CONFIG_JOB_ID = "job_id"
SINGER_E_INSTANCES_NUM = "single_e_instance_pod_num"
SINGER_P_INSTANCES_NUM = "single_p_instance_pod_num"
SINGER_D_INSTANCES_NUM = "single_d_instance_pod_num"
E_POD_NPU_NUM = "e_pod_npu_num"
P_POD_NPU_NUM = "p_pod_npu_num"
D_POD_NPU_NUM = "d_pod_npu_num"
ASCEND_910_NPU_NUM = "huawei.com/Ascend910"
ASCEND_950_NPU_NUM = "huawei.com/npu"
RING_CONTROLLER_ATLAS_LABEL = "ring-controller.atlas"
FAULT_SCHEDULING_LABEL = "fault-scheduling"
FAULT_SCHEDULING_EXTERNAL_FORCE_POD_FAILED = "external-force-pod-failed"
POD_RESCHEDULING_LABEL = "pod-rescheduling"
POD_RESCHEDULING_ON = "on"
HUAWEI_SCHEDULE_POLICY_ANNOTATION = "huawei.com/schedule_policy"
A5_SCHEDULE_POLICY = "chip8-node8"
A5_MEMCACHE_PROVIDER_DIR = "/run/mindie-motor/memcache"
# Align with ENTER_DOCKER_RUN_A5 host mounts (engine template already has driver / hccn.conf).
A5_HOST_PATH_VOLUMES = [
    {"name": "hixlep", "path": "/etc/hixlep"},
    {"name": "route-conf", "path": "/lib/route.conf"},
    {"name": "urma-admin", "path": "/usr/bin/urma_admin", "type": "File"},
    {"name": "hccl-rootinfo", "path": "/etc/hccl_rootinfo.json", "type": "File"},
]
# Extra mounts for opt-in A5 host-nic path (UBOE / UBG). RoCE does not opt in.
# Align ENTER_DOCKER_RUN_A5 tooling mounts (dcmi / sbin). npu-smi stays on the
# engine template as volume name npu-smi; a second mount of the same path is rejected.
# Topo comes from ascend-driver/.../topo/950 (or AGRC topo_file_path), not /etc/atlas_topo_*.
A5_HOST_PATH_VOLUMES_HOST_NIC = [
    {"name": "host-sbin", "path": "/usr/local/sbin"},
    {"name": "dcmi", "path": "/usr/local/dcmi"},
    {"name": "ascend-firmware", "path": "/usr/local/Ascend/firmware"},
    # UBOE/UB needs the URMA device directories. On A5 these paths are directories
    # of character devices (/dev/ummu/tid, /dev/uburma/udma*), not single nodes.
    # hostPath type CharDevice makes kubelet reject the mount.
    {"name": "dev-ummu", "path": "/dev/ummu", "type": "Directory"},
    {"name": "dev-uburma", "path": "/dev/uburma", "type": "Directory"},
]
# Opt-in markers under motor_common_env / motor_engine_*_env:
# ASCEND_GLOBAL_RESOURCE_CONFIG.comm_resource_config.protocol_desc selects the path.
#   UBOE  → uboe:device / ub_ctp:device  (privileged + hostPath; stay on CNI, !1050)
#   UBG   → ub_rtp:device               (same overlay, plus K8s hostNetwork)
# roce:device is intentionally absent: host RoCE must not select this overlay.
A5_UBOE_RESOURCE_CONFIG_KEY = "ASCEND_GLOBAL_RESOURCE_CONFIG"
A5_DOCKER_PHYSICAL_IDS_ENV = "MOTOR_A5_DOCKER_PHYSICAL_IDS"
A5_UBG_PROTOCOL_TOKEN = "ub_rtp:device"  # nosec B105 -- protocol label, not a credential
A5_HOST_NIC_PROTOCOL_TOKENS = (
    "uboe:device",
    "ub_ctp:device",
    A5_UBG_PROTOCOL_TOKEN,
)
A5_HOST_NIC_ENV_SECTIONS = (
    "motor_common_env",
    "motor_engine_prefill_env",
    "motor_engine_decode_env",
    "motor_engine_encode_env",
    "motor_engine_union_env",
)
HOST_NETWORK = "hostNetwork"
DNS_POLICY = "dnsPolicy"
DNS_POLICY_CLUSTER_FIRST_WITH_HOST_NET = "ClusterFirstWithHostNet"
DNS_CONFIG = "dnsConfig"
DNS_OPTIONS = "options"
A5_DNS_NDOTS_OPTION = "ndots"
A5_DNS_NDOTS_VALUE = "2"
METADATA = "metadata"
CONTROLLER = "controller"
COORDINATOR = "coordinator"
NAMESPACE = "namespace"
NAME = "name"
ENV = "env"
SPEC = "spec"
TEMPLATE = "template"
REPLICAS = "replicas"
LABELS = "labels"
KIND = "kind"
APP = "app"
VALUE = "value"
NODE_SELECTOR = "nodeSelector"
RESOURCES = "resources"
SUBJECTS = "subjects"
DEPLOYMENT = "deployment"
DEPLOYMENT_KIND = "Deployment"
SERVICE_ACCOUNT = "ServiceAccount"
SERVICE = "Service"
CLUSTER_ROLE_BINDING = "ClusterRoleBinding"
HARDWARE_TYPE = 'hardware_type'
ANNOTATIONS = "annotations"
SP_BLOCK = "sp-block"
DATA = "data"
STARTUP_ROOT_PATH = "./startup"
PATCH_ROOT_PATH = "./patch"
BOOT_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "boot.sh")
COMMON_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "common.sh")
CONTROLLER_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "roles/controller.sh")
COORDINATOR_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "roles/coordinator.sh")
ENGINE_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "roles/engine.sh")
KV_CACHE_STORE_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "roles/kv_cache_store.sh")
MF_STORE_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "roles/mf_store.sh")
SINGLE_CONTAINER_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "roles/all_combine_in_single_container.sh")
CCAE_REPORTER_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "roles/ccae_reporter.sh")
MOTOR_COMMON_ENV = "motor_common_env"
WEIGHT_MOUNT = "weight-mount"
KV_CACHE_STORE_CONFIG = "kv_cache_store_config"
TARGET_JOB_ID = "target_job_id"
# Explicit mooncake master address. Accepts "host:port", "etcd://h1:2379;h2:2379" (HA) or
# "redis://host:6379" (HA). When set, both mooncake clients use it verbatim and the deployer
# does not create a local kv-store pod.
MASTER_SERVER_ADDRESS = "master_server_address"
KV_STORE_BACKEND = "backend"
KV_CACHE_STORE_PORT = "port"
KV_STORE_EVICTION_HIGH_WATERMARK_RATIO = "eviction_high_watermark_ratio"
KV_STORE_EVICTION_RATIO = "eviction_ratio"
DEFAULT_KV_LEASE_TTL = "default_kv_lease_ttl"
DEFAULT_KV_CACHE_STORE_PORT = 50088
DEFAULT_KV_STORE_BACKEND = "memcache"
MMC_STORE_BACKEND = "memcache"
YUANRONG_STORE_BACKEND = "yuanrong"
# Yuanrong config key and generated environment
YUANRONG_ETCD_ADDRESS_KEY = "etcd_address"
ENV_ETCD_ADDRESS = "ETCD_ADDRESS"
# memcache MetaService defaults
MMC_CONFIG_STORE_PORT_KEY = "config_store_port"
MMC_METRICS_PORT_KEY = "metrics_port"
MMC_DRAIN_API_URL_KEY = "drain_api_url"
MMC_ENABLE_KV_DRAIN_ON_SCALE_IN = "enable_kv_drain_on_scale_in"
DEFAULT_MMC_CONFIG_STORE_PORT = 50089
DEFAULT_MMC_METRICS_PORT = 50090
KV_CONDUCTOR_CONFIG = "kv_conductor_config"
KV_CONDUCTOR_PORT = "http_server_port"
KV_CONDUCTOR_SHELL_PATH = os.path.join(STARTUP_ROOT_PATH, "roles/kv_conductor.sh")
MF_STORE_CONFIG = "mf_store_config"
DEFAULT_MF_STORE_PORT = 50089
ENABLE_DUAL_ACTIVE = "enable_dual_active"
DUAL_ACTIVE_CONFIG = "dual_active_config"
COORDINATOR_PEER_PORT_KEY = "peer_port"
DEFAULT_COORDINATOR_PEER_PORT = 1030
COORDINATOR_MGMT_SERVICE_TEMPLATE_NAME = "mindie-motor-coordinator-mgmt"
COORDINATOR_PEER_SERVICE_TEMPLATE_NAME = "mindie-motor-coordinator-peer"
STANDBY_CONFIG = "standby_config"
MOTOR_CONTROLLER_CONFIG = "motor_controller_config"
MOTOR_COORDINATOR_CONFIG = "motor_coordinator_config"
RENDER_CONFIG = "render_config"
MOTOR_NODEMANAGER_CONFIG = "motor_nodemanger_config"
MOTOR_CONTAINER_SNAPSHOT_CONFIG = "motor_container_snapshot_config"
ENABLE_SNAPSHOT = "enable_snapshot"
SNAPSHOT_METADATA_PATH = "snapshot_metadata_path"
HOST_SNAPSHOT_IMAGE_PATH = "host_snapshot_image_path"
SNAPSHOT_MNT_PATH = "mnt_mount_path"
DEVICE_SNAPSHOT_WEIGHT_PATH = "device_snapshot_weight_path"
ENABLE_MASTER_STANDBY = "enable_master_standby"
INSTANCE_NUM_ZERO = 0
INSTANCE_NUM_MAX = 16
MOTOR_CONFIG_CONFIGMAP_NAME = "motor-config"
# Assigned identity of one Motor service inside its namespace: service1, service2, ...
# The deployer chooses the next number. There is no user_config field for it.
# Ownership labels. "app" keeps meaning the component role; these express which service owns
# the object, because a name prefix alone cannot prove ownership ("a" also matches "ab").
LABEL_MOTOR_SERVICE = "motor.mindie.io/service"
LABEL_MOTOR_NAMESPACE = "motor.mindie.io/namespace"
LABEL_DEPLOY_NAME = "deploy-name"
RESERVED_DEPLOYER_LABELS = frozenset({APP, LABEL_MOTOR_SERVICE, LABEL_MOTOR_NAMESPACE})
# The longest derived name is the CRD-expanded Service "{svc}-{set}-{index}-{role}", which
# must stay inside the 63-char DNS-1123 label limit. Final names are checked explicitly too.
SERVICE_NAME_MAX_LEN = 16
DNS_LABEL_MAX_LEN = 63
# Default Kubernetes service-node-port-range.
NODEPORT_RANGE_MIN = 30000
NODEPORT_RANGE_MAX = 32767
ENGINE_TYPE_VLLM = "vllm"
ENGINE_TYPE_MINDIE_LLM = "mindie-llm"
ENGINE_TYPE_MINDIE_SERVER = "mindie-server"
ENGINE_TYPE_SGLANG = "sglang"
SERVER_BASE_NAME_MAP = {
    ENGINE_TYPE_VLLM: ENGINE_TYPE_VLLM,
    ENGINE_TYPE_MINDIE_LLM: ENGINE_TYPE_MINDIE_SERVER,
    ENGINE_TYPE_SGLANG: ENGINE_TYPE_SGLANG,
}
LOG_PATH = "plog-path"
CACHE_PATH = "cache-path"
DEFAULT_CACHE_MOUNT_PATH = "/root/.cache"
DEPLOY_YAML_ROOT_PATH = "./yaml_template"
OUTPUT_ROOT_PATH = "./output_yamls"
SELECTOR = "selector"
DEPLOY_MODE_INFER_SERVICE_SET = "infer_service_set"
DEPLOY_MODE_RBG = "rbg"
DEPLOY_MODE_MULTI_DEPLOYMENT_YAML = "multi_deployment"
DEPLOY_MODE_SINGLE_CONTAINER = "single_container"
DEPLOY_MODE_CONFIG_KEY = "deploy_mode"
CONFIG_ENABLE_MULTI_SERVICE = "enable_multi_service"
VALID_DEPLOY_MODES = (
    DEPLOY_MODE_RBG,
    DEPLOY_MODE_INFER_SERVICE_SET,
    DEPLOY_MODE_MULTI_DEPLOYMENT_YAML,
    DEPLOY_MODE_SINGLE_CONTAINER,
)
MATCHLABELS = "matchLabels"
LOGGING_CONFIG = "logging_config"
HOST_PATH = "hostPath"
ENGINE_TYPE = "engine_type"
SECURITY_CONTEXT = "securityContext"
PRIVILEGED = "privileged"

HARDWARE_TYPE_800I_A2 = "800I_A2"
HARDWARE_TYPE_800T_A2 = "800T_A2"
HARDWARE_TYPE_800I_A3 = "800I_A3"
HARDWARE_TYPE_800T_A3 = "800T_A3"
# Group by chip generation — both 800I and 800T variants share the same accelerator labels
HARDWARE_TYPE_A2 = {HARDWARE_TYPE_800I_A2, HARDWARE_TYPE_800T_A2}
HARDWARE_TYPE_A3 = {HARDWARE_TYPE_800I_A3, HARDWARE_TYPE_800T_A3}
HARDWARE_TYPE_ASCEND950 = "Ascend950"
# Same-host / bare-metal pod: mount all 16 NPUs (ub_rtp), compute still via VISIBLE.
HARDWARE_TYPE_ASCEND950_POD16 = "Ascend950-Pod16"
HARDWARE_TYPE_A5 = {HARDWARE_TYPE_ASCEND950, HARDWARE_TYPE_ASCEND950_POD16}
HARDWARE_TYPE_A5_POD16 = {HARDWARE_TYPE_ASCEND950_POD16}
ACCELERATOR_A5 = "huawei-npu"
ACCELERATOR_910 = "huawei-Ascend910"
ACCELERATOR_TYPE = "accelerator-type"
ACCELERATOR = "accelerator"
ACCELERATOR_TYPE_910B = "module-910b-8"
ACCELERATOR_TYPE_A3 = "module-a3-16"
NPU_CHIP_NAME_LABEL = "huawei.com/npu.chip.name"
# User config field (one per engine section) that selects the chip name for PD heterogeneous scheduling.
NPU_CHIP_NAME_KEY = "npu_chip_name"

CONTAINERS = "containers"
IMAGE = "image"
IMAGE_NAME = "image_name"
ROLE_ENCODE = "encode"
ROLE_PREFILL = "prefill"
ROLE_DECODE = "decode"
ROLE_UNION = "union"
ROLE_KV_STORE = "kv-store"
KV_STORE_APP_LABEL = "mindie-motor-kv-store"
ROLE_KV_CONDUCTOR = "kv-conductor"
ROLE_CCAE_REPORTER = "ccae_reporter"
CCAE_REPORTER_APP_LABEL = "mindie-motor-ccae-reporter"
CCAE_REPORTER_DEPLOYMENT_NAME = "mindie-motor-ccae-reporter"
# Reporter-owned ClusterIP Services aggregate the control-plane ports behind one
# DNS name per component (the stock Service objects expose only one port each).
CCAE_REPORTER_CONTROLLER_SERVICE = "mindie-motor-ccae-reporter-controller"
CCAE_REPORTER_COORDINATOR_SERVICE = "mindie-motor-ccae-reporter-coordinator"
# CCAE Reporter connects to Controller / Coordinator APIs through these ports.
DEFAULT_CONTROLLER_API_PORT = 1026
DEFAULT_CONTROLLER_OBS_PORT = 1027
DEFAULT_COORDINATOR_OBS_PORT = 1027
NODE_TYPE_E = "e"
NODE_TYPE_P = "p"
NODE_TYPE_D = "d"
NODE_TYPE_U = "u"
ROLE_SINGLE_CONTAINER = "SINGLE_CONTAINER"
REQUESTS = "requests"
LIMITS = "limits"
SCALING_POLICY = 'scaling_policy'
SCALING_POLICY_FIELD = 'scalingPolicy'
SCALING_MIN_REPLICAS = 'min_replicas'
SCALING_MAX_REPLICAS = 'max_replicas'
SCALING_METRIC = 'metric'
SCALING_TARGET = 'target'
SCALING_TARGET_TYPE = 'target_type'
DEFAULT_SCALING_MIN_REPLICAS = 1
DEFAULT_SCALING_TARGET = 0.8
# The capacity-planning utilization metrics are already normalized by the
# current replica count, so HPA must compare them with type "Value" —
# "AverageValue" would divide by the pod count a second time.
DEFAULT_SCALING_TARGET_TYPE = 'Value'
SCALING_TARGET_TYPES = ('Value', 'AverageValue')
DEFAULT_PREFILL_SCALING_METRIC = 'motor_prefill_utilization'
DEFAULT_DECODE_SCALING_METRIC = 'motor_decode_utilization'
ENCODE_NODE_SELECTOR = "encode_node_selector"
PREFILL_NODE_SELECTOR = "prefill_node_selector"
DECODE_NODE_SELECTOR = "decode_node_selector"
# PD hybrid instances are deployed as the "union" role, but every related deploy-config
# field uses the "hybrid" prefix (hybrid_instances_num, hybrid_pod_npu_num, ...), so the
# node selector key follows the same convention.
HYBRID_NODE_SELECTOR = "hybrid_node_selector"
CONTROLLER_NODE_SELECTOR = "controller_node_selector"
COORDINATOR_NODE_SELECTOR = "coordinator_node_selector"
KV_POOL_NODE_SELECTOR = "kv_pool_node_selector"
KV_CONDUCTOR_NODE_SELECTOR = "kv_conductor_node_selector"
MF_STORE_NODE_SELECTOR = "mf_store_node_selector"

ENV_ROLE = "ROLE"
ENV_JOB_NAME = "JOB_NAME"
ENV_CONTROLLER_SERVICE = "CONTROLLER_SERVICE"
ENV_POD_UID = "POD_UID"
ENV_INFER_SERVICE_NAME = "INFER_SERVICE_NAME"
ENV_COORDINATOR_PEER_SERVICE = "COORDINATOR_PEER_SERVICE"
ENV_COORDINATOR_SERVICE = "COORDINATOR_SERVICE"
ENV_COORDINATOR_INFER_SERVICE = "COORDINATOR_INFER_SERVICE"
ENV_COORDINATOR_OBS_SERVICE = "COORDINATOR_OBS_SERVICE"
# Label selector Controller uses to find Coordinator pods, scoped to one service.
ENV_COORDINATOR_POD_LABEL = "COORDINATOR_POD_LABEL"
ENV_KVS_MASTER_SERVICE = "KVS_MASTER_SERVICE"
ENV_KV_STORE_EXTERNAL = "KV_STORE_EXTERNAL"
ENV_KV_CONDUCTOR_SERVICE = "KV_CONDUCTOR_SERVICE"
ENV_KV_CACHE_STORE_PORT = "KV_CACHE_STORE_PORT"
ENV_KV_STORE_EVICTION_HIGH_WATERMARK_RATIO = "KV_STORE_EVICTION_HIGH_WATERMARK_RATIO"
ENV_KV_STORE_EVICTION_RATIO = "KV_STORE_EVICTION_RATIO"
ENV_DEFAULT_KV_LEASE_TTL = "DEFAULT_KV_LEASE_TTL"
ENV_KV_STORE_BACKEND = "KV_STORE_BACKEND"
# memcache MetaService env vars
ENV_MMC_CONFIG_STORE_URL = "MMC_CONFIG_STORE_URL"
ENV_MMC_METRICS_URL = "MMC_METRICS_URL"
ENV_MMC_DRAIN_API_URL = "MMC_DRAIN_API_URL"
ENV_MMC_ENABLE_KV_DRAIN_ON_SCALE_IN = "MMC_ENABLE_KV_DRAIN_ON_SCALE_IN"
ENV_MMC_LOCAL_CONFIG_PATH = "MMC_LOCAL_CONFIG_PATH"
DEFAULT_MMC_LOCAL_CONFIG_PATH = "/usr/local/Ascend/Motor/conf/mmc-local-inprocess.conf"
ENV_MMC_LOCAL_SERVICE_MODE = "MMC_LOCAL_SERVICE_MODE"
MMC_LOCAL_SERVICE_CONFIG_KEY = "local_service_mode"

ENV_ASCEND_MF_STORE_URL = "ASCEND_MF_STORE_URL"
ENV_ASCEND_MF_STORE_PORT = "ASCEND_MF_STORE_PORT"
ENV_ASCEND_MF_TRANSFER_PROTOCOL = "ASCEND_MF_TRANSFER_PROTOCOL"
ENV_SGLANG_HOST_IP = "SGLANG_HOST_IP"

ENV_ENGINE_TYPE = "ENGINE_TYPE"
ENV_SERVICE_ID = "SERVICE_ID"
ENV_NORTH_PLATFORM = "NORTH_PLATFORM"
ENV_MODEL_NAME = "MODEL_NAME"

# CCAE Reporter runtime contract: the deployer injects the Controller /
# Coordinator endpoints, the reporter role script fixes identity and log upload.
ENV_CONTROLLER_SERVICE_HOST = "CONTROLLER_SERVICE_HOST"
ENV_CONTROLLER_API_PORT = "CONTROLLER_API_PORT"
ENV_CONTROLLER_OBS_PORT = "CONTROLLER_OBS_PORT"
ENV_COORDINATOR_SERVICE_HOST = "COORDINATOR_SERVICE_HOST"
ENV_COORDINATOR_OBS_PORT = "COORDINATOR_OBS_PORT"
ENV_CCAE_REPORTER_IDENTITY = "CCAE_REPORTER_IDENTITY"
ENV_CCAE_REPORTER_LOG_UPLOAD = "CCAE_REPORTER_LOG_UPLOAD"
CCAE_REPORTER_IDENTITY_BOTH = "Both"
CCAE_REPORTER_LOG_UPLOAD_DISABLED = "0"
NORTH_CONFIG = "north_config"
CCAE_REPORTER_NORTH_NAME = ROLE_CCAE_REPORTER

VOLUMES = "volumes"
VOLUME_MOUNTS = "volumeMounts"
PATH = "path"
WEIGHT_MOUNT_PATH = "weight_mount_path"

MOTOR_DEPLOY_CONFIG = "motor_deploy_config"
MOTOR_ENGINE_PREFILL_CONFIG = "motor_engine_prefill_config"
MOTOR_ENGINE_DECODE_CONFIG = "motor_engine_decode_config"
MOTOR_ENGINE_ENCODE_CONFIG = "motor_engine_encode_config"
MOTOR_ENGINE_UNION_CONFIG = "motor_engine_union_config"
FAULT_TOLERANCE_CONFIG = "fault_tolerance_config"
ENABLE_FAULT_TOLERANCE = "enable_fault_tolerance"
ENABLE_FAULT_TOLERANCE_KEBAB = "enable-fault-tolerance"
ENABLE_DP_SCALE_DOWN = "enable_dp_scale_down"
ENGINE_CONFIG = "engine_config"
KV_TRANSFER_CONFIG = "kv_transfer_config"
KV_CONNECTOR = "kv_connector"
MULTI_CONNECTOR = "MultiConnector"

PORTS = "ports"
PORT = "port"
TARGET_PORT = "targetPort"
NODE_PORT = "nodePort"
MOUNT_PATH = "mountPath"
DEFAULT_WEIGHT_MOUNT_PATH = "/mnt/weight"
SNAPSHOT_WEIGHT = "snapshot-weight"
SNAPSHOT_MNT = "mnt"
SNAPSHOT_HOST_DIR_ENV = "host_snapshot_dir_path"
LQDCMI_PCIDEV = "lqdcmi-pcidev"
LQDCMI_PCIDEV_PATH = "/dev/lqdcmi_pcidev"
JOB_NAME = "job-name"

# Engine pod storage: a dynamically-provisioned PVC (motor_deploy_config.storage) mounted into
# engine pods, plus an independent /dev/shm sizing knob (motor_deploy_config.dshm_size).
# Used by UCM storage_backends but not UCM-specific.
# k8s volume primitives
PERSISTENT_VOLUME_CLAIM = "persistentVolumeClaim"
CLAIM_NAME = "claimName"
EMPTY_DIR = "emptyDir"
SIZE_LIMIT = "sizeLimit"
STORAGE_CLASS_NAME = "storageClassName"  # k8s PVC field
ACCESS_MODES = "accessModes"  # k8s PVC field
DSHM_VOLUME = "dshm"
# motor_deploy_config.storage sub-keys. Each entry MUST declare a type:
#   "pvc"      — a PVC: dynamically provisioned via storage_class_name, or an existing claim
#                referenced by claim_name (mounted as-is; no PVC object is generated)
#   "nfs"      — k8s-native NFS volume (server+path; no PVC / StorageClass required)
#   "hostpath" — node-local hostPath (path; cross-node sharing only if that path is itself a
#                shared mount, e.g. an identically-mounted NFS export, on every node)
# Volume names (and generated-PVC names) are always auto-derived (mindie-motor-store-<i>) —
# not user-configurable; claim_name entries mount the named existing claim instead.
STORAGE = "storage"
STORAGE_ENABLE = "enable"
STORAGE_TYPE = "type"
STORAGE_TYPE_PVC = "pvc"
STORAGE_TYPE_NFS = "nfs"
STORAGE_TYPE_HOSTPATH = "hostpath"
STORAGE_CLASS = "storage_class_name"
STORAGE_CLAIM_NAME = "claim_name"
STORAGE_SIZE = "size"
STORAGE_MOUNT_PATH = "mount_path"
STORAGE_ACCESS_MODE = "access_mode"
NFS_SERVER = "server"
STORAGE_HOST_PATH_TYPE = "host_path_type"
STORAGE_READ_ONLY = "read_only"
K8S_READ_ONLY = "readOnly"
# motor_deploy_config.dshm_size — independent /dev/shm emptyDir sizeLimit knob
DSHM_SIZE = "dshm_size"
# defaults (volume name == PVC name, auto-derived per entry index)
DEFAULT_STORAGE_NAME = "mindie-motor-store"
DEFAULT_STORAGE_MOUNT_PATH = "/mnt/store"
DEFAULT_STORAGE_SIZE = "200Gi"
DEFAULT_STORAGE_ACCESS_MODE = "ReadWriteMany"
ROLES = "roles"
SERVICES = "services"
KIND_KEY = "kind"
ADDITIONAL_ANNOTATIONS = "additional_annotations"
ADDITIONAL_LABELS = "additional_labels"
TEMPLATE_SPEC = "templateSpec"
TEMPLATE_SPEC_SNAKE = "template_spec"

# ---------------------------------------------------------------------------
# TUI ANSI style constants
# ---------------------------------------------------------------------------


class Style:
    """ANSI escape sequences for TUI colors, formatting, and box-drawing."""

    RESET = '\033[0m'
    BOLD = '\033[1m'
    DIM = '\033[2m'
    BLINK = '\033[5m'
    REVERSE = '\033[7m'

    # 8-bit foreground colours
    CYAN = '\033[38;5;51m'
    GREEN = '\033[38;5;82m'
    YELLOW = '\033[38;5;226m'
    RED = '\033[38;5;196m'
    WHITE = '\033[38;5;15m'
    GRAY = '\033[38;5;245m'
    BLUE = '\033[38;5;39m'
    ORANGE = '\033[38;5;214m'
    MAGENTA = '\033[38;5;201m'
    BLACK = '\033[38;5;16m'

    # 8-bit background colours
    BG_GREEN = '\033[48;5;22m'
    BG_YELLOW = '\033[48;5;58m'
    BG_RED = '\033[48;5;52m'
    BG_BLUE = '\033[48;5;24m'
    BG_SELECTED = '\033[48;5;236m'

    # Box-drawing glyphs (single)
    H = '─'
    V = '│'
    TL = '┌'
    TR = '┐'
    BL = '└'
    BR = '┘'
    LT = '├'
    RT = '┤'

    # Box-drawing glyphs (double)
    DH = '═'
    DV = '║'
    DTL = '╔'
    DTR = '╗'
    DBL = '╚'
    DBR = '╝'
    DLT = '╠'
    DRT = '╣'


# ---------------------------------------------------------------------------
# TUI timing & sizing constants
# ---------------------------------------------------------------------------

# Poll interval for key input (seconds)
KEY_POLL_INTERVAL = 0.1
# How often to check for pods during waiting phase (seconds)
POD_WAIT_INTERVAL = 2
# How long status messages stay visible (seconds)
STATUS_DURATION = 1.5
# How long confirmation prompts stay active (seconds)
CONFIRM_DURATION = 3.0
# How long the menu-item flash lasts after activation (seconds)
FLASH_DURATION = 1.2
# Minimum box width
MIN_BOX_WIDTH = 88
# Maximum box width
MAX_BOX_WIDTH = 140
SCHEDULING_QUEUE = "scheduling_queue"
COORDINATOR_SERVICE_NAME = "coordinator_service_name"
COORDINATOR_INFER_SERVICE_PORT = 1025
COORDINATOR_MANAGEMENT_SERVICE_PORT = 1026
COORDINATOR_OBSERVABILITY_SERVICE_PORT = 1027
COORDINATOR_INFER_NODE_PORT = "coordinator_infer_node_port"
COORDINATOR_OBS_NODE_PORT = "coordinator_obs_node_port"
CONTROLLER_OBSERVABILITY_NODE_PORT = "controller_observability_node_port"
NODEPORT_CONFLICT_COORDINATOR_FILE = "nodeport_conflict_coordinator.txt"
NODEPORT_CONFLICT_CONTROLLER_FILE = "nodeport_conflict_controller.txt"
VOLCANO_QUEUE_ANNOTATION = "scheduling.volcano.sh/queue-name"

# Docker-only create templates (examples/deployer/docker_deploy.py --create / one-click).
# Edit these literals to change host devices and binds. Do not add --rm.
# Host binds /root/ascend/log, /root/.cache, /var/coredump, /data match K8s hostPath
# (plog-path / cache-path / coredump / data). docker_deploy.py creates the log/cache/coredump
# output directories before create; /data is an input host path and remains required.
# Engine / single-container templates use --shm-size=256g to match K8s dshm emptyDir sizeLimit 256Gi.
# CTRL / KVS YAML has no dshm volume, so those templates omit --shm-size.
# motor_deploy_config.dshm_size overrides an existing --shm-size line only (does not insert one).
# --security-opt seccomp=unconfined matches K8s yaml_template seccompProfile.type: Unconfined
# (avoids RuntimeError: can't start new thread when default seccomp blocks clone3).
ENTER_DOCKER_RUN_A2 = """docker run -it --name "$NAME" -u root \\
  --security-opt seccomp=unconfined \\
  --net=host \\
  --shm-size=256g \\
  -e ASCEND_RUNTIME_OPTIONS=NODRV \\
  -e LD_LIBRARY_PATH=/usr/local/Ascend/driver/lib64/common:/usr/local/Ascend/driver/lib64/driver \\
  -e NAME="$NAME" \\
  -e WEIGHT="$WEIGHT" \\
  --device /dev/davinci0 \\
  --device /dev/davinci1 \\
  --device /dev/davinci2 \\
  --device /dev/davinci3 \\
  --device /dev/davinci4 \\
  --device /dev/davinci5 \\
  --device /dev/davinci6 \\
  --device /dev/davinci7 \\
  --device /dev/davinci_manager \\
  --device /dev/devmm_svm \\
  --device /dev/hisi_hdc \\
  -v /usr/local/dcmi:/usr/local/dcmi \\
  -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi \\
  -v /usr/local/sbin:/usr/local/sbin \\
  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver \\
  -v /usr/bin/hccn_tool:/usr/bin/hccn_tool \\
  -v /etc/ascend_install.info:/etc/ascend_install.info \\
  -v /etc/hccn.conf:/etc/hccn.conf \\
  -v /root/ascend/log:/root/ascend/log \\
  -v /root/.cache:/root/.cache \\
  -v /var/coredump:/var/coredump \\
  -v /data:/data \\
  -v "$EXAMPLES:$EXAMPLES" \\
  -v "$WEIGHT:$WEIGHT:ro" \\
  "$IMAGE" bash
"""

ENTER_DOCKER_RUN_A3 = """docker run -it --name "$NAME" -u root \\
  --security-opt seccomp=unconfined \\
  --net=host \\
  --shm-size=256g \\
  -e ASCEND_RUNTIME_OPTIONS=NODRV \\
  -e LD_LIBRARY_PATH=/usr/local/Ascend/driver/lib64/common:/usr/local/Ascend/driver/lib64/driver \\
  -e NAME="$NAME" \\
  -e WEIGHT="$WEIGHT" \\
  --device /dev/davinci0 \\
  --device /dev/davinci1 \\
  --device /dev/davinci2 \\
  --device /dev/davinci3 \\
  --device /dev/davinci4 \\
  --device /dev/davinci5 \\
  --device /dev/davinci6 \\
  --device /dev/davinci7 \\
  --device /dev/davinci8 \\
  --device /dev/davinci9 \\
  --device /dev/davinci10 \\
  --device /dev/davinci11 \\
  --device /dev/davinci12 \\
  --device /dev/davinci13 \\
  --device /dev/davinci14 \\
  --device /dev/davinci15 \\
  --device /dev/davinci_manager \\
  --device /dev/devmm_svm \\
  --device /dev/hisi_hdc \\
  -v /usr/local/dcmi:/usr/local/dcmi \\
  -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi \\
  -v /usr/local/sbin:/usr/local/sbin \\
  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver \\
  -v /usr/bin/hccn_tool:/usr/bin/hccn_tool \\
  -v /etc/ascend_install.info:/etc/ascend_install.info \\
  -v /etc/hccn.conf:/etc/hccn.conf \\
  -v /root/ascend/log:/root/ascend/log \\
  -v /root/.cache:/root/.cache \\
  -v /var/coredump:/var/coredump \\
  -v /data:/data \\
  -v "$EXAMPLES:$EXAMPLES" \\
  -v "$WEIGHT:$WEIGHT:ro" \\
  "$IMAGE" bash
"""

ENTER_DOCKER_RUN_A5 = """docker run -it --name "$NAME" -u root \\
  --security-opt seccomp=unconfined \\
  --net=host \\
  --shm-size=256g \\
  -e ASCEND_RUNTIME_OPTIONS=NODRV \\
  -e LD_LIBRARY_PATH=/usr/local/Ascend/driver/lib64/common:/usr/local/Ascend/driver/lib64/driver \\
  -e NAME="$NAME" \\
  -e WEIGHT="$WEIGHT" \\
  --device /dev/davinci0 \\
  --device /dev/davinci1 \\
  --device /dev/davinci2 \\
  --device /dev/davinci3 \\
  --device /dev/davinci4 \\
  --device /dev/davinci5 \\
  --device /dev/davinci6 \\
  --device /dev/davinci7 \\
  --device /dev/davinci_manager \\
  --device /dev/hisi_hdc \\
  --device /dev/ummu \\
  --device /dev/uburma \\
  -v /usr/local/dcmi:/usr/local/dcmi \\
  -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi \\
  -v /usr/local/sbin:/usr/local/sbin \\
  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver \\
  -v /usr/local/Ascend/driver/tools/hccn_tool:/usr/local/Ascend/driver/tools/hccn_tool \\
  -v /usr/local/Ascend/driver/version.info:/usr/local/Ascend/driver/version.info \\
  -v /etc/hccn.conf:/etc/hccn.conf \\
  -v /etc/hccl_rootinfo.json:/etc/hccl_rootinfo.json \\
  -v /etc/hixlep:/etc/hixlep \\
  -v /lib/route.conf:/lib/route.conf \\
  -v /usr/bin/urma_admin:/usr/bin/urma_admin \\
  -v /root/ascend/log:/root/ascend/log \\
  -v /root/.cache:/root/.cache \\
  -v /var/coredump:/var/coredump \\
  -v /data:/data \\
  -v "$EXAMPLES:$EXAMPLES" \\
  -v "$WEIGHT:$WEIGHT:ro" \\
  "$IMAGE" bash
"""

ENTER_DOCKER_RUN_A5_POD16 = """docker run -it --name "$NAME" -u root \\
  --security-opt seccomp=unconfined \\
  --net=host \\
  --shm-size=256g \\
  -e ASCEND_RUNTIME_OPTIONS=NODRV \\
  -e LD_LIBRARY_PATH=/usr/local/Ascend/driver/lib64/common:/usr/local/Ascend/driver/lib64/driver \\
  -e NAME="$NAME" \\
  -e WEIGHT="$WEIGHT" \\
  --device /dev/davinci0 \\
  --device /dev/davinci1 \\
  --device /dev/davinci2 \\
  --device /dev/davinci3 \\
  --device /dev/davinci4 \\
  --device /dev/davinci5 \\
  --device /dev/davinci6 \\
  --device /dev/davinci7 \\
  --device /dev/davinci8 \\
  --device /dev/davinci9 \\
  --device /dev/davinci10 \\
  --device /dev/davinci11 \\
  --device /dev/davinci12 \\
  --device /dev/davinci13 \\
  --device /dev/davinci14 \\
  --device /dev/davinci15 \\
  --device /dev/davinci_manager \\
  --device /dev/hisi_hdc \\
  --device /dev/ummu \\
  --device /dev/uburma \\
  -v /usr/local/dcmi:/usr/local/dcmi \\
  -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi \\
  -v /usr/local/sbin:/usr/local/sbin \\
  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver \\
  -v /usr/local/Ascend/driver/tools/hccn_tool:/usr/local/Ascend/driver/tools/hccn_tool \\
  -v /usr/local/Ascend/driver/version.info:/usr/local/Ascend/driver/version.info \\
  -v /etc/hccn.conf:/etc/hccn.conf \\
  -v /etc/hccl_rootinfo.json:/etc/hccl_rootinfo.json \\
  -v /etc/hixlep:/etc/hixlep \\
  -v /lib/route.conf:/lib/route.conf \\
  -v /usr/bin/urma_admin:/usr/bin/urma_admin \\
  -v /root/ascend/log:/root/ascend/log \\
  -v /root/.cache:/root/.cache \\
  -v /var/coredump:/var/coredump \\
  -v /data:/data \\
  -v /home:/home \\
  -v "$EXAMPLES:$EXAMPLES" \\
  -v "$WEIGHT:$WEIGHT:ro" \\
  "$IMAGE" bash
"""

ENTER_DOCKER_RUN_CTRL = """docker run -it --name "$NAME" -u root \\
  --security-opt seccomp=unconfined \\
  --net=host \\
  -e NAME="$NAME" \\
  -e WEIGHT="$WEIGHT" \\
  -v /root/ascend/log:/root/ascend/log \\
  -v /root/.cache:/root/.cache \\
  -v /var/coredump:/var/coredump \\
  -v /data:/data \\
  -v "$EXAMPLES:$EXAMPLES" \\
  -v "$WEIGHT:$WEIGHT:ro" \\
  "$IMAGE" bash
"""

ENTER_DOCKER_RUN_KVS = """docker run -it --name "$NAME" -u root \\
  --security-opt seccomp=unconfined \\
  --net=host \\
  -e NAME="$NAME" \\
  -e WEIGHT="$WEIGHT" \\
  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver \\
  -v /driver:/driver \\
  -v /var/log:/var/log \\
  -v /root/ascend/log:/root/ascend/log \\
  -v /root/.cache:/root/.cache \\
  -v /var/coredump:/var/coredump \\
  -v /data:/data \\
  -v "$EXAMPLES:$EXAMPLES" \\
  -v "$WEIGHT:$WEIGHT:ro" \\
  "$IMAGE" bash
"""

ENTER_DOCKER_RUN_IMAGE_BASH = '"$IMAGE" bash'


# RoleBasedGroup deployment contracts shared by rendering, scaling and lifecycle.
RBG_API_GROUP = "workloads.x-k8s.io"
RBG_API_VERSION_NAME = "v1alpha2"
RBG_API_VERSION = f"{RBG_API_GROUP}/{RBG_API_VERSION_NAME}"
RBG_PREFIX = f"rbg.{RBG_API_GROUP}/"
RBG_GROUP_LABEL = RBG_PREFIX + "group-name"
RBG_ROLE_LABEL = RBG_PREFIX + "role-name"
RBG_INDEX_LABEL = RBG_PREFIX + "role-instance-index"
RBG_GANG_ANNOTATION = RBG_PREFIX + "group-gang-scheduling"
RBG_VOLCANO_QUEUE_ANNOTATION = RBG_PREFIX + "group-gang-scheduling-volcano-queue"
ENV_KV_CONDUCTOR_PORT = "KV_CONDUCTOR_PORT"
ENV_MOTOR_INSTANCE_PORTS_ENABLE = "MOTOR_INSTANCE_PORTS_ENABLE"
RBG_SERVICE_ID_ANNOTATION = "motor-deployer/service-id"
RBG_MANAGED_LABEL = "app.kubernetes.io/managed-by"
RBG_MANAGED_VALUE = "motor-deployer"
RBG_METRIC_LABEL = "infer.huawei.com/inferservice-name"
RBG_RECREATE = "RecreateRoleInstanceOnPodRestart"
HYBRID_ENGINE_PREFIX = "hybrid"
RBG_ENGINE_PREFIXES = {
    ROLE_PREFILL: "p",
    ROLE_DECODE: "d",
    ROLE_ENCODE: "e",
    ROLE_UNION: HYBRID_ENGINE_PREFIX,
}
RBG_ROLE_CONFIGS = {
    CONTROLLER: MOTOR_CONTROLLER_CONFIG,
    COORDINATOR: MOTOR_COORDINATOR_CONFIG,
    **{name: f"motor_engine_{name}_config" for name in RBG_ENGINE_PREFIXES},
    ROLE_KV_STORE: KV_CACHE_STORE_CONFIG,
    ROLE_KV_CONDUCTOR: KV_CONDUCTOR_CONFIG,
    "mf-store": MF_STORE_CONFIG,
}

RBG_DEPLOYER_ROOT = Path(__file__).resolve().parents[1]
RBG_TEMPLATE_ROOT = RBG_DEPLOYER_ROOT / "yaml_template"
RBG_IO_KEYS = {
    FAULT_SCHEDULING_LABEL,
    "fault-retry-times",
    POD_RESCHEDULING_LABEL,
    "inferserviceid",
}

RBG_PROTECTED_ENV = {
    ENV_ROLE,
    ENV_JOB_NAME,
    "INFER_SERVICE_INDEX",
    "INFER_SERVICE_NAME",
    "INSTANCE_INDEX",
    "INSTANCE_ROLE",
    "MOTOR_DEPLOY_MODE",
    ENV_CONTROLLER_SERVICE,
    ENV_COORDINATOR_SERVICE,
    ENV_COORDINATOR_INFER_SERVICE,
    ENV_COORDINATOR_OBS_SERVICE,
    ENV_KVS_MASTER_SERVICE,
    ENV_KV_CONDUCTOR_SERVICE,
    ENV_ASCEND_MF_STORE_URL,
    ENV_ENGINE_TYPE,
    ENV_MODEL_NAME,
    ENV_NORTH_PLATFORM,
    ENV_SERVICE_ID,
    ENV_KV_CONDUCTOR_PORT,
    "KV_CONDUCTOR_IDENTITY_MODE",
}

RBG_FUNCTIONS = {
    "common.sh": [(MOTOR_COMMON_ENV, "set_common_env")],
    "controller.sh": [("motor_controller_env", "set_controller_env")],
    "coordinator.sh": [("motor_coordinator_env", "set_coordinator_env")],
    "engine.sh": [
        (f"motor_engine_{role}_env", f"set_{role}_env") for role in (ROLE_ENCODE, ROLE_PREFILL, ROLE_DECODE, ROLE_UNION)
    ],
    "kv_cache_store.sh": [("motor_kv_cache_store_env", "set_kv_store_env")],
    "kv_conductor.sh": [("motor_kv_conductor_env", "set_kv_conductor_env")],
    "mf_store.sh": [("motor_mf_store_env", "set_mf_store_env")],
    "coordinator_controller.sh": [
        ("motor_controller_env", "set_controller_env"),
        ("motor_coordinator_env", "set_coordinator_env"),
    ],
}

RBG_HPA_API_VERSION = "autoscaling/v2"
RBG_HPA_KIND = "HorizontalPodAutoscaler"
RBG_SCALING_ADAPTER_KIND = "RoleBasedGroupScalingAdapter"
RBG_ENGINE_ROLES = frozenset(RBG_ENGINE_PREFIXES)
RBG_PERCENTAGE_PATTERN = re.compile(r"[0-9]+%")
RBG_KUBECTL_REQUEST_TIMEOUT = "30s"
RBG_INSTANCE_KEYS_BY_ROLE = {
    ROLE_ENCODE: E_INSTANCES_NUM,
    ROLE_PREFILL: P_INSTANCES_NUM,
    ROLE_DECODE: D_INSTANCES_NUM,
    ROLE_UNION: HYBRID_INSTANCES_NUM,
}

RBG_RESOURCE = f"rolebasedgroups.{RBG_API_GROUP}"
RBG_HPA_RESOURCE = "horizontalpodautoscalers.autoscaling"
MOONCAKE_ABORT_TIMEOUT_ENV = "VLLM_MOONCAKE_ABORT_REQUEST_TIMEOUT"
MOTOR_ENGINE_PREFILL_ENV = "motor_engine_prefill_env"
EXCEPTION_CONFIG = "exception_config"
DECODE_STREAM_TIMEOUT_FIELD = "decode_first_token_timeout"
RBG_KIND = "RoleBasedGroup"
RBG_POLICY_KIND = "CoordinatedPolicy"
RBG_ADAPTER_RESOURCE = f"rolebasedgroupscalingadapters.{RBG_API_GROUP}"
RBG_POLICY_RESOURCE = f"coordinatedpolicies.{RBG_API_GROUP}"

RBG_ROLE_INSTANCE_RESOURCE = f"roleinstances.{RBG_API_GROUP}"
RBG_ROLE_INSTANCE_SET_RESOURCE = f"roleinstancesets.{RBG_API_GROUP}"
RBG_DESCENDANT_RESOURCES = ",".join((RBG_ROLE_INSTANCE_RESOURCE, RBG_ROLE_INSTANCE_SET_RESOURCE, RBG_ADAPTER_RESOURCE))
RBG_COORDINATION_ANNOTATION = "motor-deployer/coordination-request"
RBG_STARTUP_DIGEST_ANNOTATION = "motor-deployer/startup-digest"
RBG_TEMPLATE_ROLE_LABEL = "motor-deployer/template-role"
