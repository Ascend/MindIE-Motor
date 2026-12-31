# Detailed Description of Deploying the MindIE Motor PD-Disaggregated Service on ModelArts

This document is the detailed description and reference of the [simplest deployment steps](./modelarts_role_discovery_pd_deployment.md), including the applicable scope, solution features, optional configurations, health checks, deployment verification, troubleshooting, and principle descriptions.

## 1. Applicable Scope

| Capability | Included |
| :--- | :--- |
| PD disaggregation (independent Prefill / Decode instances) | ✅ |
| KV pooling (independent `kv_store` unit) | ✅ |
| KV affinity scheduling (independent `kv_conductor` unit) | ✅ |
| Render tokenization service (independent `render` unit) | ✅ |
| Multi-machine large EP (a single instance spanning multiple Pods) | ✅ multi-Pod within a single replica |
| PD colocation (`union` role) | ✅ |

> [!IMPORTANT]
> **Configuration prerequisites** (when they are not met, `docker_deploy.py` exits directly with an error):
>
> 1. `motor_deploy_config` must explicitly fill in `image_name`, `hardware_type`, and `weight_mount_path`;
> 2. `motor_deploy_config.deploy_mode` cannot be `single_container`;
> 3. The configuration directory (the OBS `config/` in section 1.3 of the main document; the in-container mounting path can be customized and is specified by `--config_dir`, and `/mnt/obs/motor/config/` is used below) must contain both `user_config.json` and `env.json`;
> 4. When KV pooling is enabled, `kv_cache_store_config.backend` must be consistent with the `backend` of the engine `AscendStoreConnector`.

## 2. Solution Features

1. **No dependency on unit order**: peer addresses are obtained by "asking peers what roles they undertake", not derived from `group_id` or unit numbers. Adjusting the unit order or adding or deleting units on the page does not require changing the startup commands.
2. **No full rebuild needed after a peer restart**: units interconnect through fixed names in `/etc/hosts`. After a unit restarts and its Pod IP changes, other units can find it again simply by refreshing the hosts file.
3. **No modification to `docker_deploy.py`**: startup parameters are automatically supplemented by the discovery process and passed to `docker_deploy.py` as is.
4. **Zero extra components**: no dependency on CCE, SFS, or self-built DNS.

## 3. Optional Configurations

### 3.1 Multi-Instance Deployment (such as 2P2D)

ModelArts multi-role disaggregation currently supports multiple Prefill / Decode instances only by **adding inference units of the same role**, and does not yet support setting the number of replicas of a single Prefill / Decode unit to greater than 1. For 2P2D, add the `Prefill1` and `Decode1` units to the unit table in section 1.2 of the main document (8 units in total). Their specifications and startup commands are the same as those of the Prefill / Decode units (`--role prefill` and `--role decode` respectively), and each registers with the Controller using its own Pod IP; more instances are added as units in the same way. `p_instances_num` / `d_instances_num` in `user_config.json` is filled in based on the total number of instances (`2` for 2P2D). The merged Coordinator + Controller unit, `kv_store`, `kv_conductor`, and `render` still keep 1 unit each.

### 3.2 Deploying the Coordinator and Controller Separately (Optional)

By default, the two are merged in one unit (`--role coordinator,controller`) and share the unit IP. They can also be split into two independent units, Coordinator and Controller (7 units in total): the Coordinator unit uses `--role coordinator --required controller,kv_store,kv_conductor,render`, and the Controller unit uses `--role controller --required coordinator`; the `--required` of other units still writes `coordinator,controller` (the `kv_store` / `kv_conductor` units also need to list each other according to section 1.4 of the main document). After being split, each occupies one IP, and their ports do not conflict.

### 3.3 Trimming Units as Needed

PD disaggregation is mandatory, while pooling, affinity, and tokenization are optional. When trimming, handle three places at the same time: **the configuration switch, the units, and `--required` in the startup parameters**. If only the units are deleted without disabling the configuration, `docker_deploy.py` reports an error due to missing address parameters.

| Capability | Required Unit | Configuration Switch | How to Identify the Error |
| :--- | :--- | :--- | :--- |
| Render tokenization | `render` | `motor_coordinator_config.render_config.enable` | `--render-ip is required when Render is enabled` |
| KV pooling | `kv_store` | `kv_cache_store_config` non-empty, or `kv_connector == MultiConnector` | `--kv-store-ip is required.` |
| KV affinity | `kv_conductor` | `kv_conductor_config.http_server_port` plus `prefill_scheduler_type: kv_cache_affinity` | `--kv-conductor-ip is required when KV Conductor is enabled` |

| Target | Required Units |
| :--- | :--- |
| Pure PD disaggregation | Coordinator + Controller (merged), Prefill, Decode (3 units) |
| PD + pooling | Coordinator + Controller (merged), Prefill, Decode, `kv_store` (4 units) |
| PD + affinity | Coordinator + Controller (merged), Prefill, Decode, `kv_conductor`, `render` (5 units) |
| All capabilities (this document) | Coordinator + Controller (merged), Prefill, Decode, `kv_conductor`, `kv_store`, `render` (6 units) |

