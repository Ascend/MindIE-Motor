# Guide to Deploying the MindIE Motor PD-Disaggregated Service on ModelArts

This document keeps only the simplest deployment steps: complete them in the order of "enter the deployment page → plan inference units → prepare the OBS directory and configuration → startup commands → deployment management configuration". For the applicable scope, optional configurations, health checks, deployment verification, troubleshooting, and principle descriptions, see [Detailed Description and Reference](./modelarts_role_discovery_pd_deployment_details.md).

---

## 1. Deployment Steps

### 1.1 Entering the Deployment Page

1. In the left navigation pane of ModelArts, choose **"Model Inference" → "Online Inference"**, and click **"Deploy"** in the upper right corner:

   ![Online inference → service list. Click Deploy in the upper right corner](../../../../zh/user_guide/deployment/docker/imgs/modelarts_entry.png)

2. Step 1 **"Service Information"**: enter the service name, select "Other" as the service type, and select the service access mode and authentication mode based on actual needs. The service protocol (HTTP/HTTPS) is selected by the user and must be consistent with `motor_deploy_config.tls_config.infer_tls_config` in `user_config.json` in section 1.3. After the filling is complete, click **"Next"** in the lower right corner:

   ![Step 1 service information: click Next in the lower right corner after filling](../../../../zh/user_guide/deployment/docker/imgs/modelarts_step1_service.png)

3. Step 2 **"Deployment Configuration"**: enter the deployment name, select the actual resource pool as the resource pool type and fill in the related resource information (in red in the figure), keep the number of deployment replicas as `1`, and select the model configuration based on actual conditions. Continue scrolling down to **"Unit Configuration"**, and configure it according to section 1.2:

   ![Step 2 deployment configuration: select a resource pool and fill in resource information; scroll down to Unit Configuration](../../../../zh/user_guide/deployment/docker/imgs/modelarts_step2_deploy.png)

> [!NOTE]
> After the unit configuration is complete, there is still "Deployment Management Configuration" at the bottom of the page (see section 1.5). After completing the startup command configuration, remember to fill it in and click "Confirm Deployment". Health checks are not mandatory (see the detailed description).

### 1.2 Planning Inference Units

In **"Unit Configuration"** at the bottom of the step 2 page, select **"Multi-Role Disaggregation"**, and configure **6 units** according to the following table; for **2P2D**, add the `Prefill1` and `Decode1` units according to the table (8 units in total). **The first unit must be Coordinator + Controller** (the deployment probe in section 1.5 uses its `1025` port), and the order of the other units is not restricted.

| Inference Unit | Motor Role | Specification Type | Number of Replicas | Key Description |
| :--- | :--- | :--- | :--- | :--- |
| Coordinator + Controller | `coordinator,controller` | CPU | `1` | Merged deployment; the two roles share the unit IP; exposes `1025` externally, management ports `2026`/`2027` |
| Prefill | `prefill` | Ascend NPU | `1` | The number of resource instances of a single replica corresponds to `single_p_instance_pod_num` |
| Decode | `decode` | Ascend NPU | `1` | The number of resource instances of a single replica corresponds to `single_d_instance_pod_num` |
| KV scheduling | `kv_conductor` | CPU (≥8C/16Gi recommended) | `1` | HTTP `13333`; maintains only the index and does not move KV data |
| KV storage | `kv_store` | CPU (specification can be small) | `1` | `50088`/`50089`/`50090`; holds only KV block metadata, and KV data is on the engine side |
| Tokenization | `render` | CPU (starting from 4C/8Gi, up to 16C/32Gi) | `1` | HTTP `8100`; a pure CPU tokenization service that does not occupy NPUs |
| Prefill1 | `prefill` | Ascend NPU | `1` | **Required only for 2P2D deployment**; the specification and startup command are the same as those of the Prefill unit |
| Decode1 | `decode` | Ascend NPU | `1` | **Required only for 2P2D deployment**; the specification and startup command are the same as those of the Decode unit |

![ModelArts unit configuration example: multi-role disaggregation (the figure shows the 8 units of 2P2D; the default 1P1D requires only the first 6 units)](../../../../zh/user_guide/deployment/docker/imgs/modelarts_unit_config.png)

