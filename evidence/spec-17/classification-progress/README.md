# #49 地物分类对比两期进度

[后端 #49](https://github.com/arthuryin1314/change_detection/issues/49) 向 [前端 #32](https://github.com/arthuryin1314/change_detection/issues/32) 交付 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) T07 的两期进度扩展。沿用现有查询频率、结果身份和接口路径。

## 接口契约

| 方法与路径 | 请求 | 响应 |
| --- | --- | --- |
| POST `/api/change-results` | `request_id` 为 UUID，`before_image_id`、`after_image_id`、`model_id` 为正整数 | 202 表示受理或返回已绑定请求。相同请求号、相同输入重放时读取 `data.status`，可为 PROCESSING、SUCCEEDED 或 FAILED |
| GET `/api/change-results/{request_id}` | 当前账号的请求号 | 202 处理中，200 成功。明确失败使用原业务 HTTP 状态和错误详情。查不到或无权访问返回 404 |
| POST `/api/change-results/{request_id}/retry` | 路径为失败请求号，正文为新 UUID `request_id` | 202 受理重试或重放该重试。继续使用原影像内容和已绑定的模型版本 |

同一请求号绑定不同输入返回 409 `REQUEST_ID_CONFLICT`。不可重试时返回 409 `CHANGE_RESULT_NOT_RETRYABLE`。分类执行失败可返回 422 `IDENTIFICATION_EXECUTION_FAILED`，读取 `message`、`data.error_code`、`data.retryable` 和期次原因。POST 重放已失败结果时保留 `data.error_message` 和 `data.error_data`。请求超时或停止轮询不能认定后台作业超时。

### 每期进度

整体 `data.phase` 描述编排进展。两期可同时执行，任何一期都可能先完成。`ENSURING_BEFORE` 表示编排正在等前期，不能据此判断后期。两期就绪后沿用 `COMPUTING_MATRIX`、`GENERATING_ARTIFACTS` 和终态。短阶段可能在两次轮询之间完成。

`data.periods.before` 与 `data.periods.after` 分别表示变化前和变化后。以下字段适用于受理、查询进度及完成响应。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `status` | 必填字符串 | PENDING、PROCESSING、SUCCEEDED，表示分类结果状态 |
| `result_id`、`identity_sha256` | 可选字符串 | 分类就绪时的结果编号与身份。沿用原有语义 |
| `source` | 可选字符串 | CREATED 本次发起计算（含重新入队），WAITING 本次等待已有作业，REUSED 本次复用有效结果。每次请求分别保存，完成后不改写来源 |
| `task_status` | 可选字符串 | QUEUED、RUNNING、SUCCEEDED、FAILED、TIMEOUT，表示推理作业状态 |
| `execution_stage` | 可选字符串 | RUNNING 时 PREPARING 表示准备资源，INFERENCING 表示运行器已进入首批预测。缺失时只能确认作业运行中 |
| `failure` | 可选对象 | 失败码 `code` 及公开原因 `message`，均为字符串 |

Worker 在拷贝、校验、加载和准备首批输入后，由容器内运行器在首次调用 `predict` 的边界发出一次信号。该信号能确认已进入模型预测阶段，不能表示 GPU 利用率或完成百分比。旧任务缺少来源或执行阶段时，页面只展示已知信息。

## 部署与回退

新建库沿用 ORM 初始化。存量库先执行 [019](../../../migrations/019_inference_job_execution_stage.sql) 和 [020](../../../migrations/020_change_request_period_progress.sql)，再部署后端和推理 Worker。新增列允许为空，不回填猜测值，不重算历史结果。旧前端可继续读取原字段。

回退时先停止使用新字段的服务和 Worker，再按 [020](../../../migrations/rollback/020_change_request_period_progress.sql)、[019](../../../migrations/rollback/019_inference_job_execution_stage.sql) 逆序回退。移除列会丢失新增的来源和阶段记录。原请求绑定、结果和版本身份保留。

## 跨仓联调样例

[14 组脱敏响应](responses.json)取自实际请求，仅保留进度相关的 `data` 字段。外层 `scenario`、`method`、`path`、`http_status` 为验收记录。分类结果编号及内容摘要按相同值一致替换，样例未包含账号、凭据或文件路径。

- 相同输入的两次请求都绑定结果 1。首个请求记录 CREATED，第二个记录 WAITING。两次都完成后，分别重放和查询仍各自保留来源。第三次主动提交时，两期均为 REUSED。
- 后期先完成时，整体阶段为 ENSURING_BEFORE，前期作业为 RUNNING，执行阶段为 INFERENCING，后期已经 SUCCEEDED。轮询随后收到 COMPUTING_MATRIX。
- 换一幅后期影像，前期 REUSED，后期 CREATED。推理超时返回 422，重试成功后原请求 POST 仍返回 202 和 FAILED，原超时原因保留。
- 旧数据由隔离 PostgreSQL 回退再升级用例核对。例如旧成功记录的单期只含 `status`、`result_id`、`identity_sha256`，不添加来源。旧作业已知在运行但没有阶段的 HTTP 回归样例为 `{"status":"PROCESSING","task_status":"RUNNING"}`。

### 失败响应的读取方式

`failure` 为可选对象，包含字符串 `code` 和面向用户的 `message`。失败时读取 `task_status` 和 `failure`，不要只看兼容字段 `status`。GET 明确失败的 `data.periods` 和 POST 失败重放的 `data.error_data.periods` 中，失败期次附带公开 `reason`，`status` 可为 FAILED 或 TIMEOUT。POST 的 `data.periods` 仍沿用分类结果的三种状态。旧失败记录可能只有 `reason` 和 `status`。

## 验收记录

使用无 Torch Web 环境、一次性 PostgreSQL/PostGIS、真实 FastAPI 登录、前端现有 Vite 生产构建和 Chrome。通过 `python -m tests.acceptance.model_worker_acceptance` 登记三幅合成影像，上传既有受控 `success-v1.zip`。分别用 `python -m model_worker` 和 `python -m inference_worker` 的 `--once` 执行验证和推理。使用现有批准镜像和真实 GPU，验证范围为任务链路，未评价生产模型精度。

页面操作覆盖两期补算、刷新、交换前后期等待已有作业、准备资源、进入预测、后期先完成、计算矩阵、结果展示和双期复用。单补算场景将隔离推理时限设为 1 秒，页面保留前期已就绪并显示后期分类超时和公开原因。恢复原时限，点击重试后获得矩阵。分次联调分别捕获了“正在计算变化矩阵”和“正在生成结果文件”。两类 Worker 恢复检查及验收入口的 stop、check 均通过，数据库、凭据、临时资产、容器和工作目录已清理。

### 自动检查与回归

各项有重叠，不累计通过数。命令在后端根目录运行，数据库验证仅使用脚本创建并核实运行标记的一次性库。临时数据库由脚本在结束时删除。

| 命令或范围 | 结果 |
| --- | --- |
| `python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings` | 开发阶段 469 项通过，552 项依赖隔离库或可选环境而跳过 |
| 设置 `RUN_CONTAINER_INTEGRATION=1`，运行 `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/inference/test_inference_containers.py -k "success or timeout" -q --disable-warnings` | 4 项通过，覆盖真实 GPU 单期推理成功与超时，分别走迁移和 ORM 初始化 |
| `python -X utf8 scripts/verify_torch_free_backend.py tests -q --disable-warnings` | 审查修复前的完整回归 969 项通过，53 项跳过（49 项可选容器、4 项外部正式包）。无 Torch 启停、迁移、隔离库清理均通过 |
| 审查修复后，沿用上述脚本，指定 `--level daily tests/change` 和 `--level postgres tests/change/test_change_registry_workflow.py tests/change/test_change_results_postgres_integration.py` | 分类对比无库 75 项、PostgreSQL 40 项通过 |
| `--level postgres tests/history/test_history_deletion_postgres.py tests/inference/test_task_admission.py tests/history/test_unified_history_postgres.py` | 历史删除、引用保护、任务受理和统一历史 24 项通过 |
| [运行器](../../../tests/inference/test_rs_runner.py)与 [Worker](../../../tests/inference/test_inference_worker.py) | 首批预测只通知一次，未进入预测不通知。容器快速退出、过期执行者、终态清空、019 幂等升级与回退均有回归 |
| [分类对比](../../../tests/change/test_change_registry_workflow.py) | 覆盖并发请求绑定、共享作业、后期先完成、时限与重试、旧请求和 020 回退再升级。保留版本绑定、合并期间再次请求、删除及注销保护 |

过期处理曾在写入失败状态后再次更新进度，可能与相同输入的新请求互相等待。定点回归复现后，改为在同一次带心跳条件的更新中写入失败状态和两期快照。并发测试在测试事务内设置锁等待上限，避免回归时一直挂起。

### 审查后复验

- 进度查询和重放共用本次读到的请求绑定。新建请求使用插入时返回的绑定，避免再查一次来源。
- 已有成功对比时，在隔离目录中移开后期分类栅格，重新提交同一组输入。实际页面与接口显示前期复用、后期补算。暂停 Worker 时 GET 保持 202，未把旧矩阵的成功状态当成本次补算成功。超时后收到 422，重试成功才复用原对比编号。原来的成功请求和失败请求重放时均保留各自的状态。
- 多次浏览器验收使用独立的测试数据库。一次 Worker 没有领取作业，关闭测试浏览器 GPU 加速后沿用原任务继续验证，未降低 Worker 的显存要求。
- 本工单改动的 Python 文件均通过 Ruff 检查。对同一组 28 个后端源文件运行 mypy，诊断从基准版本 `6e461b52` 的 13 条降至 9 条，仍有既有类型问题。
