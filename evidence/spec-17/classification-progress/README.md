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

页面操作覆盖两期补算、刷新、交换前后期等待已有作业、准备资源、进入预测、后期先完成、计算矩阵、结果展示和双期复用。单补算场景将隔离推理时限设为 1 秒，页面保留前期已就绪并显示后期分类超时和公开原因。恢复原时限，点击重试后获得矩阵。文件生成阶段很短，本次页面轮询未单独捕获。两类 Worker 恢复检查及验收入口的 stop、check 均通过，数据库、凭据、临时资产、容器和工作目录已清理。
