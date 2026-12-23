# #59 基线分析与旧版上传采集

## 详细计时开关与正式基线

按场景、并发人数和轮次读取采集工具生成的 `business.json`。配对实验的 `plan.json` 通过 `rounds` 列出期待的轮次，每项含 `scenario`、`concurrency`、`round`。正式基线通过 `baselineRuns` 列出独立轮次，每项另含 `timing`。用 `baselineTimingReason` 写明选用该模式的依据。

```powershell
$batch = '.tmp/issue59/timing/paired-low'
$reports = @(Get-ChildItem -LiteralPath $batch -Recurse -Filter 'business.json' | ForEach-Object FullName)
node tests/benchmark/baseline/report.mjs --plan "$batch/plan.json" --output "$batch/analysis.json" @reports
```

两组等待时间均取可信点击至业务可操作。中位数取中央值，样本数为偶数时取中间两项均值。P95 取从小到大第 `ceil(n × 0.95)` 项，最慢值取最大值。成功等待分布与首次成功、失败、超时和缺样数一并报告。开启组和关闭组用同一账号、相同输入配对，按每轮分别计算中位数、P95、最慢值的开启减关闭及相对关闭百分比。关闭值为零时百分比空置。跨轮记录每个指标的范围，只有各轮差值同向且幅度均大于两组观察到的轮间范围时才标记该方向。该结果描述本次重复观察。

工具核对两组采集清单摘要、账号及输入、发令、资源及对时异常，并核对交替次序。缺少任一轮、缺样或对不上条件时会写入原因，退出码为 1。单组原始统计仍可查阅。正式基线记录证据有效性及 1 秒或 2 秒业务门槛的判定。历史来源、固定延迟页标定和详细计时两臂差值都保留原始实测值。

## 两幅原图上传和同条件直传

从冻结前端的 `/database` 登录普通员工，打开上传对话框。添加 TIFF 和旧流程要求的 `.shp`、`.dbf`、`.prj`。脚本填表并真实点击确认。浏览器先计算整图 MD5，再以三个并行请求上传 10 MiB 分片。分片成功后传影像资料及边界文件。采集记录第一次发送分片、最后一个有效分片收齐、资料请求体收齐、合并、GeoServer 发布和创建回包。相邻的 `.ovr` 大小单列，旧表单上传的原图为 TIFF 本体。创建回包后分别从旧页面打开新增影像的预览和地物识别，核对绘制的 WMS 瓦片与同一影像范围相交，并确认实际识别 POST 对同一影像返回 202。可识别探测时间包含打开地物识别页和选择输入，是实际可受理时点的上界。测试库中使用既有隔离模型与真实受理流程，队列保持待执行。

直传从相同 Chrome、Vite、FastAPI 及隔离存储卷发送同一 TIFF。两项操作前各顺序读取一次源 TIFF 并核对 SHA-256。直传落盘后的 SHA-256 在采集段结束后读取，再与业务合并计算所记录的 SHA-256 对照。业务传输以点击确认至服务端收齐原图及资料为区间。由于原图字节相同，传输速率比为直传耗时除以业务传输耗时。`--direct-first` 用于反序复测。

Vite 在独立进程流式转发。业务上传的分片关联号由该进程写入请求和响应头，浏览器被动读取网络时间。首片发出取旧流程首批最多三个请求中最早的一个。分别采集驱动与浏览器、Vite 代理和后端资源，浏览器整图 MD5 的 CPU 仍纳入驱动资源和 #58 饱和判据。地图瓦片须与影像范围相交且达到可显示影像的尺度，保留画布证据。设备、文件系统缓存、浏览器采集开销、无外部底图条件和服务端资源记录随环境解释。

先准备仅监听 `127.0.0.1:18599` 的隔离 GeoServer，使用独立数据目录和运行时环境变量 `A2_GEOSERVER_USER`、`A2_GEOSERVER_PASSWORD`，保留单次运行的地图配置。启动隔离后端时指定实际原图字节数。两幅原图的字节和摘要见 [完整大图清单](../evidence/spec-17/system-acceptance/fullsize.json)。

```powershell
$run = '.tmp/issue59/upload/2024-01'
$tif = 'E:/change_detection/数据/研究区影像.zip/研究区影像/2024_cut.tif'
$boundary = 'E:/change_detection/数据/局科研数据/2024/影像/32061201通州区/3206122024xq'
python -m tests.benchmark.server serve --directory $run --port 8260 --scenario login --accounts 1 --timing on --upload-bytes 1445073721 --geoserver-loopback-port 18599
```

后端准备完成后，在另一个终端执行下面的命令。`--python` 使用已安装 `psutil` 的解释器，业务后端继续使用其已验证的独立解释器。若前端依赖中没有 Playwright，沿用 #58 的方式，将 `A1_PLAYWRIGHT` 设为已安装的 Playwright `index.mjs` 绝对路径。

```powershell
node tests/benchmark/baseline/upload/run.mjs --fixture "$run/fixture.json" --output "$run/upload.json" --tif $tif --sha256 f9c9e1c14fba564418be5b69d30a8f6ae124076aa15467eb4079b4caf120c0cc --boundary-base $boundary --date 2024-01-01 --resolution 1 --python E:/anaconda3/python.exe
```

2025 年影像使用新一轮目录、该图 SHA-256 和 2,261,866,770 字节，边界路径基名为 `局科研数据/2025/影像/32061201通州区/32061201xq`。原图和边界按实测路径记录。退出隔离 GeoServer 或清除该轮独有工作区以释放文件锁，再执行隔离后端的 `stop` 和 `check` 命令。保留 `upload.json` 和 `server.jsonl`，隔离入口会清理临时数据和 `fixture.json`。

小图烟测使用 `.tmp/issue59/smoke-upload.tif`，共 12,674 字节，SHA-256 为 `efbe348b447aeaca25519a0be2b0efd2b77e198f5b51f4fbda4b89588b815461`。`.tmp/issue59/upload-smoke-03` 保留该轮数据。两条传输所得原图摘要一致，识别请求对新增影像返回 202。小图地图超时记录与后续同源修正均保留，两幅完整原图的四轮实测已取得地图画布证据，业务上传侧均触发驱动饱和判据，记录按未验证保留。
