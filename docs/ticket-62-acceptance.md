# 前端仓库 #62（D7）二值栅格异常时保留历史和统计

[工单 #62](https://github.com/arthuryin1314/change_detection/issues/62) 对应 [Spec #57](https://github.com/arthuryin1314/change_detection/issues/57) 第 08、10、15 项。2026-12-24 在分支 `fix/62-preserve-binary-history-and-stats` 验收，起点为前端 `1fbe579`、后端 `d3bc938f`。文末保留原后端同号工单的记录。

## 员工查看与再次提交

成功任务和结果图的状态分别记录。员工可以从二值检测页或变化历史打开同一条记录。本人按相同顺序、影像记录及内容、有效掩膜、模型版本和阈值再次提交，返回原任务和原完成时间。结果图打不开时仍可查阅原始资料及已知统计。确认丢失或损坏时，有删除权限的员工可先明确删除原记录再另交。重新检查只读原成果，不发起推理。

| 操作 | 约定 |
| --- | --- |
| `POST /api/binary-change-tasks` | 已成功的相同任务返回 200 和原编号，不检查结果文件、不删除、不建新队列。新任务沿用 202。 |
| 查询任务状态或历史列表 | 仍显示已完成，不改写成功记录，不逐项读取栅格。检查归属后才允许查看详情。 |
| `GET /api/binary-change-tasks/{id}/result` | 成功任务返回 200。原任务和统计之外，增加 `raster_status` 和 `raster_message`。状态分别为 `available`、`temporarily_unreadable`、`pending_verification`、`missing`、`corrupt`。未核实的统计为 null，前端显示“未知”。 |
| 预览、下载 GeoTIFF、导出矢量、生成 PDF | 文件不可用时详情里的文件地址为 null，页面说明原因并禁用相应操作。直接请求返回 409，携带栅格状态、受影响资源及检查建议。PDF 沿用 `REPORT_ITEMS_MISSING`，其他三项使用 `ARTIFACT_UNAVAILABLE`。 |

Worker 在发布二值成果时计算变化像素、变化面积、共同有效面积和占比，写入已有 `binary_change_results.artifact` 的 `areas`，与原有 SHA256 和空间信息一起保存。沿用原表和任务身份，无 DDL 迁移。旧记录在详情检查时核对文件、完整摘要和空间信息。只对校验值仍相同且统计仍为空的记录补写。旧图无法核实时保留原有信息，不能用 0 补齐。共同有效区内确实零变化时仍为成功。

## 隔离浏览器验收

Chrome 使用 Vite 生产构建，连接真实 FastAPI、PostgreSQL/PostGIS、真实认证和推理队列。复用 `tests.benchmark.server` 创建两个独立账号及两期 64 × 64 合成影像，用 `tests.support.binary_change.BinaryContainers` 控制推理输出。浏览器没有拦截或替换接口响应。此组验证员工操作与数据一致性，不评价模型精度。

在前期 2024-03-01、后期 2025-03-01、模型 1.0.0、阈值 0.25 条件下首次提交。原任务 `a2ce8c52572c4c549eebd5595a668f91` 的 3,968 个共同有效像素全部变化，面积均约 4,157.70 平方米，占比 100%。[请求与核对记录](../evidence/ticket-62/browser.json) 保存任务、作业、原始数值、推理次数和页面请求，不含登录凭据。

| 在隔离副本上的操作 | 观察结果 |
| --- | --- |
| [独占文件](../evidence/ticket-62/locked.png)或暂时移走二值存储根目录 | 详情显示暂不可读。两页各提交一次，均返回同一编号。解除占用或恢复目录后，点“重新检查”可见原图，下载摘要与原件一致。 |
| [仅移走结果图](../evidence/ticket-62/missing.png)或[修改文件末字节](../evidence/ticket-62/corrupt.png) | 分别显示已确认丢失和损坏。以上四种故障均核对检测页与历史详情，原任务、实际版本、阈值、统计和作业完全相同，历史始终一条，推理次数始终一次。四个文件接口均返回 409。 |
| 页面打开后才锁定文件 | PDF 提示具体原因和返回结果页重新检查的操作。矢量导出显示服务端原因，下载 GeoTIFF 后旧预览消失，重新检查清除上一轮错误。 |
| [去掉旧记录的校验值和统计](../evidence/ticket-62/pending.png)，再恢复旧版校验字段 | 先显示待核对和未知。只查状态未补写，点“重新检查”后数据库中补齐的统计与原统计一致。 |
| 换另一名员工访问原编号 | 直接请求 404，历史详情未展示他人数据。 |
| [阈值 0.75 的独立样例](../evidence/ticket-62/零变化样例.png) | 共同有效区内无变化，占比为 0%，检测页和历史页都能下载同一份 GeoTIFF。 |

后续复验使用[完好样本](../evidence/ticket-62/intact.tif)和[损坏样本](../evidence/ticket-62/damaged.tif)。前者 SHA256 为 `c373fc55747951e40a0e0c6c91a838fb6a915ba6c4c48b5d91723f6b4492425f`，后者为 `69f778b26cd9ef445f8f1f761395e08114298933b86a9fc4603a861e0ba00e20`。在独立测试库中以请求记录的 `backfill` 数据作为原成果元数据，用损坏样本替换测试结果图，保留原摘要。请勿操作业务文件。

## 正式模型的隔离页面复验

使用本机 RTX 5060 Ti、批准的 Docker 推理配置和真实推理 Worker。把经过 SHA256 校验的正式包导入新隔离库，在测试数据准备阶段指定对应批准镜像和生产版本。浏览器以员工身份选择同一对合成影像和三个模型，分别开始检测，再通过原编号打开变化历史。从两处下载的 GeoTIFF 均与各自发布文件的 SHA256 一致。三项任务均使用 1.1.0 版本、阈值 0.5，共同有效范围为 3,968 像素。

| 模型和历史详情 | 隔离任务编号 | 变化像素 |
| --- | --- | ---: |
| [LCD-Net](../evidence/ticket-62/LCD-Net.png) | `9f14927d0f624a0ea6220448bd5048f0` | 0 |
| [HANet](../evidence/ticket-62/HANet.png) | `659b999f06c2458c976e1d8303cbcf9b` | 0 |
| [Changer](../evidence/ticket-62/Changer.png) | `c495027458d14c25a8e29eba8a02dae4` | 10 |

[真实推理与页面记录](../evidence/ticket-62/gpu-browser.json) 也包括对 LCD-Net 的文件锁、存储不可达、缺件、损坏、待核对、旧记录回填和跨账号复验。故障期间两页重复提交均保留原作业和 0% 占比，推理计数始终为一次。随后 HANet 和 Changer 各执行一次，最终共三条作业，均成功。正式包上传和构建另由全量中的容器用例验证。未在实际业务账号下创建检测任务。

## 版本、检查与审查

本轮业务提交为前端 `7529eb5`、后端 `991849f0`。按前后端起点检查本次提交、暂存区及新增文件，验收资料另行提交。

- 前端最终 `npm run check` 的 498 项测试全部通过，无跳过。vue-tsc、Oxlint、ESLint 和生产构建通过。Vite 仍提示部分分块大于 500 kB。
- 后端 7 个改动源码文件通过定向 mypy。二值检测 105 项通过。全量初轮在统一历史的迁移和 ORM 两种建库路径发现原测试仍要求整个详情返回 409。修订后两项均已复验，核对原任务、610,000 平方米、占比 100%、待核对的旧记录、实际文件接口 409 和跨账号拒绝。
- 使用无 Torch 的 Python 3.11.17 运行 `scripts/verify_torch_free_backend.py --level all tests -v`，以 `pytest --collect-only -q tests` 收集的 1,161 个完整用例名及参数核对。启用容器检查，核对归档清单中的 Xception、LCD-Net、HANet、Changer 四个正式包 SHA256。业务启动配置只读预检 14 个生产版本全部通过，两个批准镜像均存在。
- **后端 1,161 项全部通过，跳过 0 项。** 无筛选首轮 1,159 项通过，失败的两项均为上文统一历史原断言。修订后按原文件用 `--level all tests/history/test_unified_history_postgres.py -v` 复验，两项通过。首轮与复验按完整用例名和参数合并，与收集清单一致。全量启动后对面积无法计算时的类型做了小调整，另在隔离库复跑受影响的 20 项，均通过。
- [正式包和 GPU 的 53 项逐项清单](../evidence/ticket-62/formal-and-gpu.txt) 包含正式包检查 4 项、推理容器 16 项、独立 Worker 正式参数 4 项、正式包容器 8 项、模型 Worker 容器 21 项，均在无筛选首轮通过。显存低于 2,048 MiB 时 Worker 等待，恢复后自动继续。等候期间另跑的 440 项与 5 项补充检查不重复计数。
- 职责审查覆盖提交、校验、回填、下载和页面恢复。提交服务只做任务匹配，结果服务核验文件，CRUD 按原摘要有条件补写，前端两个入口复用同一个详情。导出失败后复查使用事务结束前取得的元数据，避免访问已经过期的 ORM 对象。错误响应由共享 HTTP 层提取字段，二值模块判断栅格状态。
- 两轮受控浏览器验收及一轮真实 GPU 浏览器验收均核实临时库、账号凭据及影像已清理。全量、历史复验和补充回归的隔离库均已删除，无遗留测试容器。正式业务库只做 Worker 配置预检。

## 后续联验

本轮核对原任务及推理作业身份。#85 接入通知后核对旧消息链接，#95 验证用户明确发起的修复及失败后的保留行为，#97 和 #98 验证已有成品，#108 和 #110 做最终联验。未在业务库中提交、删除或修复任务，未部署。

---

# #62 生产版本切换、下线与结果复用验收

管理员在模型库的“版本状态”中，可将已验证的可用版本设为生产版本，或下线一个可用版本。每个逻辑模型通过单个生产指针选择版本；切换不自动下线旧版本，可在旧版仍可用时切回。已下线版本不能重新设为生产版本。下线当前生产版本后，逻辑模型暂时退出业务选择器；下线其他版本不影响当前生产版本。

切换、下线、上传和提交推理采用相同的逻辑模型行锁。切换后提交的新任务解析新生产版本；已经提交的任务仍完成原版本推理。历史保存的版本身份、掩膜、面积、网格及时间保持不变。`inference_jobs.version_id` 的既有限制删除外键保护历史引用；删除模型被拒绝时，不删除私有资产。

结果复用按用户隔离，身份包含影像内容哈希、模型版本 ID、不可变包哈希、权重哈希、tile/overlap 及运行管线和网格策略版本。包哈希覆盖完整 manifest、代码、配置和依赖；输入波段、dtype、归一化、size divisor 等输入／空间契约改变必须上传新版本。无需新增表或迁移，也不重写旧历史身份。仅修改名称、描述和标签不会使识别缓存失效。

复用前检查分类图和有效掩膜的可读性、CRS、transform、尺寸、格式，并按块验证类别与有效性像元。资产缺失、不可读或损坏时重新排队，不返回成功命中。该内容校验需要顺序读取保存的栅格；历史查询仍使用原有轻量检查。仅面积尚未保存时可按原有面积接口补算，无需重新推理。

## HTTP 契约

- `GET /api/models/{model_id}/versions`：公开摘要包含 `production_version_id`（可为 null）及 `items`；不增加内部资产信息。
- `POST /api/models/{model_id}/versions/{version_id}/production`：仅管理员，要求 AVAILABLE 且具备验证／包身份；成功返回当前 `production_version_id`。
- `POST /api/models/{model_id}/versions/{version_id}/offline`：仅管理员；AVAILABLE → OFFLINE，重复下线幂等；下线当前生产版本时清空生产指针。
- 普通用户写操作返回 403；模型／所属版本不存在返回 404；未验证或已下线版本设生产、处理中版本下线返回 409。旧版下线后，直接识别请求也不能绕过生产版本校验。

## 自动验收

后端使用现有无 Torch 环境和隔离 PostgreSQL/PostGIS 工具，不修改业务库：

```powershell
cd E:/change_detection/change_detection_backend
$env:PYTHONUTF8 = '1'
& E:/anaconda3/envs/change-detection-web/python.exe scripts/verify_torch_free_backend.py `
  tests/inference/test_inference_worker.py tests/model/test_system_model_permissions.py `
  tests/model/test_inference_catalog.py tests/model/test_model_package_upload_postgres.py `
  tests/identification/test_identification_results_router.py -q
```

新增行为位于 `tests/inference/test_inference_worker.py`，同时覆盖 ORM 与 SQL 队列迁移两条路径：

- `test_admin_switches_production_and_offlines_without_changing_history`：切换、权限、旧历史、非空面积、新任务、下线选择器、被引用资产禁止删除。
- `test_repeat_submission_reuses_only_complete_valid_outputs`：不变命中无新任务；两种资产缺失、非法像元、不可读及无压缩资产重新推理。
- `test_reuse_miss_on_changed_input_contract_spatial_parameters_or_image`：输入契约、空间处理参数、影像内容和影像网格变化分别不命中。
- `test_switch_back_reuses_original_identity_and_metadata_edits_keep_cache`：切回仍可用的原生产版本及目录编辑复用原结果。
- `test_offline_preserves_already_queued_job_and_rejects_other_models_version`：下线不破坏已排队任务，跨逻辑模型版本拒绝，重复下线幂等。
- `test_concurrent_production_switches_leave_exactly_one_callable_version`：并发切换后仅一个业务可选版本，新任务绑定最终生产版本。

前端真实 Vue 组件、系统网络边界替身：

```powershell
cd E:/change_detection/change_detection
node --test tests/modelCatalogPage.test.mjs
```

覆盖生产标识、切换和下线后刷新、在途按钮禁用、409 恢复重试、403 权限撤销，以及普通用户只读。生产变更请求未结束时，底部关闭、右上角关闭、Esc、遮罩及关闭回调均受守卫保护；成功或失败后恢复关闭，成功时目录显示最新生产版本。受控容器和网络替身测试不能代替真实 GPU／浏览器验收。

## 页面手动验收

1. 沿用 [#60 隔离服务、真实登录和前端代理](ticket-60-acceptance.md#启动隔离环境和真实影像)，使用独立验收目录、端口和数据库。生成 `tests/acceptance/make_worker_examples.py --output .tmp/ticket62-examples` 的 `success-v1.zip`、`success-v2.zip`；v3 预留给失败恢复。使用 [#61 的九像元影像](ticket-61-acceptance.md#用户页面验收)或自有合法三波段 GeoTIFF。真实 GPU 构建继续使用部署者批准的离线镜像配置。
2. 管理员上传 v1，运行构建 Worker 并在页面确认技术可用及生产标识。普通用户执行一次地物识别，运行推理 Worker 至成功，记录结果 ID、版本、面积、时间和网格。重复提交应返回同一结果 ID，不产生新推理任务。
3. 管理员为同一逻辑模型追加 v2，运行构建 Worker 至验证通过。此时 v1 仍是生产版本；普通用户在版本弹窗只看到公开状态和生产标识，看不到生产管理按钮。
4. 管理员打开 v2 所在“版本状态”，点击“设为生产版本”，确认标识移动到 v2，关闭弹窗后目录显示新版。普通用户刷新地物识别页，对同一影像与同一逻辑模型再次提交；应创建不同结果 ID，Worker 完成后版本为 v2。
5. 打开原 v1 历史。原身份、分类图、六类面积、时间和网格不变；不应出现新的推理请求。管理员下线 v1，v2 仍生产；v1 显示已下线，无切换或下线按钮。原历史仍可查看。
6. 在当前隔离库内尝试删除该模型：应提示仍被引用，模型及两个版本的私有资产保留。不要在业务库破坏资产以测试此规则。
7. 管理员下线 v2 后，该逻辑模型退出地物识别选择器；直接提交旧逻辑模型 ID 返回 422。历史仍可看。已下线版本设生产返回 409；已提交任务依然可完成。
8. 输入契约、空间参数和损坏输出的可重复反例使用上述隔离自动测试，不要求用户手改数据库或删除业务文件。完成后使用原工具的 stop/check 入口核实验收库、服务、容器和任务目录清理。

## 本次验证记录

- 后端全量（无压缩资产补丁前）：`scripts/verify_torch_free_backend.py tests -q -ra`，543 passed、41 skipped，91.00 秒；退出码 0。真实 PostgreSQL/PostGIS 隔离库创建、无 Torch 应用启动／关闭及隔离库删除通过。41 项跳过均为需显式启用的真实 GPU／容器验收或需指定正式权重包的测试，不计为通过。
- 前端全量（关闭守卫补丁前）：`node --import jiti/register --test --test-concurrency=1 tests/*.test.mjs`，198 passed、0 skipped，82.46 秒；退出码 0。
- 前端 `npm run type-check`、修改文件的只读 ESLint／Oxlint、`npm run build` 均退出码 0；lint 为 0 错误、0 警告。生产构建保留已有大于 500 KB 的 chunk 提示。
- TDD：生产接口未实现时，ORM／迁移两条 HTTP 测试因 404 而失败，接口实现后通过；生产管理组件因缺失操作入口先失败，之后模型库 20 项通过；非法类别／有效掩膜像元的 4 项红测证明旧代码错误命中 200，启用分块内容校验后完整资产矩阵 10 项通过。该次全量包含这些回归及额外身份／并发覆盖；无压缩资产补丁后的相关验证另列。
- 上述自动测试的容器运行边界受控；真实 GPU、真实页面及其资源清理由主代理另行验收记录。不将受控适配器运行结论表述为模型精度验证。

- 主代理在无压缩资产补丁前的代码上完成真实隔离 GPU/API 复核，退出码 0：v1 重复提交命中同一结果且无新增任务；v2 切为生产后生成新结果；仅在验收隔离环境将 v2 分类图的第一个有效像元临时改为 99，重复提交返回 PROCESSING，真实 GPU 重新推理后恢复合法类别。随后确认 v1 旧历史身份、面积、时间和网格不变，已下线模型退出选择器、直接请求被拒绝，被引用资产的模型删除返回 409。
- 主代理第一轮真实页面验收通过实际登录表单分别登录管理员与普通用户：管理员在版本弹窗完成生产切换、下线 v1 和下线 v2；下线 v1 不改变 v2 生产指针，下线 v2 后目录显示未设置生产版本／暂不可调用。普通用户版本弹窗没有生产管理按钮或管理员诊断；下线 v1 后，原历史仍显示原版本、分类图和六类各 106.9627 公顷。
- 真实 GPU 验收使用六类／nodata 的合成适配器，证明容器、GPU、生产切换、资产修复、结果与历史链路，不代表真实模型精度。这轮验收当时尚待资源清理核对；最终清理结果见下方补充记录。

- Spec 定向审查发现并修复无压缩 TIFF 的 `compression=None` 路径：修复前，分类图／有效掩膜 × ORM／迁移的 4 项真实 HTTP 红测均返回 500（预期 202），原因是压缩属性直接访问 `.name`。共享存储校验改为直接比较 `Compression.deflate` 枚举，并直接输出压缩值作为诊断；无压缩资产按不完整输出重新排队，没有扩大异常捕获。
- 补丁后相关组合回归：`scripts/verify_torch_free_backend.py tests/inference/test_inference_worker.py tests/test_classification_storage.py tests/identification/test_classification_result_invalidation.py tests/identification/test_identification_results_router.py tests/identification/test_identification_results_postgres_integration.py tests/inference/test_inference_output_spatial.py tests/test_classification_area.py tests/test_classification_generation.py -q -ra`，193 passed、0 skipped，68.83 秒，退出码 0；其中完整资产 HTTP 矩阵为 14 项，覆盖重新排队及 Worker 修复成功。无 Torch 应用启动／关闭、隔离 PostgreSQL/PostGIS 及本次测试库删除通过。日志保留在 `.tmp/ticket62-checks/backend-compression-regression.log`。
- 无压缩资产补丁后未重复无关全量；上列 543 项后端全量为该补丁前执行。主代理后续 GPU／清理和前端关闭守卫验证另列，自动测试库与页面／GPU 隔离验收环境分别核对。

- 主代理在压缩枚举最小修复后使用全新隔离库，分别将 `classes.tif`、`valid_mask.tif` 改为无压缩 TIFF，保持合法内容和网格；真实 HTTP 均返回 202 重新排队，真实 GPU Worker 恢复 deflate 输出，随后重复 POST 均返回 200 复用。报告保留在 `.tmp/issue62-root-smoke/compression-report.json`。这轮发生在后续前端关闭守卫补丁前，后端代码此后未改。
- 主代理全部隔离环境的 stop/check 已通过：数据库、资产、凭据、容器及工作目录无残留，8162／5182 无监听，临时 Vite 配置已删除。手动样例已准备于 `.tmp/ticket62-examples/`，包含 `success-v1.zip`、`success-v2.zip`、预留恢复用 `success-v3.zip` 和 `area-nine.tif`。
- Spec 后续发现前端在生产切换请求尚未完成时关闭弹窗，会使完成后的目录刷新丢失。延迟响应真实 Vue 组件的成功／失败两个场景先复现弹窗在请求中被关闭；最小补丁只在现有 `ModelVersionsDialog.vue` 添加 ElDialog 关闭属性及回调守卫，在请求中阻止所有关闭入口，成功或失败后恢复。没有改动请求生命周期或新增架构层。
- 关闭守卫补丁后：`node --test tests/modelCatalogPage.test.mjs`，22 passed、0 skipped，0.56 秒；验证在途关闭守卫、成功后目录实际显示 v2、失败后恢复关闭，以及既有模型库行为。`npm run type-check`、修改文件只读 ESLint／Oxlint、`npm run build` 均退出码 0；lint 为 0 错误、0 警告，构建仅有既有大 chunk 提示。未重复前端全量、后端或 GPU 验收；相关旧结果的执行时点如上所列。

## 用户手动验收结论

2026-10-27，用户在日常环境完成 #62 页面验收：v1 重复识别保留原历史及完成时间；切换 v2 后生成新版结果；下线旧版后原分类图与面积仍可读取；删除被历史引用的模型被拒绝；下线当前生产版本后模型退出选择器，两条历史的分类图与面积均保留。结合自动回归、真实 GPU 验证及 Standards／Spec 复审（两个发现已修复，未解决项为 0），本票验收通过。

手动上传影像时曾出现经过环境代理的 GeoServer ReadError，用户关闭代理后上传成功。本次未修改上传或代理代码；此操作仅记录为环境规避方式，不宣称已完成代理故障的永久修复。验收使用合成模型，不代表真实分类精度。
