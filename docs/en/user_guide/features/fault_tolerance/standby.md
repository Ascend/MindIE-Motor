# Active/Standby Switchover Feature

The following is the active/standby deployment guide for K8s. For Docker-only deployments, see [Docker Active/Standby Deployment Guide](../../deployment/docker/ha.md).

## Feature Introduction

The active/standby switchover feature reduces manual recovery operations and shortens the service interruption time caused by Controller or Coordinator failures by having a standby instance automatically take over the work of a faulty component. When the active and standby Pods are deployed across nodes, a standby instance on another node can also take over after a single node failure. Requests may still fail briefly during the switchover, so the service side must have retry capability.

Controller and Coordinator elect the primary node through the ETCD distributed lock. After active/standby is enabled, the deployment tool creates two Pods for the corresponding component: the primary node provides services and the standby node waits to take over. After the primary node fails, the standby node takes over the work after the lease expires and the lock is acquired.

The two components can share one ETCD deployment, and their elections do not affect each other. Active/standby can be enabled for either component independently or for both at the same time.

### Constraints and Limitations

- Depends on an available ETCD service. It is recommended to deploy three replicas. Deploying ETCD according to the examples in this document requires three schedulable nodes, each with a local data directory, to tolerate a single node failure.
- Motor active/standby itself requires at least two nodes that meet the scheduling conditions. The active and standby Pods of Controller and Coordinator must be deployed across nodes and can share nodes with ETCD. If the cluster has only two nodes, use an existing external ETCD service instead of directly applying the three-replica ETCD deployment example in this document.

## Deployment Guide

### Configuring ETCD Certificates (Optional)

Choose based on the environment in use:

- **Isolated test environment: certificates can be omitted.** Skip this section and deploy ETCD directly.
- **Formal production environment: use certificates.** Complete this section first and then deploy ETCD.

> The certificate-free examples in this document use plaintext transmission and do not verify client identity. Any client that can reach the network can read and write the active/standby locks and persistent state, so these examples are for isolated test environments only. In production, enable the mutual certificate authentication described below and use network policies (such as NetworkPolicy) to restrict port 2379 to Motor and necessary O&M clients, and port 2380 to communication between ETCD members.

#### 1. Generate Certificates

Run the following commands on a machine with OpenSSL installed. The example generates one CA, one ETCD server/member certificate, and one Motor client certificate. The three ETCD members share the server certificate.

```bash
mkdir -p motor-etcd-certs
cd motor-etcd-certs
umask 077

openssl req -x509 -newkey rsa:3072 -nodes \
  -keyout ca.key -out ca.pem -days 3650 -subj '/CN=motor-etcd-ca' \
  -addext 'basicConstraints=critical,CA:TRUE' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign'

cat > server.ext <<'CERT'
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth,clientAuth
subjectAltName=IP:127.0.0.1,DNS:etcd.default.svc.cluster.local,DNS:etcd-0.etcd.default.svc.cluster.local,DNS:etcd-1.etcd.default.svc.cluster.local,DNS:etcd-2.etcd.default.svc.cluster.local
CERT
openssl req -newkey rsa:3072 -nodes -keyout server.key \
  -out server.csr -subj '/CN=motor-etcd-server'
openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
  -out server.pem -days 365 -extfile server.ext

cat > client.ext <<'CERT'
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=clientAuth
CERT
openssl req -newkey rsa:3072 -nodes -keyout client.key \
  -out client.csr -subj '/CN=motor-etcd-client'
openssl x509 -req -in client.csr -CA ca.pem -CAkey ca.key -CAserial ca.srl \
  -out client.pem -days 365 -extfile client.ext

openssl verify -CAfile ca.pem server.pem client.pem
```

At the end, two `OK` messages should be output. The `127.0.0.1` in the certificates is used by the readiness probe inside the ETCD container. If the ETCD Service name, namespace, or cluster domain is changed, update the DNS names in `server.ext` accordingly. Store `ca.key` safely and do not distribute the CA private key to business nodes or containers.