**The number of replicas of all units is `1`**. `p_instances_num` / `d_instances_num` in `user_config.json` is filled in based on the **total number of instances** of Prefill / Decode (`1` for 1P1D, `2` for 2P2D); `single_p_instance_pod_num` / `single_d_instance_pod_num` is the number of Pods contained in each instance (fill in `1` for a single Pod on a single machine).

### 1.3 Preparing the Image, OBS Directory, and Configuration

> [!NOTE]
> The images used by the units must already contain MindIE Motor: you can directly download the official complete image, or build an image based on an existing image according to [Installing MindIE Motor Based on an Existing Image](../../../../zh/user_guide/maintenance/build_motor_image_from_vllm_ascend.md). The criteria: `python3 -c "import motor"` works in the image, and `/tmp/motor/examples/deployer/MA_adapter/ma_discover.py` (as well as `probe.py` and `docker_deploy.py`) exists.

**Uploading and selecting the image**

This document uses "Custom Image → Software Repository for Container (SWR)" as an example:

1. Log in to the HUAWEI CLOUD console, search for and enter "Software Repository for Container (SWR)", and upload the prepared image to SWR.

   ![Searching for and entering Software Repository for Container (SWR) in the HUAWEI CLOUD console](../../../../zh/user_guide/deployment/docker/imgs/modelarts_swr_service.png)

2. In "Image Type" of the ModelArts unit configuration, select "Custom Image", and in the displayed "Select Image" window, select "Software Repository for Container (SWR)" and the uploaded image; if the list is empty, go to SWR to upload the image first as prompted.

   ![Selecting Custom Image in the ModelArts unit configuration, and selecting Software Repository for Container (SWR) in the Select Image window](../../../../zh/user_guide/deployment/docker/imgs/modelarts_custom_image_swr.png)

Prepare the following directory structure in OBS, and mount it into the containers in "File Storage Mounting" of each unit (read-only is sufficient, and the mounting path can be customized). The following uses mounting to `/mnt/obs/motor` with the configuration located in `/mnt/obs/motor/config` as an example; if it is mounted to another path (for example, the OBS directory containing `user_config.json` and `env.json` is directly mounted to `/mnt/obs/motor/config`), just make `--config_dir` in the startup command point to the actual configuration directory. The model weight directory is mounted separately by the user (not under this directory), and `weight_mount_path` and the engine `model` are filled in based on the actual mounting path:

```text
/mnt/obs/motor/                     # Example: path where the OBS directory is mounted in the container
└── config/                         # Motor configuration (containing user_config.json and env.json)
    ├── user_config.json
    └── env.json
```

![File storage mounting example: set Storage Type to Object Storage OBS - Object Bucket, enter the OBS directory containing user_config.json and env.json in Storage Address, and enter /mnt/obs/motor/config in Mount Path (the mounting path can be customized, as long as it is consistent with --config_dir of the startup command)](../../../../zh/user_guide/deployment/docker/imgs/modelarts_obs_mount.png)

