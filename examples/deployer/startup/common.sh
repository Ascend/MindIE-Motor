#!/bin/bash
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

MOTOR_PATCH_ROOT="/tmp/motor/examples/deployer/patch"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Current node role: ROLE=$ROLE"

set_common_env

apply_openssl_gen_cert() {
    local ca_path=$1
    local base_cert_path=$2
    local cert_names=$3
    local gen_cert_script=$4
    local ca_password=${5:-1234qwer}
    local cert_password=${6:-5678asdf}

    if [ ! -f "$gen_cert_script" ]; then
        echo "Error: Certificate generation script not found: $gen_cert_script"
        return 1
    fi

    if [ -z "$cert_names" ]; then
        echo "Error: cert_names parameter is required"
        echo "Usage: apply_openssl_gen_cert <ca_path> <base_cert_path> <cert_names> <gen_cert_script> [ca_password] [cert_password]"
        echo "Example: apply_openssl_gen_cert /path/to/ca /path/to/security \"infer mgmt etcd clusterd\" /path/to/openssl_gen_cert.sh"
        return 1
    fi

    for cert_name in $cert_names; do
        local cert_path="${base_cert_path}/${cert_name}"
        echo "Generating certificate for: $cert_name"
        echo "Certificate path: $cert_path"

        mkdir -p "$cert_path"

        cat > "${cert_path}/key_pwd.txt" <<- EOF
		${cert_password}
		EOF

        cp "$ca_path/ca.pem" "$ca_path/ca.key.pem" "$cert_path"

        bash "$gen_cert_script" "$ca_path" "$cert_path" "$ca_password" "$cert_password"

        if [ $? -ne 0 ]; then
            echo "Error: Failed to generate certificate for $cert_name"
            return 1
        fi

        echo "Certificate generated successfully for: $cert_name"
        echo "---"
    done

    echo "All certificates generated successfully!"
}

setup_tls_certificates() {
    CA_PATH="${CA_PATH:-/mnt/cert_scripts/ca}"
    BASE_CERT_PATH="${BASE_CERT_PATH:-/usr/local/Ascend/Motor/conf/security}"
    CERT_NAMES="${CERT_NAMES:-infer mgmt}"
    GEN_CERT_SCRIPT="${GEN_CERT_SCRIPT:-/mnt/cert_scripts/openssl_gen_cert.sh}"

    if [ ! -f "$GEN_CERT_SCRIPT" ]; then
        echo "Error: Certificate generation script not found: $GEN_CERT_SCRIPT"
        echo "Please copy openssl_gen_cert.sh to the specified path or set GEN_CERT_SCRIPT environment variable"
        return 1
    fi

    if [ ! -f "$CA_PATH/ca.pem" ] || [ ! -f "$CA_PATH/ca.key.pem" ]; then
        echo "Error: CA certificate not found at $CA_PATH"
        echo "Please generate CA certificate first:"
        echo "  bash /mnt/cert_scripts/openssl_gen_ca.sh /mnt/cert_scripts/ca/"
        echo "Or set CA_PATH environment variable to the correct CA certificate path"
        return 1
    fi

    echo "TLS is enabled, generating certificates..."
    echo "CA_PATH: $CA_PATH"
    echo "BASE_CERT_PATH: $BASE_CERT_PATH"
    echo "CERT_NAMES: $CERT_NAMES"
    echo "GEN_CERT_SCRIPT: $GEN_CERT_SCRIPT"
    apply_openssl_gen_cert "$CA_PATH" "$BASE_CERT_PATH" "$CERT_NAMES" "$GEN_CERT_SCRIPT"
}

if [ -n "$ENABLE_GEN_CERT" ] && [ "$ENABLE_GEN_CERT" = "true" ]; then
    setup_tls_certificates
fi

setup_log_paths() {
    # Failed path calculation stops startup; directory preparation failures only warn.
    local helper="${SCRIPT_DIR}/log_paths.py"
    local assignments assignment
    assignments=$(python3 "$helper" "$@") || return 1
    while IFS= read -r assignment; do
        [ -n "$assignment" ] || continue
        export "$assignment" || return 1
    done <<< "$assignments"
}

setup_prometheus_multiproc_dir() {
    if [ -n "${PROMETHEUS_MULTIPROC_DIR:-}" ]; then
        mkdir -p -- "$PROMETHEUS_MULTIPROC_DIR" || return 1
    fi
}

