# PR1 自验证报告：Reporter 运行时独立

## 范围

本 PR 只包含需求一的 Reporter 运行时与 Controller/Coordinator 启动解耦。
Reporter Deployment/Service 的生成在 PR2，条件部署测试在 PR3，完整全量回归在后续测试 PR。

## Case 1：运行时条件启动、Both 双身份、进程存活

命令（使用需求一测试集中的 standalone 用例）：

```bash
pytest -q test_ccae_reporter_standalone.py
```

结果：`34 passed`。

覆盖：

- `north_config.name` 条件启动
- `Both` 在同一进程创建 Controller/Coordinator 两个实例
- Runner 在 `BaseReporter.run()` 返回后保持进程存活
- 单身份内联运行

![PR1 runtime tests](ccae_reporter_self_validation_pr1/pr1-runtime-tests.png)

## Case 2：启动脚本解耦

命令：

```bash
grep -n ccae_reporter startup/roles/*.sh startup/boot.sh
```

结果：

- Controller/Coordinator/单容器脚本中不再启动 Reporter 子进程
- `boot.sh` 新增 `ccae_reporter` 分派
- 新角色脚本以 `exec python3 -m ccae_reporter.run` 接管容器主进程

![PR1 startup decouple](ccae_reporter_self_validation_pr1/pr1-startup-decouple.png)

## Case 3：改动文件静态编译

命令：

```bash
python3 -m py_compile \
  examples/features/observability/ccae_reporter/run.py \
  examples/features/observability/ccae_reporter/backends/base_backend.py \
  examples/features/observability/ccae_reporter/backends/motor_backend.py \
  examples/features/observability/ccae_reporter/common/util.py \
  examples/features/observability/ccae_reporter/reporters/base_reporter.py
```

结果：`PY_COMPILE_OK`。

![PR1 compile](ccae_reporter_self_validation_pr1/pr1-compile.png)

## 未覆盖

- Reporter Deployment/Service：PR2
- 真实 CCAE/Controller/Coordinator：无真机
- 真实 Pod：PR2 + kind 实测记录
- 全量回归：后续测试 PR
