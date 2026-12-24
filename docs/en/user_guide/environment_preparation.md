# Environment Setup

This document describes the environment preparation required for MindIE Motor deployment, covering the description of dependency components, the installation of Ascend HDK and Docker, the setup of a Kubernetes cluster, the installation of MindCluster components, and node label setting.

## Hardware Requirements

<table border="1" class="dataframe">
    <thead>
        <tr style="text-align: right;">
        <th></th>
        <th colspan="2">General computing</th>
        <th colspan="2">Intelligent Computing</th>
        </tr>
        <tr>
        <th>Configuration</th>
        <th>Recommended Configuration</th>
        <th>Minimum Requirement</th>
        <th>Recommended Configuration</th>
        <th>Minimum Requirement</th>
        </tr>
    </thead>
    <tbody>
        <tr>
            <td>CPU</td>
            <td>2 × 48 cores, 2.6 GHz</td>
            <td>20 cores</td>
            <td>128 cores</td>
            <td>64 cores</td>
        </tr>
        <tr>
            <td>Memory</td>
            <td>8 × 32 GB (256 GB total)</td>
            <td>8 GB</td>
            <td>1,000 GB</td>
            <td>256 GB</td>
        </tr>
        <tr>
            <td>Hard Drive</td>
            <td>12 × 1,920 GB SATA SSD (6 Gb/s)</td>
            <td>No clear limit</td>
            <td>12 × 1,920 GB SATA SSD (6 Gb/s)</td>
            <td>No clear limit</td>
        </tr>
    </tbody>
</table>

> The minimum requirement for general computing CPUs is calculated based on the number of instances. Each Controller instance requires 4 cores, and each Coordinator instance requires 16 cores, totaling 20 cores when one instance of each is deployed.

- **General computing node**: CPU-centric, highly versatile, responsible for routine logic tasks such as instance management and request scheduling.
- **AI computing node**: Centered on AI chips such as NPU / GPU, good at large-scale parallel computing, responsible for heavy AI tasks such as model inference.
- **Collaboration**: General computing nodes handle instance management and request scheduling, while AI computing nodes handle model inference. The two work together with a clear division of labor. General computing nodes are optional; when not configured, Controller, Coordinator, and the inference engine all run on AI computing nodes.

> **Deployment recommendation**: Deploy the inference engine (such as vLLM) on AI computing nodes; deploy Controller and Coordinator preferentially on general computing nodes.

## Software Requirements

