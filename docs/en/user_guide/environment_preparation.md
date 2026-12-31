# Environment Preparation

This document describes the environment preparation required for deploying MindIE Motor, covering dependency component descriptions, Ascend HDK and Docker installation, Kubernetes cluster setup, MindCluster component installation, and node label settings.

## Hardware Requirements

<div style="margin-left: 2.75em">

<table width="100%" style="table-layout: fixed">
  <colgroup>
    <col style="width: 12%">
    <col style="width: 22%">
    <col style="width: 22%">
    <col style="width: 22%">
    <col style="width: 22%">
  </colgroup>
  <tr>
    <th align="left" rowspan="2">Configuration</th>
    <th align="center" colspan="2">General-purpose computing</th>
    <th align="center" colspan="2">Intelligent computing</th>
  </tr>
  <tr>
    <th align="center">Recommended Configuration</th>
    <th align="center">Minimum Requirements</th>
    <th align="center">Recommended Configuration</th>
    <th align="center">Minimum Requirements</th>
  </tr>
  <tr>
    <td>CPU</td>
    <td align="center">2 × 48 cores, 2.6 GHz</td>
    <td align="center">20 cores</td>
    <td align="center">128 cores</td>
    <td align="center">64 cores</td>
  </tr>
  <tr>
    <td>Memory</td>
    <td align="center">8 × 32 GB (256 GB in total)</td>
    <td align="center">8 GB</td>
    <td align="center">1,000 GB</td>
    <td align="center">256 GB</td>
  </tr>
  <tr>
    <td>Disk</td>
    <td align="center">12 × 1,920 GB SATA SSD (6 Gb/s)</td>
    <td align="center">No explicit limit</td>
    <td align="center">12 × 1,920 GB SATA SSD (6 Gb/s)</td>
    <td align="center">No explicit limit</td>
  </tr>
</table>

<p>The minimum CPU requirement for general-purpose computing is calculated by the number of instances. Each Controller instance requires 4 cores, and each Coordinator instance requires 16 cores, totaling 20 cores when one instance of each is deployed.</p>

<p><b>Node description</b></p>

<ul>
<li><b>General-purpose computing node</b>: CPU-centric and highly versatile, responsible for routine logical tasks such as instance management and request scheduling.</li>
<li><b>Intelligent computing node</b>: centered on AI chips such as NPUs / GPUs, good at large-scale parallel computing, responsible for heavy-load AI tasks such as model inference.</li>
<li><b>Collaboration mode</b>: general-purpose computing nodes are responsible for instance management and request scheduling, and intelligent computing nodes are responsible for model inference; the two divide the work and collaborate. General-purpose computing nodes are optional; when not configured, the Controller, Coordinator, and inference engines all run on intelligent computing nodes.</li>
</ul>

<p><b>Deployment suggestion</b>: deploy the inference engine (such as vLLM) on intelligent computing nodes; deploy the Controller and Coordinator on general-purpose computing nodes first.</p>

</div>

## Software Requirements

