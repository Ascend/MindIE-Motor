#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

# Generate CA certificate script
# Usage: ./openssl_gen_ca.sh <ca_path> [ca_password]
# Example: ./openssl_gen_ca.sh /path/to/ca/ '<ca_password>'

set -euo pipefail
umask 077

# Report the failing line: with `set -e` plus piped openssl calls, a failure
# would otherwise surface only as a bare non-zero exit status.
trap 'echo "Error: ${0##*/} failed at line ${LINENO}" >&2' ERR

# Check parameters
if [ -z "${1:-}" ]; then
    echo "Error: Please provide CA certificate save path"
    echo "Usage: $0 <ca_path> [ca_password]"
    echo "Example: $0 /path/to/ca/ '<ca_password>'"
    exit 1
fi

ca_path=$1
ca_pwd=${2:-}
if [ -z "$ca_pwd" ]; then
    # No built-in default password: silently protecting the CA private key
    # with a well-known password would defeat the encryption entirely.
    # Prompt with hidden input when interactive, otherwise fail loudly.
    if [ -t 0 ]; then
        read -s -r -p "Enter CA private key password: " ca_pwd
        echo
    fi
fi
if [ -z "$ca_pwd" ]; then
    echo "Error: CA private key password required (argument 2); there is no default password" >&2
    exit 1
fi

# Create directory (if not exists)
if [ ! -d "$ca_path" ]; then
    mkdir -p "$ca_path"
    chmod 700 "$ca_path"
fi

ca_config_file="${ca_path}/ca.conf"
ca_key_file="${ca_path}/ca.key.pem"
ca_cert_file="${ca_path}/ca.pem"

# Check if files already exist
if [ -f "$ca_key_file" ] || [ -f "$ca_cert_file" ]; then
    echo "Warning: CA certificate or private key file already exists"
    if [ "${GEN_ALL_ASSUME_YES:-0}" = "1" ]; then
        echo "GEN_ALL_ASSUME_YES=1 is set, overwriting existing files"
    elif [ -t 0 ]; then
        REPLY=""
        read -p "Overwrite? (y/N): " -n 1 -r || true
        echo
        if [[ ! $REPLY =~ ^[Yy]$ ]]; then
            echo "Operation cancelled"
            exit 1
        fi
    else
        echo "Non-interactive shell: refusing to overwrite existing files."
        echo "Re-run with GEN_ALL_ASSUME_YES=1 to overwrite."
        exit 1
    fi
fi

echo "Generating CA private key..."
# Generate CA private key (RSA 3072 bits, password encrypted)
openssl genrsa -aes256 -out "$ca_key_file" -passout pass:"$ca_pwd" 3072

echo "Generating CA certificate..."

cat > "$ca_config_file" <<EOF
[req]
distinguished_name = req_distinguished_name
prompt = no

[req_distinguished_name]
C = CN
L = Shanghai
O = Huawei
OU = Ascend
CN = MindIE

[v3_ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,digitalSignature,keyCertSign,cRLSign
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always,issuer:always
EOF

# Generate CA certificate (self-signed, valid for 365 days, SHA256 signature algorithm)
openssl req -new -x509 -days 365 -key "$ca_key_file" -out "$ca_cert_file" \
    -passin pass:"$ca_pwd" \
    -sha256 \
    -extensions v3_ca \
    -config "$ca_config_file"

# Set file permissions
chmod 600 "$ca_key_file"
chmod 644 "$ca_cert_file"

echo "CA certificate generated successfully!"
echo "CA private key: $ca_key_file"
echo "CA certificate: $ca_cert_file"
