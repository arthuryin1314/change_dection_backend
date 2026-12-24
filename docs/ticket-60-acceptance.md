# 前端仓库 #60 让错误说明原因和下一步

本节对应前端仓库的跨端工单 A3。后端仓库同号工单的推理 Worker、GPU 队列与地物识别验收保留在本文后半部分，原有[隔离环境启动步骤](#启动隔离环境和真实影像)仍可查阅。

## A3 最终验收（2026-12-23）

[前端工单 #60](https://github.com/arthuryin1314/change_detection/issues/60) 的四组验收场景均已覆盖。验收代码为前端 [798a9a6](https://github.com/arthuryin1314/change_detection/commit/798a9a6473d892c99a9c8dc8358cc3be6008953d) 和后端 [7309d2e0](https://github.com/arthuryin1314/change_dection_backend/commit/7309d2e02106e090834ad6c762b57c48579c4f39)。下方 139 组复核、首轮记录和同号后端工单均保留各自当时的版本、截图及测试范围。

按审阅清单核对了 18 组、976 条提示，前端 582 条，后端 394 条。已符合的提示沿用原文，同一业务的多个入口一并核对。数量包括动态提示、备用说明和接口响应。浏览器抽验重点操作，未逐一触发全部 976 条。

### 员工操作、响应与恢复

Chrome 连接本机前端生产构建、FastAPI 和一次性 PostgreSQL/PostGIS 数据库。使用合成账号和影像。下表注明实际响应与模拟故障，截图不含生产业务数据。

| 操作与触发条件 | 页面反馈 | 下一步与结果 |
| --- | --- | --- |
| 修改用户名重复或超长，接口返回字段错误 | 用户名处提示 1 次，保留输入 | 修改后可再次保存 |
| 隔离库拒绝一次资料保存，返回 500 | [表单内提示 1 次](../evidence/ticket-60/final/internal.png)，说明保存结果尚未确认，输入仍保留 | 可回到资料页核对。改用有效名称后保存返回 200 |
| 更换边界缺区域代码，返回 422。补齐后保存成功，浏览器丢弃回执 | 先定位到区域代码，断网后[在原窗口提示 1 次](../evidence/ticket-60/final/checksave.png)，资料和文件都在 | 点“查看影像列表”查到新名称，只保存一次 |
| 上传缺文件的模型包或校验说明文件，返回 422 | 缺件提示指明 environment.yml。第 963～976 条用 14 个 ZIP 逐项匹配接口和页面，每次[仅文件字段提示 1 次](../evidence/ticket-60/final/case972.png) | 名称保留，提示不遮挡操作。模拟追加版本时断网后可[查看版本状态](../evidence/ticket-60/final/checkmodel.png)，未重复上传 |
| 分类图文件被占用，地图和报告请求分别返回 409 | [变化前分类图](../evidence/ticket-60/final/busy.png)和[报告预览](../evidence/ticket-60/final/reportbusy.png)各在原位置提示 1 次，说明结果已保存 | 释放占用后分别重试，取得 PNG 和 PDF。实际接口返回 `auto_retry=false`，自动继续分支用模拟响应验证 |
| 分类对比返回 202，模拟丢失提交回执或中断后续查询 | 原位置分别显示[提交未确认](../evidence/ticket-60/final/receipt.png)或[已提交，进度暂停](../evidence/ticket-60/final/query.png)，无额外弹窗 | 点“继续查询”后沿用原编号找回面积矩阵，每种情况仅提交一次。明确执行失败的重试入口见首轮[失败状态](../evidence/ticket-60/failure.png) |
| 对 PDF 和 ZIP 分别模拟 502 英文网关页、200 空文件、错误 JSON、HTML、仅有文件头 | 10 种情况各提示 1 次，不生成错误下载或无效预览 | 恢复后核对 PDF、ZIP、图例、PNG、GeoTIFF、GeoPackage 和 Shapefile ZIP 七种下载的文件头。主动取消预览无报错 |

登录过期时只提示一次并返回登录页，见首轮[过期场景](../evidence/ticket-60/expiry.png)及本轮登录回归。工单第 4 项的通用故障文案按审阅清单第 854、888 条更新为“系统出现故障，请联系开发人员”。第 955～962 条按受控业务原因补充操作说明，接口保留 `trace_id` 供维护人员关联日志。第 037 条保留“如果该手机号已绑定并验证”，避免把统一的找回密码回执当作短信已发出的证明。

### 最终检查和补测

- 前端 `npm run check` 480 项通过，类型检查、Oxlint、ESLint 和生产构建通过。Vite 提示部分压缩产物超过 500 kB。
- 后端按用例去重共 1,143 项通过。首次在上述业务代码上运行隔离全套时，1,087 项通过、3 项测试断言失败、53 项按环境跳过。修正旧提示匹配和简化测试应用的响应字段断言后，完整复测相关两份文件，71 项全部通过，包含原 3 项。正式异常处理器另验重复版本的 409 响应。未改动业务代码。
- 53 项另在真实 GPU 和隔离库中串行补跑，按用例名和参数核对，33 项模型验收、20 项推理验收全部通过。两批均通过无 Torch Web 启停、迁移和清理检查。以上是分批验收结果，71 项复测与原套件重叠，只计入原先失败的 3 项。
- 使用 DeepLabV3+ Xception 1.0.0、LCD-Net 1.1.0、HANet 1.1.0 和 Changer 1.1.0。四个正式包的 SHA256 与[归档清单](../evidence/spec-17/model-archive/releases.json)一致。模型验收包含 4 项包内容及权重、21 项构建及异常清理、8 项正式包的目录与版本隔离。推理验收包含 16 项 GPU 推理、4 项独立 Worker 正式模型流程。

浏览器验收与真实 GPU 测试分开执行，未发送真实短信，未进行生产部署或公司多机验收。后续新增的服务信号和任务页按工单约定由 #72、#73、#83、#84、#85 补验，下载授权归 #90，#110 复查。

## 139 组提示复核（2026-12-23）

本轮接续 A3 首轮验收。前端版本 `535c62bbdb34de809c723d6e3a478a19a5b65ed6`，后端版本 `0a8ec2119bc02ec580eb90f07c0710723862bf0c`。下表记录本轮页面和操作，后面的首轮记录保留当时的提示与截图。

按原清单核对了 139 组提示的源码和调用位置，其中 89 组原文来自前端，50 组来自接口。按业务分为账号与通用请求 18 组、影像与地物识别 27 组、分类对比与面积统计 37 组、二值检测与历史和下载 27 组、模型仓库 30 组。后端在相应业务中判断原因和结果状态，前端按当前页面提供核对、查询或重试入口。内部诊断和员工能看到的说明分开处理。没有批量改写数据库内的历史消息。

### 本轮浏览器抽验

Chrome 访问本机前端生产构建，连接 FastAPI 与一次性 PostgreSQL/PostGIS 数据库。使用合成影像、样例账号、测试推理服务和测试模型包。下表区分服务实际响应与浏览器模拟故障。

| 员工操作 | 触发方式与核对结果 |
| --- | --- |
| 查看变化前分类图 | 另一个进程占用分类图，接口返回 409。页面只在该图旁提示[识别结果已保存，请稍后重试变化前分类](../evidence/ticket-60/wording/busy.png)。释放文件后点对应按钮，返回 200 和 PNG。 |
| 打开报告 | 同样占用分类图，报告接口返回 409。预览区说明[检测结果已保存，报告还没生成](../evidence/ticket-60/wording/reportbusy.png)。释放后在预览内点“重试”，返回 200 和 PDF，预览恢复。 |
| 编辑影像 | 给缺区域代码的记录更换边界，接口返回 422，提示出现在[区域代码输入框下方](../evidence/ticket-60/wording/region.png)。补齐后服务已保存，浏览器模拟丢失成功响应。点[查看影像列表](../evidence/ticket-60/wording/checked.png)能在原窗口看到新名称，所选文件保留，没有重复保存。 |
| 提交分类对比 | 服务返回 202 后，分别模拟丢失提交响应和中断进度查询。两次都能点[继续查询](../evidence/ticket-60/wording/receipt.png)看到面积表。每次只提交一次，后续查询沿用原编号。二值检测仍需先到“变化历史”核对。 |
| 管理账号与历史记录 | [授予权限](../evidence/ticket-60/wording/admin.png)写明目标用户。[删除预览](../evidence/ticket-60/wording/history.png)列出可删条数，取消后记录仍在。模拟查看历史原图返回 500 时只提示[原图打不开](../evidence/ticket-60/wording/origin.png)。 |
| 上传模型 | 不完整的包、[运行说明有误](../evidence/ticket-60/wording/invalidmanifest.png)及压缩比超限分别提示如何修正。合规样例包接收后可查看构建状态。另一次模拟上传中断，在原窗口[查看版本状态](../evidence/ticket-60/wording/checkedmodel.png)，仍保留选中的文件，未再次上传。 |
| 预览与下载 | 对 PDF 和 ZIP 分别模拟 502、空文件、错误 JSON、网页及只有文件头的内容。10 种情况都只有一处提示，未下载错误文件或显示无效预览。[报告预览可点击重试](../evidence/ticket-60/wording/pdfgateway.png)。正常的 PDF、结果 ZIP、图例、PNG、GeoTIFF、GeoPackage 和 Shapefile ZIP 均完成下载并检查文件头。关闭预览取消请求无报错。 |

### 本轮自动检查与范围

- 前端 `npm run check` 476 项通过，0 项失败或跳过。类型检查、Oxlint、ESLint 和生产构建通过。Vite 提示部分产物在代码精简后仍超过 500 kB。
- 后端 `python scripts/verify_torch_free_backend.py` 全套 1,080 项通过，53 项因需要真实 GPU 容器或正式模型包跳过。无 Torch 的 Web 服务启停、迁移和隔离库清理通过。全套启动后补充的两类上传冲突由影像接口组覆盖，47 项通过。另有识别、分类对比、矢量导出等相关测试 111 项通过。各批次有重叠。
- 三批浏览器验收服务均已停止，隔离库和临时业务资产的清理核验通过。抽验不覆盖全部 139 组的浏览器触发，也未使用生产数据、真实短信或实际 GPU 推理。

## A3 首轮记录（修改前的验收版本）

2026-12-23 在本机完成 [A3](https://github.com/arthuryin1314/change_detection/issues/60) 的跨入口验收。两仓使用 `feature/60-unified-error-handling`。前端从 `b526793` 更新至 `29060d790087566279f20655dffc6aea5309b675`，后端从 `1a944e0a` 更新至 `2a676b6b09b65a5f70bf081f0047885ceb25cdca`。验收文档与截图另行提交。

## 业务和接口约定

- 账号、影像、模型、识别和变化检测各自判断资料是否有效、操作是否已受理、结果是否保留。接口沿用 HTTP 状态和 `{code, message, data}`。在已知时提供 `error_code`、`field`、`missing_items`、`status`、`request_id`、`retryable`、`auto_retry`、`actions`。例如分类图占用时返回 409、`RESOURCE_BUSY`、`SUCCEEDED` 和 `auto_retry=false`，表示制作已成功，当前读取需要手动重试。
- 通用异常处理记录诊断、请求方法、路径和操作关联。内部错误响应给出 `trace_id`，保留业务已知状态。需要重新获取验证码的账号接口兼容既有 `reapply`。员工只看到中文原因和下一步。
- 前端请求层区分普通请求、上传、地图、预览和下载，处理取消、会话过期和文件校验。由页面处理的请求关闭全局报错。业务页面决定提示位置、保留的输入、查询和重试动作。仅在确认任务失败后给出失败操作。文件按预期格式检查，PDF、PNG 和 ZIP 还检查结束标记。该检查用于拦截明显错误和截断，不能替代完整文件解析。

## 浏览器验收

Chrome 访问 Vite 生产构建预览，连接真实 FastAPI 和一次性 PostgreSQL/PostGIS 数据库。使用两个样例账号、合成影像和测试推理服务。下表标注了特意在浏览器或隔离库注入的故障。次数按每次员工操作计算，状态区内的进度和下一步合计为一处。链接指向[脱敏截图](../evidence/ticket-60/)。

| 操作与响应 | 实见次数与内容 | 后续结果 |
| --- | --- | --- |
| 修改资料，用户名重复，409，`DATA_CONFLICT` | 1 处，[用户名已存在，请换一个用户名](../evidence/ticket-60/duplicate.png) | 原输入保留，能继续编辑 |
| 用户名输入 51 个字，422，`field=username` | 1 处，[请填写不超过 50 个字符](../evidence/ticket-60/longname.png) | 字段保留原文 |
| 隔离库触发器拒绝一次保存，500，`INTERNAL_ERROR` | 1 处，[服务器出现问题，请联系开发人员。你填写的内容仍在本页](../evidence/ticket-60/internal.png) | 改为可用名称后保存返回 200，弹窗关闭 |
| 上传缺少环境文件的 ZIP，422，`MODEL_PACKAGE_MISSING_ITEMS` | 1 处，[指出缺少 environment.yml，并说明重新打包步骤](../evidence/ticket-60/model.png) | 名称与选择仍可见，错误紧贴文件且不遮挡说明 |
| 浏览器中断影像分块请求，合计尝试 3 次 | 1 处，[上传中断，保留资料和文件，恢复后点“确认”](../evidence/ticket-60/upload.png) | 上传中状态结束，按钮恢复，恢复网络后同一表单可继续提交 |
| 上一行恢复后提交的样例 TIFF 内容损坏，422，`field=imageFile` | 1 处，[影像文件无法打开，请重新导出 GeoTIFF 后上传](../evidence/ticket-60/invalidtif.png) | 错误定位到遥感影像，其他字段和边界文件保留 |
| 另一进程持有分类图读取所需的锁，打开变化前分类图，409 | 1 处，[变化前分类图正在使用中，结果已保留。请稍后手动重试](../evidence/ticket-60/busy.png) | 释放锁后点“重试变化前分类”，返回 200 PNG，提示消失 |
| 分类对比 POST 实际返回 202，浏览器丢弃回执并断开首次核对请求 | 1 处，[正在确认是否提交成功，保留原编号](../evidence/ticket-60/receipt.png)，0 次额外弹窗 | 点“继续查询”找回矩阵，合计 1 次提交、2 次原编号查询 |
| 分类对比收到 202 后连续中断 4 次查询 | 1 处，[暂时无法获取最新进度，任务已提交](../evidence/ticket-60/query.png)，原位置更新，0 次额外弹窗 | 恢复后点“继续查询”找回矩阵，合计 1 次提交、5 次原编号查询 |
| 已受理后注入 500，含原编号、`FAILED` 和 `retryable=true` | 1 处，[失败原因和重试说明](../evidence/ticket-60/failure.png)，两期卡片不重复报错 | “重试任务”可见。该次只验失败展示，未对模拟失败发起真实重试 |
| 注入打包失败 500，`status=SUCCEEDED` | 1 处，[结果已保存，本次文件未下载](../evidence/ticket-60/packaging.png) | 恢复接口后下载 ZIP 成功 |
| 另一会话退出，原页再下载，401 | 1 次，[登录已过期，请重新登录](../evidence/ticket-60/expiry.png) | 返回登录页 |
| 主动关闭正在读取的报告预览，再中断延迟请求 | 0 次错误 | 对话框关闭，无断网提示 |

关闭调试后核对过资料保存失败的响应与服务日志。两端的 `trace_id` 均为 `3a4cf68181a04163a6d8a8c097ca31b8`，对应 `PUT /api/users/updateInfo`。技术异常保留在服务日志，仓库不收录原始请求、凭据或异常堆栈。

### 报告预览和打包下载

在历史结果页分别拦截 PDF 预览与 ZIP 下载。下表每格均只出现一次行内提示。十次操作合计零次下载，失败预览未创建 PDF 内嵌页面。

| 注入的原始响应 | PDF 预览 | ZIP 下载 |
| --- | --- | --- |
| 502 英文网关 HTML | [稍后重新打开](../evidence/ticket-60/pdfgateway.png) | [稍后重新下载](../evidence/ticket-60/zipgateway.png) |
| 200，零字节 | [没有收到文件](../evidence/ticket-60/pdfempty.png) | [没有收到文件](../evidence/ticket-60/zipempty.png) |
| 200，二进制类型内实际为业务错误 JSON | [所需文件缺失，请重新生成](../evidence/ticket-60/pdfjson.png) | [所需文件缺失，请重新生成](../evidence/ticket-60/zipjson.png) |
| 200，二进制类型内实际为英文 HTML | [稍后重新打开](../evidence/ticket-60/pdfhtml.png) | [稍后重新下载](../evidence/ticket-60/ziphtml.png) |
| 200，仅有格式签名 | [文件无法打开](../evidence/ticket-60/pdfshort.png) | [文件无法打开](../evidence/ticket-60/zipshort.png) |

恢复实际接口后，PDF 可以预览和下载，读取到 5 页。结果 ZIP 的 CRC 校验通过，内含的 GeoTIFF、PNG 和图例与单独下载的三个文件逐字节相同。两张栅格均可读取为 64 × 64，图例含分类和转移项。GeoPackage 可读取 16 条要素，Shapefile ZIP 校验通过并含 shp、shx、dbf、prj、cpg 五件。

## 自动检查与边界

| 检查 | 最终结果 |
| --- | --- |
| 前端 `npm run check` | 460 项通过，0 项失败或跳过。类型检查、Oxlint、ESLint 和生产构建通过。Vite 提示部分产物超过 500 kB。 |
| 后端 `python scripts/verify_torch_free_backend.py` | 1,075 项通过，0 项失败，53 项按环境跳过。隔离建库、无 Torch Web 启停、迁移和清理通过。49 项需要启用真实 GPU 或容器，4 项需要另行提供正式模型 ZIP。 |

前端回归包含 `tests/auth/authExpiry.test.mjs`、`tests/change/changeSession.test.mjs` 和各业务页面测试，覆盖查询超时、旧响应、主动取消及文件校验。后端回归包含 `tests/utils/test_web_errors.py`、`tests/image/test_images_router.py`、`tests/model/test_upload_validation.py` 和业务接口及数据库测试。浏览器验收服务均已停止，五个运行目录通过 `python -m tests.benchmark.server check` 的隔离库和资产清理核验。

本次没有修改数据库结构、补交协议或下载授权。未做真实 GPU 推理、外部地图服务故障注入、公司多机验收或性能测试。新增等待和存活信号由 #72、#73 补验，任务恢复由 #83、#84、#85 补验，授权下载由 #90 承接，#110 复查。

---

# #60 推理 Worker、GPU 队列与地物识别验收

地物识别现在按逻辑模型解析当前生产版本，Web 只写入任务队列，独立推理 Worker 执行已批准镜像。目录和结果状态沿用现有接口；结果为 `PROCESSING/SUCCEEDED/FAILED`，`task_status` 进一步区分 `QUEUED/RUNNING/SUCCEEDED/FAILED/TIMEOUT`，`failure` 提供结构化错误码及公开原因。

首次部署需应用 `migrations/013_inference_jobs.sql`；全新数据库也可由现有应用启动的 ORM 建表创建相同队列约束。Web 和两种 Worker 使用同一数据库、私有模型资产目录和分类结果目录。每个推理 Worker 进程一次处理一个任务，多 GPU 并行需启动多个进程，所有进程使用相同工作目录；构建与推理共同按 GPU UUID 持有 PostgreSQL 锁，未清理的持久任务占用也会阻止该卡复用。

沿用部署者的 `timeout_seconds`、CPU/内存/GPU/PID 限制及禁网策略。业务掩膜输出按实际像素数限制文件大小，同时受 `max_output_mb` 部署上限约束（默认 4096 MiB）；基础验证仍保持 16 MiB 小样例限制。`/segment` 使用同一完整推理任务并渲染请求视口，同步等待最多 125 秒；大图及长队列宜使用异步完整结果接口。

下面复用一次性 PostgreSQL/PostGIS、真实登录和资产清理入口，不向 `.env` 指向的业务库登记模型或影像。不要输出或复制 `worker.env` 内容；其中包含本次隔离数据库连接信息，正常退出会删除。

## 启动隔离环境和真实影像

本机已准备两幅 512×512、三波段 uint8、`EPSG:32651` 的 GeoTIFF：

- `E:/change_detection/change_detection_backend/.tmp/ticket60-manual-inputs/tongzhou-rgb-a.tif`
- `E:/change_detection/change_detection_backend/.tmp/ticket60-manual-inputs/tongzhou-rgb-b.tif`

它们供运行链路验收，不是精度基准。可以将下方任意 `--image` 换成自有三波段 uint8 GeoTIFF 的绝对路径，也可以重复增加 `--image`。入口会检查格式和 CRS，复制到隔离临时目录，计算 EPSG:4326 bbox，并分别为管理员和普通用户登记各自的影像记录。原文件不改动，不调用 GeoServer 发布；因此识别前地图没有这些影像的 WMS 底图，成功后的分类结果仍可显示。

终端 A：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$env:PYTHONUTF8 = '1'
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket60-live --port 8160 `
  --image E:/change_detection/change_detection_backend/.tmp/ticket60-manual-inputs/tongzhou-rgb-a.tif `
  --image E:/change_detection/change_detection_backend/.tmp/ticket60-manual-inputs/tongzhou-rgb-b.tif serve
```

出现“已为两个验收角色登记”后再打开页面。影像 ID、所属测试角色和 bbox 写入 `.tmp/ticket60-live/state.json`，不固化数据库 ID。`worker.env` 为 Web 和两个 Worker 提供相同的绝对模型资产、分类结果、快照与结果目录。旧 #58/#59 不带 `--image` 的命令仍可用。

终端 B 启动指向隔离后端的前端：

```powershell
cd E:/change_detection/change_detection
New-Item -ItemType Directory -Force .tmp | Out-Null
@'
import base from '../vite.config'
const proxy = Object.fromEntries(Object.entries(base.server.proxy).map(([path, settings]) => [
  path, path.startsWith('/api') || path.startsWith('^/api')
    ? { ...settings, target: 'http://127.0.0.1:8160' } : settings,
]))
export default { ...base, server: { ...base.server, host: '127.0.0.1', port: 5180, strictPort: true, proxy } }
'@ | Set-Content -Encoding utf8 .tmp/ticket60-vite.config.mts
npm run dev -- --config .tmp/ticket60-vite.config.mts
```

使用 [#59 的隔离测试账号](ticket-59-acceptance.md#亲手上传并验收隔离环境)登录。管理员和普通用户分别为 `13900000058`、`13900000059`；仅用于本地隔离验收，不是业务账号。实际通过页面登录表单，不以直接写浏览器 token 代替登录。

## 登记生产模型

1. 管理员打开 `http://127.0.0.1:5180/modelDatabase`，上传 `E:/change_detection/change_detection_backend/.tmp/ticket59/deeplab-xception-1.0.0.zip`，名称可填“DeepLabV3+（Xception）”。正式包的重建和批准镜像要求见 [#59](ticket-59-acceptance.md)。
2. 终端 C 只启动构建 Worker，先不启动推理 Worker：

   ```powershell
   cd E:/change_detection/change_detection_backend
   $py = 'E:/anaconda3/envs/change-detection-web/python.exe'
   & $py -m model_worker --env-file .tmp/ticket60-live/worker.env `
     --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket60-live/build-jobs --once
   ```

3. 通过页面确认版本为“技术可用”“当前生产版本”，目录业务能力为“可用于地物识别”。`--once` 退出不等于验证通过，页面和诊断才是依据。重新进入 `/changeDetection/identification`，模型选择器应出现该逻辑模型；模型包通过验证后无需改前端代码或手动登记业务白名单。
4. 如需变化检测反例，可使用 `tests/acceptance/make_worker_examples.py --output .tmp/ticket60-examples` 生成 `paired-v1.zip`，在同一隔离库上传并用上面的构建 Worker 验证。该模型可以出现在模型库，始终不应出现在地物识别选择器。它是合成适配器反例，不是真实变化检测业务模型。

## 排队、单卡串行与真实识别

1. 通过真实登录表单切换到普通用户 `13900000059`，在两个浏览器标签页打开 `/changeDetection/identification`，分别选择该用户的 `tongzhou-rgb-a`、`tongzhou-rgb-b` 和同一地物逻辑模型，点击“地物识别”。此阶段保留管理员自己的 A/B 影像尚未推理，供后续预览与失败验收。推理 Worker 尚未启动时，两者都应显示“正在排队等待 GPU”，按钮加载且不可重复提交。网络响应包含 `status: PROCESSING`、`task_status: QUEUED`。
2. 终端 D 启动推理 Worker：

   ```powershell
   cd E:/change_detection/change_detection_backend
   $py = 'E:/anaconda3/envs/change-detection-web/python.exe'
   & $py -m inference_worker --env-file .tmp/ticket60-live/worker.env `
     --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket60-live/inference-jobs
   ```

3. 两个任务依次从 `QUEUED` 进入 `RUNNING`，最终 `SUCCEEDED`，页面自动显示分类覆盖层。单 GPU 上任一时刻只能运行一个任务；只观察一个 Worker 本身串行不足以证明跨 Worker 排他，可在第二个终端启动相同命令，共享同一数据库及 work-dir，再观察两任务仍不同时占用同一 GPU。
4. 在任务执行期间，用另一个后端终端观察 `docker ps --filter label=rs.model-inference=true --format '{{.Names}}'`。单卡上运行容器数最多为一；运行结束后 `docker ps -a --filter label=rs.model-inference=true` 中不应残留本次容器。任务太快时人工轮询可能错过中间状态，不能据此认定没有运行；自动并发测试提供稳定的竞争验证。
5. 任务结束后打开“识别历史”检查分类图和模型名称。成功结果必须有完整分类掩膜与有效像素掩膜；同一用户、同一影像内容、同一生产版本再次提交应复用结果，不再创建推理容器。GPU 单任务规则不意味着所有 GPU 全局串行；多卡可以各执行一个任务。

## `/segment` 真实预览入口

地物识别页面使用完整结果接口，另行覆盖同步预览 `/segment`。保持正常配置的推理 Worker 运行，用独立浏览器会话通过页面登录管理员 `13900000058`；管理员自己的影像 A 尚未执行过推理，与前面普通用户 A 的结果按用户隔离。在该页面开发者控制台执行下列代码，使用当前已登录会话的 token，不输出 token：

```javascript
await (async () => {
  const token = JSON.parse(localStorage.getItem('users')).token
  async function api(path, body) {
    const response = await fetch('/api' + path, {
      method: body === undefined ? 'GET' : 'POST',
      headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    const payload = await response.json()
    if (!response.ok) throw new Error(JSON.stringify(payload))
    return payload.data
  }
  const images = await api('/images?page=1&pageSize=100')
  const models = await api('/models/list?page=1&pageSize=100&business=land-cover')
  const image = images.items.find(item => item.image_name === 'tongzhou-rgb-a')
  const result = await api('/segment', {
    image_id: image.id, model_id: models.items[0].id,
    bbox: image.bbox.join(','), srs: 'EPSG:4326', width: 512, height: 512,
    classes: [1, 2, 3, 4, 5],
  })
  const preview = document.createElement('img')
  preview.src = result.image
  preview.alt = '真实 Worker 地物识别预览'
  document.body.append(preview)
})()
```

预期请求由新运行时排队，Worker 执行后返回 `data:image/png;base64,...`，不是模型权重路径或 Docker 输出。如果换成自有影像，请同步替换代码中的影像名称。若该用户已经完成相同识别，此入口可以复用完整结果，不能把这次缓存命中记为新增容器执行证据。停止 Worker 后对尚未成功的影像请求预览，超过同步等待上限应返回明确的推理服务不可用错误；异步完整任务仍可排队，不要求立即拒绝。

## 超时、无半成品和同资产重试

这一步使用管理员 `13900000058` 自己的影像 B，在其首次成功前执行。前面的普通用户 A/B 和管理员 A 可以已成功；用户隔离及 A/B 内容不同保证这些结果不会让本次请求命中成功缓存。若管理员 B 也已成功，重启全新隔离环境或增加一幅不同内容影像，不要删除业务结果以强造失败。

1. 停止所有正常配置的推理 Worker。基于部署者配置生成本次短超时配置，不修改批准镜像、模型包或全局配置：

   ```powershell
   cd E:/change_detection/change_detection_backend
   $profile = Get-Content model_worker/runtime-profiles.example.json -Raw | ConvertFrom-Json
   $profile.timeout_seconds = 1
   $profile | ConvertTo-Json -Depth 20 | Set-Content -Encoding utf8 .tmp/ticket60-live/timeout.json
   ```

2. 管理员页面选择其影像 B、同一逻辑模型，点击识别，再处理一个任务：

   ```powershell
   & $py -m inference_worker --env-file .tmp/ticket60-live/worker.env `
     --config .tmp/ticket60-live/timeout.json --work-dir .tmp/ticket60-live/inference-jobs --once
   ```

3. 预期 `status: FAILED`、`task_status: TIMEOUT`、`failure.code: TIMEOUT`，页面显示超时原因并停止加载，识别按钮可再次点击。工作目录应为空，无本次推理容器；失败结果不能进入成功历史或被当作可复用结果。检查分类结果目录时仅应有前面真正成功的结果，失败结果 ID 不能有可复用分类产物；路径在本次 `worker.env` 指向的隔离临时目录中，不向控制台输出整个文件。
4. 恢复正常配置的推理 Worker，直接在同一页面重新点击识别。保持逻辑模型、生产版本、影像内容不变，任务应重新排队并成功；失败产物没有被复用。不需要重新上传或修改正式模型包。

真实 OOM、非零退出、缺输出、越界类别、空间元数据错误和崩溃清理通过自动容器接缝验证；本节只手动强制超时，不声称页面手测覆盖了所有失败类型。

## 结束与清理

先停止所有持续 Worker，再恢复可能中断的任务，最后停止后端。必须在后端及 `worker.env` 仍存在时执行恢复：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
& $py -m inference_worker --env-file .tmp/ticket60-live/worker.env `
  --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket60-live/inference-jobs --recover-only
if ($LASTEXITCODE -ne 0) { throw '推理恢复失败，先处理残留' }
& $py -m model_worker --env-file .tmp/ticket60-live/worker.env `
  --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket60-live/build-jobs --recover-only
if ($LASTEXITCODE -ne 0) { throw '构建恢复失败，先处理残留' }
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket60-live stop
if ($LASTEXITCODE -ne 0) { throw '隔离服务停止失败' }
# 等终端 A 正常退出，再执行：
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket60-live check
if ($LASTEXITCODE -ne 0) { throw '隔离资源清理检查失败' }
```

`check` 检查一次性数据库已删除、临时影像/模型/结果目录不存在、Worker 环境文件不存在，并通过容器挂载路径仅核对本次 `jobs/build-jobs/inference-jobs` 所属容器及目录；不会停止或删除其他任务容器。若自定义了其他 work-dir，应另外检查该精确路径。旧状态文件没有工作目录字段时会明确提示仍需原文档的手工 Docker 检查。

停止终端 B 的 Vite，确认 `8160/5180` 无本次服务监听后，只删除 `E:/change_detection/change_detection/.tmp/ticket60-vite.config.mts`。可保留真实影像、正式包、`state.json` 和本次超时配置供复核；不递归删除其他任务的 `.tmp`。强制杀死进程可能跳过 finally，必须以 `check` 的实际结果判断清理，不把进程消失当作清理成功。

## 自动检查范围

复用无 Torch、一次性 PostgreSQL/PostGIS 的统一入口，显式启用真实容器；未启用导致的 skip 不算通过：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$env:PYTHONUTF8 = '1'
$env:RUN_CONTAINER_INTEGRATION = '1'
$env:WORKER_XCEPTION_PACKAGE = (Resolve-Path .tmp/ticket59/deeplab-xception-1.0.0.zip).Path
$env:WORKER_REAL_MODEL_PACKAGE = $env:WORKER_XCEPTION_PACKAGE
$env:WORKER_GPU_BUILD_CONTEXT = 'E:/change_detection/runtime-prep/ticket58-gpu'
& $py scripts/verify_torch_free_backend.py tests/model/test_inference_catalog.py tests/inference/test_inference_worker.py tests/inference/test_inference_containers.py -q
# 最终完整回归：
& $py scripts/verify_torch_free_backend.py
```

前端相关入口为 `node --test --test-concurrency=1 tests/identificationPage.test.mjs tests/identificationSession.test.mjs tests/imageCatalog.test.mjs`，保留真实业务组件，只替换网络、地图与 UI 适配边界。它验证目录筛选、排队提示与失败恢复，不能代替这里的真实登录、数据库、GPU 和容器验收。

真实模型在真实影像上成功只证明运行和空间输出契约，不证明六类精度、训练语义或校准质量。

## 本次已验证记录（2026-10-26）

主代理使用 `.tmp/ticket60-main-live` 的一次性数据库、真实登录、正式 Xception 包，以及管理员和普通用户各自的 A/B 临时影像完成以下验证，没有向业务库登记影像或模型，也没有发布 GeoServer 图层：

- 普通用户 A/B 先同时排队，再由两个独立 `python -m inference_worker` 进程竞争同一 GPU。两任务均成功，运行区间为 UTC `13:56:18.011022–13:56:33.456876` 和 `13:56:33.863230–13:56:46.821195`，完全不重叠；监控到的同时运行推理容器最多一个。原始状态和容器观测保存在 `.tmp/ticket60-main-live/parallel-evidence.json`。
- 普通用户页面的模型选择器仅显示可调用的 Xception，不显示已经 `AVAILABLE` 的 paired 合成变化检测模型。真实分类覆盖层可见，截图为 `.tmp/ticket60-main-live/identification-success-a.png`。无 WMS 的隔离影像也按其合法 bbox 定位，不依赖发布底图。
- 管理员 A 通过 `/segment` 创建全新任务，实际经过独立 CLI 和 GPU 执行，约 15.8 秒后返回 HTTP 200 与 PNG；这次是用户隔离后的新推理，不是普通用户 A 的缓存命中。
- 管理员 B 使用 1 秒时限触发真实 `TIMEOUT`。失败后最终结果目录不存在，Worker 临时作业目录为空，无本次推理容器；页面停止加载并恢复可重试。恢复正常配置后，同一 job/result 的同资产重试最终 `SUCCEEDED`、`failure: null`，页面出现“清除结果”和透明度控件，识别按钮可用；截图为 `.tmp/ticket60-main-live/timeout-retry-success.png`。

隔离后端正常退出且退出码为 0。`check` 确认一次性数据库、临时资产、Worker 凭据、工作目录和本次容器均已清理；`8160/5180` 无监听，构建和推理两个容器标签查询均为空，Vite 与验收浏览器已关闭。

上述独立 CLI 过程发现并修复了缺失 ORM 外键模型注册的问题。新增全新 Python 子进程 CLI 回归在修复前复现 `NoReferencedTableError`，修复后迁移/ORM 两路径的 `--once` 失败持久化与 `--recover-only` 恢复共四项通过；子进程确认未加载 Web 应用、Torch 或 TorchVision。

主代理最终执行默认覆盖全部 `tests` 的 `scripts/verify_torch_free_backend.py`，结果为 **514 passed、0 failed、0 skipped、418 warnings，耗时 518.93 秒（8 分 38 秒），进程退出 0**。该完整套件同时包含单元测试、受控运行时与真实 PostgreSQL 集成、独立 CLI，以及真实 GPU 容器验收；514 项不是全部真实 GPU 用例。运行时已设置 `RUN_CONTAINER_INTEGRATION=1`、`WORKER_GPU_BUILD_CONTEXT`、`WORKER_XCEPTION_PACKAGE` 和 `WORKER_REAL_MODEL_PACKAGE`，没有因缺少启用变量跳过容器或正式权重验证。无 Torch 的真实应用启动和关闭检查通过；一次性数据库 `torch_free_check_12ae271416f04ec59fab9857eadde209` 已删除。完整日志为 `.tmp/ticket60-main-final-suite.log`。

### 验证分层与检查时序

| 层次 | 已覆盖行为及边界 |
|---|---|
| 受控运行时 + 真实 PostgreSQL | 业务筛选、生产版本解析、排队与状态、同资产重试、输入变更、原子发布及恢复竞态；同时验证迁移和 ORM 两种建表路径。双 GPU 场景使用受控设备列表与真实数据库锁，证明每卡互斥和空闲卡分配，不声称使用了两张物理 GPU。 |
| 真实 GPU 容器与独立 CLI | 本机实际为单卡：双 CLI 竞争时每次仅一个任务占卡；真实容器执行非 root、禁网、只读挂载和资源限制断言，覆盖超时、OOM、非零退出、缺输出、类别越界、空间元数据不符六类失败。正式 Xception 同样通过独立子进程 CLI 执行业务推理。 |
| 真实页面与认证 | 管理员上传构建、普通用户选择与识别、变化检测模型过滤、结果叠加、同步预览、超时失败及同资产重试；使用隔离数据库和双角色影像，不以模拟 API 的组件测试代替该层验证。 |
| 前端组件与工程检查 | 真实业务组件保留，替换网络、地图和 UI 适配边界；目录分页、排队、失败恢复和无 WMS 定位由定点回归覆盖。 |

主代理前端全套首轮运行 192 项，其中 189 项通过、3 项受沙箱临时目录或 localhost 权限限制失败。随后在正常权限环境仅复跑其所属 `viteDependencies`、`viteProxy` 两文件，7 项全部通过，因而 192 项均有通过证据；这不是声称首轮全套一次通过。后续无 WMS 定位修复后，相关 48 项重新通过、0 跳过。

前端首轮实现后，`npm run type-check`、针对六个修改文件的 `npx eslint` 和 `npx oxlint`、`npm run build` 均退出 0；Oxlint 为 0 warning / 0 error，构建保留既有大 chunk 提示。最后一次无 WMS 代码改动后再次执行的检查为上述 48 项与 `npm run type-check`，均退出 0。ESLint、Oxlint 和构建的记录位于该改动之前，没有将其写成改动后的复跑证据；没有可核对的绝对执行时刻，按实际先后阶段记录。

### 最终审查

Standards 与 Spec 两轴审查均包含前后端两仓全部已跟踪和未跟踪交付文件。最终 Standards 为 0 阻断、0 硬标准违反；保留一条非阻断维护建议：`services/queued_inference.py` 反向依赖路由私有 `_row_is_reusable`，后续可将复用校验下沉到服务层。Spec 的未解决发现为 0；恢复扫描竞态、同内容重传后的影像路径、独立 CLI 元数据注册及无 WMS 定位均已修复并有回归或真实验收证据。

## 真实 CGCS2000 整图的空间元数据修复

后续使用真实 `2024_cut.tif` 时，模型已经完成 GPU 推理，但输出检查把合法结果判为 `SPATIAL_METADATA_MISMATCH`。最小复现证明 2024/2025 两份源影像的 GeoTIFF 元数据都存在同一路径：GDAL 写出掩膜时，将原来的 Easting/Northing 轴声明规范为 EPSG:4528 的 Northing/Easting，并将椭球反扁率 `298.257222101004` 规范为 `298.257222101`。输出尺寸与 affine transform 完全未变；在栅格使用的 x/y 顺序下，原点、中心、右下角的坐标变换差值均为 0，PROJ 报告的操作精度为 0。此前直接比较 CRS 对象，因这些表示差异错误拒绝结果。

修复抽取并复用现有栅格存储的 CRS 等价检查。无法直接识别为相同 CRS 时，必须使用无 ballpark 的转换、报告精度恰为 0、有限坐标，且三处栅格点保持原有 `1e-6` 像素的坐标恒等容差。不同 datum 即便使用近似 no-op 并原样返回坐标也会拒绝，例如精度为 1 米的 ETRS89/WGS84 转换。推理输出的 driver、尺寸、affine transform、波段数、dtype 和 nodata 继续精确匹配，没有增加自动重投影或放宽 transform 校验。

两个各 1445 字节的回归夹具保留原始 GeoKeys 和 transform，像素为合成的 9×7 数组，不包含用户原始影像。`tests/inference/test_inference_output_spatial.py` 实际经过 runner 写出与 Worker 校验，覆盖两种真实 CRS 表示及不同投影、单位、基准面、空间网格、输出类型和非有限坐标等拒绝路径。最终修复后的相关 CPU/真实隔离 PostgreSQL 回归为 **188 passed、0 skipped，45.04 秒**，无 Torch 应用启动和关闭通过，一次性数据库已删除。此前记录的 514 项全量运行发生在本次 CGCS 修复之前，不作为本次修复后的全量回归证据。

主代理另外核验业务 version 4 的真实 Xception 私有资产哈希，使用同一批准镜像和共享 GPU 锁，独立执行真实 **2024、2025 两幅整图**，不是前述 512 像素裁块：

| 整图 | 宽 × 高 | 有效像素 | 执行耗时 |
|---|---|---|---|
| 2024 | 21141 × 22649 | 478778720 | 190.578 秒 |
| 2025 | 26426 × 28311 | 748146472 | 298.11 秒 |

两份输出均为 EPSG:4528，通过真实容器 `runtime.validate`、`InferenceWorker._publish` 原子保存，以及按各自原始影像网格进行的完整存储校验，报告均为 `published_validation: passed`。两图 transform 均与原图精确匹配；2025 的非整数浮点像元尺寸也保持原值 `[0.7999999999998872, 0, 40591232.800000004, 0, -0.7999999999998947, 3565276.799999997]`。证据为 `.tmp/issue60-spatial-debug/full-2024-report.json`、`full-2025-report.json` 和 `full-images-verification.log`。验证脚本退出 0，临时容器和输出由 finally 清理；没有写入业务数据库、修改用户任务或停止 PyCharm 进程。

本次空间修复审查的 Standards 为 0 阻断；Spec 指出的 `accuracy > 0` 近似 no-op 误放行已收紧为 `accuracy == 0`，新增 ETRS89/WGS84 真实负例先复现再通过，最终未解决发现为 0。

已运行的 PyCharm Worker 不会因源码变更自动加载修复。业务任务应在相应推理 Worker 重启加载新代码后由用户重试；本次独立验证没有替用户重试业务任务，也没有修改其三进程配置或大图超时配置。

用户随后完成业务页面手动验收：`2024_cut`、`2025_cut` 均识别成功，两条历史结果也都能重新查看分类图。此项为用户实际操作确认，与前面的独立临时目录验证分别记录。
