# MindIE Motor支持HTTPS加密通信

## 快速开始

按照以下步骤启用TLS加密通信：

> [!NOTE] 说明
>
> - 以下操作需要在**宿主机**上执行，因为`/mnt`目录通过hostPath方式挂载到容器中。
> - **在多节点集群环境中**，`/mnt`目录必须是**共享存储**（如NFS、CephFS等），确保所有节点都能访问相同的证书文件。
> - 如果使用本地存储，需要确保每个节点都执行以下步骤，或者使用共享存储方案。

1. 在宿主机上创建证书脚本目录。

   ```sh
   mkdir -p /mnt/cert_scripts # you can specific your cert scripts dir
   ```

2. 拷贝证书生成脚本到宿主机的/mnt/cert_scripts/目录。

   ```sh
   cp openssl_gen_ca.sh openssl_gen_cert.sh openssl_gen_client_cert.sh openssl_gen_crl.sh gen_all.sh /mnt/cert_scripts/ # path could be specific
   chmod +x /mnt/cert_scripts/*.sh
   ```

3. 在宿主机上生成CA证书。

   ```sh
   bash /mnt/cert_scripts/openssl_gen_ca.sh /mnt/cert_scripts/ca/ # path could be specific
   ```

4. 配置相关环境变量。

   在部署配置文件（如`env.json`）的`motor_common_env`中添加：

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

   **必需环境变量**：
   - `ENABLE_GEN_CERT`: 设置为`"true"`启用TLS证书自动生成

   **可选环境变量**（不配置则使用默认值）：
   - `CA_PATH`: CA证书所在路径（默认：`/mnt/cert_scripts/ca`）
   - `BASE_CERT_PATH`: 证书保存的基础路径（默认：`/usr/local/Ascend/Motor/conf/security`）
   - `CERT_NAMES`: 需要生成的证书名称列表（默认：`infer mgmt`）
     - `etcd`和`grpc`证书为可选，仅在启用ETCD相关功能（持久化或主备）且对ETCD有安全性要求时才需要配置
   - `GEN_CERT_SCRIPT`: 证书生成脚本路径（默认：`/mnt/cert_scripts/openssl_gen_cert.sh`）

