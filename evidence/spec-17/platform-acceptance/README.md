# #53 无模型源码的真实平台验收

**两类模型的 AC10 主流程通过。** 2026-12-21（UTC），在当前两仓集成分支、隔离数据库和真实 GPU 上验收。未发现阻止这两类模型独立运行的缺陷。分类对比有一项最近邻边界差异，另有一项失败后刷新行为，详见[问题与限制](#问题与限制)。未修改业务代码、配置、生产版本或业务数据。本文不代替整份 Spec 的最终验收。

[工单 #53](https://github.com/arthuryin1314/change_detection/issues/53) · [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) §4.5、§5 T01/T07、§6.3、§7、§9、§12.1–12.2 · [请求、作业、版本、文件及 SHA256 明细](trace.json)

## 受验环境

- 两仓均为 `integration/spec-17-architecture-refactor`。前端 `0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc`，后端 `4d2cf35f372684b1cb722e5aa628e4971322eee7`，包含 S12 的 `4c4a88c5`、`7ed210ba`。
- 本机 Chrome 无头模式，1680 × 1080。Vite 单独构建，沿用项目代理规则，API 指向本机 8253。以隔离管理员真实登录，通过页面操作并核对截图、HTTP 和数据库。无模拟响应。PostgreSQL 15.13、PostGIS 3.5、GeoServer、Docker 29.10.1、RTX 5060 Ti，Python 使用 change-detection-web 环境。
- 后端根目录没有 model_packages。构建与推理分别由独立进程执行，使用正式 build 和 inference 配置，推理上限 3600 秒。仅两次故障演练在临时配置中改为 1 秒。预检 14/14 个生产版本匹配。运行时抽查 6 个推理容器，所有绑定源均在本轮作业目录中，只读挂载 input、model、runtime，可写挂载 output，未挂载模型库。未逐个捕获所有短时容器。
- 从原始 2024、2025 年影像读取真实三波段窗口，保留 EPSG:4528 和原始仿射变换。A53/C53 为 1 米 512 × 512，起始列行分别为 (10500,11000)、(10550,11000)。B53/D53 为 0.8 米 640 × 640，分别为 (13143,13750)、(13100,13750)。E53 是 B53 按最近邻对齐到 A53 的副本。A–D 四幅 WMS GetMap 均为 200 PNG，浏览器也收到 WMS 图像。仅 E53 未发布图层。
- [S01](../baseline/README.md) 的历史与压缩基线使用合成数据。[S15A](../identification-history/README.md) 按 20/100 条、单版本和混合版本测得优化后每页 5 条 SQL。[S15B](../zip-concurrency/README.md) 在 8192 × 8192 样例双并发时，当前与历史入口的轻量查询中位数为 4.88/5.40 毫秒。本轮同为本机回环、隔离 PostgreSQL 15/PostGIS 3.5，使用真实裁片、少量新记录和串行下载。未重测性能，不能用本轮耗时评估加速或退化。

## 已有版本和模型接入

先用只读事务提取两个已有生产版本的登记及索引，复制并校验 24 项运行资产，写入本次隔离站点，未依赖 ZIP 重新构建。随后才上传外部模型。下表编号仅在隔离库中有效。

| 模型 | 版本 ID | 来源和结果 |
|---|---:|---|
| DeepLabV3+ Xception 1.0.0 | 4 | [A53 单期识别](DeepLab-done.png)，新作业成功 |
| HANet 1.1.0 | 33 | [A53/B53 二值检测](HANet-done.png)，新作业成功，变化 776 像素 |
| EfficientViM53 1.0.2 → 1.0.1 | 34 → 36 | 两个归档均上传、构建、小样验证通过，各 62 个有效像素。[版本切换](prod0.png)后同一 A53 [新任务](switchedSingle.png)使用 36 |
| LCD-Net53 1.1.0 → 1.0.0 | 35 → 37 | 两个归档均上传、构建、小样验证通过，分别 44、61 个有效像素。[版本切换](prod2.png)后[原排队任务](oldCompleted.png)仍用 35，新任务用 37 |

生产切换仅在隔离环境演练，选用已有的较早归档以验证版本回切。四份 ZIP 均来自外部模型库的 03-发布包。分别校验归档与权重，独立运行正式 runner，之后在平台通过页面上传，4 条构建记录均为 AVAILABLE，gpu_count 均为 1。6 个版本的 59 项资产按索引逐一重新计算 SHA256。完整归档相对路径、ZIP、权重、代码配置、依赖、清单、包和镜像摘要见 trace.json 的 versions。教程下载的 LCD-Net 1.1.0 示例为 9,695,717 字节，SHA256 与正式包一致。

| ZIP | SHA256 |
|---|---|
| efficientvim-1.0.2.zip | `bd28f25617e4a625a707d43cdf104d90ba2c21e3b0a3b37856ff844942e229d3` |
| efficientvim-1.0.1.zip | `b8d96a5b56317e04ac3bedc5814589961d57e14599c1f0aeac623adf80302f51` |
| lcd-net-1.1.0.zip | `b046f010311e8fab61d933ff4fc29231802d3407e4dcd130a74aae3e512f3077` |
| lcd-net-1.0.0.zip | `4dbfd180c5fe0825dc3f92e13b181e98cce3a944446250b4baf1c6bf7c90aa07` |

## 用户操作和作业对照

**单期识别与分类对比（AC03、T07-11）**。按实际请求来源核对了 7 条绑定。下表用请求号前八位定位，完整 UUID 和两期结果 ID 见 trace.json 的 bindings、comparisons 和 single。两期成功结果的 version_id 均与提交时版本一致。

| 请求 | 页面所见 | 后端结果 |
|---|---|---|
| a8b7c695 | [前期复用、后期新建](mix.png) | 先识别 A53，再补算 B53，仅新增一个后期作业，结果 1，版本 34 |
| 2e99988b | [另一会话等待同一后期作业](shared-stage2.png) | 两个请求共用结果 1，分别看到排队、准备资源和实际推理 |
| 8ddf76f3 | [两期均复用](reuseBoth.png) | 受理时返回 3，合并后原请求查询及最终绑定均为 1，未新增推理。内部记录 3 标为 CHANGE_RESULT_MERGED |
| 9cdc81fc | [两期均新建](dual.png) | C53/D53 分别生成一个作业，版本 34，结果 4 |
| 4628846b | [已显示超时](timeout.png) | A53/D53，版本 4，后期实际超时，HTTP 422 |
| c3974b3a → 3e2c6e55 | [离开后重新打开](refresh.png)，前期就绪、后期超时，点击[重试完成](restored.png) | A53/B53，版本 4。首次 GET 按原请求返回 422，重试发新请求，原结果 6 保留失败，结果 7 成功 |

**二值变化（AC04）**。[LCD-Net53 A53/B53](binary.png) 首次 POST 202，作业 298e8bfd 成功。再次提交返回 200 和原任务 `08a6a654baf0493c93f7f2f9d404b20d`。C53/D53 先排队再切版，任务 f2689a7a 最终仍按 1.1.0 执行。隔离历史栅格临时替换为无效内容后，详情返回 409，[页面提示缺失或损坏](corrupt.png)。恢复原件后重新下载，字节一致。

**历史与下载（US15、US16、BR14）**。[单期历史](post-single.png)和[分类对比历史](post-change.png)显示原版本 1.0.2，切换后提示原模型不可用，仍能查看及导出。从当前页、切换前历史、切换后历史导出的三份单期 GeoPackage 各有 76 个要素，几何与属性一致。二值 GeoTIFF 和分类 ZIP 各自三份逐字节一致，ZIP 三个成员与分别下载的 GeoTIFF、PNG、图例一致。六份 PDF 均可解析，包含对应模型名和两期影像名。版本追溯另核对历史详情和数据库快照。

**作业统计**。推理 Worker 实际处理 14 次，其中 11 次成功、2 次人为触发超时、1 次因旧版模型要求相同网格而拒绝输入。作业 `a2cc4a1a` 超时后重试沿用同一条记录，最终成功。因此结束时 `inference_jobs` 有 13 条记录，其中 11 条成功、`8fab839d` 为 TIMEOUT、`50e762e3` 为 FAILED。历史复用未计入处理次数。

## 空间核验（AC06）

以影像和下载文件独立核算，使用 Rasterio、NumPy、PyProj、Fiona 和 pypdf。原图三个波段均有效的像素才计入，按前期像素中心最近邻对齐。使用 CRS 语义、仿射变换、尺寸和掩膜逐项比较。对本轮矩形有效区域，另将四角转换至地理坐标，按椭球独立计算面积。

- 7 个成功的单期结果与原图网格及有效掩膜一致，类别均在 0–5。每幅六类面积之和与独立计算相差小于 0.001 平方米。
- A53/B53 共同有效 254,464 像素。独立面积 254,398.746546 平方米，6 × 6 矩阵合计 254,398.746414 平方米。转移图按交集裁为 498 列 × 512 行，以 A53 第 15 列为起点。变化 52,387 像素，未变 202,077，无效 512。按下述等距取值核对了 36 格的面积和转移编码，未变和无效位置均为 255。
- LCD-Net 1.1.0 沿用 A53 全网格 512 × 512，变化 8,270 像素，NoData 7,680。1.0.0 使用 A53/E53 也得到 8,270 个变化像素。两份下载的掩膜、有效区域及档案摘要通过核对。分类对比与二值两份 GeoPackage 分别有 501 和 45 个要素，独立栅格化后与各自变化掩膜逐像素一致。

## 问题与限制

| 观察 | 判断和归属 |
|---|---|
| A53/B53 分类转移图与 GDAL 3.10.3 默认最近邻有 961 个编码像素不同，平台判变 52,387，GDAL 对照判变 52,367 | 差异全部位于横向等距列，两者共同有效范围一致。用十分之一米为整数单位，按 A53 零基列 x、行 y 计算 B53 索引，列取 floor((10x + 5 − 147) / 8)，行取 floor((10y + 8 − 1) / 8)，即等距时列取右、行取上，逐像素复现平台结果。这个规则来自本组实测，不推定适用于其他网格。未找到要求与 GDAL 的等距取值逐像素相同的条款。作为 AC06 后端分类对比差异留档，不改对齐算法。 |
| 页面已显示[明确失败](timeout.png)，此时[刷新](after-failure-reload.png)会清空选择，原重试按钮消失 | 前端 #32 的 failJob 在终态清除已保存请求。Spec §6.3 要求恢复允许恢复的任务，未明确要求保留已确认的失败终态。处理中离开、回来首次收到 422 及重试成功已实测。记录为使用限制。 |
| [LCD-Net 1.0.0 拒绝 A53/B53](switchedLCD.png) | 旧包要求相同网格，返回 SAME_GRID_REQUIRED，页面提示重选。[A53/E53 复验](alignedLCD.png)成功。对应旧版输入限制，未改变模型或生产规则。 |
| GeoServer 最初读取用户临时目录报 FileNotFoundException | 改用逐字节相同的本次工作区裁片，四幅均成功。属于验收环境路径问题，未改变服务权限。 |

本次小裁片的轮询直接从两期处理进入完成，没有单独捕获“计算矩阵”和“生成文件”两个瞬时运行态，已核对完成步骤、矩阵和文件。未在业务库写入、未逐个推理全部 14 个版本、未做整幅大图或一小时等待。未复测 [#37 大图并发](../model-archive/joint-acceptance.md) 的 PDF 轮询中断和文件锁等待，不能据此判定已消除。发现明确缺陷应回原工单处理。

## 检查和复核入口

| 检查 | 实测 |
|---|---|
| L1 前端 npm run check | 432 通过、0 跳过，类型检查、两种只读 Lint、构建通过。保留 Vite 分块超过 500 kB 的提示 |
| L1/L2 后端 --level all | 1,036 通过，0 失败，53 跳过。49 项需要显式启用真实容器，4 项需指定额外外部包。无 Torch Web 启停、临时库、迁移与清理通过 |
| L3 真实业务 | 以上独立 runner、正式 Worker、Chrome、WMS、下载与故障恢复单独记录，未将 53 个跳过项改计通过 |

以下命令从各仓根目录执行。后端使用 change-detection-web 的 Python。将四份归档、输入裁片、哈希和作业目录替换为本轮对应值，历史包的包内容与依赖摘要由解析器读取，ZIP 与权重对照[归档清单](../model-archive/releases.json)。验收中每次 --once 单独执行。复核时应使用新的临时目录。

```powershell
# 前端
npm.cmd run check
npm.cmd run build -- --outDir ../change_detection_backend/.tmp/v01-53/site

# 后端
python -B -X utf8 scripts/verify_torch_free_backend.py --level all tests -q --disable-warnings --tb=short
python -B -X utf8 -m scripts.model_worker_preflight --run-config-dir .idea/runConfigurations --require-model 'DeepLabV3+（Xception）' --require-model LCD-Net --require-model HANet --require-model Changer
python -B -X utf8 -m scripts.verify_model_release $zip --profiles model_worker/runtime-profiles.build.json --zip-sha256 $zipHash --package-sha256 $packageHash --dependency-sha256 $dependencyHash --weight-sha256 $weightHash
$d = '.tmp/v01-53'
python -B -X utf8 tests/acceptance/model_worker_acceptance.py --directory $d --port 8253 --image "$d/A53.tif" --image "$d/B53.tif" --image "$d/C53.tif" --image "$d/D53.tif" serve
# 另开终端在同一后端目录定义 $d，核对 worker.env 对应本轮隔离库后运行
python -B -X utf8 -m model_worker --env-file "$d/worker.env" --config model_worker/runtime-profiles.build.json --work-dir "$d/build-jobs" --once
python -B -X utf8 -m inference_worker --env-file "$d/worker.env" --config model_worker/runtime-profiles.inference.json --work-dir "$d/inference-jobs" --once
python -B -X utf8 tests/acceptance/model_worker_acceptance.py --directory $d stop
python -B -X utf8 tests/acceptance/model_worker_acceptance.py --directory $d check
```

本轮页面操作使用临时 Chrome 自动化脚本。公开证据包括本页链接的截图和 trace.json。原始影像、下载样本、运行凭据、临时脚本和原始日志均未纳入提交。

清理已核实。GeoServer 临时工作区删除返回 200，复查 404。隔离后端正常退出，check 确认临时库、临时运行资产、Worker 凭据、容器和作业目录均已释放。