When the configuration is disabled but the corresponding role is still listed in `--required`, the discovery process keeps waiting for the role to appear and finally exits on timeout. In this case, remove the role from `--required`. The `kv_store` and `kv_conductor` units depend on each other: when both are deployed, they must be written into each other's `--required`; when only one is kept, remove the other from that unit's `--required`.

Three error-prone places:

1. **Render is enabled by default after affinity is enabled**. When the `render` unit is not deployed, you must explicitly write `render_config.enable: false`, and cannot just delete the unit.
2. **Pooling is not determined only by `kv_cache_store_config`**. `kv_connector == MultiConnector` also requires the KV storage address. When the `kv_store` unit is not deployed, you also need to change `kv_connector` to a single connector.
3. **Affinity is bound to KV scheduling**. When the `kv_conductor` unit is not deployed, you must delete `kv_conductor_config.http_server_port` and change `prefill_scheduler_type` back to `load_balance`.

### 3.4 Replica Count Restrictions

> [!IMPORTANT]
> The **number of replicas of all units is `1`**. `coordinator`, `controller`, `kv_conductor`, `kv_store`, and `render` can each have only one unit (this solution assumes "one role corresponding to one address"; multiple replicas cause the same alias to point to multiple addresses and conflict with each other); multiple instances of Prefill / Decode are implemented by adding units, and the number of replicas of each unit is still `1`.

### 3.5 Supplementary Notes on the OBS Directory and Configuration

> [!NOTE]
>
> - The `/tmp/motor/examples` in the unit image must contain `deployer/MA_adapter/ma_discover.py`, `probe.py`, and `docker_deploy.py`; if any of them is missing, rebuild the image according to [Installing MindIE Motor Based on an Existing Image](../../../../zh/user_guide/maintenance/build_motor_image_from_vllm_ascend.md).
>
> By default, the Coordinator and Controller are **deployed together** in one unit (`--role coordinator,controller`, see section 1.2 of the main document). The two are started in the same Pod, share one NIC, and their ports must be staggered. In this case, `docker_deploy.py` automatically fills `controller_api_port` / `observability_api_port` as `2026`/`2027`; do not set them manually in the configuration. If the typical configuration already contains other values, ensure that they do not conflict with the Coordinator ports (`1026`/`1027`).
>
> If you choose to **deploy them separately**, each occupies one Pod and their ports do not conflict. The default value `2026`/`2027` is only for making the Controller ports different from the Coordinator's `1026`/`1027`, for easy troubleshooting on the same machine.

### 3.6 Supplementary Notes on Startup Commands

> [!NOTE]
>
> - **Do not write** `--start` (it is automatically added by the discovery process, and is removed if written), `--pod-ip`, `--nic-name`, or `--instance-name` (they are automatically generated by the discovery process, and writing them causes an error exit).
> - Do not use `&` to join multiple commands; `exec` lets `ma_discover.py` take over the process and receive stop signals, `--role` is the role of this unit, `--required` lists the roles that must be ready before startup, and other `docker_deploy.py` parameters (such as `--devices`) can be appended as is.
> - For the Prefill1 / Decode1 units added by multi-instance deployment (such as 2P2D), copy the commands of the corresponding Prefill / Decode units in section 1.4 of the main document (`--role prefill` and `--role decode` respectively), without additional parameters.

For dependency rules and the parameters automatically supplemented by the discovery process, see Appendix C.

## Appendix

> The following are health checks, deployment verification, reference information, and principle descriptions; use them together with the main document when completing the deployment.

### Appendix A Health Checks

Health checks **are not mandatory**. If not configured, the platform does not automatically probe component statuses, and service exceptions may not be detected promptly; you are advised to enable them as needed. If they need to be configured, each component binds to the Pod IP instead of `0.0.0.0` by default, and the ports of different roles differ. Therefore, for each unit, select **"Command Check"** for **"Health Check"**: enter the corresponding command in the following table in the "Readiness Probe", and replace `readiness` with `liveness` for the "Liveness Probe" (KV scheduling and tokenization use the same health interface command). The probes directly call the `probe.py` bundled with the image (automatically reads ports, supports TLS, and does not depend on `curl`). `probe.py` finds the configuration file through the environment variable `CONFIG_PATH` (generated by `docker_deploy.py` to `/usr/local/Ascend/Motor/conf`), and finds the probe address through the platform-injected `POD_IP`. The probe can succeed only after `docker_deploy.py` has generated the configuration; failures before that are normal.

