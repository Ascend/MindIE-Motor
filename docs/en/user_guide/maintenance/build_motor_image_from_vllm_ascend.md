# Using the MindIE Motor Image

This document describes how to obtain, create, upgrade, and uninstall the MindIE Motor image. You can select the content to read based on the section title.

1. Use an official image — if you can access the Ascend image repository, directly download the official complete image.

    [Using the MindIE Motor Official Full Image](#using-the-mindie-motor-official-full-image)

2. Create an image yourself — you need to create it based on the vllm-ascend / SGLang base image.

    [Building a MindIE Motor Image Yourself](#building-a-mindie-motor-image-yourself)

To **upgrade or uninstall** MindIE Motor, refer to [MindIE Motor Upgrade](#mindie-motor-upgrade) or [MindIE Motor Uninstallation](#mindie-motor-uninstallation).

<a id="using-the-mindie-motor-official-full-image"></a>

## Using the MindIE Motor Official Full Image

MindIE Motor is officially integrated. You can directly download and use the image without creating it yourself.

1. Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), search for `motor`, and select the corresponding MindIE Motor image based on the device model.

2. After obtaining the image, use the following command to **load the image to all servers in the K8s cluster**.

    ```bash
    docker load -i xxxx.tar
    ```

3. After the image is imported, use the following command to check whether the Docker image exists.

    ```bash
    docker images
    ```

4. After the image is prepared, refer to the [PD Disaggregation Deployment Guide](../deployment/README.md#k8s-pd-disaggregation) or [PD Aggregation Deployment Guide](../deployment/k8s/pd_aggregation_deployment.md) to deploy the service.

<a id="building-a-mindie-motor-image-yourself"></a>

## Building a MindIE Motor Image Yourself

To create a MindIE Motor image based on a vllm-ascend or SGLang base image, two creation methods are provided:

- Method 1: Use the **Dockerfile provided by the project to build**, suitable for daily development and testing in an environment with network access.

- Method 2: **Install manually inside a container** and save with `docker commit`. **Depending on whether the machine used to create the image can access the network**, there are two routes: [Networked Environment (Online Installation)](#networked-environment-online-installation) and [Offline Environment (Offline Installation)](#offline-environment-offline-installation).

### Method 1: Building with a Dockerfile (Recommended)

1. Confirm the Dockerfile classification.

    The Dockerfiles in the project are classified into two types:

    - `docker/mindie-motor-vllm/<tag>/Dockerfile`: bound to a release version, hardware, and operating system, suitable for building reproducible release images.

    - `docker/mindie-motor-vllm/master/Dockerfile`: uses the source code in the current workspace, suitable for verifying the master branch or local changes that have not been committed.

2. Build the image for the current platform.

    Run the following command in the project root directory to build a development and testing image for the current platform and load it to the local Docker:

    ```bash
    make build-pymotor-image
    ```

    By default, `mindie-motor-vllm:master` is generated, and the base image is the Ubuntu version for the Atlas 800I A2. To build for other hardware or operating systems, specify the base image through `BASE_IMAGE`; you do not need to modify the Dockerfile:

    ```bash
    # Atlas 800I A3 Ubuntu
    make build-pymotor-image \
      BASE_IMAGE=quay.nju.edu.cn/ascend/vllm-ascend:v0.18.0-a3 \
      PLATFORMS=linux/arm64 \
      TAG=master-a3

    # Atlas 800I A3 openEuler
    make build-pymotor-image \
      BASE_IMAGE=quay.nju.edu.cn/ascend/vllm-ascend:v0.18.0-a3-openeuler \
      PLATFORMS=linux/arm64 \
      TAG=master-a3-openeuler
    ```

    Common choices for the base image are as follows:

    | Hardware | Operating System | `BASE_IMAGE` |
    | --- | --- | --- |
    | Atlas 800I A2 | Ubuntu | `quay.nju.edu.cn/ascend/vllm-ascend:v0.18.0` |
    | Atlas 800I A3 | Ubuntu | `quay.nju.edu.cn/ascend/vllm-ascend:v0.18.0-a3` |
    | Atlas 800I A2 | openEuler | `quay.nju.edu.cn/ascend/vllm-ascend:v0.18.0-openeuler` |
    | Atlas 800I A3 | openEuler | `quay.nju.edu.cn/ascend/vllm-ascend:v0.18.0-a3-openeuler` |

3. Build a multi-architecture image and push it.

    To build a multi-architecture image and push it to an image repository, log in to the repository first and then run:

    ```bash
    docker login example.com

    make build-pymotor-image \
      REGISTRY=example.com/team \
      TAG=master \
      PLATFORMS=linux/amd64,linux/arm64 \
      OUTPUT=type=registry
    ```

<a id="method-2-manual-installation"></a>

### Method 2: Installing Manually in a Container

Install MindIE Motor in the container of the base image, and then save it as a new image with `docker commit`.

This method has two independent routes. **Select one based on whether the machine used to create the image can access the network**:

- [Networked Environment (Online Installation)](#networked-environment-online-installation): the container can directly access the Internet and Python software sources.

- [Offline Environment (Offline Installation)](#offline-environment-offline-installation): first prepare the offline packages on a networked machine, and then copy them to the machine used to create the image.

<a id="networked-environment-online-installation"></a>

#### Networked Environment (Online Installation)

1. <a id="obtaining-the-base-image-using-vllm-ascend-as-an-example"></a>Obtain the base image.

    Open [Red Hat](https://quay.io/repository/ascend/vllm-ascend?tab=tags) and click the version you need to download. Using v0.13.0 as an example, the download command is:

    ```bash
    docker pull quay.io/ascend/vllm-ascend:v0.13.0
    ```

    **Note: To improve the download speed, you can replace `quay.io` with `quay.nju.edu.cn`.**

2. Create and enter the container.

    View the image.

    ```bash
    docker images
    ```

    Create the container and mount the mnt directory. `docker-vllm-ascend` is the name of the container you create.

    ```bash
    docker run -d --name docker-vllm-ascend -v /mnt/:/mnt/ <image name>
    ```

    Start the container.

    ```bash
    docker start docker-vllm-ascend
    ```

    Enter the container.

    ```bash
    docker exec -it docker-vllm-ascend bash
    ```

3. Install MindIE Motor and its dependencies.

    - Install pciutils

        ```bash
        apt-get update && apt-get install pciutils -y
        ```

    - Install the whl dependencies

        ```bash
        # Download the motor code and run the following commands. Modify the git command based on the branch or tag to be downloaded
        cd /mnt/
        git clone <motor git link>

        cd /mnt/MindIE-Motor

        # The image already includes transformers. Delete this dependency before installation to avoid version conflicts
        sed -i '/^transformers/d' requirements.txt

        pip install -r requirements.txt

        # When libzmq is available, bash build.sh packs kv-conductor; when zmq is missing, it is automatically skipped. To skip it explicitly:
        SKIP_KV_CONDUCTOR_BUILD=1 bash build.sh
        pip install --force-reinstall ./dist/motor-*.whl

        mkdir -p /tmp/motor/
        cp -r ./examples/ /tmp/motor/

        # Exit the container
        exit
        ```

    After the installation is complete, you can run the following command to confirm that MindIE Motor is installed:

    ```bash
    pip show motor
    ```

4. Save, package, and import the image.

    Save the image.

    ```bash
    docker commit -m "add motor"  docker-vllm-ascend  mindie-motor-vllm:dev-800I-A3-py311-lts-aarch64
    ```

    After saving, the `mindie-motor-vllm:dev-800I-A3-py311-lts-aarch64` image is the created image with MindIE Motor.

    Package the image.

    ```bash
    docker save -o /mnt/motor-vllm-ascend.tar mindie-motor-vllm:dev-800I-A3-py311-lts-aarch64
    ```

    Import the image with MindIE Motor and install this image on all K8s servers.

    ```bash
    docker load -i /mnt/motor-vllm-ascend.tar
    ```

    After the image is prepared, refer to the [PD Disaggregation Deployment Guide](../deployment/README.md#k8s-pd-disaggregation) or [PD Aggregation Deployment Guide](../deployment/k8s/pd_aggregation_deployment.md) to deploy the service.

<a id="offline-environment-offline-installation"></a>

#### Offline Environment (Offline Installation)

The machine used to create the image cannot access the network. You need to first prepare the offline packages on a networked machine, and then copy them to the machine used to create the image.

1. Prepare the offline packages (performed on a networked machine).

    - Download pciutils.

        ```bash
        mkdir -p /mnt/pciutils-offline
        cd /mnt/pciutils-offline

        apt-get install -y apt-rdepends
        apt-get download $(apt-rdepends pciutils | grep -v "^ ")

        cd /mnt/
        tar -czvf pciutils-offline.tar.gz pciutils-offline
        ```

        Copy `/mnt/pciutils-offline.tar.gz` to the `/mnt/` path of the machine used to create the image.

    - Download the whl dependencies.

        Download the MindIE Motor code to the `/mnt/` path.

        ```bash
        cd /mnt/
        git clone <motor git link>

        mkdir -p /mnt/packages-offline

        # The image already includes transformers. Delete this dependency before downloading to avoid version conflicts
        sed -i '/^transformers/d' /mnt/MindIE-Motor/requirements.txt

        pip download -r /mnt/MindIE-Motor/requirements.txt -d /mnt/packages-offline -i https://pypi.tuna.tsinghua.edu.cn/simple

        cd /mnt/
        tar -czvf packages-offline.tar.gz packages-offline
        ```

        Copy `/mnt/packages-offline.tar.gz` to the `/mnt/` path of the machine used to create the image.

    - Build the whl package of MindIE Motor.

        ```bash
        cd /mnt/MindIE-Motor

        # The built whl package is under the /mnt/MindIE-Motor/dist/ path
        # Run the command in an OS container that is the same as the runtime image (gcc/curl are required)
        # When libzmq is missing, build.sh automatically skips kv-conductor; you can also skip it explicitly:
        SKIP_KV_CONDUCTOR_BUILD=1 bash build.sh

        cd /mnt/
        tar -czvf MindIE-Motor.tar.gz MindIE-Motor
        ```

        Copy `/mnt/MindIE-Motor.tar.gz` to the `/mnt/` path of the machine used to create the image.

2. Obtain the base image (export and copy).

    Run the following commands on a networked machine to download the base image and export it as a tar package:

    ```bash
    docker pull quay.io/ascend/vllm-ascend:v0.13.0

    docker save -o /mnt/vllm-ascend-v0.13.0.tar quay.io/ascend/vllm-ascend:v0.13.0
    ```

    Copy `/mnt/vllm-ascend-v0.13.0.tar` to the `/mnt/` path of the machine used to create the image, and import it:

    ```bash
    docker load -i /mnt/vllm-ascend-v0.13.0.tar
    ```

3. Create and enter the container.

    View the image.

    ```bash
    docker images
    ```

    Create the container and mount the mnt directory.

    ```bash
    docker run -d --name docker-vllm-ascend -v /mnt/:/mnt/ <image name>
    ```

    Start the container.

    ```bash
    docker start docker-vllm-ascend
    ```

    Enter the container.

    ```bash
    docker exec -it docker-vllm-ascend bash
    ```

4. Install MindIE Motor and its dependencies.

    - Install pciutils

        ```bash
        cd /mnt/
        tar -xzvf pciutils-offline.tar.gz
        cd pciutils-offline

        dpkg -i *.deb
        ```

    - Install the whl dependencies

        ```bash
        # Install the whl dependencies
        cd /mnt/
        tar -xzvf packages-offline.tar.gz
        pip install /mnt/packages-offline/*.whl --force-reinstall --no-index -v

        # Install motor
        pip install --force-reinstall /mnt/MindIE-Motor/dist/motor-*.whl --no-index -v

        # Copy the examples
        mkdir -p /tmp/motor/
        cp -r /mnt/MindIE-Motor/examples/ /tmp/motor/

        # Exit the container
        exit
        ```

    After the installation is complete, you can run the following command to confirm that MindIE Motor is installed:

    ```bash
    pip show motor
    ```

5. Save, package, and import the image.

    Save the image.

    ```bash
    docker commit -m "add motor"  docker-vllm-ascend  mindie-motor-vllm:dev-800I-A3-py311-lts-aarch64
    ```

    After saving, the `mindie-motor-vllm:dev-800I-A3-py311-lts-aarch64` image is the created image with MindIE Motor.

    Package the image.

    ```bash
    docker save -o /mnt/motor-vllm-ascend.tar mindie-motor-vllm:dev-800I-A3-py311-lts-aarch64
    ```

    Import the image with MindIE Motor and install this image on all K8s servers.

    ```bash
    docker load -i /mnt/motor-vllm-ascend.tar
    ```

    After the image is prepared, refer to the [PD Disaggregation Deployment Guide](../deployment/README.md#k8s-pd-disaggregation) or [PD Aggregation Deployment Guide](../deployment/k8s/pd_aggregation_deployment.md) to deploy the service.

<a id="mindie-motor-upgrade"></a>

## MindIE Motor Upgrade

Refer to all content in the [Method 2: Installing Manually in a Container](#method-2-manual-installation) section and reinstall MindIE Motor. In the step of obtaining the base image, use the MindIE Motor image that you want to upgrade as the base image, and keep the remaining steps unchanged.

<a id="mindie-motor-uninstallation"></a>

## MindIE Motor Uninstallation

1. Create a container based on the image of the MindIE Motor to be uninstalled, and run the following command to enter the container.

    ```bash
    docker exec -it <container name> bash
    ```

2. Confirm that MindIE Motor is installed in the current environment.

    ```bash
    pip show motor
    ```

3. Perform the uninstallation and exit the current container.

    ```bash
    pip uninstall motor -y
    exit
    ```

4. Commit the container as a new image. The MindIE Motor is uninstalled from the new image.

    ```bash
    docker commit <container name>  <new image name>
    ```
