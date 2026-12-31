# Docker-only Controller / Coordinator Active/Standby Deployment

When an all-in-one machine uses Docker-only deployment, you can place the active and standby instances of the Controller and Coordinator on different physical nodes, so that the control plane is taken over by the standby instance after an instance or node failure. This document guides you through deploying this control plane and verifying the recovery of internal calls and inference services.

Fill in the IPs of the Controller and Coordinator replicas in the configuration file, and enable the active/standby function. After the primary instance fails, the standby instance automatically takes over, and the internal components of Motor automatically switch the access address, without manually specifying a new primary instance.

The deployment script does not automatically create the second replica. You need to start two Controllers and two Coordinators separately. The external inference client is responsible for selecting the service-ready Coordinator and updating the address after the switchover; Motor does not provide a unified external inference entry. Control-plane active/standby does not include model weight replication, engine takeover on a faulty node, or active/standby capabilities of other supporting services.

This document uses two physical machines to deploy the control plane as an example: first fill in the instance IPs and ETCD connection information in `user_config.json`, and then run the deployment commands on the two hosts respectively to create and start containers. The ETCD service must be prepared in advance; whether to enable TLS depends on the environment.

For the method of passing candidate IPs through the command line, see [Section 6](#alternatives). For K8s deployment, use the [Active/Standby Switchover Feature Guide](../../../../zh/user_guide/features/fault_tolerance/standby.md).

## 1. Preparing Resources and Addresses

First complete image, complete model configuration, weight, and network preparation according to [Docker PD Colocation](host/pd_aggregation_deployment.md) or [Docker PD Disaggregation](host/pd_disaggregation_deployment.md). This document adds the active/standby function to these configurations; ETCD is provided by the environment, and the deployer is not responsible for creating the cluster.

```mermaid
flowchart TB
    subgraph Control["Control plane: two containers started on each of the two nodes"]
        A["Node A · 192.0.2.11<br/>Controller A + Coordinator A"]
        B["Node B · 192.0.2.12<br/>Controller B + Coordinator B"]
    end
    E["Same ETCD cluster<br/>192.0.2.21 / .22 / .23"]
    N["Engine node · 192.0.2.13<br/>NodeManager + inference engine"]
    A & B -. leader election and persistence .-> E
    N -->|registration and heartbeat: access the current primary Controller| Control
```

The addresses in the figure are for demonstration only. The engine, ETCD, and Motor control plane are not required to exclusively occupy separate physical nodes; they can be deployed on the same nodes based on resources. To handle physical node failures, the active and standby replicas of the same component should be deployed on different physical nodes.

| Object | Example Address | Ports and Requirements |
| --- | --- | --- |
| Controller replica | `192.0.2.11`, `192.0.2.12` | API `2026`, observability `2027`; the API port is used for registration, heartbeat, and `/readiness` |
| Coordinator replica | `192.0.2.11`, `192.0.2.12` | Inference `1025`, management `1026`, observability `1027`; internal probing uses the management port |
| ETCD member | `192.0.2.21`, `192.0.2.22`, `192.0.2.23` | Client port `32379`; belongs to the same healthy cluster, and the protocol and certificates are confirmed by the provider |
| Engine node | `192.0.2.13` | Follows the model typical configuration; can access the control-plane candidates, and the control plane can access its NodeManager and engine |

All example IPs must be replaced. Multi-container deployment uses the host network, so fill in the host IP reachable by the caller for the candidates. Replicas of the same component use the same ports; when the Controller and Coordinator are on the same machine, the ports must be staggered, which has been done in the preceding table.

## 2. Preparing and Distributing Configurations

### 2.1 Adding the Active/Standby Configuration to the Existing Configuration

In the `user_config.json` of the complete model configuration, merge the following snippet by field. Keep the original images, model, number of instances, engine parameters, and `env.json`; do not replace the entire file or the entire `motor_deploy_config` with the snippet. You can also obtain the same snippet from the [feature example](../../../../../examples/features/ha_probe_discovery/user_config.json).

In this example, the candidate IPs of the Controller and Coordinator are filled in the JSON, instead of repeatedly entering the addresses of the same targets through startup parameters. When the Controller or Coordinator enables active/standby or ETCD persistence, ETCD must be configured; candidate probing of the NodeManager does not need to connect to ETCD.

K8s deployment usually accesses ETCD through a Service domain name; this example uses `etcd_hosts` to fill in the static IP list of the ETCD provided by the environment. The example does not enable ETCD TLS, so no certificate or private key is required; if TLS is enabled in the environment, supplement the configuration according to Section 3. Non-active/standby deployments that do not use ETCD do not need these certificate configurations either.

The fields of interest in the configuration snippet are listed below. The component configurations in the table are filled in `motor_controller_config` and `motor_coordinator_config` respectively; keep the JSON comment-free for easy copying.

| Configuration Item | Meaning and Requirements |
| --- | --- |
| `motor_deploy_config.service_discovery_config.probe_ips` | For `controller` and `coordinator`, fill in the reachable host IPs of all replicas of the corresponding component respectively; you do not need to specify which one is the primary instance |
| `standby_config.enable_master_standby` of a component | Set to `true` to enable the active/standby function; filling in only the IP list does not enable active/standby |
| `etcd_config.etcd_hosts` and `etcd_port` of the Controller and Coordinator | When active/standby or ETCD persistence is enabled, fill in the ETCD address list and client port provided by the environment; the active and standby replicas of the same component connect to the same cluster |
| `motor_deploy_config.tls_config.etcd_tls_config.enable_tls` | Consistent with the ETCD server protocol; set to `false` when TLS is not enabled, and no certificate configuration is required |
| `api_config` of a component | Specifies the management, inference, and observability ports; for their specific purposes, see Section 1; replicas of the same component use the same ports, and each caller fills them in consistently |
| `port_allocator_config.enable` of a component | Set to `false` in this example to disable automatic port allocation and use the ports specified in the configuration |
| `etcd_config.enable_etcd_persistence` of a component | Set to `true` to enable ETCD persistence; it is also automatically enabled when active/standby is enabled |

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

If the original configuration uses the old `etcd_host` field, replace it with `etcd_hosts`; for the compatibility rules between the old and new fields, see [Configuration Reference](../../../../zh/user_guide/configuration/config_reference.md#etcd-addresses).

Replicas of the same leader-election group keep the same ETCD cluster, `standby_config.master_lock_key`, and leader-election key environment prefix. When using the standard management-role commands below, do not pass `--instance-name`, and do not modify `JOB_NAME` or `POD_NAMESPACE` to distinguish replicas; use different container names to distinguish replicas.

### 2.2 Distributing to Each Node

Each node prepares its own `/home/examples` deployment copy, with the complete `user_config.json` and `env.json` placed in `/home/examples/config/`. This example merges the preceding feature snippet into the local configurations of the three nodes.

| Item | Control Plane A and B | Engine Node |
| --- | --- | --- |
| Local configuration files | `user_config.json`, `env.json` | `user_config.json`, `env.json` |
| Candidate IPs and target ports | Use the members and ports of the same set of services | Keep the same; the NodeManager needs them to find the primary Controller |
| Active/standby and ETCD configuration | The configurations of the two replicas remain consistent | The snippet can be kept, but candidate probing of the NodeManager does not need to connect to ETCD |
| ETCD certificates (only when TLS is enabled) | Mounted to each Controller and Coordinator container | When only the NodeManager and engine run, no ETCD certificate mounting is required |
| Local IP, NIC, devices, and engine parameters | Set based on the local machine and the roles run | Set based on the model typical configuration of the local machine; the entire JSON is not required to be the same as the control plane |

The target ports are read from `motor_controller_config.api_config` and `motor_coordinator_config.api_config` of the caller's local JSON, not from the files of other containers. The snippet has explicitly filled in the required ports and disabled automatic port allocation; each caller and server must keep them consistent. The TLS and authentication of the management API must also be consistent, and are configured separately from the ETCD TLS.

If the basic configuration explicitly sets `controller_api_host` or `coordinator_api_host`, modify it based on the node where the instance is located, or delete it to use the default listening address corresponding to `--pod-ip`. After static candidates, ports, or ETCD addresses are modified, the affected processes must be restarted.

## 3. Enabling ETCD TLS as Required<a id="etcd-mtls"></a>

**When ETCD TLS is not enabled, keep `etcd_tls_config.enable_tls: false`. No certificate or private key needs to be configured or mounted. Proceed directly to Section 4.** In this case, `etcd_tls_server_name` does not need to be filled in either. The Motor switch must match the server protocol and does not change the ETCD server settings.

When mutual TLS needs to be connected, update `motor_deploy_config.tls_config.etcd_tls_config` to:

```json
{
  "enable_tls": true,
  "ca_file": "/data/motor/etcd-tls/ca.crt",
  "cert_file": "/data/motor/etcd-tls/client.crt",
  "key_file": "/data/motor/etcd-tls/client.key"
}
```

And add `"etcd_tls_server_name": "motor-etcd.internal"` to `motor_controller_config.etcd_config` and `motor_coordinator_config.etcd_config` respectively, replacing it with the actual certificate identity. Motor verifies the ETCD server identity, and ETCD verifies the Motor client identity. Before deployment, confirm the following information with the ETCD provider:

| Required Information or File | Requirements and Purpose |
| --- | --- |
| Client IP, port, and protocol | Consistent with `etcd_hosts` and `etcd_port`; the client interface uses HTTPS and verifies the client certificate |
| Common server identity | The server certificates of all members contain the same DNS SAN, `motor-etcd.internal` in this example, which is filled in `etcd_tls_server_name` of both components |
| `ca.crt` | CA that can verify the server certificates of all members |
| `client.crt` | Motor client certificate trusted by ETCD, containing the required certificate chain |
| `client.key` | Passwordless PEM private key matching the client certificate; the ETCD client does not use `passwd_file` for decryption |

Motor still connects directly to the IPs. The common SAN is used only for certificate identity verification, and DNS resolution or modification of ETCD member names is not required. Each member can use an independent certificate and private key. The deployment side receives only the preceding client files, not the CA private key or ETCD server private key.

Prepare `/data/motor/etcd-tls/` on control-plane nodes A and B respectively, place the three preceding client files in the directory, and restrict the access permissions of the host directory and the private key. Confirm that the `/data` directory exists on each node. The preceding configuration paths are the same on the host and in the container.

The host one-click deployment used in this document mounts `/data` to the same path of the control-plane container, so the deployment script does not need to be modified and no additional mounting configuration is required. The deployer does not issue certificates; the certificates and private key must be prepared before the service is started.

## 4. Starting the Service

The following commands are run on the host using the JSON candidates. Replace the local NIC name and ensure it corresponds to `--pod-ip`. The commands run in the foreground, and each container uses an independent terminal or an existing process hosting method.

On node A (`192.0.2.11`), run the following commands respectively:

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-controller-a --role controller \
  --pod-ip 192.0.2.11 --nic-name "<*NIC of node A*>"
```

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-coordinator-a --role coordinator \
  --pod-ip 192.0.2.11 --nic-name "<*NIC of node A*>"
```

On node B (`192.0.2.12`), run the following commands respectively:

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-controller-b --role controller \
  --pod-ip 192.0.2.12 --nic-name "<*NIC of node B*>"
```

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-coordinator-b --role coordinator \
  --pod-ip 192.0.2.12 --nic-name "<*NIC of node B*>"
```

The active/standby roles are determined by the leader-election result. Only when ETCD TLS is enabled, after the containers are created, check the certificate binding and readability on the corresponding host; take the Controller of A as an example, and check the other three management containers in the same way:

```bash
docker inspect motor-controller-a --format '{{json .Mounts}}'
docker exec motor-controller-a sh -c \
  'test -r /data/motor/etcd-tls/ca.crt && test -r /data/motor/etcd-tls/client.crt && test -r /data/motor/etcd-tls/client.key && echo "TLS files readable"'
```

A mount from `/data` to `/data` is expected to be visible, usually with `RW=true`, and the file check outputs `TLS files readable`; this only confirms the mounting and readability, and does not replace TLS connection verification.

Then start the engine. The commands in this example correspond to colocation instance `u0`, whose number of cards, number of instances, and engine parameters must be consistent with the complete colocation configuration prepared in Section 1:

```bash
# Run on the engine node 192.0.2.13
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-u0 --role union --instance-name u0 \
  --pod-ip 192.0.2.13 --nic-name "<*NIC of the engine node*>"
```

PD disaggregation uses the original `prefill` and `decode` roles and instance names. When capabilities such as KV pooling and Render are enabled, prepare the supporting services according to their deployment guides.

## 5. Verifying Startup and Active/Standby Switchover

### 5.1 Confirming Active/Standby and Actual Inference

Run the following commands on a node reachable by the caller. The example uses HTTP; when TLS or authentication is enabled on the management or inference API, use the actual HTTPS address, certificates, and request headers. The ETCD TLS switch does not determine the protocol of these APIs.

```bash
curl --max-time 3 -i http://192.0.2.11:2026/readiness
curl --max-time 3 -i http://192.0.2.12:2026/readiness
curl --max-time 3 -i http://192.0.2.11:1026/readiness
curl --max-time 3 -i http://192.0.2.12:1026/readiness
```

| Check Item | Expected Result After Stabilization |
| --- | --- |
| Controller | One primary and one standby; the primary API `/readiness` returns 200, and the standby returns non-200 |
| Coordinator | One primary and one standby; the primary instance that normally provides inference returns HTTP 200 and `ready=true`, and the standby instance returns HTTP 503; for the specific status, see the table below |
| NodeManager | Registered with the primary Controller and continuously sending valid heartbeats; for log locating, see [Log and Diagnosis Directory](../../../../zh/user_guide/maintenance/log_directory.md) |

When active/standby is enabled, the status meaning of the Coordinator management interface `/readiness` is as follows:

| Coordinator Status | Expected `/readiness` | Handling by the Inference Caller |
| --- | --- | --- |
| Primary instance, inference resources ready | HTTP 200, body `ready=true` | Can be used as the inference target, and verify actual requests |
| Primary instance, inference resources not ready | HTTP 200, body `ready=false` | Not used as the inference target for now |
| Standby instance | HTTP 503 | Not used as the inference target |

Select the Coordinator with HTTP 200 and `ready=true`, fill its IP into the following command, and use the actual served model name for the model name. Confirm that normal inference content is returned:

```bash
ACTIVE_COORDINATOR_IP="<*IP of the currently service-ready Coordinator*>"
curl --max-time 60 "http://${ACTIVE_COORDINATOR_IP}:1025/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"<*served model name*>","messages":[{"role":"user","content":"Hello"}],"max_tokens":32}'
```

### 5.2 Verifying the Switchover of the Two Components Separately

In a verification environment where interruption is allowed, stop only one container of the current primary component at a time, and keep the other component and the engine running. First record the primary and standby IPs identified in Section 5.1; do not assume that A is always the primary.

```bash
# Run on the host where the current primary component is located, and fill in only the container name verified this time
TARGET_CONTAINER="<*container name of the current primary Controller or Coordinator*>"
docker stop --time 10 "$TARGET_CONTAINER"
```

Repeat the probes and inference checks in Section 5.1, and judge based on the following table. Perform the two cases separately, and after each one ends, first restore the container and confirm that the baseline is normal before testing the other component.

| Stopped Object | Result That Must Be Observed |
| --- | --- |
| Primary Controller | The original standby Controller returns 200; subsequent registration/heartbeats of the NodeManager are redirected to the new primary and succeed; actual inference is normal. Inference may always succeed, so the Controller takeover cannot be judged solely by inference success |
| Primary Coordinator | The original standby Coordinator returns 200 and `ready=true`; after the IP in the inference command is updated to the new primary, the request succeeds. During this period, there may briefly be no available target or failed requests |

Request failures may occur during active/standby switchover. The internal components of Motor automatically switch the access address, and the external inference client must update the Coordinator address by itself; existing requests are not migrated to the new primary, and failed requests are handled by the client's own policy.

### 5.3 Restoring the Original Instance

For containers created by the host one-click command in Section 4, restore the same container on the original host; the command re-runs its startup entry and attaches the terminal:

```bash
docker start -ai "$TARGET_CONTAINER"
```

After the restoration, check the active/standby status and actual inference of the two components again. The restored instance is expected to run as the standby. The status synchronization of the restored instance may take some time, during which the current primary instance should continue to provide inference services.

## 6. Configuring Candidate IPs Through the Command Line<a id="alternatives"></a>

When using the CLI, delete the candidate lists of the corresponding targets in the JSON, and add the following parameters to the startup commands in Section 4. The ports are still read from the local JSON:

```text
--controller-probe-ips 192.0.2.11,192.0.2.12
--coordinator-probe-ips 192.0.2.11,192.0.2.12
```

For the same target, the JSON candidates, CLI candidates, and the old fixed IP parameters (`--controller-ip`/`--coordinator-ip`) are mutually exclusive; only one can be selected, and they cannot be provided repeatedly even if the values are the same. The two targets can separately select fixed addresses or candidate probing. `--pod-ip` is the local identity and must still be filled in.

CLI candidates are written to the generated configuration copy and do not modify the input JSON. `--show-commands` supports only JSON candidates and cannot be combined with CLI candidates; it does not generate a second set of control-plane replicas based on the active/standby switch either.

For field default values and validation rules, see [Configuration Reference](../../../../zh/user_guide/configuration/config_reference.md#service-discovery-config).
