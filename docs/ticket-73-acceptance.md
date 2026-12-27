# 前端工单 #73 · 个人任务与真实阶段进度

2026-12-27 在两个仓库的 `feature/73-task-and-notification-center` 分支验收。本文上半部分对应[前端 D9 工单](https://github.com/arthuryin1314/change_detection/issues/73)。下半部分保留后端同号工单的二值任务验收步骤。

## 版本与契约

| 仓库 | 起点 | 本轮代码 |
| --- | --- | --- |
| 前端 | `779933f2` | `5af2b768`（页面代码 `d38e1824`，随后两次只改测试） |
| 后端 | `ad4afc26` | `572708bb`（联调使用 `13cb313c`，随后补全两处类型声明） |

- 铃铛抽屉展示进行中的任务及消息。打开 `/tasks` 后，左侧按业务和状态找任务，右侧查看个人消息。列表使用业务图标和影像名，不为每一行下载原图。详情支持立即查询与返回原任务。
- `GET /api/tasks` 支持 `page`、`limit`（默认 20，最多 100）、`kind` 和 `status`。返回本页任务、符合条件的总数和本人进行中总数。`GET /api/tasks/{task_id}` 返回任务及历次尝试，另查失败任务原件和版本的可用性。管理员也只能查自己的任务。不可见的任务返回 404。
- 各业务负责受理和执行，个人任务登记业务编号及每次尝试。消息沿用原有收件箱。独立受理与登记在同一事务，最终结果和通知在同一事务。同一业务重放、合并等待、直接复用及内部补算不多发消息。两个独立受理的影像即使共用一个作业，也分别保留结果。历史成果删除后，原消息保留当时结果，点击时重新判断目标是否还存在。
- 查询复用 #72 的服务状态及队列顺序。任务活跃时前台约每 1.5 秒查询一次，后台标签及离线时暂停定时查询，恢复后重查。连续出错逐步放慢到 30 秒，保留上次进度。按账号、任务编号、查询快照时间和请求次序过滤旧响应。阶段进度没有虚构百分比。故障核对或失败时有记录才显示之前确认的阶段。

## 数据升级与存量核对

已有库上线前备份，暂停旧版 Web 和 Worker 写入，依次执行 `migrations/027_personal_tasks.sql`、`migrations/028_inference_progress_updated_at.sql`，再一起更新 Web 与 Worker。新库由 ORM 创建。回退时先停写，按 028、027 顺序执行 `migrations/rollback/` 下同名脚本并恢复对应旧版。027 回退会删除个人任务与尝试表，解除旧消息目标，保留业务记录及消息文字。重新回填只能利用仍存在的业务证据，需完整恢复新增尝试时应使用备份。

以只读一致性快照提取本机开发库的关联、状态和必要错误码，在一次性 PostGIS 库执行升级、重复升级、回退后重建。三轮均为 20 项，均未给存量补发消息。未在开发库执行迁移。详见 [存量分组和每轮回填](../evidence/ticket-73/d9/upgrade.json)。

| 来源 | 核对结果 |
| --- | --- |
| 单期识别 17 条 | 成功 16 条、失败 1 条。6 条成功记录被对比引用，只有 2 条能确认由对比内部创建。保留其余 15 条并标明关系待核实，含原失败。 |
| 二值检测 2 条 | 均为成功，保留 2 项。 |
| 分类对比 6 条 | 成功 3 条，另 3 条为合并占位。5 个提交编号指向 3 份结果，2 个为别名。无跨账号关联，未发现有明确重试指针的旧样本。 |

隔离回归另造带明确指针的对比重试链，分别覆盖旧版两期错误和分期进度快照。前期超时后重试成功，列表仍为同一项，详情可查之前的前期超时。无法从旧数据还原已覆盖的失败原因，不能靠同名或同内容合并。

## 两人整图报告对照

沿用 [A2 整图影像](ticket-59-acceptance.md) 和 [F1 的双账号报告采样](ticket-67-acceptance.md)。A2 没有个人任务接口，最接近的历史列表及任务进度在正常时的 P95 为 386、117 毫秒，生成报告时为 2002、1567 毫秒。这里把 1 秒拆为接口 600 毫秒和交互渲染 400 毫秒，给正常耗时较长的列表预留约 200 毫秒增量。另按每类操作独立核对重载 P95 增量不超过 200 毫秒。

甲用 2024、2025 两幅研究区整图生成分类报告。乙有 100 项排队任务，在本机回环地址以同一脚本先后各执行 20 轮，预热不计。按最近秩计算 HTTP P95，从请求发出计至读完并解析响应。表内时间均为毫秒。

| 查询 | 每次 SQL（含身份核验） | 常态 P95 | 报告期间 P95 | 增量 | 两组最大值 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 20 条 | 2 | 29.43 | 128.86 | +99.43 | 140.99 |
| 100 条 | 2 | 147.09 | 138.48 | −8.61 | 148.52 |
| 任务详情与进度 | 2 | 30.38 | 32.87 | +2.49 | 119.26 |

120 次均返回预期内容，任务查询本身每次 1 条 SQL。甲取得 13,454,825 字节 PDF，服务端读取原图至排版结束共 6436.53 毫秒。60 次重载请求全部在这段时间内到达。发压端和主机未触发饱和判据，服务进程出现 CPU 负载标记。负增量是本轮波动。两人结果不能推断 158 人高峰。

[分项结果](../evidence/ticket-73/d9/report.json)与[原始请求、服务端时序和采集脚本](../evidence/ticket-73/d9/report.zip)。复验时把压缩包中的两个脚本放在两仓共同父目录下的 `.tmp/d9-73/`，在后端仓库运行以下命令。沿用 A2 本地整图配置，包含原图、分类成果、矩阵证据与资源采样解释器路径。

```powershell
$env:TICKET67_PDF_FIXTURE = (Resolve-Path .tmp/issue59/imagery/browser-formal-config.json).Path
$env:TICKET67_LATENCY_OUTPUT = ".tmp/ticket73-latency-$([guid]::NewGuid().ToString('N'))"
python -X utf8 scripts/verify_torch_free_backend.py --level postgres -p tests.conftest ../.tmp/d9-73/pdf_latency.py -q -s
```

## Chrome 真实联调

前端生产构建、本机 FastAPI、一次性 PostgreSQL/PostGIS、两名临时普通员工。使用 A2 的 64 × 64 合成 GeoTIFF、正式 DeepLab Xception 1.0.0 和 LCD-Net 1.1.0 模型包及 RTX 5060 Ti。推理使用独立 Worker，在同一设备上实际完成三个作业。此组用于验证交互与进度，整图报告负载另见上表。

1. 甲在同一标签页先后提交识别、二值检测和分类对比，三个入口均返回 202。服务未启动时可见三个业务任务和零条消息。分类对比前期等待第一个识别作业，后期另排第 3 位。切换页面、再开标签和刷新未改变队序。[铃铛](../evidence/ticket-73/d9/drawer.png) · [任务页](../evidence/ticket-73/d9/page.png) · [两期明细](../evidence/ticket-73/d9/periods.png)
2. 在任务页让 Chrome 离线 3.6 秒。三条记录保留，期间没有发起任务列表查询，联网后自动查询。两个标签分别回到识别和对比，另验二值，刷新保留原影像、模型版本及等待提示。查询和恢复没有提交新任务。
3. 主标签保持任务页，另一标签保持铃铛抽屉。启动 Worker 后识别进度条依次显示排队、准备、执行。前期完成后，对比等待后期。两处自动更新至全部完成。观察间隔为 350 毫秒，短于接口查询间隔的阶段可能直接跨过。进度本身产生零条消息，三项完成后甲恰好收到三条，乙收到零条。逐条打开消息、立即查询、回到业务并刷新，均看到对应成果。没有再次提交，甲未读数变为零。[执行中](../evidence/ticket-73/d9/running.png) · [完成与消息](../evidence/ticket-73/d9/done.png)
4. 在乙的临时目录中暂时移开一份待处理样例，真实 Worker 失败，打开失败消息可查本次失败、原件不可用及历史尝试，随后还原样例。服务停止后已核对临时数据库、文件和凭据清理。[失败详情](../evidence/ticket-73/d9/failure.png)

乙在甲的 GPU 作业开始前和运行期间各执行 25 轮 HTTP 探测，每类每组 25 个样本。20 条、100 条和详情 P95 分别由 21.69、145.91、39.29 毫秒变为 154.17、183.82、17.67 毫秒，增量为 +132.48、+37.91、−21.62 毫秒，单次最长 192.28 毫秒。每次 2 条 SQL。另在 Chrome 各组实测 10 次切换筛选到 20 条可见和 10 次点击到详情进度可见，列表 P95 为 221、219 毫秒，详情均为 231 毫秒。100 条为接口规格，网页每页 20 条。抽屉和页面首次打开分别约 75、99 毫秒，均为单次抽样。

[浏览器与 Worker 记录](../evidence/ticket-73/d9/browser.zip)含三次提交、离线与原页恢复、进度快照、计时、消息跳转及输出摘要。联调使用本机合成数据，脚本采集时同机还有自动化测试运行。独立核对重载影响以带资源记录的整图报告组为准。

## 回归与后续边界

前端 `npm run check` 初轮发现二值页和模型目录的 18 个测试没有提供当前路由。补齐替身后重新运行，577 项全部通过、零跳过，vue-tsc、Oxlint、ESLint 和生产构建通过。Vite 仍提示部分构建文件大于 500 kB。

后端以无 Torch 的 Web 解释器运行 `scripts/verify_torch_free_backend.py --level all tests -v`，启用真实容器，按模型归档清单核对 Xception、LCD-Net、HANet、Changer 四个正式包的 SHA256。首轮 1331 项中 1318 项通过、13 项失败。分类对比 HTTP 替身缺少受理登记，旧消息断言只允许模型类消息，另外 11 项为独立进程相关用例。首轮启动时的 ORM 与过程中更新的 Worker 版本不同，日志中有缺少 `last_execution_stage` 列的错误。为排除版本混用影响，按相同版本复跑相关范围。

同轮分批复验，按完整用例名及参数去重，最终收集的 **1345 项全部有通过记录**，无缺失、跳过或遗留失败。[检查清单](../evidence/ticket-73/d9/checks.json)保留首轮失败项、新增和替换的参数项以及正式基线的逐项名称。

| 复验批次 | 通过 | 覆盖范围 |
| --- | ---: | --- |
| supplement | 720 | 个人任务、通知、三类业务、历史及推理，独立 Worker 和容器留在专门批次 |
| review | 52 | 修正 A2 计时包装后，复验提交、任务、路由、消息和队列 |
| worker | 26 | 同版数据库、Web 与 Worker，执行全部推理容器及独立 Worker 用例 |

正式基线 53 项为 4 项正式包、21 项模型 Worker 容器、8 项正式包容器、16 项推理容器、4 项正式独立 Worker，均已通过。上述各批的 Web 启停、迁移和临时库清理通过。最终查到的隔离验收库、推理容器、模型验证容器残留均为 0。23 个变更的生产 Python 文件通过 mypy（显式包根，忽略外部依赖缺失的类型声明）。补全类型声明后，消息权限和双期来源快照另验 3 项通过。

- 本单支持任务列表、详情、立即查询和回到原业务。原页直接受理后的恢复、重试及新建由 #83、#84、#85 分别补验。这里验的是从中心打开的原任务链接刷新。移除 #74、取消和停止 #91/#94、补图 #93 未新增。
- 当前验到推理服务未启动、实际排队和 GPU 运行。服务无响应及旧状态恢复另有自动回归。实际停服联验由 #110 承接，158 人及多机高峰由 #109 等后续验收。本机结果不解除 #59 的未验项。

---

# #73 二值后台任务手动验收

以下步骤在 PowerShell 7 中运行，使用独立 PostgreSQL/PostGIS 验收库、两个临时账号和真实 HANet 包。后端环境须能创建临时库，Docker 的 GPU 和批准镜像须可用。所有相对路径以 `E:/change_detection/change_detection_backend` 为起点。下面的临时库通过应用启动自动建表。已有业务库升级时，先执行 `migrations/014_binary_change_tasks.sql`，并在开放二值提交前将消费此队列的推理 Worker 全部更新到本版本。旧 Worker 只认识分类任务。

## 启动验收服务

```powershell
Set-Location E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$samples = 'E:/change_detection/模型库/变化检测/ticket-72-acceptance'
& $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket73-live --port 8273 `
  --image "$samples/before.tif" --image "$samples/after-partial.tif" --image "$samples/after-empty.tif" serve
```

服务启动后，在第二个 PowerShell 窗口进入同一后端目录。登录隔离管理员，上传模型，再用独立构建 Worker 验证它。

```powershell
Set-Location E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$api = 'http://127.0.0.1:8273/api'
$envFile = '.tmp/ticket73-live/worker.env'
$config = 'model_worker/runtime-profiles.example.json'
function Get-Headers($phone) {
    $login = Invoke-RestMethod "$api/users/login" -Method Post -ContentType 'application/json' -Body (@{telNum=$phone; password='Ticket58Pass1'} | ConvertTo-Json)
    @{Authorization="Bearer $($login.data.token)"}
}
$headers = Get-Headers '13900000058'
$zip = Get-Item 'E:/change_detection/模型库/变化检测/hanet-1.1.0.zip'
$model = (Invoke-RestMethod "$api/models/upload" -Method Post -Headers $headers -Form @{model_name='验收 HANet'; file=$zip}).data
& $py -X utf8 -m model_worker --env-file $envFile --config $config --work-dir .tmp/ticket73-live/build-jobs --once
if ($LASTEXITCODE -ne 0) { throw '构建 Worker 执行失败' }
$version = "$api/models/$($model.model_id)/versions/$($model.version_id)"
(Invoke-RestMethod "$version/diagnostics" -Headers $headers).data.status
Invoke-RestMethod "$version/production" -Method Post -Headers $headers
```

预期版本状态为 `AVAILABLE`。后续用同一个终端继续操作。

## 提交、离开、回来查结果

```powershell
$images = (Get-Content .tmp/ticket73-live/state.json -Raw -Encoding utf8 | ConvertFrom-Json).images | Where-Object user_phone -eq '13900000058'
$pair = @{before_image_id=($images | Where-Object name -eq 'before').image_id; after_image_id=($images | Where-Object name -eq 'after-partial').image_id; model_id=$model.model_id}
$tasks = "$api/binary-change-tasks"
function Submit-Pair($pair) {
    (Invoke-RestMethod $tasks -Method Post -Headers $headers -ContentType 'application/json' -Body ($pair | ConvertTo-Json)).data
}
function Invoke-Inference {
    & $py -X utf8 -m inference_worker --env-file $envFile --config $config --work-dir .tmp/ticket73-live/inference-jobs --once
    if ($LASTEXITCODE -ne 0) { throw '推理 Worker 执行失败' }
}
$first = Submit-Pair $pair
$second = Submit-Pair $pair
$first.task_id -eq $second.task_id
$task = "$tasks/$($first.task_id)"
(Invoke-RestMethod $task -Headers $headers).data.status
Invoke-Inference
$result = (Invoke-RestMethod "$task/result" -Headers $headers).data
$result.source.model | Format-List version, version_id, threshold
$result.artifact | Format-List width, height, crs, transform, valid_pixels, nodata
Invoke-WebRequest ("http://127.0.0.1:8273" + $result.raster_url) -Headers $headers -OutFile .tmp/ticket73-live/result.tif
(Submit-Pair $pair).status
Invoke-Inference
```

预期两次提交返回同一 ID。状态先为 `QUEUED`，第一次推理处理一项。结果为 HANet `1.1.0`、阈值 `0.5`。用 GIS 打开下载文件，应为 EPSG:32650、20 列 × 16 行、1 米像素，139 个有效像素，181 个 NoData。可与样例目录中的 `hanet-partial-mask.tif` 对照。再次提交直接返回 `SUCCEEDED`，第二次 Worker 输出 `{"processed": false}`。

## 验证成果丢失后只重算一次

保留刚下载的参考文件，在本次临时库的存储目录中将服务端成果改名，再重复提交。

```powershell
$scratch = (Get-Content .tmp/ticket73-live/state.json -Raw -Encoding utf8 | ConvertFrom-Json).scratch
$served = Join-Path $scratch "artifacts/binary-change/$($first.task_id)/binary.tif"
Rename-Item -LiteralPath $served -NewName 'binary.saved.tif'
(Submit-Pair $pair).status
(Submit-Pair $pair).task_id -eq $first.task_id
Invoke-Inference
Invoke-Inference
(Invoke-RestMethod "$task/result" -Headers $headers).data.status
(Invoke-RestMethod "$tasks/history" -Headers $headers).data.total
```

预期返回 `QUEUED`、相同的任务 ID，两次 Worker 分别报告处理一项和零项。重算后的状态为 `SUCCEEDED`，成功历史仍只有一条。

## 失败、账号隔离和版本切换

- 将 `$pair.after_image_id` 改为 `($images | Where-Object name -eq 'after-empty').image_id`，重新提交并运行 `Invoke-Inference`。查新任务状态，预期 `FAILED`，失败原因提示重新选择两幅有共同有效区域的影像。`GET /api/binary-change-tasks/history` 应仍只有一次成功。
- 以 `Get-Headers '13900000059'` 取得另一个临时账号的请求头，查询第一个账号的 `$task` 和 `"$task/result"`，两次均应返回 HTTP 404。
- 对同一逻辑模型准备权重、阈值都能区分的两个可用版本。选 V1 并提交一组新输入，选 V2 后再提交同一组。两个任务 ID 应不同。分别执行 Worker 后，两个结果的 `source.model.version_id` 与 `threshold` 应各自对应提交时的版本。#72 的 HANet 和 Changer 是两个独立模型，阈值均为 0.5。要复现切换恰好发生在提交事务中间的情况，以及运行中切换、并发重算和清理失败，请运行下面的受控验收。

```powershell
& $py -X utf8 scripts/verify_torch_free_backend.py tests/binary_change/test_binary_change_tasks.py tests/inference/test_binary_worker.py tests/binary_change/test_binary_artifacts.py -q
```

## 收尾

```powershell
& $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket73-live stop
```

等第一个终端的 `serve` 退出，再核对临时库、Worker 凭据、容器及工作目录均已清理。

```powershell
& $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket73-live check
```
