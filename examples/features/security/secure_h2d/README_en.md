# Deployment Process Document

## 1. Environment Preparation

### 1.1 Prerequisite Environment Configuration

Prerequisite environment configuration for this feature: Ascend Inference 26.1.0 HDK, vLLM-Ascend 26.1.0

Container startup (example)

```bash
docker_setup.sh [image_id] [docker_name]
```

Note: in the following example, replace the shared directory with the directory where the actual model weights are

Important: the socket path must be mounted, otherwise the secure_h2d feature cannot be enabled properly

```bash
#docker_setup.sh bash
IMAGES_ID=$1
NAME=$2
if [ $# -ne 2 ]; then
    echo "error: need one argument describing your container name."
    exit 1
fi
docker run --name ${NAME} -it -d --net=host --shm-size=500g \
    --privileged=true \
    -w /home \
    --device=/dev/davinci_manager \
    --device=/dev/hisi_hdc \
    --device=/dev/devmm_svm \
    --entrypoint=bash \
    -v /usr/local/Ascend/driver:/usr/local/Ascend/driver \
    -v /usr/local/dcmi:/usr/local/dcmi \
    -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi \
    -v /etc/ascend_install.info:/etc/ascend_install.info \
    -v /usr/local/sbin:/usr/local/sbin \
    -v /home/data/model:/home/data/model \
    -v /data:/data \
    -v /run/kmsagent/socket:/run/kmsagent/socket \
    -v /etc/hccn.conf:/etc/hccn.conf \
    -v /usr/share/zoneinfo/Asia/Shanghai:/etc/localtime \
    -e http_proxy=$http_proxy \
    -e https_proxy=$https_proxy \
    ${IMAGES_ID}
```

### 1.2 Configure the Software Environment

One-click deployment script (note: the container needs network access; otherwise, pass the dependencies built in steps 11 and 12 into the container for installation; see setup.sh for the flow)

```bash
#Run /MindIE-Motor/examples/features/security/secure_h2d/setup.sh
bash ./setup.sh {name of the started container}
```