| Unit | Readiness Probe Command |
| :--- | :--- |
| Coordinator + Controller | `bash -c 'export CONFIG_PATH=/usr/local/Ascend/Motor/conf; python3 /tmp/motor/examples/deployer/probe/probe.py coordinator readiness && python3 /tmp/motor/examples/deployer/probe/probe.py controller readiness'` |
| Prefill | `bash -c 'export CONFIG_PATH=/usr/local/Ascend/Motor/conf; python3 /tmp/motor/examples/deployer/probe/probe.py prefill readiness'` |
| Decode | `bash -c 'export CONFIG_PATH=/usr/local/Ascend/Motor/conf; python3 /tmp/motor/examples/deployer/probe/probe.py decode readiness'` |
| KV storage | `bash -c 'export CONFIG_PATH=/usr/local/Ascend/Motor/conf; python3 /tmp/motor/examples/deployer/probe/probe.py kv_store readiness'` |
| KV scheduling | `python3 -c "import os,sys,urllib.request;sys.exit(0 if urllib.request.urlopen('http://%s:13333/health' % os.environ['POD_IP'], timeout=5).status == 200 else 1)"` |
| Tokenization | `python3 -c "import os,sys,urllib.request;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8100/health', timeout=5).status == 200 else 1)"` |

- Liveness probe: replace `readiness` with `liveness`; KV scheduling and tokenization use the health interface commands above.
- `probe.py` does not support `kv_conductor` or `render`; the two directly access the `13333/health` and `8100/health` interfaces respectively. Render listens on `0.0.0.0:8100` (the port can be modified in `render_config.endpoint.port`).
- The readiness probes of Prefill and Decode check whether model loading is complete. You are advised to also use `readiness` directly as the startup probe, to cover the full weight loading time. For PD colocation (`union`), replace `decode` in the command with `union`.
- By default, the Coordinator and Controller are deployed together. The probe needs to chain the two, and readiness is determined only when both pass (see the table above); if they are deployed separately, the two units use `probe.py coordinator readiness` and `probe.py controller readiness` respectively.

**Timeout and threshold recommendations**:

| Probe | Applicable Units | Check Interval | Delay | Timeout | Maximum Failures |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Startup | Coordinator / Controller | `10s` | `30s` | `30s` | `180` |
| Startup | Prefill / Decode | `10s` | `30s` | `30s` | `180` |
| Startup | KV storage / KV scheduling / Tokenization | `10s` | `20s` | `10s` | `60` |
| Readiness | All | `10s` | `30s` | `30s` | `5` |
| Liveness | Coordinator / Controller / Prefill / Decode | `10s` | `30s` | `30s` | `10` |
| Liveness | KV storage / KV scheduling / Tokenization | `10s` | `30s` | `30s` | `5` |

Loading weights of a large model from OBS and establishing NPU links take a long time. With the startup probes configured as in the preceding table, about 30 minutes is reserved. Do not use the platform default threshold of 3 failures.

> [!IMPORTANT]
> The startup probe must also cover the time of "waiting for peers to be ready". While the discovery process is waiting for the roles in `--required`, the service of this unit has not been started, and the probe keeps failing. The merged Coordinator + Controller unit needs to wait for the KV storage, KV scheduling, and tokenization units to be ready (when deployed separately, the Coordinator also needs to wait for the Controller). The startup probe threshold should not be less than 30 minutes.

---

### Appendix B Deployment Verification

**Check unit statuses**: after the deployment is complete, confirm on the ModelArts page that the 6 units are all **"Running"** (if health checks are configured, the readiness probes should also all pass; 2P2D has 8 units, and 7 units when the Coordinator and Controller are deployed separately).

**Check role discovery and `/etc/hosts`**: enter the container of any unit and confirm that the entries in the managed block are consistent with the plan:

```bash
sed -n '/managed-by-ma-discover:begin/,/managed-by-ma-discover:end/p' /etc/hosts
```

Each alias in the managed block occupies one line. When the Coordinator and Controller are deployed together by default, there are 5 lines but only 4 IPs, and `motor-coordinator` and `motor-controller` point to the same address; when deployed separately, there are 5 lines and 5 different IPs. Then confirm that peers can be resolved:

```bash
getent hosts motor-kvs motor-kvc motor-render motor-coordinator motor-controller
```

When the Coordinator and Controller are deployed together by default, `motor-coordinator` and `motor-controller` pointing to the same IP is normal; if they are deployed separately, their IPs should be different. If they are the same, the two units have been scheduled by the platform to the same Pod, or the managed block of `/etc/hosts` has not been refreshed yet.

**Check KV scheduling and tokenization**: in the container of the KV scheduling unit, confirm that it is alive and view the registered workers:

```bash
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:13333/health', timeout=5).status)"
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:13333/workers', timeout=5).read().decode())"
```

The first command outputting `200` indicates that it is alive. The second command returns the list of registered workers, which normally contains all Prefill instances; an empty list indicates that the engine has not registered with KV scheduling yet.

In the container of the tokenization unit:

```bash
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8100/health', timeout=5).status)"
```

