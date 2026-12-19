# #78 从二值结果导出变化范围

从二值变化检测结果页、本人变化历史详情均可将已保存的结果导出为 GeoPackage 或 Shapefile ZIP。两处使用 `GET /api/binary-change-tasks/{task_id}/result/vector?format=gpkg|shp`。

## 用户在业务环境验收

用户自行在 PyCharm 启动后端，沿用现有业务数据库及配置，再从平时使用的前端地址登录原业务账号。Agent 不预先启动占用 8000 的隔离后端。打开已有二值成功结果或本人变化历史，在详情右侧分别下载两种矢量格式。已保存结果的导出无需启动模型 Worker。

下述隔离流程用于开发验证，与用户的业务账号和历史数据分开。

## 启动隔离验收环境

在后端仓库根目录使用当前环境中已安装后端依赖的 Python。下列命令复用 [#75 `ticket75-v1` 样例](ticket-75-acceptance.md)及隔离服务。

```powershell
python -X utf8 -m tests.acceptance.ticket75_acceptance --directory .tmp/ticket78-sample prepare
if ($LASTEXITCODE -ne 0) { throw '#75 样例准备失败' }
python -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket78-live --port 8000 --ticket75-fixtures .tmp/ticket78-sample serve
```

在前端仓库另开终端并运行 `npm.cmd run dev -- --host 127.0.0.1 --port 5278 --strictPort`。打开 `http://127.0.0.1:5278`，用 [#75 的隔离验收账号](ticket-75-acceptance.md)登录。服务启动时会为该账号登记两条成功记录。提交同一影像和模型组合时，页面会打开已保存结果，无需启动推理 Worker。

## 从页面下载并核对

1. 打开「二值变化检测」，选择「前期红色」「后期蓝色」与「#75 受控验收样例 · 1.0.0」，点击「开始检测」。结果显示 8 公顷、8%。在结果标题右侧选 GeoPackage，点击「导出矢量」，再选 Shapefile ZIP 并导出。点击「变化历史」，选择对应的二值记录，在本人历史详情重复两种格式的下载。
2. 在 GIS 中直接打开 `.gpkg`。解压 `.zip`，打开 `.shp`，同目录应有 `.shx`、`.dbf`、`.prj` 和 `.cpg`。两个图层均为 EPSG:6933，均只有一个图斑。`change_typ` 显示「检测到变化」，`area_m2` 为平方米。
3. 用 GIS 从几何独立计算面积，例如在 QGIS 中用 `area($geometry)`。总面积应为 80,000 平方米（8 公顷），绝对误差不超过 0.1 平方米。将导出图斑与 `reference.geojson` 的 `role=change` 几何比较，边界完全吻合。黑色未变化区和 NoData 均无图斑。样例的 NoData 孔洞位于未变化区，变化图斑内部孔洞、单像元和仅对角接触分离由专项 HTTP 下载测试另外验证。
4. 选择「后期绿色」并保持原模型。打开变更为零的结果，在当前结果页和本人历史均选两种格式下载。两个格式都应能打开，保留 EPSG:6933 及两个属性字段，要素数为 0。
5. 在隔离服务中，临时改名一条样例成果的 `binary.tif`，然后打开该历史详情。应显示「缺少原始结果栅格，无法导出矢量」；如果改名前已打开详情，点击导出也显示同一原因，且可再次操作。原文件位于该服务 `state.json` 的 `scratch` 下 `artifacts/binary-change/<task_id>/binary.tif`。完成后恢复原文件名。使用隔离服务的另一账号访问原任务导出地址应返回 404。

将结果页下载的四份文件保存在 `.tmp/ticket78-result/`，历史页下载的四份文件保存在 `.tmp/ticket78-history/`。每个目录内将 8 公顷成果命名为 `changed.gpkg` 和 `changed.zip`，零变化成果命名为 `zero.gpkg` 和 `zero.zip`。在后端仓库根目录分别核对两个入口。

```powershell
foreach ($downloadDir in @('.tmp/ticket78-result', '.tmp/ticket78-history')) {
    python -X utf8 -m tests.acceptance.ticket78_acceptance changed "$downloadDir/changed.gpkg" "$downloadDir/changed.zip"
    if ($LASTEXITCODE -ne 0) { throw '8 公顷下载成果不符' }
    python -X utf8 -m tests.acceptance.ticket78_acceptance zero "$downloadDir/zero.gpkg" "$downloadDir/zero.zip"
    if ($LASTEXITCODE -ne 0) { throw '零变化下载成果不符' }
}
```

验证脚本以独立参考几何核对位置、边界、坐标系、字段和要素数，同时报告从投影几何计算的面积及导出面积字段。保留下载件，关闭 Vite。在另一个后端终端运行 `stop`，待服务终端退出后运行 `check`。

```powershell
python -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket78-live stop
if ($LASTEXITCODE -ne 0) { throw '隔离服务停止指令失败' }
python -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket78-live check
```

## 自动回归覆盖

- HTTP 下载测试回读两种格式，按独立坐标核对带 NoData 内孔的变化环、两个仅对角接触的单像元、图斑面积以及黑色和 NoData 排除。另核对 `ticket75-v1` 两份结果、零变化空图层、本人权限、未成功任务、无效格式和缺失原栅格。测试覆盖迁移及 ORM 两条建表路径。
- 前端测试通过实际成功结果页和本人历史详情操作两个格式，核对下载文件名、缺栅格提示和再次下载。Vite 代理测试等待上游 31 秒后核对矢量下载返回。
- 后端无 Torch 启停正常，完整测试 715 项通过、75 项跳过。审查后将矢量专用缺栅格提示限于详情与导出接口，并重新运行单文件内的 64 项二值任务测试，全部通过。隔离测试数据库已清理。跳过项需要真实 GPU 容器、正式模型包或含 Torch 的环境。
- 前端完整测试 224 项通过，类型检查、生产构建及只读 ESLint、Oxlint 均通过。

## 本次隔离验收

- 通过真实登录表单进入隔离 API 和 PostgreSQL/PostGIS，从二值结果页和本人历史详情各下载 8 公顷、零变化样例的两种格式，共八件。四组下载件均通过 `scripts.ticket78_acceptance` 核对。
- QGIS 3.44.10 的 OGR 提供程序成功加载八件下载。两种格式的坐标系均为 EPSG:6933；变化成果有一个图斑，零变化成果为有效空图层。使用 `QgsGeometry` 独立测得变化图斑面积为 80,000.0 平方米，导出字段为 80,000.0000423789 平方米。导出图斑与独立参考图斑的对称差为空。
- 临时改名隔离环境中零变化的 `binary.tif` 后，已打开的结果页使用任一格式导出均显示「缺少原始结果栅格，无法导出矢量」，控件恢复可用。重新打开历史详情显示同一原因。恢复原文件后，SHA256 与 #75 固定样例一致，重新下载成功。第二个隔离账号认证后，请求他人的两种格式均返回 404。
- QGIS 核对记录和浏览器截图保存在本机 `.tmp/ticket78-review/downloads/qgis-verification.json` 和 `.tmp/ticket78-review/zero-history.png`。业务大图和生产模型运行另有验收范围，真实模型输出的空间有效性沿用 [#71](ticket-71-acceptance.md) 与 [#72](ticket-72-acceptance.md) 的原始双时相验收。
- 收窄缺栅格提示后，主代理停止旧隔离服务并通过 `check` 确认数据库、临时资产和 Worker 环境文件已清理。重新启动最终版本并通过登录表单进入，历史两格式实际下载及独立几何核对通过；临时移走零变化栅格后，结果详情和矢量接口显示导出提示，预览、栅格及 PDF 接口保持原提示。文件已恢复，零变化下载恢复成功。
- 2026-12-05（America/Los_Angeles）用户明确使用 PyCharm 自行启动业务后端后，已停止本次隔离 API 和 5278 前端；`check` 确认隔离数据库、临时资产及 Worker 环境文件已清理，并通过实际绑定后释放验证 `127.0.0.1:8000` 已空闲。

## 代码审查

主代理对照后端基准 `cdce4a0b7da2c0ed3d3e5ba5ae9e24361721290f` 和前端基准 `5c0f52895f3b1995dd7884cf2287614a84855b5f`，审查两仓工作区差异和后端三个新增文件。

- Standards 审查无待修复项。后端复用公共成面与写出工具和既有本人结果校验，预览、GeoTIFF 下载、PDF 保留原有缺栅格提示。前端复用下载组件和 Blob 错误处理，验收沿用既有隔离工具。
- Spec 审查无待修复项。逐项核对两个入口和两种格式、有效白色图斑、CRS 和平方米面积、零变化、缺栅格、权限与已保存结果复用。固定样例的独立几何核对和专项拓扑回归均有验证证据。

## 业务环境人工验收

2026-12-05（America/Los_Angeles），用户自行在 PyCharm 启动业务后端，使用业务账号完成验收，并明确确认「Shapefile 也正常，两个入口都能下载，#78 验收通过」。

- 业务二值成果的 GeoPackage 已在 QGIS 打开，属性表正常显示 `change_typ` 的「检测到变化」及平方米面积字段 `area_m2`。
- 用户将同一成果的 GeoTIFF 与矢量叠加，放大并切换图层。所提供局部截图中，矢量与白色变化区的轮廓对应，黑色内部孔洞保留，小块变化区有对应图斑，未见明显错位。
- 用户确认 Shapefile 正常，并确认结果页和本人历史详情两个入口均能下载两种格式。
- 以上为业务文件的人工打开与局部叠加抽查，未记录业务成果的总面积、图斑总数、CRS 编号或精确耗时；不将其等同于逐要素几何比对。8 公顷独立面积与几何核对、零变化空图层、单像元和对角分离仍由前述受控样例及专项回归提供证据。
