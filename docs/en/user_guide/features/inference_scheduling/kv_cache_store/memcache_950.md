# Deployment Guide for MemCache Pooled Backend Service in Cross-SuperPoD Scenarios on 950 Series Servers

This document is divided into three chapters based on networking. Replace the node names, IP addresses, network ports, card numbers, hugepage, and hixlep directories with the actual values in your environment. For the feature description of the MemCache backend, see [MemCache Backend Features](memcache.md).

## Cross-SuperPoD Scenario (Parameter Plane Data Transmission Based on the 1825 NIC)

In the cross-SuperPoD scenario, when Ascend 950PR&950DT products use the 1825 NIC for parameter plane data transmission, configure the pooling service in your own deployment script by following the steps below. Replace the node name, IP, network port, card number, hugepage, and hixlep directory with the actual values in your environment.

This modification method does not support multiple containers on a single node. `deploy.py` and `delete.sh` do not need to be modified. When using only Docker, follow the [Single-Container Deployment Guide](../../../deployment/docker/single_container.md).

### Modify /etc/hixlep

When using RoCE, prepare the endpoint configuration file in `/etc/hixlep` on the host, and set `ascend_local_comm_res_path` in the `kv_connector_extra_config` on both the Prefill and Decode sides. The following is an example when DP is 4 and TP is 1 on both sides. Merge these fields into the existing `--kv-transfer-config`, and modify the parallelism according to the actual deployment.

```json
{
    "kv_connector_extra_config": {
        "prefill": {
            "dp_size": 4,
            "tp_size": 1
        },
        "decode": {
            "dp_size": 4,
            "tp_size": 1
        },
        "ascend_local_comm_res_path": "/etc/hixlep"
    }
}
```

When PD disaggregation is used together with KV pooling through MultiConnector, write `ascend_local_comm_res_path` in the `kv_connector_extra_config` of the outer MultiConnector, at the same level as the `connectors` list. Do not write it into the `kv_connector_extra_config` of a child connector. The worker reads the endpoint file from the outer KV transfer configuration. The parallelism of Prefill and Decode is still written in the configuration of the Mooncake P/D child connector.

Create one endpoint file for each physical NPU actually used on the host, with the file name `/etc/hixlep/ub_endpoint_npu_<physical NPU number>.json`. The suffix is the physical NPU number on the host, not the DP rank, nor the sequence number in the visible devices. Example of the file content:

```json
{
    "version": "1.3",
    "net_instance_id": "superpod_0",
    "endpoint_list": [
        {
            "protocol": "roce",
            "comm_id": "<host RoCE IP>",
            "placement": "host"
        }
    ]
}
```

Replace `<host RoCE IP>` with the actual RoCE IP of the node. In each container, the endpoint file must appear under the configured path.

### Modify boot.sh

The default memlock of a container is only 64 MB. When Prefill enables `MF_HYBM_RDMA_SWAP_SPACE_SIZE=2048`, approximately 2 GB of RoCE swap MR must be pinned.

  1. Go to the startup script directory and open `boot.sh`.

      ```bash
      cd examples/deployer/startup/
      vim boot.sh
      ```

  2. Add memlock before the engine roles (`encode`, `prefill`, `decode`, `union`) execute `engine.sh`, and save the changes.

      ```bash
      ulimit -l unlimited
      ```

      After the modification, run `ulimit -l` in the engine container. You should see `unlimited`.

  3. When a container uses the host network, the host may be unable to access the ClusterIP of `kube-dns`, and Decode may fail to start due to domain name resolution failure. First check the cluster DNS and routes. Only when you confirm that a workaround is required, modify `examples/deployer/startup/boot.sh`.

      Modify only the inference role section, and add the change before `source "$SCRIPT_DIR/engine.sh"`. `controller`, `coordinator`, `kv_store`, and `render` do not need to be modified.

      ```bash
      "encode"|"prefill"|"decode"|"union")
          # Replace <CoreDNS Pod IP> with the IP obtained by the following command
          sed -i '1inameserver <CoreDNS Pod IP>' /etc/resolv.conf
          source "$SCRIPT_DIR/engine.sh"
          ;;
      ```

      The IP of the CoreDNS Pod can be queried using the following command:

      ```bash
      kubectl get pods -n kube-system -o wide | grep coredns
      ```

### Modify memcache conf

