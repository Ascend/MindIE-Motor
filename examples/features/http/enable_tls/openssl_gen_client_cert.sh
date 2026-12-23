#!/usr/bin/env bash

# Generate client certificate script (for mutual TLS)
# Usage: ./openssl_gen_client_cert.sh <ca_path> <cert_path> [ca_password] [cert_password] [client_cn]
# Example: ./openssl_gen_client_cert.sh /path/to/ca /path/to/client_cert '<ca_password>' '<cert_password>' motor-client

set -euo pipefail
umask 077

# Report the failing line: with `set -e` plus piped openssl calls, a failure
# would otherwise surface only as a bare non-zero exit status.
trap 'echo "Error: ${0##*/} failed at line ${LINENO}" >&2' ERR

# Check parameters
if [ -z "${1:-}" ] || [ -z "${2:-}" ]; then
    echo "Error: Please provide CA certificate path and client certificate save path"
    echo "Usage: $0 <ca_path> <cert_path> [ca_password] [cert_password] [client_cn]"
    echo "Example: $0 /path/to/ca /path/to/client_cert '<ca_password>' '<cert_password>' motor-client"
    exit 1
fi

ca_path=$1
cert_path=$2

# Passwords have no built-in defaults: silently protecting private keys with
# well-known passwords would defeat the encryption entirely. Prompt with
# hidden input when interactive, otherwise fail loudly.
ca_pwd=${3:-}
if [ -z "$ca_pwd" ]; then
    if [ -t 0 ]; then
        read -s -r -p "Enter CA private key password: " ca_pwd
        echo
    fi
fi
cert_pwd=${4:-}
if [ -z "$cert_pwd" ]; then
    if [ -t 0 ]; then
        read -s -r -p "Enter client private key password: " cert_pwd
        echo
    fi
fi
if [ -z "$ca_pwd" ] || [ -z "$cert_pwd" ]; then
    echo "Error: CA and client private key passwords required (arguments 3 and 4); there is no default password" >&2
    exit 1
fi

client_cn=${5:-motor-client}

# The CN is interpolated into the OpenSSL config file below, so only a safe
# charset is accepted: letters, digits, space, '.', '-', '_'. A value with
# newlines (or '='/'[') could otherwise inject additional config directives
# into the request section (e.g. basicConstraints = CA:TRUE). 64 chars is the
# RFC 5280 ub-common-name limit.
if [ "${#client_cn}" -gt 64 ]; then
    echo "Error: client_cn must be at most 64 characters (RFC 5280 ub-common-name): got ${#client_cn}" >&2
    exit 1
fi
cn_pattern='^[A-Za-z0-9._ -]+$'
if ! [[ "$client_cn" =~ $cn_pattern ]]; then
    echo "Error: client_cn must contain only [A-Za-z0-9 ._-]: got '$client_cn'" >&2
    exit 1
fi

ca_key_file="${ca_path}/ca.key.pem"
ca_cert_file="${ca_path}/ca.pem"

# Check if CA files exist
if [ ! -f "$ca_key_file" ] || [ ! -f "$ca_cert_file" ]; then
    echo "Error: CA certificate or private key file not found"
    echo "CA key file: $ca_key_file"
    echo "CA cert file: $ca_cert_file"
    echo "Please generate CA certificate first using openssl_gen_ca.sh"
    exit 1
fi

# Create directory (if not exists)
# Create the certificate output directory itself
if [ ! -d "$cert_path" ]; then
    mkdir -p "$cert_path"
    chmod 700 "$cert_path"
fi

cert_key_file="${cert_path}/client.cert.key.pem"
cert_key_decrypt_file="${cert_path}/client.decrypt.cert.key.pem"
cert_cert_file="${cert_path}/client.cert.pem"
cert_csr_file="${cert_path}/client.cert.csr"
cert_config_file="${cert_path}/client.cert.conf"

# Check if files already exist
if [ -f "$cert_key_file" ] || [ -f "$cert_cert_file" ] || [ -f "$cert_key_decrypt_file" ]; then
    echo "Warning: Client certificate or private key file already exists"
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

# Create OpenSSL configuration file
# Client certificates use clientAuth extended key usage; SAN is not required
echo "Creating client certificate OpenSSL configuration file..."
cat > "$cert_config_file" <<EOF
[req]
distinguished_name = req_distinguished_name
prompt = no

[req_distinguished_name]
C = CN
L = Shanghai
O = Huawei
OU = Ascend
CN = ${client_cn}

[v3_client]
basicConstraints = CA:FALSE
keyUsage = nonRepudiation, digitalSignature, keyEncipherment
extendedKeyUsage = clientAuth
EOF
chmod 644 "$cert_config_file"

echo "Generating client private key (encrypted)..."
# Generate client private key (RSA 3072 bits, password encrypted)
openssl genrsa -aes256 -out "$cert_key_file" -passout pass:"$cert_pwd" 3072

echo "Generating client private key (decrypted)..."
# Generate decrypted version of the private key
openssl rsa -in "$cert_key_file" -out "$cert_key_decrypt_file" -passin pass:"$cert_pwd"

echo "Generating certificate signing request (CSR)..."
# Generate certificate signing request
openssl req -new -key "$cert_key_file" -out "$cert_csr_file" \
    -passin pass:"$cert_pwd" \
    -sha256 \
    -config "$cert_config_file"

echo "Generating client certificate..."
# Sign the certificate with CA
openssl x509 -req -days 365 -in "$cert_csr_file" -CA "$ca_cert_file" -CAkey "$ca_key_file" \
    -out "$cert_cert_file" \
    -passin pass:"$ca_pwd" \
    -CAcreateserial \
    -sha256 \
    -extensions v3_client \
    -extfile "$cert_config_file"

# Remove CSR file (no longer needed)
rm -f "$cert_csr_file"

# Set file permissions
chmod 600 "$cert_key_file"
chmod 600 "$cert_key_decrypt_file"
chmod 644 "$cert_cert_file"

echo "Client certificate generated successfully!"
echo "Client private key (encrypted): $cert_key_file"
echo "Client private key (decrypted): $cert_key_decrypt_file"
echo "Client certificate: $cert_cert_file"
echo "OpenSSL configuration file: $cert_config_file"
echo "Client CN: $client_cn"