#### 2. Save the ETCD Certificates

Run the following command in the certificate directory to save the files required by ETCD to Kubernetes for mounting during deployment:

```bash
kubectl -n default create secret generic etcd-server-tls \
  --from-file=ca.pem --from-file=server.pem --from-file=server.key
```

### Deploying Three ETCD Replicas

ETCD v3.6 is recommended. The following example deploys three ETCD replicas in the `default` namespace, with each replica storing data in a local directory on its node.

#### 1. Prepare Data Directories on Three Nodes

Run `kubectl get nodes` to view the node names and select three schedulable nodes. Run the following command on each of the three machines:

```bash
sudo mkdir -p /mnt/motor-etcd-data
```

This directory is dedicated to the newly created ETCD cluster and should be empty on first deployment. The configuration below pins each replica to its corresponding node, so the data in the original directory is still used after the Pod is recreated.

On a machine that can run `kubectl`, replace `node-a`, `node-b`, and `node-c` below with the selected node names, and then run the entire command. This command registers the three local directories as data volumes usable by Kubernetes without installing any additional storage components.

```bash
nodes=(node-a node-b node-c) # Must be replaced with the actual names of the three selected nodes
for i in 0 1 2; do
  cat <<YAML
---
apiVersion: v1
kind: PersistentVolume
metadata:
  name: motor-etcd-data-${i}
spec:
  capacity:
    storage: 4Gi
  accessModes: [ReadWriteOnce]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: ""
  claimRef:
    namespace: default
    name: data-etcd-${i}
  local:
    path: /mnt/motor-etcd-data
  nodeAffinity:
    required:
      nodeSelectorTerms:
        - matchExpressions:
            - key: kubernetes.io/hostname
              operator: In
              values: ["${nodes[$i]}"]
YAML
done > etcd-volumes.yaml
kubectl apply -f etcd-volumes.yaml
```

The node names above should match the `kubernetes.io/hostname` label of the nodes (they usually do). You can verify this with `kubectl get nodes -L kubernetes.io/hostname`.

#### 2. Save the Deployment Configuration

Save the following content as `etcd.yaml`:

```yaml
apiVersion: v1
kind: Service
metadata:
  name: etcd
  namespace: default
spec:
  clusterIP: None
  publishNotReadyAddresses: true
  selector:
    app: etcd
  ports:
    - name: client
      port: 2379
    - name: peer
      port: 2380
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: etcd
  namespace: default
spec:
  serviceName: etcd
  replicas: 3
  podManagementPolicy: Parallel
  selector:
    matchLabels:
      app: etcd
  template:
    metadata:
      labels:
        app: etcd
    spec:
      affinity:
        podAntiAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            - labelSelector:
                matchLabels:
                  app: etcd
              topologyKey: kubernetes.io/hostname
      containers:
        - name: etcd
          image: quay.io/coreos/etcd:v3.6.0
          env:
            - name: POD_NAME
              valueFrom:
                fieldRef:
                  fieldPath: metadata.name
            - name: SCHEME
              value: http
          command: [/usr/local/bin/etcd]
          args:
            - --name=$(POD_NAME)
            - --data-dir=/data
            - --listen-client-urls=$(SCHEME)://0.0.0.0:2379
            - --advertise-client-urls=$(SCHEME)://$(POD_NAME).etcd.default.svc.cluster.local:2379
            - --listen-peer-urls=$(SCHEME)://0.0.0.0:2380
            - --initial-advertise-peer-urls=$(SCHEME)://$(POD_NAME).etcd.default.svc.cluster.local:2380
            - --initial-cluster=etcd-0=$(SCHEME)://etcd-0.etcd.default.svc.cluster.local:2380,etcd-1=$(SCHEME)://etcd-1.etcd.default.svc.cluster.local:2380,etcd-2=$(SCHEME)://etcd-2.etcd.default.svc.cluster.local:2380
            - --initial-cluster-state=new
            - --initial-cluster-token=motor-etcd
          ports:
            - name: client
              containerPort: 2379
            - name: peer
              containerPort: 2380
          readinessProbe:
            exec:
              command:
                - /usr/local/bin/etcdctl
                - --endpoints=http://127.0.0.1:2379
                - endpoint
                - health
            initialDelaySeconds: 5
            periodSeconds: 10
            timeoutSeconds: 5
            failureThreshold: 3
          resources:
            requests:
              cpu: "500m"
              memory: "512Mi"
            limits:
              cpu: "2"
              memory: "2Gi"
          volumeMounts:
            - name: data
              mountPath: /data
  volumeClaimTemplates:
    - metadata:
        name: data
      spec:
        accessModes: [ReadWriteOnce]
        storageClassName: ""
        resources:
          requests:
            storage: 4Gi
```

