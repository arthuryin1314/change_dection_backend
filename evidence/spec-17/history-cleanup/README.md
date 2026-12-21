# 历史删除、引用保护与清理恢复

[#46](https://github.com/arthuryin1314/change_detection/issues/46) 对应 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) 的 T06-02 至 T06-06 和 AC05。后端基准为 `778cbde8538e0afac719470062ded6283e8ea20e`。

## 删除范围

[历史服务](../../../services/history/deletion.py) 只在预览凭证允许的范围内重新核对归属、状态和引用。准备阶段建立的引用和已完成的对比引用都能阻止删除识别结果。分类对比与二值历史可以一起确认，清理记录按结果类型分别保存原始 ID。

| 历史 | 清理目标 | 保留项 |
| --- | --- | --- |
| 地物识别 | 该次识别目录中的分类栅格、掩膜等文件 | 原影像、仍被引用的识别结果 |
| 分类对比 | 本次对比的成果目录和输入快照目录 | 两期识别、原影像、其他对比 |
| 二值检测 | 本次二值结果目录 | 原影像、同输入重新生成的结果 |

[资源服务](../../../services/resource/cleanup.py) 在数据库提交前保存清理记录。写入方与[恢复流程](../../../services/resource/recovery.py) 通过[资源 CRUD](../../../crud/resource/cleanup.py) 竞争同一操作的事务锁。提交回执丢失时保留清理记录，恢复时依据原结果是否仍在库中决定能否删除文件。这个判断不依赖账号仍然存在，也不会按输入重新查找替代结果。清理遇到占用时保留待重试的目标，沿用应用启动扫描和定时重试。

## 验收环境

在后端根目录使用无 Torch 的 `change-detection-web` 环境。按[隔离检查说明](../../../docs/backend-checks.md)核对本机维护库后，验收脚本创建随机命名的临时库，核对实际库名和本轮标记，再启用 PostGIS 和执行迁移。无库检查使用不可用的连接地址。

## 专项验证

| 条款 | 入口及观察结果 |
| --- | --- |
| T06-02 | [历史删除测试](../../../tests/history/test_history_deletion_postgres.py) 用两个账号预览混合类型。确认跳过新增引用，已经解除引用的预览排除项也不会加入删除范围。 |
| T06-03 | [分类对比工作流](../../../tests/change/test_change_registry_workflow.py) 删除混合历史后核对原始影像、两期识别文件、另一条共享识别的对比和保留的二值结果。 |
| T06-04 | [历史删除测试](../../../tests/history/test_history_deletion_postgres.py) 观察 PostgreSQL 中引用优先和删除优先的阻塞顺序，覆盖准备中引用和正式外键。延迟触发器导致提交回滚时保留文件和引用。提交成功后模拟回执丢失，删除账号后再次恢复，原目录仍能清完。 |
| T06-05 | [新进程恢复](../../../tests/history/test_history_deletion_postgres.py) 用 `PermissionError` 模拟三类结果文件被占用，启动全新解释器核实隔离目标后调用启动时使用的恢复入口两次。另在[资源恢复测试](../../../tests/resource/test_image_commit_recovery_postgres.py)中混合加载旧影像、边界、图层、二值操作、上传会话和新识别清理记录，模拟 GeoServer 暂时失败，确认重试保留共享资源。 |
| T06-06 | [新进程恢复](../../../tests/history/test_history_deletion_postgres.py) 检查同输入的新识别、新对比和其他账号的文件。另由[二值历史测试](../../../tests/binary_change/test_binary_change_tasks.py)核对重新运行后的栅格仍可下载。 |

[无库回归用例](../../../tests/history/test_history_cleanup.py)先复现占用解除后旧目录未清理的问题，再用旧格式识别 ID `before-result` 验证恢复。首次直接运行 pytest 遇到 Windows 临时路径问题，改用仓库内独立短路径。沙箱内连接本机 PostgreSQL 超时，隔离库验收在本机执行。各轮有重叠用例，统计不相加。

| 检查命令 | 结果 |
| --- | --- |
| `python -X utf8 -m pytest -q tests/history/test_history_cleanup.py tests/history/test_history_routes.py tests/resource/test_image_lifecycle.py -p no:cacheprovider --basetemp=.tmp/p46verified` | 14 项通过 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings` | 468 项通过，463 项因数据库或可选环境要求跳过。此轮早于新增的 PostgreSQL 场景 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/history/test_history_deletion_postgres.py tests/binary_change/test_binary_change_tasks.py tests/change/test_change_registry_workflow.py tests/resource/test_image_commit_recovery_postgres.py -q` | 首轮 112 项通过 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/history/test_history_deletion_postgres.py tests/resource/test_image_commit_recovery_postgres.py -k 'startup_retries or periodic_recovery or deferred_commit or lost_commit_receipt' -q` | 补充场景后 5 项通过 |

## 全量检查

`python -X utf8 scripts/verify_torch_free_backend.py tests -q --disable-warnings` 通过 881 项，跳过 53 项。其中 49 项要求显式启用 GPU 容器，4 项要求提供正式模型包，本次未启用。无 Torch Web 启停、迁移和隔离库清理均通过。全部验收结束后只读核对维护库，未发现残余的 `torch_free_check_*` 数据库。

这轮全量检查在下述目录调整和新增驱动异常用例之前启动。最终代码另跑无库回归和受影响的 PostgreSQL 专项。文件占用、断开回执和 GeoServer 故障均由测试注入，未使用生产资源。

## 审查后的复验

资源清理原先通过分类对比编排模块读取目录，独立导入时会要求配置数据库。在[独立进程测试](../../../tests/resource/test_image_lifecycle.py)中去掉 `DATABASE_URL` 复现后，将目录解析集中到[分类对比存储模块](../../../services/change/storage.py)。写入、下载、报告和清理都使用同一配置。二值结果保留原有的后端根目录和 `binary-change` 子目录。

回执丢失测试补充了驱动异常。真实提交后注入 `DBAPIError`，确认接口沿用 500 响应，重新查证数据库后即时清理。注入 `OSError` 时保留文件和日志，待后续恢复。两种情况都在提交刚完成时核对原文件还在。

| 检查命令 | 结果 |
| --- | --- |
| `python -X utf8 -m pytest -q tests/resource/test_image_lifecycle.py tests/history/test_history_cleanup.py tests/change/test_change_artifacts.py tests/change/test_change_artifact_download.py tests/change/test_change_report_service.py tests/binary_change/test_binary_artifacts.py --basetemp=.tmp/p46roots-green -p no:cacheprovider` | 38 项通过 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/history/test_history_deletion_postgres.py tests/change/test_change_results_postgres_integration.py tests/change/test_change_registry_workflow.py -q` | 30 项通过 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/binary_change/test_binary_change_tasks.py tests/resource/test_image_commit_recovery_postgres.py -k 'history or periodic_recovery or replacement' -q` | 19 项通过，70 项按名称筛除 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings` | 468 项通过，467 项因环境要求跳过 |

使用 `json.dumps(app.openapi(), sort_keys=True)` 对比改动前后完整 OpenAPI，62 个路径、65 项操作、29 个模式定义均一致，SHA256 为 `9c857cdc7f5f993ea622d62dcefc32082bacc18a41c513cc2c5d59b8e10e3a28`。

对本次变更的 16 个 Python 文件运行 `ruff check --ignore E402 --output-format concise` 通过。`python -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped` 仍有两条诊断。使用 `--shadow-file` 对照基准代码复现了相同的问题，分别为二值面积计算的空值赋值和分类对比来源快照的字典类型。本次未修改这两处业务逻辑。