**Send an inference request**: in the container of the unit where the Coordinator is located, first view the model list, and then send a chat request. Replace `<*model name*>` with the `served_model_name` in the configuration:

```bash
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:1025/v1/models', timeout=10).read().decode())"
```

```bash
curl -s http://127.0.0.1:1025/v1/chat/completions -H "Content-Type: application/json" -d '{"model": "<*model name*>", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 32}'
```

When TLS is enabled, replace `http://` with `https://` and add `-k`.

**Verify recovery after a peer restart**: restart the **KV storage** unit on the ModelArts page, and then:

1. Run the `/etc/hosts` check command above again in the container of the unit where the Coordinator is located, and confirm that `motor-kvs` points to the new Pod IP.
2. Repeat the inference request above and confirm that the service is available again.

The Pod IP does not necessarily change after a restart. If it does not change, this verification cannot tell whether the hosts refresh took effect; you can instead restart the **tokenization** unit and check `motor-render`.

---

### Appendix C Dependencies and Automatically Supplemented Parameters

Dependency rules:

- The role of the unit itself does not need to be written in `--required`; it is ignored even if written.
- `render` can appear only in the `--required` of the **Coordinator** (or the merged Coordinator + Controller unit). According to the rules of `docker_deploy.py`, only roles with the Coordinator can use the address of Render; if written by the Controller or other units, startup fails with `--render-ip is only valid on the management role that calls Render.`
- When deployed separately, `controller` needs to wait only for `coordinator`, and does not need to wait for KV storage, KV scheduling, or tokenization.
- In addition to the role of the unit itself, `coordinator` and `controller` are required roles for **every unit** (except the `render` tokenization unit, which does not need `--required`; when deployed separately, the Coordinator unit writes only `controller`, and the Controller unit writes only `coordinator`): when `motor_deploy_config.service_discovery_config.probe_ips` is not configured, `docker_deploy.py` performs non-empty verification on `--coordinator-ip` and `--controller-ip` respectively, and neither can be inferred from the local machine. In merged deployment, the two roles are in the same unit, but the discovery process supplements addresses role by role; one missing entry in `--required` means one missing parameter.
- The `kv_store` unit also needs `kv_conductor` (when KV scheduling is enabled in the configuration): the `--start` path of this solution does not infer the KV scheduling address for it. When it is missing, `docker_deploy.py` reports `--kv-conductor-ip is required when KV Conductor is enabled ...`
- The `kv_conductor` unit also needs `kv_store` (when pooling is enabled in the configuration): similarly, when it is missing, `--kv-store-ip is required.` is reported.
- The tokenization unit does not depend on other roles and is started together with the Coordinator. The Coordinator waits for it to be ready.
- When trimming units, remove the corresponding roles from the `--required` of other units (see section 3.3).

Before starting `docker_deploy.py`, the discovery process supplements the following parameters:

| Parameter | Value |
| :--- | :--- |
| `--start` | Always added |
| `--pod-ip` | The platform-injected `POD_IP` |
| `--nic-name` | Name of the NIC that owns the `POD_IP` |
| `--instance-name` | Required only by engine roles (`prefill`/`decode`/`union`), with the value `role-<group_id>`. `group_id` comes from the entry of this Pod in the RankTable |
| `--coordinator-ip` and other peer addresses | The `/etc/hosts` aliases corresponding to the roles in `--required` |

Peer address parameters are supplemented only when the same-named parameter is not written on the command line. If an address parameter is written manually (for example, `--kv-store-ip 10.0.0.5`), that address remains unchanged and does not follow updates after the peer restarts.

---

### Appendix D Image Requirements

The images used by the units must already contain MindIE Motor. You are advised to directly download the official complete image, or build an image based on the vllm-ascend / SGLang base image according to [Installing MindIE Motor Based on an Existing Image](../../../../zh/user_guide/maintenance/build_motor_image_from_vllm_ascend.md).

Before deployment, confirm the following in the image:

1. `python3 -c "import motor"` works;
2. `/tmp/motor/examples/deployer/MA_adapter/ma_discover.py`, `/tmp/motor/examples/deployer/probe/probe.py`, and `/tmp/motor/examples/deployer/docker_deploy.py` exist.

After the image is built, just prepare the `config/` directory on OBS according to section 1.3 of the main document. You do not need to prepare an offline installation package in OBS or install Motor additionally in the startup command.

---

### Appendix E Automatic Restart and Peer Restart Behavior

#### E.1 Automatic Restart Policy

| Unit | Recommended Policy | Description |
| :--- | :--- | :--- |
| All units | **Unit replica rebuild** | In this solution, units interconnect through fixed names. After any unit restarts, other units do not need to be rebuilt accordingly |

Difference from the old solution: in the old solution, units interconnected using Pod IPs. After the Coordinator restarted, its address changed, so "deployment replica rebuild" had to be selected to rebuild all units together. In this solution, after the Coordinator restarts, other units can find it again by refreshing `/etc/hosts`. Therefore, all units can use "unit replica rebuild".