The resource values above are for illustration and can be adjusted according to the actual ETCD load. The readiness probe checks whether the local member can process requests normally.

#### 3. Configure Certificate Mounting (Optional)

If certificates were prepared earlier, make the following four modifications in the `etcd.yaml` file just saved. Skip this step if certificates are not used:

- Change the `value` of `SCHEME` from `http` to `https`.
- Append the following to the end of the existing `args` list of the ETCD container:

  ```yaml
  - --client-cert-auth=true
  - --trusted-ca-file=/etc/etcd/tls/ca.pem
  - --cert-file=/etc/etcd/tls/server.pem
  - --key-file=/etc/etcd/tls/server.key
  - --peer-client-cert-auth=true
  - --peer-trusted-ca-file=/etc/etcd/tls/ca.pem
  - --peer-cert-file=/etc/etcd/tls/server.pem
  - --peer-key-file=/etc/etcd/tls/server.key
  ```

- Append the certificate mount to the existing `volumeMounts` list of the ETCD container, and add `volumes` under `spec.template.spec` (at the same level as `containers`):

  ```yaml
  # Append to the volumeMounts list of the etcd container
  - name: etcd-tls
    mountPath: /etc/etcd/tls
    readOnly: true
  ```

  ```yaml
  # Add to spec.template.spec
  volumes:
    - name: etcd-tls
      secret:
        secretName: etcd-server-tls
  ```

- Replace the `readinessProbe` of the ETCD container with the following configuration to check the local member over HTTPS with certificates:

  ```yaml
  readinessProbe:
    exec:
      command:
        - /usr/local/bin/etcdctl
        - --endpoints=https://127.0.0.1:2379
        - --cacert=/etc/etcd/tls/ca.pem
        - --cert=/etc/etcd/tls/server.pem
        - --key=/etc/etcd/tls/server.key
        - endpoint
        - health
    initialDelaySeconds: 5
    periodSeconds: 10
    timeoutSeconds: 5
    failureThreshold: 3
  ```

#### 4. Deploy and Check Health Status

```bash
kubectl apply -f etcd.yaml
kubectl -n default rollout status statefulset/etcd --timeout=300s
kubectl -n default get pods -l app=etcd -o wide
```

If certificates are not enabled, check with the following command:

```bash
kubectl -n default exec etcd-0 -- etcdctl \
  --endpoints=http://etcd-0.etcd.default.svc.cluster.local:2379,http://etcd-1.etcd.default.svc.cluster.local:2379,http://etcd-2.etcd.default.svc.cluster.local:2379 \
  endpoint health
```

If certificates are enabled, check with the following command:

```bash
kubectl -n default exec etcd-0 -- etcdctl \
  --endpoints=https://etcd-0.etcd.default.svc.cluster.local:2379,https://etcd-1.etcd.default.svc.cluster.local:2379,https://etcd-2.etcd.default.svc.cluster.local:2379 \
  --cacert=/etc/etcd/tls/ca.pem \
  --cert=/etc/etcd/tls/server.pem --key=/etc/etcd/tls/server.key \
  endpoint health
```

