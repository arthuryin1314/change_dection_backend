# #59 详细计时对照与浏览器复测

对照入口用优化前的 Vue 构建连接同机 FastAPI 和隔离 PostgreSQL/PostGIS。每个模式启动新的隔离库、资产目录、服务进程和 Chrome，按第一轮关闭后开启、第二轮开启后关闭的顺序运行。每个账号有独立目录和浏览器会话。同一场景两组都执行实际登录、鉴权和数据校验。

| 场景 | 业务终点 |
| --- | --- |
| 集中登录 `login` | 从已加载的登录页可信点击起，至本人影像目录可见并且搜索和上传可操作。用真实登录回执核对账号。首次打开登录页单列。 |
| 新任务 `small`、`whole` | 从开始检测可信点击起，至获取本次 202 受理回执、从当前账号发出同编号的实际状态查询并收到匹配响应，且页面显示真实状态。旧页面安排的轮询时间在员工等待范围内。 |
| 已有分类图 `history` | 从点击本人历史条目起，至切换变化前分类、本人对应的分类 PNG 进入可见画布。复用 #58 像素证据及两帧确认。 |

按 [#58 的标定](ticket-58-calibration.md) 设定发令窗口。低载用 Playwright 可信鼠标点击。158 人轮次默认复用 `armClick`，在实际可点的 DOM 按钮上定点发令，记下浏览器真实收到点击事件的时间，并用组内时钟交换换算到统一时基。定点发令触发正常业务点击处理，浏览器将这个由脚本调度的事件标记为非可信。报告记录 `dispatch`，不同发令方式具有不同配对键。轮次保留准备和测量窗口的驱动及服务资源、时钟偏差、稳定性和发令偏差。资源采样触及主机内存保留线时，停止当轮浏览器并保留缺样或已获得的首次结果。浏览器侧同一种路由规则拦截外部天地图，两组都禁用 HTTP 缓存。两组使用相同固定输入文件，Windows 文件页缓存自然升温，未进行系统缓存清空。

开启组追加浏览器详细请求、服务端分阶段和同请求号日志。关闭组不安装这些采集器。共用的轻量外部计时仍要验证业务端点，登录回执和提交查询会检查必要的身份字段。服务端 `server.jsonl` 中的 `original_read_started`、`original_read_finished` 与 `original_read_bytes` 分别记录原图身份检查的逐次调用、时点和成功读取字节。`pool_acquire` 记录连接池获取路径经过的时间，活动包含等待与溢出连接创建。阶段日志中的受理时间与浏览器确认时间分别保留。

小图和已有分类图复用 64×64 隔离影像与 #58 合成适配器，仍使用实际业务队列、Worker 及发布路径。整图用真实 GeoTIFF 和已有概览的隔离硬链接，分辨率来自栅格，源图只读。整图只测真实受理及可查状态，保持后台推理消费者暂停，避免在单机为 158 人执行大图模型和输出大量文件。该边界在每轮记录，整图结果不覆盖真实推理、发布或与活动推理负载下提交的等待时间。

## 复跑

从后端仓库根目录运行。准备完整 Web Python、PostGIS、安装依赖并构建过的冻结版前端、Chrome、Playwright 和带 `psutil` 的采样 Python。需要回环访问及在验收 PostgreSQL 中新建隔离库的权限。复用 [#58 的隔离数据库核对和清理步骤](ticket-58-business.md)。如果 PowerShell 中的 Python 为 Conda 版本，使用激活后的环境或加入对应 `Library/bin`，以加载 GIS 库。

准备 `timing-manifest.json`，记录采集两侧的提交和构建、设备和网络、浏览器、后端进程和连接池、缓存、模型、影像摘要和副本、地图以及各轮超时。整图 `wholeInput` 按前期、后期顺序记录 `path`、`bytes` 和 `sha256`，另提供 `frontendDistIndexSha256`、`timeoutMs` 和 `wholeTimeoutMs`。脚本在建库前核对给定输入及配置。该清单复制进证据目录，配对键同时绑定清单和发令方式。计时报告不含电话号码、密码、令牌或登录响应内容。

```powershell
$env:PYTHONUTF8 = '1'
$env:A1_PLAYWRIGHT = 'C:/path/to/node_modules/playwright/index.mjs'
$webPython = 'C:/path/to/web/python.exe'
$samplePython = 'C:/path/to/psutil/python.exe'
$before = '../数据/研究区影像.zip/研究区影像/2024_cut.tif'
$after = '../数据/研究区影像.zip/研究区影像/2025_cut.tif'
$manifest = '.tmp/issue59/timing-manifest.json'
& $webPython -m tests.benchmark.business.compare_rounds --directory .tmp/issue59/timing/paired-low `
  --conditions login:1 login:4 small:1 small:4 whole:1 whole:4 history:1 history:4 --rounds 2 `
  --sample-python $samplePython --comparison-manifest $manifest --before-image $before --after-image $after
& $webPython -m tests.benchmark.business.compare_rounds --directory .tmp/issue59/timing/paired-158 `
  --conditions login:158 small:158 whole:158 --rounds 2 --sample-python $samplePython `
  --comparison-manifest $manifest --before-image $before --after-image $after
```

保持独占测量时段。命令为每个模式保留独立的服务日志和 `business.json`，关停后清除凭据、临时资产和数据库并核验。`plan.json` 列出预期轮次，`statuses.json` 记录各模式退出结果。命令返回非零时按 `verificationFailures`、`errors` 和每人首次样本定位具体原因，保留原轮记录，新开目录复测。`pageMs` 只给可用于统计的首次成功。开启组有 `apiMs` 与 `serverApiMs`，两组比较只用共同采集的页面等待时间。驱动饱和、发令不同步、缺样或两组条件不一致的轮次保留原始数据，标为未验证。

```powershell
$pairDir = '.tmp/issue59/timing/paired-low'
$reports = Get-ChildItem -LiteralPath $pairDir -Filter business.json -Recurse | Select-Object -ExpandProperty FullName
node tests/benchmark/baseline/report.mjs --plan "$pairDir/plan.json" --output "$pairDir/summary.json" $reports
```

单独复跑正式基线时用新的目录，给同一个 `compare_rounds` 入口传 `--timing-mode on` 或 `--timing-mode off`。最终选择取决于对照结果和是否需要拆分服务器等待阶段。保留实测等待时间，固定延迟页开销或两组差值不从基线扣除。

## 高并发补验

`--driver-profile paced` 适用于同机驱动的补验。各账号仍用独立 Chrome 会话、相同视口、真实登录和原有业务终点。每批预载四个会话、批间间隔 250 毫秒。提交页通过旧页面菜单进入，预载就绪后让 Chrome 回收已无引用的 JavaScript 对象，逐人记录回收前后的堆用量。开启组从预载结束后才挂详细请求采集。Vite 到隔离 API 使用自己的 HTTP 长连接池，排队、响应与认证仍由原服务处理。达到内存保留线立即停止当前轮，所有账号的缺样仍写入报告。

补验同一梯级时两轮使用同一配置，`driverProfile` 和发令方式共同参与对照。一轮只有在所有目标会话完成预载且取得有效前置对时后才发令。所有页面保留到本轮操作结束和后置对时完成，页面完成后继续记录在途请求。以 #58 原判据判定每轮，业务超时或采样失败分别记录。`.browser.log` 保留预览代理输出，`.server.log` 保留隔离后端输出。不同驱动配置用独立目录和配对键。

```powershell
& $webPython -m tests.benchmark.business.compare_rounds --directory .tmp/issue59/timing-followup/attempt-158 `
  --driver-profile paced --dispatch scheduled --timing-mode off --rounds 1 `
  --conditions login:158 small:158 whole:158 --sample-python $samplePython `
  --comparison-manifest $manifest --before-image $before --after-image $after
```

158 人产生有效样本时，以同配置另外运行开启和关闭两轮交替对照。158 人受限时，从独立新库按实际余量选择 64、32、16 或 8 人档复测，接近边界时可加中间档。只用至少两轮有效结果说明当前设备的已验证规模，每轮保留计划、实测人数和无效原因。

`--browser-instances 4` 可用于独立的同机驱动诊断。它把独立会话分配给四个相同版本的 Chrome 进程树，仍同时定点发令，统一采样全部进程并采用同一资源保留线。报告保存实例数、各实例的 Chrome 进程类型与单独的配对键。多实例结果先在同配置下完成标定，才具备正式使用条件。