#### E.2 Behavior After a Peer Restart

| Restarted Unit | Behavior of Other Units |
| :--- | :--- |
| KV storage / KV scheduling / Tokenization | Units that depend on it refresh hosts and then restore the connection; during this period, requests to that unit fail and retry |
| Prefill / Decode | The Controller marks the instance abnormal after the heartbeat timeout; the instance registers again with the original instance name after restarting |
| Coordinator + Controller | Other units refresh hosts and then reconnect; the service is unavailable during this period; after recovery, the Controller restores management capability, and the instances register again automatically |

If deployed separately, the service is unavailable while the Coordinator restarts, and the instances register again automatically after recovery; after the Controller restarts, the registered instances remain unchanged, and the Controller restores management capability.

Two points to note:

- **Restart is not completely transparent.** If a unit still holds an idle connection to the old address, the first request after the restart may fail once, and only then is the new address resolved. The heartbeat and retry mechanism of Motor handles this failure.
- **The communication addresses between instances are updated after the instances restart.** After an instance restarts, it registers the new Pod IP with the Controller, which then delivers the new address to the other instances.

#### E.3 Wait Timeout

The upper limit for the discovery process to wait for the roles in `--required` to be ready is **30 minutes** by default. After that, it exits with a non-zero code, and the container exits accordingly. In this case:

- The platform rebuilds the unit according to the "automatic restart policy";
- If the timeout is caused by a dependent role that never appears (for example, the unit is not created, or the role is listed incorrectly in `--required`), the timeout occurs again after the rebuild.

The waiting process is **polling**: every **10 seconds**, all peers that have not responded in the current round are asked again. Each query has a timeout of 1.5 seconds and is performed one by one in order, so the actual duration of a round is "number of unanswered peers × 1.5 seconds + 10 seconds". In the default deployment of 6 units, a unit has at most 5 peers, and the worst case for a round is about 17.5 seconds. 30 minutes covers about 100 rounds — completely sufficient for minute-level waits such as peer restarts and weight loading. If the network in the cluster is slow and 1.5 seconds is not enough to complete a query, the number of waiting rounds is compressed; in that case, increase `MOTOR_DISCOVERY_WAIT_TIMEOUT`.

The waiting upper limit can be adjusted through the environment variable `MOTOR_DISCOVERY_WAIT_TIMEOUT` (in seconds); see Appendix F.

---

### Appendix F Environment Variable Reference

The behavior of the discovery process `ma_discover.py` can be adjusted through environment variables. Just fill them in **"Environment Variables"** of the ModelArts unit configuration, without modifying the startup command.

| Environment Variable | Default Value | Description |
| :--- | :--- | :--- |
| `MOTOR_DISCOVERY_PORT` | `18000` | Port for the discovery processes to ask each other. Must be the same for all units |
| `MOTOR_DISCOVERY_HOSTS_ALIAS` | See the table below | Custom `/etc/hosts` aliases in the format `role=alias`, separated by commas |
| `MOTOR_DISCOVERY_REFRESH_INTERVAL` | `10` | Interval for refreshing `/etc/hosts` while Motor is running, in seconds |
| `MOTOR_DISCOVERY_WAIT_TIMEOUT` | `1800` | Upper limit for waiting for the roles in `--required` to be ready, in seconds. After that, the process exits with a non-zero code |

Default aliases of `MOTOR_DISCOVERY_HOSTS_ALIAS`:

| Role | Default Alias |
| :--- | :--- |
| `coordinator` | `motor-coordinator` |
| `controller` | `motor-controller` |
| `kv_store` | `motor-kvs` |
| `kv_conductor` | `motor-kvc` |
| `render` | `motor-render` |

For example, to change the alias of KV storage to `kvs`:

```text
MOTOR_DISCOVERY_HOSTS_ALIAS=kv_store=kvs
```

Roles that are not given keep the default aliases. Aliases can contain only letters, digits, `.`, and `-`, and cannot start with `.` or `-`; when a role name is not in the table above, the discovery process exits with an error immediately at startup.

> [!NOTE]
>
> - **Aliases must be consistent across all units**; otherwise, the names written by the units into `/etc/hosts` differ, and they cannot find each other. Only the aliases of the five roles in the table above can be modified. Engine roles such as `prefill` and `decode` do not use aliases, because engines communicate with each other directly by Pod IP (see Appendix I.3).
> - `MOTOR_DISCOVERY_REFRESH_INTERVAL` and `MOTOR_DISCOVERY_WAIT_TIMEOUT` affect only the local unit, and can differ between units. `MOTOR_DISCOVERY_PORT` must be the same for all units.

The following environment variables are used by the platform or the installation script and **must not be overridden in the unit configuration**:

