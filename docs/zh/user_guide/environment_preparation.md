# 环境准备

本文档介绍MindIE Motor部署所需要的环境准备工作，涵盖依赖组件说明、Ascend HDK与Docker安装、Kubernetes集群搭建、MindCluster组件安装以及节点标签设置等内容。

## 硬件要求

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
    <th align="left" rowspan="2">配置</th>
    <th align="center" colspan="2">通算</th>
    <th align="center" colspan="2">智算</th>
  </tr>
  <tr>
    <th align="center">推荐配置</th>
    <th align="center">最低要求</th>
    <th align="center">推荐配置</th>
    <th align="center">最低要求</th>
  </tr>
  <tr>
    <td>CPU</td>
    <td align="center">2 × 48 核，2.6 GHz</td>
    <td align="center">20 核</td>
    <td align="center">128 核</td>
    <td align="center">64 核</td>
  </tr>
  <tr>
    <td>内存</td>
    <td align="center">8 × 32 GB（总计 256 GB）</td>
    <td align="center">8 GB</td>
    <td align="center">1,000 GB</td>
    <td align="center">256 GB</td>
  </tr>
  <tr>
    <td>硬盘</td>
    <td align="center">12 × 1,920 GB SATA SSD（6 Gb/s）</td>
    <td align="center">无明确限制</td>
    <td align="center">12 × 1,920 GB SATA SSD（6 Gb/s）</td>
    <td align="center">无明确限制</td>
  </tr>
</table>

<p>通算 CPU 最低要求按实例数计算。每个 Controller 实例需 4 核，每个 Coordinator 实例需 16 核，各部署 1 个实例时合计 20 核。</p>

<p><b>节点说明</b></p>

<ul>
<li><b>通算节点</b>：以 CPU 为核心，通用性强，负责实例管理、请求调度等常规逻辑任务。</li>
<li><b>智算节点</b>：以 NPU / GPU 等 AI 芯片为核心，擅长大规模并行计算，负责模型推理等重负载 AI 任务。</li>
<li><b>协作方式</b>：通算节点负责实例管理与请求调度，智算节点负责模型推理，二者分工协作。通算节点为可选项；未配置时，Controller、Coordinator 和推理引擎均运行在智算节点。</li>
</ul>

<p><b>部署建议</b>：推理引擎（如 vLLM）部署在智算节点；Controller 和 Coordinator 优先部署在通算节点。</p>

</div>

## 软件要求

