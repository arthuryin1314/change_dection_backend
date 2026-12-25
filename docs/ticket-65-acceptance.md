# 前端仓库 #65（D3）分类对比查询只读，重启可接续编排

[工单 #65](https://github.com/arthuryin1314/change_detection/issues/65) 对应 [Spec #57](https://github.com/arthuryin1314/change_detection/issues/57) 第 10、11 项。两仓分支均为 `fix/65-classification-task-recovery`。前端从 `f4bf555` 到 `b07fa94`，后端从 `b4f95495` 到 `6a4d2be8`。文末保留后端同号模型接入工单的原记录。

## 员工查看地物分类对比进度

员工选择两期影像和共用模型，点击“开始检测”。回执未到时请保留本页，可点“立即查询”。受理后可以离开本页，完成后在“变化历史”查看结果。浏览器查询遇到暂时错误时，页面保留最近可信的阶段、两期进度和服务端更新时间。已受理任务按 2、4、8、16、30 秒间隔重查，达到上限后每 30 秒重查。新的有效响应恢复正常查询频率。

| 操作 | 契约与核对方法 |
| --- | --- |
| 查询本人原编号 | `GET /api/change-results/{request_id}` 在进行中返回 HTTP 202，`status=PROCESSING`。保留 `phase`、`periods` 和 `heartbeat_at`。新增布尔值 `checking` 表示后台正在核对。查询不写状态，不重新排队。 |
| 暂时无法核实 | 显示“正在核对任务状态”和“立即查询”。按原编号查询。延迟到达的旧响应不能使已确认的结果退回处理中。 |
| 任务未失败就请求重试 | `POST /api/change-results/{request_id}/retry` 使用新的提交编号，原任务仍在进行时返回 HTTP 409 和 `CHANGE_RESULT_NOT_RETRYABLE`。 |
| 执行失败 | 核对失败响应的提交编号。只有原任务确认失败且允许重试，页面才提供“重试任务”。查询错误不触发任务失败通知。 |

[D1 提交核对](ticket-63-acceptance.md) 的前端 `046f0b8`、后端 `e0f6f8b2` 都在本次基线历史中。原编号重放、明确未受理时的同号补交、已删除标记仍按 D1 处理。[D2 成果复用](ticket-64-acceptance.md) 的单期记录与共享作业关联继续适用。

## 后台核对与接续

服务启动时核对所有处理中的对比，覆盖提交已持久化但尚未调度的空档。运行中每 30 秒查找至少 120 秒没有更新的任务。已有本地编排继续跟踪，缺少编排的原任务按账号、处理状态、原执行归属和原更新时间有条件接管。正常关闭保留未完成记录。

核对时使用原两期识别记录、输入身份、作业所有者、模型版本、Worker、容器和 GPU 分配。识别作业不由对比服务重新入队。已有单期成果核实后继续使用。转移图目录已写完但数据库尚未确认时，用两期分类成果逐窗核对已有转移栅格，再核对预览图和图例，确认一致后关联原文件。本阶段矩阵只与最终结果一起入库，跨进程恢复时未持久化的矩阵仍须重新计算。

## 验收记录

### 真实页面与服务

Chrome 159 连接真实 FastAPI、临时 PostgreSQL/PostGIS 和独立 Worker。联调使用合成影像及可暂停的推理容器替身，正式包与真实 GPU 由后端全量检查另验。旧版在隔离库把心跳调早 125 秒，原本仍在排队的对比被一次查询写成失败，见[旧版记录](../evidence/ticket-65/live/baseline/browser.json)和[旧版页面](../evidence/ticket-65/live/baseline/queued-wrongly-failed.png)。

新版使用真实等待。参见[页面请求与数据库快照](../evidence/ticket-65/live/final/browser.json)、[Web 生命周期和扫描记录](../evidence/ticket-65/live/final/lifecycle.json)及[Worker 执行记录](../evidence/ticket-65/live/final/worker.json)。最终轮的 9 个后端源文件哈希与后端提交归档一致，前端入口与本次构建一致。页面未捕获异常为 0。隔离库、临时资产、凭据和监听端口已清理。

| 场景 | 实测结果 |
| --- | --- |
| 三页同时查，两项任务超 120 秒未更新 | [运行中](../evidence/ticket-65/live/final/running-after-120s.png)持续 126.384 秒，[排队中](../evidence/ticket-65/live/final/queued-after-120s.png)持续 124.929 秒。同步放行三个独立会话的 GET 与真实后台扫描，均返回 202。任务、作业与资源记录不变，提前重试返回 409。 |
| 执行归属暂时无法确认 | 在隔离库暂时移除运行作业的 Worker 标记。原任务返回 202 和 `checking=true`，[页面保留阶段和时间](../evidence/ticket-65/live/final/checking-preserves-progress.png)。还原原值后继续跟踪。 |
| 仅一个页面查询断网 | [原进度仍可见](../evidence/ticket-65/live/final/transport-error-keeps-progress.png)，连续两次自动重查实测间隔 2,009 和 4,006 毫秒。“立即查询”读取原编号，本次耗时 54 毫秒。 |
| 正常关闭 Web，Worker 继续执行 | 两次正常停启。第一轮两个原号均[取回原结果](../evidence/ticket-65/live/final/resumed-original-result.png)，四个原作业各执行一次。 |
| 受理事务完成、首次调度前退出 Web | 隔离进程强制退出码 73。重启后原结果 3 只启动一次编排。已有一期落盘后第二次正常停启，原文件修改时间不变，最终返回 200。 |
| 明确推理失败 | 返回 422 和 `IDENTIFICATION_EXECUTION_FAILED`，[页面显示失败期次、中文原因和重试按钮](../evidence/ticket-65/live/final/confirmed-failure-retry.png)。全轮共八个作业，各进入推理一次。 |

预检曾发现测试 Worker 未注册所需模型、过渡代码快照的制图接口不一致，以及同一浏览器上下文下只有两个请求赶上同步检查。修正验收环境、固定提交并改用独立浏览器会话后，完整复跑以上场景。表内数据只取最终轮。

### 项目检查与审查

- 前端 `npm run check` 通过，522 项测试通过，类型、oxlint、ESLint 和生产构建成功。Vite 有既有大分块提示。最终补充的核对回执缺失分期状态场景在全量测试读取相关文件后落盘，另复跑分类对比相关的 112 项，全部通过。
- 后端 `tests/change` 定向 180 项通过，无跳过。覆盖迁移和 ORM 建库，模拟数据库连接中断与连接池超时、文件写入期间取消、原文件已发布但数据库未确认、恢复与重试并发以及 GPU 分配暂时无法核实。没有数据库结构变更。
- 额外运行 mypy，基线 6 条诊断，当前仍有 5 条既有诊断，未通过。涉及两处 SQLAlchemy `rowcount`、两处 RGB 元组与一处 `ResultSourceSnapshot`。复测命令见下方。

```powershell
python -m mypy --explicit-package-bases --follow-imports=silent --ignore-missing-imports models/change_results.py crud/change/results.py crud/inference/jobs.py services/change/orchestration.py services/change/artifacts.py services/change/results.py services/change/recovery.py
```

按职责检查，前端会话管理查询、回执竞争和按账号恢复，组件展示进度并触发操作。后端查询服务只读，恢复服务核对原作业，编排服务管理运行、取消和接续，成果服务校验原文件，CRUD 负责执行归属的有条件更新。查询和恢复复用原提交与分类记录。保留现有入口，未新增状态表、数据库迁移、全局前端状态或 Worker 控制入口。

按工单检查，已修复迟到响应回退、核对时丢失上次进度、数据库暂时不可用被判失败，以及写入异常覆盖服务关闭信号。后端首次全量运行卡在成果登记中断测试，停止该轮 pytest 后由原脚本清理隔离库，修正取消处理和测试退出清理后重跑。首次结果不计入最终通过数。

### 后端全量核对

使用无 Torch 的 Web 环境（Python 3.11.17）、隔离 PostgreSQL/PostGIS、Docker 与 NVIDIA GeForce RTX 5060 Ti。在[正式归档清单](../evidence/spec-17/model-archive/releases.json)中按 `current=true` 定位 Xception、LCD-Net、HANet、Changer，四个 ZIP 的 SHA256 全部一致。按[分级检查](backend-checks.md)设置正式包路径、`WORKER_REAL_MODEL_PACKAGE`、`WORKER_GPU_BUILD_CONTEXT` 和 `RUN_CONTAINER_INTEGRATION=1`，运行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`。

单轮 1,193 项通过，零失败、零跳过。用例名与参数和本轮收集清单一一对应，含[分类对比 180 项](../evidence/ticket-65/change.txt)及[正式包和真实 GPU 53 项](../evidence/ticket-65/formal-and-gpu.txt)。后者按名称及参数逐项对照前次清单，包含正式包 4 项、模型 Worker 容器 21 项、正式包容器 8 项、推理容器 16 项、独立 Worker 正式包 4 项。无 Torch Web 启停、迁移及隔离库清理均通过，未遗留测试容器。

## 后续复验

当前验证条件为单 Web 进程和独立推理 Worker。进程内登记表用于判断本机是否已有编排，数据库有条件更新防止旧归属继续写入。#69 确定进程配置后，须在目标进程数下重复并发启动、扫描和手动重试，逐个记录编排实例、请求编号、结果编号、作业编号与文件写入次数，确认同一任务同时只有一个编排者。本次不代表多 Web 进程已经通过验证。

后端仓库内可先运行以下隔离测试，在迁移建库与 ORM 建库下复核原任务接续、已写文件关联和暂时无法核实执行资源。目标进程数的实测还需通过实际 Web 启动入口复验。

```powershell
python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/change/test_change_registry_workflow.py -k "restart or stale_progress" -v
```

#72 负责核对推理进程的实际存活情况。#92、#93 负责引入矩阵持久化后的恢复。#73 可沿用本次原编号查询和核对状态。统一消息接入后由 #67 联验最终消息去重。

---

# #65 DA-DLV3+ / U-Net / UNetFormer / TransUNet 模型包接入

四个模型各自登记为 `land-cover`、版本 `1.0.0`，均声明 `land-cover-6/v1`、RGB 三波段、六类双射映射和独立权重。适配器只接收 `rs_runner` 提供的 float32 NCHW 块概率输入；GeoTIFF 读取、原生网格、分块、融合、nodata 和整图输出仍由 runner 负责。

正式权重不进入 Git。在模型库 `公共工具/` 运行 `scripts/build_land_cover_package.py --model {da_dlv3,unet,unetformer,transunet} --weights <path>`，也可用对应的 `build_*_package.py`。构包前校验生产权重 SHA256，构包后再次核对 ZIP 中的权重。构包及输出归档见[模型开发和归档指引](agents/model-artifacts.md)。

本次本机执行：

- 四个正式包均构建并解析成功，唯一权重哈希分别为 `82fb5f88152243874749f94b115b023fc6fd9950567458fa659087c5f3e1ad56`、`99e5532d10117349d2a64f434549eb43ccb35db4bab57f31d0ebe49ff1919077`、`2dd82589848f87685dbd3bb9b6b482927254f153f61f652759b2c3d3c43904c3`、`741a5e8c0961033b1037a37e95dd3a8b1fde057477cc5ad79968cec33d6a49a5`。
- `pytest tests/test_land_cover_model_packages.py tests/inference/test_rs_runner.py tests/model/test_inference_catalog.py tests/model/test_model_worker_profiles.py -q -ra`：54 passed、6 skipped。4 个 adapter 数值用例因当前 Web 解释器无 Torch 跳过，2 个目录集成用例因无 PostgreSQL 跳过；这些跳过不计为通过。
- 前端 `npm run type-check`、`npx eslint src/views/identification tests/identificationPage.test.mjs --no-cache`、`node --test tests/identificationPage.test.mjs`（4 passed）和 `npm run build` 均通过。新增回归确认四个已完成 Worker 验证的地物模型会出现在地物识别选择器。

## 后续环境修正与容器验收（2026-11-17）

初始包的环境声明哈希未被批准的 `torch271-cu128` 镜像收录，导致 Worker 在加载模型前返回 `ENVIRONMENT_NOT_APPROVED`。四个包已统一到镜像中实际可用的 PyTorch 2.7.1/CUDA 12.8 与 torchvision 依赖身份 `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24`，并将该依赖身份加入 `model_worker/runtime-profiles.example.json`。TransUNet 的旧版配置对象和可选 scipy 路径改为包内兼容实现；UNetFormer 用 torchvision ResNet-18 特征骨干和包内注意力张量变换替代运行时 timm/einops 依赖。

重新构包输出位于 `.tmp/ticket65/`：`da_dlv3-approved.zip`、`unet-approved.zip`、`unetformer-approved.zip`、`transunet-approved.zip`，四个包的版本均为 `1.0.0`。此前数据库中的 DA-DLV3+ 失败版本已删除，因此该版本号可以重新上传。

在不可变镜像 `sha256:41aee04dd50c079d38ab47f5810b54919a8433990cb4817f50efe23ab536ace7`、GPU `RTX 5060 Ti` 上，四个真实权重均完成加载、前向推理和完整 `rs_runner` 容器契约验证；每个样例均返回 `valid_pixels=62`、`batches=1`。包解析与相关回归为 **58 passed、2 skipped**（仅隔离 PostgreSQL 用例跳过）。

管理员可将四个包分别上传为 `1.0.0`，并使用同一批准运行配置启动 Build Worker。

## 页面实测验收（用户，2026-11-17）

用户已在地物识别页面分别使用 DA-DLV3+、U-Net、UNetFormer 和 TransUNet 对影像执行识别，四次任务均成功完成并保存结果。页面结果列表显示四个模型对应的已保存结果，未再出现 `ENVIRONMENT_NOT_APPROVED`。
