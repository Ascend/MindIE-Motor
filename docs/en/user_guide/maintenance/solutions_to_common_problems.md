# FAQs About Deploying the Inference Service Using MindIE Motor

## Pod Network Connectivity Issues Between Kubernetes Nodes

**Symptom**

The service fails to be deployed, and the MindIE Motor log shows that the network communication between the Controller and PD instances is abnormal.

**Cause Analysis**

The MoE EP solution includes general-purpose compute nodes and intelligent compute nodes. Generally, the master node and service node in the cluster use general-purpose compute nodes. The NIC names of general-purpose compute nodes and intelligent compute nodes may be different. As a result, the NIC names in the Calico configuration file are not applicable to all nodes. If the Pods on different nodes in the onsite Kubernetes cluster cannot communicate with each other, you can rectify the fault by referring to the following methods.

**Solution**

Run the following command on the master node to check whether the Pod status of Calico and kube-proxy is abnormal.

```bash
kubectl get pod -A -owide
```

![](../../imgs/example_normal_calico.png)

- Network-related Pods are normal (READY: 1/1 + STATUS: Running, as shown in the preceding figure):
  If the Pod status of Calico and kube-proxy is normal, you can restart the Pod (run the following command on the master node to delete the network-related Pods; the corresponding Pods will be restarted several seconds later).

  ```bash
  kubectl get pods -n kube-system | grep calico | awk '{print $1}' | xargs kubectl delete pod -n kube-system
  kubectl get pods -n kube-system | grep kube-proxy | awk '{print $1}' | xargs kubectl delete pod -n kube-system
  ```

- Network-related Pods are abnormal (READY: 0/1):
  If the Pod status is abnormal, for example, a Calico Pod is always shown as `ready 0/1`, you can view the NIC names of all nodes (including master and worker nodes) in the cluster. If all nodes have NICs with the same name, such as `enp189s0f0`, run the `kubectl edit ds -n kube-system calico-node` command on the master node to change the NIC name as follows (if the NICs are bonded onsite, enter the bond name, such as `bond4`):

  ```yaml
  - name: IP_AUTODETECTION_METHOD
    value: interface=enp189s0f0
  ```

  If the in-band management plane NIC names of all nodes in the cluster are not all the same, for example, some nodes use `enp189s0f0` and others use `enp125s0f0`, change the NIC name as follows:

  ```yaml
  - name: IP_AUTODETECTION_METHOD
    value: interface=enp189s0f0,enp125s0f0
  ```

If none of the preceding methods can solve the problem, run `kubectl describe pod -n [pod namespace] [pod name]` and `kubectl logs -n [pod namespace] [pod name]` on the master node to view the information and logs of the corresponding Pod, analyze the specific cause, and resolve it.

## The Error "Get ACL JitCompile default value failed" Is Reported in the Log During Service Deployment

**Symptom**

The service fails to call TorchNPU. Check the logs of the P (Prefill) or D (Decode) node. The following error is displayed:

![](../../imgs/example_abnormal_getACL.png)

**Cause Analysis**

The NPU cannot be used in the Pod, possibly because the CANN component cannot be called. Enter the Pod and try the set_device operation; usually the same error is reported.

![](../../imgs/example_abnormal_set_device.png)

View the plog in the Pod. Go to the `~/ascend/log/debug/plog` path. In this directory, run the `ll -rt` command to identify the latest plog, and run the `cat [latest plog filename]` command to view it. You will find that the runtime permission is insufficient.

![](../../imgs/example_abnormal_plog.png)

**Solution**