kv_conductor_bind_host() {
    local address="${POD_IP:-${HOST_IP:-}}"
    if [[ -n "${KV_CONDUCTOR_HOST:-}" ]]; then
        echo "$KV_CONDUCTOR_HOST"
    elif [[ "$address" == *:* ]]; then
        echo "::"
    else
        echo "0.0.0.0"
    fi
}

build_kv_conductor_args() {
    local host port
    host=$(kv_conductor_bind_host)
    port=${KV_CONDUCTOR_PORT:-13333}
    # Kubernetes may provide a service URL instead of a bare port.
    port="${port##*:}"
    kv_conductor_args=(--host "$host" --port "$port")
    case "${KV_CONDUCTOR_IDENTITY_MODE:-legacy}" in
        legacy) ;;
        v1) kv_conductor_args+=(--identity-mode v1) ;;
        *)
            echo "KV_CONDUCTOR_IDENTITY_MODE must be 'legacy' or 'v1'" >&2
            return 2
            ;;
    esac
    echo "Starting KV Conductor on ${host}:${port}"
}

apply_patches() {
    local patch_root="${MOTOR_PATCH_ROOT}"
    if [ ! -f "${patch_root}/patch_apply.py" ] && [ -f "${SCRIPT_DIR}/../patch/patch_apply.py" ]; then
        patch_root="$(cd "${SCRIPT_DIR}/../patch" && pwd)"
        echo "Using patch tree: ${patch_root} (MOTOR_PATCH_ROOT=${MOTOR_PATCH_ROOT} missing)"
    fi
    local patch_script="${patch_root}/patch_apply.py"
    if [ ! -f "$patch_script" ]; then
        echo "Warning: patch orchestrator not found: $patch_script"
        return 0
    fi
    if ! python3 "$patch_script"; then
        echo "ERROR: required runtime patch application failed; see the log above"
        return 1
    fi
}

# Same physical node → same HCCL_LOGIC_SUPERPOD_ID (intra-node fabric OK);
# different node names → different IDs (force inter-node RoCE).
# Prefer NODE_NAME, then HOST_IP, then HOSTNAME. Do not hardcode in env.json.
set_logic_superpod_id_per_node() {
    local key="${NODE_NAME:-${HOST_IP:-${HOSTNAME:-unknown}}}"
    local id
    id=$(printf '%s' "${key}" | cksum | awk '{print $1 % 65536}')
    export HCCL_LOGIC_SUPERPOD_ID="${id}"
    echo "HCCL_LOGIC_SUPERPOD_ID=${HCCL_LOGIC_SUPERPOD_ID} (from ${key}; different node names → different IDs)"
}

USER_CONFIG_FILE="$CONFIGMAP_PATH/user_config.json"
export USER_CONFIG_PATH="$USER_CONFIG_FILE"

mkdir -p "$CONFIG_PATH"
chmod 750 "$CONFIG_PATH"

USER_CONFIG_DST="$CONFIG_PATH/user_config.json"
CONFIG_SYNC_INTERVAL="${CONFIG_SYNC_INTERVAL:-10}"
CONFIG_SYNC_PID_FILE="$CONFIG_PATH/user_config_sync.pid"

# Explicitly enabled for colocated CRD P/D instances; legacy configs keep their ports.
case "${MOTOR_INSTANCE_PORTS_ENABLE:-0}" in
    1|true|TRUE)
        export MOTOR_INSTANCE_CONFIG_ADAPTER="${MOTOR_INSTANCE_CONFIG_ADAPTER:-$CONFIGMAP_PATH/instance_config.py}"
        ;;
    0|false|FALSE|'') ;;
    *) echo "Error: invalid MOTOR_INSTANCE_PORTS_ENABLE" >&2; exit 1 ;;
esac

if [ -n "${MOTOR_INSTANCE_CONFIG_ADAPTER:-}" ] && \
   { [ "$ROLE" = "prefill" ] || [ "$ROLE" = "decode" ]; }; then
    case "${INSTANCE_INDEX:-}" in
        ''|*[!0-9]*) echo "Error: instance ports require a numeric INSTANCE_INDEX" >&2; exit 1 ;;
    esac
fi

