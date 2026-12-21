# #36（S03）旧推理路径退役

基准提交 `9fff01f8b8d3272737dab692deaec093f0fa8ada`。本次按 [#36 工单](https://github.com/arthuryin1314/change_detection/issues/36) 与 [Spec #17](https://github.com/arthuryin1314/change_detection/issues/17) 清理后端旧路径，兼容身份查询、队列和历史记录。

## 删除边界

| 位置 | 处理及核对 |
| --- | --- |
| `router/segment.py` | 仅保留队列提交、等候和已保存分类栅格预览。旧同步图片、模型文件处理及 PNG 拼接辅助函数已移除。 |
| `router/identification_results.py` | POST 走队列。删除进程内生成、认领和关停任务。详情继续查询推理作业，有作业时返回状态和失败字段。 |
| `GET /api/identification-results/resolve` | 用 `crud/classification_results.py` 按用户 ID 和完整内容身份查询一次。保留当前用户的影像和旧模型权限检查、源文件验证、哈希计算、未命中与结果状态契约。 |
| `router/change_results.py` | 只使用队列暂存，保留 `legacy:` 请求绑定和旧快照。缺少原版本标识的旧输入重试按原队列路径返回 409。 |
| `services/change_orchestration.py` | 保留队列编排、对比身份、分析契约、阶段和发布、快照与未发布产物清理、心跳及过期扫描。移除同步生成、旧副本冻结和旧识别等待逻辑。 |
| `services/classification_generation.py` | 保留推理 Worker 使用的 `SpatialMetadata` 与 `_metadata`。 |
| `services/generation_lifecycle.py` 与 `main.py` | 移除旧识别租约状态写入与旧任务关停钩子。保留识别启动恢复及分类对比的 `expire_stale`、`start_stale_scan`。 |
| `services/inference_runtime.py`、`services/queued_inference.py` | 队列实现摆脱旧占位父类。保留 `get_inference_runtime` 和 `InferenceUnavailableError`，移除旧运行时标记、预测方法、默认实例和加载错误。 |
| `services/identification_results.py`、`crud/identification_results.py` | 保留 `ResultIdentity` 和状态常量。只读身份查询迁到已有分类结果 CRUD 后，移除旧认领类型、服务和存储类。 |
| `crud/change_results.py` | 搜索生产入口、测试、脚本及动态名称后，确认 `RequestClaim` 和 `claim_request` 无有效引用。保留 `claim_submission`、持锁写入、身份合并与状态更新。 |
| `services/change_input_freeze.py`、`utils/{streaming_classification,classification_source,tif_reader}.py` | 仅供同步识别或同步对比使用，已移除。现有 Runner、存储和读取业务继续使用原队列实现。 |
| `utils/utils.py` | Git 历史表明源自旧 DeepLab 预处理，最后一个 Python 调用已在 `248a0c32` 移除。模型包 `source.json` 中的历史来源文字保留。 |
| `models/DetecTask.py`、`models/DetecResult.py` | 旧 ORM 之间有字符串关系，未进入当前应用或 Worker 表注册。没有证据表明两个表定义专属于本次同步推理逻辑，保留文件和潜在历史表契约。 |
| `crud/ml_models.py` | `get_ml_model_by_id` 仍供 `/resolve` 使用。其余函数属于旧模型上传和管理，未在当前执行入口引用，超出本次旧推理路径退役范围。 |
| `scripts/benchmark_classification.py` | 命令启动时报告退役并立即退出。原内容留在同一路径供 S04 归档。 |

## 验证

使用 Windows 无 Torch 的 Web Python 环境。定点检查通过环境变量使用不可达的本地 GeoServer 地址与测试占位值。

| 检查 | 命令或执行范围 | 结果 |
| --- | --- | --- |
| 改前收集与日常 | `python scripts/verify_torch_free_backend.py --level daily --collect-only -q`、`python scripts/verify_torch_free_backend.py --level daily` | 收集 963 项。508 通过，455 跳过。 |
| `/resolve` 对照 | `python scripts/verify_torch_free_backend.py --level http tests/test_identification_results_router.py -k resolve -q`，改后另以日常级别联跑无 Torch 应用导入 | 改前 11 项通过。改后 11 项及独立应用导入通过。 |
| 改后收集与日常 | 同改前命令 | 收集 903 项。448 通过，455 跳过。 |
| 无库专项 | `python scripts/verify_torch_free_backend.py --level daily tests/acceptance/test_backend_without_torch.py tests/test_segment_router.py tests/test_identification_results_router.py tests/test_change_results_router.py tests/test_change_input_freeze.py tests/test_identification_result_claims.py tests/test_identification_result_persistence.py tests/test_generation_lifecycle.py -q` | 90 项通过。包含分割裁剪、范围与投影异常、旧输入 409、识别权限、历史与独立导入。 |
| 隔离数据库补测 | `python scripts/verify_torch_free_backend.py --level postgres tests/test_identification_results_postgres_integration.py tests/test_change_registry_workflow.py -k "scopes_legacy_identity or startup_recovery or saves_spatial" -q` | 6 项通过，12 项因定点筛选未执行。覆盖迁移与 ORM 两种初始化、旧记录读写边界和过期恢复、对比快照显示提交时名称及四位小数分辨率。 |
| 完整回归 | `python scripts/verify_torch_free_backend.py` | 最终版本收集 903 项，828 通过，75 跳过，退出码 0，pytest 耗时 329.25 秒。实际 Web lifespan 启停、`/openapi.json`、SQL 迁移和隔离库清理均通过。跳过的 75 项中，49 项需要启用真实 GPU 容器，22 项需要 Torch，4 项需要显式提供正式模型包。 |
| 独立进程及最终 `/resolve` | `--level postgres` 定点运行 `test_identification_results_postgres_integration.py` 的 `scopes_legacy_identity`、`test_inference_worker.py` 的 `standalone_cli`，并通过临时用例验证构建 Worker `--once` | 7 项通过，90 项因筛选未执行。验证最终身份查询在两种初始化路径下命中、未命中和归属不变，推理 Worker 可单独认领与恢复，构建 Worker 可用空队列正常启动和退出。测试子进程在加载 Worker 前核对实际数据库名和本轮标记。 |
| 静态检查 | `ruff check --ignore E402,F401`（变更 Python 文件）、`git diff --check`、mypy `--explicit-package-bases --follow-imports=skip --disable-error-code import-untyped`（变更生产模块，13 个文件） | 通过。另用 `--explicit-package-bases --ignore-missing-imports --follow-imports=silent` 比较同样的 13 个文件，诊断从 126 条降到 100 条，按文件、文本和出现次数比较，新增 0 条。剩余诊断以旧式 SQLAlchemy `Column` 注解为主。 |
| 退役脚本 | `python -c "import scripts.benchmark_classification"`、`python scripts/benchmark_classification.py --help` | 导入成功，直接运行返回 1 并打印退役说明。 |

提交后补测验证两期识别均成功时，矩阵计算失败可用新请求 ID 重试，完成时两期结果 ID 和身份散列一致，期间没有新的推理。普通提交和重试 HTTP 测试使用实际队列快照，旧输入仍单独验证 409。`/resolve` 未命中时检查隔离库中的全部识别结果与推理作业数量。四个独立模块导入在 PostgreSQL 模式下先于模块加载核对同一连接配置、实际库名和本轮标记。补测的无库命令为 `python scripts/verify_torch_free_backend.py --level daily tests/test_change_results_router.py tests/acceptance/test_backend_without_torch.py -q`，26 项通过。

隔离检查由现有脚本创建随机命名的 `torch_free_check_*` 数据库。脚本先核对维护连接和目标库身份，记录随机标记后再次核对名称和标记，再创建 PostGIS。迁移和 pytest 在同一隔离目标运行，独立 Worker 测试还会在子进程验证配置。普通沙箱内连接超时后，经授权使用本机连接运行同一检查入口。完成后脚本删除隔离库。模型/GPU 验收未提供正式模型包，也未启用真实容器执行。本次使用合成模型与容器替身验证队列契约和持久化，不涉及业务库写入。

[收集节点逐项比较和替代用例](collection-delta.md)涵盖退役的旧路径、改写后仍生效的契约及保留场景。
