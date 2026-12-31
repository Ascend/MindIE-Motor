# Security Statement

## Security Notice

When using MindIE Motor, to ensure security, users must review the network security hardening measures of the entire system according to their business, and configure the system in accordance with their organization's security policies, including but not limited to software versions, password complexity requirements, security settings (protocols, cipher suites, key lengths, and so on), permission settings, and firewall rules. For more security statements and recommendations, refer to [MindIE Security Management and Hardening](https://www.hiascend.com/document/detail/zh/mindie/22RC1/envdeployment/instg/mindie_instg_0041.html) on the Ascend community site. The latest community documentation prevails.

## Runtime Environment Recommendations

- To reduce potential security risks, use a non-root, non-administrator account for system operations. Ensure that only root has the highest system privileges, that system accounts have distinct UIDs, and that the principle of least privilege is followed.
- Scan the cluster for viruses regularly. Routine antivirus checks help protect the cluster from viruses, malicious code, spyware, and program damage, reducing the risk of system failure and information leakage. Use mainstream antivirus software for antivirus checks.
- To protect the production environment and reduce the risk of being attacked, regularly consult [MindIE Security Management and Hardening](https://www.hiascend.com/document/detail/zh/mindie/22RC1/envdeployment/instg/mindie_instg_0041.html) on the Ascend community site for vulnerability and functional-issue fixes.

## File Permission Control

- Set `umask` to 0027 or a more restrictive value on hosts, including host machines, and in containers to improve security.
- Apply access controls to files containing personal data, commercial assets, development materials, or other sensitive content. For this project, this includes installation directories and data files. For recommended maximum permissions, see [Appendix A: Recommended maximum file and directory permissions](#appendix-a-recommended-maximum-file-and-directory-permissions).
- Do not use shell scripts with special permissions such as SetUID or SetGID.
- Do not use executable files with high-risk capabilities.
- Do not allow ownerless files to remain in the system.

## Build Security Statement

- This project is built from source. The build process creates intermediate files and build directories. Apply appropriate permissions to those files, adjust build scripts where necessary to avoid security risks, and protect the resulting artifacts.
- This project installs Python wheel packages. To reduce the risk of code tampering or forgery by other users, configure Python so that only the installing user can modify and use the installation.
- Build with the Linux-native ASLR (Address Space Layout Randomization) and KASLR (Kernel Address Space Layout Randomization) mechanisms.
    - ASLR, when enabled, strengthens protection against exploit attacks. To enable it:

        ```shell
        echo 2 > /proc/sys/kernel/randomize_va_space
        ```

    - KASLR, when enabled, increases the difficulty of exploiting kernel vulnerabilities. To enable it:
    1. Inspect the kernel configuration file with the following example command.

        ```shell
        vi /boot/config-$(uname -r)
        ```

        The following line indicates KASLR support:

        ```shell
        CONFIG_RANDOMIZE_BASE=y
        ```

    2. Open /etc/default/grub and add the kaslr parameter to the GRUB_CMDLINE_LINUX_DEFAULT line. For example:

        ```shell
        GRUB_CMDLINE_LINUX_DEFAULT="kaslr"
        ```

    3. Update the grub configuration with the following command.

        ```shell
        sudo update-grub
        ```

    4. Restart the system with the following command to enable KASLR.

        ```shell
        sudo reboot
        ```

- To mitigate buffer overflow attacks, use ASLR to randomize the layout of the heap, stack, and shared-library mappings, making it harder for attackers to predict target addresses and preventing them from directly locating attack code. The technique applies to the heap, stack, and memory-mapped areas (mmap base address, shared libraries, vdso pages).
    1. Ensure the current user has write permission on "/proc/sys/kernel/randomize_va_space".
    2. Enable buffer overflow protection.

        ```shell
        echo 2 >/proc/sys/kernel/randomize_va_space
        ```

## Data Security Statement

- This project accepts input, loads model weights, and saves result data. Some interfaces directly or indirectly use the risky pickle module, which may pose data risks. Ensure that input sources and save paths are trusted, and prefer local weights when loading model weights.

## Runtime Security Statement

- To prevent information leakage during communication between the service and clients, enable HTTPS communication with mutual authentication. If enabled, apply strict access controls to the certificates, private keys, and passwords involved in communication authentication.
- MindIE Motor provides only partial traffic-control capabilities and is not directly exposed to the public network. Control MindIE Motor traffic and isolate the public network and LAN. For example, you can use the open-source software Nginx; deploy Nginx following the [official Nginx documentation](https://nginx.org/en/docs/) and [Ascend community server security hardening](https://www.hiascend.com/document/detail/zh/mindie/22RC1/envdeployment/instg/mindie_instg_0068.html).
- Close ports listening on all network interfaces, and close other ports that are not required.
- Disable insecure services such as Telnet and FTP.
- To protect the system against DoS attacks, restrict connection rates to the server by IP address based on your business. Methods include, but are not limited to, prevention with the Linux-native iptables firewall and tuned sysctl parameters.
- The default Gloo, DataDist, and HCCL communication of this project does not support TLS authentication for now. If required, see [Appendix B: Collective communication hardening](#appendix-b-collective-communication-hardening).

## Public Interface Statement

All external interfaces provided by this project are documented. Use the documented public interfaces directly, and do not call source interfaces that are not explicitly public.

## Communication Matrix

The communication matrix of this project, including the ports opened by the product, the transport-layer protocol used by each port, the names of the communication elements communicating with peers through each port, authentication methods, and purposes, is documented. See the [MindIE communication matrix](https://www.hiascend.com/document/detail/zh/mindie/22RC1/ref/commumatrix/Communication0000.html) on the Ascend community site. The latest community documentation prevails.

## Public Network Address Statement

Public network addresses contained in the source code of this project are documented. See [MindIE public URLs](https://www.hiascend.com/document/detail/zh/mindie/22RC1/envdeployment/instg/mindie_instg_0089.html) on the Ascend community site. The latest community documentation prevails.

## Vulnerability Management

[Vulnerability management](https://gitcode.com/Ascend/community/blob/master/docs/security.md)

## Disclaimer

- This project is for debugging and development purposes only. Users assume the risks of use and understand the following:

  - [X] Data processing and deletion: data generated during use of this project (including but not limited to inference results and logs) is the user's responsibility. Delete the data promptly after use to prevent leaks or unnecessary information disclosure.
  - [X] Data confidentiality and distribution: users understand and agree not to distribute or spread data generated by this project arbitrarily. The project and its developers are not responsible for information leaks, data leaks, or other adverse consequences arising therefrom.
  - [X] User input security: users are responsible for the safety of the command lines, parameters, and configuration files they input, and bear any security risks or losses caused by improper input. The project and its developers are not responsible for problems caused by improper input.

- Disclaimer scope: this disclaimer applies to every person or entity using this project. Using this project means you agree to and accept the content of this statement and are willing to bear the risks and responsibilities arising from using the feature. Stop using this project if you disagree.
- Before using this project, please **read and understand the disclaimer above carefully**. Contact the developers promptly for any problems or questions arising from the use of this project.

## Appendix

### Appendix A: Recommended maximum file and directory permissions

| Type | Recommended maximum Linux permission |
| -------------- | ---------------  |
| User home directory                        |  750 (rwxr-x---)            |
| Program file (including scripts and libraries)       |  550 (r-xr-x---)             |
| Program file directory                      |  550 (r-xr-x---)            |
| Configuration file                          | 640 (rw-r-----)             |
| Configuration file directory                      |  750 (rwxr-x---)            |
| Log file (completed or archived)        |  440 (r--r-----)             |
| Log file (being written)                |    640 (rw-r-----)           |
| Log file directory                      |   750 (rwxr-x---)            |
| Debug file                         |  640 (rw-r-----)         |
| Debug file directory                     |   750 (rwxr-x---)  |
| Temporary file directory                      |   750 (rwxr-x---)   |
| Maintenance and upgrade file directory                  |   770 (rwxrwx---)    |
| Business data file                      |   640 (rw-r-----)    |
| Business data file directory                  |   750 (rwxr-x---)      |
| Directory containing key components, private keys, certificates, or ciphertext    |  700 (rwx-----)      |
| Key component, private key, certificate, or encrypted ciphertext        | 600 (rw-------)      |
| Encryption/decryption interface or script            |   500 (r-x------)        |

### Appendix B: Collective communication hardening

The steps to build PyTorch with TLS support are as follows:

- Step 1 Build PyTorch
    1. Build the PyTorch source code.

        ```shell
        git clone https://github.com/pytorch/pytorch.git --depth=1 -b v2.1.0
        git submodule sync && git submodule update --init --depth=1 --recursive
        ```

    2. Install openssl-1.1

        ```shell
        wget https://www.openssl.org/source/openssl-1.1.1w.tar.gz
        tar -xzf openssl-1.1.1w.tar.gz
        cd openssl-1.1.1w
        ./config --prefix=/usr/local/openssl-1.1
        make -j$(nproc)
        sudo make install
        ```

    3. Export environment variables

        ```shell
        export OPENSSL_ROOT_DIR=/usr/local/openssl-1.1
        export LD_LIBRARY_PATH=$OPENSSL_ROOT_DIR/lib:$LD_LIBRARY_PATH
        export USE_GLOO=1
        export USE_GLOO_WITH_OPENSSL=1
        ```

    4. Build the Python package

        ```shell
        python3 setup.py bdist_wheel
        ```

- Step 2 Install PyTorch. TLS support requires torch 2.1.0a0+git7bcf7da.

    ```shell
    cd dist
    pip install --ignore-installed torch-2.1.0a0+git7bcf7da-cp311-cp311-linux_aarch.whl
    ```

- Step 3 Build and install Gloo

    ```shell
    git clone https://github.com/pytorch/gloo.git
    mkdir build && cd build
    cmake .. -DUSE_TCP_OPENSSL_LOAD=ON
    make -j$(nproc)
    sudo make install
    export LD_LIBRARY_PATH=/usr/local/lib:$LD_LIBRARY_PATH
    ```

- Step 4 Enable GLOO TLS

    ```shell
    export GLOO_DEVICE_TRANSPORT=TCP_TLS
    export GLOO_DEVICE_TRANSPORT_TCP_TLS_PKEY=/path/to/tls_ca/server.key.pem
    export GLOO_DEVICE_TRANSPORT_TCP_TLS_CERT=/path/to/tls_ca/server.pem
    export GLOO_DEVICE_TRANSPORT_TCP_TLS_CA_FILE=/path/to/tls_ca/ca.pem
    ```
