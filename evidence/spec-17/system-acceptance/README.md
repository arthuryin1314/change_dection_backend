# #54 系统验收与收尾

**追加验收已完成。** 注册短信实际送达，14 个生产模型全部通过[整幅影像推理核验](capacity.md#14-个生产模型的整图推理)。158 人同一网址登录与持续查询跑通。集中登录最慢约 24 秒，集中提交一次未入队，且实测一人生成大图 PDF 可使另一人查询状态时出现 500。当前仍有交付风险，详见[用户体验问题和恢复情况](capacity.md)。

**自动化检查全部通过，真实操作仍有问题。** [追加全量回归与真实操作复验](replay.md)记录前端 432 项、后端 1,089 项的最终结果。大图报告生成期间的二值状态 500、分类渲染 409、分类任务明确失败后刷新丢失选择与重试入口均已复现。 2026-12-21 在隔离环境完成前端统一检查、无 Torch 后端回归、真实浏览器与 GPU 主流程。首次追加切版因显存不足中止，随后在新隔离库[复验通过](#模型切版复验)。生产性能预算 D06 待决定。没有对业务库、生产模型或线上部署做变更。

[追加验收与用户体验问题](capacity.md) · [158 人统一网址压测](company-load.md) · [工单](https://github.com/arthuryin1314/change_detection/issues/54) · [需求与证据索引](coverage.md) · [测试迁移清单和已知问题](test-inventory.md) · [三阶段性能对照](performance.md) · [请求、作业、版本、空间数据与文件摘要](trace.json)

## 最终联合验收结论

汇总首轮与后续复验。结论适用于本次受验工作区，未运行的场景不计通过。下文保留首轮记录，便于追溯复验前后的差别。

| 项目 | 最终观察与证据 |
|---|---|
| AC01 账号 | [账号与权限](replay.md)及注销核实流程通过。另有一次[注册短信实收](sms-delivery.json)，未实发换绑和找回短信。 |
| AC02 影像与模型 | 隔离目录读权限调整后，[影像增删改、地图和跨页同步](accounts-replay.json)通过。[切版前已排队的任务](versions-replay.json)仍使用原版本。 |
| AC03 分类对比 | [补算、复用、等待、超时和重试](replay.md)已验证。明确失败后刷新会丢失重试入口。生成转移图时读取已有分类图可遇到 409。 |
| AC04 二值变化 | [推理、历史和损坏处理](replay.md)已验证。排队后刷新会丢失页面选择。[集中提交](queue-peak.json)中有一次未入队，另测状态查询出现 500。 |
| AC05 历史与清理 | [混合删除、引用保护、回滚和文件占用恢复](replay.md)通过。恢复入口在新进程执行，未重启业务服务器。 |
| AC06 空间核算 | [掩膜、矩阵、面积和导出位置](replay.json)核验通过。本组样例与 GDAL 默认结果的 961 个编码差异集中在等距列，按观察到的规则可复现。 |
| AC07 下载与报告 | 当前及历史入口、三种单位和[下载中断清理](zip-disconnect.txt)已验证。[大图报告](capacity.md)会影响其他用户查询。关闭再重开有一次超过 120 秒未返回。 |
| AC08 环境与性能 | [自动化检查](replay.md#自动化检查)及[三阶段对照](performance.md)已完成。首轮跳过项已补跑。D06 生产延迟预算待决定。 |
| AC09 架构与迁移 | [测试迁移清单](test-inventory.md)、[导航和缓存](accounts-replay.json)、前端构建、无 Torch Web 及两个独立 Worker 入口已核对。 |
| AC10 模型平台 | [外部包构建、切版和历史追溯](versions-replay.json)已验证。14 个生产模型均完成[小样](production-replay.json)和[整图推理](fullsize.json)。未评估算法精度。 |

更高档大图并发和实际办公网未测，详见[压测范围](capacity.md)。016～018 整库回退及生产回退未执行，详见[部署与回退边界](#迁移与回退)。本单记录系统验收结果，已知故障仍待处理。

## 基准与范围

两仓分支 `chore/54-system-acceptance`。前端 `0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc` 加影像组合函数归位，后端 `f303d2288124e28d7a6e3feec29221f28531c34e`。精确差异见下表，均为受验工作区。前端报告在前端仓库 `docs/issue-54-system-acceptance.md`。

| 核对项 | 结论 |
|---|---|
| V01 → V02 | #53 前端与本轮基准相同，后端从 `4d2cf35f` 到 `f303d228` 只新增 #53 证据。F07 的 `66f8117` 和 S13 的 `6e461b52` 已在受验分支中。补查证据见下文。 |
| 前端 | 两个 `useImageCatalog*` 从组合函数根目录移入 `src/composables/image/`，内容不变。六处导入同步，涉及影像目录、选择表、比对、识别、分类和二值页面。按最终路径重跑统一检查与真实页面。 |
| 后端 | 产品代码未变。首次删除样例收到 422，原因是隔离工具把影像放在工作目录的 `images/`，不在正式清理根目录内。修正[验收入口](../../../tests/acceptance/model_worker_acceptance.py)使用 `services.image.storage.IMAGE_DIR`，再用新库和新副本复验。首轮全量检查早于工具调整。调整后复验了初始化、删除、注销和清理，并完成[后端全量回归及补测](replay.md#自动化检查)。 |
| 范围 | #19～#53 的 35 张前置工单已关闭。索引逐条覆盖 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) 的 56 条故事、42 条规则、47 项决策、十主题 105 条分项要求。条款关联数不作为测试通过数。未引入新功能、算法或生产迁移。 |

## 首轮分级执行

以下为首次执行时的现场记录。原 49 项容器测试已在[追加检查](replay.md#自动化检查)中跑齐。此前沿用专项记录的场景，以追加复验的实际范围为准。

Windows，Node 24.13.1、npm 11.16.0，Web Python 3.11.17，PostgreSQL 15.13、PostGIS 3.5，Docker 29.10.1，RTX 5060 Ti。下列命令从对应仓库根目录执行。

| 层级与入口 | 实测与证据 |
|---|---|
| L1 前端 `npm.cmd run check` | [432 通过，0 失败、0 跳过](fe-final.txt)。类型检查、Oxlint、ESLint、构建通过。Vite 仍提示大分块。 |
| L1/L2 后端 `python -B -X utf8 scripts/verify_torch_free_backend.py --level all tests -q -rs --disable-warnings --tb=short` | 沙箱连接 PostgreSQL 超时，获准后同命令使用随机隔离库。[1,036 通过，53 跳过](be-full.txt)，1,315 条警告。Web 无 Torch 启停、迁移、pytest 和清库均通过。 |
| 正式包 `python -B -X utf8 scripts/verify_torch_free_backend.py --level daily tests/model/test_external_model_packages.py -q -rs --tb=short` | 按[分级指南](../../../docs/backend-checks.md)显式传入 DeepLab Xception 1.0.0、LCD-Net、HANet、Changer 各 1.1.0 的归档路径。[补测四项通过](archives.txt)。全量原始跳过数保持不变。首轮其余 49 项未执行，后续启用真实容器矩阵后已全部补齐。 |
| L3 浏览器与 Worker | Chrome 无头 1680 × 1080，Vite 生产构建，保留项目代理规则，API 指向 8254、8256 或复验用的 8264。真实登录，无模拟 API。使用应用独立的构建和推理进程。下列结果单列，不抵扣容器矩阵。 |

复现主链路时，使用 [#53 的 A53～D53 裁片定义](../platform-acceptance/README.md#受验环境)。以生产构建配合临时代理，后端按以下顺序执行。数据库、影像和模型资产仅使用本轮临时副本。为 A～D 发布临时 GeoServer 图层是单独的验收准备步骤，工具本身不发布。每次上传或提交后再执行对应的 Worker。未输出进程凭据。

```powershell
$d = '../.tmp/issue-54-acceptance/live'
python -B -X utf8 tests/acceptance/model_worker_acceptance.py --directory $d --port 8254 --image "$d/A53.tif" --image "$d/B53.tif" --image "$d/C53.tif" --image "$d/D53.tif" serve
# 在另一个后端终端设置相同的 $d 并确认该目录属于本轮临时库
python -B -X utf8 -m model_worker --env-file "$d/worker.env" --config model_worker/runtime-profiles.build.json --work-dir "$d/build-jobs" --once
python -B -X utf8 -m inference_worker --env-file "$d/worker.env" --config model_worker/runtime-profiles.inference.json --work-dir "$d/inference-jobs" --once
python -B -X utf8 tests/acceptance/model_worker_acceptance.py --directory $d stop
# stop 只发送停止信号。等待运行 serve 的终端正常退出，再执行下行核验
python -B -X utf8 tests/acceptance/model_worker_acceptance.py --directory $d check
```

## 联合验收矩阵

本表的“本轮”指首轮实际操作及注明的切版复验。后续补测与大图问题请查阅[追加记录](replay.md)。“沿用”引用原记录的受验版本、预期、实测和局限。未执行项不计为本轮通过。

| 场景 | 输入与预期 | 本轮观察 | 结论和补充证据 |
|---|---|---|---|
| AC01 账号 | 普通用户直达管理页应被阻止，升级后可进入，换号与注销服从当前身份 | [普通用户被重定向](readerDenied.png)，升级重登后看到两个管理员。改名刷新保留。排队时一次注销返回 [409](blocked.png)，刷新仍登录。新隔离库注销普通账号返回 200 | 所测通过。注册、换绑、找回、改密和旧会话沿用 [S10](../account-services/README.md)、[#24](https://github.com/arthuryin1314/change_detection/issues/24#issuecomment-7834411135)，该轮未发送短信，后续[实发一次注册短信并确认收到](sms-delivery.json)。 |
| AC02 影像和模型 | 搜索、预览、交换比对不串用，版本切换保留旧任务 | 四条筛选为一条，[A53/B53](compare.png) 交换变为 B53/A53，重置清空，两角色隔离。四幅 WMS 返回 200 PNG。C53/D53 在 1.1.0 排队 | 已验操作通过。影像增改、模型目录失效沿用 [#28](https://github.com/arthuryin1314/change_detection/issues/28)、[#27](https://github.com/arthuryin1314/change_detection/issues/27)。切版复验通过，见 AC10。 |
| AC03 分类对比 | A53 已完成，B53 缺结果，第二会话应等待，完成后双复用 | [560ce652 新建后期](mix.png)，[dfd0628a 等待后期](shared-stage2.png)，169fcdca 双复用。三请求均绑定结果 1。内部 3 为合并记录。实际只产生两次单期推理 | 所测通过。[矩阵完成](matrix2.png)。双补算、故障和重试沿用 [V01](../platform-acceptance/README.md)、[S14](../classification-progress/README.md)。矩阵与生成文件瞬时阶段见 #32/#49。 |
| AC04 二值 | A53/B53 新任务完成后再提交应复用，能通过历史找回 | LCD-Net 1.1.0 首次 202，[推理完成](binary.png)，再发 200，均为 e9ed240d，历史可下载 | 所测通过。损坏 409 与还原沿用 [V01](../platform-acceptance/README.md) 和 [S16](../result-integrity/README.md)。 |
| AC05 历史与清理 | 被引用结果不可删，清理本人影像不影响另一账号 | [两条识别均排除](delete-identification-history.png)。分类和二值混合预览可删两条，未确认。修正样例后，第二账号四幅先删一幅，刷新剩三幅，注销返回 deleted_images=3，第一账号仍见四幅 | 初测 422 已定位并复验通过。并发、确认、重启和回滚见 [S11](../history-cleanup/README.md)、[S13](../account-closure/README.md)。 |
| AC06 空间 | EPSG:4528，前期 512²、1 米，后期 640²、0.8 米，按共同有效区核对 36 格和空间位置 | 共同有效 254,464，变化 52,387，未变 202,077。二值变化 8,270。详见下文 | 本组通过。等距差异单列，另见 [S16 手算样例](../result-integrity/README.md)。 |
| AC07 导出 | 当前和历史下载内容应一致，切换单位不重算 | 两入口分类 ZIP 和二值 GeoTIFF 分别逐字节一致。三个 ZIP 成员与单下载一致。识别 GeoPackage 76 个要素几何属性一致。四份 PDF 可解析并含对应模型和两期影像名 | 所测通过。三单位、缺件、权限、URL 释放与中断沿用 [#33](https://github.com/arthuryin1314/change_detection/issues/33#issuecomment-7901426295)、[S16](../result-integrity/README.md)、[S15B](../zip-concurrency/README.md)。 |
| AC08 性能 | 按原始、迁移后未优化和优化后三阶段比较历史及 ZIP | 从六份 JSON 重算。100 条历史每页 SQL 为 203、203、5。当前 ZIP 双并发期间轻量请求中位数从迁移后 1,620.314 ms 降至 4.882 ms | [同环境对照成立](performance.md)。未用裁片耗时替代基准，D06 生产预算待决定。 |
| AC09 工程 | 两仓能发现测试，入口、菜单、旧链接、缓存与独立进程保持可用 | 统一检查成功，历史详情刷新可继续下载，Web 与两类 Worker 均独立启动。统计分析仍是原占位页 | 本轮入口通过。原链接、菜单和缓存另见 [#25](https://github.com/arthuryin1314/change_detection/issues/25)、[#31](https://github.com/arthuryin1314/change_detection/issues/31)。 |
| AC10 模型 | 在无原模型源码目录环境通过页面接入两类外部 ZIP、推理、导出、切版 | EfficientViM 1.0.2、LCD-Net 1.1.0 构建 AVAILABLE，GPU 小样有效像素 62、44。对应 18 项运行资产核对通过。教程下载 9,695,717 字节与归档 SHA256 相同。首轮三条推理成功，第四条排队 | 独立复验中，两类模型均成功切版，四个版本均可用，六条推理全部成功。见[复验记录](switch-trace.json)。已有生产资产恢复与挂载抽查沿用 [#53](../platform-acceptance/README.md)。 |

## 模型切版复验

2026-12-21 使用新隔离库，沿用上面的 Worker 配置和 2,048 MiB 显存门槛。按 [#53](../platform-acceptance/README.md) 增加与 A53 同网格的 E53，启动时再传入 `--image "$d/E53.tif"`，另设工作目录和端口 8264。为覆盖已有版本，特意将两个模型切到较低版本。两次页面切换请求均返回 200，仅影响隔离库。

| 业务 | 观察与证据 |
|---|---|
| 模型入库 | 依次上传 EfficientViM 1.0.2、LCD-Net 1.1.0、EfficientViM 1.0.1 和 LCD-Net 1.0.0。四次构建均为 AVAILABLE，GPU 验证有效像素分别为 62、44、62、61。核对 35 项运行资产。分别校验 ZIP 内权重文件的 SHA256 和平台按路径与文件摘要计算的权重标识。 |
| 排队中的二值任务 | C53/D53 [排队](oldPending.png)后再切换。切换前后作业 `a544d813` 均为 QUEUED，仍绑定版本 2。切换后才启动 Worker，[完成](oldCompleted.png)时仍用 LCD-Net 1.1.0。 |
| 新任务 | A53/E53 从 1.1.0 的 `38f782e7` 变为 1.0.0 的[新任务](switchedLCD.png) `8c99d6c0`。两次均为 8,270 个变化像素，按任务和版本记录确认没有错用历史结果。A53 [重新识别](switchedSingle.png)使用 EfficientViM 1.0.1。 |
| 历史与导出 | 切换后识别和分类对比历史仍显示 1.0.2，二值历史仍显示 1.1.0。原始下载与切换前后两次历史下载的二值 TIFF、分类 ZIP 各自逐字节一致。单期 GPKG 的 76 个要素几何与属性一致。六份 PDF 均可解析，影像名和模型名正确，未要求 PDF 字节相同。 |

[复验追踪](switch-trace.json)中 `switch_observations` 记录切换前后和执行后的状态，`jobs` 列出六条成功作业，`files` 记录 24 份文件的摘要。与[首轮快照](trace.json)分开计数，两库编号互不关联。

## 空间核算与运行限制

以 Rasterio 独立读取原图和分类成果，核对 CRS 语义、尺寸、仿射和三波段共同有效掩膜。两幅单期面积相对独立椭球结果均差不到 0.001 m²。共同区独立面积 254,398.746546 m²，矩阵合计 254,398.746414 m²。转移图从前期零基列 14 起裁为 498 × 512，含 512 个无效像素。分类和二值矢量分别为 501 和 45 个要素，按前期网格栅格化后与各自变化掩膜逐像素一致。详见 [trace.json 的 gis、files 和 comparisons](trace.json)。

与 GDAL 默认最近邻相比，961 个编码差异均在横向等距列。沿用 [V01 对本样例的等距取值](../platform-acceptance/README.md#问题与限制)，可逐像素复现转移图。未推广到其他网格，未调整算法。已明确失败后刷新清空选择和重试入口仍为已知限制，和暂停刷新分开记录。

首轮单期首次 Worker 返回 processed=false，页面等候 16 秒未见完成按钮，脚本超时。后来空闲显存达到 2,063 MiB，原任务执行成功，页面再次提交返回原结果。追加版本验证期间显存持续低于 2,048 MiB 准入线。关闭本次空闲浏览器后仍不足，确认没有对应容器后停止等待中的构建进程并清除其临时副本。快照中第三次构建为 VALIDATING，C53/D53 作业为 QUEUED，均未计成功。未降低准入条件。首轮未逐一推理全部生产版本，也未复测整幅大图和 #37 的并发问题。后续已完成[14 个生产模型的整图推理](capacity.md#14-个生产模型的整图推理)和[大图并发复验](replay.md#大图并发复现)。未实测单个任务等待一小时的情况。

含切版复验在内，三次独立隔离站点均正常退出，stop/check 确认临时库、运行资产、凭据、作业目录和容器已清理。GeoServer 临时工作区删除返回 200，复查 404。截图、选定检查结果与脱敏追踪文件随报告归档，原始影像、临时脚本和下载原件未纳入仓库。

[#37 大图并发记录](../model-archive/joint-acceptance.md#边界与并发)中的两个现象仍需保留。生成 PDF 时另一页状态轮询曾返回 500，刷新后可恢复，代理中断原因未定位。转移图计算期间读取被锁定的分类图曾返回 409，计算结束后可再次读取。两者在迁移前也有记录。[追加大图操作](replay.md#大图并发复现)已在当前版本复现这两项。

## 决策、历史回归与交接

| 项目 | 回归依据 |
|---|---|
| B01～B03 | [会话迟返与并发](https://github.com/arthuryin1314/change_detection/issues/23)、[短信无效回执](https://github.com/arthuryin1314/change_detection/issues/24)及 [L1 用例](fe-final.txt)。 |
| B04、D01 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) 记录 404 停止、暂停刷新零自动请求、原编号继续及新编号主动重提。 |
| B05 | [#31](https://github.com/arthuryin1314/change_detection/issues/31) 列表显示已完成，打开详情才检查可用性，损坏不会自动推理。 |
| B06、D03、D04 | [S12](../task-admission/README.md) → [F07 正式接收](https://github.com/arthuryin1314/change_detection/issues/26#issuecomment-7901279590)。三类在途任务阻止注销，注销超时仅核实一次，401 不代表注销成功。S13 补验[真实图层删除和失败恢复](https://github.com/arthuryin1314/change_detection/issues/48#issuecomment-7886310053)。 |
| D02、D05 | [S12](../task-admission/README.md) 核对同编号重放、输入冲突、回滚不绑定、首次有效受理冻结版本。跨编号仅按业务身份和在途条件复用。[S14](../classification-progress/README.md) → [F13 接收](https://github.com/arthuryin1314/change_detection/issues/32#issuecomment-7901116690) 覆盖两期来源、失败刷新及重试。 |
| T10 | [S16](../result-integrity/README.md) → [F14 接收](https://github.com/arthuryin1314/change_detection/issues/33#issuecomment-7901426295) 覆盖两类报告三种单位、默认、非法 422、缺件及恢复。 |
| P01、P02、D06 | [性能表](performance.md)含采样环境和失败数。生产时限和负载未给定，不承诺具体延迟或提升比例。 |

## 迁移与回退

- 原前端 28 个测试文件中 27 个有同名落点，角色测试拆为五份。后端原 72 个文件中 59 个同名保留，4 个随旧链路退役，9 个由外部模型专项或平台测试接替。详见 [F01](https://github.com/arthuryin1314/change_detection/issues/19)、[F03B](https://github.com/arthuryin1314/change_detection/issues/22)、[S01](../checks/README.md)、[S02](../platform-tests/README.md)、[S03](../retire-legacy-inference/README.md) 和 [S05](../shared-test-fixtures/README.md)。文件数不代表断言完全等价。
- [S04](../model-archive/README.md) 与 [S08](../runtime-config/README.md) 记录模型脚本、旧资产与配置清理去向。有效环境与正式模型保留。本轮更新了 #74 的分支指引及验收入口说明。配置恢复按 S08 先核对两类 Worker，回退代码不会恢复删除的文件。
- 存量库须先升级结构，再启用依赖新列的 Web 和 Worker。016～018 有[旧数据升级记录](../../../docs/ticket-96-acceptance.md)，未验证其整库回退。账号旧密码可继续校验，回退应用须兼容新密码格式。恢复清理任务时应保留 S13 的文件身份核对。
- [019、020](../classification-progress/README.md#部署与回退) 各有隔离回退与再升级测试。撤销结构前先停止依赖新增列的进程，按 020、019 逆序处理，新增的两期来源和执行阶段会丢失。回到 D01 之前的前端可能重新轮询暂停请求。未执行生产回退、整套旧版部署或新旧构建同源滚动切换。