The host RoCE scenario uses `device_rdma`. The protocol is configured by the user and is not automatically modified by the startup script.

  1. Open the two existing conf files.

      ```bash
      cd examples/deployer/startup/roles/kv_store_backends/memcache/
      vim mmc-local-inprocess.conf
      vim mmc-local-standalone.conf
      ```

  2. Change the protocol item in both files to:

      ```ini
      ock.mmc.local_service.protocol = device_rdma
      ```

  3. Keep `ock.mmc.local_service.dram.size = 0GB` in `mmc-local-inprocess.conf`. The startup script replaces this default value with the DRAM capacity of each worker configured in `env.json`, as described in "Modifying env.json and user_config.json" below.

      >[!NOTE]NOTE
      > The `kv_cache_store_config.port` in `user_config.json` is the port of the pooling service. The meta service port in the memcache conf must be set to the same number. If only one of them is changed, the engine cannot find the pooling service.

### Modifying infer_service_template.yaml

Modify this template for mounting, host network, huge pages, and engine container privileges. Do not modify `lib/generator/engine.py`.

  1. Enter the template directory and open the file.

      ```bash
      cd examples/deployer/yaml_template/
      vim infer_service_template.yaml
      ```

  2. Search for `name: prefill` and `name: decode`, and enable privileged mode in the `securityContext` of the engine container. Otherwise, TsdOpen cannot see the host RoCE devices.

      ```yaml
      securityContext:
        privileged: true                 # Newly added
        allowPrivilegeEscalation: true   # Newly added
      ```

      >[!NOTE]NOTE
      > Do not set `ASCEND_GLOBAL_RESOURCE_CONFIG` in this cross-node environment. Setting it to `roce:device` filters out the host-side `roce:host` endpoints.

  3. Add the following two items in pairs to the `volumeMounts` and `volumes` of Prefill and Decode. Do not add any other RoCE device directories.

      ```yaml
      volumeMounts:
        - name: hixlep-roce
          mountPath: /path/to/hixlep          # The hixlep directory in your environment; replace it with your own path
        - name: dev-infiniband
          mountPath: /dev/infiniband
      volumes:
        - name: hixlep-roce
          hostPath:
            path: /path/to/hixlep             # Consistent with mountPath
            type: DirectoryOrCreate
        - name: dev-infiniband
          hostPath:
            path: /dev/infiniband
            type: Directory
      ```

      Prefill reads from this hixlep directory in your environment, not `/etc/hixlep`. Without this directory, or without the entire `/home` tree, Prefill cannot read the endpoint files.

  4. For Encode, Prefill, Decode, and Union, add the following mounts in pairs. When `hccn-tool-bin` is a file on the host, leave `hostPath.type` empty; when it is a directory, set it to `Directory`.

      ```yaml
      volumeMounts:
        - name: host-home
          mountPath: /home
        - name: ascend-firmware
          mountPath: /usr/local/Ascend/firmware
          readOnly: true
        - name: host-sbin
          mountPath: /usr/local/sbin
        - name: npu-slog
          mountPath: /usr/slog
        - name: root-host
          mountPath: /root/host
        - name: hccn-tool-bin
          mountPath: /usr/local/Ascend/driver/tools/hccn_tool
      volumes:
        - name: host-home
          hostPath:
            path: /home
        - name: ascend-firmware
          hostPath:
            path: /usr/local/Ascend/firmware
        - name: host-sbin
          hostPath:
            path: /usr/local/sbin
        - name: npu-slog
          hostPath:
            path: /var/log/npu
        - name: root-host
          hostPath:
            path: /root/host
        - name: hccn-tool-bin
          hostPath:
            path: /usr/local/Ascend/driver/tools/hccn_tool
      ```

      >[!NOTE]NOTE
      > Remove the duplicate `npu-smi-bin` from `A5_HOST_PATH_VOLUMES_HOST_NIC` in `lib/constant.py`. The engine template already mounts the same path using the volume name `npu-smi`; mounting the same `mountPath` with two names will be rejected by the API.

  5. Enable the host network for the Prefill and Decode Pods. In the InferServiceSet, add this to the Pod spec of the role, adding only these two fields:

      ```yaml
      spec:
        template:
          roles:
            - name: prefill
              spec:
                template:
                  spec:
                    hostNetwork: true
                    dnsPolicy: ClusterFirstWithHostNet
            - name: decode
              spec:
                template:
                  spec:
                    hostNetwork: true
                    dnsPolicy: ClusterFirstWithHostNet
      ```

      >[!NOTE]NOTE
      > If `"deploy_mode": "multi_deployment"` is configured in `user_config.json`, change the host network in `engine_template.yaml`, placing the fields under `spec.template.spec`. Do not apply the hierarchy of a regular Deployment directly to the top level of the InferServiceSet. `dnsPolicy` does not automatically fix the route from the node to DNS.

  6. Search for `name: prefill`. Add hugepages only to Prefill. When Decode only uses Mooncake and has no separate hugepage testing requirement, do not add this request to avoid excessive hugepage quota requests that prevent Pod scheduling. The request and limit must be equal. `416Gi` is an example; check the node allocatable before modifying it.

      ```yaml
      resources:
        requests:
          memory: "64Gi"
          cpu: "16"
          hugepages-2Mi: 416Gi          # This field needs to be modified and is added only to Prefill.
          huawei.com/Ascend910: 1
        limits:
          hugepages-2Mi: 416Gi          # Same as the request.
          huawei.com/Ascend910: 1
      volumeMounts:
        - name: hugepage-2mi
          mountPath: /hugepages-2Mi
      volumes:
        - name: hugepage-2mi
          emptyDir:
            medium: HugePages-2Mi
      ```