sync_user_config() {
    if [ -f "$USER_CONFIG_FILE" ]; then
        if [ -n "${MOTOR_INSTANCE_CONFIG_ADAPTER:-}" ] && \
           { [ "$ROLE" = "prefill" ] || [ "$ROLE" = "decode" ]; }; then
            if ! python3 "$MOTOR_INSTANCE_CONFIG_ADAPTER" config \
                --source "$USER_CONFIG_FILE" --dest "$USER_CONFIG_DST" \
                --role "$ROLE" --index "${INSTANCE_INDEX:-0}"; then
                echo "Error: per-instance config adaptation failed for $ROLE/${INSTANCE_INDEX:-0}" >&2
                return 1
            fi
        elif [ ! -f "$USER_CONFIG_DST" ] || ! cmp -s "$USER_CONFIG_FILE" "$USER_CONFIG_DST"; then
            cp -f "$USER_CONFIG_FILE" "$USER_CONFIG_DST"
            chmod 640 "$USER_CONFIG_DST"
        fi
        export USER_CONFIG_PATH="$USER_CONFIG_DST"
    else
        if [ -n "${MOTOR_INSTANCE_CONFIG_ADAPTER:-}" ] && \
           { [ "$ROLE" = "prefill" ] || [ "$ROLE" = "decode" ]; }; then
            echo "Error: per-instance source config is missing: $USER_CONFIG_FILE" >&2
            return 1
        fi
        export USER_CONFIG_PATH="$USER_CONFIG_FILE"
    fi
}

# Called after role-specific env is set; never evaluate helper output as shell code.
apply_instance_port_env() {
    if [ -z "${MOTOR_INSTANCE_CONFIG_ADAPTER:-}" ] || \
       { [ "$ROLE" != "prefill" ] && [ "$ROLE" != "decode" ]; }; then
        return 0
    fi
    local assignments name value ascend_port="" store_port=""
    if ! assignments=$(python3 "$MOTOR_INSTANCE_CONFIG_ADAPTER" env \
        --role "$ROLE" --index "${INSTANCE_INDEX:-0}"); then
        echo "Error: per-instance env adaptation failed" >&2
        return 1
    fi
    while IFS='=' read -r name value; do
        case "$value" in
            ''|*[!0-9]*) echo "Error: invalid per-instance port value" >&2; return 1 ;;
        esac
        if [ "${#value}" -gt 5 ] || (( 10#$value < 1 || 10#$value > 65535 )); then
            echo "Error: per-instance port out of range" >&2
            return 1
        fi
        case "$name" in
            ASCEND_BASE_PORT)
                [ -z "$ascend_port" ] || { echo "Error: duplicate ASCEND_BASE_PORT" >&2; return 1; }
                ascend_port="$value"
                ;;
            HIXL_LISTEN_PORT)
                [ -z "$store_port" ] || { echo "Error: duplicate HIXL_LISTEN_PORT" >&2; return 1; }
                store_port="$value"
                ;;
            *) echo "Error: unexpected per-instance env name: $name" >&2; return 1 ;;
        esac
    done <<< "$assignments"
    if [ -z "$ascend_port" ] || [ -z "$store_port" ]; then
        echo "Error: incomplete per-instance port environment" >&2
        return 1
    fi
    export ASCEND_BASE_PORT="$ascend_port"
    export HIXL_LISTEN_PORT="$store_port"
    echo "Instance $ROLE/${INSTANCE_INDEX:-0}: ASCEND_BASE_PORT=$ASCEND_BASE_PORT HIXL_LISTEN_PORT=$HIXL_LISTEN_PORT"
}

