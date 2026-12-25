# 前端仓库 #66（C1）手动启用、切换、停用及恢复版本

2026-12-25 · [工单 #66](https://github.com/arthuryin1314/change_detection/issues/66) · [父项 #57](https://github.com/arthuryin1314/change_detection/issues/57) 第 06、15 项。本文下方保留后端仓库同号工单的原验收记录。

| 仓库 | 基线 | 实现 | 审查修正 |
| --- | --- | --- | --- |
| 前端 change_detection | b07fa94 | 3b02d92 | 85fa6d3、9fe37b9 |
| 后端 change_detection_backend | 73f1cce6 | b32d7070 | b06b4589、94f83991 |

## 管理员决定新任务用哪个版本

- 验证服务只记录运行检查结果。首次上传、追加版本、验证期间停用旧版后新版通过，均需手动设为当前。运行检查使用测试影像，精度需另行评估。管理员从“进度查看”列选择“查看进度”，默认看到所选版本的中文说明。弹窗不提供排查入口，不展示镜像标识、尝试编号、原始时间与日志。
- 在 `/api/models/{model_id}/versions/{version_id}` 下分别 POST `/production`、`/offline` 和 `/restore`。切换只改变新任务选用的版本。停用当前版本清空指向，不自动选替代。恢复成功后该版本直接成为当前版本。操作前说明对新任务、重试和历史的影响。
- 启用及恢复在模型锁外核对原验证、包、清单和运行文件内容，持锁后复核版本、状态及文件身份。模型锁串行化并发切换。文件缺失或改变时拒绝启用和恢复，不修改原有指向。运行镜像由 Worker 执行前另核实。
- 最近一次停用人编号和时间写入 `offlined_by`、`offlined_at`。重复停用不覆盖，恢复后保留。无管理员外键依赖，历史版本原有空值保持为空。

## 员工选择模型与任务受理

| 入口 | 员工 | 管理员 |
| --- | --- | --- |
| 模型目录 | 名称、用途、标签、当前版本、输入及资源要求、是否可用、适用业务 | 可管理模型及版本，目录另有更新时间 |
| 版本列表、单版直查 | 仅当前版本，无当前版本时列表为空，直查其他版本返回 404 | 全版本，另有框架、验证状态、使用状态及允许的操作 |
| 诊断接口与启停 | 直接调用返回 403 | 仅在查看失败版本时查询失败类型和是否可重新验证，界面显示中文说明 |

字段、允许动作与拒绝码见 [CONTEXT.md](../CONTEXT.md#版本可用性与任务受理66)。按用途筛选的目录先排除资产不可用的版本，再计数和分页。普通目录保留暂不可用的模型。识别、分类对比和二值检测在受理前检查版本文件，锁内复核文件身份。目录和受理可复用同一文件身份的校验结果。启用、恢复和执行仍完整校验内容。

## 浏览器与真实服务联调

本机 Chrome 159.0.8154.113、FastAPI、隔离 PostgreSQL/PostGIS、Docker、RTX 5060 Ti，使用受控模型包和两幅合成影像。[两类角色的响应、动作、任务快照和停用记录](../evidence/ticket-66/c1/live/browser.json)来自真实请求。正式模型包测试另列。联调期间未捕获到页面异常，结束后核对隔离库、Worker 容器与临时端口均已清理。

1. 地物识别 1.0.0 [验证通过，尚未启用](../evidence/ticket-66/c1/live/waiting.png)。启用后用员工账号核对[目录](../evidence/ticket-66/c1/live/employee.png)、[单期识别](../evidence/ticket-66/c1/live/identification.png)、[分类对比](../evidence/ticket-66/c1/live/comparison.png)和[二值检测](../evidence/ticket-66/c1/live/binary.png)的输入要求。仅对隔离样例临时移走权重或等长改写文件，按用途筛选均返回 0 项，还原后重新可选。
2. 原分类对比受理后[切换到 2.0.0](../evidence/ticket-66/c1/live/switched.png)，原版重试仍获 202。为制造可重试失败，两次均在受理后临时移走 1.0.0 权重，让两期推理失败，再还原文件。两条对比记录和四个推理作业对应两次受理，两条记录的版本均为 1.0.0。停用非当前的 1.0.0 后，旧页面再重试返回 [409 MODEL_VERSION_OFFLINE](../evidence/ticket-66/c1/live/retry-denied.png)。
3. [缺件恢复](../evidence/ticket-66/c1/live/missing.png)返回 409，还原后[恢复成功](../evidence/ticket-66/c1/live/restored.png)。再次[停用当前版本](../evidence/ticket-66/c1/live/offline.png)后没有自动切回 2.0.0。旧页面使用此模型新建返回 [409 MODEL_NO_CURRENT_VERSION](../evidence/ticket-66/c1/live/no-current.png)。[验证失败示例](../evidence/ticket-66/c1/live/failed.png)默认显示中文原因和下一步。

## 迁移和回退

已有库使用本分支前需应用 [024](../migrations/024_model_version_offline_audit.sql)。隔离库从基线建表并保留当前和停用版本，重复升级、删除操作人、[回退](../migrations/rollback/024_model_version_offline_audit.sql)、重新升级和无引用删除均已核对。包身份和已验证镜像仍受保护。[迁移记录](../evidence/ticket-66/c1/migration.json)。回退会删除两列停用记录，执行前须备份。未对开发库和生产库执行迁移。

## 自动检查和审查

- 前端 `npm run check` 通过 528 项，类型、Oxlint、ESLint 和生产构建通过。Vite 仍提示部分产物超过 500 kB。
- 后端无 Torch Web 环境执行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`，1,220 项通过，无跳过。运行期间继续审查和修改，按最终收集清单核对本轮全量与补测的并集。新增或细分缺件、等长改写和并发用例后共 1,228 项，每个名称与参数都有通过记录。470 项受影响路径补测中，二值切换和识别历史的 3 项旧测试替身未同步，修正调用后 24 项锁与受理回归、60 项历史与切换回归均通过。各批有重叠，未累加通过数。
- [正式模型与真实 GPU 53 项](../evidence/ticket-66/c1/formal-and-gpu.txt)对照上轮名称与参数无缺失。启用 `RUN_CONTAINER_INTEGRATION=1`，按归档清单核对 Xception、LCD-Net、HANet、Changer 四个正式 ZIP 的 SHA256。包检查 4 项、模型容器 21 项、正式包容器 8 项、推理容器 16 项、独立 Worker 的正式参数 4 项。[模型目录下的 209 项测试](../evidence/ticket-66/c1/model.txt)包含其中部分用例。
- 额外 mypy 检查中 14 个源文件通过。`crud/change/results.py` 与 `services/identification/results.py` 仍有 12 条 SQLAlchemy 类型诊断，逐条比对基线，忽略行号后相同。

- 规格审查覆盖首次启用、追加、并发设置、验证中停用、异常恢复、权限及失败后重试。原有自动启用用例改为先确认无当前版本，再显式启用。补验同大小文件变化、等待账号锁期间文件被替换、删除原模型后重试返回 `MODEL_VERSION_NOT_FOUND` 且不入队。
- 职责审查核对了模型服务、数据库查询、版本弹窗和三处任务入口。目录按最终可用性分页，任务受理复用同一版本判定。当前 Web 目录通过依赖注入、受理服务通过同一配置工厂取得资产库。仅覆盖路由依赖时须同步测试用资产目录。
- #82 负责上传字节进度、受理确认和找回验证过程。#81、#83、#84、#85、#95 继续接入目录、历史提示、受理版本提示和修复。本次未做生产部署或真实多机验收。

---

# #66 AFENet / DeepKANSeg 模型包接入与验收

## 交付内容

AFENet 和 DeepKANSeg 各自作为独立的 `land-cover` 模型包接入统一运行契约。适配器只负责模型加载、块内归一化和前向概率输出；GeoTIFF 读取、切片、`overlap=128` 的 Hann 概率融合、无效像素传播和分类掩膜写出由 `rs_runner` 负责。两份 manifest 的输出契约均为 `land-cover-6/v1`，版本均为 `1.0.0`。

前端识别页已经有按 `modelType=land-cover` 和 `business=land-cover` 动态加载模型的能力，本票补充六模型选择器回归，生产组件无需增加固定模型枚举。

## 资产与哈希

正式包已归档到模型库：

| 模型 | ZIP | 权重 SHA256 | `package_sha256` | ZIP 文件 SHA256 |
|---|---|---|---|---|
| AFENet | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/6. AFENet/AFENet-main/afenet-1.0.0.zip` | `e8bcb931bb32e65e1c4582fef938a4fc23a67fed5f4489dfe86c9695e21db266` | `69fe24dc9338a555b40a8f2799dc7449f82dd5cc8bd2ebf3e57e1b08048a9683` | `663ebaf1a9b22d80bcd4e252645a16403c021306ed374b34c668da32e12de5f4` |
| DeepKANSeg | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/7. DeepKANSeg/DeepKANSeg/deepkanseg-1.0.0.zip` | `2666bf46ef0037a143930b90e64bbf24ec5cdd0b6df20b9590c40f58ffc53589` | `37e64909bbed55303fbc14650f2abcf21c319c553ab8957cbf7061a2ead62619` | `971c9da62dc57894098aee7e647ea1e92b14d485e75d1e60c409a31ce0e50b52` |

两份包的 `dependency_sha256` 都是 `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24`，对应 `torch271-cu128` 已批准运行环境。当前可从模型库 `公共工具/` 调用同名构包脚本，按[模型开发和归档指引](agents/model-artifacts.md)管理输出。下列路径与命令记录 #66 当时的构建方式。

```powershell
$py = "E:\anaconda3\envs\change-detection-web\python.exe"
& $py scripts/build_afenet_package.py `
  --weights 'E:\change_detection\模型库\地物识别模型库\地物识别模型库\6. AFENet\AFENet-main\logs\voc2025\best_epoch_weights.pth' `
  --output 'E:\change_detection\模型库\地物识别模型库\地物识别模型库\6. AFENet\AFENet-main\afenet-1.0.0.zip'
if ($LASTEXITCODE -ne 0) { throw 'AFENet 构包失败' }

& $py scripts/build_deepkanseg_package.py `
  --weights 'E:\change_detection\模型库\地物识别模型库\地物识别模型库\7. DeepKANSeg\DeepKANSeg\logs\VOC2025_DeepKANSeg\best_miou_weights.pth' `
  --output 'E:\change_detection\模型库\地物识别模型库\地物识别模型库\7. DeepKANSeg\DeepKANSeg\deepkanseg-1.0.0.zip'
if ($LASTEXITCODE -ne 0) { throw 'DeepKANSeg 构包失败' }
```

## 自动验证

在模型库运行[模型专项测试](agents/model-artifacts.md)，核对各包的 manifest、适配器概率形状、输入不变性和错误权重拒绝。在后端仓库执行平台回归：

```powershell
python -m pytest tests/inference/test_rs_runner.py tests/model/test_model_worker_profiles.py -q -ra
```

平台回归覆盖 runner 的 overlap、nodata、CRS/transform 与批准环境边界。

在前端仓库执行：

```powershell
npm run test:identification-session
npm run type-check
npm run build
```

## 手动验收

1. 使用批准的 `torch271-cu128` GPU 运行环境和 `model_worker/runtime-profiles.example.json`，先启动后端，再启动前端 Vite。后端默认 `http://127.0.0.1:8000`，前端可使用已有的 `http://127.0.0.1:5184` 代理配置。
2. 以管理员登录模型库页面，分别上传两个 ZIP，目录名称填 `AFENet`、`DeepKANSeg`。上传完成后，两个版本应进入构建/验证队列；构建 Worker 和推理 Worker 使用同一个 `DATABASE_URL`、`MODEL_ASSET_DIR` 和批准环境配置。
3. 等待两个版本都显示“技术可用／当前生产版本”。打开版本诊断，确认 `model_type=land-cover`、`version=1.0.0`、`inputs=1`、`output.contract=land-cover-6/v1`、`overlap=128`，并确认验证结果包含有效像素、输出尺寸、CRS 和 transform。
4. 打开地物识别页面，模型下拉应同时出现 `DA-DLV3+`、`U-Net`、`UNetFormer`、`TransUNet`、`AFENet`、`DeepKANSeg`。选择 AFENet 执行一次识别，等待队列、推理和结果保存完成；再用 DeepKANSeg 重复一次。
5. 打开结果历史，确认两次结果分别记录正确的模型名称/版本、六类面积和分类图；下载或查看输出 GeoTIFF 时确认 CRS、transform、尺寸与输入一致，nodata 为 255。
6. 检查后台日志：适配器只报告模型加载和推理，不出现适配器打开 GeoTIFF、整图拼接或旧 `predict_large_image.py` 路径的日志；重叠 tile 的融合由 runner 完成。
7. 以普通用户登录，确认两个模型可在模型库中只读查看，不能上传、重试、下线或下载模型资产；识别页仍只显示具有 `land-cover` 业务能力且有生产版本的模型。
8. 收尾运行 Worker 的 `--recover-only` 和既有 `tests/acceptance/model_worker_acceptance.py ... stop/check`，确认容器、jobs 临时目录、隔离数据库和临时上传文件均已清理。

真实 GPU、Docker、PostgreSQL 和前端登录验收需要本机批准环境；没有这些环境时只能完成包解析、适配器 CPU 前向和前端自动测试，不能把跳过项写成完整通过。