MindIE Motor depends on the container orchestration capabilities provided by Kubernetes, including Pod deployment, service exposure, health probes, and fault restart, to ensure safe service running. It also depends on MindCluster to provide Ascend cluster scheduling capabilities, implementing functions such as NPU resource scheduling and automatic fault recovery. Its deployment diagram is shown in [Figure 1 Overall Deployment View of the K8s Cluster](#fig698114995216), and the specific component names and function descriptions it depends on are shown in [Table 1 Dependency List](#table9819144513712).

**Figure 1** Overall deployment view of the K8s cluster<a name="fig698114995216"></a>

![Overall deployment view of the K8s cluster](../../zh/imgs/overall_deployment_view_of_k8s.png)

**Table 1** Dependency list<a name="table9819144513712"></a>

|Dependency Package|Minimum Version|Software Description|Installed on the Management Node (master node)?|Installed on the Compute Node (worker node)?|
|--|--|--|--|--|
|**Firmware and Driver**|-|-|-|-|
|Ascend HDK|25.6.RC3.1|NPU driver tool, on which the inference engine depends.|Y|Y|
|**Image Management Tool**|-|-|-|-|
|Docker|≥ 16.x.x|Image loading and usage.|Y|Y|
|**Running Environment**|-|-|-|-|
|Python|≥ 3.11|Executes deployment scripts. The inference process is in a container, and installation on every compute node is not required.|Y|N|
|**Kubernetes Container Orchestration**|-|-|-|-|
|kubectl|≥ 1.17.x (1.19.x recommended)|Command-line tool of Kubernetes.|Y|N|
|kubeadm|≥ 1.17.x (1.19.x recommended)|Tool for creating and managing Kubernetes clusters.|Y|Y|
|kubelet|≥ 1.17.x (1.19.x recommended)|Used to start containers on each node in the cluster.|Y|Y|
|**MindCluster Cluster Scheduling**|-|-|-|-|
|Ascend Device Plugin|26.2.X or later|Based on the Kubernetes device plugin mechanism, provides device discovery, allocation, and health status reporting for Ascend AI processors, enabling Kubernetes to manage Ascend AI processor resources. Must be installed after Ascend Docker Runtime is installed before use.|Y|Y|
|ClusterD|26.2.X or later|Users who use whole-card scheduling, static vNPU scheduling, dynamic vNPU scheduling, checkpoint resumption, elastic training, inference card fault recovery, or inference card fault rescheduling must install ClusterD.|Y|N|
|Volcano|26.2.X or later|Based on the open source Volcano scheduling plugin mechanism, adds features such as affinity scheduling and fault rescheduling for Ascend AI processors, maximizing the computing performance of Ascend AI processors.|Y|N|
|Ascend Docker Runtime|26.2.X or later|Provides Ascend containerization support for Docker or Containerd, automatically mounting the required files and device dependencies.|Y|Y|
|Infer Operator|26.2.X or later|Creates inference instance Workloads and Services, providing manual scaling capabilities for inference instances.|Y|N|

>[!NOTE] Note
>The meanings of Y and N in the preceding table are as follows:
>
>- Y: needs to be installed.
>- N: does not need to be installed.

## Ascend HDK and Docker Installation

1. Ascend HDK has been installed on all servers. If not, see the [Ascend HDK Installation and Deployment Guide](https://support.huawei.com/enterprise/zh/ascend-computing/ascend-hdk-pid-252764743?category=installation-upgrade&subcategory=software-deployment-guide), and select the corresponding driver version based on the product series and model.

    >[!NOTE] Note
    >The corresponding servers need to refer to the corresponding driver and firmware installation guides and select the latest version of the document for reference, for example:
    >- Atlas 800I A2 inference server: see "Atlas A2 Central Inference and Training Hardware xxx NPU Driver and Firmware Installation Guide"
    >- Atlas 800I A3 SuperPoD server: see "Atlas A3 Central Inference and Training Hardware xxx NPU Driver and Firmware Installation Guide"

2. Install Docker on the host by yourself (version 16.x.x or later). For Docker installation, see the [Docker Installation Guide](https://docs.docker.com/get-started/get-docker/).

## Kubernetes Installation

Install Kubernetes based on an image source. Both automated script installation and manual installation are currently supported, and automated script installation is recommended. You can also refer to the [Kubernetes official website](https://kubernetes.io/zh-cn/docs/setup/) for installation.

### Pre-checks

1. Docker has been installed in advance.

2. View the Docker configuration.

    ```bash
    vim /etc/docker/daemon.json
    ```

    Check the mandatory items (save directly after configuration). The example is as follows:
    - Check the "exec-opts" configuration item, which must be `native.cgroupdriver=systemd`.
    - Check the "insecure-registries" configuration item, which must contain `swr.cn-north-4.myhuaweicloud.com` and `registry.cn-hangzhou.aliyuncs.com`.

    ```JSON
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

    # Set a new proxy; configure a valid network proxy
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
    # HTTP_PROXY and HTTPS_PROXY must be visible
    systemctl show docker --property=Environment
    ```

4. Check the storage space. Ensure that the used space of the root directory is less than 85%; otherwise, image loss may occur.

    ```bash
    # View the server disk space
    df -h
    ```

### Automated Installation (Recommended)

The script installs Kubernetes 1.23.0 and Calico 3.24.5 by default. This version combination supports the normal deployment of MindIE Motor.

1. Prepare the scripts.

    The [installation scripts](https://gitcode.com/Ascend/MindIE-Motor/tree/master/docs/zh/user_guide/deployment/k8s/deployment_script) for K8s are prepared in the current directory. Copy the folder directly to the servers where installation is needed.

2. Configure parameters.

    Modify the script configuration file env.conf. The content to be configured is as follows:

      ```bash
      # HOST_IP is the IP address of the current node, in the format: HOST_IP=<IP address>

      HOST_IP="141.61.73.111"

      # Regular expression for Calico NIC auto-detection
      # Command for querying the primary NIC: ip route | grep default
      #
      # Principle:
      # Calico runs on every server in the cluster (Calico is configured only on the management node, and the configuration applies to all nodes in the cluster). Therefore, the preceding expression must ensure that Calico can find the NIC on every server in the cluster:
      # If the primary NIC names of all nodes in the cluster (found through ip route | grep default) have the same prefix, for example, the primary NIC names of the cluster nodes are enp1 (master), enp2 (worker node 1), and enp115235 (worker node 2), you can enter enp.*.
      # If the primary NIC names of the nodes are inconsistent, use | to include the naming rules of all nodes in the expression. For example, if the primary NIC of most nodes starts with "enp" and that of some nodes starts with "virbr0", enter "enp.*|virbr0".
      IP_AUTODETECTION_IFACE="xxx"

      # ---------- Network proxy (optional; the script tests direct connection first, then the proxy, and uses whichever works) ----------
      HTTP_PROXY="http://<proxy_server>:<proxy_port>"
      HTTPS_PROXY="https://<proxy_server>:<proxy_port>"
      NO_PROXY="127.0.0.1,localhost,141.61.0.0/16"
      ```

3. Pre-check.

    Run the following command. The script checks the Docker configuration, external network connectivity, Docker network connectivity, and root directory usage. If the check fails, check whether the corresponding function of the environment is normal.

      ```bash
      source env.conf && sudo -E bash deploy_k8s.sh precheck
      ```

4. Formal installation.

    The script automatically performs all operations in the [Manual Installation](#manual-installation) section. If an error occurs, check the environment problem based on the log information.

      ```bash
      # Management node
      source env.conf && sudo -E bash deploy_k8s.sh master
      # Compute node
      source env.conf && sudo -E bash deploy_k8s.sh worker
      ```

    After the installation is complete, jump directly to the [Creating the Cluster](#creating-the-cluster) section to continue.

### Manual Installation

1. Obtain the Kubernetes components.

    Run the installation command on the server command line. You can modify the installation command to specify the installation version (for example, yum install -y **kubelet-1.23.0-00** **kubeadm-1.23.0-00** **kubectl-1.23.0-00**). The following uses the openEuler OS and ARM architecture as an example (the image source can be modified as needed for other OSs and architectures). The overall installation command example is as follows.

      ```bash
      # Back up the old source repositories to avoid interference
      mkdir -p /etc/yum.repos.d/disabled
      mv /etc/yum.repos.d/*.repo /etc/yum.repos.d/disabled/ 2>/dev/null

      # Set the source repositories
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
    >- The proxy must be configured before installation.
    >- After the installation is complete, restore the source repositories in the /etc/yum.repos.d/disabled folder as needed.

2. Install the Kubernetes dependencies.

    ```bash
    unset http_proxy
    unset https_proxy
    unset HTTP_PROXY
    unset HTTPS_PROXY
    kubeadm config images list
    ```

    >[!NOTE] Note
    >The proxy configuration must be cleared when the preceding command is executed; otherwise, a later version mismatch may occur.

    The query result is shown in the following figure.

    **Figure 2** Image result example<a name="fig17764145015239"></a>

    ![Image result example](../../zh/imgs/k8s_list.png)

    All the images in the preceding figure need to be obtained. The following provides two image acquisition methods:

    >```bash
    ># Method 1 (recommended): use the Alibaba Cloud image repository
    ># Pull the images
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-apiserver:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-controller-manager:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-scheduler:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-proxy:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/pause:3.6
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/etcd:3.5.1-0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/coredns:v1.8.6
    >
    ># Rename
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-apiserver:v1.23.0 k8s.gcr.io/kube-apiserver:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-controller-manager:v1.23.0 k8s.gcr.io/kube-controller-manager:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-scheduler:v1.23.0 k8s.gcr.io/kube-scheduler:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-proxy:v1.23.0 k8s.gcr.io/kube-proxy:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/pause:3.6 k8s.gcr.io/pause:3.6
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/etcd:3.5.1-0 k8s.gcr.io/etcd:3.5.1-0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/coredns:v1.8.6 k8s.gcr.io/coredns/coredns:v1.8.6
    >
    ># Clean up useless images
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-apiserver:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-controller-manager:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-scheduler:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-proxy:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/pause:3.6
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/etcd:3.5.1-0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/coredns:v1.8.6
    >
    ># Method 2: visit the image synchronization website and download the K8s components of the corresponding version
    >https://docker.aityp.com/s/registry.k8s.io
    >```

3. Run the following command to clear the system network proxy environment variables. The Kubernetes core components (kubeadm/kubelet) need to directly access services such as the API Server. A network proxy intercepts or tampers with such requests, which may make Kubernetes services unavailable (**After the compute node completes this step, jump to the "Creating the Cluster" step; the management node continues downward**).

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
    >The compute node only needs to complete this step. After completion, jump to [Creating the Cluster](#creating-the-cluster) to continue; the management node continues with the subsequent steps.

4. Initialize kubeadm.

    Use the following command to initialize the Kubernetes cluster. When the output shown in the following figure appears, the initialization is successful.

    ```bash
    kubeadm init --kubernetes-version={*parameter 1: kubelet_version*} --pod-network-cidr=xxx.xxx.0.0/16 --apiserver-advertise-address={*parameter 2: host_ip*}
    mkdir -p $HOME/.kube;
    cp -f /etc/kubernetes/admin.conf $HOME/.kube/config;
    chown $(id -u):$(id -g) $HOME/.kube/config
    ```

    The preceding command line has two parameter values that the user needs to configure:
    - kubelet_version: the kubelet version number, which can be queried with the `kubelet --version` command.
    - host_ip: the host IP address.

    **Figure 3** Kubernetes cluster initialized successfully

    ![Kubernetes cluster initialized successfully](../../zh/imgs/k8sinitialized_successfully_.png)

5. <a id="step0001"></a>Run the following command to check whether the current default startup items are normal. As shown in the following figure, the Pod whose name starts with coredns should be in the pending state, and the other Pods should be in the running state.

    ```bash
    kubectl get pods -A
    ```

    **Figure 4** Viewing the status

    ![Viewing the status](../../zh/imgs/k8s_deploy_coredns_pending.png)

6. A network protocol framework service needs to be added to the K8s cluster to remove the pending state of the Pod whose name starts with coredns. The Calico component is recommended.
    - Run the following command to obtain the Calico-related images.

        ```bash
        # Confirm the architecture first, and then run the corresponding branch (aarch64=ARM, x86_64=x86)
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
        >Kubernetes and Calico have a version matching relationship. The preceding operations use version 3.24.5 as an example. To change it, query the matching version and download it yourself.

    - Run the following command to download the Calico yaml file (the network proxy must be configured before this step is executed).

        ```bash
       curl -L -k -O https://docs.projectcalico.org/v3.24/manifests/calico.yaml
        ```

    - Run the vim calico.yaml command to modify the file, find the "CALICO_IPV4POOL_IPIP" field, and add the following content above it (around line 4522):

        ```yaml
        - name: IP_AUTODETECTION_METHOD
          value: "interface={*NIC matching expression*}"
        ```

        **Figure 5** Modified content<a name="fig177641450152400"></a>

        ![Modified content](../../zh/imgs/edit_calico_yaml.png)

        >[!NOTE] Note
        >Calico runs on every server in the cluster (Calico is configured only on the management node, and the configuration applies to all nodes in the cluster). Therefore, the preceding expression must ensure that Calico can find the NIC on every server in the cluster:
        >
        >- If the primary NIC names of all nodes in the cluster (found through ip route | grep default) have the same prefix, for example, the primary NIC names of the cluster nodes are enp1 (master), enp2 (worker node 1), and enp115235 (worker node 2), you can enter enp.*.
        >
        >- If the primary NIC names of the nodes are inconsistent, use "|" to include the naming rules of all nodes in the expression. For example, if the primary NIC of most nodes starts with "enp" and that of some nodes starts with "virbr0", enter "enp.*|virbr0".

    - Start Calico.

        ```bash
        unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
        kubectl apply -f calico.yaml
        kubectl taint nodes --all node-role.kubernetes.io/master-
        ```

    - Wait for a short period (about 20 seconds), and run the following command. You can observe that the Pod status returns to normal, as shown in the following figure.

        ```bash
        kubectl get pods -A
        ```

        **Figure 6** Normal state of the management node<a name="fig177641450152500"></a>

        ![Normal state of the management node](../../zh/imgs/k8s_deploy_done.png)

### Creating the Cluster

Use the following steps to connect the compute nodes to the management node, forming a cluster.

1. On the management node, create the token and ca-cert code required for a new node to join the cluster.

    The token and ca-cert code are valid for 24 hours. If they have expired, create them with the following command.

    - Create the token

        ```bash
        kubeadm token create --print-join-command
        ```

    - The following output is displayed

        ```output
        kubeadm join <master_ip>:6443 --token <token>     --discovery-token-ca-cert-hash sha256:<hash>
        ```

    - Query the host name

        ```bash
        hostname
        ```

    >[!NOTE] Note
    >The token and ca-cert code are valid for 24 hours. If they have expired, create them again with the preceding commands.

2. Run the following command on the compute node to join the cluster.

    ```bash
    # Copy the preceding output, add the --node-name field. The field content is the name of the current node, which can be specified by yourself but must not be the same as the host name
    kubeadm join <master_ip>:6443 --token <token>     --discovery-token-ca-cert-hash sha256:xxx --node-name=node-112
    ```

3. Run the following command on the management node to view the node information. As shown in the following figure, the Pods running on the new node node-112 are all in the running state.

    ```bash
    kubectl get pod -A -owide
    ```

    **Figure 7** New node<a name="fig1471911375514"></a>

    ![New node](../../zh/imgs/add_new_node.png)

    >[!NOTE] Note
    >Repeat steps 2 and 3 until all compute nodes have joined the management node.

## MindCluster Component Installation

The cluster management components depend on Ascend Docker Runtime, Ascend Device Plugin, ClusterD, Volcano, and Infer Operator in MindCluster. Install all the MindCluster components on the management node (the master node of the K8s cluster); on the compute nodes (slave nodes of the K8s cluster), only the Ascend Docker Runtime component needs to be installed, and the Ascend Device Plugin image needs to be loaded in Docker.

1. See the [Preparation Before Installation](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/01_preparing_for_installation.md) section of the MindCluster Cluster Scheduling User Guide to complete creating users, creating log directories, building images, and creating namespaces.
2. See the [Ascend Docker Runtime](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/02_ascend_docker_runtime.md) section of the MindCluster Cluster Scheduling User Guide to install Ascend Docker Runtime.
3. See the [Ascend Device Plugin](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/04_ascend_device_plugin.md) section of the MindCluster Cluster Scheduling User Guide to install Ascend Device Plugin, using the device-plugin-_xxx_-v\{version\}.yaml file.
    >[!NOTE] Note
    >When Ascend Device Plugin starts, if the "useAscendDocker" parameter in the _xxx_.yaml configuration file is set to "true" and the user has installed Ascend Docker Runtime and it takes effect, the driver-related directories under "/usr/local/Ascend" are automatically mounted.
4. See the [Volcano](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/05_volcano.md) section of the MindCluster Cluster Scheduling User Guide to install Volcano.

    >[!NOTE] Note
    >In the single-machine scenario, when installing Volcano according to the [Volcano](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/05_volcano.md) section of the MindCluster Cluster Scheduling User Guide, before performing step 9 in the "Volcano" section, you need to modify the volcano-v{version}.yaml file in the v{version} directory generated after Volico decompression, search for the "useClusterInfoManager" field, and change the value to "false", as shown in the following figure. After the modification, perform step 9 in the "Volcano" section.
    >!["useClusterInfoManager" field and change the value to "false"](../../zh/imgs/volcano.png)
5. See the [Infer Operator](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/07_infer_operator.md) section of the MindCluster Cluster Scheduling User Guide to install Infer Operator.
6. See the [ClusterD](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/06_clusterd.md) section of the MindCluster Cluster Scheduling User Guide to install ClusterD.

## Setting Node Labels

Based on the server type, perform the following operations on the management node to set labels uniformly for the cluster.

   >[!NOTE] Note
   >The current script also labels the master node of the K8s cluster as a worker node, that is, the master node can also be used to deploy inference services by default. To adjust this, you can modify the labeling script yourself.

<!-- npu="910b" id1 -->
1. Atlas 800I A2 inference server.

   ```bash
    master=$(kubectl get nodes  | grep  master| grep -v NAME| awk '{print $1}')
    workers=$(kubectl get nodes  | grep -v NAME| awk '{print $1}')

    echo "The master node is $master"
    echo "The worker nodes are $workers"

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
2. Atlas 800I A3 SuperPoD server.

   ```bash
    master=$(kubectl get nodes  | grep  master| grep -v NAME| awk '{print $1}')
    workers=$(kubectl get nodes  | grep -v NAME| awk '{print $1}')

    echo "The master node is $master"
    echo "The worker nodes are $workers"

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
3. Ascend 950PR&950DT products (ordinary cluster).

   >[!NOTE] Note
   >`accelerator-type` needs to be filled in based on the actual form. An ordinary cluster uses `850-Atlas-8p-8`; for an Atlas 850 SuperPoD (Air-Cooled), change it to `850-SuperPod-Atlas-8`; for an Atlas 950 SuperPoD (Liquid-Cooled), change it to `950-SuperPod-Atlas-8`. For details, see [Creating Node Labels](https://gitcode.com/Ascend/mind-cluster/blob/branch_v26.0.0/docs/zh/scheduling/installation_guide/03_installation/manual_installation/01_preparing_for_installation.md#%E5%88%9B%E5%BB%BA%E8%8A%82%E7%82%B9%E6%A0%87%E7%AD%BE).

   ```bash
    master=$(kubectl get nodes  | grep  master| grep -v NAME| awk '{print $1}')
    workers=$(kubectl get nodes  | grep -v NAME| grep -v master| awk '{print $1}')

    echo "The master node is $master"
    echo "The worker nodes are $workers"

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

The following Python dependencies need to be installed only on the Master node of the Kubernetes cluster. Worker nodes do not need to perform the operations in this section.

1. Check Python and pip.

    Detecting dependencies, installing dependencies, and executing deployment commands must be performed in the same Python environment. Run the following commands:

    ```bash
    PYTHON_BIN=$(command -v python3)
    echo "$PYTHON_BIN"
    "$PYTHON_BIN" --version
    "$PYTHON_BIN" -m pip --version
    ```

    If the deployment commands are executed in a venv, enter the venv first and then run the preceding commands, or explicitly set `PYTHON_BIN` to the Python path of that venv.

2. Prepare the dependency list.

    Open [requirements.txt](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/requirements.txt), download the original file, or copy the original content into the `requirements.txt` file.

3. Detect the dependencies.

    Run the following detection and installation commands in the directory where `requirements.txt` is located.

    ```bash
    "$PYTHON_BIN" -m pip install \
      --dry-run \
      --no-index \
      -r requirements.txt
    ```

    This command does not install or modify any dependency. When the dependencies in `requirements.txt` are all installed and satisfy the version constraints, the command succeeds; when there are missing dependencies or dependencies that do not satisfy the constraints, the command fails, and you proceed to the next step for installation.

4. Install the dependencies through a pip source.

    Configure an available Python package source. The following uses the Huawei Cloud PyPI mirror as an example:

    ```bash
    PIP_INDEX_URL=${PIP_INDEX_URL:-https://repo.huaweicloud.com/repository/pypi/simple}

    "$PYTHON_BIN" -m pip install \
      --disable-pip-version-check \
      --index-url "$PIP_INDEX_URL" \
      -r requirements.txt
    ```

    This command supplements only the missing dependencies or those that do not satisfy the constraints; dependencies that already satisfy the constraints remain unchanged. Before installation, ensure that the preceding package source is accessible; if the deployment environment cannot directly access the public network, use an accessible internal Python package source.

5. Verify the dependencies.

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

    If the system Python does not allow direct package installation, use a venv, and ensure that subsequent deployment commands also use the Python of that venv.