Refer to the [Troubleshooting Case](https://www.hiascend.com/developer/blog/details/0297201752127535078) in the Ascend community.

## HCCL Connection Exception

**Symptom**

The HCCL connection fails. Check the logs of the P or D node. The following error is displayed:

![](../../imgs/example_abnormal_hccl.png)

**Cause Analysis**

Hardware faults and incorrect settings of related environment variables may both cause this problem.

**Solution**

- Ensure that the value of the `HCCL_CONNECT_TIMEOUT` environment variable in files such as `model_configs/vllm/env.json` in the startup script folder (subject to the actual configuration in use, for example, `model_configs/vllm/models/deepseek/v3_1/env_v3_1_A2_EP32.json`) is within the range [120, 7200]. Then log in to the server where the error occurred and run `npu-smi set -t reset -i id -c chip_id [-m 1]` to reset the NPU.

  - id: The NPU ID obtained by running the `npu-smi info -l` command is the device ID.
  - chip_id: The chip ID. The Chip ID obtained by running the `npu-smi info -m` command is the chip ID.

- If the preceding operations cannot solve the problem, refer to the related [Fault Diagnosis](https://www.hiascend.com/document/detail/en/canncommercial/850/commlib/hcclug/hcclug_000048.html) document in the Ascend community to locate the problem.

## A Corresponding Image Exists in Docker, but the Pod Creation Stage Shows an Image Pull Failure

**Symptom**

Run the `kubectl get pod -A -owide` command. The Pod in the `mindie-motor` namespace is in the `ErrImagePull` state.

![](../../imgs/example_abnormal_pull_image.png)

**Cause Analysis**

- Kubernetes version earlier than 1.23: Kubernetes operates through the Docker API, and images are stored in Docker storage.
- Kubernetes version later than 1.23: Kubernetes communicates with the container runtime through CRI. By default, Containerd is used and Docker is not involved.

**Solution**

If the K8s version is high, you need to use the `ctr -n k8s.io image import [imageName]` command to load the image.

## The Error "RuntimeError: can't start new thread" Is Reported After a Container Is Started

**Symptom**

On some nodes, after the Pod is started, Python throws `RuntimeError: can't start new thread`. After the container's `seccompProfile` is changed to `Unconfined`, the system returns to normal.

**Cause Analysis**

Linux seccomp intercepts syscalls related to thread/process creation (such as `clone3`). When `seccompProfile.type: RuntimeDefault` is used, the default policies of some container runtimes do not permit `clone3`, causing glibc/pthread thread creation to fail.

**Solution**

The deployment templates in this repository use `seccompProfile.type: Unconfined` by default, which can avoid this problem. If a higher security level is required or RuntimeDefault is used, refer to [Pod Permissions](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/pod_permission_guide/README.md).

## No Logs Are Displayed After Running show_log.sh, or an Error Is Immediately Reported and the Script Exits

**Symptom**

When running `bash show_log.sh` under `examples/deployer`, the terminal (stderr) immediately prints an English error and exits; or the script has started but the expected Pod logs are not written to disk for a long time.

**Cause Analysis**

`show_log.sh` reads `[LogSetting]` in `log_collect/log_config.ini` **before** starting `log_monitor.py` and validates that **`name_space` is not empty**. **If it is not configured or is left blank** (the default template in the repository leaves `name_space` empty and you must fill it in), the script **does not** start Python in the background. Instead, it outputs an English message (for example, prompting you to set `name_space`) in the **current terminal** and exits with a non-zero status. **If it is filled in but inconsistent with the actual namespace**, `show_log.sh` still starts the collection process, but `kubectl get pods` / `kubectl logs` are executed against the wrong namespace. This may cause problems such as no Pods found, failure to obtain the logs of the target component, or unexpected content in `output.log` / on-disk logs.

**Solution**

If startup fails immediately: follow the English prompts on the terminal, edit `examples/deployer/log_collect/log_config.ini`, set `name_space` under `[LogSetting]` to a value consistent with that in `kubectl get pods -n <namespace>` (the same as the `<job_id>` / actual workload namespace in the PD disaggregation deployment document), save it, and run `bash show_log.sh` again. If the process has started but behaves abnormally, check `log_collect/output.log` and verify the namespace and Pod name with `kubectl get pods -n <your namespace>`. For more information about deployment and log collection, see the "Viewing Logs" section in the [PD Disaggregation Deployment](../deployment/README.md#k8s-pd-disaggregation) document.

## The Error "failed to create fsnotify watcher: too many open files" Appears in the show_log.sh Log

**Symptom**

When viewing logs through `show_log.sh`, an error similar to `failed to create fsnotify watcher: too many open files` occurs.

**Cause Analysis**

This error is usually related to the Linux **inotify** resource limit (which is different from the "number of open files" in the process `ulimit -n`). When a large number of directories/files need to be monitored, if `max_user_watches` or `max_user_instances` is too small, fsnotify fails to create a watcher. You can run the following commands on the faulty node to view the current values. The common default values are about `8192` and `128`, which are too small and easily trigger this problem.

```bash
cat /proc/sys/fs/inotify/max_user_watches
cat /proc/sys/fs/inotify/max_user_instances
```

**Solution**

Increase the inotify limit on the **host or the environment where the problem occurs** (root permission required). It is recommended to edit the persistent `sysctl` configuration and then run `sysctl -p` to apply it, for example, increasing the watch count and instance count to larger values:

```bash
# Edit the sysctl configuration file
sudo vim /etc/sysctl.conf
```

Add or modify the following in the file (the values can be adjusted according to the onsite scale):

```text
fs.inotify.max_user_watches=1048576
fs.inotify.max_user_instances=512
```

Save and apply the configuration:

```bash
sudo sysctl -p
```

## After MemCache Pooling Is Enabled, Long-Sequence Requests Crash the Decode Instance with the Error "shm_crash"

**Symptom**

After MemCache KV pooling is enabled, short requests can be inferred normally; long-sequence requests (for example, an input of 80k) crash the Decode instance, and `shm_crash` appears in the log.

**Cause Analysis**

The `/dev/shm` of the engine Pod is limited by the `dshm` emptyDir in the template, which defaults to `256Gi` (Docker deployment defaults to `--shm-size=256g`). If the onsite load exceeds this capacity, the Decode side still crashes due to insufficient shm.

**Solution**

In `motor_deploy_config` of `user_config.json`, increase `dshm_size` to a value greater than `256Gi`, and then redeploy.

```json
"motor_deploy_config": {
  "dshm_size": "512Gi"
}
```

In K8s deployment, this field overrides the `sizeLimit` of the `dshm` emptyDir of the engine Pod. In Docker deployment, it overrides the `--shm-size` of the container. The value must contain a unit (such as `"512Gi"`) and cannot be written as a plain number.

## PD Disaggregation with PP Enabled Cannot Be Downgraded to Aggregation

**Symptom**

PD disaggregation falls back to aggregation after a fault. The first token is normal, but subsequent tokens are garbled.

**Cause Analysis**

Decode currently does not support pipeline parallelism (PP). The connector requires the `pp_size` of Decode to be 1, while Prefill can be greater than 1. In aggregation, the same instance performs both Prefill and Decode: the first token is computed by Prefill and is normal; subsequent tokens go through Decode, and running on PP produces garbled output.

**Solution**

When the `pipeline_parallel_size` of Prefill or Decode is greater than 1, set `motor_coordinator_config.scheduler_config.enable_pd_separation_fallback_to_hybrid` to `false`. After it is disabled, 503 is returned when no available P/D pair exists, and no fallback to aggregation occurs.
