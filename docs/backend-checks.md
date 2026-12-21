# 后端分级检查

在后端仓库根目录用 Web 环境的 Python 运行。新环境先安装 `requirements-dev.txt`。日常、HTTP 和 PostgreSQL 检查默认无需 GPU。

| 检查 | 命令 | 运行范围 |
| --- | --- | --- |
| 日常 | `python scripts/verify_torch_free_backend.py --level daily` | 递归发现 `tests/`，运行无库可执行的测试。需要隔离库的用例会显示跳过原因。 |
| HTTP | `python scripts/verify_torch_free_backend.py --level http` | 仅运行带 `http` 标签的接口测试，通过测试依赖替身覆盖 HTTP 请求与响应。 |
| PostgreSQL | `python scripts/verify_torch_free_backend.py --level postgres` | 创建临时数据库、安装 PostGIS，并通过启动和迁移准备数据库。仅执行带 `postgres` 标签的用例。 |
| 无 Torch Web 启停 | `python scripts/verify_torch_free_backend.py --level startup` | 确认解释器中没有 Torch 和 torchvision，在隔离库上进入真实应用 lifespan，访问 `/openapi.json` 并关闭应用。 |
| 全量 | `python scripts/verify_torch_free_backend.py` | 实际 Web 启停、迁移和 `tests/` 递归回归。只有显式设置 `RUN_CONTAINER_INTEGRATION=1` 且满足专用用例的其他条件时，才执行真实 GPU 容器用例。 |

可以在命令后传入 pytest 参数。定点运行 PostgreSQL 迁移测试的命令是 `python scripts/verify_torch_free_backend.py --level postgres tests/history/test_history_migration.py -q`。脚本将 pytest 临时目录固定在本轮独立的 `.tmp/check-*` 下，覆盖外部传入的 `--basetemp`，以免 pytest 清空已有目录。pytest 摘要记录通过、失败、跳过及原因，并报告按标签筛除的用例数。脚本另打印每个步骤的状态和未执行原因，失败时返回非零退出码。

## 测试目录

- 业务测试随对应源码批次归到 `tests/` 的业务子目录。跨业务的空间计算、栅格和矢量测试按 GIS 职责分组。
- `tests/support/` 保存跨文件使用的夹具、辅助函数和测试替身，`tests/fixtures/` 保存样例数据和生成样例所需的代码。测试从公共模块取用这些内容。
- 在适用范围的 `conftest.py` 注册共享夹具。当前跨业务、同层测试使用的夹具在 `tests/conftest.py` 注册，单文件专用夹具保留在使用处。
- `tests/benchmark/` 保存基准工具及其测试，`tests/acceptance/` 保存验收工具及跨业务的验收测试。验收工具文件使用脚本名称，可自动收集的文件使用 `test_*.py`。

从仓库根目录执行 `python -m pytest --collect-only -q`，pytest 按 `pytest.ini` 递归发现 `tests/` 下的测试。可直接点名文件，例如 `python scripts/verify_torch_free_backend.py --level daily tests/acceptance/test_backend_without_torch.py -q`。

平台测试使用合成模型包、适配器和影像样例。模型源码专项在模型库中独立运行，参见[模型开发和归档指引](agents/model-artifacts.md)。后端可选的正式 ZIP 验证读取测试进程显式传入的 `WORKER_XCEPTION_PACKAGE`、`WORKER_LCD_PACKAGE`、`WORKER_HANET_PACKAGE` 和 `WORKER_CHANGER_PACKAGE`。