| Environment Variable | Source | Description |
| :--- | :--- | :--- |
| `POD_IP` | Injected by the ModelArts platform | Pod IP of this unit. Both the discovery process and `docker_deploy.py` use it to determine their own address |
| `GLOBAL_RANK_TABLE_FILE_PATH` | Injected by the ModelArts platform | RankTable file path, `/user/global/config/global_rank_table.json` by default |
| `CONFIG_PATH` | Set in the probe command | Used only by `probe.py` to read the configuration; not a parameter of the discovery process |

---

### Appendix G Known Restrictions

| Restriction | Reason | Impact | Handling Suggestion |
| :--- | :--- | :--- | :--- |
| A role can have only one unit | One name in `/etc/hosts` can correspond to only one address | Multiple sets of KV storage, multiple KV scheduling, or multiple tokenization units cannot be deployed | Keep the replica count of the merged Coordinator + Controller unit (or the Coordinator and Controller units when deployed separately), `kv_store`, `kv_conductor`, and `render` at 1 |
| Inference units do not support multiple replicas for now | ModelArts multi-role disaggregation currently supports multiple Prefill / Decode instances only by adding units | The replica count of a single Prefill / Decode unit cannot be set to greater than 1 | See the "Multi-Instance Deployment" description in section 3.1, and add an inference unit of the corresponding role for each additional instance |
| Brief interruption after a peer restart | An old connection may still point to the old address, and refreshing `/etc/hosts` has a delay (10 seconds by default) | The first request after a restart may fail once | Rely on the heartbeat and retry mechanism of Motor; no manual intervention is required |
| Waiting for peers has an upper time limit | 30 minutes by default; the process exits after that | When a dependent role never appears, the unit restarts repeatedly | Adjust through `MOTOR_DISCOVERY_WAIT_TIMEOUT`, or check whether `--required` is listed incorrectly |
| `/etc/hosts` takes effect only in the container | The hosts file belongs to the container file system | Inside a unit, peers can be accessed only by alias, which cannot be resolved outside the container | When troubleshooting in the container, either the Pod IP or the alias works |
| Manually specified peer addresses do not follow updates | The discovery process does not overwrite address parameters already written on the command line | If `--kv-store-ip 10.0.0.5` is written manually, this unit still points to the old address after KV storage restarts | Do not manually write peer address parameters; let the discovery process supplement them |
| The Coordinator and Controller share an address when deployed together by default | One Pod, one IP; the two roles share one address | When this unit restarts, the Coordinator and Controller are interrupted at the same time | No handling required. After the restart is complete, the instances register again with the original instance names; alternatively, deploy them separately according to section 3.2 |
| Deriving addresses from `group_id` or unit numbers is not supported | Addresses come entirely from asking peers | RankTable order changes do not affect this solution | No handling required |
| Command checks depend on `python3` | The commands of command checks all call `python3` | When the image does not contain `python3`, the probes cannot be executed | Use the `python3` bundled with the image |
| `/etc/hosts` is a mount point and can only be written in place | `/etc/hosts` in the container is bind-mounted by the platform | Overwriting through `rename` reports `Device or resource busy` | The discovery process writes in place directly without replacement; see Appendix I.5 |

---

### Appendix H Quick Troubleshooting Table

Log locations (in the container):

| Content | Location |
| :--- | :--- |
| Output of the discovery process `ma_discover.py` | Container standard output, viewable in the container logs on the ModelArts page |
| Output of `docker_deploy.py` and the Motor components | Container standard output, and log files in `log/` under the working directory |
| Working directory | `/tmp/motor/examples/motor_workspace/<slot>/`; for slots, see the table below |

| Unit | Slot |
| :--- | :--- |
| Coordinator / Controller | `ctrl` |
| KV storage | `kvs` |
| KV scheduling | `kvc` |
| Tokenization | `render` |
| Prefill / Decode | Instance name of this unit, that is, `role-<group_id>`, viewable in the "Working Directory" line of the container logs |

