# Docker-Only Controller / Coordinator Active/Standby Deployment

When an all-in-one machine is deployed with Docker-only, the active and standby instances of the Controller and Coordinator can be placed on different physical nodes, so that the control plane is taken over by the standby instance after a specific instance or node fails. This document guides you in deploying this control plane and verifying the recovery of internal calls and inference services.

Fill in the IPs of each Controller and Coordinator replica in the configuration file and enable the active/standby feature. After the primary instance fails, the standby instance takes over automatically, and internal Motor components switch the access address automatically, without the need to manually specify a new primary instance.

The deployment script does not automatically create a second replica; you need to start two Controllers and two Coordinators separately. The external inference client is responsible for selecting a business-ready Coordinator and updating the address after a switchover; Motor does not provide a unified external inference entry point. Control-plane active/standby does not include model weight replication, engine takeover on a faulty node, or active/standby capabilities for other supporting services.

This document uses two physical machines to deploy the control plane as an example: first fill in the instance IPs and ETCD connection information in `user_config.json`, and then run the deployment commands on the two hosts to create and start the containers. The ETCD service must be prepared in advance; whether to enable TLS depends on the environment.

For passing candidate IPs via the command line, see [Section 6](#alternatives). For K8s deployment, use the [Active/Standby Switchover Feature Guide](../../features/fault_tolerance/standby.md).

## 1. Preparing Resources and Addresses

First, complete the image, complete model configuration, weight, and network preparation according to [Docker PD Aggregation](host/pd_aggregation_deployment.md) or [Docker PD Disaggregation](host/pd_disaggregation_deployment.md). This document adds the active/standby feature on top of those configurations; ETCD is provided by the environment, and the deployer does not create the cluster.

```mermaid
flowchart TB
    subgraph Control["Control plane: two nodes each starting two containers"]
        A["Node A · 192.0.2.11<br/>Controller A + Coordinator A"]
        B["Node B · 192.0.2.12<br/>Controller B + Coordinator B"]
    end
    E["Same ETCD cluster<br/>192.0.2.21 / .22 / .23"]
    N["Engine node · 192.0.2.13<br/>NodeManager + inference engine"]
    A & B -. Leader election and persistence .-> E
    N -->|Registration and heartbeat: access the current primary Controller| Control
```

The addresses in the figure are for demonstration only; the engine, ETCD, and the Motor control plane are not required to exclusively occupy physical nodes and can be deployed on the same node depending on resources. To cope with physical node failures, the active and standby replicas of the same component should be deployed on different physical nodes.

| Object | Example Address | Ports and Requirements |
| --- | --- | --- |
| Controller replica | `192.0.2.11`, `192.0.2.12` | API `2026`, observation `2027`; the API port is used for registration, heartbeats, and `/readiness` |
| Coordinator replica | `192.0.2.11`, `192.0.2.12` | Inference `1025`, management `1026`, observation `1027`; internal probing uses the management port |
| ETCD member | `192.0.2.21`, `192.0.2.22`, `192.0.2.23` | Client port `32379`; they belong to the same healthy cluster, and the protocol and certificates are confirmed by the provider |
| Engine node | `192.0.2.13` | Follow the model reference configuration; it can access the control-plane candidates, and the control plane can access its NodeManager and engine |

All example IPs must be replaced. Multiple containers use the host network, and the candidates should be filled with host IPs reachable by the caller. Replicas of the same component use the same ports; when the Controller and Coordinator are on the same machine, their ports must be staggered, as shown in the table above.

## 2. Preparing and Distributing the Configuration

### 2.1 Adding Active/Standby Configuration to the Existing Configuration

In the `user_config.json` of the complete model configuration, merge the following snippet field by field. Keep the original image, model, instance count, engine parameters, and `env.json`; do not replace the whole file or the whole `motor_deploy_config` with the snippet. You can also obtain the same snippet from the [feature example](../../../../../examples/features/ha_probe_discovery/user_config.json).

In this example, the candidate IPs of the Controller and Coordinator are filled in the JSON, so the same target address is no longer repeated through startup parameters. The Controller and Coordinator need ETCD configuration when active/standby or ETCD persistence is enabled; the candidate probing of the NodeManager does not need to connect to ETCD.

K8s deployments usually access ETCD through a Service domain name; this example uses `etcd_hosts` to fill in the static IP list of ETCD provided by the environment. The example does not enable ETCD TLS, so no certificate or private key is required; if the environment has TLS enabled, add the configuration according to Section 3. Non-active/standby deployments that do not use ETCD do not need to configure this certificate information either.

The following lists the fields that require attention in the configuration snippet. The component configurations in the table are filled under `motor_controller_config` and `motor_coordinator_config` respectively; the JSON is kept comment-free for easy copying.

| Configuration Item | Meaning and Filling Requirements |
| --- | --- |
| `motor_deploy_config.service_discovery_config.probe_ips` | For `controller` and `coordinator`, fill in the reachable host IPs of all replicas of the corresponding component respectively; there is no need to specify which is the primary instance |
| Component `standby_config.enable_master_standby` | Set to `true` to enable the active/standby feature; only filling in the IP list does not enable active/standby |
| `etcd_config.etcd_hosts`, `etcd_port` of the Controller and Coordinator | When active/standby or ETCD persistence is enabled, fill in the ETCD address list and client port provided by the environment; the active and standby replicas of the same component connect to the same cluster |
| `motor_deploy_config.tls_config.etcd_tls_config.enable_tls` | Consistent with the ETCD server protocol; set to `false` when TLS is not enabled, and no certificate configuration is required |
| Component `api_config` | Specifies the management, inference, and observation ports; see Section 1 for the specific purpose. Replicas of the same component use the same ports, and all callers fill in the same values |
| Component `port_allocator_config.enable` | Set to `false` in this example to disable automatic port allocation and use the ports specified in the configuration |
| Component `etcd_config.enable_etcd_persistence` | Set to `true` to enable ETCD persistence; it is also enabled automatically when active/standby is enabled |

```json
{
  "motor_deploy_config": {
    "service_discovery_config": {
      "probe_ips": {
        "controller": ["192.0.2.11", "192.0.2.12"],
        "coordinator": ["192.0.2.11", "192.0.2.12"]
      }
    },
    "tls_config": {
      "etcd_tls_config": {
        "enable_tls": false
      }
    }
  },
  "motor_controller_config": {
    "api_config": {
      "controller_api_port": 2026,
      "observability_api_port": 2027
    },
    "port_allocator_config": {"enable": false},
    "standby_config": {"enable_master_standby": true},
    "etcd_config": {
      "etcd_hosts": ["192.0.2.21", "192.0.2.22", "192.0.2.23"],
      "etcd_port": 32379,
      "enable_etcd_persistence": true
    }
  },
  "motor_coordinator_config": {
    "api_config": {
      "coordinator_api_infer_port": 1025,
      "coordinator_api_mgmt_port": 1026,
      "coordinator_obs_port": 1027
    },
    "port_allocator_config": {"enable": false},
    "standby_config": {"enable_master_standby": true},
    "etcd_config": {
      "etcd_hosts": ["192.0.2.21", "192.0.2.22", "192.0.2.23"],
      "etcd_port": 32379,
      "enable_etcd_persistence": true
    }
  }
}
```

If the original configuration uses the old `etcd_host` field, replace it with `etcd_hosts`; for the compatibility rules between the old and new fields, see [Configuration Reference](../../configuration/config_reference.md#etcd-addresses).

Replicas in the same leader-election group keep the same ETCD cluster, `standby_config.master_lock_key`, and leader-election key environment prefix. When using the standard management role commands below, do not pass `--instance-name`, and do not modify `JOB_NAME` or `POD_NAMESPACE` to distinguish replicas; just use different container names to distinguish them.

### 2.2 Distributing to Each Node

Prepare your own `/home/examples` deployment copy on each node, and place the complete `user_config.json` and `env.json` in `/home/examples/config/`. In this example, the feature snippet above is merged into the local configuration of the three nodes.

| Item | Control Plane A, B | Engine Node |
| --- | --- | --- |
| Local configuration files | `user_config.json`, `env.json` | `user_config.json`, `env.json` |
| Candidate IPs and target ports | Use the members and ports of the same service set | Keep them the same; the NodeManager needs them to find the primary Controller |
| Active/standby and ETCD configuration | Keep the configuration of the two replicas consistent | The snippet can be kept, but the NodeManager's candidate probing does not need to connect to ETCD |
| ETCD certificates (only when TLS is enabled) | Mount to each Controller and Coordinator container | When only NodeManager and the engine run, no ETCD certificate mount is needed |
| Local IP, NIC, devices, and engine parameters | Set per the local machine and the running role | Set per the local machine model reference configuration; the whole JSON is not required to be identical to the control plane |

The target ports are read from `motor_controller_config.api_config` and `motor_coordinator_config.api_config` in the caller's local JSON, not from the files of other containers. The snippet has explicitly filled in the required ports and disabled automatic port allocation; all callers and the server must stay consistent. The TLS/authentication of the management API must also be consistent and is configured separately from ETCD TLS.

If the base configuration explicitly sets `controller_api_host` or `coordinator_api_host`, modify it according to the node where the instance resides, or delete it to use the default listening address corresponding to `--pod-ip`. After modifying static candidates, ports, or ETCD addresses, restart the affected processes.

## 3. Enabling ETCD TLS as Needed<a id="etcd-mtls"></a>

**When ETCD TLS is not enabled, keep `etcd_tls_config.enable_tls: false`; there is no need to configure or mount certificates or private keys, and you can proceed directly to Section 4.** In this case, there is also no need to fill in `etcd_tls_server_name`. The Motor switch must match the server protocol and does not change the ETCD server settings.

When mutual TLS is required, update `motor_deploy_config.tls_config.etcd_tls_config` to:

```json
{
  "enable_tls": true,
  "ca_file": "/data/motor/etcd-tls/ca.crt",
  "cert_file": "/data/motor/etcd-tls/client.crt",
  "key_file": "/data/motor/etcd-tls/client.key"
}
```

Also add `"etcd_tls_server_name": "motor-etcd.internal"` to `motor_controller_config.etcd_config` and `motor_coordinator_config.etcd_config` respectively, and replace it with the actual certificate identity. Motor verifies the ETCD server identity, and ETCD verifies the Motor client identity. Confirm the following information with the ETCD provider before deployment:

| Required Information or File | Requirement and Purpose |
| --- | --- |
| Client IP, port, and protocol | Consistent with `etcd_hosts` and `etcd_port`; the client interface uses HTTPS and verifies the client certificate |
| Common server identity | The server certificates of all members contain the same DNS SAN, `motor-etcd.internal` in this example, filled into `etcd_tls_server_name` of the two components |
| `ca.crt` | A CA that can verify the server certificates of all members |
| `client.crt` | The Motor client certificate trusted by ETCD, containing the required certificate chain |
| `client.key` | The passphrase-free PEM private key matching the client certificate; the ETCD client does not use `passwd_file` for decryption |

Motor still connects directly to the IP; the common SAN is used only for certificate identity verification, and no DNS resolution or ETCD member name change is required. Each member can use independent certificates and private keys. The deploying party only receives the client files above, not the CA private key or the ETCD server private key.

Prepare `/data/motor/etcd-tls/` on the two control-plane nodes A and B respectively, place the three client files above into the directory, and restrict the access permissions of the host directory and the private key. Confirm that the `/data` directory exists on each node. The configuration paths above are the same on the host and inside the container.

The host one-click deployment used in this document mounts `/data` to the same path in the control-plane container, so there is no need to modify the deployment script or configure an additional mount. The deployer does not issue certificates; prepare the certificates and private key before starting the service.

## 4. Starting the Service

The following commands run on the host using JSON candidates. Replace the local NIC name to ensure it corresponds to `--pod-ip`. The commands run in the foreground; use a separate terminal or an existing process-management method for each container.

Run the following commands on node A (`192.0.2.11`):

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-controller-a --role controller \
  --pod-ip 192.0.2.11 --nic-name "<node A NIC>"
```

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-coordinator-a --role coordinator \
  --pod-ip 192.0.2.11 --nic-name "<node A NIC>"
```

Run the following commands on node B (`192.0.2.12`):

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-controller-b --role controller \
  --pod-ip 192.0.2.12 --nic-name "<node B NIC>"
```

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-coordinator-b --role coordinator \
  --pod-ip 192.0.2.12 --nic-name "<node B NIC>"
```

The active/standby roles are determined by the leader election result. Only when ETCD TLS is enabled, after the containers are created, check the certificate binding and readability on the corresponding host; take A's Controller as an example, and check the other three management containers the same way:

```bash
docker inspect motor-controller-a --format '{{json .Mounts}}'
docker exec motor-controller-a sh -c \
  'test -r /data/motor/etcd-tls/ca.crt && test -r /data/motor/etcd-tls/client.crt && test -r /data/motor/etcd-tls/client.key && echo "TLS files readable"'
```

You should see a mount from `/data` to `/data`, usually with `RW=true`, and the file check outputs `TLS files readable`; this only confirms the mount and readability, and does not replace TLS connection verification.

Then start the engine. The command in this example corresponds to the aggregation instance `u0`, whose card count, instance count, and engine parameters must be consistent with the complete aggregation configuration prepared in Section 1:

```bash
# Run on engine node 192.0.2.13
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-u0 --role union --instance-name u0 \
  --pod-ip 192.0.2.13 --nic-name "<engine node NIC>"
```

For PD disaggregation, use the original `prefill` and `decode` roles and instance names. When enabling capabilities such as KV pooling and Render, still prepare the supporting services according to their deployment guides.

## 5. Verifying Startup and Active/Standby Switchover

### 5.1 Confirming Active/Standby and Actual Inference

Run the following commands from a node reachable by the caller. The example uses HTTP; when the management or inference API has TLS/authentication enabled, use the actual HTTPS address, certificates, and request headers. The ETCD TLS switch does not determine the protocol of these APIs.

```bash
curl --max-time 3 -i http://192.0.2.11:2026/readiness
curl --max-time 3 -i http://192.0.2.12:2026/readiness
curl --max-time 3 -i http://192.0.2.11:1026/readiness
curl --max-time 3 -i http://192.0.2.12:1026/readiness
```

| Check Item | Expected Result After Stabilization |
| --- | --- |
| Controller | One active and one standby; the primary API `/readiness` returns 200, and the standby returns non-200 |
| Coordinator | One active and one standby; the primary instance that provides inference normally returns HTTP 200 with `ready=true`, and the standby instance returns HTTP 503; see the table below for specific statuses |
| NodeManager | Has registered with the primary Controller and continuously sends valid heartbeats; for log location, see [Log and Diagnostic Directory](../../maintenance/log_directory.md) |

When active/standby is enabled, the status meaning of the Coordinator management interface `/readiness` is as follows:

| Coordinator Status | `/readiness` Expectation | Inference Caller Handling |
| --- | --- | --- |
| Primary instance, inference resources ready | HTTP 200, body `ready=true` | Can be used as an inference target, and verify actual requests |
| Primary instance, inference resources not ready yet | HTTP 200, body `ready=false` | Not used as an inference target for now |
| Standby instance | HTTP 503 | Not used as an inference target |

Select the Coordinator with HTTP 200 and `ready=true`, fill its IP into the command below, and use the actual service model name as the model name. Confirm that normal inference content is returned:

```bash
ACTIVE_COORDINATOR_IP="<currently business-ready Coordinator_IP>"
curl --max-time 60 "http://${ACTIVE_COORDINATOR_IP}:1025/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"<service model name>","messages":[{"role":"user","content":"Hello"}],"max_tokens":32}'
```

### 5.2 Verifying the Switchover of the Two Components Separately

In a verification environment where interruption is allowed, stop only one container of the current primary component at a time, while the other component and the engine keep running. First record the active/standby IPs identified in Section 5.1; do not assume A is always the primary.

```bash
# Run on the host where the current primary component resides; fill in only the container name for this verification
TARGET_CONTAINER="<current primary Controller or Coordinator container name>"
docker stop --time 10 "$TARGET_CONTAINER"
```

Repeat the probe and inference checks of Section 5.1 and judge according to the table below. Execute the two cases separately; after each case ends, restore the container and confirm the baseline is normal before testing the other component.

| Stopped Object | Result That Must Be Observed |
| --- | --- |
| Primary Controller | The original standby Controller returns 200; subsequent NodeManager registration/heartbeats switch to the new primary and succeed; actual inference is normal. Inference may always succeed, so you cannot judge that the Controller has taken over based solely on inference success |
| Primary Coordinator | The original standby Coordinator returns 200 with `ready=true`; after updating the IP in the inference command to the new primary, requests succeed. During this period, there may briefly be no available target or requests may fail |

Requests may fail during active/standby switchover. Internal Motor components switch the access address automatically; the external inference client must update the Coordinator address itself. Existing requests are not migrated to the new primary, and failed requests are handled according to the client's own policy.

### 5.3 Restoring the Original Instance

For the containers created by the host one-click commands in Section 4, restore the same container on the original host; the command re-executes its startup entry point and attaches the terminal:

```bash
docker start -ai "$TARGET_CONTAINER"
```

After restoration, check the active/standby status and actual inference of the two components again; the restored instance is expected to run as the standby. The state synchronization of the restored instance may take some time, during which the current primary instance should continue to provide inference services.

## 6. Configuring Candidate IPs via the Command Line<a id="alternatives"></a>

When using the CLI, delete the candidate list of the corresponding target in the JSON and add the following parameters to the startup commands in Section 4. The ports are still read from the local JSON:

```text
--controller-probe-ips 192.0.2.11,192.0.2.12
--coordinator-probe-ips 192.0.2.11,192.0.2.12
```

For the same target, the JSON candidates, CLI candidates, and the old fixed IP parameters (`--controller-ip`/`--coordinator-ip`) can only use one of the three; even if the values are the same, they must not be provided repeatedly. The two targets can separately choose a fixed address or candidate probing. `--pod-ip` is the local identity and must still be filled in.

The CLI candidates are written into the generated configuration copy and do not modify the input JSON. `--show-commands` only supports JSON candidates and cannot be combined with CLI candidates; it also does not generate a second set of control-plane replicas according to the active/standby switch.

For field default values and validation rules, see [Configuration Reference](../../configuration/config_reference.md#service-discovery-config).