sync_mmc_local_config() {
    local a5_mode=""
    if is_a5_hardware; then
        # Match NodeManager's precedence: the JSON setting wins over the environment.
        a5_mode=$(python3 -c 'import json, os, sys
with open(sys.argv[1], encoding="utf-8") as cfg:
    mode = json.load(cfg).get("kv_cache_store_config", {}).get("local_service_mode")
print(mode or os.getenv("MMC_LOCAL_SERVICE_MODE") or "inprocess")' "$USER_CONFIG_PATH") || return 1
    fi
    # ConfigMap files are symlinks; memcache rejects symlinks, so copy to real files.
    # Sync both templates unconditionally — the daemon selects the right path at runtime.
    _sync_one_mmc_conf() {
        local _template="$1"
        local _dst="$CONFIG_PATH/mmc-$_template.conf"
        local _src="$CONFIGMAP_PATH/kv_store_backends.memcache.mmc-$_template.conf"

        if [ ! -f "$_src" ]; then
            echo "Warning: mmc config template not found ($_src)"
            return 1
        fi

        if [ ! -f "$_dst" ] || ! cmp -s "$_src" "$_dst"; then
            cp -f "$_src" "$_dst" || return 1
            chmod 640 "$_dst" || return 1
        fi

        # Replace hardcoded DNS name with the actual K8s service FQDN
        if [ -n "$KVS_MASTER_SERVICE" ]; then
            local _host="$KVS_MASTER_SERVICE"
            if [[ "$_host" == *:* && "$_host" != \[*\] ]]; then
                _host="[$_host]"
            fi
            local _source_host='[^[:space:]]+'
            if [ "$a5_mode" = "standalone" ]; then
                _source_host='mindie-motor-kvs-master'
            fi
            sed -E -i.bak "s|tcp://${_source_host}:([0-9]+)|tcp://${_host}:\1|g" "$_dst" || return 1
            rm -f "${_dst}.bak"
        fi

        # Replace backend_id placeholder with the Pod IP (kv_event node identity).
        # On non-K8s (bare-metal) deploys POD_IP may be unset: replace with an
        # empty value instead of leaving the literal "<POD_IP>" — memcache then
        # falls back to MMC_LOCAL_SERVICE_BACKEND_ID / logs a warning, rather
        # than broadcasting "<POD_IP>" as a bogus backend_id that silently
        # breaks IpOnly matching.
        local _backend_id="${POD_IP:-}"
        local _source_id='.*'
        if [ "$a5_mode" = "standalone" ]; then
            _source_id='[[:space:]]*<POD_IP>[[:space:]]*$'
        fi
        sed -E -i.bak "s|^(ock\.mmc\.local_service\.backend_id)\s*=${_source_id}|\1 = ${_backend_id}|" "$_dst" || return 1
        rm -f "${_dst}.bak"

        if [ -n "$a5_mode" ]; then
            if [ "$a5_mode" = "standalone" ]; then
                # The vLLM client and independent provider use the same native profile.
                # Remove old or duplicate definitions before writing the two settings.
                sed -E -i.bak \
                    -e '/^## A5 standalone provider DRAM default[[:space:]]*$/{n;s|^(ock\.mmc\.local_service\.dram\.size) = 0GB[[:space:]]*$|\1 = 2GB|;}' \
                    -e '/^[[:space:]]*ock\.mmc\.local_service\.(protocol|deployment_mode)[[:space:]]*=/d' \
                    "$_dst" || return 1
                rm -f "${_dst}.bak"
                printf '\n%s\n%s\n' 'ock.mmc.local_service.protocol = device_urma' \
                    'ock.mmc.local_service.deployment_mode = standalone' >> "$_dst" || return 1
                if ! grep -Eq '^[[:space:]]*ock\.mmc\.local_service\.hbm\.size[[:space:]]*=' "$_dst"; then
                    printf '\n%s\n' 'ock.mmc.local_service.hbm.size = 0GB' >> "$_dst" || return 1
                fi
            elif [ "$_template" = "local-inprocess" ]; then
                # 32GB/worker is counted against NPU free memory on A5 and leaves
                # KV cache negative (weights ~33GiB, budget 0.9 * 84GiB).
                local _dram="${MMC_A5_INPROCESS_DRAM_SIZE:-16GB}"
                sed -E -i.bak "s|^(ock\\.mmc\\.local_service\\.dram\\.size)[[:space:]]*=[[:space:]]*0GB|\\1 = ${_dram}|" "$_dst" || return 1
                rm -f "${_dst}.bak"
            fi
        fi
    }

    _sync_one_mmc_conf "local-inprocess" || return
    _sync_one_mmc_conf "local-standalone" || { [ "$a5_mode" != "standalone" ] || return 1; }

    # Default path for vLLM workers; standalone LS overrides at runtime.
    export MMC_LOCAL_CONFIG_PATH="$CONFIG_PATH/mmc-local-inprocess.conf"
    echo "MMC_LOCAL_CONFIG_PATH=$MMC_LOCAL_CONFIG_PATH"

}


sync_user_config || exit 1
if [ -f "$USER_CONFIG_FILE" ]; then
    if [ -f "$CONFIG_SYNC_PID_FILE" ] && kill -0 "$(cat "$CONFIG_SYNC_PID_FILE")" 2>/dev/null; then
        echo "Config sync loop already running (pid=$(cat "$CONFIG_SYNC_PID_FILE"))"
    else
        (
            while true; do
                sleep "$CONFIG_SYNC_INTERVAL"
                if ! sync_user_config; then
                    echo "Error: config sync stopped after adaptation failure; retaining the previous valid config" >&2
                    exit 1
                fi
            done
        ) &
        echo "$!" > "$CONFIG_SYNC_PID_FILE"
    fi
fi

if [ "$SAVE_CORE_DUMP_FILE_ENABLE" = "1" ]; then
    ulimit -c 31457280
    mkdir -p /var/coredump
    chmod 700 /var/coredump
    sysctl -w kernel.core_pattern=/var/coredump/core.%e.%p.%t
else
    ulimit -c 0
fi

set_cann_env() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] set_cann_env start"
    local _start_ts=$(date +%s)
    export LD_LIBRARY_PATH="$LD_LIBRARY_PATH:/usr/local/Ascend/driver/lib64/driver:/usr/local/Ascend/driver/lib64/common:/usr/local/lib"
    source "$CANN_INSTALL_PATH/ascend-toolkit/set_env.sh"
    # bash -c does not read the image profile, so torch_npu cannot see libatb.so
    # unless this script loads it. Login shells already source the same file.
    if [ -f /usr/local/Ascend/nnal/atb/set_env.sh ]; then
        source /usr/local/Ascend/nnal/atb/set_env.sh
    fi
    local _end_ts=$(date +%s)
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] set_cann_env done, elapsed=$((_end_ts - _start_ts))s"
}