| Symptom | Possible Cause | Handling Method |
| :--- | :--- | :--- |
| `POD_IP is not set` appears in the container logs | The platform does not inject `POD_IP` | Confirm that the ModelArts "Multi-Role Disaggregation" page is used |
| `No NIC owns POD_IP=...` appears in the container logs | The NIC that owns the Pod IP does not exist in this container | Run `ip addr` in the container and confirm that a NIC whose address equals `POD_IP` exists |
| `cannot listen on discovery port 18000` appears in the container logs | Port 18000 is occupied | Find the process occupying port 18000, or set `MOTOR_DISCOVERY_PORT` uniformly for all units |
| `still waiting for ...` keeps appearing in the logs, and finally `timeout waiting for ...` appears | A role in `--required` has not appeared | See the timeout troubleshooting table at the end of this section |
| `docker_deploy.py` reports `--kv-store-ip is required.` | Pooling is enabled in the configuration, but the `--required` of the `kv_conductor` unit does not contain `kv_store` (or there is no KV storage unit) | Add `kv_store` to the `--required` of the `kv_conductor` unit; or deploy the KV storage unit, or disable pooling according to section 3.3 |
| `docker_deploy.py` reports `--kv-conductor-ip is required when KV Conductor is enabled` | KV scheduling is enabled in the configuration, but the `--required` of the `kv_store` unit does not contain `kv_conductor` (or there is no KV scheduling unit) | Add `kv_conductor` to the `--required` of the `kv_store` unit; or deploy the KV scheduling unit, or disable affinity according to section 3.3 |
| `docker_deploy.py` reports `--controller-ip is required.` or `--coordinator-ip is required.` | The `--required` of this unit does not contain the peer control-plane role, and the discovery process does not supplement the corresponding address parameter | Add the peer control-plane role to the `--required` of the unit: the `prefill` / `decode` / `union` / `kv_store` / `kv_conductor` units write `coordinator,controller`; when deployed separately, the Coordinator unit writes `controller` and the Controller unit writes `coordinator`; this error does not occur on the `render` unit |
| `docker_deploy.py` reports `--render-ip is required when Render is enabled` | Render is enabled in the configuration, but there is no tokenization unit | Deploy the tokenization unit, or explicitly write `render_config.enable: false` |
| The startup command reports `--pod-ip is not accepted`, `--nic-name is not accepted`, or `--instance-name is not accepted` | The startup command contains parameters automatically generated by the discovery process | Remove these parameters from the startup command (see section 1.4 of the main document) |
| The startup command reports `No such file or directory`, and the path contains `ma_discover.py` | `deployer/MA_adapter/ma_discover.py` is not in `/tmp/motor/examples` in the image | Update to a Motor image containing this file, or rebuild the image according to Appendix D |
| The probes keep failing, but the container logs show that Motor has started | The probe command or `CONFIG_PATH` is incorrect | Check the probe commands against Appendix A, and confirm `CONFIG_PATH=/usr/local/Ascend/Motor/conf` |
| `cannot update /etc/hosts: Device or resource busy` appears in the logs | `/etc/hosts` is mounted read-only, and writing in place is also rejected | Check whether the platform has mounted a writable hosts for this unit; see Appendix I.5 |
| `cannot update /etc/hosts: Permission denied` appears in the logs | The user running the discovery process does not have write permission on `/etc/hosts` | Confirm the startup user of the container, or run as a user with write permission |

When `timeout waiting for ...` occurs, the `discovered [...]` in the same log line lists the roles that have been found. Locate the problem according to the following table:

| Timed-Out Unit | Check Items |
| :--- | :--- |
| Coordinator + Controller | Whether the KV storage, KV scheduling, and tokenization units have been created, and whether `ma_discover.py` in their containers has started; when deployed separately, the Coordinator also needs to confirm that the Controller unit has started |
| Controller (when deployed separately) | Whether the Coordinator unit has started |
| Prefill / Decode | Whether the Coordinator + Controller unit has started (when deployed separately, the Coordinator and Controller units); whether trimmed roles are listed in `--required` |
| KV scheduling | Whether the KV storage unit and the Coordinator + Controller unit have been created and started |
| KV storage | Whether the KV scheduling unit and the Coordinator + Controller unit have been created and started |
| Any unit | Whether the `--role` of this unit is filled in correctly. When the role name is wrong, this unit fails at startup, and other units keep waiting for it |

> [!NOTE]
>
> The discovery process prints `still waiting for` only in the waiting phase before startup. Peer restarts after Motor starts are normal and do not print such logs.

---

### Appendix I Principle Description

#### I.1 What Happens When Each Unit Starts

```text
Container startup
   │
   └─ ① ma_discover.py      role discovery process
         │
         ├─ Reads the platform-injected POD_IP, and looks up the corresponding NIC name
         ├─ Answers "which role I am" on port 18000
         ├─ Reads the RankTable to obtain the Pod IPs of all units, and asks them one by one about their roles
         ├─ Writes "role → Pod IP" into the managed block of /etc/hosts
         ├─ Waits for all roles listed in --required to be ready
         │
         └─ ② Starts docker_deploy.py --start (parameters automatically supplemented)
               │
               └─ ③ Motor processes (Coordinator / Controller / engines...)
                     While running, the hosts-refresh thread refreshes /etc/hosts every 10 seconds
```

#### I.2 Peer Addresses Use Fixed Names, Not Pod IPs

The discovery process maintains a fixed alias in `/etc/hosts` for each role:

| Role | `/etc/hosts` Alias | Parameter Passed to `docker_deploy.py` |
| :--- | :--- | :--- |
| `coordinator` | `motor-coordinator` | `--coordinator-ip motor-coordinator` |
| `controller` | `motor-controller` | `--controller-ip motor-controller` |
| `kv_store` | `motor-kvs` | `--kv-store-ip motor-kvs` |
| `kv_conductor` | `motor-kvc` | `--kv-conductor-ip motor-kvc` |
| `render` | `motor-render` | `--render-ip motor-render` |

