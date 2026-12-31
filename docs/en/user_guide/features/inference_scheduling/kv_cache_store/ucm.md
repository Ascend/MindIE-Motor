# Deploying UCM in MindIE Motor

[Unified Cache Manager (UCM)](https://github.com/ModelEngine-Group/unified-cache-management) reduces redundant Prefill computation for identical prefixes by persisting and reusing KV Cache. MindIE Motor currently integrates **UCM Prefix Cache**.

In distributed PD deployment, Prefill uses `MultiConnector[Mooncake transfer Connector, UCMConnector]`: Mooncake handles real-time P/D KV transfer, and UCM handles cross-request prefix reuse; Decode uses the Mooncake Connector matching Prefill.

![Deployment architecture of MindIE Motor integrating UCM Prefix Cache](../../../../../zh/imgs/ucm-motor-architecture.svg)

> [!IMPORTANT] UCM is not an `AscendStoreConnector` backend
>
> Do not configure `"backend": "ucm"`. In the example, the Mooncake Connector is at `connectors[0]` and `UCMConnector` at `connectors[1]`. Motor handles sub-connectors by type, preserving the engine-required configuration order. The Mooncake Connector's concrete type is determined by the PD scheme, not limited to `MooncakeConnectorV1`.

The complete sample is in `model_configs/vllm/ucm_pd/`.

## Preparing UCM

Obtain the UCM wheel matching the current Python, CANN, hardware, and vLLM-Ascend versions, and place it in a directory accessible to the Engine Pods. The following uses `/mnt/weight/packages/uc_manager-*.whl` in the model mount directory as an example.

In `examples/deployer/startup/boot.sh`, right after `source "$SCRIPT_DIR/common.sh"`, add:

```bash
if [ "$ROLE" = "prefill" ]; then
    python3 -m pip install /mnt/weight/packages/uc_manager-*.whl
fi
```

`boot.sh` executes when the Engine Pod starts; UCM is installed only for Prefill because Decode does not load the `UCMConnector`. Make sure the wildcard matches exactly one wheel.

## Modifying user_config.json

Copy `model_configs/vllm/ucm_pd/user_config.json`, then modify the following parts per your actual environment.

### Configuring UCM Storage

Mount the cache directory into the Engine Pods via `motor_deploy_config.storage`, and configure `/dev/shm` for the Cache Store via `dshm_size`:

#### Dynamically Creating a PVC with a StorageClass

```json
"motor_deploy_config": {
  "image_name": "<MindIE Motor vLLM inference image>",
  "weight_mount_path": "/mnt/weight/",
  "storage": [
    {
      "type": "pvc",
      "storage_class_name": "<RWX-capable StorageClass>",
      "access_mode": "ReadWriteMany",
      "size": "512Gi",
      "mount_path": "/mnt/ucm"
    }
  ],
  "dshm_size": "128Gi"
}
```

You can also replace `storage` with either of the following.

#### Mounting an Existing PVC

The PVC must already exist in the namespace of `job_id`. With `claim_name`, do not also configure `storage_class_name`, `size`, or `access_mode`:

```json
"storage": [
  {
    "type": "pvc",
    "claim_name": "<name of the existing RWX PVC>",
    "mount_path": "/mnt/ucm"
  }
]
```

#### Mounting NFS Directly

NFS needs no StorageClass or PVC; all Engine Pods access the shared directory via the same `server` and `path`:

```json
"storage": [
  {
    "type": "nfs",
    "server": "192.168.10.100",
    "path": "/export/ucm",
    "mount_path": "/mnt/ucm",
    "read_only": false
  }
]
```

#### Mounting HostPath

HostPath mounts a node directory directly into the Engine Pods:

```json
"storage": [
  {
    "type": "hostpath",
    "path": "/mnt/ucm",
    "mount_path": "/mnt/ucm",
    "host_path_type": "DirectoryOrCreate",
    "read_only": false
  }
]
```

HostPath is visible only on the current node by default. Multi-node deployments should prefer RWX PVC or NFS; HostPath can be reused across nodes only when the same path on each node is already mounted with the same shared file system.

The `storage_backends` in the UCM configuration must exactly match the `mount_path` here; `dshm_size` should exceed the in-Pod Cache Store's `cache_buffer_capacity_gb` with runtime headroom.

### Configuring the Mooncake Master

The root `kv_cache_store_config` provides the companion service for Mooncake P/D transfer, not UCM's persistent store:

```json
"kv_cache_store_config": {
  "backend": "mooncake",
  "port": 50088,
  "eviction_high_watermark_ratio": 0.9,
  "eviction_ratio": 0.1
}
```

### Configuring Prefill

Prefill's `kv_transfer_config` uses `MultiConnector`, with the UCM configuration inlined into `UCMConnector`. The following keeps the `MooncakeConnectorV1` from the `ucm_pd` sample:

```json
"kv_transfer_config": {
  "kv_connector": "MultiConnector",
  "kv_role": "kv_producer",
  "kv_connector_extra_config": {
    "connectors": [
      {
        "kv_connector": "MooncakeConnectorV1",
        "kv_role": "kv_producer",
        "kv_port": "20001",
        "kv_connector_extra_config": {
          "prefill": { "dp_size": 1, "tp_size": 2 },
          "decode": { "dp_size": 1, "tp_size": 2 }
        }
      },
      {
        "kv_connector": "UCMConnector",
        "kv_role": "kv_both",
        "kv_connector_module_path": "ucm.integration.vllm.ucm_connector",
        "kv_connector_extra_config": {
          "ucm_connectors": [
            {
              "ucm_connector_name": "UcmPipelineStore",
              "ucm_connector_config": {
                "store_pipeline": "Cache|Posix",
                "storage_backends": "/mnt/ucm",
                "cache_buffer_capacity_gb": 64,
                "posix_capacity_gb": 400
              }
            }
          ],
          "enable_event_sync": true,
          "use_layerwise": true
        }
      }
    ]
  }
}
```

Here `storage_backends: "/mnt/ucm"` corresponds to the earlier `storage[].mount_path`, and `posix_capacity_gb` should be less than the storage volume's actual available capacity.

`connectors[0]` can also use other Mooncake transfer Connectors currently recognized by MindIE Motor per the PD scheme, such as `MooncakeHybridConnector` or `MooncakeLayerwiseConnector`. Different Connectors have different execution modes and parameters; configure per the [PD disaggregation feature description](../../../../design/pd_disaggregation.md#connector-driven-execution-plan), ensuring Prefill and Decode use matching transfer configurations; the example keeps `UCMConnector` at `connectors[1]`.

> Hybrid-attention models (the V4 series) must use `MooncakeHybridConnector`, see [P/D transfer Connector selection](../../../../../zh/user_guide/features/inference_scheduling/kv_cache_store/README.md#table_Connector).

### Configuring Decode

Decode uses the Mooncake Connector matching Prefill, without UCM. The following is the `MooncakeConnectorV1` sample:

```json
"kv_transfer_config": {
  "kv_connector": "MooncakeConnectorV1",
  "kv_role": "kv_consumer",
  "kv_port": "20001",
  "kv_connector_extra_config": {
    "prefill": { "dp_size": 1, "tp_size": 2 },
    "decode": { "dp_size": 1, "tp_size": 2 }
  }
}
```

In this example, Prefill and Decode's `kv_port`, `dp_size`, and `tp_size` should stay consistent. With other Mooncake Connectors, configure both ends per that Connector's requirements.

## Deployment and Deletion

Run one command in the `examples/deployer` directory to deploy:

```bash
python3 deploy.py --config_dir ../../model_configs/vllm/ucm_pd
```

If the command reports that the inference TLS or API key security pre-check failed, see [pre-deployment security pre-check](../../../../../zh/user_guide/deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when reusing the existing configuration in an isolated test environment is required, append `--skip-check` to the end of the original command.

When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the logs.

Using the `job_id` from `user_config.json` as the namespace, one command deletes the deployment:

```bash
bash delete.sh mindie-motor
```

## Verifying UCM Hits

![UCM KV Cache flow for the first request and subsequent hits](../../../../../zh/imgs/ucm-cache-hit-flow.svg)

Just send two completely identical long-prefix requests to the Coordinator consecutively. The second request should reuse the KV Cache written by the first:

```bash
curl -sS http://<node IP>:31015/v1/chat/completions \
  -H 'Content-Type: application/json' -d @long-request.json
curl -sS http://<node IP>:31015/v1/chat/completions \
  -H 'Content-Type: application/json' -d @long-request.json
```

Filter the Prefill Pods and grep the UCM hit logs:

```bash
PREFILL_POD=$(kubectl -n mindie-motor get pods -o name | grep '/vllm-p' | head -n 1)
kubectl -n mindie-motor logs "$PREFILL_POD" --since=10m | \
  grep -E 'hit hbm|hit external'
```

For the second request, `hit hbm` or `hit external` in the logs should be non-zero; with multiple Prefill Pods, check each Pod's logs separately.

## FAQ

| Symptom | Checks |
| --- | --- |
| Prefill cannot import `ucm` | Check the wheel path in `boot.sh` and whether the wheel matches the Python/CANN/hardware versions |
| `/mnt/ucm` not writable | Check `storage[].mount_path`, the PVC/NFS permissions, and `storage_backends` |
| The second request still does not hit | Confirm both requests' prefixes are completely identical, and check all Prefill Pod logs |

## Related Resources

- [UCM home](https://ucm.readthedocs.io/en/latest/)
- [UCM quick start](https://ucm.readthedocs.io/en/latest/user-guide/quick_start)
