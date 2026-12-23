#!/usr/bin/env bash

# Generate certificate revocation list (CRL) script, optionally revoking a certificate first
# Usage: ./openssl_gen_crl.sh <ca_path> [ca_password] [cert_to_revoke] [crl_reason]
# Example:
#   ./openssl_gen_crl.sh /path/to/ca '<ca_password>'
#   ./openssl_gen_crl.sh /path/to/ca '<ca_password>' /path/to/client_cert/client.cert.pem
#   ./openssl_gen_crl.sh /path/to/ca '<ca_password>' /path/to/cert.pem superseded

set -euo pipefail
umask 077

# Report the failing line: with `set -e` plus piped openssl calls, a failure
# would otherwise surface only as a bare non-zero exit status.
trap 'echo "Error: ${0##*/} failed at line ${LINENO}" >&2' ERR

# Check parameters
if [ -z "${1:-}" ]; then
    echo "Error: Please provide CA certificate path"
    echo "Usage: $0 <ca_path> [ca_password] [cert_to_revoke] [crl_reason]"
    echo "Example: $0 /path/to/ca '<ca_password>' /path/to/client_cert/client.cert.pem"
    exit 1
fi

ca_path=$1
ca_pwd=${2:-}
if [ -z "$ca_pwd" ]; then
    # No built-in default password; prompt with hidden input when interactive.
    if [ -t 0 ]; then
        read -s -r -p "Enter CA private key password: " ca_pwd
        echo
    fi
fi
if [ -z "$ca_pwd" ]; then
    echo "Error: CA private key password required (argument 2); there is no default password" >&2
    exit 1
fi
revoke_cert=${3:-}
crl_reason=${4:-keyCompromise}

ca_key_file="${ca_path}/ca.key.pem"
ca_cert_file="${ca_path}/ca.pem"
crl_output_file="${ca_path}/ca.crl.pem"

# Check if CA files exist
if [ ! -f "$ca_key_file" ] || [ ! -f "$ca_cert_file" ]; then
    echo "Error: CA certificate or private key file not found"
    echo "CA key file: $ca_key_file"
    echo "CA cert file: $ca_cert_file"
    echo "Please generate CA certificate first using openssl_gen_ca.sh"
    exit 1
fi

# Prepare the CA database required by "openssl ca" (index.txt / crlnumber)
ca_db_dir="${ca_path}/ca_db"
if [ ! -d "$ca_db_dir" ]; then
    echo "Creating CA database directory: $ca_db_dir"
    mkdir -p "$ca_db_dir"
    chmod 700 "$ca_db_dir"
fi
if [ ! -f "${ca_db_dir}/index.txt" ]; then
    touch "${ca_db_dir}/index.txt"
fi
if [ ! -f "${ca_db_dir}/crlnumber" ]; then
    echo 1000 > "${ca_db_dir}/crlnumber"
fi

# Create a throwaway OpenSSL configuration for CRL generation (cleaned up on exit)
crl_conf_file=$(mktemp "${TMPDIR:-/tmp}/motor_crl_conf.XXXXXX")
# Cleanup must never turn a successful run into a failure: a missing temp file
# or a read-only TMPDIR would otherwise flip the exit status via the ERR trap.
trap 'rm -f "$crl_conf_file" 2>/dev/null || true' EXIT
cat > "$crl_conf_file" <<EOF
[ca]
default_ca = CA_default

[CA_default]
certificate = ${ca_cert_file}
private_key = ${ca_key_file}
database = ${ca_db_dir}/index.txt
crlnumber = ${ca_db_dir}/crlnumber
default_md = sha256
default_crl_days = 30
EOF


# Revoke a certificate (optional, idempotent: skip if already revoked)
if [ -n "$revoke_cert" ]; then
    if [ ! -f "$revoke_cert" ]; then
        echo "Error: Certificate to revoke not found: $revoke_cert"
        exit 1
    fi
    cert_serial=$(openssl x509 -in "$revoke_cert" -noout -serial | cut -d= -f2)
    # Only treat the serial as revoked when the index.txt row is in state "R"
    # (revoked). Column 1 is the row state (V=valid / R=revoked) and column 4
    # is the serial; matching column 4 alone would falsely skip a VALID cert
    # whose serial happens to appear in the database (security false negative).
    # Exact toupper() match guards against case differences in serials.
    if [ -n "$cert_serial" ] && [ -f "${ca_db_dir}/index.txt" ] \
        && awk -F'\t' -v s="$cert_serial" '$1 == "R" && toupper($4) == toupper(s) { found = 1 } END { exit !found }' "${ca_db_dir}/index.txt"; then
        echo "Certificate already revoked (serial $cert_serial), skipping revocation"
    else
        echo "Revoking certificate: $revoke_cert"
        openssl ca -config "$crl_conf_file" -revoke "$revoke_cert" -passin pass:"$ca_pwd" -crl_reason "$crl_reason"
    fi
fi
echo "Generating CRL..."
openssl ca -config "$crl_conf_file" -gencrl \
    -keyfile "$ca_key_file" -cert "$ca_cert_file" \
    -out "$crl_output_file" \
    -passin pass:"$ca_pwd"

# Set file permissions
chmod 644 "$crl_output_file"

echo "CRL generated successfully!"
echo "CRL file: $crl_output_file"
echo "Next update: 30 days from now (default_crl_days)"
if [ -n "$revoke_cert" ]; then
    echo "Revoked certificates in this CRL:"
    # awk prints the whole "Revoked Certificates" section, so every revoked
    # entry is listed (a fixed -A 2 window would hide entries beyond the
    # first when several certificates have been revoked).
    openssl crl -in "$crl_output_file" -noout -text \
        | awk '/Revoked Certificates:/{found=1} /Signature Algorithm:/{found=0} found' \
        || echo "  (none - revocation may have failed)"
fi
echo ""
echo "Verify CRL content: openssl crl -in $crl_output_file -noout -text"
