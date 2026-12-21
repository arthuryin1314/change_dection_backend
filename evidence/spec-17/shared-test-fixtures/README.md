# S05 公共测试夹具与目录规则

本次验收对应 US56、Q28、T02-11 和 AC09 中的后端测试目录部分。迁移前基准为后端 `01cae337`。[#38](https://github.com/arthuryin1314/change_detection/issues/38) [Spec #17](https://github.com/arthuryin1314/change_detection/issues/17)

## 变动和覆盖范围

基准中有 16 个现存测试文件导入或注册其他测试模块。迁移后搜索 `tests.test_` 和 `from tests import test_` 均无命中。测试夹具仍走同一套迁移与 ORM 初始化、应用入口及替身。

| 共享位置 | 保留的测试行为 |
| --- | --- |
| `tests/support/accounts.py`、`tests/support/sms.py` | 注册、换绑、密码重置、账号交错请求及短信替身 |
| `tests/support/inference.py`、`tests/support/binary_change.py` | 推理 Worker、二值检测与对比、独立 Worker 进程、历史记录及模型删除引用 |
| `tests/support/model_catalog.py`、`tests/support/model_package_fixtures.py`、`tests/support/worker_fixtures.py` | 目录与上传、构建 Worker、正式包验收入口、合成 ZIP 和 Worker 配置 |

只移动下表三份跨业务测试到 `tests/acceptance/`。原文件位于 `tests/` 根目录。业务和 GIS 测试按[目录规则](../../../docs/backend-checks.md#测试目录)随对应源码批次移动。

| 文件 | 用例数 | 验证行为 |
| --- | ---: | --- |
| `test_backend_without_torch.py` | 9 | 无 Torch 环境独立导入、在仓库外运行运维 CLI 的帮助命令、登录冒烟 |
| `test_postgres_isolation_guard.py` | 20 | 整套和单文件收集前拒绝错误的库连接配置、实际库身份不符及连接改道，隔离临时目录 |
| `test_ticket75_acceptance_sample.py` | 3 | 样例命令生成掩膜与面积统计，识别错误的像元标签 |

S04 的 9 份专项已经迁出。核对了[归档原件清单](../model-archive/source.sha256)、归档后的专项测试目录，以及迁出前提交 `9b338525` 的引用。更早的 LCD-Net 和 Open-CD 源码专项曾依赖 `test_rs_runner.write_raster`，S02 已将共用写栅格工具放到 `tests/support/rasters.py`。迁出前的 DeepLabV3+、LCD-Net 和 Open-CD 容器专项曾从 `test_model_package_upload_postgres` 借用 `_sessions` 和 `uploads`，并通过 `test_system_model_catalog_postgres` 注册 `catalog`。当前平台中，相应入口位于 `tests/support/postgres.py` 和 `tests/support/model_catalog.py`，目录、上传、容器验收用例都能单独收集。

## 验收结果

在 Windows 的无 Torch Web 环境（Python 3.11.17、pytest 9.1.1）运行。常规回归未传入外部 ZIP，正式包另做专项检查。未启用真实 GPU 容器。

| 验收 | 命令或方法 | 实测结果 |
| --- | --- | --- |
| 递归发现与迁移对照 | 迁移前后各运行 `python scripts/verify_torch_free_backend.py --level daily --collect-only -q`，按上表映射节点 ID 中的文件路径，再逐项对照 | 两边均为 844 项，节点 ID 含参数逐项一致。自动发现 3 个移动后的验收测试和既有基准测试。 |
| 单文件收集 | 对递归列出的每个 `test_*.py` 用新解释器执行 `python -m pytest --collect-only -q -p no:cacheprovider <文件>` | 63 个文件均退出 0，合计 844 项。 |
| 独立收集复现 | 在新解释器中拦截 `tests.test_inference_worker` 的导入，再单独收集 `tests/test_binary_change_tasks.py` | 迁移前报该导入错误，退出 2。迁移后收集 74 项，退出 0。 |
| 无库回归 | 迁移前后各运行 `python scripts/verify_torch_free_backend.py --level daily --junitxml=<结果文件>`，逐项对照通过与跳过原因 | 两边都是 415 通过、429 跳过、0 失败。跳过包括 380 个隔离库用例、45 个隔离库与真实 GPU 容器用例，以及 4 个正式 ZIP 用例。 |
| 类型与静态检查 | 对最终涉及的 46 个 Python 文件运行 `ruff check` 及 `python -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped` | 变更文件通过。Ruff 全目录仍报告两处基准已有的未使用导入，分别在 `test_change_report_service.py` 和 `test_classification_storage.py`。 |

无库回归包含迁移后的隔离防护测试，测试进程使用不可用数据库地址，安全探针使用替身模拟连接和只读身份查询。

## 隔离库与审查复测

实现版 `b6aa8ba4` 的隔离全量回归使用 `python scripts/verify_torch_free_backend.py --level all tests -q`，795 通过、49 跳过、0 失败。与无库结果逐项对照，380 项数据库用例转为通过。45 项需要真实 GPU 容器，4 项需要显式指定正式 ZIP。无 Torch Web 启停、数据库迁移和隔离库清理均通过。

审查修复版 `799bbc71` 将正式包夹具统一注册到 `tests/conftest.py`，并让注册、换绑测试复用短信冷却和手机号验证辅助函数。该版本复跑无库全量和下列专项，未重复运行整套带库测试。

- 重跑无库回归，844 项的通过状态及跳过原因与迁移前相同。通过 pytest 收集钩子逐项比对，路径映射后的节点 ID、标记、夹具依赖均相同。425 项带 `postgres` 标记的用例全部依赖 `isolated_postgres`。检查会话启动前的模块清单，未提前导入应用入口、数据库配置、路由、模型或服务模块。
- 用 `python scripts/verify_torch_free_backend.py --level postgres tests/test_registration_roles_postgres.py::test_consumption_survives_a_deferred_registration_rollback tests/test_change_phone_postgres.py::test_change_phone_keeps_account_data_and_role -q` 复测注册回滚和换绑，5 项通过。两轮带库测试均使用项目脚本校验实际库名与当轮标记，运行前后只读查询本机维护库，临时验收库数量均为 0。
- 按[归档清单](../model-archive/releases.json)核对 DeepLabV3+ Xception、LCD-Net、HANet、Changer 四份当前 ZIP 的 SHA256，按[分级检查说明](../../../docs/backend-checks.md)设置四个包路径。运行 `python scripts/verify_torch_free_backend.py --level daily tests/model/test_external_model_packages.py -q`，4 项通过。专项检查包内资产、权重和依赖，未运行 GPU 推理。
