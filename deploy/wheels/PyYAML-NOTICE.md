# PyYAML 6.0.4

MindIE Motor 的 Deployer 在生成 Kubernetes YAML 时需要 PyYAML。为支持离线部署，
本目录提供纯 Python wheel：

```text
deploy/wheels/pyyaml-6.0.4-py3-none-any.whl
```

## 来源

- 项目主页：https://pyyaml.org/
- 源码仓库：https://github.com/yaml/pyyaml
- 源码包：`pyyaml-6.0.4.tar.gz`
- 源码包 SHA-256：`e24bf71af8a432d7808fabff134d38dfe16d3cbb41f2873bb4b1e42422de0a1a`
- 许可证：MIT，全文见 [PyYAML-LICENSE](PyYAML-LICENSE)

## 构建方式

wheel 从 PyPI 官方源码包构建，并强制关闭 libyaml 扩展编译，因此产物标签为
`py3-none-any`，可在 Python 3.11 及以上版本、x86_64 和 aarch64 环境安装：

```bash
PYYAML_FORCE_LIBYAML=0 python3 -m pip wheel pyyaml-6.0.4.tar.gz \
  --no-deps --no-build-isolation -w deploy/wheels
```

wheel SHA-256 记录在 [SHA256SUMS](SHA256SUMS)。