Sources of `user_config.json` and `env.json`: select the repository typical configuration directory `model_configs/vllm/models/<model>/<device model>/` that matches the model and device model, and copy the `user_config.json` and `env.json` in it to the `config/` directory of OBS (which is `/mnt/obs/motor/config/` after mounting). For the typical configuration entries of common models, see [Common Model Configurations](../README.md#common-models); when there is no corresponding typical configuration, see the [MindIE Motor configuration auto-generation guide](../../../../../model_configs/vllm/models/README.md) to generate `user_config.json` and `env.json`.

Modify the `user_config.json` of the selected typical configuration as the baseline, and confirm the following snippet (merge it into the typical configuration instead of replacing it as a whole):

```json
{
  "motor_deploy_config": {
    "image_name": "<*image name*>",
    "hardware_type": "<*device model, for example, 800I_A3*>",
    "weight_mount_path": "<*model weight mounting directory*>",
    "deploy_mode": "infer_service_set"
  },

  "motor_coordinator_config": {
    "scheduler_config": { "prefill_scheduler_type": "kv_cache_affinity" },
    "render_config": { "enable": true }
  },

  "kv_cache_store_config": { "backend": "memcache", "local_service_mode": "standalone" },

  "kv_conductor_config": { "http_server_port": 13333, "block_size": 128 }
}
```

| Configuration Item | Description |
| :--- | :--- |
| `weight_mount_path` and the engine `model` | Fill in based on the model weight directory mounted separately by the user (for example, `/mnt/weight/<model directory>`); `weight_mount_path` and `engine_config.model` of Prefill / Decode must be the same path |
| `render_config.enable` | Must be explicitly written under `motor_coordinator_config`; writing it at the top level does not take effect. When the `render` unit is not deployed, it must be explicitly set to `false` |
| `kv_conductor_config.http_server_port` | Switch for enabling KV scheduling, which must be explicitly filled in |
| `kv_conductor_config.block_size` | Must be consistent with the engine `block-size` |
| `kv-events-config` | Needs to be configured only in the Prefill section |
| `served_model_name` of P/D | The two must be exactly the same; otherwise, Render fails to start |
| `controller_api_port` / `observability_api_port` | **Do not need to be filled in**. When not filled in, `docker_deploy.py` automatically fills them as `2026`/`2027` |

### 1.4 Startup Commands

Copy the corresponding complete command below into the **"Startup Command"** field of the corresponding unit (the image must already contain MindIE Motor; see section 1.3 for the requirements). Replace `/mnt/obs/motor/config` in the command with the actual mounting path in section 1.3.

![Expanding the corresponding unit in unit configuration and entering the command in the Startup Command field (the figure shows the Coordinator + Controller unit as an example)](../../../../zh/user_guide/deployment/docker/imgs/modelarts_unit_command.png)

**Coordinator + Controller unit**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role coordinator,controller --required kv_store,kv_conductor,render
```

**Prefill unit**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role prefill --required coordinator,controller,kv_store,kv_conductor
```

**Decode unit**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role decode --required coordinator,controller,kv_store,kv_conductor
```

**KV scheduling unit (`kv_conductor`)**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role kv_conductor --required coordinator,controller,kv_store
```

**KV storage unit (`kv_store`)**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role kv_store --required coordinator,controller,kv_conductor
```

**Tokenization unit (`render`)**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role render
```

**PD colocation unit (optional, `union`)**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role union --required coordinator,controller,kv_store,kv_conductor
```

> [!NOTE]
>
> - **Do not write** `--start` (it is added automatically, and is removed if written), `--pod-ip`, `--nic-name`, or `--instance-name` (they are automatically generated by the discovery process, and writing them causes an error exit).
> - For the Prefill1 / Decode1 units added by 2P2D, copy the commands of the Prefill / Decode units.
> - Each role in `--required` corresponds to one address parameter. The discovery process supplements only the roles listed in `--required`, and one missing entry means one missing parameter: in addition to the role of the unit itself, `coordinator` and `controller` must be written for every unit (except the tokenization unit; the `render` unit does not need `--required`; in merged deployment, the two belong to the same unit, but `docker_deploy.py` performs non-empty verification on `--coordinator-ip` and `--controller-ip` respectively); when KV scheduling is enabled, the `kv_store` unit must include `kv_conductor`, and when pooling is enabled, the `kv_conductor` unit must include `kv_store`.
> - For other parameters and dependency rules, see [Detailed Description](./modelarts_role_discovery_pd_deployment_details.md).

### 1.5 Deployment Management Configuration

Fill in the following in **"Deployment Management Configuration"** at the bottom of the page:

- **Container protocol**: `HTTP` or `HTTPS`, which must be consistent with `motor_deploy_config.tls_config.infer_tls_config`.
- **Container port**: `1025` (the external inference port of the Coordinator, that is, the port of the first unit, Coordinator + Controller).
- **Deployment timeout**: `10` minutes recommended. The platform probes only the port of the first role unit (Coordinator + Controller). As long as this port is available, the deployment is considered complete. Therefore, the full duration of "waiting for peers + weight loading" does not need to be covered.

![Port settings example in deployment management configuration: main port (in-container listening port) 1025, protocol type HTTP](../../../../zh/user_guide/deployment/docker/imgs/modelarts_deploy_port.png)

Click **"Confirm Deployment"**. Health checks are not mandatory and can be configured as needed according to the [Detailed Description](./modelarts_role_discovery_pd_deployment_details.md); after the deployment is complete, verify according to the detailed description.
