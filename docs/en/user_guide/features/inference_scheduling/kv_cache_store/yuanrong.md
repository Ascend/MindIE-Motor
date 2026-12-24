# Yuanrong Backend Feature

## Feature Introduction

The Yuanrong backend implements KV pooling based on the open-source distributed caching system [openYuanrong datasystem](https://gitcode.com/openeuler/yuanrong-datasystem): Prefill instances write the KV Cache into the DRAM shared memory pool managed by the local Yuanrong Worker, and Decode instances read and reuse it across nodes, reducing repeated Prefill computation and improving inference throughput.

### Working Principle

Yuanrong is memory-centric and provides a distributed object cache for near-compute deployment, delivering high-performance KV reads and writes through shared-memory local affinity access and Lingqu affinity cross-machine, cross-device access. Yuanrong adopts a **distributed Master architecture**: the Workers in each P/D Pod are interconnected as peers, each serving as a metadata Master that manages its local resources, and complete node registration and health checks through an external ETCD. During Prefill, KV is written into the shared memory pool of the local Pod's Worker, and **nodes of multiple inference engines share the same pooled backend**. When retrieving data, the local node is accessed before other nodes to implement **local affinity access**. Each Worker broadcasts KV metadata block events when data is stored or removed, and Motor's kv-conductor calculates the KV affinity based on `backend_id` to implement **request-level KV Cache affinity scheduling**, routing requests preferentially to the node that already caches the prefix. In addition, Yuanrong supports using the **local NVMe SSD as the third-level cache** (HBM → DRAM → SSD), automatically demoting cold KV Cache to the SSD and retaining only hot data in memory. It also integrates UCM to **provide a fourth-level cache through high-performance distributed storage** (HBM → DRAM → SSD → storage), further increasing KV Cache capacity and inference performance.

### Core Features

Yuanrong provides a heterogeneous data object abstraction that supports key/value reads and writes and builds a tiered cache system composed of HBM, DRAM, and SSD, delivering high-performance, large-capacity, and easy-to-use distributed data access through the following key technologies:

- **Efficient D2D access**: Supports direct HBM data communication between cards, automatically manages dynamic link establishment, P2P communication operator scheduling, and load balancing to reduce cross-device transfer latency and simplify multi-card programming.
- **High-performance H2D/D2H access**: Uses memory huge-page aggregation and batched SDMA/RDMA operations to significantly improve the transfer efficiency of KB-level small data and achieve a per-card transfer throughput of up to 20 GB/s.
- **Zero-redundancy H2H copy**: Through the reuse mechanism of shared memory and communication memory, achieves zero-redundancy data copy between processes. A single URMA Write one-sided write operation can reach a transfer rate of 48 GB/s.
- **Cross-node H2D direct access**: Based on NPU NIC, supports direct access from host memory to device memory, avoiding data relay through HBM and reducing cross-machine access latency in scenarios such as KV Cache.
- **SSD capacity expansion and tiered management**: Automatically spills data to the SSD and intelligently schedules data migration and eviction between DRAM and SSD, achieving a balance between storage capacity and access performance.

### Constraints and Limitations

**Table 1** <a id="table001"></a>Hardware constraints

| Hardware | Dependency | Description |
|------|------|------|
| Atlas 800I A3 | <ul><li>HDK >= 25.2 </li><li>CANN >= 8.5.0</li></ul> | The Worker startup configuration uses the same format as A2. The engine communication environment must be configured according to the actual link (RoCE/HCCS) and the vllm-ascend version in use. See [KV Pool Deployment Guide](https://docs.vllm.ai/projects/ascend/en/latest/user_guide/feature_guide/kv_cache_pool_ascend_store.html). |
| Atlas 800I A2 | <ul><li>HDK >= 25.2</li><li>CANN >= 8.5.0</li></ul> | No additional environment variables are required. The general mandatory items are sufficient. |

## Using the Feature

### Environment Preparation

- A basic PD disaggregation inference service has been deployed with MindIE Motor and is running normally. See [PD Disaggregation Service Deployment](../../../deployment/README.md#k8s-pd-disaggregation).
- An external ETCD has been deployed, and its client address is reachable within the container network of the P/D Pods. For the ETCD deployment method, see [Yuanrong Deployment Guide](https://pages.openeuler.openatom.cn/openyuanrong-datasystem/docs/zh-cn/latest/deployment/deploy.html#etcd).

   ```bash
   # Verify connectivity
   etcdctl --endpoints "http://<etcd_ip>:<etcd_port>" endpoint health
   ```

### Usage Example

The following steps show how to configure and use the Yuanrong backend.

**Procedure**

1. Install Yuanrong.

   - Method 1: Install when starting the service.

   Obtain the Yuanrong wheel from [Yuanrong releases](https://gitcode.com/openeuler/yuanrong-datasystem/releases) and place it in a directory accessible inside the container, for example, `/mnt/yuanrong/`.

   Modify `boot.sh` to add a `pip install xxx.whl` command so that it is installed when the service starts:

   ```bash
   ...
   case "$ROLE" in
       "SINGLE_CONTAINER")
           source "$SCRIPT_DIR/all_combine_in_single_container.sh"
           ;;
       "encode"|"prefill"|"decode"|"union")
           # Install the Yuanrong whl package
           pip install /mnt/yuanrong/openyuanrong_datasystem-0.9.2-cp312-cp312-manylinux_2_35_aarch64.whl --force-reinstall -v

           source "$SCRIPT_DIR/engine.sh"
           ;;
       "controller")
           source "$SCRIPT_DIR/controller.sh"
           ;;
   ...
   ```

   - Method 2: Preinstall the Yuanrong whl package through `pip install` when building the Motor image.

2. Configure the `kv_transfer_config` of the P/D instances in `user_config.json`.

   `connectors[0]` is the P/D real-time transfer Connector, and `connectors[1]` is the pooled backend Store Connector (`AscendStoreConnector`, with `backend` set to `"yuanrong"`).

   - P instance (motor_engine_prefill_config):

     ```json
     "motor_engine_prefill_config": {
       "engine_type": "vllm",
       "engine_config": {
         "...": "...",
         "kv_transfer_config": {
           "kv_connector": "MultiConnector",
           "kv_role": "kv_producer",
           "kv_connector_extra_config": {
             "connectors": [
               {
                 "kv_connector": "MooncakeConnectorV1",
                 "kv_role": "kv_producer",
                 "kv_port": "30001"
               },
               {
                 "kv_connector": "AscendStoreConnector",
                 "kv_role": "kv_producer",
                 "kv_connector_extra_config": {
                   "backend": "yuanrong"
                 }
               }
             ]
           }
         }
       }
     }
     ```

   - D instance (motor_engine_decode_config):

     ```json
     "motor_engine_decode_config": {
       "engine_type": "vllm",
       "engine_config": {
         "...": "...",
         "kv_transfer_config": {
           "kv_connector": "MultiConnector",
           "kv_role": "kv_consumer",
           "kv_connector_extra_config": {
             "connectors": [
               {
                 "kv_connector": "MooncakeConnectorV1",
                 "kv_role": "kv_consumer",
                 "kv_port": "30002"
               },
               {
                 "kv_connector": "AscendStoreConnector",
                 "kv_role": "kv_consumer",
                 "kv_connector_extra_config": {
                   "backend": "yuanrong"
                 }
               }
             ]
           }
         }
       }
     }
     ```

   **Table 2** Description of the key kv_transfer_config parameters

   | Field | Description |
   |------|------|
   | kv_connector | Must be set to `"MultiConnector"`, which combines the transfer Connector and the Store Connector. |
   | kv_role | Set to `"kv_producer"` for P instances and `"kv_consumer"` for D instances. |
   | connectors[0] | The P/D real-time transfer Connector, responsible for KV Cache transfer between P/D instances. |
   | connectors[1] | The pooled backend Store Connector, responsible for reading from and writing to the shared KV pool. |
   | connectors[1].backend | Must be set to `"yuanrong"` and kept consistent with the global `kv_cache_store_config.backend`. |

3. Configure kv_cache_store_config (global configuration).

   `kv_cache_store_config` is the global configuration for KV pooling and is shared by the P/D instances. The Worker startup configuration example is as follows:

   ```json
   "kv_cache_store_config": {
     "backend": "yuanrong",
     "etcd_address": "xx.xx.xx.110:2379",
     "worker_port": 18481,
     "shared_memory_size_mb": 51200,
     "worker_launcher": {
       "start_args": [
         {"interleave": "0-7"},
         {"datasystem_home_dir": "/home/yuanrong"},
         {"timeout": 90}
       ],
       "worker_args": [
         {"node_timeout_s": 20},
         {"node_dead_timeout_s": 30},
         {"log_only_write_info_file": false},
         {"arena_per_tenant": 1},
         {"enable_huge_tlb": false}
       ]
     }
   }
   ```

   NodeManager assembles this configuration into:

   ```bash
   dscli start \
     --interleave 0-7 \
     --datasystem_home_dir /home/yuanrong \
     --timeout 90 \
     -w \
     --worker_address ${POD_IP}:18481 \
     --etcd_address xx.xx.xx.110:2379 \
     --shared_memory_size_mb 51200 \
     --node_timeout_s 20 \
     --node_dead_timeout_s 30 \
     --log_only_write_info_file false \
     --arena_per_tenant 1 \
     --enable_huge_tlb false
   ```

   **Table 3** Configuration parameter description

   | Configuration Item | Type | Value Range | Mandatory/Optional | Default Value | Description |
   |--------|-----|----------|-----------|--------|------|
   | backend | string | `"yuanrong"` | Mandatory when using the Yuanrong backend | — | Must be explicitly set to `"yuanrong"` to activate the Yuanrong Worker service. |
   | etcd_address | string | `host:port` | Optional | `""` | ETCD address. It can be left empty or omitted; at runtime the `ETCD_ADDRESS` environment variable takes priority, and the Worker fails to start when both are empty. |
   | worker_port | int | 1 to 65535 | Mandatory | — | Worker listening port. It must not be occupied by other processes in the Pod. |
   | shared_memory_size_mb | int | Positive integer | Mandatory | — | Upper limit of the Worker shared memory pool (DRAM), in MB. |
   | worker_launcher.start_args | array[object] | — | Optional | `[]` | dscli's own parameters (NUMA policy, home directory, timeout, etc., such as `interleave`, `d`, `t`) inserted in order between `dscli start` and `-w`. |
   | worker_launcher.worker_args | array[object] | — | Optional | `[]` | datasystem_worker parameters (reliability, logging, performance, etc., such as `node_timeout_s`, `enable_huge_tlb`) inserted in order after the Motor-managed parameters. |

   >[!NOTE]NOTE
   >- Each array element can contain only one parameter name and value; the array order is the command-line order, and parameters with the same name can be repeated.
   >- Parameter names do not carry `-`: a single-character name automatically generates a short parameter (for example, `{"d": "/home/yuanrong"}` → `-d /home/yuanrong`), and other names automatically generate long parameters.
   >- Strings, numbers, and boolean values are converted into a single argv value; boolean values use lowercase `true`/`false`.
   >- `null` represents a valueless switch; an array value represents one parameter followed by multiple values.
   >- `w`, `worker_address`, `etcd_address`, and `shared_memory_size_mb` are Motor-reserved parameters; configuring them causes an error during deployment validation or NodeManager parsing.
   >- The startup parameters must match the Yuanrong version installed in the container. Verify them with `dscli start --help`; for the complete parameter description, see [dscli command-line parameters](https://gitcode.com/openeuler/yuanrong-datasystem/blob/master/docs/source_zh_cn/deployment/dscli.md).

   The native Yuanrong parameters that appear in the usage example are described as follows:

   **Table 4** Native Yuanrong parameters in the usage example

   | Parameter | Configuration Location | Type | Default Value | Description |
   |------|----------|------|--------|------|
   | interleave | start_args | string | Not configured | NUMA memory interleaving policy. The value follows the numactl node syntax (`0`, `0,1`, `0-7`, `all`); for large shared memory scenarios, interleaving across all NUMA nodes is recommended. |
   | datasystem_home_dir (short parameter `d`) | start_args | string | dscli current directory | Base path. Relative paths in the configuration are converted to absolute paths based on this directory; an overly long current directory path may cause the Worker to fail to start, so explicitly specifying a shorter directory is recommended. |
   | timeout (short parameter `t`) | start_args | int | 90 | Maximum time (in seconds) for `dscli` to wait for the service to become ready. |
   | node_timeout_s | worker_args | int | 60 | Node heartbeat timeout (in seconds). It must be no less than 1. |
   | node_dead_timeout_s | worker_args | int | 300 | Node death determination window (in seconds). If the heartbeat is not restored within the timeout, the node is marked as dead; it must be greater than `node_timeout_s`, otherwise Worker startup validation fails. |
   | log_only_write_info_file | worker_args | bool | true | Whether to generate only INFO log files (an INFO file always contains all log levels). When set to `false`, WARNING/ERROR log files are also generated. |
   | arena_per_tenant | worker_args | int | 16 | Number of shared memory allocators per tenant, in the range [1, 32]. Multiple allocators improve first-allocation performance, but each allocator consumes an additional fd. |
   | enable_huge_tlb | worker_args | bool | false | Shared memory huge-page switch. When enabled, the shared memory is mapped as 2 MiB huge pages, reducing page table overhead. For the enabling constraints and prerequisites, see [Tuning Recommendations](#tuning-recommendations). |

4. Deploy the service.

   ```bash
   cd examples/deployer

   # Method 1: Specify the configuration directory (recommended)
   python deploy.py --config_dir ../infer_engines/vllm

   # Method 2: Specify the configuration files separately
   python deploy.py --user_config_path ../infer_engines/vllm/user_config.json --env_config_path ../infer_engines/vllm/env.json
   ```

   If the command reports that the Inference TLS and API Key security prechecks did not pass, complete the security configuration as described in [Pre-deployment Security Precheck](../../../deployment/k8s/README.md#deployment-security-precheck). Append `--skip-check` to the end of the original command only when the existing configuration needs to be kept in an isolated test environment.

   When the deployment command finishes, `all deploy end.` and `Deploy complete.` appear in the log.

   >[!NOTE]NOTE
   >The commands above use `../infer_engines/vllm` as an example configuration directory. Modify `user_config.json` in that directory as described above and prepare `env.json` first. When using another directory, replace `../infer_engines/vllm` in both commands with the actual configuration directory.

   **After deployment**:

   - The generated deployment resources do not include a kv-store role/Pod (Yuanrong has no central kv-store); the ETCD is provided externally.
   - When `etcd_address` is configured, the `ETCD_ADDRESS` environment variable is injected into the engine Pods.
   - In each P/D Pod, NodeManager starts the Worker before the engine starts, and `Starting Yuanrong Worker: dscli start ...` and `Yuanrong Worker is ready at <POD_IP>:18481` appear in the log in sequence.

### Feature Verification

Verify whether the Yuanrong backend is configured successfully in the following ways:

1. Check the NodeManager startup log.

   ```bash
   kubectl logs <prefill/decode-pod-name> -n <namespace> | grep -i "Yuanrong Worker"
   ```

   Expected output:

   ```output
   Starting Yuanrong Worker: dscli start ...
   Yuanrong Worker is ready at <POD_IP>:18481
   ```

   If the ready log appears and there is no `is not ready yet ... after prepare` warning, the Worker became ready before the engine started.

2. Confirm the Worker process and port in the Pod.

   ```bash
   kubectl exec -it <prefill/decode-pod-name> -n <namespace> -- bash -c "ps -ef | grep datasystem | grep -v grep; ss -tlnp | grep <worker_port>"
   ```

   Expected output: a `datasystem_worker` process exists, and `<POD_IP>:<worker_port>` is in the listening state.

3. Query the Worker registration and health status in ETCD.

   ```bash
   kubectl exec -it <prefill/decode-pod-name> -n <namespace> -- dscli query cluster --etcd_address <etcd_address>
   ```

   Expected output JSON: `status` is `OK`, the `nodes` array contains the `worker_address` of each P/D Pod, `health` is `HEALTHY`, and `state` is `ACTIVE`.

4. Send inference requests to verify KV writes and reuse.

   ```bash
   curl -X POST http://<service IP>:<service port>/v1/chat/completions \
        -H "Content-Type: application/json" \
        -d '{"model":"<model_name>","messages":[{"role":"user","content":"<the same long prefix and question>"}]}'
   ```

   Send two consecutive requests containing the same long prefix; both should return HTTP 200 and a normal inference response. At the same time, check that KV write and read records appear in the Yuanrong logs (the client log directory `<Motor log root directory>/yuanrong/<ROLE>/client` and the Worker logs). Successful requests alone do not prove that KV pooling has taken effect.

## Tuning Recommendations

| Scenario | Key Parameter | Recommended Value | Description |
|------|----------|----------|------|
| General | `shared_memory_size_mb` | 1.5 to 2 times the estimated KV Cache size of the model | Upper limit of the Worker DRAM pool. A value that is too small causes frequent cache eviction, while a value that is too large squeezes container memory and may even be OOM-killed. |
| Multiple NUMA nodes + large shared memory | `interleave` in `start_args` | Across all NUMA nodes (for example, `"0-7"` or `"all"`) | Memory interleaving allocation, avoiding a large block of shared memory concentrated on a single NUMA node that causes memory imbalance; the value follows the numactl node syntax. |
| Large shared memory pool | `enable_huge_tlb` in `worker_args` | `true` | Enables shared memory huge pages: the shared memory is mapped as 2 MiB huge pages (hugetlbfs), reducing page table overhead and improving memory access performance. The prerequisite is that the node has reserved enough huge pages (`/proc/sys/vm/nr_hugepages`; when used with `interleave` interleaving, every NUMA node participating in the interleaving must reserve them). If the reservation is insufficient, the Worker fails to start. |
| Slow Worker startup | `timeout` in `start_args` (short parameter `t`) | Increase it according to the actual startup time, for example, 120 | Maximum time (in seconds) for `dscli` to wait for the service to become ready, defaulting to 90. This value does not change NodeManager's 30-second readiness wait time. |
| Fast fault awareness | `node_timeout_s` / `node_dead_timeout_s` in `worker_args` | Reduce them as needed | Node timeout and death determination windows; `node_dead_timeout_s` must be greater than `node_timeout_s`. |
| Troubleshooting | `log_only_write_info_file` in `worker_args` | `false` | Additionally generates WARNING/ERROR level log files to facilitate problem location. |
| Long sequences / high concurrency | Container memory and shared memory | Cover `shared_memory_size_mb` plus the engine and Worker overhead | Adjust through `motor_deploy_config.dshm_size` for K8s and through `--shm-size` for Docker deployment. |

**Parameter interaction description**:

- `shared_memory_size_mb` interacts with the container memory limit: when the value approaches the container's available memory, the Worker may fail to allocate shared memory or be OOM-killed, so the container memory must be adjusted accordingly.
- `node_dead_timeout_s` must be greater than `node_timeout_s`; otherwise the Worker refuses to start.
- After `enable_huge_tlb` is enabled, Yuanrong forces `arena_per_tenant=1` and `enable_fallocate=false` (explicit configuration is overridden), and the shared memory mapping size is rounded up to 2 MiB. When the kernel does not support `MFD_HUGETLB`, this switch does not take effect, and the Worker records a WARNING and runs with normal pages.
- Motor waits up to 30 seconds for the Worker to become ready before the engine starts: after the timeout, NodeManager records the `is not ready yet ... after prepare` warning, and the engine's first connection may fail. Increasing `timeout` in `start_args` (short parameter `t`) only extends dscli's wait time and cannot extend Motor's readiness wait time. Check the ETCD connectivity, startup parameters, and container resources together with the Worker startup logs.

>[!NOTE]NOTE
>The configurations above are for reference only. The actual optimal configuration depends on the model size, concurrency, and node resources, and it is recommended to test and tune them according to the actual scenario. For the complete parameter description of Yuanrong, see [Worker Configuration Items](https://gitcode.com/openeuler/yuanrong-datasystem/blob/master/docs/source_zh_cn/deployment/dscli.md).

## FAQs

### No Yuanrong Worker Process in the Pod

**Problem Description**

After deployment, the `datasystem_worker` process is not found in the Pod, and the Yuanrong client on the engine side fails to initialize.

**Cause Analysis**

Yuanrong is not installed in the image, or `dscli` is not in `PATH`; or the parameters in `start_args` / `worker_args` do not match the Yuanrong version installed in the image, causing `dscli` to exit with an error.

**Solution**

1. Check the `Starting Yuanrong Worker` message and the `dscli` error output that immediately follows it in the NodeManager log:

   ```bash
   kubectl logs <prefill/decode-pod-name> -n <namespace> | grep -A 5 "Starting Yuanrong Worker"
   ```

2. Confirm that `dscli` can be executed in the image:

   ```bash
   kubectl exec -it <prefill/decode-pod-name> -n <namespace> -- dscli --version
   ```

3. Verify with `dscli start --help` whether each parameter in `start_args` / `worker_args` is supported by the current version, remove the unsupported parameters, and redeploy.

### Missing ETCD Address Is Reported

**Problem Description**

The NodeManager log or deployment alarm reports that the ETCD address is missing, and the Worker fails to start.

**Cause Analysis**

Both the container environment variable `ETCD_ADDRESS` and `kv_cache_store_config.etcd_address` are empty, so the Worker cannot register with ETCD.

**Solution**

1. Configure the address in `kv_cache_store_config.etcd_address` and redeploy; the deployer injects it into the `ETCD_ADDRESS` of the engine Pods.
2. Alternatively, inject `ETCD_ADDRESS` in the container startup environment; when both exist, the environment variable takes priority.
3. Confirm that ETCD is reachable within the container network:

   ```bash
   kubectl exec -it <prefill/decode-pod-name> -n <namespace> -- dscli query cluster --etcd_address <etcd_address>
   ```

### Engine Fails to Connect to the Worker Address

**Problem Description**

The engine log reports a failure or timeout connecting to `${POD_IP}:18481`.

**Cause Analysis**

The Worker failed to listen on the port (startup failure or still initializing), or `worker_port` is occupied by another process in the Pod.

**Solution**

1. Confirm that `Yuanrong Worker is ready at <POD_IP>:<worker_port>` has appeared in the NodeManager log.
2. Confirm the port listening state in the Pod:

   ```bash
   kubectl exec -it <prefill/decode-pod-name> -n <namespace> -- ss -tlnp | grep <worker_port>
   ```

3. Confirm that the Worker command contains the automatically generated `--worker_address` (check the full command printed by `Starting Yuanrong Worker` in the NodeManager log), and that the address is listening in the Pod.
4. If `is not ready yet ... after prepare` appears in the log, see the description of the two-layer readiness wait time in [Tuning Recommendations](#tuning-recommendations).

### Deployment Validation Reports Reserved Parameter Errors

**Problem Description**

An error is reported when `deploy.py` runs or NodeManager parses the configuration, indicating `contains Motor-managed argument` or `contains unsupported fields`.

**Cause Analysis**

Motor-reserved parameters (`w`, `worker_address`, `etcd_address`, `shared_memory_size_mb`) are configured in `start_args` / `worker_args`, or `worker_launcher` / `kv_cache_store_config` contains unsupported fields (such as `executable` or a top-level `worker_args`).

**Solution**

1. Remove the reserved parameters from `start_args` / `worker_args`; Motor places these parameters in the correct position, and address-related information is configured through the top-level `kv_cache_store_config` fields (`etcd_address`, `worker_port`, `shared_memory_size_mb`).
2. Confirm that `worker_launcher` contains only the two fields `start_args` and `worker_args`.
3. Redeploy after making the changes.

### Worker Restarts Repeatedly or Is OOM-Killed

**Problem Description**

`Yuanrong Worker died` / `Failed to restart Yuanrong Worker` appears repeatedly in the NodeManager log, or the Worker process is OOMKilled.

**Cause Analysis**

`shared_memory_size_mb` is close to or exceeds the container's available memory, so the Worker fails to allocate shared memory or is terminated by the system; NodeManager keeps retrying to start it with exponential backoff (starting at 10 seconds, up to 5 minutes).

**Solution**

1. Lower `shared_memory_size_mb`, or increase the container memory (adjust `motor_deploy_config.dshm_size` for K8s and increase `--shm-size` for Docker deployment) and redeploy.
2. Check the log of the OOMKilled Worker to confirm the root cause: if `Last State` in `kubectl describe pod <pod-name> -n <namespace>` shows `OOMKilled`, it indicates insufficient memory.