_motor_deploy_hardware_type() {
    local cfg=""
    if [ -n "$USER_CONFIG_PATH" ] && [ -f "$USER_CONFIG_PATH" ]; then
        cfg="$USER_CONFIG_PATH"
    elif [ -n "$USER_CONFIG_FILE" ] && [ -f "$USER_CONFIG_FILE" ]; then
        cfg="$USER_CONFIG_FILE"
    fi
    if [ -z "$cfg" ]; then
        echo "Error: Config file missing" >&2
        return
    fi
    python3 -c "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); print(d.get('motor_deploy_config',{}).get('hardware_type',''))" "$cfg" 2>/dev/null || echo ""
}

is_a5_hardware() {
    local hw_type
    hw_type="$(_motor_deploy_hardware_type)"
    case "$hw_type" in
        Ascend950|Ascend950-Pod16)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

set_a5_engine_env() {
    local if_name ip
    if_name=$(awk '$2 == "00000000" {print $1; exit}' /proc/net/route)
    ip="${POD_IP:-$HOST_IP}"  # POD_IP is the pod-net IP valid in the pod; HOST_IP (host IP) only works under hostNetwork

    if [ -z "$if_name" ]; then
        # Skip auto-detection only; never unset — the user may have exported these explicitly.
        echo "Warning: failed to detect default route interface from /proc/net/route, skip GLOO/TP/HCCL socket ifname env" >&2
    elif [ -z "${GLOO_SOCKET_IFNAME:-}" ]; then
        export GLOO_SOCKET_IFNAME="$if_name"
        export TP_SOCKET_IFNAME="$if_name"
        export HCCL_SOCKET_IFNAME="$if_name"
    fi

    if [ -z "$ip" ]; then
        # Skip auto-detection only; never unset — the user may have exported it explicitly.
        echo "Warning: HOST_IP and POD_IP are both empty, skip HCCL_IF_IP env" >&2
    else
        export HCCL_IF_IP="$ip"
    fi

    export PATH="$PATH:/usr/local/go/bin"
    export LD_LIBRARY_PATH="/usr/local/lib:/lib64:${LD_LIBRARY_PATH:-}"
    # UBOE uses ASCEND_GLOBAL_RESOURCE_CONFIG. UB uses ASCEND_LOCAL_COMM_RES.
    # Neither may fall through to hixlep. Legacy A5 that still uses hixlep keeps it.
    if [ -z "${ASCEND_LOCAL_COMM_RES_PATH:-}" ] && [ -z "${ASCEND_LOCAL_COMM_RES:-}" ]; then
        case "${ASCEND_GLOBAL_RESOURCE_CONFIG:-}" in
            *uboe:device*|*ub_ctp:device*|*ub_rtp:device*)
                ;;
            *)
                ;;
        esac
    fi
    # Physical IDs from the device plugin. HIXL loads ub_endpoint_npu_<id>.json
    # from ASCEND_RT_VISIBLE_DEVICES; if that is unset it uses logical IDs 0,1
    # and creates endpoints for the wrong cards.
    # A5 Docker containers expose only the selected devices. CANN indexes those
    # cards locally, so do not feed it physical IDs from the Docker allocation.
    if [ -z "${MOTOR_A5_DOCKER_PHYSICAL_IDS:-}" ] && [ -n "${ASCEND_VISIBLE_DEVICES:-}" ] && \
        [ -z "${ASCEND_RT_VISIBLE_DEVICES:-}" ]; then
        # Sorting assumes plugin IDs match CANN logical IDs. For a Pod mounting physical
        # 4..7 as logical 0..3, set RT explicitly using the container's actual mapping.
        local sorted_devices
        sorted_devices=$(python3 -c 'import sys
fields = [field.strip() for field in sys.argv[1].split(",") if field.strip()]
if all(field.isascii() and field.isdecimal() for field in fields):
    print(",".join(map(str, sorted({int(field) for field in fields}))), end="")
else:
    print("Warning: ASCEND_VISIBLE_DEVICES is not a numeric ID list; skipping RT assignment", file=sys.stderr)
' "$ASCEND_VISIBLE_DEVICES") || return 1
        if [ -n "$sorted_devices" ]; then
            export ASCEND_RT_VISIBLE_DEVICES="$sorted_devices"
        fi
    fi
}

