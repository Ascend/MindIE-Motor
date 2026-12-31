# MindIE Motor Supports HTTPS Encrypted Communication

## Quick Start

Follow these steps to enable TLS encrypted communication:

> [!NOTE] Note
>
> - The following operations must be performed on the **host**, because the `/mnt` directory is mounted into the containers through hostPath.
> - **In a multi-node cluster environment**, the `/mnt` directory must be **shared storage** (such as NFS or CephFS), ensuring all nodes can access the same certificate files.
> - With local storage, these steps must be performed on every node, or use a shared storage solution.

1. Create the certificate script directory on the host.

   ```sh
   mkdir -p /mnt/cert_scripts # you can specific your cert scripts dir
   ```

2. Copy the certificate generation scripts to the host's /mnt/cert_scripts/ directory.

   ```sh
   cp openssl_gen_ca.sh openssl_gen_cert.sh openssl_gen_client_cert.sh openssl_gen_crl.sh gen_all.sh /mnt/cert_scripts/ # path could be specific
   chmod +x /mnt/cert_scripts/*.sh
   ```

3. Generate the CA certificate on the host.

   ```sh
   bash /mnt/cert_scripts/openssl_gen_ca.sh /mnt/cert_scripts/ca/ # path could be specific
   ```

4. Configure the related environment variables.

   Add to `motor_common_env` of the deployment configuration file (such as `env.json`):

   ```json
   {
     "version": "2.0.0",
     "motor_common_env": {
       ...,
       "ENABLE_GEN_CERT": "true"
     },
     ...
   }
   ```

   **Required environment variables**:
   - `ENABLE_GEN_CERT`: set to `"true"` to enable automatic TLS certificate generation

   **Optional environment variables** (defaults apply when not configured):
   - `CA_PATH`: the path of the CA certificate (default: `/mnt/cert_scripts/ca`)
   - `BASE_CERT_PATH`: the base path where certificates are saved (default: `/usr/local/Ascend/Motor/conf/security`)
   - `CERT_NAMES`: the list of certificate names to generate (default: `infer mgmt`)
     - The `etcd` and `grpc` certificates are optional, needed only when ETCD-related features (persistence or active/standby) are enabled and ETCD has security requirements
   - `GEN_CERT_SCRIPT`: the certificate generation script path (default: `/mnt/cert_scripts/openssl_gen_cert.sh`)

