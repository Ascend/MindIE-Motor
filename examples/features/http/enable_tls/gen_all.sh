#!/usr/bin/env bash

# One-shot script: generate CA, server certificate, client certificate and CRL
# Usage: ./gen_all.sh <base_path> [ca_password] [server_cert_password] [client_cert_password]
# Example: ./gen_all.sh /mnt/cert_scripts '<ca_password>' '<server_cert_password>' '<client_cert_password>'
#
# Output layout:
#   <base_path>/ca/                      CA private key + certificate + CRL + CA database
#   <base_path>/server/cert/             Server certificate (cert.pem + decrypt.cert.key.pem)
#   <base_path>/client/cert/             Client certificate (client.cert.pem + client.decrypt.cert.key.pem)
#
# Note: this generated layout does not map 1:1 onto the user_config.json
# example paths (which reference cert_util-style layouts); adjust the JSON
# paths in the README to point at the files above.

set -euo pipefail
umask 077

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)

# Report which stage failed: `set -e` alone aborts on the first non-zero child
# exit without naming the stage, which is the main confusion when a re-run
# fails halfway through the four steps.
current_step="parameter checks"
trap 'echo "Error: ${0##*/} failed during: ${current_step} (line ${LINENO})" >&2' ERR

# Check parameters
if [ -z "${1:-}" ]; then
    echo "Error: Please provide the base path for certificate output"
    echo "Usage: $0 <base_path> [ca_password] [server_cert_password] [client_cert_password]"
    echo "Example: $0 /mnt/cert_scripts '<ca_password>' '<server_cert_password>' '<client_cert_password>'"
    exit 1
fi

base_path=$1

# Passwords have no built-in defaults: silently protecting private keys with
# well-known passwords would defeat the encryption entirely. Prompt with
# hidden input when interactive, otherwise fail loudly.
ca_pwd=${2:-}
if [ -z "$ca_pwd" ]; then
    if [ -t 0 ]; then
        read -s -r -p "Enter CA private key password: " ca_pwd
        echo
    fi
fi
server_pwd=${3:-}
if [ -z "$server_pwd" ]; then
    if [ -t 0 ]; then
        read -s -r -p "Enter server private key password: " server_pwd
        echo
    fi
fi
client_pwd=${4:-}
if [ -z "$client_pwd" ]; then
    if [ -t 0 ]; then
        read -s -r -p "Enter client private key password: " client_pwd
        echo
    fi
fi
if [ -z "$ca_pwd" ] || [ -z "$server_pwd" ] || [ -z "$client_pwd" ]; then
    echo "Error: CA, server and client private key passwords required (arguments 2-4); there is no default password" >&2
    exit 1
fi

# Check openssl availability
if ! command -v openssl > /dev/null 2>&1; then
    echo "Error: openssl not found in PATH"
    exit 1
fi

echo "=========================================="
current_step="step 1/4: generate CA certificate"
echo "Step 1/4: Generate CA certificate"
echo "=========================================="
bash "$SCRIPT_DIR/openssl_gen_ca.sh" "${base_path}/ca" "$ca_pwd"

echo ""
echo "=========================================="
current_step="step 2/4: generate server certificate"
echo "Step 2/4: Generate server certificate"
echo "=========================================="
bash "$SCRIPT_DIR/openssl_gen_cert.sh" "${base_path}/ca" "${base_path}/server/cert" "$ca_pwd" "$server_pwd"

echo ""
echo "=========================================="
current_step="step 3/4: generate client certificate"
echo "Step 3/4: Generate client certificate (for mutual TLS)"
echo "=========================================="
bash "$SCRIPT_DIR/openssl_gen_client_cert.sh" "${base_path}/ca" "${base_path}/client/cert" "$ca_pwd" "$client_pwd"

echo ""
echo "=========================================="
current_step="step 4/4: generate CRL"
echo "Step 4/4: Generate CRL (no certificate revoked yet)"
echo "=========================================="
bash "$SCRIPT_DIR/openssl_gen_crl.sh" "${base_path}/ca" "$ca_pwd"

echo ""
echo "=========================================="
echo "All certificates generated successfully!"
echo "=========================================="
echo "CA certificate:  ${base_path}/ca/ca.pem"
echo "Server certificate: ${base_path}/server/cert/cert.pem (key: decrypt.cert.key.pem)"
echo "Client certificate: ${base_path}/client/cert/client.cert.pem (key: client.decrypt.cert.key.pem)"
echo "CRL:             ${base_path}/ca/ca.crl.pem"
echo ""
echo "To revoke a certificate later, run:"
echo "  bash $SCRIPT_DIR/openssl_gen_crl.sh ${base_path}/ca <ca_password> <cert_file_to_revoke>"