set_container_snapshot_engine_env() {
    local snapshot_check_status=0
    local snapshot_check_script="$MOTOR_PATCH_ROOT/patch_apply_container_snapshot.py"
    if [ ! -f "$snapshot_check_script" ]; then
        echo "Warning: container snapshot patch checker not found: $snapshot_check_script; skip snapshot environment setup"
        return 0
    fi
    python3 "$snapshot_check_script" --check-enabled || snapshot_check_status=$?
    case "$snapshot_check_status" in
        0)
            if [ -z "${POD_IP:-}" ]; then
                echo "Error: POD_IP is required when container snapshot is enabled" >&2
                return 1
            fi
            export HCCL_IF_IP="$POD_IP"
            export GLOO_SOCKET_IFNAME="${GLOO_SOCKET_IFNAME:-eth0}"
            export TP_SOCKET_IFNAME="${TP_SOCKET_IFNAME:-eth0}"
            export HCCL_SOCKET_IFNAME="${HCCL_SOCKET_IFNAME:-eth0}"
            echo "Container snapshot network environment configured"
            ;;
        1) ;;
        *)
            echo "Error: failed to check whether container snapshot is enabled" >&2
            return 1
            ;;
    esac
}
gen_kv_store_config() {
    # The engine-side config must be generated for both addressing modes: the legacy
    # KVS_MASTER_SERVICE env, and an explicit kv_cache_store_config.master_server_address
    # (which may be an HA "etcd://..." string, so it is intentionally not injected as env).
    # mooncake_config.py validates that at least one of them is present.
    echo "Updating kv cache pool configuration file..."
    export MOONCAKE_CONFIG_PATH="$CONFIG_PATH/kv_cache_store_config.json"
    export LD_LIBRARY_PATH="/usr/local/Ascend/ascend-toolkit/latest/python/site-packages/mooncake:$LD_LIBRARY_PATH"
    # In single-container mode the engine and mooncake_master share one Pod, so the
    # legacy path must use POD_IP (the default KVS_MASTER_SERVICE is a Service name that
    # does not exist for this deployment). Skip it when an external master is configured:
    # there the explicit master_server_address wins and POD_IP would be misleading.
    if [ "$ROLE" = "SINGLE_CONTAINER" ] && [ "${KV_STORE_EXTERNAL:-0}" != "1" ]; then
        export KVS_MASTER_SERVICE="$POD_IP"
    fi
    if ! python3 "$CONFIGMAP_PATH/mooncake_config.py" pool "$MOONCAKE_CONFIG_PATH" "$USER_CONFIG_PATH"; then
        # Keep the legacy behaviour for a misconfigured deployment: start the engine without
        # the pool instead of failing the whole container boot.
        echo "Warning: kv_cache_store_config generation failed; mooncake KV pooling may be unavailable" >&2
        unset MOONCAKE_CONFIG_PATH
    fi
}

