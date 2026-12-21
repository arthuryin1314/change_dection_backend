# 账号注销与专属资源清理

[#48（S13）](https://github.com/arthuryin1314/change_detection/issues/48) 对应 [Spec #17](https://github.com/arthuryin1314/change_detection/issues/17) 的 T06-10、T06-11、BR34 和 BR35。后端基准为 `7ed210ba`。

## 业务边界

| 业务 | 注销时的职责 |
| --- | --- |
| 账号 | 认证沿用原接口。账号服务在账号锁内检查受保护任务，汇总本人资源并控制提交。成功响应的 `deleted_images` 只统计本次删除的原影像记录。 |
| 影像 | 影像服务从锁定的记录中提取原图、边界和图层。上传会话由影像业务判断提交状态并维护后续可重试的目标。 |
| 单期识别、分类对比、二值检测 | 各自按账号查询结果，独立于原图是否存在。识别包括分类图和掩膜，对比包括成果和两期快照，二值检测只处理本人结果。共享模型和系统版本不进入清单。 |
| 历史 | 单条和批量历史删除仍受预览、归属和引用规则约束。已经确认提交并单独记录的清理可以在账号删除后继续执行。 |
| 资源 | 保存清理记录，核对原目标，处理外部删除失败、启动恢复和定时重试。 |

## 验收环境

使用无 Torch 的 `change-detection-web` 环境，按[后端分级检查](../../../docs/backend-checks.md)执行。无库测试使用不可用的连接地址。隔离检查先核对本机维护库，再创建随机命名的临时库，核实实际库名及本轮标记后启用 PostGIS。测试进程在导入业务模块前复核连接与隔离标记。

## 回归用例

在[注销接口测试](../../../tests/accounts/test_account_closure_postgres.py)中先后复现了两种故障。原图已删除时，注销成功且返回 `deleted_images=0`，但账号的专属成果仍留在磁盘。另一例中，历史清理失败后注销账号，再把新的分类图放到原路径。原来的恢复逻辑删除了整个目录，连新图也被删除。

| 条款 | 用例和观察点 |
| --- | --- |
| T06-10 | `test_closure_cleans_all_owned_results_after_source_image_is_gone` 通过注销接口核对零张原图时的分类图、掩膜、对比成果、输入快照和二值文件，同时查询本人成果、他人成果和系统版本。 |
| D03、AC05 | `test_failed_history_cleanup_survives_closure_and_fresh_process_without_deleting_replacements` 通过历史预览和确认接口制造文件占用，核对上传提交尚未确认与已可独立重试时的注销响应。使用[新进程恢复入口](../../../tests/support/resource_cleanup.py)复核隔离库并连续恢复两次。 |
| T06-11、BR35 | `test_recovery_uses_durable_account_state_after_commit_error` 在真实回滚和真实提交后分别抛出确认异常，核对恢复前后登录态、原图、识别文件、图层调用与日志。 |
| BR34 | `test_account_cleanup_preserves_assets_shared_by_a_surviving_account` 覆盖立即清理和重启恢复。另有[二值检测回归](../../../tests/binary_change/test_binary_change_tasks.py)核对注销后另一个账号仍能读取同输入的结果。 |

影像、成果、快照和日志使用临时目录中的实际文件。文件占用通过删除时抛出 `PermissionError` 模拟。GeoServer 使用替身记录图层名称和删除次数，并注入服务不可用错误，未接入实际 GeoServer。

## 检查记录

在后端根目录执行。各轮用例有重叠，不累计。沙箱内访问本机 PostgreSQL 超时，隔离库检查在获准的本机环境执行。

| 命令 | 结果 |
| --- | --- |
| `python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings` | 468 项通过，532 项因数据库或可选环境要求跳过。首轮发现 3 个影像用例依赖模拟路径，改为真实临时文件后通过。 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/accounts/test_account_closure_postgres.py tests/resource/test_image_commit_recovery_postgres.py -q` | 审查修复前 28 项通过。 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/history/test_history_deletion_postgres.py tests/binary_change/test_binary_change_tasks.py -q` | 84 项通过，覆盖历史引用、删除、二值重提及文件占用后重试。 |
| `python -X utf8 scripts/verify_torch_free_backend.py tests -q --disable-warnings` | 审查修复前全量 947 项通过，53 项跳过。无 Torch Web 启停、迁移、隔离 PostgreSQL/PostGIS 和临时库清理通过。49 项需要显式启用真实 GPU 容器，4 项需要正式外部模型包，本次未启用。 |

## 审查与旧记录兼容

旧上传会话没有逐文件身份。审查时复现了原路径已替换、迟到分片又刷新 `session.json` 修改时间的情形。若按该修改时间推断归属，首次恢复会误删新文件。另一个用例复现了已重写的旧会话漏掉早于会话创建的 TIFF。

新记录保存原文件的设备、文件编号、大小和时间信息，重试只移除清单中身份仍匹配的目标。旧日志依据持久化时间核对，旧会话区分初次提交和已重写状态。没有可靠时间、时间精度不足或其他无法确认身份的目标保留为 `unverified`，需要人工核实。即使重复恢复也不会把当前路径上的文件直接当作原件删除。

[旧记录专项](../../../tests/resource/test_image_commit_recovery_postgres.py)覆盖迟到分片、已重写会话、同秒更新和时间缺失。旧会话首次发现无法确认的文件时记录带上传标识的告警。跨注销用例在新进程恢复后再次查询数据库，确认账号、识别和对比记录已删除，系统模型版本仍在。文件检查覆盖同一目录内新分类图与旧掩膜共存、对比成果已删除但快照被占用、原路径重新出现新文件。

### 修复后复验

| 命令 | 结果 |
| --- | --- |
| `python -X utf8 scripts/verify_torch_free_backend.py --level daily tests/accounts/test_account_closure.py tests/resource/test_image_lifecycle.py tests/history/test_history_cleanup.py tests/image/test_upload_sessions.py tests/image/test_images_router.py -q` | 59 项通过。 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/accounts/test_account_closure_postgres.py tests/resource/test_image_commit_recovery_postgres.py -q` | 33 项通过，包含两种旧会话故障的回归。 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/history/test_history_deletion_postgres.py tests/binary_change/test_binary_change_tasks.py tests/inference/test_task_admission.py -q --disable-warnings` | 96 项通过，包括两种建表方式下三类任务与注销的两种先后顺序。 |

两轮隔离库复验均完成启停、迁移和临时库清理。在独立解释器导入账号注销、二值任务、历史、恢复、上传会话和推理 Worker 入口，未加载 Router，也未创建上传目录。

对 23 个变更的 Python 文件执行 `ruff check --ignore E402 --output-format concise` 通过。使用 `python -X utf8 -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped` 仍有 24 条诊断。识别与对比 CRUD、二值成果和影像生命周期四个文件与基准逐项对照，忽略行号后无新增诊断。
