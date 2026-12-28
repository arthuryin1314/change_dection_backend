# 前端工单 #76 · 在开发副本验证归档并清理旧附件

本节对应[前端 #76（B2）](https://github.com/arthuryin1314/change_detection/issues/76) 和 [#57 第 04、15 项](https://github.com/arthuryin1314/change_detection/issues/57)。下方保留后端同号的单期地物识别矢量导出记录。

前端基准为 `ae97b91`，没有改动。后端从 `84ee0b1b` 开始，在 `refactor/76-retire-legacy-boundary-attachments` 开发，代码与回归用例提交为 `28dbffc2`。

### 业务约定与升级方式

- 沿用 [#75 的范围调整](https://github.com/arthuryin1314/change_detection/issues/75#issuecomment-8151861532)。本机原有 25 组附件已按确认清理，不补做归档。本轮只读核对开发库，25 幅影像中 23 幅有 `bbox`，旧关联与非空 `images.boundary` 均为 0。旧列仍有 GiST 索引。没有改动开发库或生产数据，没有用样例替代已清理的原件。两幅缺少范围的旧图见 [#75 原有数据限制](ticket-75-acceptance.md#本地开发库一次性核对)。
- 新库的影像模型只保留现行业务字段。顺序执行迁移时，022 只在旧表存在时对它执行原有约束调整。没有新增自动删除表、列或文件的 SQL。普通升级无需等归档完成，可先上线兼容代码，保留原结构和原件。
- 新增、编辑继续用原 TIFF 接口，无需传边界附件。旧图按原 `bbox`、图层和 WMS 预览。旧表仍存在时，用户明确删图或注销会在同一事务内先解除相应旧关联，未归档附件不作为删除目标。需要按账号和影像追溯时，先保全映射，再允许删除。旧表清空不代表文件已核对。
- 影像 CRUD 负责旧表探测与关联读写。影像生命周期统一选取可回收资源，账号注销复用该能力，资源清理在保存成果目录快照前排除旧附件。离线工具独立于业务请求和服务启动。原图、外部掩膜、单期成果和变化成果保持各自的生命周期。

<a id="b2-recovery"></a>

### 在离线副本核对、清理与恢复

1. 先保留独立的数据库备份和配套文件副本，停止对副本的写入。仅使用带项目测试标记的 PostgreSQL/PostGIS 隔离库。工作目录应为独立的文件副本，含对应的 `uploads/operations`、`uploads/tmp` 和影像、成果目录。使用自定义成果目录时让环境变量也指向副本。数据库里的绝对路径必须指向文件副本，指向源环境的路径不能直接使用。不要在业务后端目录运行。
2. 逐条核对旧表、原影像及所属账号。把查询结果、原有归属清单（如有）与实际文件对照，记录用途、原路径、待归档位置和差异。逐项登记未匹配文件及保留原因，包括没有关联记录的文件。仅将已确认的专用附件写进 UTF-8 的 `approved.txt`，一行一个相对附件根目录的路径，例如 `legacy/boundary.shp`，另两行对应 DBF 和 PRJ。即使文件名相同也不能跳过归属核对。无附件行的副本使用空清单。不要用目录扫描结果自动批准。

```sql
SELECT i.user_id, b.image_id, b.id, b.file_prefix, b.shp_path, b.dbf_path, b.prj_path
FROM boundary_files b LEFT JOIN images i ON i.id = b.image_id
ORDER BY i.user_id, b.image_id, b.id;
```

3. 在安装后端测试依赖的 Web 环境运行[离线工具](../scripts/retire_boundary_attachments.py)。使用隔离验收工具提供的 `DATABASE_URL`、`POSTGRES_INTEGRATION_DATABASE_URL` 和 `POSTGRES_INTEGRATION_RUN_ID`。两个连接地址必须相同、带端口且使用 `postgresql+asyncpg`。库名应为 `torch_free_check_` 加本轮 32 位十六进制编号，库注释应等于该编号。不要把业务库改名或改标记。以下命令分步执行，`$tool` 为脚本绝对路径，默认附件根为 `uploads/shapefiles`。自定义根时三步都传同一个 `--attachment-root`。

```powershell
python -X utf8 $tool archive --archive ./backup-b2 --approved-paths ./approved.txt
```

4. 若旧几何列有值，先核对用途，无法确认就保留。确认可退役时在新的归档目录重新执行上一步，并显式加入 `--include-boundary-geometries`。几何以 EWKB 保存。用 `manifest.json` 的 `attachments` 按 `user_id`、`image_id` 找到原记录，核对编号、前缀和每条源路径。再按相对路径在 `files/` 查找归档件，逐件比对大小和 SHA256。清单里的路径批准不能代替账号和影像核对。原清单缺失时先依据副本原记录、实际文件和用途重建核对依据。无法确认、发生冲突、存在未结日志、命令失败或 `blocked` 非空时，保留原件和日志，停止本批清理。
5. 只有完整核对通过后才在同一副本运行下列命令。工具再次比较旧结构、原关联、原件、归档文件和相关日志。清理按整批执行，任一目标不满足条件就不移除专用结构。清理后比较影像数、原图、范围、成果、地图及历史导出。

```powershell
python -X utf8 $tool retire --archive ./backup-b2
```

6. 在同一隔离库和工作目录演练恢复。工具会核对归档身份和现有影像归属，恢复已知的表、外键语义、序列位置、列、索引、几何及文件映射。原路径已存在内容不同的文件时停止，不覆盖。完成后重跑查询，核对每个账号和影像下的记录及文件摘要。数据库事务不能同时提交文件系统改动，遇到中断或提交结果不确定时保留完整归档，先核对当前状态，用下列命令补回原件及关联。若归属或结构已改变，须先人工核实，必要时从整套副本备份恢复。归档只供原副本使用。

```powershell
python -X utf8 $tool restore --archive ./backup-b2
```

### 实测结果

| 场景 | 结果 |
| --- | --- |
| 隔离库与归档 | 两轮对照均为 6 幅影像、2 条单期成果、1 条分类对比和 1 条二值结果。四表除退役字段外的行摘要未变。账号 1、影像 1、附件记录 17 的 3 个文件均可按原映射找回。核对的文件数为 21 → 18 → 21。恢复后的关联、3 个索引及文件摘要与清理前一致。见[核对记录与差异清单](../evidence/ticket-76/b2/recovery.json)。 |
| 混放与异常 | 同目录的原图副本和实际导出的 5 个 Shapefile 组成文件均保留。移开归档 PRJ、改变原件 DBF、将关联改挂至另一账号，清理均被拒绝。另用[隔离库用例](../tests/resource/test_boundary_retirement_postgres.py)覆盖非空几何、空旧表、两种外键、未知复合索引、缺件、共用、未结日志及恢复清单缺项。 |
| 删除与恢复 | [删图与提交恢复](../tests/resource/test_image_commit_recovery_postgres.py)、[注销账号](../tests/accounts/test_account_closure_postgres.py)覆盖旧表仍有记录、附件与原图路径重合、附件混在成果目录、清理中断后重启和其他账号仍持有资源。 |
| 真实前后端 | Chrome 159、Vite、FastAPI、两个临时账号、隔离 PostgreSQL/PostGIS、GeoServer、64 × 64 合成 TIFF。缺坐标系返回 422，保留表单后换图可保存。取消未写入，新增、编辑、替换、删除成功。第二账号看不到第一账号的影像。清理后另起后端进程，旧结构没有重建，新旧图均可定位、缩放及重置。见[浏览器记录](../evidence/ticket-76/b2/browser.json)、[错误提示](../evidence/ticket-76/b2/01-missing.png)和[清理后旧图预览](../evidence/ticket-76/b2/after-legacy.png)。 |
| 历史和矢量 | 清理前使用正式 DeepLab Xception 1.0.0、LCD-Net 1.1.0 和独立 GPU Worker，三条作业成功。清理前后均从[单期](../evidence/ticket-76/b2/history.png)、[分类对比](../evidence/ticket-76/b2/classification.png)、[二值](../evidence/ticket-76/b2/binary.png)历史下载 ZIP。CRC 通过，15 个成员逐字节相同。Fiona 读到 19、24、0 个要素。二值样例无变化，空图层保留坐标系和属性定义，未据此评估精度。 |

首次在新增后立刻打开编辑框，固定等候 250 毫秒时测试数到两条 TIFF 节点。复测记录显示旧节点处于退出动画且透明度为零，动画结束只剩一个条目。等待退出完成后替换和删除通过，前端无改动。

### 自动检查

- 前端 `npm run check` 通过，包括 590 项测试、vue-tsc、Oxlint、ESLint 和 Vite 构建。构建仍有主包体积提示。
- 后端按 [分级检查指南](backend-checks.md)执行，日常定向 64 项通过。审查修正后独立 PostgreSQL 定向复验 66 项通过。mypy 对照基准及本次代码，原有 7 条 ORM 列和字典更新类型诊断仍在 `services/image/lifecycle.py`，无新增诊断。
- 全量运行前按归档索引核对 4 个正式 ZIP 的 SHA256。Web 环境启用容器与离线构建上下文，在 RTX 5060 Ti 上运行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`。首次 1,376 项通过、1 项失败。双时相模型校验的 ORM 用例在选择设备时返回 `GPU_UNAVAILABLE`，无法从现有日志确定当时的空闲显存。复验前空闲显存为 2,074 MiB，原门槛为 2,048 MiB。保持配置不变，在新隔离库串行复验 ORM 和迁移两种路径，均通过。
- 首轮收集 1,377 项。审查期间新增的恢复清单缺项检查及修订后的注销测试均包含在 66 项复验内。按[最终清单和各批次结果](../evidence/ticket-76/b2/checks.json)逐项核对，1,378 个不同用例全部通过，零遗漏、零跳过。53 个专项包括正式包 4、模型容器 21、正式包容器 8、推理容器 16 和独立 Worker 正式包 4。无 Torch Web 启停、迁移和隔离库清理通过。
- 按本轮日志核实 15 个隔离数据库均已移除，模型验证和推理容器均无残留。浏览器测试的 GeoServer 工作区已删除。服务仍占用一张合成 TIFF，请求该 JVM 垃圾回收后释放，临时目录及凭据清理核验通过，GeoServer 未重启，页面返回 HTTP 200。合成附件归档副本保留在本机忽略目录，仓库只收录核对结果及页面证据。

---

# #76 单期地物识别矢量导出验收

## 进入系统验收

后端分支为 `feature/76-identification-vector-export`，前端分支为 `feature/76-identification-vector-export-ui`。本机业务后端解释器 `E:/anaconda3/envs/change-detection-web/python.exe` 已安装 Fiona 1.10.1 和 Shapely 2.1.2。新环境按后端 `requirements.txt` 安装依赖。

在后端仓库根目录，用已有业务 `.env` 启动 API。

```powershell
& 'E:/anaconda3/envs/change-detection-web/python.exe' -m uvicorn main:app --host 127.0.0.1 --port 8000
```

在前端仓库根目录运行 `npm.cmd run dev`，打开终端显示的地址，使用本人的业务账号登录。

1. 打开「地物识别历史」，选择一条已完成且分类图可读取的本人记录。依次选择 GeoPackage、Shapefile ZIP，每次点击「导出矢量」。这些步骤直接读取保存结果，无需启动推理 Worker。
2. 打开「地物识别」，选择影像及可用生产模型，点击「地物识别」。结果显示后，从页面顶部按同样方式导出两种格式。提交需要重新推理的组合时，按日常配置启动推理 Worker。
3. 用 GIS 打开 `.gpkg`。将 ZIP 解压后打开 `.shp`，确认同目录包含 `.shx`、`.dbf`、`.prj`、`.cpg`。两个图层均沿用结果栅格的坐标系，`class_name` 可读出中文地类，`area_m2` 的单位是平方米。在缺少原始结果栅格的旧记录上操作，页面应显示「缺少原始结果栅格，无法导出矢量」。

## 隔离浏览器验收

真实浏览器经 Vite 代理连接隔离 API 和 PostgreSQL/PostGIS。用隔离账号选择已保存的 8 列 × 6 行样例，从结果页和本人历史详情各下载两种格式，共四件。Fiona 重新打开后，四件均为 EPSG:4326、5 个有效图斑，中文属性包含「其他／背景」「水系」「种植土地」「房屋建筑」。每个格式跨入口的几何和属性一致，图斑总面积约为 12,577,907.77 平方米。ZIP 各含 5 个配套文件。样例覆盖同类共边、仅对角接触、单像元、内部 NoData 孔洞和有效背景。

从旧历史详情导出时，浏览器显示规定提示，随后按钮恢复可操作。经同一代理用第二个隔离账号直接请求该成果返回 404。四件浏览器下载和旧记录提示截图保存在后端仓库本机的 `.tmp/ticket76-browser/`。

隔离验收结束后已停止 API 和 Vite，确认 8000、5173 端口释放，并通过现有工具核实隔离数据库、临时资产和 Worker 环境文件已清理。

## 自动检查和真实栅格复核

- 后端 `scripts/verify_torch_free_backend.py tests -q -ra` 共 698 项通过、75 项跳过。真实 API 的无 Torch 启动、PostgreSQL/PostGIS 集成及临时测试库清理通过。跳过项依赖显式启用的 GPU 或容器、正式模型包或含 Torch 的环境。定点测试用 Fiona 重开两种格式，覆盖 EPSG:4326、英尺投影 EPSG:2227、角单位为 grad 的 EPSG:4807，并以逐像元椭球面积作参考。
- 前端 `node --import jiti/register --test --test-concurrency=1 tests/*.test.mjs` 共 218 项通过。组件覆盖两入口选择与下载、旧记录提示、失败后重试、清除结果后取消下载。真实代理回归确认上游生成超过 30 秒仍可下载。生产构建、`vue-tsc`、Oxlint 和 ESLint 均通过。
- 对一份真实保存的 10,982 列 × 10,980 行 EPSG:32651 栅格执行只读导出并用 Fiona 重开，两个格式均读到 37,634 个图斑，确认 CRS、中文类别和正面积。直接调用导出服务实测 GeoPackage 约 29 秒、Shapefile ZIP 约 33 秒。