Confirm that the three Pods run on different nodes and that all three endpoints return `is healthy`.

## Enabling the Active/Standby Switchover Feature

Merge the following configuration snippet into the existing `user_config.json` and keep other configurations such as the model and engine.

### 1. Enable Controller and Coordinator Active/Standby

```json
{
  "motor_controller_config": {
    "standby_config": {
      "enable_master_standby": true
    }
  },
  "motor_coordinator_config": {
    "standby_config": {
      "enable_master_standby": true
    }
  }
}
```

If active/standby only needs to be enabled for one of the components, set only that component's switch to `true`. After it is enabled, the deployment tool automatically sets the replica count of the corresponding component to 2, and the component automatically enables ETCD state persistence.

**Configure the active and standby Pods to be deployed across nodes.** In `multi_deployment`, the default templates of Controller and Coordinator already have forced anti-affinity configured, so no additional modification is needed. The default template of `infer_service_set` does not, so you need to modify `examples/deployer/yaml_template/infer_service_template.yaml` before starting the deployment:

- Under `spec.template.roles`, find `name: controller` and merge the following configuration under `spec.template.spec` of that role, at the same level as `containers`:

  ```yaml
  affinity:
    podAntiAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - labelSelector:
            matchLabels:
              app: mindie-motor-controller
          topologyKey: kubernetes.io/hostname
  ```

- Find `name: coordinator` and merge the following configuration under `spec.template.spec` of that role:

  ```yaml
  affinity:
    podAntiAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - labelSelector:
            matchLabels:
              app: mindie-motor-coordinator
          topologyKey: kubernetes.io/hostname
  ```

Only the components with active/standby enabled need this configuration. If a custom template is used, keep the existing scheduling constraints and make sure the `matchLabels` above match the Pod labels of the corresponding component. Preparing two nodes does not guarantee that Pods are automatically distributed: both nodes must satisfy the node selector and resource requirements of the component, and the component Pods must tolerate the taints on the nodes that prevent scheduling. Otherwise, the standby Pod stays in the Pending state.

**Only in an isolated test environment where ETCD is deployed as described in this document and certificate authentication is not enabled**, you can simply enable the active/standby switch without adding ETCD connection parameters or certificate configuration. The two components connect to `etcd.default.svc.cluster.local:2379` by default, and ETCD TLS is not enabled by default. This method does not verify client identity. For production, configure certificate access as described in the next section.

If you reuse an existing ETCD or deploy ETCD in another namespace, you need to specify the actual address. For example, if ETCD is deployed in the `other-namespace` namespace, add the following to the configuration of each of the two components. Skip this if ETCD is deployed as described in this document:

```json
{
  "motor_controller_config": {
    "etcd_config": {
      "etcd_host": "etcd.other-namespace.svc.cluster.local",
      "etcd_port": 2379
    }
  },
  "motor_coordinator_config": {
    "etcd_config": {
      "etcd_host": "etcd.other-namespace.svc.cluster.local",
      "etcd_port": 2379
    }
  }
}
```

`etcd_host` only takes a host name or IP address, without `http://` or `https://`. When TLS is enabled, this address must be included in the SAN of the server certificate.

### 2. Connect to an ETCD with Certificates Enabled (Optional)

If the ETCD certificate configuration in the previous section was performed, you also need to let Controller and Coordinator read the client certificate.

**Prepare the certificate files; no need to modify the Motor mount templates again.** By default, both the `infer_service_set` and `multi_deployment` templates mount the host `/mnt` to `/mnt` in the Controller and Coordinator containers. On all nodes where these two components may be scheduled, place the previously generated `ca.pem`, `client.pem`, and `client.key` in `/mnt/motor-etcd-tls/`, ensuring the file contents are consistent, readable by the user running the container, and that the private key is accessible only to the required users.

