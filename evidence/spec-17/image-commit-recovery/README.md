# S09A 影像提交与清理恢复

[#43](https://github.com/arthuryin1314/change_detection/issues/43) 对应 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) 的 US49、BR35、Q13 和 T06-05 影像部分。后端基准为 `24c79790c28bd4a5681091a7bc48da9b01217bcf`。

## 故障与恢复

删除用例在真实提交后抛出异常，复现了数据库中影像已经删除、文件仍在、清理记录却已丢失的情况。新增和编辑也可能在同一时点误删新文件。以上为隔离样例，不能据此断定业务数据发生过损失。

| 时点 | 处理方式 |
| --- | --- |
| 尚未发起提交 | 撤销写入，只清理本次准备的新资源。 |
| 调用提交后未收到确认 | 保留上传会话或清理记录。即使调用了回滚，也要等原事务结束后重新查库。 |
| 提交已确认或可独立核实 | 按原记录逐一检查文件路径与图层名。跳过仍有引用的资源，清理失败的目标留待下次恢复。 |

换图用 `uploads/tmp/<upload_id>/session.json` 记录新旧资源。仅添加或替换边界时，`uploads/operations/<operation_id>.json` 同时保存新旧边界路径，首次添加时旧路径为空。恢复程序用对应记录的 PostgreSQL 事务锁避开尚未结束的提交，启动和周期扫描共用同一流程。

## 验证环境

从后端根目录使用无 Torch Web 环境，按[后端分级检查](../../../docs/backend-checks.md)运行。隔离脚本核实 PostgreSQL 实际库名和本轮随机标记后，在一次性数据库中启用 PostGIS。专项测试使用临时目录中的真实文件，GeoServer 发布、删除和故障由测试替身模拟。

额外做了独立进程重启验证。写入进程通过新增影像入口保存文件，在 PostgreSQL 提交返回后立即退出，留下 `completing` 会话和锁文件。随后在同一临时目录和隔离库中先后用两个新解释器进入真实 Web lifespan，访问 `/openapi.json` 后关闭。每次子进程启动前均核实隔离目标。第一次启动后残留锁已解除。两次启动后会话均为 `completed`，TIFF 内容和三份边界文件保留，未调用图层删除，隔离库已删除。

## 专项覆盖

以下用例位于 [test_image_commit_recovery_postgres.py](../../../tests/resource/test_image_commit_recovery_postgres.py)。样例文件用于检查内容及生命周期，范围读取由测试替身完成。

| 用例 | 实测行为 |
| --- | --- |
| `test_delete_with_lost_commit_confirmation_keeps_recoverable_cleanup` | 删除已提交但回执丢失。模拟 TIFF 被占用后，边界和图层先清除，保留待重试记录。解除占用后回收 TIFF。 |
| `test_create_with_lost_commit_confirmation_preserves_current_assets` | 新增已提交，重复恢复并重放原会话后只有一份影像和边界，图层仍在。 |
| `test_edit_with_lost_commit_confirmation_keeps_the_new_version` | 覆盖换图并换边界、只换边界、首次加边界。恢复后盘上文件和图层与实际引用一致。 |
| `test_expiry_and_recovery_defer_an_inflight_upload_then_retry_rollback_cleanup` | 将会话与锁的修改时间调至 24 小时以前。原事务仍在进行、核实连接不可用时均保留资源。回滚后图层删除失败可重试。 |
| `test_periodic_recovery_reads_legacy_records_and_preserves_shared_assets` | 定时任务读取旧补偿记录及上传会话，保留共享 TIFF、图层和仍在用的边界，回收已过时的资源。 |
| `test_legacy_session_cannot_clean_boundary_files_outside_shapefile_root` | 旧记录指向边界根目录之外时，保留记录和文件。替代原先直接调用目录删除函数的无库测试。 |
| `test_edit_failure_before_commit_compensates_only_uncommitted_assets` | 分别模拟图层发布失败、进入提交后请求尚未发出即中断。后者先保留记录，核实后仅回收新资源，原影像、边界、图层完整。 |
| `test_superseded_upload_cannot_reapply_an_older_tiff` | 新增或换图后丢失回执，另一个会话又替换 TIFF。恢复后重放第一次请求触发冲突，最新影像和仍在使用的边界保留。 |
| `test_failed_asset_write_retries_files_that_cannot_be_removed_immediately` | TIFF 范围读取失败或边界写入中断，且本次文件被占用。保留最初的错误，解除占用后清理残留文件。 |

## 检查记录

以下命令均接在 `python -X utf8 scripts/verify_torch_free_backend.py` 后执行。命令中的路径已按 [#44](../image-resource/README.md) 更新，结果保留 #43 当次记录。首次在沙箱内连接本机 PostgreSQL 超时，未建库。获准使用本机环境后，各轮隔离库均已清理。

| 审查前检查 | 参数 | 结果 |
| --- | --- | --- |
| 影像专项 | `--level postgres tests/resource/test_image_commit_recovery_postgres.py -q` | 9 项通过 |
| 无库定点 | `--level daily tests/resource/test_image_lifecycle.py tests/image/test_images_router.py tests/image/test_upload_sessions.py -q` | 33 项通过 |
| 无库回归 | `--level daily tests -q` | 414 项通过，438 项跳过，其中 389 项需要隔离库 |
| 全量 | `--level all tests -q` | 803 项通过，49 项跳过，0 项失败。Web 启停、迁移和隔离库清理通过 |

按项目开关跳过 45 项真实 GPU 容器和 4 项正式模型 ZIP 验收。未使用业务库或实际 GeoServer。

对审查前的 8 个变更 Python 文件运行 `python -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped` 和 `ruff check --ignore E402`。与基准按文件、诊断文本及次数对照，mypy 从 27 条减至 21 条，Ruff 保留 `main.py` 的 4 条模型注册导入提示，均无新增诊断。

## 审查与边界

审查时发现旧会话重放会重新发布已被替换的版本。两条新增回归在 `18553841` 上均未触发预期冲突。修复后保留已过时会话的结果身份，沿用原有 409 响应。另在 [test_upload_sessions.py](../../../tests/image/test_upload_sessions.py) 中模拟分片读取期间会话进入 `completing`，检查迟到的分片不会覆盖提交状态、文件路径或图层名。

本次按影像与边界表的实际引用核对清理目标。沿用既有任务处理规则，排队任务依赖的源文件被替换或删除后，仍可能出现 `INPUT_CHANGED`。[#47](https://github.com/arthuryin1314/change_detection/issues/47) 单独安排受理时的输入核验和并发保护，明确不新增在途任务禁止删图规则。

审查修复后，按上表的影像专项和无库定点命令复验，分别为 **14 项通过**和 **34 项通过**。独立进程重启验证再次通过。按相同参数检查最终 9 个 Python 文件，mypy 和 Ruff 分别保留 21 和 4 条原有诊断，`git diff --cached --check` 通过。全量结果对应 `18553841`，审查后仅复跑受影响的检查。