- 运行 `python scripts/verify_torch_free_backend.py --level daily tests/model/test_external_model_packages.py`，核对传入 ZIP 的包内资产、权重和依赖。
- 使用已批准的容器环境，设置 `RUN_CONTAINER_INTEGRATION=1`，再运行 `python scripts/verify_torch_free_backend.py --level postgres tests/model/test_external_model_package_containers.py`，核对正式 ZIP 的上传、构建 Worker 和业务目录。
- 指定 Xception 和 LCD-Net 归档包并启用上述容器环境后，运行 `python scripts/verify_torch_free_backend.py --level postgres tests/inference/test_standalone_workers.py -k formal`，在新解释器中分别启动构建与推理 Worker，核对业务结果。参见 [#41 迁移对照与验收](../evidence/spec-17/model-inference/README.md)。
- 在后端根目录运行 `python -X utf8 -m tests.acceptance.make_model_package_examples --tutorial --output .tmp/tutorial-packages`，生成两种教程 ZIP。其他工具入口见[后端脚本去向](script-disposition.md)。

## PostgreSQL 隔离

准备隔离库时，脚本从进程环境或后端 `.env` 读取 `DATABASE_URL`，用于定位 PostgreSQL 实例和建库账号。URL 使用 `postgresql+asyncpg` 并明确给出单一主机、用户名和库名。省略端口时使用 5432。为避免连接目标歧义，验收入口拒绝 URL 查询参数以及非空的 `PGHOSTADDR`、`PGSERVICE`。账号需要能连接维护库 `postgres`、创建和删除数据库，并能在一次性数据库中启用 PostGIS。

脚本只向本轮新建的 `torch_free_check_<随机标识>` 数据库安装扩展、写入业务表和执行迁移。pytest 及测试启动的 Worker 进程继承本轮生成的 `DATABASE_URL`、`POSTGRES_INTEGRATION_DATABASE_URL` 和 `POSTGRES_INTEGRATION_RUN_ID`。打开 `RUN_POSTGRES_INTEGRATION=1` 时，pytest 在导入测试模块前核对两份显式连接配置，并只读核对实际数据库名称和本轮标记。没有显式启用时，测试会设置不可用的数据库地址，避免应用加载 `.env` 时拾取业务连接。

数据库用例应带 `postgres` 标签并使用 `isolated_postgres` 会话夹具。测试启动独立 Python 进程时，应在应用导入或任何写入前，对子进程最终使用的环境调用 `tests.support.postgres.require_isolated_postgres`。缺少配置、配置不一致或无法核实实际库时，先修正隔离建库入口，再运行用例。

## 验收记录

[#54 系统验收](../evidence/spec-17/system-acceptance/README.md)汇总分级检查、浏览器联调、升级回退边界和[条款索引](../evidence/spec-17/system-acceptance/coverage.md)。早期报告中的 `scripts/model_worker_acceptance.py` 已迁移。当前从后端根目录运行 `python -m tests.acceptance.model_worker_acceptance --help` 查看隔离环境的启动、停止和清理核验参数。

查看 [#34 检查结果和测试清单](../evidence/spec-17/checks/README.md)、[#35 无模型源码回归和外部 ZIP 验收](../evidence/spec-17/platform-tests/README.md)、[#38 公共夹具和测试目录核对](../evidence/spec-17/shared-test-fixtures/README.md)及[历史查询与 ZIP 性能基线](../evidence/spec-17/baseline/README.md)。性能采集需要单独指定文件，日常和全量回归只运行采集工具的小样例测试。

[#39 公共工具、账号和短信的迁移记录](../evidence/spec-17/common-account-sms/README.md)列出测试的新路径和专项验证结果。

[#40 识别、对比、二值、历史归位](../evidence/spec-17/detection-modules/README.md)列出源码和测试路径对照、接口兼容性、任务租约与定时恢复的验证结果。

[#42 正式配置与环境清理](../evidence/spec-17/runtime-config/README.md)记录两个 Worker 的实际配置、预检、独立进程验收及本机清理清单。

[#43 影像提交与清理恢复](../evidence/spec-17/image-commit-recovery/README.md)记录提交回执丢失、清理重试和旧记录兼容的验证结果。

[#44 影像与资源清理归位](../evidence/spec-17/image-resource/README.md)列出影像和资源测试的新路径、清单对照与启动恢复验证。

[#46 历史清理与引用保护](../evidence/spec-17/history-cleanup/README.md)记录三类历史删除的并发、提交回执丢失、重启恢复和旧清理记录兼容性验证。

[#47 任务受理与注销并发保护](../evidence/spec-17/task-admission/README.md)记录账号和影像的加锁顺序、模型版本绑定、Worker 副本验证、注销阻塞条件及账号接口样例。

[#49 地物分类对比两期进度](../evidence/spec-17/classification-progress/README.md)记录请求来源、推理阶段、失败重放、迁移回退和前端联调样例。

[#50 地物识别历史查询](../evidence/spec-17/identification-history/README.md)记录按页读取模型和版本前后的 SQL 数量、响应耗时，以及分页、历史版本和权限回归结果。