MindIE Motor依赖Kubernetes提供的容器编排能力，包括Pod部署、服务暴露、健康探针与故障重启，从而保证服务的安全运行；同时依赖MindCluster提供昇腾集群调度能力，实现NPU资源调度、故障自动恢复等功能。其部署示意图如[图1 K8s集群整体部署视图](#fig698114995216)所示，依赖的具体组件名称及功能说明如[表1 依赖列表](#table9819144513712)所示。

**图 1** K8s集群整体部署视图<a name="fig698114995216"></a>

![K8s集群整体部署视图](../imgs/overall_deployment_view_of_k8s.png)

**表 1** 依赖列表<a name="table9819144513712"></a>

|依赖包|最低版本|软件说明|管理节点（master节点）是否安装|计算节点（worker节点）是否安装|
|--|--|--|--|--|
|**固件与驱动**|-|-|-|-|
|Ascend HDK|25.6.RC3.1|NPU驱动工具，推理引擎依赖该组件。|Y|Y|
|**镜像管理工具**|-|-|-|-|
|Docker|≥ 16.x.x|镜像加载与使用。|Y|Y|
|**运行环境**|-|-|-|-|
|Python|≥ 3.11|执行部署脚本。推理进程在容器内，不要求每台计算节点安装。|Y|N|
|**Kubernetes 容器编排**|-|-|-|-|
|kubectl|≥ 1.17.x（推荐 1.19.x）|Kubernetes的命令行工具。|Y|N|
|kubeadm|≥ 1.17.x（推荐 1.19.x）|创建和管理Kubernetes集群工具。|Y|Y|
|kubelet|≥ 1.17.x（推荐 1.19.x）|在集群中的每个节点上用来启动容器。|Y|Y|
|**MindCluster 集群调度**|-|-|-|-|
|Ascend Device Plugin|26.2.X以上|基于Kubernetes设备插件机制，提供昇腾AI处理器的设备发现、分配和健康状态上报功能，使能Kubernetes管理昇腾AI处理器资源。需安装Ascend Docker Runtime后方可使用。|Y|Y|
|ClusterD|26.2.X以上|使用整卡调度、静态vNPU调度、动态vNPU调度、断点续训、弹性训练、推理卡故障恢复或推理卡故障重调度的用户，必须安装ClusterD。|Y|N|
|Volcano|26.2.X以上|基于开源Volcano调度插件机制，增加昇腾AI处理器的亲和性调度、故障重调度等特性，最大化发挥昇腾AI处理器计算性能。|Y|N|
|Ascend Docker Runtime|26.2.X以上|提供Docker或Containerd的昇腾容器化支持，自动挂载所需文件和设备依赖。|Y|Y|
|Infer Operator|26.2.X以上|创建推理实例Workload与Service，提供推理实例的手动扩缩容能力。|Y|N|

>[!NOTE] 说明
>以上表格中的Y和N含义解释如下：
>
>- Y：表示需要安装。
>- N：表示不需要安装。

## Ascend HDK与Docker安装

1. 所有服务器已经安装过Ascend HDK。如未安装，请参考[Ascend HDK安装部署指导](https://support.huawei.com/enterprise/zh/ascend-computing/ascend-hdk-pid-252764743?category=installation-upgrade&subcategory=software-deployment-guide)，根据产品系列和型号选择对应版本驱动。

    >[!NOTE] 说明
    >对应的服务器需要参考对应的驱动和固件安装指南，并选择最新版本的文档进行参考，比如：
    >- Atlas 800I A2推理服务器：参考《Atlas A2 中心推理和训练硬件 xxx NPU驱动和固件安装指南》
    >- Atlas 800I A3超节点服务器：参考《Atlas A3 中心推理和训练硬件 xxx NPU驱动和固件安装指南》

2. 用户在宿主机自行安装Docker（版本要求大于或等于16.x.x）。Docker的安装请参考[Docker安装指导](https://docs.docker.com/get-started/get-docker/)。

## Kubernetes安装

基于镜像源安装Kubernetes。当前支持自动化脚本安装和手动安装两种方式，推荐使用自动化脚本进行安装。也可参考[Kubernetes 官网](https://kubernetes.io/zh-cn/docs/setup/)进行安装。

### 前置检查

1. 已预先安装Docker。

2. 查看Docker配置。

    ```bash
    vim /etc/docker/daemon.json
    ```

    检查必配项（配置完成后直接保存），示例如下：
    - 查看"exec-opts"配置项，必须为`native.cgroupdriver=systemd`。
    - 查看"insecure-registries"配置项，必须包含`swr.cn-north-4.myhuaweicloud.com`、`registry.cn-hangzhou.aliyuncs.com`。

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

3. 配置Docker代理。

    ```bash
    # 备份旧的代理
    mkdir -p /etc/systemd/system/docker.service.d/backup
    mv /etc/systemd/system/docker.service.d/*.conf /etc/systemd/system/docker.service.d/backup/ 2>/dev/null

    # 设置新代理，请配置有效的网络代理
    cat > /etc/systemd/system/docker.service.d/http-proxy.conf << 'EOF'
    [Service]
    Environment="HTTP_PROXY=http://<proxy_server>:<proxy_port>"
    Environment="HTTPS_PROXY=https://<proxy_server>:<proxy_port>"
    Environment="NO_PROXY=<proxy_server>"
    EOF
    ```

    验证配置是否生效。

    ```bash
    # 重启Docker
    systemctl daemon-reload
    systemctl restart docker
    # 必须能看到 HTTP_PROXY、HTTPS_PROXY
    systemctl show docker --property=Environment
    ```

4. 检查存储空间，必须保证根目录已用空间小于85%，否则可能发生镜像丢失。

    ```bash
    # 查看服务器硬盘空间
    df -h
    ```

### 自动安装（推荐）

脚本默认安装1.23.0版本的kubernetes、3.24.5版本的Calico，该版本组合能够支持MindIE Motor的正常部署。

1. 准备脚本。

    当前目录下准备了k8s的[安装脚本](https://gitcode.com/Ascend/MindIE-Motor/tree/master/docs/zh/user_guide/deployment/k8s/deployment_script)，将该文件夹直接拷贝至需要安装的服务器。

2. 配置参数。

    修改脚本配置文件env.conf，需要配置内容如下：

      ```bash
      # HOST_IP 为当前节点 IP，格式：HOST_IP=<IP地址>

      HOST_IP="141.61.73.111"

      # Calico 网卡自动探测正则表达式
      # 查询主网卡命令：ip route | grep default
      #
      # 原理说明：
      # Calico会运行在集群中的每一个服务器上（只在管理节点配置Calico，该配置会应用于集群中的所有节点），因此，上述表达式要保证Calico能够在集群中的每台服务器都找到网卡：
      # 如果整个集群所有节点的主网卡名称（通过ip route | grep default查找）前缀相同，例如：集群各节点主网卡名称分别为enp1（master）、enp2（worker1节点）、enp115235（worker节点2），可以填写为enp.*。
      # 如果各节点主网卡名称不一致，需用 | 把各节点的命名规则都写进表达式。例如：多数节点主网卡为"enp"开头，个别节点主网卡为"virbr0"开头，可填写为"enp.*|virbr0"。
      IP_AUTODETECTION_IFACE="xxx"

      # ---------- 网络代理（可选；脚本会先测直连、再测代理，哪条通用哪条） ----------
      HTTP_PROXY="http://<proxy_server>:<proxy_port>"
      HTTPS_PROXY="https://<proxy_server>:<proxy_port>"
      NO_PROXY="127.0.0.1,localhost,141.61.0.0/16"
      ```

3. 预检查。

    执行以下命令，脚本将检测：Docker配置、外网网络连通性、Docker网络连通性、根目录使用率。如果检查不通过，请排查环境对应功能是否正常。

      ```bash
      source env.conf && sudo -E bash deploy_k8s.sh precheck
      ```

4. 正式安装。

    脚本会自动执行[手动安装](#手动安装)章节的所有操作，如出现错误，请结合日志信息排查环境问题。

      ```bash
      # 管理节点
      source env.conf && sudo -E bash deploy_k8s.sh master
      # 计算节点
      source env.conf && sudo -E bash deploy_k8s.sh worker
      ```

    安装完毕后，直接跳转至[创建集群](#创建集群)章节继续操作。

### 手动安装

1. 获取Kubernetes组件。

    在服务器命令行中执行安装命令，可以修改安装命令以指定安装版本（例如：yum install -y **kubelet-1.23.0-00** **kubeadm-1.23.0-00** **kubectl-1.23.0-00**），以openEuler操作系统、ARM架构为例（其余操作系统和架构可视情况修改镜像源），整体安装命令示例如下。

      ```bash
      # 备份旧的源仓库，避免干扰
      mkdir -p /etc/yum.repos.d/disabled
      mv /etc/yum.repos.d/*.repo /etc/yum.repos.d/disabled/ 2>/dev/null

      # 设置源仓库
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

      # 开始安装
      yum install -y kubelet-1.23.0-00 kubeadm-1.23.0-00 kubectl-1.23.0-00
      ```

    >[!NOTE] 说明
    >- 安装前必须配置代理。
    >- 安装完成后请根据需要将/etc/yum.repos.d/disabled文件夹下的源仓库复原。

2. 安装Kubernetes的依赖。

    ```bash
    unset http_proxy
    unset https_proxy
    unset HTTP_PROXY
    unset HTTPS_PROXY
    kubeadm config images list
    ```

    >[!NOTE] 说明
    >执行上述命令时必须清除代理配置，否则可能导致后续版本不匹配。

    查询结果如下图所示。

    **图 2** 镜像结果示例<a name="fig17764145015239"></a>

    ![镜像结果示例](../imgs/k8s_list.png)

    需要获取上图中的所有镜像，以下提供两种镜像获取方式：

    >```bash
    >#方案一（推荐）：使用阿里云镜像仓库
    >#拉取镜像
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-apiserver:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-controller-manager:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-scheduler:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/kube-proxy:v1.23.0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/pause:3.6
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/etcd:3.5.1-0
    >docker pull registry.cn-hangzhou.aliyuncs.com/google_containers/coredns:v1.8.6
    >
    >#重命名
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-apiserver:v1.23.0 k8s.gcr.io/kube-apiserver:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-controller-manager:v1.23.0 k8s.gcr.io/kube-controller-manager:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-scheduler:v1.23.0 k8s.gcr.io/kube-scheduler:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/kube-proxy:v1.23.0 k8s.gcr.io/kube-proxy:v1.23.0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/pause:3.6 k8s.gcr.io/pause:3.6
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/etcd:3.5.1-0 k8s.gcr.io/etcd:3.5.1-0
    >docker tag registry.cn-hangzhou.aliyuncs.com/google_containers/coredns:v1.8.6 k8s.gcr.io/coredns/coredns:v1.8.6
    >
    >#清理无用镜像
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-apiserver:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-controller-manager:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-scheduler:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/kube-proxy:v1.23.0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/pause:3.6
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/etcd:3.5.1-0
    >docker rmi registry.cn-hangzhou.aliyuncs.com/google_containers/coredns:v1.8.6
    >
    >#方案二：访问镜像同步网站，选择对应版本的K8s组件进行下载
    >https://docker.aityp.com/s/registry.k8s.io
    >```

3. 执行以下命令清空系统网络代理环境变量。Kubernetes核心组件（kubeadm/kubelet）需直接访问API Server等服务，网络代理会拦截或篡改这类请求，可能导致Kubernetes服务不可用（**计算节点将本步骤执行完毕即可！！！后续请跳转至「创建集群」步骤；管理节点继续向下执行**）。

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

    >[!NOTE] 说明
    >计算节点将本步骤执行完毕即可，完成后请跳转至[创建集群](#创建集群)继续操作；管理节点继续执行后续操作步骤。

4. 初始化kubeadm。

    使用以下命令初始化Kubernetes集群，当出现下图所示回显时，表示初始化成功。

    ```bash
    kubeadm init --kubernetes-version={参数1:kubelet_version} --pod-network-cidr=xxx.xxx.0.0/16 --apiserver-advertise-address={参数2:host_ip}
    mkdir -p $HOME/.kube;
    cp -f /etc/kubernetes/admin.conf $HOME/.kube/config;
    chown $(id -u):$(id -g) $HOME/.kube/config
    ```

    以上命令行有两个参数值需要用户自行配置：
    - kubelet_version：kubelet版本号，可使用`kubelet --version`命令查询。
    - host_ip：宿主机IP。

    **图 3** Kubernetes集群初始化成功

    ![Kubernetes集群初始化成功](../imgs/k8sinitialized_successfully_.png)

5. <a id="step0001"></a>执行以下命令查看当前默认启动项状态是否正常，如下图所示，coredns开头的Pod应为pending状态，其余Pod应为running状态。

    ```bash
    kubectl get pods -A
    ```

    **图 4** 查看状态

    ![查看状态](../imgs/k8s_deploy_coredns_pending.png)

6. 需要在k8s集群中加入网络协议框架服务，解除以coredns开头Pod的pending状态，推荐使用Calico组件。
    - 执行以下命令获取Calico相关镜像。

        ```bash
        # 先确认架构，再执行对应分支（aarch64=ARM，x86_64=x86）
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

        >[!NOTE] 说明
        >Kubernetes与Calico的版本存在配套关系，上述操作以3.24.5版本为例，如需更换请自行查询配套版本并下载使用。

    - 执行以下命令下载Calico的yaml文件（此步骤执行前必须配置网络代理）。

        ```bash
       curl -L -k -O https://docs.projectcalico.org/v3.24/manifests/calico.yaml
        ```

    - 执行vim calico.yaml命令修改文件，找到"CALICO_IPV4POOL_IPIP"字段，在上方（在4522行左右）添加以下内容：

        ```yaml
        - name: IP_AUTODETECTION_METHOD
          value: "interface={网卡匹配表达式}"
        ```

        **图 5** 修改内容展示<a name="fig177641450152400"></a>

        ![修改内容展示](../imgs/edit_calico_yaml.png)

        >[!NOTE] 说明
        >Calico会运行在集群中的每一个服务器上（只在管理节点配置Calico，该配置会应用于集群中的所有节点），因此，上述表达式要保证Calico能够在集群中的每台服务器找到网卡：
        >
        >- 如果整个集群所有节点的主网卡名称（通过ip route | grep default查找）前缀相同，例如：集群各节点主网卡名称分别为enp1（master）、enp2（worker1节点）、enp115235（worker节点2），可以填写为enp.*。
        >
        >- 如果各节点主网卡名称不一致，需用"|"把各节点的命名规则都写进表达式。例如：多数节点主网卡为"enp"开头，个别节点主网卡为"virbr0"开头，可填写为"enp.*|virbr0"。

    - 启动Calico。

        ```bash
        unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
        kubectl apply -f calico.yaml
        kubectl taint nodes --all node-role.kubernetes.io/master-
        ```

    - 等待一小段时间（大概20秒），执行以下命令，可以观察到Pod状态恢复正常，如下图所示。

        ```bash
        kubectl get pods -A
        ```

        **图 6** 管理节点正常状态<a name="fig177641450152500"></a>

        ![管理节点正常状态](../imgs/k8s_deploy_done.png)

### 创建集群

通过以下步骤将计算节点接入管理节点，从而形成集群。

1. 在管理节点上创建一个新增节点加入集群所需的token和ca-cert码。

    token和ca-cert码的有效期为24小时，如果已过期，请使用以下命令创建。

    - 创建token

        ```bash
        kubeadm token create --print-join-command
        ```

    - 出现如下回显

        ```output
        kubeadm join <master_ip>:6443 --token <token>     --discovery-token-ca-cert-hash sha256:<hash>
        ```

    - 查询主机名

        ```bash
        hostname
        ```

    >[!NOTE] 说明
    >token和ca-cert码的有效期为24小时，如果已过期，请使用以上命令重新创建。

2. 在计算节点上执行以下命令加入集群。

    ```bash
    # 复制上述回显，加上--node-name字段，字段内容代表当前节点的名称，可自行指定，但是不能与主机名相同
    kubeadm join <master_ip>:6443 --token <token>     --discovery-token-ca-cert-hash sha256:xxx --node-name=node-112
    ```

3. 在管理节点上执行以下命令查看节点信息，如下图所示，运行于新增节点node-112的Pod均处于running状态即可。

    ```bash
    kubectl get pod -A -owide
    ```

    **图 7** 新增节点<a name="fig1471911375514"></a>

    ![新增节点](../imgs/add_new_node.png)

    >[!NOTE] 说明
    >重复执行步骤2、3，直到所有计算节点加入管理节点。

## MindCluster组件安装

集群管理组件依赖MindCluster中的Ascend Docker Runtime、Ascend Device Plugin、ClusterD、Volcano和Infer Operator组件。在管理节点（k8s集群的master节点）安装下列 MindCluster 的全部组件；在计算节点（k8s集群的slave节点）只需安装 Ascend Docker Runtime组件，并在docker中加载 Ascend Device Plugin 镜像。

1. 请参考《MindCluster 集群调度用户指南》的[安装前准备](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/01_preparing_for_installation.md)章节完成创建用户、创建日志目录、构建镜像和创建命名空间。
2. 请参考《MindCluster 集群调度用户指南》的[Ascend Docker Runtime](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/02_ascend_docker_runtime.md)章节安装Ascend Docker Runtime。
3. 请参考《MindCluster 集群调度用户指南》的[Ascend Device Plugin](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/04_ascend_device_plugin.md)章节安装Ascend Device Plugin，使用device-plugin-_xxx_-v\{version\}.yaml文件进行安装。
    >[!NOTE] 说明
    >当Ascend Device Plugin启动时，_xxx_.yaml配置文件中"useAscendDocker"参数配置为"true"且用户已安装Ascend Docker Runtime并生效，会自动挂载在“/usr/local/Ascend”下的驱动相关目录。
4. 请参考《MindCluster 集群调度用户指南》的[Volcano](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/05_volcano.md)章节安装Volcano。

    >[!NOTE] 说明
    >在单机场景下，参考《MindCluster 集群调度用户指南》的[Volcano](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/05_volcano.md)章节安装Volcano时，在执行“Volcano”章节中的步骤9前，需要修改Volcano解压后生成的v{version}目录下的volcano-v{version}.yaml文件，搜索"useClusterInfoManager"字段并将该值改为"false"，如下图所示，修改完成后，再执行“Volcano”章节中的步骤9。
    >!["useClusterInfoManager"字段并将该值改为"false"](../imgs/volcano.png)
5. 请参考《MindCluster 集群调度用户指南》的[Infer Operator](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/07_infer_operator.md)章节安装Infer Operator。
6. 请参考《MindCluster 集群调度用户指南》的[ClusterD](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/06_clusterd.md)章节安装ClusterD。

## 设置节点标签

根据服务器类型，在管理节点执行以下操作，为集群统一设置标签。

   >[!NOTE] 说明
   >当前脚本会将K8s集群的master节点也打上worker节点的标签，即默认master节点也可以用于部署推理服务，如需调整，用户可自行修改打标签脚本。

<!-- npu="910b" id1 -->
1. Atlas 800I A2推理服务器。

   ```bash
    master=$(kubectl get nodes  | grep  master| grep -v NAME| awk '{print $1}')
    workers=$(kubectl get nodes  | grep -v NAME| awk '{print $1}')

    echo "master 节点为 $master"
    echo "worker 节点为 $workers"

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
2. Atlas 800I A3超节点服务器。

   ```bash
    master=$(kubectl get nodes  | grep  master| grep -v NAME| awk '{print $1}')
    workers=$(kubectl get nodes  | grep -v NAME| awk '{print $1}')

    echo "master 节点为 $master"
    echo "worker 节点为 $workers"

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
3. Ascend 950PR&950DT系列产品（普通集群）。

   >[!NOTE] 说明
   >`accelerator-type` 需按实际形态填写。普通集群使用 `850-Atlas-8p-8`；若为Atlas 850风冷超节点请改为 `850-SuperPod-Atlas-8`；Atlas 950 SuperPoD液冷超节点请改为 `950-SuperPod-Atlas-8`。详细请参考[创建节点标签](https://gitcode.com/Ascend/mind-cluster/blob/branch_v26.0.0/docs/zh/scheduling/installation_guide/03_installation/manual_installation/01_preparing_for_installation.md#%E5%88%9B%E5%BB%BA%E8%8A%82%E7%82%B9%E6%A0%87%E7%AD%BE)。

   ```bash
    master=$(kubectl get nodes  | grep  master| grep -v NAME| awk '{print $1}')
    workers=$(kubectl get nodes  | grep -v NAME| grep -v master| awk '{print $1}')

    echo "master 节点为 $master"
    echo "worker 节点为 $workers"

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

## 部署脚本 Python 依赖检测和安装

以下 Python 依赖仅需在 Kubernetes 集群的 Master 节点安装，Worker 节点无需执行本章节操作。

1. 检查 Python 和 pip。

    检测依赖、安装依赖和执行部署命令必须在同一个 Python 环境中进行。请执行以下命令：

    ```bash
    PYTHON_BIN=$(command -v python3)
    echo "$PYTHON_BIN"
    "$PYTHON_BIN" --version
    "$PYTHON_BIN" -m pip --version
    ```

    如果在 venv 中执行部署命令，请先进入对应 venv 再执行上述命令，或显式设置 `PYTHON_BIN` 为该 venv 的 Python 路径。

2. 准备依赖清单。

    请打开 [requirements.txt](https://gitcode.com/Ascend/MindIE-Motor/blob/v3.3.0/examples/deployer/requirements.txt)，下载原始文件，或将原始内容复制到 `requirements.txt` 文件中。

3. 检测依赖。

    请在 `requirements.txt` 所在目录执行以下检测和安装命令。

    ```bash
    "$PYTHON_BIN" -m pip install \
      --dry-run \
      --no-index \
      -r requirements.txt
    ```

    该命令不会安装或修改任何依赖。`requirements.txt` 中的依赖均已安装且满足版本约束时，命令执行成功；存在缺失或不满足约束的依赖时，命令失败，执行下一步安装。

4. 通过 pip 源安装依赖。

    配置可用的 Python 包源。以下以 Huawei Cloud PyPI 镜像为例：

    ```bash
    PIP_INDEX_URL=${PIP_INDEX_URL:-https://repo.huaweicloud.com/repository/pypi/simple}

    "$PYTHON_BIN" -m pip install \
      --disable-pip-version-check \
      --index-url "$PIP_INDEX_URL" \
      -r requirements.txt
    ```

    该命令仅补齐缺失或不满足约束的依赖，已满足约束的依赖保持不变。执行安装前，应确保上述包源可访问；如果部署环境无法直接访问公网，请使用可访问的内部 Python 包源。

5. 验证依赖。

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

    如果系统 Python 不允许直接安装软件包，请使用 venv，并确保后续的部署命令也使用该 venv 的 Python。
