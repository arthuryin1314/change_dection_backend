# #59 影像、分类对比与报告基线复跑

验收结论见 [#59 验收记录](ticket-59-acceptance.md)。以下入口使用后端仓库根目录，证据写入独立的 `.tmp/issue59/imagery`。正式计时在详细计时开关对照结束后串行执行。重新采集时使用新的输出名和业务验收目录，并保留首次失败记录。

## 固定只读输入

研究区 `2024_cut.tif` 和 `2025_cut.tif` 尺寸分别为 21,141 × 22,649 和 26,426 × 28,311，字节数为 1,445,073,721 和 2,261,866,770。两图的 EPSG:4528 栅格分别使用约 1 米、0.8 米像元。保留原图旁置 `.ovr`，分类 `classes.tif` 搭配同目录的 `valid_mask.tif`。旧证据的文件 SHA、来源模型和原图身份可按 [Spec 17 影像清单](../evidence/spec-17/system-acceptance/fullsize.json) 和 [真实网格不匹配记录](issue-9-real-grid-mismatch-evidence.md) 追溯。2025 分类的只读验收副本来自本机旧网格基准，按本轮清单中的摘要定位。

现存 2023 数据是洱海 Landsat 8，EPSG:32647。单独登记 B4 和 QA 文件。清单中的 QA `valid_pixels` 是该 QA 栅格的 GDAL 有效数据区计数。QA 位值涉及的云、阴影和质量标记要按 Landsat 规则另行解码。三期共享测试另有可复跑的构造输入。

```powershell
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$out = '.tmp/issue59/imagery'
$originals = 'E:/change_detection/数据/研究区影像.zip/研究区影像'
$landsat = 'E:/change_detection/数据/局科研数据/test/erhai20230601/LC08_L2SP_131042_20230601_20230607_02_T1'
$classification = '.tmp/p0-49-1797776805823'
$binary = '.tmp/ticket74-crs/history-result.tif'
New-Item -ItemType Directory -Force $out | Out-Null
& $py -X utf8 -m tests.benchmark.imagery inventory `
  --raster "2023-erhai-band4=${landsat}_SR_B4.TIF" `
  --raster "2023-erhai-qa=${landsat}_QA_PIXEL.TIF" `
  --raster "2024-original=$originals/2024_cut.tif" --raster "2025-original=$originals/2025_cut.tif" `
  --raster "2024-classification=$classification/before/classes.tif" `
  --raster "2025-classification=$classification/after/classes.tif" `
  --binary-mask "2024-valid=$classification/before/valid_mask.tif" `
  --binary-mask "2025-valid=$classification/after/valid_mask.tif" `
  --raster "lcd-net-binary=$binary" --output "$out/input-inventory.json"
```

记录 `--binary-mask` 的 0／1 像素数及离群值。读取原图时使用 Rasterio/GDAL 的有效数据区。原图清单中的摘要和 GDAL 掩膜读取时长用于确认输入和读取条件，不用于推定上传网络速度。

## 读取、对齐、矩阵和转移图

先将 2025 分类和其有效掩膜以冻结版最近邻像元中心规则对齐到 2024 分类网格，使用该派生副本测同网格直接读取。原始类别和掩膜摘要、写出摘要、分析网格和准备耗时单独记录。异网格使用未经预处理的两期真实分类成果。`pair` 输出源图摘要、矩阵面积、变化像素数、分析网格、文件锁、栅格打开和读取、矩阵累计、转移图绘制以及独立产物摘要。计时中 `alignment` 包含其内部的读取，两项时间有重叠。`source_read` 是 Rasterio `read` 调用的墙钟时间，包含读取、解压和缓存影响。输出包含 GDAL 缓存配置，系统文件缓存保留当场状态。准备副本、摘要和产物校验单独发生在阶段计时外。

```powershell
& $py -X utf8 -m tests.benchmark.imagery prepare-direct --reference "$classification/before" `
  --source "$classification/after" --aligned "$out/2025-on-2024-grid" --output "$out/direct-input.json"
& $py -X utf8 -m tests.benchmark.imagery pair --before "$classification/before" --after "$out/2025-on-2024-grid" `
  --artifacts "$out/direct-artifacts" --output "$out/direct-pair.json"
& $py -X utf8 -m tests.benchmark.imagery pair --before "$classification/before" --after "$classification/after" `
  --artifacts "$out/warped-artifacts" --output "$out/warped-pair.json"
& $py -X utf8 -m tests.benchmark.imagery exports --pair-evidence "$out/warped-pair.json" `
  --artifacts "$out/warped-artifacts" --downloads "$out/warped-downloads" --zip --vector `
  --output "$out/warped-exports.json"
```

`exports` 核对输入制图成果摘要，记录现有全图 ZIP 打包及 GeoPackage 生成耗时，再核对 ZIP 成员和 CRC、矢量要素数及文件摘要。它计量本地服务计算。HTTP 首字节和下载完成另行登记。需要区分矢量与打包资源时，可分别指定 `--zip` 或 `--vector` 并使用不同输出目录。GeoPackage 所需空间和时间随图斑数量变化。

## 真实浏览器的两类 PDF 和两个账号的干扰

使用已构建的冻结前端 `dist/`、Chrome、Playwright 和 PostgreSQL 隔离验证入口。服务启动时给两个普通用户分别登记只读原图路径及各自的分类成果副本，导入此前测过的制图成果并给第一个账号登记 LCD-Net 1.1.0 的已核验二值结果。制图阶段通过旧前端提交新任务，老版本复用这两期已有分类。新 PDF 请求由旧后端实际渲染，原图、概览图、分类和二值文件均参加读取。两类 PDF 的旧任务身份是隔离记录，已有栅格的来源以输入摘要及旧证据为准。

```powershell
$frontend = (Resolve-Path '../change_detection').Path
$run = (Resolve-Path $out).Path
$config = [ordered]@{
  frontend = $frontend
  port = 5259
  output = "$run/browser-whole-01"
  pair_evidence = "$run/warped-pair.json"
  originals = @("$originals/2024_cut.tif", "$originals/2025_cut.tif")
  classification_dirs = @((Resolve-Path "$classification/before").Path, (Resolve-Path "$classification/after").Path)
  maps = $true
  downloads = $false
  binary = @{
    path = (Resolve-Path $binary).Path
    sha256 = 'b18ab4ac7aa0092259f3a4e5f0a229fe618ad5aa5c12966a174265baef45e785'
    model = 'LCD-Net'
    version = '1.1.0'
    valid_pixels = 478778711
    changed_pixels = 4762970
  }
}
$env:A2_IMAGERY_CONFIG = "$run/browser-config.json"
$config | ConvertTo-Json -Depth 5 | Set-Content -Encoding utf8 $env:A2_IMAGERY_CONFIG
& $py -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/benchmark/imagery_browser.py -q -s
```

有 `psutil` 的监测解释器可在配置中用 `resource_python` 指定。若本轮还测浏览器导出，设 `downloads = $true`，脚本记录当前与历史 ZIP、历史 GeoPackage 的交互和 HTTP 首字节，下载后核对 ZIP 成员和 CRC 以及矢量格式。历史报告与导出通过实际历史路由中的 `resultId` 打开，保留同名成果各自的编号。仅补测地图和导出时可设 `reports = $false` 并使用新的输出目录。

以 `.tmp/issue59/imagery/browser-whole-01/browser.json` 为浏览器原始记录，`server.jsonl` 为已对齐的请求 ID 和锁记录。两个文件保留报告等待、关闭、重新打开、预览与导出终点。`download-verification.json` 对所有预期 PDF、ZIP 和矢量逐份记录通过、校验失败或缺件。`coactivity.json` 摘出后端已完成的排版调用，以及每条查询或渲染请求是否落入重操作的服务端时间窗。没有重叠的项目明确标为未验证。

乙使用两个会话连续操作。在一个会话真实提交两幅独立的小图，保留后端实际排队，让页面持续自动轮询并记录返回编号、任务阶段及可见状态。在另一个会话反复进入历史列表、点击本人结果并等待矩阵显示，前一轮完成后间隔 750 毫秒。空闲对照和甲等待并关闭重开报告时分别运行。历史列表、历史详情和任务轮询分别统计服务端重叠，手工查询同一任务的 HTTP 探针单列。已有图空闲轮在反复历史查询前进行。重操作轮包括甲制图时乙读取自己的已发布图，以及甲在单独会话读取制图实际使用的同一份已发布分类。已有图的开始时间是点击历史记录，点击分类标签另记。矩阵可读后实际切换到平方公里，单记单位切换生效。若收到错误、超时、错号或未形成重叠，保留原首轮、HTTP 状态和截图。页面底图外部请求使用隔离配置，不计地图发布性能。

### 分类和二值 PDF 各 10 人同时生成

在双账号流程核实后，沿用原图和库隔离配置，分别为两个报告类型建立一批 10 个普通账号。每人有本人的记录、成果路径和浏览器会话。历史详情的地图和预览请求完成后，再用 A1 的预点击时钟与发令判据统一点击。报告完整可预览、可下载后保存文件实物，每位账号的浏览器请求和后端排版还须匹配本人结果编号。发令不同步、浏览器驱动资源不足、缺样、文件损坏或结果错配均有独立记录。服务端和驱动端资源分列，按后端实际执行重叠数解释排队。

```powershell
$config['resource_python'] = 'E:/anaconda3/python.exe'
foreach ($kind in @('classification', 'binary')) {
  $config['report_group'] = $kind
  $config['output'] = "$run/browser-pdf-ten-$kind-01"
  $env:A2_IMAGERY_CONFIG = "$run/browser-pdf-ten-$kind.json"
  $config | ConvertTo-Json -Depth 5 | Set-Content -Encoding utf8 $env:A2_IMAGERY_CONFIG
  & $py -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/benchmark/imagery_browser.py -q -s
  Write-Host "$kind 轮退出码 $LASTEXITCODE"
}
```

两类组的隔离库及缓存互相独立。每个二值成果用真实整幅栅格副本，启动前按二值文件的十倍大小准备可用磁盘。配置的 `resource_python` 需能导入 `psutil` 并读取宿主进程资源。

## 真实 2024、2025 与构造 2023 的共享业务样例

```powershell
$env:A2_IMAGERY_SHARED_INVENTORY = (Join-Path (Resolve-Path $out).Path 'input-inventory.json')
$env:A2_IMAGERY_SHARED_OUTPUT = (Join-Path (Resolve-Path $out).Path 'shared-real-2024-2025-parallel-rerun.json')
& $py -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/benchmark/imagery_shared_period.py -q -s
```

2024 和 2025 使用清单核验过的完整研究区原图。2023 由 2024 中部的 1,024 × 1,024 窗口构造，保留网格及有效掩膜，改变有效首波段像元，单列来源窗口、像素数与哈希。先通过真实单期识别入口完成 2023，让它的排队顺序与 2024 的等待条件相互独立。之后用同一员工和模型版本提交 2023→2024；2024 作业实际进入 `INFERENCING` 后再提交 2024→2025。两项业务的对应期分别显示 `CREATED/RUNNING` 和 `WAITING/RUNNING` 后放行，继续通过真实 Worker、矩阵制图和 HTTP 状态查询完成两项结果。

2024、2025 的容器输出取自清单中的归档分类和掩膜，构造 2023 沿用 A1 的合成分类输出。隔离库核对共享结果 ID、模型版本 ID、作业 ID 和终态，另查 2024 进入容器边界的次数。运行时等待条件由工具控制，此轮用于验证共享行为。评估模型精度与实际 GPU 耗时需要单独的推理验收。

冻结版的变更任务公开写操作缺少取消或停止入口。页面会清理查询计时器，后台编排停止函数用于服务退出。停止第一项后第二项继续等待或执行，交由 D10 (#91) 和 D11 (#94) 接入后补验。证据记录公开写路由和是否实际发起停止。未来出现停止路由时标记待补验。

早先的全构造小图顺序复用可在 `d38eac62` 用原步骤复跑。设置 `A2_IMAGERY_SHARED_OUTPUT` 为新的 JSON 路径，并调用该提交的 `tests/benchmark/imagery_shared_period.py`。该轮先完成 2023→2024，再提交 2024→2025，验证已有中间成果的 `CREATED` → `REUSED`。

## 工具验证

2026-12-23 的 5 项定点测试覆盖只读清单、空间维度、0/1 掩膜、同网格及异网格矩阵、转移编码、ZIP 成员与矢量文件、保留类别和掩膜的最近邻预对齐。早先全构造小图顺序复用的证据为 `.tmp/issue59/imagery/constructed-three-periods.json`。

补验的真实整图并行轮通过隔离 PostgreSQL 验证。A 的 2024 后期为 `CREATED/RUNNING`，B 的 2024 前期为 `WAITING/RUNNING`。两项最终返回同一个 2024 成果，隔离库中只有一条相应作业，推理容器边界调用一次。临时库和工作目录已清理。证据为 `.tmp/issue59/imagery/shared-real-2024-2025-parallel-03.json`。另外两项轻量测试核对构造窗口的像元、网格和掩膜，并验证冻结版缺少停止路由时和未来出现候选路由时应给出不同记录。

持续查询及 10 人模式加入前，Chrome 小图烟测第二轮通过，首次生成分类 PDF、等待后关闭重开以及二值 PDF 都真实排版、预览、下载且文档可读。关闭重开触发两次分类 PDF 排版。历史 ZIP 的三个成员和 CRC、GeoPackage 的多边形图层均核验通过。乙的两次请求均未落入小图 PDF 的重阶段时间窗。大图并行结论须查正式记录。烟测证据为 `.tmp/issue59/imagery/browser-smoke-02/`。新增的定点测试覆盖下载混合成功与失败逐份保留、浏览器重叠和手工接口探针分开、10 人组按账号和结果路径核对排版时间窗。