5. Configure the certificate paths.

   Configure the TLS certificate paths in `user_config.json`; for details, see [Configure Certificates](#configure-certificates).

6. Start the service, and the required certificates are generated automatically.

## Details

### Prepare the Certificate Generation Environment

**Prerequisites**:

- The YAML configuration mounts the host's `/mnt` directory into the containers through hostPath.
- The certificate generation scripts and the CA certificate must be prepared on the host.

**On the host**:

```sh
# Create the certificate script directory
mkdir -p /mnt/cert_scripts

# Copy the scripts (assuming the scripts are in the current directory; one-click generation with gen_all.sh also needs the client/CRL/gen_all scripts)
cp openssl_gen_ca.sh openssl_gen_cert.sh openssl_gen_client_cert.sh openssl_gen_crl.sh gen_all.sh /mnt/cert_scripts/
chmod +x /mnt/cert_scripts/*.sh

# Generate the CA certificate
bash /mnt/cert_scripts/openssl_gen_ca.sh /mnt/cert_scripts/ca/
```

### Generate the Server Certificates

Generate the server certificates with `openssl_gen_cert.sh`, copied to the `/mnt/cert_scripts` directory.

The certificate generation logic is integrated into `common.sh`, which decides automatically whether to generate certificates from the `ENABLE_GEN_CERT` environment variable.

**Configure the ENABLE_GEN_CERT environment variable**

Add the `ENABLE_GEN_CERT` environment variable to the deployment configuration file (such as `env.json`):

```json
{
  "version": "2.0.0",
  "motor_common_env": {
    ...,
    "ENABLE_GEN_CERT": "true"
  },
  ...
}
```

>[!NOTE] Note
>
>- Adding `"ENABLE_GEN_CERT": "true"` to `motor_common_env` enables automatic TLS certificate generation.
>- When `ENABLE_GEN_CERT` is set to `true`, `common.sh` calls the certificate generation function automatically at service startup.
>- The certificates are generated into the `/usr/local/Ascend/Motor/conf/security/` directory.
>- The generated certificates are of four types: infer, mgmt, etcd, grpc.

**Custom certificate path configuration (optional)**

To customize the certificate paths, configure the following environment variables:

```json
{
  "version": "2.0.0",
  "motor_common_env": {
    ...,
    "ENABLE_GEN_CERT": "true",
    "CA_PATH": "/mnt/cert_scripts/ca",
    "BASE_CERT_PATH": "/usr/local/Ascend/Motor/conf/security",
    "CERT_NAMES": "infer mgmt",
    "GEN_CERT_SCRIPT": "/mnt/cert_scripts/openssl_gen_cert.sh"
  },
  ...
}
```

**Environment variable description:**

| Environment variable | Description | Default |
|---------|------|--------|
| `CA_PATH` | The path of the CA certificate | `/mnt/cert_scripts/ca` |
| `BASE_CERT_PATH` | The base path where certificates are saved | `/usr/local/Ascend/Motor/conf/security` |
| `CERT_NAMES` | The list of certificate names to generate, space-separated | `infer mgmt` |
| `GEN_CERT_SCRIPT` | The certificate generation script path | `/mnt/cert_scripts/openssl_gen_cert.sh` |

>[!NOTE] Note
`CERT_NAMES` contains only the `infer` and `mgmt` certificates by default. The `etcd` and `grpc` certificates are optional, needed only when ETCD-related features (persistence or active/standby) are enabled and ETCD has security requirements.

**Use cases:**

- Customizing the CA certificate storage location.
- Changing the certificate generation directory.
- Adjusting the certificate types to generate.
- Using a certificate generation script at a non-standard path.

**Generated files:**
For each cert_name, the following are generated under `${BASE_CERT_PATH}/${cert_name}/`:

- `cert.pem` - the server certificate
- `cert.key.pem` - the encrypted private key
- `decrypt.cert.key.pem` - the unencrypted private key (used as `key_file` in the configuration)
- `cert.conf` - the OpenSSL configuration file

### Generate Client Certificates (Mutual Authentication)

Generate the client certificates with `openssl_gen_client_cert.sh`. The client certificates carry the `clientAuth` extended key usage, used by the server to verify the client identity.

> [!NOTE] Note
> **The current server does not force client certificates** (see the `CERT_NONE` note in "Known limitations" below): the client certificate path and verification material are in place, but the enforcement switch is not enabled. The direction actually in effect in mutual authentication is currently "Motor as the client" (Motor presents this certificate to prove its identity to the server).

```bash
# Run on the host
mkdir -p /mnt/cert_scripts
bash /mnt/cert_scripts/openssl_gen_client_cert.sh /mnt/cert_scripts/ca /mnt/cert_scripts/client/cert '<*ca_password*>' '<*cert_password*>' motor-client
```

**Parameter description:**

| Parameter | Description | Default |
|------|------|--------|
| `<ca_path>` | The path of the CA certificate (run `openssl_gen_ca.sh` first) | Required |
| `<cert_path>` | The path where the client certificates are saved (the directory is created automatically) | Required |
| `[ca_password]` | The CA private key password | No default (hidden interactive input in the terminal; non-interactive environments exit with an error) |
| `[cert_password]` | The client private key password | No default (same as above) |
| `[client_cn]` | The client certificate CN (only letters/digits/spaces/`.`/`-`/`_`, max 64 characters; the hardcoded value is written into the openssl configuration file, and relaxed characters may inject extra configuration items) | `motor-client` |

> [!WARNING] Security note
> `<*ca_password*>` and similar in the example are placeholders and **must be replaced with strong passphrases**; the scripts **have no built-in default passwords**, the terminal prompts with hidden input when no password is given, and non-interactive environments (such as CI) exit with an error directly, preventing weak passwords from silently protecting private keys. The scripts pass passwords as plaintext openssl command-line arguments, which appear in the process list and shell history; in sensitive environments, use key files and harden them yourself. The scripts set `umask 077` internally, and the private keys are tightened to `600` permissions immediately after generation.

**Generated files:**

- `client.cert.pem` - the client certificate
- `client.cert.key.pem` - the encrypted client private key
- `client.decrypt.cert.key.pem` - the unencrypted client private key
- `client.cert.conf` - the OpenSSL configuration file

### One-Click Generation of All Certificates

Generate the CA, server certificates, client certificates, and CRL at once with `gen_all.sh`:

```bash
bash /mnt/cert_scripts/gen_all.sh /mnt/cert_scripts '<*ca_password*>' '<*server_cert_password*>' '<*client_cert_password*>'
```

When rerun with existing target files, the interactive terminal asks for confirmation; non-interactive environments (such as CI) refuse to overwrite by default, and setting `GEN_ALL_ASSUME_YES=1` skips the confirmation and overwrites directly. When any step fails, the script prints the failed stage name and line number.

Output directory structure:

```
/mnt/cert_scripts/
├── ca/                    # CA private key, certificate, CRL, CA database
├── server/cert/           # Server certificates
└── client/cert/           # Client certificates
```

### Generate a Certificate Revocation List (CRL)

Generate a CRL with `openssl_gen_crl.sh`, optionally revoking specified certificates at the same time:

```bash
# Generate an empty CRL only
bash /mnt/cert_scripts/openssl_gen_crl.sh /mnt/cert_scripts/ca '<*ca_password*>'

# Revoke a specified certificate and update the CRL (idempotent; rerunning on the same certificate skips the revocation step; the revocation reason is optional, default keyCompromise)
bash /mnt/cert_scripts/openssl_gen_crl.sh /mnt/cert_scripts/ca '<*ca_password*>' /mnt/cert_scripts/client/cert/client.cert.pem
```

The generated `ca.crl.pem` contains the serial numbers of the revoked certificates, which can be verified with:

```bash
openssl crl -in /mnt/cert_scripts/ca/ca.crl.pem -noout -text
```

### Configure Certificates

Add the following configuration items to `user_config.json`, set `enable` to `true`, and make sure the certificate paths are correct.

> [!NOTE] Note
> Only the decrypted `key_file` and `passwd_file` are supported currently; the CRL file path field is `crl_file` (the real field of `TLSConfig`; unknown fields are silently dropped by `from_dict()`, so do not use other names).

```json
{
  "motor_deploy_config": {
    "tls_config": {
      "infer_tls_config": {
        "enable_tls": true,
        "ca_file": "/usr/local/Ascend/Motor/conf/security/infer/ca.pem",
        "cert_file": "/usr/local/Ascend/Motor/conf/security/infer/cert.pem",
        "key_file": "/usr/local/Ascend/Motor/conf/security/infer/decrypt.cert.key.pem",
        "passwd_file": "",
        "crl_file": ""
      },
      "mgmt_tls_config": {
        "enable_tls": true,
        "ca_file": "/usr/local/Ascend/Motor/conf/security/mgmt/ca.pem",
        "cert_file": "/usr/local/Ascend/Motor/conf/security/mgmt/cert.pem",
        "key_file": "/usr/local/Ascend/Motor/conf/security/mgmt/decrypt.cert.key.pem",
        "passwd_file": "",
        "crl_file": ""
      },
      "etcd_tls_config": {
        "enable_tls": false,
        "ca_file": "/usr/local/Ascend/Motor/conf/security/etcd/ca.pem",
        "cert_file": "/usr/local/Ascend/Motor/conf/security/etcd/cert.pem",
        "key_file": "/usr/local/Ascend/Motor/conf/security/etcd/decrypt.cert.key.pem",
        "passwd_file": "",
        "crl_file": ""
      },
      "grpc_tls_config": {
        "enable_tls": false,
        "ca_file": "/usr/local/Ascend/Motor/conf/security/grpc/ca.pem",
        "cert_file": "/usr/local/Ascend/Motor/conf/security/grpc/cert.pem",
        "key_file": "/usr/local/Ascend/Motor/conf/security/grpc/decrypt.cert.key.pem",
        "passwd_file": "",
        "crl_file": ""
      }
    }
  }
}
```

**Parameter explanation**:

- `infer_tls_config` and `mgmt_tls_config`: TLS encrypted communication is enabled by default.
- `etcd_tls_config` and `grpc_tls_config`: disabled by default, needed only when ETCD-related features (persistence or active/standby) are enabled and ETCD has security requirements.
- To enable TLS for etcd and grpc:
  1. Set the `CERT_NAMES` environment variable in `env.json` to include `etcd grpc` (for example, `"CERT_NAMES": "infer mgmt etcd grpc"`).
  2. Set the corresponding `enable_tls` to `true`.

### Enable Mutual Authentication (mTLS)

Mutual authentication means both parties present certificates and verify each other: the server verifies the client certificate, and the client verifies the server certificate. Motor's HTTP client presents the client certificate once `cert_file` and `key_file` are provided in the TLS configuration.

**Verifying mutual authentication with curl:**

```bash
# /health is on the Obs management port (default coordinator_obs_port=1027), not the inference port
curl --cacert /mnt/cert_scripts/ca/ca.pem \
     --cert /mnt/cert_scripts/client/cert/client.cert.pem \
     --key /mnt/cert_scripts/client/cert/client.decrypt.cert.key.pem \
     https://<coordinator_host>:<coordinator_obs_port>/health
```

**Verifying the server-side enforcement of client certificates (optional, to demonstrate the mutual authentication effect):**

The server's `verify_mode` is currently `CERT_NONE`, and Motor itself does not force clients to present certificates; to verify the client certificate path visually, use an OpenSSL test server to simulate the enforcement:

```bash
openssl s_server -accept 8443 \
    -cert /mnt/cert_scripts/server/cert/cert.pem \
    -key /mnt/cert_scripts/server/cert/decrypt.cert.key.pem \
    -CAfile /mnt/cert_scripts/ca/ca.pem -Verify 2 &
sleep 1
echo | openssl s_client -connect 127.0.0.1:8443 \
    -CAfile /mnt/cert_scripts/ca/ca.pem \
    -cert /mnt/cert_scripts/client/cert/client.cert.pem \
    -key /mnt/cert_scripts/client/cert/client.decrypt.cert.key.pem | head -n 5
kill %1
```

A successful handshake (the output contains `Verify return code: 0 (ok)`) proves the client certificate and the path are valid.

**Configure the certificate revocation list:**

Fill in the CRL file path in the TLS configuration of the corresponding component in `user_config.json`. Note that the field name differs by configuration path:

- Coordinator component (`TLSConfig`, i.e. the configuration sections of `motor_deploy_config.tls_config` in the example above): the field name is `crl_file`
- No user configuration field named `tls_crl` exists in the repository (`TLS_CRL` appears only in the `construct_cert_context` utility function, which has no production callers); always use `crl_file` to configure a CRL

**Known limitations of the current version (important):**

- The server SSL context (`PROTOCOL_TLS_SERVER`) has loaded the CA certificate, but `verify_mode` keeps the default `CERT_NONE`, i.e. **the server does not currently force clients to present certificates**; the client certificate verification material is in place, and the enforcement switch awaits a later version.
- The CRL is validated only for signature legitimacy at TLS context creation (**the certificate and CRL validity periods are not checked**; `validate_revoke_list` has no production callers), and it is **not yet wired into the handshake-stage revocation check** (`VERIFY_CRL_CHECK_CHAIN`).
- Therefore, after revoking a client certificate, the configured CRL does not fail existing handshakes; for strict revocation control in production, enforce it at the access layer (such as LB/gateway).

## Precautions

- **Important**: the certificate generation scripts and the CA certificate must be prepared in the **host's** `/mnt/cert_scripts/` directory
- **Multi-node cluster**: in a multi-node environment, the `/mnt` directory must use shared storage (such as NFS or CephFS), ensuring all nodes can access the same certificate files
- **Single node or local storage**: with local storage, the certificate preparation must be repeated on every node
- **Custom paths**: the certificate paths can be customized with the environment variables `CA_PATH`, `BASE_CERT_PATH`, `CERT_NAMES`, and `GEN_CERT_SCRIPT`
- The YAML configuration mounts the host's `/mnt` directory through hostPath, and the containers can access `/mnt/cert_scripts/`
- Certificate generation must complete before the service starts, ensuring the certificate files exist at startup
- If a certificate already exists, the script asks whether to overwrite; choose per your needs
- The certificate paths and names must match the configuration in `user_config.json`
- The certificate generation logic is integrated into `common.sh`; no manual modification of `boot.sh` is needed
- If startup errors report missing scripts or certificates, check whether the host's `/mnt/cert_scripts/` directory is configured correctly, or check the environment variables
- **Private key file permissions**: the scripts set the private keys to `600` and the certificates and CRL to `644` automatically; do not relax them
- **Generated files are not committed**: certificates, private keys, CRLs, and other generated files must not be committed to the repository; the certificate directories should be excluded in `.gitignore`
- **CRL validity period**: the CRL is valid for 30 days by default (`default_crl_days`) and must be regenerated periodically, otherwise the peer fails the CRL verification as expired