5. 配置证书路径。

   在`user_config.json`中配置TLS证书路径，详情请参见 [配置证书](#配置证书)。

6. 启动服务，系统会自动生成所需证书。

## 详细说明

### 准备证书生成环境

**前提条件**：

- YAML配置中已通过hostPath方式挂载宿主机的`/mnt`目录到容器。
- 需要在宿主机上准备证书生成脚本和CA证书。

**在宿主机上执行**：

```sh
# 创建证书脚本目录
mkdir -p /mnt/cert_scripts

# 拷贝脚本（假设脚本在当前目录；gen_all.sh 一键生成时还需要 client/CRL/gen_all 三个脚本）
cp openssl_gen_ca.sh openssl_gen_cert.sh openssl_gen_client_cert.sh openssl_gen_crl.sh gen_all.sh /mnt/cert_scripts/
chmod +x /mnt/cert_scripts/*.sh

# 生成CA证书
bash /mnt/cert_scripts/openssl_gen_ca.sh /mnt/cert_scripts/ca/
```

### 生成服务端证书

通过`openssl_gen_cert.sh`生成服务端证书，将其拷贝到`/mnt/cert_scripts`目录下。

证书生成逻辑已集成到`common.sh`中，会自动根据环境变量`ENABLE_GEN_CERT`判断是否生成证书。

**配置ENABLE_GEN_CERT环境变量**

在部署配置文件（如`env.json`）中添加`ENABLE_GEN_CERT`环境变量：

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

>[!NOTE] 说明
>
>- 在`motor_common_env`中添加`"ENABLE_GEN_CERT": "true"`即可启用TLS证书自动生成。
>- 当`ENABLE_GEN_CERT`设置为`true`时，`common.sh`会在服务启动时自动调用证书生成函数。
>- 证书会生成到`/usr/local/Ascend/Motor/conf/security/`目录下。
>- 生成的证书包括：infer、mgmt、etcd、grpc四种类型。

**自定义证书路径配置（可选）**

如果需要自定义证书路径，可通过以下环境变量配置：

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

**环境变量说明：**

| 环境变量 | 说明 | 默认值 |
|---------|------|--------|
| `CA_PATH` | CA证书所在路径 | `/mnt/cert_scripts/ca` |
| `BASE_CERT_PATH` | 证书保存的基础路径 | `/usr/local/Ascend/Motor/conf/security` |
| `CERT_NAMES` | 需要生成的证书名称列表，空格分隔 | `infer mgmt` |
| `GEN_CERT_SCRIPT` | 证书生成脚本路径 | `/mnt/cert_scripts/openssl_gen_cert.sh` |

>[!NOTE] 说明
>`CERT_NAMES`默认只包含`infer`和`mgmt`证书。`etcd`和`grpc`证书为可选，仅在启用ETCD相关功能（持久化或主备）且对ETCD有安全性要求时才需要添加。

**使用场景：**

- 自定义CA证书存储位置。
- 修改证书生成目录。
- 调整需要生成的证书类型。
- 使用非标准路径的证书生成脚本。

**生成的文件：**
对于每个cert_name，会在`${BASE_CERT_PATH}/${cert_name}/`目录下生成：

- `cert.pem` - 服务器证书
- `cert.key.pem` - 加密的私钥
- `decrypt.cert.key.pem` - 未加密的私钥（用于配置中的key_file）
- `cert.conf` - OpenSSL配置文件

### 生成客户端证书（双向认证）

通过`openssl_gen_client_cert.sh`生成客户端证书。客户端证书带`clientAuth`扩展用途（Extended Key Usage），用于服务端验证客户端身份。

> [!NOTE] 注意
> **当前版本服务端不会强制要求客户端证书**（见下文"已知限制"的`CERT_NONE`说明）：客户端证书链路与校验材料已具备，但强制开关未启用。双向认证中当前实际生效的是"Motor 作为客户端"方向（Motor 出示本证书向服务端证明身份）。

```bash
# 在宿主机上执行
mkdir -p /mnt/cert_scripts
bash /mnt/cert_scripts/openssl_gen_client_cert.sh /mnt/cert_scripts/ca /mnt/cert_scripts/client/cert '<ca_password>' '<cert_password>' motor-client
```

**参数说明：**

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `<ca_path>` | CA证书所在路径（先执行`openssl_gen_ca.sh`） | 必填 |
| `<cert_path>` | 客户端证书保存路径（目录会自动创建） | 必填 |
| `[ca_password]` | CA私钥密码 | 无默认值（不传时交互终端隐藏输入，非交互环境报错退出） |
| `[cert_password]` | 客户端私钥密码 | 无默认值（同上） |
| `[client_cn]` | 客户端证书CN（仅允许字母/数字/空格/`.`/`-`/`_`，最长64字符；写死值会写入openssl配置文件，放宽字符可能注入额外配置项） | `motor-client` |

> [!WARNING] 安全提示
> 示例中`<ca_password>`等为占位符，**必须替换为强口令**；脚本**不内置任何默认口令**，不传口令时交互终端会隐藏输入提示，非交互环境（如 CI）直接报错退出，避免用弱口令静默保护私钥。脚本以 openssl 命令行口令参数明文传递口令，会出现在进程列表与 shell 历史中，敏感环境请改用密钥文件方式并自行加固。脚本内部已设置 `umask 077`，私钥生成后即时收敛为 `600` 权限。

**生成的文件：**

- `client.cert.pem` - 客户端证书
- `client.cert.key.pem` - 加密的客户端私钥
- `client.decrypt.cert.key.pem` - 未加密的客户端私钥
- `client.cert.conf` - OpenSSL配置文件

### 一键生成全部证书

通过`gen_all.sh`一次生成CA、服务端证书、客户端证书和CRL：

```bash
bash /mnt/cert_scripts/gen_all.sh /mnt/cert_scripts '<ca_password>' '<server_cert_password>' '<client_cert_password>'
```

重跑时如目标文件已存在，交互终端会提示确认；非交互环境（如 CI）默认拒绝覆盖，设置 `GEN_ALL_ASSUME_YES=1` 可跳过确认直接覆盖。任一步骤失败时脚本会打印失败的阶段名与行号。

输出目录结构：

```
/mnt/cert_scripts/
├── ca/                    # CA私钥、证书、CRL、CA数据库
├── server/cert/           # 服务端证书
└── client/cert/           # 客户端证书
```

### 生成证书吊销列表（CRL）

通过`openssl_gen_crl.sh`生成CRL，可选择同时吊销指定证书：

```bash
# 仅生成空CRL
bash /mnt/cert_scripts/openssl_gen_crl.sh /mnt/cert_scripts/ca '<ca_password>'

# 吊销指定证书并更新CRL（幂等，重复执行同一证书会跳过吊销步骤；吊销原因可选，默认keyCompromise）
bash /mnt/cert_scripts/openssl_gen_crl.sh /mnt/cert_scripts/ca '<ca_password>' /mnt/cert_scripts/client/cert/client.cert.pem
```

生成的`ca.crl.pem`包含已吊销证书的序列号，可通过以下命令核对：

```bash
openssl crl -in /mnt/cert_scripts/ca/ca.crl.pem -noout -text
```

### 配置证书

在`user_config.json`中增加如下配置项，`enable`设置成`true`，同时证书路径要配置正确。

> [!NOTE] 说明
> 当前只支持解密的`key_file`与`passwd_file`；CRL 文件路径字段为`crl_file`（`TLSConfig` 的真实字段，未知字段会被`from_dict()`静默丢弃，请勿写成其他名称）。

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

**参数解释**：

- `infer_tls_config`和`mgmt_tls_config`：默认启用TLS加密通信。
- `etcd_tls_config`和`grpc_tls_config`：默认禁用，仅在启用ETCD相关功能（持久化或主备）且对ETCD有安全性要求时才需要启用。
- 如需启用etcd和grpc的TLS，需要：
  1. 在`env.json`中设置`CERT_NAMES`环境变量包含`etcd grpc`（如：`"CERT_NAMES": "infer mgmt etcd grpc"`）。
  2. 将对应的`enable_tls`设置为`true`。

### 启用双向认证（mTLS）

双向认证指通信双方都出示证书并互相校验：服务端校验客户端证书，客户端校验服务端证书。Motor的HTTP客户端在TLS配置中提供`cert_file`和`key_file`后即会出示客户端证书。

**使用curl验证双向认证：**

```bash
# /health 在 Obs 管理端口（默认 coordinator_obs_port=1027），不在推理端口
curl --cacert /mnt/cert_scripts/ca/ca.pem \
     --cert /mnt/cert_scripts/client/cert/client.cert.pem \
     --key /mnt/cert_scripts/client/cert/client.decrypt.cert.key.pem \
     https://<coordinator_host>:<coordinator_obs_port>/health
```

**验证服务端强制校验客户端证书（可选，用于演示双向认证效果）：**

服务端`verify_mode`当前为`CERT_NONE`，Motor 自身不会强制客户端出示证书；如需直观验证客户端证书链路可用 OpenSSL 测试服务端模拟强制校验：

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

握手成功（输出含`Verify return code: 0 (ok)`）即证明客户端证书与链路有效。

**配置证书吊销列表：**

在`user_config.json`对应组件的TLS配置中填写CRL文件路径。注意字段名因配置路径而异：

- Coordinator组件（`TLSConfig`，即上文示例中的`motor_deploy_config.tls_config`各配置节）：字段名为`crl_file`
- 仓库内不存在名为`tls_crl`的用户配置字段（`TLS_CRL`仅出现在无生产调用方的`construct_cert_context`工具函数中）；如需配置CRL，一律使用`crl_file`

**当前版本已知限制（重要）：**

- 服务端SSL上下文（`PROTOCOL_TLS_SERVER`）已加载CA证书，但`verify_mode`保持默认值`CERT_NONE`，即**服务端当前不会强制要求客户端出示证书**；客户端证书校验材料已具备，强制开关待后续版本启用。
- CRL在TLS上下文创建时仅做签名合法性校验（**不校验证书有效期与CRL有效期**，`validate_revoke_list`当前无生产调用方），**尚未挂接到握手阶段的吊销检查**（`VERIFY_CRL_CHECK_CHAIN`）。
- 因此，吊销客户端证书后，已配置的CRL不会使现有握手失败；生产环境如需严格吊销控制，请在接入层（如LB/网关）执行。

## 注意事项

- **重要**：证书生成脚本和CA证书必须在**宿主机**的`/mnt/cert_scripts/`目录中准备
- **多节点集群**：在多节点环境中，`/mnt`目录必须使用共享存储（如NFS、CephFS等），确保所有节点都能访问相同的证书文件
- **单节点或本地存储**：如果使用本地存储，需要在每个节点上重复执行证书准备工作
- **自定义路径**：可通过环境变量`CA_PATH`、`BASE_CERT_PATH`、`CERT_NAMES`、`GEN_CERT_SCRIPT`自定义证书路径
- YAML配置中通过hostPath方式挂载宿主机的`/mnt`目录，容器内可访问`/mnt/cert_scripts/`
- 证书生成应在服务启动之前完成，确保服务启动时证书文件已存在
- 如果证书已存在，脚本会提示是否覆盖，可根据实际需求选择
- 证书路径和名称需要与`user_config.json`中的配置保持一致
- 证书生成逻辑已集成到`common.sh`中，无需手动修改`boot.sh`
- 如果启动时报错找不到脚本或证书，请检查宿主机的`/mnt/cert_scripts/`目录是否正确配置，或检查环境变量配置
- **私钥文件权限**：脚本已自动将私钥设为`600`，证书与CRL设为`644`；请勿放宽权限
- **生成物不入库**：证书、私钥、CRL等生成物不应提交到代码仓库，`.gitignore`中应排除证书目录
- **CRL有效期**：CRL默认有效期30天（`default_crl_days`），需定期重新生成，否则对端校验CRL时会因过期而失败
