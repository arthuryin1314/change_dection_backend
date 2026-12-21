# S01 后端检查记录

本次核对 [#34](https://github.com/arthuryin1314/change_detection/issues/34) 的 T02-06、T02-07、T02-08 和 T02-10。业务版本为 `6d16de7604ab48ca89209cfb4d0ac2c83686bf1f`。[分级命令](../../../docs/backend-checks.md) 在后端仓库根目录执行。[历史查询与 ZIP 首测](../baseline/README.md) 另存逐次结果。

## 环境与原始清单

Windows x64，Python 3.11.17，pytest 9.1.1，FastAPI 0.162.0，SQLAlchemy 2.1.6，asyncpg 0.32.0，psycopg2-binary 2.9.13，PostgreSQL 15.13，PostGIS 3.5.2。Web 环境未安装 Torch 和 torchvision，未启用真实 GPU 容器，未提供正式权重包。

改动前将 `RUN_POSTGRES_INTEGRATION` 和 `RUN_CONTAINER_INTEGRATION` 设为 `0`，禁用 dotenv 自动加载，显式指定不可用的回环数据库地址。在短临时目录运行 `python -m pytest tests -q -rs -p no:cacheprovider --tb=short --basetemp=.tmp/issue34/base`。原有 72 个文件共 944 项，489 通过、455 跳过、0 失败。用原文件清单执行 `--collect-only`，结合实际运行的跳过明细生成 [改动前逐文件记录](before.csv)。

## 防误写与失败报告

- [防护回归](../../../tests/acceptance/test_postgres_isolation_guard.py) 用独立解释器分别收集整个 `tests/` 和单文件 `tests/test_history_migration.py`。缺少显式配置、业务库形态、连接参数改道、主机或库名不一致均在连接前拒绝。替身返回其他实际库名或缺失本轮标识时，只允许身份查询。16 项均在导入测试模块前退出，退出码为 4，未对业务库试写。
- 禁用共享 conftest 后，以不可用连接执行历史迁移文件的 `--setup-only`，3 项均因缺少隔离夹具在准备阶段停止。另以带有 `?dbname=alternate` 的模拟管理 URL 运行 `--level startup`，环境校验失败，后续建库、启动与迁移均未执行。
- 故意传入一个失败和一个跳过的临时测试，日常入口保留退出码 1，显示跳过原因，并将隔离库和 Web 启停列为未执行。首次 HTTP 检查因 Windows 沙箱临时路径过长失败，改用本轮独立的仓库短临时目录后通过。
- 两项受控配置测试验证应用加载的 `.env` 若会补入 `PGHOSTADDR` 或 `PGSERVICE`，在连接前即拒绝。初版曾设置空字符串，导致独立解释器把空服务名传给 libpq，6 项 Worker 用例失败。改为仅在验证副本中检查路由参数后，按下方专项命令复测通过。传入已有目录作为 `--basetemp` 的测试确认原文件保留。

## 复测命令

以下命令使用同一 Web 环境。表中的“未选中”表示明确按标签或表达式筛除。单独指定文件时只统计该文件集合。无库与 HTTP 检查均未建库，带库的运行均验证了真实 FastAPI 启动、OpenAPI 响应、关闭、迁移和隔离库回收。

```powershell
python scripts/verify_torch_free_backend.py --level daily -q
python scripts/verify_torch_free_backend.py --level http -q
python scripts/verify_torch_free_backend.py --level postgres tests/test_history_migration.py -q
python scripts/verify_torch_free_backend.py --level postgres tests/test_history_migration.py tests/inference/test_inference_worker.py -k 'test_history_migration or standalone_cli or repeat_submission_reuses_result_without_loading_web_router' -q
python scripts/verify_torch_free_backend.py --level all tests -q
```

| 范围 | 通过 | 失败 | 跳过 | 未选中 |
| --- | ---: | ---: | ---: | ---: |
| 日常无库 | 511 | 0 | 455 | 0 |
| HTTP | 147 | 0 | 0 | 819 |
| 单文件历史迁移 | 3 | 0 | 0 | 0 |
| 迁移和独立 Worker | 9 | 0 | 0 | 86 |
| 隔离库全量 | 891 | 0 | 75 | 0 |

日常、HTTP 和全量运行附加 `--junitxml` 输出本机明细，汇总为 [改动后逐文件记录](after.csv)。日常与全量均发现 74 个文件、966 项。原有 72 个文件的无库通过数、跳过数逐文件不变，新增 20 项防护及脚本测试、2 项采集工具测试。HTTP 专项覆盖 9 个文件。各层级包含重叠用例，不能相加。

全量用时 300 秒，日常跳过的 380 项数据库测试在隔离库中通过。另有 49 项 GPU 容器测试未启用、22 项依赖 Torch、4 项缺少指定正式模型包，共 75 项跳过。未进行真实 GPU 推理或业务环境验收。验收前后只读查询维护库，匹配本脚本命名规则的数据库均为零，本轮 `.tmp/check-*` 目录均已回收。

## 静态检查

验证脚本、新增测试和共用工具共 10 个文件通过 `mypy --ignore-missing-imports --follow-imports=silent --check-untyped-defs` 和 `ruff check`。另对全部涉及的 Python 文件比较原始版本与本次结果，按文件和诊断内容去除行号差异。mypy 原有 47 处诊断，Ruff 的 F401、F811、F821 检查合计原有 51 处诊断，其中包括 pytest 夹具的导入和同名参数。两组均未新增诊断，保留原有问题。