The managed block in `/etc/hosts` looks like:

```text
# managed-by-ma-discover:begin
10.0.0.1  motor-controller
10.0.0.1  motor-coordinator
10.0.0.4  motor-kvc
10.0.0.3  motor-kvs
10.0.0.5  motor-render
# managed-by-ma-discover:end
```

By default, the Coordinator and Controller are deployed together and share one unit IP (see section 1.2 of the main document), and the two records point to the same IP. If they are deployed separately, each occupies one IP:

```text
10.0.0.1  motor-controller
10.0.0.2  motor-coordinator
```

Content outside the managed block is not modified.

`docker_deploy.py` writes these names as is into the environment variables of the startup script (such as `COORDINATOR_SERVICE` and `CONTROLLER_SERVICE`). The Motor components resolve peers by name. Therefore, as long as hosts is refreshed after a peer changes its Pod IP, it can be found again.

#### I.3 One Unit Can Run Multiple Roles

When the discovery process asks a peer, the peer returns a **role list** instead of a single role, because one Pod may run multiple Motor roles that share the Pod IP. Currently, only `coordinator` and `controller` are allowed to share one unit:

```json
{"roles": ["coordinator", "controller"], "pod_ip": "10.0.0.1"}
```

After receiving such a response, the discovery process points both the `coordinator` and `controller` names to `10.0.0.1`. Therefore, a unit asking for `controller` can find this Pod, a unit asking for `coordinator` can also find the same Pod, and no special handling of merged roles is required.

Therefore, `--role` supports multiple comma-separated values, **each value being one Motor role**:

```bash
--role coordinator,controller     # This unit runs both the Coordinator and Controller
--role controller                 # Runs only the Controller
```

Engine roles (`prefill`/`decode`/`union`) and `kv_store`/`kv_conductor`/`render` must each exclusively occupy one unit. Which combinations can coexist is determined by `docker_deploy.py`; the discovery process only reports faithfully and passes `--role` through as is, without verifying this rule again.

#### I.4 Which Addresses Cannot Use Names

| Address | How the Value Is Obtained | Reason |
| :--- | :--- | :--- |
| Own Pod IP (`--pod-ip`) | Platform-injected `POD_IP` | `docker_deploy.py` requires it to be a real IPv4 that must equal the address on the specified NIC. The discovery process fills it in automatically |
| Communication addresses between engine instances | Delivered by the Controller | Each instance registers its own `POD_IP` with the Controller, and the Controller delivers connection information based on this address |

Communication between engine instances does not go through the aliases above. This is intentional: instance registration and heartbeats are compared by Pod IP, and using names would cause registration failures.

#### I.5 Update Rules for hosts

The discovery process keeps refreshing `/etc/hosts` while Motor is running, according to the following rules:

| Case | Handling |
| :--- | :--- |
| An IP appears in the current RankTable and responds normally | Record or update its role |
| An IP is in the RankTable but does not respond in this round (for example, it is restarting) | Keep the record of the previous round; do not delete it |
| An IP disappears from the RankTable | Delete the corresponding entry |
| The entry of the unit itself | Always kept |

"Not responding" does not equal "offline": when a peer restarts, the new Pod may already be in the RankTable, but its discovery process has not started yet. If the entry were deleted at this point, units depending on it would fail to resolve it. Therefore, only entries that disappear from the RankTable are deleted.

##### Writing Method

`/etc/hosts` in the container is mounted by the platform through bind mount, and **it is a mount point and cannot be replaced**: `rename` acting on a mount point returns `Device or resource busy` (`EBUSY`). Therefore, the discovery process **writes this file in place directly**, keeping the mount point and inode unchanged:

```text
open("/etc/hosts", "w")  →  writes the managed block
```

The atomic method of "writing a temporary file and then overwriting through rename" is not adopted: that method is safer on regular files, but always fails on this file. Writing in place is not atomic, but the managed block has only a few lines and is written quickly, and only this process writes the file at the same time.

The managed block is identified by two marker lines, independent of paths and IPs. When scanning, **first confirm that a matching `end` can be found after `begin`**; only when both exist is the section discarded. If there is only `begin` without `end` (for example, someone modified the file manually, or the previous write was interrupted), the entire file content is kept, a new complete managed block is appended at the end, and a warning is printed. The reason for this handling: if everything after `begin` were discarded as the managed block, the entries written by the platform itself (such as the Pod hostname) would be deleted along with it, and once that entry is lost, local resolution in the container would fail. In the next refresh, the pairing returns to normal, and the warning disappears accordingly.

Content outside the managed block is kept as is (see Appendix B). If `/etc/hosts` is mounted **read-only**, writing fails; the log is `cannot update /etc/hosts: ...`, and you need to check whether the platform has mounted a writable hosts for this unit.
