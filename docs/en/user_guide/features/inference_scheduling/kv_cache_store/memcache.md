# MemCache Backend Feature

## Feature Introduction

MemCache is the default KV pooling backend of MindIE Motor. It implements cross-request KV Cache reuse based on the preinstalled [memcache_hybrid](https://gitcode.com/Ascend/memcache), improving the cache hit rate and reducing TTFT. For the incremental configuration of Ascend 950PR&950DT products in cross-SuperPoD scenarios (UB_RTP / UBoE / 1825 NIC Host RoCE), see [MemCache Deployment Guide for Ascend 950PR&950DT Products in Cross-SuperPoD Scenarios](memcache_950.md).

### Working Principle

MemCache consists of a centralized `MetaService` (managing global metadata) and a `LocalService` running on each engine node (managing the local DRAM pool). `LocalService` supports two deployment modes: in-process (`inprocess`) and standalone process (`standalone`). After the optional KV Events broadcast is enabled, `MetaService` publishes pooling-layer (DRAM / SSD) block events (carrying the `backend_id` of the node where they reside) through ZMQ, which join the `kv-conductor` index together with engine-side events, so that the Coordinator can preferentially route requests to the local node where the cache resides and reduce cross-node fetching. After the optional UBSIO is enabled, cold data can be demoted to the local NVMe SSD, forming an HBM → DRAM → SSD three-level cache.

### Core Features

- **LocalService dual modes**: supports `inprocess` (integrated in the vLLM process, simple to deploy) and `standalone` (a standalone process started and guarded by NodeManager, with better memory isolation).
- **KV Events broadcast (for cache-aware scheduling)**: `MetaService` broadcasts pooling-layer KV block events through ZMQ and identifies the node where the data resides (`backend_id`). After joining `kv-conductor`, it lets the Coordinator preferentially hit the local cache and reduce cross-node read overhead.
- **SSD three-level cache (UBSIO)**: connects a locally dedicated NVMe SSD to expand the total cache capacity, taking over cold KV Cache evicted from DRAM and extending the cache retention period.
- **Multi-service `kv_store` sharing**: supports reusing `kv_store` across inference services. Configure `target_job_id` to point to the `kv_store` of the target service, reducing duplicate cache overhead.

### Constraints and Limitations

| Constraint Dimension | Requirement |
|----------|------|
| Hardware | Supports the Atlas 800I A2, Ascend 950PR products, and the Atlas 800I A3 super-node server. |
| Deployment scenario | Only the PD disaggregation deployment scenario is supported. |
| Engine | Only the vLLM inference engine is supported. |
| Deployment mode | The Atlas 800I A2 fixedly uses `inprocess`. The Atlas 800I A3 super-node server supports `inprocess` and `standalone` (recommended; explicitly set `standalone` to enable the standalone process). Ascend 950PR products use `inprocess` by default; in a standalone Kubernetes vLLM engine Pod in a Device UB environment, they support explicitly setting `standalone` (pure DRAM pool). |
| Software dependency | Basic capabilities are ready to use out of the box (`memcache_hybrid` is preinstalled); enabling KV Events broadcast requires `memcache_hybrid` v1.2.0 or later. |
| Other limitations | The minimum pooling granularity is 128 tokens (shorter prompts are not pooled); a new write must first allocate contiguous space in DRAM. |

## Feature Usage

### Environment Preparation

The basic P/D disaggregation service has been deployed and runs normally (`memcache_hybrid` is preinstalled in the MindIE Motor image, requiring no additional installation).

If huge pages are used for deployment, check the capacity on each node that provides the DRAM pool according to the actual page size:

- **A2/A5 (Linux HugeTLB)**: run `ls /sys/kernel/mm/hugepages` to view the supported page sizes. Taking 2 MiB as an example, read `nr_hugepages` and `free_hugepages` under `/sys/kernel/mm/hugepages/hugepages-2048kB/` to check the total and free page counts respectively. The free capacity equals the number of free pages multiplied by the single-page size.
- **A3 (when the memory-semantics HDK is used)**: run `ls /proc/ka/rsv_mem/` to view the page size provided by the driver. Taking 1 GiB as an example, read `/proc/ka/rsv_mem/1GB_gran/allocated` to check the actual allocated and used block counts of each NUMA node and the whole machine.

For the steps to adjust the reserved capacity, see [MemFabric Huge Page Configuration](https://memfabric-hybrid.readthedocs.io/zh-cn/latest/wiki/user_guide/memory_transport/).

### Usage Example

On the basis of the P/D disaggregation service deployment, complete steps 1–3 first to enable the basic DRAM pooling; complete the optional configuration of steps 4–6 as needed; finally deploy the service according to step 7.

**Procedure**

1. Configure the LocalService communication protocol

   Open `mmc-local-inprocess.conf` and `mmc-local-standalone.conf` in the `examples/deployer/startup/roles/kv_store_backends/memcache/` directory, and set `ock.mmc.local_service.protocol` in both files to the value corresponding to Table 1 according to the hardware and networking mode.

   **Table 1** LocalService communication protocol selection

   | Hardware Platform | Networking Scenario | `ock.mmc.local_service.protocol` |
   | --- | --- | --- |
   | Atlas 800I A2 | RoCE | `device_rdma` |
   | Atlas 800I A3 super-node server | HCCS | `device_sdma` |
   | Ascend 950PR products | Device UB | `device_urma` |
   | Ascend 950PR products | 1825 NIC / Host RoCE | `device_rdma` |
   | Ascend 950PR products | UB_RTP | `device_ub_rtp` |
   | Ascend 950PR products | UBoE | `device_uboe` |

   >[!NOTE] NOTE
   >When Ascend 950PR products select `standalone` in a Device UB environment, the standard deployment script (`common.sh`) automatically writes the protocol and deployment mode of the two runtime files as `ock.mmc.local_service.protocol = device_urma` and `ock.mmc.local_service.deployment_mode = standalone`. When deploying manually and bypassing the script, the protocols of the two files must be consistent; when using `host_shm:device_urma`, both files must explicitly set `deployment_mode=standalone`, while the legacy `device_urma` configuration can omit this field.

2. Select `local_service_mode`, and configure the DRAM capacity and `kv_cache_store_config`

   First select the `local_service_mode` supported by the current hardware according to Table 2, and then configure the DRAM capacity and `user_config.json` according to the corresponding mode.

   **Table 2** `local_service_mode` hardware support

   | Hardware Platform | Supported `local_service_mode` |
   | --- | --- |
   | Atlas 800I A2 | `inprocess` |
   | Atlas 800I A3 super-node server | `inprocess` / `standalone` (recommended) |
   | Ascend 950PR products | `inprocess` (default) / `standalone` (only Device UB pure DRAM pool) |

   **`inprocess` mode configuration**

     1. Configure the DRAM capacity (the default value in `mmc-local-inprocess.conf` is `0GB`):
        - Atlas 800I A2 and Atlas 800I A3 super-node server: set `ock.mmc.local_service.dram.size` to the DRAM capacity of each worker, and it must be greater than 0, for example `16GB`.
        - Ascend 950PR products: keep `0GB` in `mmc-local-inprocess.conf`. The startup script replaces it with `motor_common_env.MMC_A5_INPROCESS_DRAM_SIZE` in `env.json`; if this value is not configured, `16GB` is used.
     2. Configure `kv_cache_store_config` at the top level of `user_config.json` (`local_service_mode` can be omitted or set to `"inprocess"`):

        ```json
        "kv_cache_store_config": {
          "backend": "memcache"
        }
        ```

   **`standalone` mode configuration**

     1. Configure the DRAM capacity in the two `.conf` files respectively:
        - `mmc-local-inprocess.conf` (vLLM worker client): keep `ock.mmc.local_service.dram.size = 0GB`.
        - `mmc-local-standalone.conf` (standalone LocalService process): set `ock.mmc.local_service.dram.size` to a positive capacity; for A3, configure it as needed (for example `100GB`).
     2. Configure `kv_cache_store_config` at the top level of `user_config.json` (must explicitly set `"local_service_mode": "standalone"`):

        ```json
        "kv_cache_store_config": {
          "backend": "memcache",
          "local_service_mode": "standalone"
        }
        ```

     >[!NOTE] NOTE
     >Supplementary notes for enabling Device UB `standalone` on Ascend 950PR products:
     >- Only a pure DRAM pool is supported (SSD is not enabled).

   **Table 3** `kv_cache_store_config` parameter description

   | Configuration Item | Type | Value | Mandatory | Description |
   | --- | --- | --- | --- | --- |
   | `backend` | string | `"memcache"` | Yes | Must be consistent with the `backend` in `AscendStoreConnector`. |
   | `local_service_mode` | string | `"inprocess"` / `"standalone"` | No | Select the mode supported by the current hardware according to Table 2. |
   | `mode` | string | `"combined"` | No | Must be configured as `"combined"` for the standalone DRAM pool scenario of A5 Device UB. |
   | `target_job_id` | string | The target service `job_id` | No | Reuses the `kv_store` of another inference service. For the configuration and fallback rules, see step 4. |

   **Supplementary configuration for A5 Device UB `standalone`**

   When P/D are deployed as separate Kubernetes vLLM engine Pods, in addition to the preceding configuration, the following is required:

   1. Add `"mode": "combined"` to `kv_cache_store_config` in `user_config.json`, and keep `motor_controller_config.fault_tolerance_config.enable_kv_migration` disabled. The `env.json` of P/D keeps the Device UB reference `ASCEND_LOCAL_COMM_RES={"version":"1.3"}`.
   2. The P/D Pods on the same node both mount the host directory `/run/mindie-motor/memcache` read-write to the same path in the container, and ensure that NodeManager has write permission on this directory.

3. Configure `kv_transfer_config` of the Prefill and Decode instances

   In `user_config.json`, modify `motor_engine_prefill_config.engine_config.kv_transfer_config` and `motor_engine_decode_config.engine_config.kv_transfer_config` respectively, and change the original single Connector configuration to `MultiConnector` in the following order:

   1. **Set the outer Connector**: set the outer `kv_connector` to `"MultiConnector"`, keep the original `kv_role` (`"kv_producer"` for Prefill and `"kv_consumer"` for Decode), and add the `kv_connector_extra_config.connectors` array. The original transport fields such as `kv_port` should be moved into the sub-Connector.
   2. **Keep the P/D real-time transfer configuration**: move the configuration of the original transfer Connector (including `kv_connector`, `kv_role`, `kv_port`, and custom parameters) to the first position of the array, `connectors[0]`. Select `MooncakeConnectorV1`, `MooncakeConnectorV2`, or `MooncakeHybridConnector` according to the model reference configuration and matching version; see [P/D Transfer Connector Selection](README.md#table_Connector).
   3. **Add the MemCache pooling configuration**: add `AscendStoreConnector` at the second position of the array, `connectors[1]`. Its `kv_role` remains consistent with the current instance, and set `"backend": "memcache"` in `kv_connector_extra_config`.

   The modified configuration example is as follows (using `MooncakeConnectorV2` as an example):

   - `motor_engine_prefill_config` (Prefill):

     ```json
     "motor_engine_prefill_config": {
       "engine_type": "vllm",
       "engine_config": {
         "...": "Model, parallelism, and other conventional configurations are omitted",
         "kv_transfer_config": {
           "kv_connector": "MultiConnector",
           "kv_role": "kv_producer",
           "kv_connector_extra_config": {
             "connectors": [
               {
                 "kv_connector": "MooncakeConnectorV2",
                 "kv_role": "kv_producer",
                 "kv_port": "30000"
               },
               {
                 "kv_connector": "AscendStoreConnector",
                 "kv_role": "kv_producer",
                 "kv_connector_extra_config": {
                   "backend": "memcache"
                 }
               }
             ]
           }
         }
       }
     }
     ```

   - `motor_engine_decode_config` (Decode):

     ```json
     "motor_engine_decode_config": {
       "engine_type": "vllm",
       "engine_config": {
         "...": "Model, parallelism, and other conventional configurations are omitted",
         "kv_transfer_config": {
           "kv_connector": "MultiConnector",
           "kv_role": "kv_consumer",
           "kv_connector_extra_config": {
             "connectors": [
               {
                 "kv_connector": "MooncakeConnectorV2",
                 "kv_role": "kv_consumer",
                 "kv_port": "30100"
               },
               {
                 "kv_connector": "AscendStoreConnector",
                 "kv_role": "kv_consumer",
                 "kv_connector_extra_config": {
                   "backend": "memcache"
                 }
               }
             ]
           }
         }
       }
     }
     ```

   **Table 4** `kv_transfer_config` key field description

   | Field | Mandatory | Description |
   | --- | --- | --- |
   | `kv_connector` | Yes | Fixed to `"MultiConnector"`, combining the real-time transfer and pooled backend two sub-Connectors. |
   | `kv_role` | Yes | `"kv_producer"` for Prefill and `"kv_consumer"` for Decode (the outer and each sub-Connector remain consistent). |
   | `connectors[0]` | Yes | The P/D real-time transfer Connector (such as `MooncakeConnectorV1` / `MooncakeConnectorV2` / `MooncakeHybridConnector`), **must be in the first position**. |
   | `connectors[0].kv_port` | Recommended | The starting port for P/D transfer listening, occupying consecutive ports by the number of NPUs in a single Pod (`kv_port` ~ `kv_port + card count - 1`); P/D should reserve enough spacing (such as `"30000"` and `"30100"`) to avoid conflicts on the same machine or across services. |
   | `connectors[1]` | Yes | `AscendStoreConnector`, responsible for reading and writing the shared KV pool, **must be in the second position**, and its `backend` must be configured as `"memcache"`. |

   >[!NOTE] NOTE
   >`engine_id`, the P/D parallel topology (`dp_size`/`tp_size`/`pp_size`) of `connectors[0]`, and the `lookup_rpc_port` of `AscendStoreConnector` are all automatically injected or overridden by Motor when the engine starts, so no manual configuration is required.

   In the A5 Device UB `standalone` scenario, if Decode needs to write the KV generated in the generation phase, keep the P→D real-time transfer sub-Connector in the Decode `MultiConnector`, and set the following parameters for the `AscendStoreConnector` sub-item:

   ```json
   {
     "kv_connector": "AscendStoreConnector",
     "kv_role": "kv_consumer",
     "kv_connector_extra_config": {
       "backend": "memcache",
       "use_layerwise": false,
       "consumer_is_to_load": true,
       "consumer_is_to_put": true,
       "save_decode_cache": true
     }
   }
   ```

4. (Optional) Configure multi-service `kv_store` sharing

   **Applicable scenario**: multiple Kubernetes inference services are deployed in the cluster, and a later service is expected to reuse the `kv_store` of an existing service. Skip this step if there is only one service or each service needs independent pooling.

   In the `user_config.json` of the later service, set `kv_cache_store_config.target_job_id` to `motor_deploy_config.job_id` of the existing service, and the repeated startup of the `MetaService` Pod can be avoided:

   ```json
   "kv_cache_store_config": {
     "backend": "memcache",
     "target_job_id": "service-a"
   }
   ```

   - The `deploy_mode` of the two services must be consistent. If `target_job_id` is not configured, its value is the same as the local `job_id`, the target is unavailable, or the `deploy_mode` of the two services is inconsistent, the deployer creates a new `kv_store` in the current namespace.
   - For the complete behavior description and multi-service examples, see [Sharing kv_store Among Multiple Services](README.md#step3).

5. (Optional) Enable KV Events broadcast <a id="kv-events-affinity"></a>

   **Applicable scenario**: the Coordinator needs to select Prefill nodes according to the DRAM / SSD pooled cache location. Skip this step if only basic MemCache pooling is needed and scheduling by cache location is not required.

   The following steps only configure the event broadcast and subscription address on the MemCache side. The cache-aware scheduling of Motor, including the Coordinator policy, `kv-conductor`, and engine-side events, must also be configured; for the complete steps and verification method, see [Pooling Affinity Configuration](../kvcache_affinity.md#pool-affinity). Before enabling, confirm that the `memcache_hybrid` version is not lower than v1.2.0. The procedure is as follows:

   **Step 1: Enable MetaService broadcast**

      Uncomment the "KV events broadcast" configuration block in `examples/deployer/startup/roles/kv_store_backends/memcache/memcache_meta_service.py` and fill in the parameters:
      - `kv_events_model_name`: fill in the model name (consistent with the `model_name` registered by P/U and the engine `served_model_name`; do not fill in the weight directory path).
      - `kv_events_block_size`: consistent with `kv_conductor_config.block_size`.

   **Step 2: Configure the subscription address**

      In `kv_conductor_config.pool_endpoint`, fill in the broadcast address, such as `"tcp://*:5557"` (`*` is automatically replaced with the `KVS_MASTER_SERVICE` domain; the port must be consistent with `kv_events_endpoint` and the port of the K8s Service `kv-events`, which defaults to `5557`).

   **Step 3: Make the configuration take effect**

      For the first deployment, continue with the subsequent steps to deploy. If enabling on an existing service, first run `python3 deploy.py --config_dir <configuration directory> --update_config` to sync the modified `memcache_meta_service.py` to the `motor-config` ConfigMap, and then restart the `kv_store` Pod.

   >[!NOTE] NOTE
   >`ock.mmc.local_service.backend_id` is automatically replaced by the startup script with the Pod IP of this node during deployment, so no manual configuration is required.

6. (Optional) Enable the SSD three-level cache

   **Applicable scenario**: the DRAM pooling capacity is insufficient to retain the required prefixes, and the node has an exclusive block device available for UBSIO. Skip this step if only DRAM pooling is needed or no block device is available.

   The A5 Device UB `standalone` shared pool uses pure DRAM and does not perform this step.

   Before enabling, also confirm that `deploy_mode` is set to `multi_deployment` (`InferServiceSet` discards `volumeDevices`); the available memory of the node must be greater than the sum of `ubsio.mem.size_in_gb × device_count` and the vLLM usage.

   **Step 1: Prepare block devices and StorageClass**

      Complete the cluster-side preparation according to [DRAM + SSD Multi-level Pooling Kubernetes Configuration Example](https://gitcode.com/Ascend/memcache/wiki):
      - Install `local-static-provisioner.yaml` (creating the StorageClass `memcache-ubsio-local` with `reclaimPolicy: Delete`).
      - Label the node with `memcache.io/ubsio-node`, and create symbolic links under `/mnt/local-pv/memcache-ubsio` pointing to an unpartitioned, unformatted exclusive bare disk (or a `losetup` image), so that the provisioner automatically creates a local PV with `volumeMode: Block`.

      >[!NOTE] NOTE
      >For a static PV that is created manually and whose reclaim policy is `Retain`, the PV stays in `Released` after the Pod is deleted; before rebuilding, manually clear `claimRef` to restore it to `Available`.

   **Step 2: Modify the engine template to add block device mounts**

      `examples/deployer` does not automatically generate `volumeDevices` yet, and each run of `deploy.py` regenerates the output YAML. In the input template `examples/deployer/yaml_template/engine_template.yaml`, add `volumeDevices` (engine-container level) and `volumes` (Pod level) according to the following hierarchy. `storageClassName` should have the same name as the StorageClass created in step 1 of this section; `storage` should not be larger than the actual PV capacity, otherwise the PVC stays in the Pending state:

      ```yaml
      spec:
        template:
          spec:
            containers:
              - name: mindie-server
                volumeDevices:
                  - name: ubsio0
                    devicePath: /dev/memcache-ubsio0   # in-container path, consistent with ubsio.disk.path
            volumes:
              - name: ubsio0
                ephemeral:
                  volumeClaimTemplate:
                    spec:
                      accessModes:
                        - ReadWriteOnce
                      storageClassName: memcache-ubsio-local
                      volumeMode: Block
                      resources:
                        requests:
                          storage: <DISK_SIZE>
      ```

   **Step 3: Enable UBSIO in the `.conf`**

      On the basis of the basic configuration, enable SSD only for the process that manages DRAM (`dram.size > 0`). `ubsio.disk.path` fills in the in-container path (multiple disks joined by colons, such as `/dev/memcache-ubsio0:/dev/memcache-ubsio1`):

      - **Atlas 800I A2 (`inprocess`)**: in `mmc-local-inprocess.conf`, add:

        ```ini
        ock.mmc.local_service.storage.enabled = true
        ubsio.disk.path = /dev/memcache-ubsio0
        ubsio.mem.size_in_gb = <UBSIO memory in GB>
        ubsio.wcache.evict_water_level = 0
        ubsio.wcache.disk_evict_water_level = 90
        ubsio.standalone.device_count = <endpoints × local_world_size, value 0 to 16>
        ```

      - **Atlas 800I A3 super-node server (`standalone`)**: keep `dram.size = 0GB`, `storage.enabled = false`, and `ubsio.disk.path =` in `mmc-local-inprocess.conf`; in `mmc-local-standalone.conf`, add:

        ```ini
        ock.mmc.local_service.dram.size = 2GB          # Increase as needed when concurrent writes are high to avoid insufficient contiguous space
        ock.mmc.local_service.storage.enabled = true
        ubsio.disk.path = /dev/memcache-ubsio0
        ubsio.mem.size_in_gb = 8
        ubsio.wcache.evict_water_level = 0
        ubsio.wcache.disk_evict_water_level = 90
        ubsio.standalone.device_count = 1
        ubsio.standalone.force_new_disk = false        # Set to true only for the first disk-clearing initialization; change back to false after success
        ```

7. Deploy the service

   After completing the mandatory configuration and the required optional configuration, run the following in the `examples/deployer` directory:

   ```bash
   python3 deploy.py --config_dir <configuration directory>
   ```

   >[!NOTE] NOTE
   >Long-sequence requests occupy a large amount of shared memory. If the Decode instance reports `shm_crash`, increase `dshm_size` in `motor_deploy_config` of `user_config.json` to exceed the default `256Gi` (for example `"512Gi"`), and then redeploy.

### Verifying the Feature

1. **Basic pooling and LocalService**
   - There is no `"backend"` loading error or `"memcache"` initialization failure log in the startup log.
   - `inprocess` mode: the DRAM pool allocation information is visible in the vLLM log.
   - `standalone` mode: run `ps -eo pid,ppid,etime,args` in the engine Pod to confirm that each Pod providing a pool segment has a standalone `LocalService` whose parent process is NodeManager, and the NodeManager log contains `Starting standalone LocalService` (on the Atlas 800I A3 super-node server, each engine Pod has one, and one `Start boostio success` and one `bm register succeed` appear in sequence; for Ascend 950PR products, two Pods of a same-machine 1P1D have one standalone process in total, and each machine of a cross-machine 1P1D has one; you can check the registered pool segment count and capacity through `/query_segment` of MetaService; after only restarting the vLLM engine, the existing pool segments and KV remain usable).
   - A5 Device UB `standalone`: on the target image, use at least two NPUs to write identifiable KV, and record the object identifier, rank, size, and content digest; after only restarting the engine, check the provider PID, rank, and read-back digest. When verifying Decode writes, enable the Connector switches above and generate complete new blocks, and check the successful `ClientBatchPut` records of P/D and the read-back digest of the same key.
2. **KV Events (if enabled)**
   - At the default `info` log level, search `"ZMQ subscriber starting"` in the `kv-conductor` log to confirm that the subscriber has started; to confirm that MemCache event batches have been received and parsed, set the `kv-conductor` log level to `debug` (for example, configure `RUST_LOG=info,kv_conductor=debug`) and then search `"kv_event parsed backend=memcache"`.
   - To verify scheduling hits, see [Pooling Affinity Acceptance](../kvcache_affinity.md#pool-affinity-validation) to check the `/workers` registration status and the `cpu_blocks` / `disk_blocks` returned by the query.
3. **SSD three-level cache (if enabled)**
   - Log verification: search `storage.enabled` and `InitUbsIo`, and confirm that `storage.enabled=true` and `InitUbsIo success` are output, with no I/O error, `No free standalone disk slot`, or `Invalid value for ubsio.standalone.device_count`.
   - Read/write sector verification:
     1. In the engine container, run `ls -l /dev/memcache-ubsio0` to get the major/minor device number `MAJ:MIN`, and view `/sys/dev/block/MAJ:MIN/stat` (the third column is read sectors and the seventh column is write sectors, each sector being 512B).
     2. The cache policy is `WRITE_BACK`: sending a new prefix of no fewer than 128 tokens triggers an increase in write sectors (rereading before DRAM eviction yields a 0 increment for both read and write sectors); after the total prefix exceeds `dram.size` and eviction occurs, reread the first prefix and observe that **read sectors increase while the write sector increment is 0**, indicating that the read-back hits the SSD.

## FAQ

### After KV Events Is Enabled, No Subscription Success Information Appears in the kv-conductor Log

**Problem Description**

After KV eEents broadcast is enabled according to the steps, `"subscribe kv_events success"` or a similar keyword does not appear in the kv-conductor log.

**Cause Analysis**

The port of the broadcast address configured in `pool_endpoint` is inconsistent with `kv_events_endpoint` in `memcache_meta_service.py`, or `kv_events_model_name` / `kv_events_block_size` does not match the values registered in `kv_conductor_config`.

**Resolution Steps**

1. Confirm that the port in `kv_conductor_config.pool_endpoint` is consistent with `kv_events_endpoint` in the script.
2. Confirm that `kv_events_model_name` fills in the model name (consistent with the `model_name` registered by P/U; do not fill in the `model_path` weight directory), and that `kv_events_block_size` is consistent with `kv_conductor_config.block_size`.
3. Restart kv_store for the configuration to take effect.

### KV Events Cannot Be Subscribed When MultiConnector Is Used

**Problem Description**

When `MultiConnector` is used as `kv_transfer_config.kv_connector`, engine offload events cannot reach kv-conductor, and the two-phase matching always lacks the engine side.

**Cause Analysis**

The vLLM upstream `MultiConnector` still does not implement `get_kv_connector_kv_cache_events()`. The `AscendMultiConnector` of the older vLLM-Ascend (matching vLLM 0.20.2–0.26.0) also lacks sub-connector event proxying, so the KV events collected by the worker-side `AscendStoreConnector` are silently discarded. vLLM-Ascend **0.30.0 and later** has this method built in, so the official matching image no longer has this problem.

**Resolution Steps**

1. Confirm the vLLM-Ascend version in the image. **0.30.0 / 0.32.0 do not need a patch**; instead, check the MetaService broadcast, `pool_endpoint`, and `kv_events_model_name` (if DeepSeek-V4 runs on `vllm_ascend 0.30.0` and `zmq_pool > 0` but `tier="cpu" = 0` occurs, see the next section for troubleshooting).
2. Only when the engine is vLLM 0.20.2–0.26.0, apply `examples/deployer/patch/vllm_ascend_multi_connector_kv_events.patch`, and then restart the service.

<a id="vllm-ascend-030-deepseek-v4-cpu-zero"></a>

### zmq_pool Events Increase but tier="cpu" Stays 0 on vllm_ascend 0.30.0 + DeepSeek-V4

**Problem Description**

When DeepSeek-V4 is deployed on a `vllm_ascend 0.30.0` image (for example, with engine configuration `block-size: 32` or `PCP > 1`) and MemCache shared-pool affinity scheduling is enabled, `kv_conductor_events_total{source="zmq_pool",status="applied"}` in the KV Conductor `/metrics` keeps increasing, but `kv_conductor_index_blocks{tier="cpu"}` and the `cpu_blocks` / `cpu_global_hit` returned by queries always stay `0`.

**Cause Analysis**

Building the CPU index in the KV Conductor requires a two-phase match of "engine offload events + MemCache pool confirmation events". Because PR `!1529` skips the AscendStore runtime patch for the official `vLLM 0.30.0` in `examples/deployer/patch/patch_apply_ascend_store_connector.py` (the script matches `TARGET_VLLM_VERSIONS` by the `vllm` package version, while the original patch was written against the `v0.30.0rc2` source context and cannot be applied directly to the official `0.30.0` image), `vLLM / vLLM-Ascend 0.30.0` lacks the AscendStore CPU offload event patch for the DeepSeek-V4 hybrid KV compression granularity (`block-size: 32` aligned to the C4 main group `128`) and the `PCP > 1` scenario. As a result, engine-side offload events are missing or the granularity does not match, and the two-phase match cannot be completed.

**Resolution Steps**

1. **Recommended solution**: Upgrade to a matching **`vLLM / vLLM-Ascend 0.32.0` or later** image. `0.32.0` provides an adapted standalone patch set (`examples/deployer/patch/0.32.0/`) that is applied automatically by version during deployment; later images rely on the upstream native implementation (the `0.32.0/` patches are not applied).
2. **Temporary adaptation**: If you must stay on `vllm_ascend 0.30.0`, refer to the three AscendStore patches under `examples/deployer/patch/0.32.0/` (`vllm_ascend_store_metadata_infer_ratio.patch`, `vllm_ascend_store_connector_kv_events.patch`, `vllm_ascend_store_cpu_event_grain.patch`). Adapt and merge them against the `vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/` source in the image, restart the engine, and then confirm through `/metrics` that `kv_conductor_index_blocks{tier="cpu"} > 0`.

### SSD Does Not Take Effect After the Host Disk Path Is Written into ubsio.disk.path

**Problem Description**

`/dev/nvme0n1` or `/dev/loop0` is written in the conf, but the LocalService in the container cannot find the device, or the write sectors of the block device do not increase during requests.

**Cause Analysis**

`ubsio.disk.path` is an in-container path. Host devices must be mapped to `/dev/memcache-ubsio0` through `volumeDevices`. In addition, SSD is not opened when `dram.size = 0GB` for this process. In the Atlas 800I A3 super-node server standalone mode, this is the expected state of the worker client; whether SSD is opened depends on the standalone file loaded by LocalService. If the Atlas 800I A2 still uses `device_sdma` in the template, the protocol does not match the hardware.

**Resolution Steps**

1. The engine volume uses `ephemeral.volumeClaimTemplate` with `volumeMode: Block`. `storageClassName` has the same name as the StorageClass created in step 1; the MemCache example is `memcache-ubsio-local`. When the Pod is deleted, the PVC is deleted together, and the old PV first enters Released; the provisioner deletes the old PV according to the `reclaimPolicy: Delete` of the StorageClass and rediscovers it as Available. A static PV with manual `Retain` stays in Released. Set both `volumeDevices.devicePath` and `ubsio.disk.path` in the standalone file to `/dev/memcache-ubsio0`.
2. For the Atlas 800I A2, set `ock.mmc.local_service.protocol` to `device_rdma`, and let the process with `dram.size > 0` open the SSD. For the Atlas 800I A3 super-node server, set `dram.size` to greater than 0 and `storage.enabled` to `true` only in `mmc-local-standalone.conf`.
3. Use `multi_deployment` for `deploy_mode` to prevent InferServiceSet from dropping `volumeDevices`.
4. For the block device preparation method, see [DRAM + SSD Multi-level Pooling Kubernetes Configuration Example](https://gitcode.com/Ascend/memcache/wiki).

### After MemCache Pooling Is Enabled, Long-Sequence Requests Crash the Decode Instance with the shm_crash Error

**Problem Description**

After MemCache pooling is enabled, short requests can be inferred normally, but long-sequence requests crash the Decode instance, and `shm_crash` appears in the log.

**Cause Analysis**

The `/dev/shm` of the engine Pod is `256Gi` by default (Docker deployment defaults to `--shm-size=256g`). If the long-sequence load of MemCache pooling exceeds this capacity, the Decode side still crashes due to insufficient shm.

**Resolution Steps**

1. In `motor_deploy_config` of `user_config.json`, increase `dshm_size` to greater than `256Gi` (for example `"512Gi"`).
2. Redeploy for the `sizeLimit` of the `dshm` emptyDir (or `--shm-size` for Docker deployment) to take effect.