set_mf_store_env() {
    if [ -n "$ASCEND_MF_STORE_URL" ]; then
        # IPv6 single-stack: accept ASCEND_MF_STORE_URL forms like
        #   tcp://[2001:db8::1]:2379  /  [::1]:2379
        if [[ "$ASCEND_MF_STORE_URL" =~ ^(tcp://)?\[([0-9a-fA-F:]+)\](:([0-9]+))?$ ]]; then
            PROTO="${BASH_REMATCH[1]}"
            HOST="${BASH_REMATCH[2]}"
            PORT="${BASH_REMATCH[4]}"
            echo "HOST is already IPv6 literal: $HOST"
        elif [[ "$ASCEND_MF_STORE_URL" =~ ^(tcp://)?([^:/]+)(:([0-9]+))?$ ]]; then
            PROTO="${BASH_REMATCH[1]}"
            HOST="${BASH_REMATCH[2]}"
            PORT="${BASH_REMATCH[4]}"

            if [[ ! "$HOST" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
                MAX_RETRY=5
                RETRY_INTERVAL=10
                RETRY_COUNT=0
                MF_STORE_POD_IP=""
                while [ "$RETRY_COUNT" -lt "$MAX_RETRY" ]; do
                    MF_STORE_POD_IP=$(getent hosts "$HOST" | awk '{print $1}' | head -n1)

                    if [ -n "$MF_STORE_POD_IP" ]; then
                        break
                    fi

                    RETRY_COUNT=$((RETRY_COUNT+1))
                    echo "resolve $HOST failed, retry $RETRY_COUNT/$MAX_RETRY ..."
                    sleep "$RETRY_INTERVAL"
                done

                if [ -z "$MF_STORE_POD_IP" ]; then
                    echo "get pod ip error: $HOST"
                    exit 1
                else
                    echo "$HOST pod ip: $MF_STORE_POD_IP"
                    # Wrap resolved IPv6 literals in [] to keep the URL RFC 3986 compliant.
                    if [[ "$MF_STORE_POD_IP" == *:* ]]; then
                        export ASCEND_MF_STORE_URL="${PROTO}[${MF_STORE_POD_IP}]:${PORT}"
                    else
                        export ASCEND_MF_STORE_URL="${PROTO}${MF_STORE_POD_IP}:${PORT}"
                    fi
                fi
            else
                echo "HOST is already IP: $HOST"
            fi
        else
            echo "ASCEND_MF_STORE_URL format invalid: $ASCEND_MF_STORE_URL"
            exit 1
        fi

        # New memfabric reads MF_CONFIG_STORE_URL; keep ASCEND_* for compatibility.
        export MF_CONFIG_STORE_URL="$ASCEND_MF_STORE_URL"
        echo "ASCEND_MF_STORE_URL: $ASCEND_MF_STORE_URL"
        echo "MF_CONFIG_STORE_URL: $MF_CONFIG_STORE_URL"
    fi
}

# Wait only for tracked services. The config sync loop runs independently.
motor_child_pids=()
motor_child_labels=()

motor_announce_logs() {
    local label=$1
    if [ -n "${MOTOR_LOG_PATH:-}" ]; then
        printf '%s 进程日志目录：%s\n' "$label" "$MOTOR_LOG_PATH"
    fi
    if [ -n "${SERVICE_ENGINE_LOG_PATH:-}" ]; then
        printf '%s 引擎日志目录：%s\n' "$label" "$SERVICE_ENGINE_LOG_PATH"
    fi
}

# Check the executable before redirecting diagnostics to the component log.
motor_capture_stdio() {
    if [ -z "${MOTOR_LOG_PATH:-}" ]; then
        return 0
    fi
    mkdir -p "$MOTOR_LOG_PATH" || exit 1
    local executable
    if ! executable=$(type -P "$1"); then
        printf 'Command not found: %s\n' "$1" >&2
        exit 127
    fi
    if [ ! -x "$executable" ] || [ -d "$executable" ]; then
        printf 'Cannot execute %s\n' "$executable" >&2
        exit 126
    fi
    printf 'Component output and errors: %s/console.log\n' "$MOTOR_LOG_PATH"
    exec >>"${MOTOR_LOG_PATH}/console.log" 2>&1
}

motor_component_log_dir() {
    local name=$1
    local root="${MOTOR_LOG_ROOT_PATH:-/root/ascend/log}"
    local model="${MODEL_NAME:-${model_name:-}}"
    local service="${SERVICE_ID:-${service_id:-}}"
    if [ -z "$model" ] || [ -z "$service" ]; then
        return 1
    fi
    printf '%s/%s/%s/motor-control/%s\n' "$root" "$model" "$service" "$name"
}

motor_track_child() {
    motor_child_pids+=("$1")
    motor_child_labels+=("${2:-$1}")
}

motor_signal_pid() {
    # Signal the process, not its process group. vLLM EngineCore often
    # setpgrp(); kill -- -PID would miss those workers, and blasting the
    # group bypasses the API server's own process manager.
    local sig=$1
    local pid=$2
    kill "-$sig" "$pid" 2>/dev/null || true
}

motor_kill_seen=" "
motor_kill_pids=()

motor_collect_descendants() {
    local pid=$1 child children_file
    children_file="/proc/${pid}/task/${pid}/children"
    [ -r "$children_file" ] || return 0
    for child in $(cat "$children_file" 2>/dev/null); do
        case "$motor_kill_seen" in
            *" ${child} "*) continue ;;
        esac
        motor_kill_seen="${motor_kill_seen}${child} "
        motor_kill_pids+=("$child")
        motor_collect_descendants "$child"
    done
}

# One grace period for the whole tree. Waiting out each process in turn made
# a single-container stop take several times the grace when engines ignored TERM.
motor_kill_children() {
    local pid i=0 max=50 pending grace
    grace="${MOTOR_INPLACE_STOP_GRACE_SEC:-5}"
    if [[ "$grace" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        max=$(LC_ALL=C awk -v seconds="$grace" 'BEGIN {
            ticks = seconds * 10
            print (ticks < 1 ? 1 : int(ticks) + (ticks > int(ticks)))
        }')
    fi
    motor_kill_seen=" "
    motor_kill_pids=()
    for pid in "${motor_child_pids[@]}"; do
        [ -n "$pid" ] || continue
        motor_kill_pids+=("$pid")
        motor_kill_seen="${motor_kill_seen}${pid} "
        motor_collect_descendants "$pid"
    done
    for pid in "${motor_kill_pids[@]}"; do
        motor_signal_pid TERM "$pid"
    done
    while [ "$i" -lt "$max" ]; do
        pending=0
        for pid in "${motor_kill_pids[@]}"; do
            if kill -0 "$pid" 2>/dev/null; then
                pending=1
                break
            fi
        done
        [ "$pending" -eq 0 ] && break
        sleep 0.1
        i=$((i + 1))
    done
    for pid in "${motor_kill_pids[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            motor_signal_pid KILL "$pid"
        fi
    done
    for pid in "${motor_child_pids[@]}"; do
        [ -n "$pid" ] || continue
        wait "$pid" 2>/dev/null || true
    done
}

motor_supervise_children() {
    local pid dead_status alive label i
    trap 'motor_kill_children; trap - EXIT INT TERM; exit 143' INT TERM
    trap 'motor_kill_children' EXIT
    while true; do
        alive=0
        dead_status=""
        i=0
        for pid in "${motor_child_pids[@]}"; do
            label="${motor_child_labels[$i]:-$pid}"
            if kill -0 "$pid" 2>/dev/null; then
                alive=$((alive + 1))
            else
                wait "$pid" 2>/dev/null
                dead_status=$?
                printf '%s 已退出（status=%s）。正在停止同一容器内的其余进程。\n' \
                    "$label" "$dead_status"
                printf '请用启动时打印的命令整组重新部署，不要单独重拉其中一个进程。\n'
                trap - EXIT
                motor_kill_children
                return "$dead_status"
            fi
            i=$((i + 1))
        done
        if [ "$alive" -eq 0 ]; then
            trap - EXIT INT TERM
            return 0
        fi
        sleep 1
    done
}