### Modifying env.json and user_config.json

Edit the two files in the configuration directory passed to `deploy.py --config_dir` this time.

  1. Open `env.json` and write `"MMC_A5_INPROCESS_DRAM_SIZE": "100GB"` in `motor_common_env`. Set the capacity according to the pool size in your environment.

  2. Merge the following three items into `motor_engine_prefill_env`:

      ```json
      {
        "MF_HYBM_RDMA_USE_HCOMM": "1",
        "MF_HYBM_RDMA_SWAP_SPACE_SIZE": "2048",
        "MF_HYBM_RDMA_FORCE_UNREGISTERED": "1"
      }
      ```

  3. Open `user_config.json` and modify the KV connector and hixlep paths by role.

      - Prefill and Decode use the same pooled connector: MooncakeHybrid plus AscendStore memcache.
      - The hixlep on both sides points to the endpoint directory on the local node. The example path is `/path/to/hixlep`.

## Cross-SuperPoD Scenario (Parameter Plane Data Transmission Based on the UB_RTP Protocol)

This scenario performs parameter plane data transmission based on the UB_RTP protocol. On top of the PD disaggregation deployment guide, additionally modify the following content to complete the deployment.

  1. Modify `user_config.json`. Set `motor_deploy_config.hardware_type` to `Ascend950-Pod16`.

  2. Modify `env.json`. Write the following into `motor_common_env`, `motor_engine_prefill_env`, and `motor_engine_decode_env`:

      ```text
      ASCEND_GLOBAL_RESOURCE_CONFIG={"comm_resource_config.protocol_desc":["ub_rtp:device"]}
      ASCEND_LOCAL_COMM_RES={"version":"1.3"}
      ```

      >[!NOTE]NOTE
      > In this scenario, root privileges are automatically enabled for the container where the inference engine resides, and two host paths, `/dev/ummu` and `/dev/uburma`, are additionally mounted. At the same time, the host network (`hostNetwork`) is opened for the engine Pod. The single-node multi-container scenario is not supported yet.

  3. Modify `mmc-local-inprocess.conf` and `mmc-local-standalone.conf` under `examples/deployer/startup/roles/kv_store_backends/memcache/`, changing the protocol item in both files to:

      ```ini
      ock.mmc.local_service.protocol = device_ub_rtp
      ```

      MemCache, MemFabric, and HCOMM versions that support `device_ub_rtp` are required. `protocol_desc` does not modify this configuration item.

## Cross-SuperPoD Scenario (Parameter Plane Data Transmission Based on the UBoE Protocol)

On top of the PD disaggregation deployment guide, additionally modify the following content to complete the deployment.

  1. Modify `user_config.json`. Set `motor_deploy_config.hardware_type` to `Ascend950`.

  2. Modify `env.json`. Write the following into `motor_common_env`, `motor_engine_prefill_env`, and `motor_engine_decode_env`:

      ```text
      ASCEND_GLOBAL_RESOURCE_CONFIG={"comm_resource_config.protocol_desc":["uboe:device"]}
      ASCEND_LOCAL_COMM_RES={"version":"1.3"}
      ```

      >[!NOTE]NOTE
      > In this scenario, root privileges are automatically enabled for the container where the inference engine resides, and two host paths, `/dev/ummu` and `/dev/uburma`, are additionally mounted.

  3. Modify `mmc-local-inprocess.conf` and `mmc-local-standalone.conf` under `examples/deployer/startup/roles/kv_store_backends/memcache/`, changing the protocol item in both files to:

      ```ini
      ock.mmc.local_service.protocol = device_uboe
      ```

      MemCache and MemFabric versions that support `device_uboe` are required. `protocol_desc` does not modify this configuration item.
