# S06B 识别、对比、二值、历史归位

[#40](https://github.com/arthuryin1314/change_detection/issues/40) 对应 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) 的 T02-11、T05-06、AC09 后端部分及 A02。迁移基准为 `a90eb3eb8d6c3c866912e40ccfd2f0560ac97444`，最终代码和测试为 `b6224f21`。

## 验收结果

- 四个业务在 Router、Schemas、Services、CRUD 和测试目录均有实际实现或用例。8 个请求体模型和路径、查询参数约束归各业务的 `contracts.py`。路由保留 HTTP 依赖、状态码与响应，复杂流程和事务由服务负责，SQL 和行锁由 CRUD 负责。统一历史分页按 Q11 直接调用查询。
- 识别、分类对比、二值检测仍各自处理任务和结果。共享历史只处理跨业务查询、已有的成功记录读法及删除流程。识别和二值提交复用同一处模型行锁与版本读取，保留原事务边界和锁顺序。
- 迁移前后分别序列化 `main.app.openapi()`，用 `json.dumps(..., sort_keys=True, ensure_ascii=False, separators=(",", ":"))` 规范化后逐字节一致。62 条路径、65 个操作、29 个组件模型，SHA256 为 `a3f070e1725b6cf16529e388bb92bbfbd5b539904e58f74d137b623d4b13aef9`。用 TestClient 比对 34 组未登录和 27 组登录后参数错误请求的状态码与 JSON，均一致。
- 无库回归 457 项通过、447 项跳过。最终全量回归 855 项通过、49 项跳过、0 项失败。四个业务目录的 263 项和两个 Worker 测试文件的 98 项均通过。跳过的 45 项依赖真实 GPU 容器，4 项依赖正式模型包。无 Torch Web 启停、迁移及清理均通过，结束后只读复核临时验收库数量为 0。
- 二值成果默认仍在后端根目录下的 `uploads/change_result_artifacts/binary-change`。相对配置以同一根目录解析，绝对配置沿用指定目录。模块下移一级后使用 `Path(__file__).resolve().parents[2]`，三种路径均有回归用例。

## 源码对应关系

下表按后端仓库相对路径列出原文件和拆分去向。同一行的多个文件位于表中注明的目录内。

| 原路径或原职责 | 当前路径和职责 |
| --- | --- |
| `router/identification_results.py` | `router/identification/results.py` 处理请求和响应，结果查询、渲染及错误分别归 `services/identification/results.py`、`raster.py`、`errors.py`。 |
| `router/segment.py` | `router/identification/segment.py` 和 `services/identification/segment.py`。识别与分割请求同在 `schemas/identification/contracts.py`。 |
| `services/identification_results.py` | `services/identification/identity.py` 保存结果身份规则，共享状态归 `schemas/identification/status.py`。 |
| `services/classification_generation.py`、`services/generation_lifecycle.py`、`services/identification_vector_export.py` | 依次归 `services/identification/generation.py`、`lifecycle.py`、`vector_export.py`。 |
| `crud/classification_results.py`、`services/queued_inference.py` 的识别写入与查询 | `crud/identification/results.py` 管理认领、结果锁、入队、重排和轮询读取。模型加锁选版归 `crud/system_models.py`，排队运行时保留提交、回滚和重试条件。 |
| `router/change_results.py` | `router/change/routes.py`、`schemas/change/contracts.py` 负责接口和输入，`services/change/submissions.py`、`results.py`、`downloads.py`、`errors.py` 负责提交、结果、下载和业务异常。统一历史和删除见下。 |
| `services/change_orchestration.py`、`services/change_inputs.py`、`services/change_report.py`、`services/classification_change_vector_export.py` | 依次归 `services/change/orchestration.py`、`inputs.py`、`report.py`、`vector_export.py`。启动与定时扫描共用一次扫描的事务逻辑。 |
| `utils/transition_matrix.py`、`utils/change_artifacts.py`、`utils/change_result_errors.py` | 矩阵、成果归 `services/change/transition_matrix.py` 和 `artifacts.py`，错误码归 `schemas/change/errors.py`。 |
| `crud/change_results.py` | 对比查询和条件更新归 `crud/change/results.py`，跨模式分页归 `crud/history/unified.py`。共享状态和版本值归 `schemas/change/status.py`、`versions.py`。 |
| `router/binary_change_tasks.py`、`services/binary_change_tasks.py` | `router/binary_change/routes.py`、`schemas/binary_change/contracts.py`、`services/binary_change/tasks.py`、`results.py`、`errors.py` 与 `crud/binary_change/tasks.py` 分管 HTTP、输入、业务和读写。 |
| `services/binary_artifacts.py`、`services/binary_change_report.py`、`services/binary_change_vector_export.py` | 依次归 `services/binary_change/artifacts.py`、`report.py`、`vector_export.py`。 |
| 原识别、对比路由中的历史删除和统一历史 | `router/history/routes.py` 与 `schemas/history/contracts.py`。在 `main.py` 先挂载静态历史路径，避免动态结果 ID 匹配干扰统一查询和 405 的 `Allow`。 |
| `services/history_deletion.py`、`crud/succeeded_history.py` | `services/history/deletion.py` 管理预览、确认和清理流程，`crud/history/deletion.py` 负责数据库操作，`crud/history/succeeded.py` 负责共用成功历史查询。 |

同步更新 Web 和推理 Worker 导入、验收入口、公共夹具、性能基准工具和在用文档命令。保留历史方案中的旧路径说明。未迁移 Worker 和 RS Runner 自身的实现或测试目录。

## 测试清单

在两版后端根目录运行 `python -X utf8 scripts/verify_torch_free_backend.py --level daily --collect-only -q`。按完整 pytest 节点名及参数逐项核对，映射移动路径、模块参数名和下述跨模式测试后，仅有一项旧测试被三项参数化用例替代。全仓从 65 个文件、888 项变为 67 个文件、904 项。四个业务旧文件合计 250 项，迁移后含新增文件共 263 项，其余净增 3 项来自独立导入检查。

实际移动 22 份测试。工单估计为 21 份，另计入 `test_identification_result_persistence.py`，因为其三项测试直接验证识别身份唯一性、来源外键及面积字段与迁移约束。表中计数包含参数化实例。

| 原路径 | 当前路径 | 原项数 | 现项数 |
| --- | --- | ---: | ---: |
| `tests/test_binary_artifacts.py` | [`tests/binary_change/test_binary_artifacts.py`](../../../tests/binary_change/test_binary_artifacts.py) | 9 | 12 |
| `tests/test_binary_change_tasks.py` | [`tests/binary_change/test_binary_change_tasks.py`](../../../tests/binary_change/test_binary_change_tasks.py) | 74 | 72 |
| `tests/test_change_artifact_download.py` | [`tests/change/test_change_artifact_download.py`](../../../tests/change/test_change_artifact_download.py) | 3 | 3 |
| `tests/test_change_artifacts.py` | [`tests/change/test_change_artifacts.py`](../../../tests/change/test_change_artifacts.py) | 5 | 5 |
| `tests/test_change_input_freeze.py` | [`tests/change/test_change_input_freeze.py`](../../../tests/change/test_change_input_freeze.py) | 2 | 2 |
| `tests/test_change_orchestration_cancellation.py` | [`tests/change/test_change_orchestration_cancellation.py`](../../../tests/change/test_change_orchestration_cancellation.py) | 1 | 1 |
| `tests/test_change_registry_workflow.py` | [`tests/change/test_change_registry_workflow.py`](../../../tests/change/test_change_registry_workflow.py) | 16 | 16 |
| `tests/test_change_report_service.py` | [`tests/change/test_change_report_service.py`](../../../tests/change/test_change_report_service.py) | 9 | 9 |
| `tests/test_change_results_postgres_integration.py` | [`tests/change/test_change_results_postgres_integration.py`](../../../tests/change/test_change_results_postgres_integration.py) | 3 | 4 |
| `tests/test_change_results_router.py` | [`tests/change/test_change_results_router.py`](../../../tests/change/test_change_results_router.py) | 21 | 23 |
| `tests/test_change_vector_export.py` | [`tests/change/test_change_vector_export.py`](../../../tests/change/test_change_vector_export.py) | 7 | 7 |
| `tests/test_directed_transition_stats.py` | [`tests/change/test_directed_transition_stats.py`](../../../tests/change/test_directed_transition_stats.py) | 1 | 1 |
| `tests/test_transition_matrix.py` | [`tests/change/test_transition_matrix.py`](../../../tests/change/test_transition_matrix.py) | 20 | 20 |
| `tests/test_history_deletion_postgres.py` | [`tests/history/test_history_deletion_postgres.py`](../../../tests/history/test_history_deletion_postgres.py) | 6 | 6 |
| `tests/test_history_migration.py` | [`tests/history/test_history_migration.py`](../../../tests/history/test_history_migration.py) | 3 | 3 |
| `tests/test_classification_result_invalidation.py` | [`tests/identification/test_classification_result_invalidation.py`](../../../tests/identification/test_classification_result_invalidation.py) | 4 | 4 |
| `tests/test_generation_lifecycle.py` | [`tests/identification/test_generation_lifecycle.py`](../../../tests/identification/test_generation_lifecycle.py) | 1 | 1 |
| `tests/test_identification_result_claims.py` | [`tests/identification/test_identification_result_claims.py`](../../../tests/identification/test_identification_result_claims.py) | 1 | 1 |
| `tests/test_identification_result_persistence.py` | [`tests/identification/test_identification_result_persistence.py`](../../../tests/identification/test_identification_result_persistence.py) | 3 | 3 |
| `tests/test_identification_results_postgres_integration.py` | [`tests/identification/test_identification_results_postgres_integration.py`](../../../tests/identification/test_identification_results_postgres_integration.py) | 4 | 4 |
| `tests/test_identification_results_router.py` | [`tests/identification/test_identification_results_router.py`](../../../tests/identification/test_identification_results_router.py) | 48 | 50 |
| `tests/test_segment_router.py` | [`tests/identification/test_segment_router.py`](../../../tests/identification/test_segment_router.py) | 9 | 9 |
| 从二值任务文件拆出 | [`tests/history/test_unified_history_postgres.py`](../../../tests/history/test_unified_history_postgres.py) | 已计入原文件 | 2 |
| 新增 | [`tests/history/test_history_routes.py`](../../../tests/history/test_history_routes.py) | 0 | 5 |

### 拆分和增量

- `test_unified_history_paginates_across_modes_and_keeps_legacy_detail` 从二值任务移至历史。ORM 和迁移建表两种实例均保留，覆盖跨模式分页、旧记录详情和用户隔离。`switch_owner` 由 [公共推理夹具](../../../tests/support/inference.py) 提供。
- `test_history_routes.py` 增加四个删除路径的错误方法检查和一个统一历史多参数错误检查。修复前四个 PUT 请求均返回 405 且错误地提示允许 GET，修复后四个均提示 POST。无效模式与无效分页共存时先报告模式错误。
- `test_report_route_maps_invalid_unit_to_structured_error` 改为 `test_report_validates_the_unit_after_the_history_record`。原 422 和结构化错误断言保留，补齐先检查记录时的 404、409 两项，防止参数校验改变错误顺序。
- 二值成果增加默认、相对及绝对路径三项。识别路由增加损坏记录缺少网格信息、渲染参数优先校验两项。分类对比新增数据库心跳与定时扫描一项。原识别启动恢复用例增加到期前、恰好到期和队列保护断言。
- [无 Torch 验收](../../../tests/acceptance/test_backend_without_torch.py) 中两个服务参数改为新模块路径，新增 `services.binary_change.results`、`services.change.orchestration`、`services.identification.lifecycle` 三项独立进程导入。[隔离守卫](../../../tests/acceptance/test_postgres_isolation_guard.py) 的单文件收集目标同步到历史迁移新路径。
- [推理 Worker](../../../tests/inference/test_inference_worker.py) 92 项和[二值 Worker](../../../tests/inference/test_binary_worker.py) 6 项保留在原文件。涉及历史的 Worker 场景仍需真实任务状态或 Worker 执行结果，随本轮全量回归运行。队列与 Worker 目录归属由 S07 单独处理。

## 关键行为与复核

| 行为 | 验证 |
| --- | --- |
| 同一结果只认领一次 | `test_postgres_concurrent_submission_claims_once_at_application_boundary` 和 `test_postgres_full_identity_collision_rebinds_requests_to_one_winner` 验证并发提交和相同完整身份的请求归并。二值任务的 `test_concurrent_requests_share_one_task_before_during_and_after_container_run` 覆盖三段时序。 |
| 识别启动恢复 | `test_postgres_startup_recovery_only_expires_legacy_processing_without_a_job` 在到期前回收 0 条，到期时回收 1 条。带任务的排队记录仍为 PROCESSING / QUEUED。 |
| 对比心跳、阶段和失败恢复 | `test_postgres_stale_scan_preserves_requests_with_a_persisted_heartbeat` 换会话读取 ENSURING_BEFORE 和心跳，再启动实际定时扫描。过期请求标记为可重试，活跃请求保留阶段和心跳。`test_postgres_targeted_expiry_marks_the_request_retryable` 覆盖按请求检查。 |
| 旧快照和运行中任务 | `test_legacy_queue_history_resolves_exact_version_without_rewriting_snapshot` 核对旧版本历史只读解析，`test_two_gpus_run_concurrently_third_queues_and_new_worker_does_not_recover_live_jobs` 验证并发与恢复，容器边界使用测试替身。 |
| Worker 入口 | `test_standalone_cli_persists_failure_without_web_model_registration` 和 `test_standalone_binary_worker_recovers_interrupted_task_without_web_import` 覆盖推理 Worker 独立进程的单次执行、恢复及失败落库。模型构建 Worker 核对独立导入，未执行真实镜像构建。 |

## 复跑和限制

在后端根目录用无 Torch 的 Python 3.11.17 执行。写入前通过维护库只读连接核实 PostgreSQL 15.13 和 PostGIS 可用性。项目脚本为每轮创建随机命名的临时库，核实实际连接库名及本轮标记后再写入和迁移。没有向业务库写入。

```powershell
python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings
python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/change/test_change_results_postgres_integration.py tests/identification/test_identification_results_postgres_integration.py tests/change/test_change_registry_workflow.py -q --disable-warnings
python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/change tests/identification tests/binary_change tests/history -k "stale_scan or startup_recovery or concurrent_submission or full_identity_collision or reference_and_deletion or submission_is_owner or production_switch_while or unified_history or binary_history_cleanup" -q --disable-warnings
python -X utf8 scripts/verify_torch_free_backend.py --level all tests -q --disable-warnings
```

两组 PostgreSQL 定点检查在迁移过程中分别通过 24 项和 22 项。第二组首次运行有 16 项在准备夹具时引用旧存储目录常量，改用历史删除服务当前的识别目录后，同组全部通过。全量回归包含四个业务包和推理 Worker。

- 静态检查四个业务包及识别提交入口，未发现 Router 定义请求模型、Router 或 Services 直接执行 SQL、CRUD 自行提交或回滚。独立进程按层导入 8 个 Schema、6 个 CRUD 和 25 个服务模块，无逆向导入，也未加载 Torch。
- `python -m mypy --explicit-package-bases --ignore-missing-imports --no-error-summary --no-pretty --show-error-codes main.py router services crud schemas utils inference_worker model_worker` 仍然失败。基准 103 条，当前 95 条。按错误文本和出现次数对照并统一序列化函数改名前后的名称，没有新增诊断。剩余问题包括 ORM 类型推断和平台类型声明。
- `ruff check --per-file-ignores 'main.py:E402,main.py:F401,tests/change/test_change_report_service.py:F401'` 对 102 个新增或修改的 Python 文件通过。例外为原有的应用启动导入顺序、模型注册导入及报告测试中的未使用导入。未将其计作无例外的全仓静态检查。
- 仅验证后端，未运行前端构建、浏览器联调、正式模型 ZIP、真实 GPU 容器或性能采集。基准数据脚本的版本常量改名已用测试替身验证，未采集新的性能数据。
