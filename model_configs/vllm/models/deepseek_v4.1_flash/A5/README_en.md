# DeepSeek-V4.1-Flash 950 Series EPD Fixed-Ratio Deployment

| Example configuration | Encode | Prefill | Decode |
| --- | --- | --- | --- |
| [DT homogeneous Pod](epd_dt_pod/) | 950DT | 950DT | 950DT |
| PR+DT [Server](epd_pr_dt_server/) / [Pod](epd_pr_dt_pod/) | 950PR | 950PR | 950DT |

The three example configurations deploy an InferServiceSet through Deployer and the MindCluster InferOperator, with one instance per role and one Pod per instance, starting with E1/P4/D8 cards. They use single-diagram FP8, with a context length of 8K for Encode, Prefill, and Decode, and recalculation disabled for Decode. The two heterogeneous configurations share the candidate defaults; fill them in according to the on-site Server or Pod networking. [Ordinary PD example configuration](user_config.json)

1. Copy the target configuration directory and fill in `<MOTOR_IMAGE>`, `<ENCODE_IMAGE>`, `<WEIGHT_MOUNT_PATH>`, and the `<MODEL_PATH>` of each role. Before deployment, confirm that the Motor image contains the strict EPD routing of [PR #1547](https://gitcode.com/Ascend/MindIE-Motor/pull/1547). Earlier images ignore `epd_config`. The E image must support encoder-only; E/P must be compatible with `ECMooncakeConnector` and the encoding metadata protocol; P/D must be compatible with `MooncakeHybridConnector`. NodeManager generates the KV `engine_id` per instance.
2. Verify the node labels, the schedulable card counts of PR/DT, the inference TLS, and the management API key. `ASCEND_LOCAL_COMM_RES` 1.3 is used by default; select UB, UBoE, or RoCE according to the site. For UBoE, `ASCEND_GLOBAL_RESOURCE_CONFIG` can be set as needed. When using RoCE, set `HCCL_INTRA_ROCE_ENABLE=1` in Prefill and Decode as required on site, and verify the `/etc/hixlep/` mount and environment variables when using file endpoints. The `MOTOR_ENABLE_IPC_HOST=0` of these configurations makes each engine Pod use an independent 512Gi `/dev/shm`. When host IPC is required on site, set it to `1` so the container runtime provides the shared memory.
3. Deploy one InferServiceSet per namespace, keeping `enable_multi_service=false`. When changing the `job_id` or the DNS suffix, update the Prefill `ec_ip` and the Coordinator `consumer_ec_ip` accordingly. Verify the port, selector, and unique P endpoint of `epd-prefill-ec-vllm-0-prefill`. The KV starting ports of Prefill and Decode are 36010 and 36020. Multiple P requires [instance-level EC registration](https://gitcode.com/Ascend/MindIE-Motor/pull/1537).

Run under `examples/deployer`. First render and verify the roles, images, card placement constraints, and the EC Service. Add `--skip-check` for offline rendering only.

```bash
CFG=/path/to/site-config/epd_dt_pod
python deploy.py --config_dir "$CFG" --dry-run
```

After the on-site verification passes, deploy with `python deploy.py --config_dir "$CFG" --nostep`. Verify the actual card allocation, Coordinator readiness, the E->P EC handover of single-diagram requests and the P->D KV handover, and that plain text bypasses E.