MindIE Motor depends on the container orchestration capabilities provided by Kubernetes, including Pod deployment, service exposure, health probes, and fault restart, to ensure secure service running. It also depends on MindCluster to provide Ascend cluster scheduling capabilities, implementing NPU resource scheduling and automatic fault recovery. The deployment diagram is shown in [Figure 1 Overall deployment view of the K8s cluster](#fig698114995216), and the specific component names and function descriptions are listed in [Table 1 Dependency list](#table9819144513712).

**Figure 1** Overall deployment view of the K8s cluster<a name="fig698114995216"></a>

![Overall deployment view of the K8s cluster](../imgs/overall_deployment_view_of_k8s.png)

**Table 1** Dependency list<a name="table9819144513712"></a>

|Dependency Package|Minimum Version|Software Description|Installed on Management Node (Master Node)|Installed on Compute Node (Worker Node)|
|--|--|--|--|--|
|**Firmware and Driver**|-|-|-|-|
|Ascend HDK|25.6.RC3.1|NPU driver tool. The inference engine depends on this component.|Y|Y|
|**Image Management Tool**|-|-|-|-|
|Docker|≥ 16.x.x|Image loading and usage.|Y|Y|
|**Runtime Environment**|-|-|-|-|
|Python|≥ 3.11|Runs deployment scripts. The inference process runs in containers, so it is not required on every compute node.|Y|N|
|**Kubernetes Container Orchestration**|-|-|-|-|
|kubectl|≥ 1.17.x (1.19.x recommended)|Command-line tool for Kubernetes.|Y|N|
|kubeadm|≥ 1.17.x (1.19.x recommended)|Tool for creating and managing Kubernetes clusters.|Y|Y|
|kubelet|≥ 1.17.x (1.19.x recommended)|Starts containers on each node in the cluster.|Y|Y|
|**MindCluster Cluster Scheduling**|-|-|-|-|
|Ascend Device Plugin|26.2.X or later|Based on the Kubernetes device plugin mechanism, provides device discovery, allocation, and health status reporting for Ascend AI processors, enabling Kubernetes to manage Ascend AI processor resources. It can be used only after Ascend Docker Runtime is installed.|Y|Y|
|ClusterD|26.2.X or later|Users who use full-card scheduling, static vNPU scheduling, dynamic vNPU scheduling, checkpoint resume training, elastic training, inference card fault recovery, or inference card fault rescheduling must install ClusterD.|Y|N|
|Volcano|26.2.X or later|Based on the open-source Volcano scheduling plugin mechanism, adds features such as affinity scheduling and fault rescheduling for Ascend AI processors to maximize the computing performance of Ascend AI processors.|Y|N|
|Ascend Docker Runtime|26.2.X or later|Provides Ascend containerization support for Docker or Containerd, automatically mounting required files and device dependencies.|Y|Y|
|Infer Operator|26.2.X or later|Creates inference instance Workloads and Services, providing manual scaling capabilities for inference instances.|Y|N|

>[!NOTE] Note
>The meanings of Y and N in the table above are as follows:
>
>- Y: installation is required.
>- N: installation is not required.

## Ascend HDK and Docker Installation

1. Ascend HDK has been installed on all servers. If it is not installed, refer to the [Ascend HDK Installation and Deployment Guide](https://support.huawei.com/enterprise/en/ascend-computing/ascend-hdk-pid-252764743?category=installation-upgrade&subcategory=software-deployment-guide) and select the corresponding driver version based on the product series and model.

    >[!NOTE] Note
    >The corresponding server needs to refer to the corresponding driver and firmware installation guide and select the latest version of the document for reference, for example:
    >- Atlas 800I A2: refer to the *Atlas A2 Central Inference and Training Hardware xxx NPU Driver and Firmware Installation Guide*
    >- Atlas 800I A3: refer to the *Atlas A3 Central Inference and Training Hardware xxx NPU Driver and Firmware Installation Guide*

2. Install Docker on the host machine by yourself (version 18.x.x or later is required). For Docker installation, see the [Docker Installation Guide](https://docs.docker.com/get-started/get-docker/).

## Kubernetes Installation

Install Kubernetes from an image source. Both automated script installation and manual installation are supported. Automated script installation is recommended. You can also refer to the [Kubernetes official website](https://kubernetes.io/docs/setup/) for installation.

### Prerequisites Check

1. Docker has been installed in advance.

2. Check the Docker configuration.

    ```bash
    vim /etc/docker/daemon.json
    ```

    Check the mandatory items (save directly after configuration). The following is an example:
    - Check the `exec-opts` configuration item. It must be `native.cgroupdriver=systemd`.
    - Check the `insecure-registries` configuration item. It must contain `swr.cn-north-4.myhuaweicloud.com` and `registry.cn-hangzhou.aliyuncs.com`.

    ```json
    {
    "default-runtime": "ascend",
    "exec-opts": [
    "native.cgroupdriver=systemd"
    ],
    "insecure-registries": [
    "registry.cn-hangzhou.aliyuncs.com",
    "swr.cn-north-4.myhuaweicloud.com"
    ],
    "registry-mirrors": [
    "https://ascendhub.huawei.cn",
    "https://quay.io"
    ]
    }
    ```

3. Configure the Docker proxy.

    ```bash
    # Back up the old proxy
    mkdir -p /etc/systemd/system/docker.service.d/backup
    mv /etc/systemd/system/docker.service.d/*.conf /etc/systemd/system/docker.service.d/backup/ 2>/dev/null

    # Set a new proxy. Configure a valid network proxy
    cat > /etc/systemd/system/docker.service.d/http-proxy.conf << 'EOF'
    [Service]
    Environment="HTTP_PROXY=http://<proxy_server>:<proxy_port>"
    Environment="HTTPS_PROXY=https://<proxy_server>:<proxy_port>"
    Environment="NO_PROXY=<proxy_server>"
    EOF
    ```

    Verify that the configuration takes effect.

    ```bash
    # Restart Docker
    systemctl daemon-reload
    systemctl restart docker
    # You must be able to see HTTP_PROXY and HTTPS_PROXY
    systemctl show docker --property=Environment
    ```

4. Check the storage space. Ensure that the used space of the root directory is less than 85%; otherwise, image loss may occur.

    ```bash
    # Check the server disk space
    df -h
    ```

### Automatic Installation (Recommended)

The script installs Kubernetes 1.23.0 and Calico 3.24.5 by default. This version combination supports the normal deployment of MindIE Motor.

1. Prepare the script.

    The [installation script](https://gitcode.com/Ascend/MindIE-Motor/tree/master/docs/zh/user_guide/deployment/k8s/deployment_script) for K8s is prepared in the current directory. Copy the folder directly to the server where installation is required.

2. Configure parameters.

    Modify the script configuration file `env.conf`. The content to be configured is as follows:

      ```bash
      # HOST_IP is the IP address of the current node. Format: HOST_IP=<IP address>

      HOST_IP="<host_ip>"

      # Regular expression for automatic detection of the Calico NIC
      # Command to query the primary NIC: ip route | grep default
      #
      # Principle description:
      # Calico runs on every server in the cluster (Calico is configured only on the management node, and this configuration applies to all nodes in the cluster). Therefore, the preceding expression must ensure that Calico can find the NIC on every server in the cluster
      # If the primary NIC names of all nodes in the entire cluster (found by running ip route | grep default) share the same prefix, for example, the primary NIC names of the cluster nodes are enp1 (master), enp2 (worker1 node), and enp115235 (worker node 2), you can enter enp.*
      # If the primary NIC names of the nodes are inconsistent, use | to include the naming rules of all nodes in the expression. For example, if most nodes use "enp" as the prefix for their primary NICs while a few nodes use "virbr0", you can enter "enp.*|virbr0"
      IP_AUTODETECTION_IFACE="xxx"

      # ---------- Network proxy (optional; the script tests the direct connection first and then the proxy, and uses whichever works) ----------
      HTTP_PROXY="http://<proxy_server>:<proxy_port>"
      HTTPS_PROXY="https://<proxy_server>:<proxy_port>"
      NO_PROXY="127.0.0.1,localhost,<host_ip>"
      ```

3. Pre-check.

    Run the following command. The script checks the Docker configuration, external network connectivity, Docker network connectivity, and root directory usage. If the check fails, troubleshoot whether the corresponding functions in the environment are normal.

      ```bash
      source env.conf && sudo -E bash deploy_k8s.sh precheck
      ```

4. Formal installation.

    The script automatically performs all operations in the [Manual Installation](#manual-installation) section. If an error occurs, troubleshoot the environment issue based on the log information.

      ```bash
      # Management node
      source env.conf && sudo -E bash deploy_k8s.sh master
      # Compute node
      source env.conf && sudo -E bash deploy_k8s.sh worker
      ```

    After the installation is complete, proceed directly to the [Creating a Cluster](#creating-a-cluster) section to continue.

### Manual Installation

1. Obtain the Kubernetes components.

    Run the installation command on the server command line. You can modify the installation command to specify the installation version (for example, `yum install -y kubelet-1.23.0-00 kubeadm-1.23.0-00 kubectl-1.23.0-00`). The following example uses the openEuler OS and ARM architecture (for other OSs and architectures, modify the repository source as needed). The complete installation command is as follows.

      ```bash
      # Back up the old repository source to avoid interference
      mkdir -p /etc/yum.repos.d/disabled
      mv /etc/yum.repos.d/*.repo /etc/yum.repos.d/disabled/ 2>/dev/null

      # Set the repository source
      cat > /etc/yum.repos.d/openEuler-huawei.repo << 'EOF'
      [openEuler-everything]
      name=openEuler Everything
      baseurl=https://repo.huaweicloud.com/openeuler/openEuler-24.03-LTS-SP2/everything/aarch64/
      enabled=1
      gpgcheck=0
      EOF

      cat > /etc/yum.repos.d/kubernetes.repo << 'EOF'
      [kubernetes]
      name=Kubernetes
      baseurl=https://mirrors.aliyun.com/kubernetes/yum/repos/kubernetes-el7-aarch64/
      enabled=1
      gpgcheck=0
      EOF

      # Start the installation
      yum install -y kubelet-1.23.0-00 kubeadm-1.23.0-00 kubectl-1.23.0-00
      ```

    >[!NOTE] Note
    >- A proxy must be configured before installation.
    >- After installation, restore the repository sources in the `/etc/yum.repos.d/disabled` folder as needed.

2. Install the dependencies of Kubernetes.

    ```bash
    unset http_proxy
    unset https_proxy
    unset HTTP_PROXY
    unset HTTPS_PROXY
    kubeadm config images list
    ```

    >[!NOTE] Note
    >When running the preceding command, you must clear the proxy configuration. Otherwise, subsequent version mismatches may occur.

    The query result is shown in the following figure.

    **Figure 2** Example of image results<a name="fig17764145015239"></a>

    ![Example of image results](../imgs/k8s_list.png)

    You need to obtain all images shown in the preceding figure. The following two methods are provided for obtaining images:

    >```bash
    >#(Recommended) Method 1: Use the Alibaba Cloud image repository
    >#Pull the images
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-apiserver:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-controller-manager:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-scheduler:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-proxy:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/pause:3.6
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/etcd:3.5.1-0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/coredns:v1.8.6
    >
    >#Rename the images
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-apiserver:v1.23.0 k8s.gcr.io/kube-apiserver:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-controller-manager:v1.23.0 k8s.gcr.io/kube-controller-manager:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-scheduler:v1.23.0 k8s.gcr.io/kube-scheduler:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-proxy:v1.23.0 k8s.gcr.io/kube-proxy:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/pause:3.6 k8s.gcr.io/pause:3.6
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/etcd:3.5.1-0 k8s.gcr.io/etcd:3.5.1-0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/coredns:v1.8.6 k8s.gcr.io/coredns/coredns:v1.8.6
    >
    >#Remove the unused images
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-apiserver:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-controller-manager:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-scheduler:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-proxy:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/pause:3.6
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/etcd:3.5.1-0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/coredns:v1.8.6
    >
    >#Method 2: Visit the image synchronization website and select the corresponding K8s component version to download
    >https://docker.aityp.com/s/registry.k8s.io
    >```

3. Run the following command to clear the system network proxy environment variables. The Kubernetes core components (kubeadm/kubelet) need to directly access services such as the API Server. A network proxy may intercept or tamper with such requests, which may make Kubernetes services unavailable (**Compute nodes: you can stop after completing this step and then go to "Creating a Cluster"; management nodes continue with the following steps.**).

    ```bash
    rm -rf /var/lib/kubelet
    mkdir /var/lib/kubelet
    swapoff -a
    kubeadm reset -f
    rm -rf /etc/cni/net.d /root/.kube/
    unset http_proxy
    unset https_proxy
    unset HTTP_PROXY
    unset HTTPS_PROXY
    ```

    >[!NOTE] Note
    >For compute nodes, simply complete this step and then go to [Creating a Cluster](#creating-a-cluster) to continue. Management nodes continue with the following steps.

4. Initialize kubeadm.

    Use the following commands to initialize the Kubernetes cluster. When the output shown in the figure appears, the initialization is successful.

    ```bash
    kubeadm init --kubernetes-version={parameter 1: kubelet_version} --pod-network-cidr=xxx.xxx.0.0/16 --apiserver-advertise-address={parameter 2: host_ip}
    mkdir -p $HOME/.kube;
    cp -f /etc/kubernetes/admin.conf $HOME/.kube/config;
    chown $(id -u):$(id -g) $HOME/.kube/config
    ```

    Two parameter values in the preceding command need to be configured by users:
    - kubelet_version: the kubelet version number. You can query it by running the `kubelet --version` command.
    - host_ip: the host IP address.

    **Figure 3** Kubernetes cluster initialized successfully

    ![Kubernetes cluster initialized successfully](../imgs/k8sinitialized_successfully_.png)

5. <a id="step0001"></a>Run the following command to check whether the current default startup item status is normal. As shown in the following figure, the Pod starting with coredns should be in the pending status, and the other Pods should be in the running status.

    ```bash
    kubectl get pods -A
    ```

    **Figure 4** Checking the status

    ![Checking the status](../imgs/k8s_deploy_coredns_pending.png)

6. Add a network protocol framework service to the K8s cluster to release the Pod starting with coredns from the pending status. The Calico component is recommended.
    - Run the following command to obtain the Calico-related images.

        ```bash
        # Confirm the architecture first, and then execute the corresponding branch (aarch64=ARM, x86_64=x86)
        uname -m

        # ---- ARM  ----
        docker pull swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/kube-controllers:v3.24.5-linuxarm64
        docker pull swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/cni:v3.24.5-linuxarm64
        docker pull swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/node:v3.24.5-linuxarm64

        docker tag swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/kube-controllers:v3.24.5-linuxarm64 calico/kube-controllers:v3.24.5
        docker tag swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/cni:v3.24.5-linuxarm64             calico/cni:v3.24.5
        docker tag swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/node:v3.24.5-linuxarm64             calico/node:v3.24.5

        # ---- x86  ----
        docker pull swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/kube-controllers:v3.24.5
        docker pull swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/cni:v3.24.5
        docker pull swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/node:v3.24.5

        docker tag swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/kube-controllers:v3.24.5 calico/kube-controllers:v3.24.5
        docker tag swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/cni:v3.24.5             calico/cni:v3.24.5
        docker tag swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/calico/node:v3.24.5             calico/node:v3.24.5
        ```

        >[!NOTE] Note
        >The versions of Kubernetes and Calico must match. The preceding operation uses version 3.24.5 as an example. If you need to change the version, query the matching version and download it for use.

    - Run the following command to download the Calico .yaml file. (A network proxy must be configured before this step.)

        ```bash
       curl -L -k -O https://docs.projectcalico.org/v3.24/manifests/calico.yaml
        ```

    - Run the `vim calico.yaml` command to modify the file. Find the `CALICO_IPV4POOL_IPIP` field and add the following content above it (around line 4522):

        ```yaml
        - name: IP_AUTODETECTION_METHOD
          value: "interface={NIC matching expression}"
        ```

        **Figure 5** Display of modifications<a name="fig177641450152400"></a>

        ![Display of modifications](../imgs/edit_calico_yaml.png)

        >[!NOTE] Note
        >Calico runs on every server in the cluster (Calico is configured only on the management node, and the configuration is applied to all nodes in the cluster). Therefore, the preceding expression must ensure that Calico can find the NIC on every server in the cluster:
        >
        >- If the primary NIC names (found by running `ip route | grep default`) of all nodes in the cluster share the same prefix, for example, the primary NIC names of the cluster nodes are enp1 (master), enp2 (worker1 node), and enp115235 (worker node 2), you can enter `enp.*`.
        >
        >- If the primary NIC names of the nodes are inconsistent, use "|" to include the naming rules of all nodes in the expression. For example, if the primary NICs of most nodes start with "enp" while the primary NIC of a few nodes starts with "virbr0", you can enter "enp.*|virbr0".

    - Start Calico.

        ```bash
        unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
        kubectl apply -f calico.yaml
        kubectl taint nodes --all node-role.kubernetes.io/master-
        ```

    - Wait for a short period (about 20 seconds), and then run the following command. You can observe that the Pod status returns to normal, as shown in the following figure.

        ```bash
        kubectl get pods -A
        ```

        **Figure 6** Normal status of the management node<a name="fig177641450152500"></a>

        ![Normal status of the management node](../imgs/k8s_deploy_done.png)

### Creating a Cluster

Connect compute nodes to the management node by following the steps below to form a cluster.

1. On the management node, create the token and ca-cert code required for a new node to join the cluster.

    The token and ca-cert code are valid for 24 hours. If they have expired, create them using the following command.

    - Creating a token

        ```bash
        kubeadm token create --print-join-command
        ```

    - Output

        ```output
        kubeadm join <master_ip>:6443 --token <token>     --discovery-token-ca-cert-hash sha256:<hash>
        ```

    - Querying the host name

        ```bash
        hostname
        ```

    >[!NOTE] Note
    >The token and ca-cert code are valid for 24 hours. If they have expired, re-create them using the commands above.

2. On the compute node, run the following command to join the cluster.

    ```bash
    # Copy the output above and add the --node-name field. The value of this field specifies the name of the current node and can be customized, but it must differ from the hostname
    kubeadm join <master_ip>:6443 --token <token>     --discovery-token-ca-cert-hash sha256:xxx --node-name=node-112
    ```

3. On the management node, run the following command to view node information. As shown in the following figure, all Pods running on the newly added node node-112 are in the running status.

    ```bash
    kubectl get pod -A -owide
    ```

    **Figure 7** New node<a name="fig1471911375514"></a>

    ![New node](../imgs/add_new_node.png)

    >[!NOTE] Note
    >Repeat steps 2 and 3 until all compute nodes have joined the management node.

## MindCluster Component Installation

The cluster management components depend on the Ascend Docker Runtime, Ascend Device Plugin, ClusterD, Volcano, and Infer Operator components in MindCluster. Among them, **the management node needs all components, while the compute node only needs the images of the Ascend Device Plugin (version 26.0.0 or later is recommended) and the Ascend Docker Runtime**.

1. Refer to the [Preparing for Installation](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/en/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/01_preparing_for_installation.md) section in the *MindCluster Cluster Scheduling User Guide* to create users, create log directories, build images, and create namespaces.
2. Refer to the [Ascend Docker Runtime](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/en/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/02_ascend_docker_runtime.md) section in the *MindCluster Cluster Scheduling User Guide* to install the Ascend Docker Runtime.
3. Refer to the [Ascend Device Plugin](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/en/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/04_ascend_device_plugin.md) section in the *MindCluster Cluster Scheduling User Guide* to install the Ascend Device Plugin, using the `device-plugin-_xxx_-v{version}.yaml` file for installation.
    >[!NOTE] Note
    >When the Ascend Device Plugin starts, if the `useAscendDocker` parameter in the `xxx.yaml` configuration file is set to `true` and the user has installed the Ascend Docker Runtime and it has taken effect, the driver-related directories under `/usr/local/Ascend` are automatically mounted.
4. Refer to the [Volcano](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/en/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/05_volcano.md) section in the *MindCluster Cluster Scheduling User Guide* to install Volcano.

    >[!NOTE] Note
    >In the single-machine scenario, when installing Volcano by referring to the [Volcano](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/en/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/05_volcano.md) section in the *MindCluster Cluster Scheduling User Guide*, before executing step 9 in the "Volcano" section, you need to modify the `volcano-v{version}.yaml` file in the `volcano-v{version}` directory generated after Volcano decompression, search for the `useClusterInfoManager` field and change its value to `false`, as shown in the following figure. After the modification is complete, execute step 9 in the "Volcano" section.
    >!["useClusterInfoManager" field and set its value to "false"](../imgs/volcano.png)
5. Refer to the [Infer Operator](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/en/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/07_infer_operator.md) section in the *MindCluster Cluster Scheduling User Guide* to install the Infer Operator.
6. Refer to the [ClusterD](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/en/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/06_clusterd.md) section in the *MindCluster Cluster Scheduling User Guide* to install ClusterD.

## Setting Node Labels

Based on the server type, perform the following operations on the management node to set labels for the cluster uniformly.

   >[!NOTE] Note
   >The current script also labels the master node of the K8s cluster as a worker node, meaning that by default the master node can also be used to deploy inference services. If adjustment is needed, users can modify the labeling script themselves.

<!-- npu="910b" id1 -->
1. Atlas 800I A2.

   ```bash
    master=$(kubectl get nodes  | grep  master| grep -v NAME| awk '{print $1}')
    workers=$(kubectl get nodes  | grep -v NAME| awk '{print $1}')

    echo "master node is $master"
    echo "worker node is $workers"

    arch=$(arch)
    echo $arch
    if [[ $arch == aarch64 ]];then
        arch=arm
    else
        arch=x86
    fi

    kubectl label nodes $master masterselector=dls-master-node          --overwrite=true

    for i in $workers;
    do
      kubectl label nodes $i  node-role.kubernetes.io/worker=worker     --overwrite=true
      kubectl label nodes $i  workerselector=dls-worker-node            --overwrite=true
      kubectl label nodes $i  host-arch=huawei-arm                      --overwrite=true
      kubectl label nodes $i  accelerator=huawei-Ascend910              --overwrite=true
      kubectl label nodes $i  accelerator-type=module-910b-8            --overwrite=true
      kubectl label nodes $i  nodeDEnable=on                            --overwrite=true
    done
   ```

    <!-- end id1 -->

    <!-- npu="A3" id2 -->
2. Atlas 800I A3.

   ```bash
    master=$(kubectl get nodes  | grep  master| grep -v NAME| awk '{print $1}')
    workers=$(kubectl get nodes  | grep -v NAME| awk '{print $1}')

    echo "master node is $master"
    echo "worker node is $workers"

    arch=$(arch)
    echo $arch
    if [[ $arch == aarch64 ]];then
        arch=arm
    else
        arch=x86
    fi

    kubectl label nodes $master masterselector=dls-master-node         --overwrite=true

    for i in $workers;
    do
      kubectl label nodes $i  node-role.kubernetes.io/worker=worker    --overwrite=true
      kubectl label nodes $i  workerselector=dls-worker-node           --overwrite=true
      kubectl label nodes $i  host-arch=huawei-arm                     --overwrite=true
      kubectl label nodes $i  accelerator=huawei-Ascend910             --overwrite=true
      kubectl label nodes $i  accelerator-type=module-a3-16            --overwrite=true
      kubectl label nodes $i  nodeDEnable=on                           --overwrite=true
    done
   ```

    <!-- end id2 -->

    <!-- npu="950" id3 -->
3. Ascend 950PR&950DT products (common cluster).

   >[!NOTE] Note
   >`accelerator-type` must be filled in based on the actual form. For a common cluster, use `850-Atlas-8p-8`; for an Atlas 850 air-cooled supernode, change it to `850-SuperPod-Atlas-8`; for an Atlas 950 SuperPoD liquid-cooled supernode, change it to `950-SuperPod-Atlas-8`. For details, see [Creating Node Labels](https://gitcode.com/Ascend/mind-cluster/blob/branch_v26.0.0/docs/en/scheduling/installation_guide/03_installation/manual_installation/01_preparing_for_installation.md#%E5%88%9B%E5%BB%BA%E8%8A%82%E7%82%B9%E6%A0%87%E7%AD%BE).

   ```bash
    master=$(kubectl get nodes  | grep  master| grep -v NAME| awk '{print $1}')
    workers=$(kubectl get nodes  | grep -v NAME| grep -v master| awk '{print $1}')

    echo "master node is $master"
    echo "worker node is $workers"

    arch=$(arch)
    echo $arch
    if [[ $arch == aarch64 ]];then
        arch=arm
    else
        arch=x86
    fi

    kubectl label nodes $master masterselector=dls-master-node         --overwrite=true

    for i in $workers;
    do
      kubectl label nodes $i  node-role.kubernetes.io/worker=worker    --overwrite=true
      kubectl label nodes $i  workerselector=dls-worker-node           --overwrite=true
      kubectl label nodes $i  host-arch=huawei-$arch                   --overwrite=true
      kubectl label nodes $i  accelerator=huawei-npu                   --overwrite=true
      kubectl label nodes $i  accelerator-type=850-Atlas-8p-8          --overwrite=true
      kubectl label nodes $i  nodeDEnable=on                           --overwrite=true
    done
   ```

    <!-- end id3 -->

## Deployment Script Python Dependency Detection and Installation

The following Python dependencies need to be installed only on the Master node of the Kubernetes cluster. Worker nodes do not need to perform the operations in this chapter.

1. Check Python and pip.

    Dependency detection, dependency installation, and deployment command execution must be performed in the same Python environment. Run the following commands:

    ```bash
    PYTHON_BIN=$(command -v python3)
    echo "$PYTHON_BIN"
    "$PYTHON_BIN" --version
    "$PYTHON_BIN" -m pip --version
    ```

    If you execute deployment commands in a venv, first activate the corresponding venv and then run the preceding commands, or explicitly set `PYTHON_BIN` to the Python path of that venv.

2. Prepare the dependency list.

    Open [requirements.txt](https://gitcode.com/Ascend/MindIE-Motor/blob/v3.3.0/examples/deployer/requirements.txt), download the original file, or copy the original content into a `requirements.txt` file.

3. Detect dependencies.

    Run the following detection and installation commands in the directory where `requirements.txt` is located.

    ```bash
    "$PYTHON_BIN" -m pip install \
      --dry-run \
      --no-index \
      -r requirements.txt
    ```

    This command does not install or modify any dependencies. It succeeds when all dependencies in `requirements.txt` are already installed and satisfy the version constraints; it fails when a dependency is missing or does not satisfy the constraints, in which case proceed to the next installation step.

4. Install dependencies through a pip source.

    Configure an available Python package source. The following uses the Huawei Cloud PyPI mirror as an example:

    ```bash
    PIP_INDEX_URL=${PIP_INDEX_URL:-https://repo.huaweicloud.com/repository/pypi/simple}

    "$PYTHON_BIN" -m pip install \
      --disable-pip-version-check \
      --index-url "$PIP_INDEX_URL" \
      -r requirements.txt
    ```

    This command only installs missing dependencies or those that do not satisfy the constraints; dependencies that already satisfy the constraints remain unchanged. Before performing the installation, ensure that the preceding package source is accessible. If the deployment environment cannot directly access the public network, use an accessible internal Python package source.

5. Verify dependencies.

    ```bash
    "$PYTHON_BIN" - <<'PY'
    from importlib.metadata import version
    import httpx
    import tqdm
    import yaml

    data = yaml.safe_load("a: 1\n")
    assert yaml.safe_load(yaml.safe_dump(data)) == data
    print("httpx", version("httpx"), "ready")
    print("PyYAML", version("PyYAML"), "ready")
    print("tqdm", version("tqdm"), "ready")
    PY
    ```

    If the system Python does not allow software packages to be installed directly, use a venv and ensure that subsequent deployment commands also use the Python of that venv.
