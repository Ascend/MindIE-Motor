# PR2 自验证报告：Reporter 独立部署器

## 范围

本 PR 只包含需求一的 Deployer/Docker/K8s 接入。运行时和启动脚本在 PR1；测试文件本身在 PR3。

因此本报告只运行不依赖 PR1 启动脚本的部署器用例；其余 9 项在 PR1 合入后由 PR3 执行。

## Case 1：条件部署与生成逻辑

命令：

```bash
pytest -q tests/examples/deployer/test_ccae_reporter_decouple.py \
  -k 'not control_role_scripts and not boot_dispatches and not ccae_reporter_role_script and not configmap_assets'
```

结果：`13 passed, 9 deselected`。

覆盖：

- 仅 north_config.name == ccae_reporter 时生成 Reporter
- 多 Deployment / 单容器路径一致
- 未启用时不生成 Reporter 工作负载
- Docker 命令生成条件正确

![PR2 deployer tests](ccae_reporter_self_validation_pr2/pr2-deployer-tests.png)

## Case 2：K8s 资源结构

本 PR 生成：

- `mindie-motor-ccae-reporter` Deployment（单副本）
- `mindie-motor-ccae-reporter-controller` ClusterIP Service
- `mindie-motor-ccae-reporter-coordinator` ClusterIP Service

Reporter 运行在自己的 Pod 中；Controller/Coordinator 原模板不合并 Reporter。

## Case 3：Docker 入口

启用时生成独立 `motor-ccae-reporter` 容器命令；未启用时不生成，直接指定 `--role ccae_reporter` 会被拒绝。

## 未覆盖

- 依赖 PR1 的 9 项用例：PR1 合入后由 PR3 执行
- 真实 CCAE/Controller/Coordinator 真机
- 生产 K8s 集群
- HA 主备
- 跨机 Docker IP：仍需替换 `--controller-ip` / `--coordinator-ip`