`/mnt` is a local directory on each node and is not synchronized automatically. If the certificates are placed only on the current node, the connection still fails after switchover to another node. Distribute only the three files above; do not copy the entire certificate generation directory.

**Add the following configuration to `user_config.json`. The two components share one set of ETCD TLS settings:**

```json
{
  "motor_deploy_config": {
    "tls_config": {
      "etcd_tls_config": {
        "enable_tls": true,
        "ca_file": "/mnt/motor-etcd-tls/ca.pem",
        "cert_file": "/mnt/motor-etcd-tls/client.pem",
        "key_file": "/mnt/motor-etcd-tls/client.key"
      }
    }
  }
}
```

Note that `tls_config` is under `motor_deploy_config`, not at the JSON top level. The ETCD client reads the four fields above. The client private key uses the unencrypted PEM file generated earlier, so there is no need to configure `passwd_file` or `crl_file`.

If a custom template is used without a `/mnt` mount, you need to add certificate mounts for Controller and Coordinator separately, or use a Secret volume, and change the paths above to the actual paths inside the container.

### 3. Start and Verify

Complete the pre-deployment preparation for Motor according to [the deployer documentation](../../../../../examples/deployer/README.md), and then start with the modified configuration directory. For example, run the following at the repository root:

```bash
cd examples/deployer
python deploy.py --config_dir ../../model_configs/vllm
```

ETCD TLS protects the communication between Motor and ETCD. Configure inference TLS and management API key authentication according to [Deployment Security Precheck](../../deployment/k8s/README.md#deployment-security-precheck). Only when you need to keep the existing configuration in an isolated test environment can you append `--skip-check` to the end of the original command.

View the Pods in the namespace where Motor is located (consistent with `motor_deploy_config.job_id`):

```bash
kubectl -n {Motor namespace} get pods -o wide
kubectl -n {Motor namespace} logs {Pod name} | grep 'Role changed'
```

Each component with active/standby enabled should have two Pods distributed across different nodes. Normally, one is the primary node with a READY of `1/1`, and the other is the standby node with a READY of `0/1`. The promotion log contains `Role changed from standby to master`.

You can delete a primary Pod in a test environment that allows interruption to verify the switchover:

```bash
kubectl -n {Motor namespace} delete pod {primary Pod name}
```

Observe that the original standby Pod is promoted to the primary Pod and its READY changes to `1/1`, and confirm through the original inference entry that requests recover. The switchover needs to wait for the lease to expire and the service to become ready. Requests may fail briefly during this period, so the service side must have retry capability.

## FAQ

| Symptom | Resolution |
|------|----------|
| A standby Pod stays at `0/1` for a long time | This is normal: the standby node does not carry business traffic. There should be a normally ready primary Pod at this time. |
| Both Pods stay at `0/1` for a long time | Check the health status of the three ETCD endpoints, the connection address, the network, and the component logs. If TLS is enabled, also check the certificate path, validity period, CA, and server SAN. Do not conclude that the election has failed based on READY alone. |
| Connection fails after TLS is enabled | Confirm that TLS is enabled on both the server and the client. The configuration is in `motor_deploy_config.tls_config.etcd_tls_config`; make sure the client certificate is placed on every candidate node and is readable by the container user. |
| ETCD Pods stay in the Pending state | Confirm that three schedulable nodes and their data directories are prepared, and check the node binding of the local volumes and the Pod scheduling events. |
| The Motor standby Pod stays in the Pending state | Check the number of schedulable nodes, resources, and taints, and confirm that the cross-node anti-affinity constraint of the active/standby deployment is satisfied. |
| Modifying the active/standby switch does not take effect | Regenerate the deployment resources and recreate the corresponding Pods. Only modifying the configuration file does not change the active/standby mode of the running processes or the Pod replica count. |
