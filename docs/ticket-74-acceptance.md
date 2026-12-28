# 前端工单 #74 · 从个人任务页移除失败记录

本节对应 [D12](https://github.com/arthuryin1314/change_detection/issues/74) 和 [父规格 #57](https://github.com/arthuryin1314/change_detection/issues/57)。下方保留后端同号工单的双模式菜单和统一历史验收记录。

## 版本和范围

两仓分支均为 `feature/74-remove-failed-tasks`，沿用 [#73 个人任务与消息](ticket-73-acceptance.md) 的个人任务、尝试记录和登录校验。

| 仓库 | 起点 | 功能提交 |
| --- | --- | --- |
| 前端 | `42e9d757` | `4466fd1d` |
| 后端 | `3ebdca60` | `01c6fb00`，预览并发修正 `53c7386c` |

用户从任务页列表或详情移除**本人的一整项失败任务**，包括该任务的多次尝试。预览会列出任务编号、类型、提交时间和受影响原图。只有该任务实际关联着已成功保存的单期识别历史时，才列出保留成果。取消不提交，确认后无法再从该记录重试。保留原图和旧消息，不另发消息。

| 操作 | 接口和结果 |
| --- | --- |
| 预览 | `POST /api/tasks/{task_id}/removal-preview` 返回 `images`、`retained_results` 和有效期 15 分钟的 `confirmation_token` |
| 确认 | `POST /api/tasks/{task_id}/remove` 提交该令牌。后端在账号锁内复核任务、状态和预览，成功返回 200，`data` 为 null |
| 不能继续 | 会话失效返回 401，他人或不存在的任务返回 404。非失败任务、独占单期尚未结束、预览失效分别返回 409 和 `TASK_NOT_REMOVABLE`、`TASK_REMOVAL_PENDING`、`TASK_REMOVAL_PREVIEW_EXPIRED` |

个人任务服务协调事务，分类对比复用 #63 的提交删除标记。按影像编号核对关联使用 [list_image_references](../crud/image/references.py)，以单期来源、对比前后期和二值输入中的编号为准。同一项重试或合并占位不另计，独立保存的成果继续占用原图。查询供后续原图保护流程使用。

## 旧记录核对

现有开发库仅用只读快照提取关联与状态。在一次性 PostGIS 副本中，对 #73 的 027、028 迁移执行升级、重复升级、回退后重建。三轮都得到 20 项任务，其中单期成功 14 项、旧失败 1 项，分类对比成功 3 项、二值成功 2 项。另有 3 条分类对比合并占位，未单列为失败任务。三轮都未补发历史消息。[分组和回填结果](../evidence/ticket-74/d12/upgrade.json)

本单不新增表、列或迁移。现场存量只用于分组核对，移除操作全部在隔离测试库执行。

## 真实浏览器联调

Chrome 连接本地 Vite 构建、FastAPI 和一次性 PostgreSQL/PostGIS。两名临时员工分别登录，使用合成影像和构造的业务记录。下表的引用数由真实查询读取，网络请求走实际接口。[请求状态、引用及文件核对结果](../evidence/ticket-74/d12/browser-evidence.json)

| 场景 | 操作及实测 |
| --- | --- |
| 同图两项失败 | [缺版本旧任务](../evidence/ticket-74/d12/01-legacy-details.png)重试返回 409，仍可预览移除。[取消](../evidence/ticket-74/d12/02-cancel-preview.png)后引用数保持 2，移除旧任务后[只剩新任务](../evidence/ticket-74/d12/03-one-task-remains.png)，再移除新任务后为 0 |
| 提交编号 | 旧任务首次、重试、合并三个编号的查询和重新提交均返回 410 `CHANGE_RESULT_DELETED`。重放未新增消息或作业 |
| 独立成果 | 预览后补入对比实际使用的单期成果，[旧确认被拒绝](../evidence/ticket-74/d12/04-stale-preview-recover.png)。[重新预览列出保留成果](../evidence/ticket-74/d12/05-retained-independent-result.png)，移除后该期引用由 2 降至 1，另一期从 1 降至 0。识别历史仍返回 200，文件可用，两份成果校验值未变 |
| 单期、二值和旧消息 | 单期引用由 1 降至 0，二值两期各由 1 降至 0。十幅原图校验值不变，七条消息和七条受理登记保留，专属失败作业移除后作业总数从 5 降至 3 |
| 权限和并发 | 排队、运行任务直接确认均为 409。他人预览和确认均为 404。[另一标签页先移除](../evidence/ticket-74/d12/06-already-removed-in-second-tab.png)后再次确认返回 404。退出后旧窗口确认返回 401，切换账号无法查看前一账号的任务 |
| 失败对比仍有一期在处理 | 在独立样例中控制后期作业依次进入排队、运行、失败待清理，三次均[提示稍后重新预览](../evidence/ticket-74/d12/07-later-period-cleanup-pending.png)，两期引用各为 1。清理后[在原窗口重新预览](../evidence/ticket-74/d12/08-later-period-cleanup-completed.png)并确认，两期引用各为 0，原图校验值未变 |

浏览器未报告页面错误。作业状态由隔离数据和生产状态转换方法控制，真实 GPU 另在后端容器测试中核对。临时联调库、影像和登录凭据已清理。

## 审查和回归

前端最终 `npm run check` 通过，589 项测试，零跳过。vue-tsc、Oxlint、ESLint 和生产构建通过。Vite 仍提示部分产物超过 500 kB。

后端[任务移除专项](../tests/personal_tasks/test_removal.py)覆盖真实受理、重试与确认交错、合并时不同的单期计算、共享作业保留、专属作业收尾、旧版本和过期确认。审查中发现独占的后期识别尚未结束时过早移除会留下无入口的引用。修正后先等待收尾。其他任务仍在使用的共享作业保留。合并关系按实际接收计算的任务判断，即使原重试编号已被标记删除，仍能正确核对引用。

浏览器复验覆盖了预览后新增独立成果、重新预览与确认。随后在隔离 PostgreSQL 专项中进一步控制后台作业在同一次预览的两次查询之间结束。原实现会漏列刚发布的成功成果。`53c7386c` 修正后该次预览返回 409，新预览列出成果，移除后仍可读取历史。作业失败并完成清理时可以正常移除。此交错使用实际 Worker 流程和测试容器替身，未在浏览器中人为制造。

Ruff 和 Git 差异检查通过。对 10 个改动的生产 Python 文件进行 mypy 检查，与起点同样有 5 条 SQLAlchemy 类型诊断，涉及 `crud/change/results.py` 和 `crud/identification/results.py` 的 `rowcount` 及 `or_`。单独检查修正后的任务移除服务通过。

### 后端全量与补充回归

使用无 Torch 的 Web 环境，按模型归档清单核对 Xception、LCD-Net、HANet 和 Changer 四个正式包的 SHA-256，开启容器测试。首轮执行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`，测试期间仍在修正合并占位的引用查询。进程已加载旧版 `crud.change.results`，延迟导入新版引用查询时无法找到新增的 `comparison_has_reference_owner`。首轮 1,349 项中 1,345 项通过，4 项移除测试均报此导入错误。

随后用新进程按同轮分批核对。每批都通过无 Torch Web 启停、迁移和隔离库清理。

| 批次 | 结果 | 范围 |
| --- | --- | --- |
| review | 118 通过 | 个人任务、历史删除、任务通知、无 Torch 导入与分类对比受理工作流 |
| race | 28 通过 | 最终代码的个人任务与任务通知，包含首轮失败的 4 项和新增的 6 项移除用例 |

按最终收集的完整用例名和参数去重，**1,355 项均有通过记录，无跳过、缺失或遗留失败**。正式基线 53 项包括正式包 4 项、模型 Worker 容器 21 项、正式包容器 8 项、推理容器 16 项和使用正式包的独立 Worker 4 项，均通过。本机使用 RTX 5060 Ti。验收后未发现本轮临时数据库或测试容器残留。[首轮失败、补验、增量与正式基线逐项清单](../evidence/ticket-74/d12/checks.json)

## 后续工单

- #84、#85 接入单期和二值提交编号后补验旧编号重放。本次 410 结论适用于已经支持提交编号的分类对比。
- #91、#94 负责取消、停止及新增状态的保护，#92、#101 负责实际部分完成历史及删除流程。#102 接入原图实际删除和最终保护，#108 补验旧消息链接，#110 统一核对三类业务。

---

# #74 双模式菜单和统一历史手动验收

原 #74 使用前端 `feature/74-change-modes-ui` 和后端 `feature/74-unified-change-history`。复验时使用待交付的前后端版本并记录两仓提交，[#54 系统验收](../evidence/spec-17/system-acceptance/README.md)列出了本次基准。前端的 `/api` 代理默认指向本机 8000 端口。业务环境从交付前检查开始。三种二值模型都要有已验证的生产版本，分类对比还需要一个可用的地物识别生产模型。

## 在业务环境做交付前检查

在后端仓库根目录使用安装了后端依赖的 Python。业务构建使用 `model_worker/runtime-profiles.build.json`，基础验证超时 90 秒，镜像构建超时 600 秒。业务推理使用 `model_worker/runtime-profiles.inference.json`，大图推理超时 3600 秒。批准镜像和资源限制沿用原配置。`model_worker/runtime-profiles.example.json` 供示例和隔离验收使用。两条业务启动命令均显式读取部署方准备的本机 `.env`，该文件由 Git 忽略。

部署或更新批准配置后，运行以下只读预检。它从 `.idea/runConfigurations/model_build_worker.xml` 和 `model_inference_worker.xml` 分别读取实际启动参数，校验业务库中每个当前生产版本的技术状态、清单、依赖哈希、框架、CUDA 和固定镜像摘要。缺少指定模型的生产版本、版本不可用或批准项不匹配时，命令返回非零退出码。

```powershell
python -X utf8 -m scripts.model_worker_preflight --run-config-dir .idea/runConfigurations `
    --require-model 'DeepLabV3+（Xception）' --require-model LCD-Net --require-model HANet --require-model Changer
```

检查输出中的构建、推理配置路径分别与上述两份正式配置相符，且推理超时为 3600 秒。两份 PyCharm 配置使用同一个业务环境文件。没有 PyCharm 启动配置时，用下方命令预检。预检路径应与对应启动命令一致。

```powershell
python -X utf8 -m scripts.model_worker_preflight --env-file .env `
    --build-config model_worker/runtime-profiles.build.json `
    --inference-config model_worker/runtime-profiles.inference.json `
    --require-model 'DeepLabV3+（Xception）' --require-model LCD-Net --require-model HANet --require-model Changer
```

Worker 在启动时读取批准配置。预检通过后按部署流程重启受影响的 Worker。使用 PyCharm 时，配置为在项目根目录按模块启动 `model_worker` 和 `inference_worker`，分别传入下方对应的参数。使用命令行时，在两个终端各运行一条。

```powershell
python -X utf8 -m model_worker --env-file .env `
    --config model_worker/runtime-profiles.build.json --work-dir .tmp/model-build-jobs
python -X utf8 -m inference_worker --env-file .env `
    --config model_worker/runtime-profiles.inference.json --work-dir .tmp/inference-jobs
```

确认 API 和两类 Worker 均已运行后，从业务二值检测页面给 LCD-Net、HANet、Changer 分别提交同一对正式验收影像。验证新部署时，为每个模型选用在该账号下尚无成功结果的影像组合。页面提示复用结果时，这次操作验证历史读取。三条新任务都成功后，从本人历史逐条核对实际版本、阈值、共同有效范围、二值图和 GeoTIFF 下载。下文的暂停 Worker、切换生产版本等操作在隔离环境进行。

### 用正式配置复验两类 Worker

使用现有无 Torch 检查入口，在一次性 PostgreSQL/PostGIS 库中运行真实 GPU 容器。准备已批准镜像，将下面两个 ZIP 路径替换成正式归档的 DeepLabV3+ Xception 和 LCD-Net 模型包。在单独的 PowerShell 终端执行，验收结束后关闭该终端，后续默认检查继续使用原终端的环境设置。

```powershell
$env:RUN_CONTAINER_INTEGRATION = '1'
$env:WORKER_XCEPTION_PACKAGE = (Resolve-Path 'DeepLabV3-Xception.zip').Path
$env:WORKER_LCD_PACKAGE = (Resolve-Path 'LCD-Net.zip').Path
python -X utf8 scripts/verify_torch_free_backend.py --level postgres `
    tests/inference/test_standalone_workers.py -k formal -q
```

预期迁移和 ORM 两种建表方式下的 4 项均通过、0 项跳过。构建 CLI 直接读取正式构建配置，从上传队列取任务，核对版本变为 `AVAILABLE`、构建诊断显示严格权重加载通过。推理 CLI 直接读取正式推理配置，从业务队列取任务，核对 `SUCCEEDED`、保存的版本和栅格网格、类别或二值掩膜。该步骤覆盖地物识别和二值检测的正式模型链路，业务库预检及页面验收按上文分别执行。

### 从失败任务定位原因

页面提示当前服务未配置模型所需运行环境时，管理员先对照上面的预检输出检查该模型匹配的推理配置，再确认 Worker 已加载它。两期影像无共同有效像素时，用户可按页面提示重新选影像。

若出现对齐校验失败，管理员用页面状态接口返回的 `task_id` 在业务库执行下面的参数化只读查询。用返回的 `id` 检索推理 Worker 日志，可找到同一次失败。

```sql
SELECT id, failure->>'code' AS code, failure->'alignment' AS alignment
FROM inference_jobs
WHERE binary_result_id = :task_id;
```

`alignment.source` 指前期、后期或两期处理阶段（`before`、`after`、`pair`）。`checks` 列出失败项，例如 `crs`、`transform`、`shape` 或有效掩膜异常。旧任务或未取得容器诊断的任务可能没有明细；重试会清空上一轮数据库失败记录，需保留历史时可按任务 ID 查看已保留的 Worker 日志。

## 在本机准备隔离环境

已有隔离环境可直接从“隔离环境页面操作”开始。下面的小图样例使用仓库提供的批准配置，数据库使用隔离工具生成的 `worker.env`。请单独记录这次隔离验收的结果。

1. 在后端仓库根目录启动隔离服务。使用空闲的 8000 端口，沿用 #73 的临时 PostgreSQL/PostGIS 库、角色和真实鉴权。工具为两个账号各登记一份影像。在影像管理页面可把不同记录的拍摄日期设成同一天。

   ```powershell
   $py = 'E:/anaconda3/envs/change-detection-web/python.exe'
   $samples = 'E:/change_detection/模型库/变化检测/ticket-72-acceptance'
   & $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket74-manual --port 8000 --image "$samples/before.tif" --image "$samples/after-partial.tif" --image "$samples/after-empty.tif" serve
   ```

2. 在前端仓库运行 `npm run dev`，打开它输出的地址。隔离管理员手机号为 `13900000058`，另一个测试账号为 `13900000059`。隔离账号登录说明见 [#73 验收手册](ticket-73-acceptance.md#启动验收服务)。
3. 在“模型仓库”分别登记 LCD-Net、HANet、Changer 的 `1.1.0` 正式包，以及 DeepLabV3+ Xception 地物分类包。在后端另开终端运行构建 Worker，再到“版本状态”确认相应版本已设为生产版本。

   ```powershell
   & 'E:/anaconda3/envs/change-detection-web/python.exe' -X utf8 -m model_worker --env-file .tmp/ticket74-manual/worker.env --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket74-manual/build-jobs
   ```

4. 首次测试重复提交时，先让推理 Worker 保持停止。完成下面第 2 步的重复提交后，在后端另一终端启动它并保持运行。

   ```powershell
   & 'E:/anaconda3/envs/change-detection-web/python.exe' -X utf8 -m inference_worker --env-file .tmp/ticket74-manual/worker.env --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket74-manual/inference-jobs
   ```

## 隔离环境页面操作

1. 展开“遥感影像分析模块 → 变化检测”，分别进入“地物分类对比”和“二值变化检测”。各选一个可用模型，先把同一条记录选作前后期，检查页面提示重选且不能开始。改为同日的两条不同记录后，可以提交。
2. 在二值页选 `before`、`after-partial` 和 LCD-Net，点击“开始检测”。刷新页面，按原顺序重选再提交。两次提交应显示相同进度，浏览器网络面板中两次提交响应的 `task_id` 应相同。离开页面并启动推理 Worker，完成后从“变化历史 → 二值变化检测”打开任务。用相同输入再次提交可从结果页打开原结果，历史中应只有一条该模型和输入组合的记录。
3. 用同一对输入分别提交 HANet、Changer。三种模型都要在结果页和历史详情核对实际版本、阈值、共同有效像素及图例，并各点击一次“下载 GeoTIFF”。使用 GIS 读取栅格，或用下表所列参考图逐像素和逐网格比较。
4. 把后期改为 `after-empty`。完成后应提示“两期影像没有共同有效区域，请重新选择影像”。该任务不计入成功历史。换用另一个账号，统一历史应只列该账号的结果；访问复制来的他人二值详情链接也不能读取结果。
5. 仅在隔离库给 LCD-Net 追加并验证归档的 `1.0.0`，切换生产版本。重新进入二值页确认下拉框显示 `1.0.0`，再打开先前的历史确认保存的版本仍为 `1.1.0`、阈值为 `0.5`。
6. 在分类页选择地物模型和两条影像，点击“开始检测”。检查两期分类、转移主图、六行六列的原始矩阵。若要复验零变化，可先在影像管理中登记同一 TIFF 的另一个记录，再选择两条记录提交。两个结果入口都应显示“检测完成，未发现变化（0 个图斑）”，同时保留对应的成功历史。
7. 在“变化历史”切换“全部模式”“地物分类对比”“二值变化检测”。在保有旧分类记录的验收库中，用旧链接 `/changeDetection/change-history?resultId=<数字>` 重新打开原矩阵。对地类总面积相同但互换位置的样例，应看到两个方向的非对角单元格有值。全新隔离库起始没有旧记录，旧格式矩阵和空间互换亦有受控回归用例。
8. 隔离复验结束后，停止这次启动的前端和两个 Worker。在后端根目录执行以下命令，等 `serve` 终端退出，再执行第二条核对清理结果。

   ```powershell
   & 'E:/anaconda3/envs/change-detection-web/python.exe' tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket74-manual stop
   & 'E:/anaconda3/envs/change-detection-web/python.exe' tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket74-manual check
   ```

## 本次页面实测

三种正式包使用同一隔离环境、独立 GPU Worker 和原包验收的部分重叠输入。`before.tif` 与 `after-partial.tif` 已核对与 #71、#72 原文件相同。表中每一项都从结果页和历史详情分别下载，并与参考 TIFF 比较像素、有效掩膜、CRS、仿射变换和尺寸。还检查了两个页面实际显示的 PNG 像素及透明通道。

| 模型 | 详情版本 | 阈值 | 有效 / NoData 像素 | 对照参考图 |
| --- | --- | --- | --- | --- |
| LCD-Net | 1.1.0 | 0.5 | 139 / 181 | #71 的 `lcd-net-result.tif`，两个入口均一致 |
| HANet | 1.1.0 | 0.5 | 139 / 181 | #72 的 `hanet-partial-mask.tif`，两个入口均一致 |
| Changer | 1.1.0 | 0.5 | 139 / 181 | #72 的 `changer-partial-mask.tif`，两个入口均一致 |

三个下载均为 EPSG:32650、20 列 × 16 行、1 米像素，左上角坐标为 (500000, 3200000)，NoData 为 255。三个参考图的有效像素都为 0，因此实测预览由黑色与透明两部分构成。白色变化像素另由已知含 0、1、255 的回归样例核验。

DeepLabV3+ 使用同日、同内容的两个独立影像记录完成分类对比，结果页和历史均显示零变化，共同有效面积为 319 平方米。隔离库还写入了一条旧格式分类历史，其原矩阵的“其他／背景 → 水系”和“水系 → 其他／背景”各为 1 公顷；页面找回了这两个单元格，并显示完整的 36 个矩阵值。另一个账号通过原链接无法读取二值任务。

若手边没有旧数据，可在后端根目录运行以下回归。脚本自行创建并清理临时数据库，覆盖旧矩阵、本人历史、像素颜色、模型版本切换和分类空间互换。

```powershell
& 'E:/anaconda3/envs/change-detection-web/python.exe' -X utf8 scripts/verify_torch_free_backend.py tests/binary_change/test_binary_change_tasks.py tests/change/test_change_registry_workflow.py -q
```

### CGCS2000 真实影像对齐回归

从二值页面提交 2024 年裁剪影像（1 米）与 2025 年裁剪影像（0.8 米），使用 LCD-Net 1.1.0、阈值 0.5 和 3600 秒的大图推理配置。离开提交页后，从统一历史找回并下载 GeoTIFF。下载结果沿用前期网格，EPSG:4528、21,141 列 × 22,649 行。逐块统计得到 474,015,741 个未变化像素、4,762,970 个变化像素和 43,798 个 NoData 像素。抽查的 361 个位置均与原两期影像的共同有效性一致。

快速复验使用 `tests/inference/test_change_alignment.py` 和两份保留原始 GeoKeys 的小图，覆盖 GeoTIFF 重写后的等价坐标系、不同基准、中央经线变化、错位及掩膜不符。

### 本机业务环境的三模型结果

2026-12-04 用户从页面提交同一对裁剪影像，统一历史中可见三个模型的成功结果。只读核对业务库保存的结果快照如下。三个结果的坐标系均为 EPSG:4528。

| 模型 | 实际版本 | 阈值 | 共同有效像素 | 变化像素 |
| --- | --- | --- | ---: | ---: |
| LCD-Net | 1.1.0 | 0.5 | 478,778,711 | 4,762,970 |
| HANet | 1.1.0 | 0.5 | 478,778,711 | 3,905,777 |
| Changer | 1.1.0 | 0.5 | 478,778,711 | 2,015,658 |

本次复核读取已保存记录。上面的逐像素下载对照使用隔离环境中的正式验收样例。
