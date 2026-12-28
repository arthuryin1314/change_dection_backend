# 前端工单 #75 · 仅凭 TIFF 的空间信息定位和分析

本节记录 [前端 #75（B1）](https://github.com/arthuryin1314/change_detection/issues/75) 和 [父规格 #57](https://github.com/arthuryin1314/change_detection/issues/57) 第 03、04 项中边界附件的改动。本文后半保留了后端同号工单的二值面积与 PDF 验收记录。

## 范围与版本

两仓都在 `feature/75-use-tiff-extent` 上。影像管理负责接收和保存 TIFF，GIS 工具读取范围，地图仍使用 `bbox` 和 WMS，三类分析共用原图输入检查。没有新增业务模块或迁移。

| 仓库 | 起点 | 功能与审查修正 |
| --- | --- | --- |
| 前端 | `4466fd1` | `a17a9e5` 移除附件，`dc096f4` 修正编辑回显，`ae97b91` 明确测试标题 |
| 后端 | `a906de6d` | `8d374fcc` 停用附件和校验空间信息，`0197938a` 澄清坐标范围与旧版采集说明，`0c0a1f42` 修正无共同有效区提示 |

**与 GitHub 原文的差异**　需求方确认本机全部 25 组专用附件另有原件，批准一次性清理并取消归档清单、长期保全和归属回查要求。未实现原文中的归档清单交付。未把开发库清理写入启动逻辑或迁移，未对其他环境执行清理。旧表、列和 ORM 映射留给 [#76](https://github.com/arthuryin1314/change_detection/issues/76)。

## 接口和业务边界

- 分片上传沿用原接口。新增提交 `uploadId` 及 `imageName`、`resolution`、`captureDate`、`satellite`、`imageType`、`regionCode`。编辑资料不重传影像，替换 TIFF 才提交新 `uploadId`。保留现有资料规则。新增、编辑的表单契约、列表、详情、回显不再提供边界附件，响应移除 `shp_path`、`dbf_path`、`prj_path`。
- 旧客户端附加的 `boundaryFiles` 不参与保存或定位。即使提交伪造的三件套，缺坐标系、缺像素定位或不可读的 TIFF 仍在 `imageFile` 处返回 422。已有 [HTTP 回归](../tests/image/test_images_router.py) 和 [GIS 测试](../tests/gis/test_raster.py) 覆盖该规则。
- 只读 TIFF 内部地理参考。地图使用单个 WGS84 矩形，需满足经度 −180～180、纬度 −90～90 且有非零宽高。仅有 RPC/GCP 定位、跨反经线或超出此范围的文件需先转为可用的仿射 GeoTIFF。常规范围保留六位小数，舍入导致宽高消失时保留原精度。模型沿用原网格、原图指纹和所需的有效像素掩膜。
- 旧上传会话、资源清理日志仍能恢复 TIFF 和图层。旧附件路径不再作为自动删除目标。编辑资料保留已有附件关联，明确删除影像或注销账号时先处理附件外键。其他环境中，删除所属影像后不能再通过该关联行回查遗留文件。相关场景见[提交与恢复](../tests/resource/test_image_commit_recovery_postgres.py)、[删除与重试](../tests/resource/test_image_lifecycle.py)、[账号注销](../tests/accounts/test_account_closure_postgres.py)和[任务输入](../tests/image/test_task_inputs.py)。

## 浏览器与 GPU 联调

无头 Chrome 159 通过 Vite 访问真实 FastAPI、PostgreSQL/PostGIS 和 GeoServer。使用两个临时账号、64 × 64 合成 GeoTIFF 和一条带旧附件关联的测试记录。在隔离环境中装载已核验的正式模型，使用独立推理 Worker 和 RTX 5060 Ti。样例用于验证流程，不作为精度评估。记录见[请求字段、返回值及作业核对](../evidence/ticket-75/b1/browser.json)。

| 场景 | 观察结果 |
| --- | --- |
| 失败与重试 | [缺少坐标系](../evidence/ticket-75/b1/01-missing.png)显示文件错误且保留资料。换成[有效 TIFF](../evidence/ticket-75/b1/02-upload.png)后保存成功。选文件后在提交前取消，没有发起写请求。 |
| 新建、编辑与删除 | [列表](../evidence/ticket-75/b1/05-list.png)保留影像文件列。新旧两条记录仅编辑资料均成功。浏览器发现详情回填会短暂展示两份相同的 TIFF，改用稳定的影像编号后复测只显示一项。独立样例替换 TIFF、删除均返回 200。第二账号看不到第一账号新建或改名的影像。 |
| 位置和范围 | [新图](../evidence/ticket-75/b1/03-preview.png)与[旧图](../evidence/ticket-75/b1/04-legacy.png)的范围均与样例 `[120.9, 31.99936, 120.90064, 32]` 一致。缩放时收到不同级别 WMS PNG 瓦片，操作了恢复全图。 |
| 分析 | [单期地物识别](../evidence/ticket-75/b1/identification.png)和[分类变化检测](../evidence/ticket-75/b1/change.png)使用 DeepLab Xception 1.0.0，分类对比复用了前期识别。[二值变化检测](../evidence/ticket-75/b1/binary-change.png)使用 LCD-Net 1.1.0，输入含旧影像。三次提交均返回 202，三条 GPU 作业均成功且记录了容器和输出校验。 |
| 历史与矢量 | 从[识别历史](../evidence/ticket-75/b1/history.png)实际下载 Shapefile ZIP，CRC 通过，SHP、SHX、DBF、PRJ、CPG 五个文件均非空。首次导出因 Windows 子进程重复启动临时验收入口失败，修正临时脚本入口后由同一历史记录重试成功。 |

隔离环境已回收。GeoServer 读取测试影像所需的权限仅应用于临时合成影像目录。一次回收因 GeoServer 短时占用测试 TIFF 延后，释放后已核实临时目录、工作区和数据库清理完成。

## 检查结果

- 前端运行 `npm run check`，590 项通过，零跳过，vue-tsc、Oxlint、ESLint、Vite 构建通过。Vite 仍提示主入口超过建议分包大小。第一次运行后为编辑项重复回显补了一个测试，以上为复跑结果。此后仅收窄一条目录测试的标题，文件名单元格由浏览器验证。
- 后端在无 Torch 的 Web 解释器中运行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`，1,365 项全部通过，零跳过，1,767 条警告。正式包先按归档索引核对 SHA256。逐个比对收集清单和执行结果，覆盖正式包 4、模型容器 21、正式包容器 8、推理容器 16、独立 Worker 正式包 4，共 53 项，见[用例清单](../evidence/ticket-75/b1/checks.json)。Web 启停、建库、迁移和清理通过，验后未发现遗留测试容器。
- 后端全量启动后，审查只调整了坐标变量命名、无共同有效区提示及旧版采集说明。分别复跑相关 GIS 12 项和共同有效区 3 项，全部通过。最终收集清单与全量一致。16 线程共 1,000 次混合读取显式单位变换和缺定位样本，未发现误判。
- 后端 8 个改动文件按同一 mypy 配置对比，诊断从 15 条降至 8 条。剩余为既有 ORM 列、更新字典和响应列表类型问题，未将该检查计为全绿。GIS 工具及对应测试的定向类型检查通过。

## 本地开发库一次性核对

先在隔离库临时表演练 23 条匹配记录的删除与回滚，再复核开发库与文件清单摘要。25 组文件中，22 组有数据库引用，其中 1 组由两条记录共用，另 3 组无关联。清理了 75 个文件、25 个空子目录和 23 条对应记录，保留 `uploads/shapefiles` 根目录与 `boundary_files` 表。未将文件、绝对路径或数据库副本纳入仓库。

重新连接开发库后，附件记录为零。25 条影像、17 条单期成果、6 条分类对比记录、2 条二值成果、20 条个人任务逐行摘要一致。其余 426 个文件按路径、大小、修改时间核对一致，未逐字节重读全部原图。23 幅可访问的原图空间范围与已存范围一致，误差不超过 0.000001 度。另两条记录原有路径在项目外，文件不存在且没有已存范围，未修改这些记录，无法据此验证它们的预览或分析。

---

# #75 二值变化面积与 PDF 验收

## 独立参考范围和 #78 样例

[参考几何](../tests/fixtures/ticket75/reference.geojson)使用 WGS 84 / NSIDC EASE-Grid 2.0 Global（EPSG:6933）。这是以米为单位的等面积投影。几何坐标按东、北排列，导入 GIS 时使用 EPSG:6933。

| 范围 | 西、东边界（米） | 南、北边界（米） |
| --- | --- | --- |
| 前期影像及结果网格 | 11200000、11201400 | 3498800、3500000 |
| 后期影像 | 11200200、11201600 | 3498900、3499900 |
| 两期重叠区的外边界 | 11200200、11201400 | 3498900、3499900 |
| 重叠区内的 NoData 孔洞 | 11200600、11201100 | 3499200、3499600 |
| 变化区 | 11200300、11200500 | 3499000、3499400 |

独立参考按坐标差计算矩形面积。重叠区 1,200 × 1,000 米，扣掉 500 × 400 米孔洞后为 1,000,000 平方米（100 公顷）；变化区 200 × 400 米，为 80,000 平方米（8 公顷），占比 8%。零变化样例使用同一有效范围，变化面积和比例均为 0。参考面积的计算仅使用表中坐标。

结果继承前期影像网格，为 14 列 × 12 行、100 × 100 米像元，仿射参数为 `[100, 0, 11200000, 0, -100, 3500000]`。所有参考边界落在像元边线上。位置、栅格尺寸、坐标系、NoData 掩膜和类别要求逐项一致。API 的两个面积允许绝对误差 0.1 平方米，比例允许误差 0.00001 个百分点，给面积库比例因子的浮点计算留出余量；两项容限都远小于一个像元所造成的 10,000 平方米和约 1 个百分点偏差。页面和 PDF 应显示 8 公顷 / 8%，零变化时显示 0 公顷 / 0%，允许末尾补零。

| 样例 | 像元 0 | 像元 1 | 像元 255 |
| --- | ---: | ---: | ---: |
| [binary-changed.tif](../tests/fixtures/ticket75/binary-changed.tif) | 92 | 8 | 68 |
| [binary-zero.tif](../tests/fixtures/ticket75/binary-zero.tif) | 100 | 0 | 68 |

68 个 NoData 位置由重叠区外 48 个位置和孔洞内 20 个位置组成。交给 #78 的 `ticket75-v1` 固定版本是仓库内的 `binary-changed.tif` 与 `reference.geojson`。8% 栅格 SHA256 为 `1d932303e92a1611f8e81923c96d0cc27ef47c6fb9ffeb2c1fd912d18125ea31`，零变化栅格为 `c48b19acee0d590c751996e61c96add4675d2d205c8339e7bf11902c056e56d5`。参考几何在本机的 SHA256 为 `a83dc236c9de0bcadf8aed91543be8ae83be35860c92b0e95137bae1dd18ace1`。用同一份几何检查 #78 的变化范围与面积。

## 启动隔离验收

在后端仓库根目录执行。PostgreSQL 账号须能创建临时库和 PostGIS 扩展。确认 8000 端口空闲，前端开发代理默认使用该端口。服务只操作本次临时库及资产目录。样例栅格源自参考几何，本次隔离验收无需启动 Worker。

```powershell
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
& $py -X utf8 -m tests.acceptance.ticket75_acceptance --directory .tmp/ticket75-sample prepare
if ($LASTEXITCODE -ne 0) { throw '#75 样例准备失败' }
& $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket75-live --port 8000 --ticket75-fixtures .tmp/ticket75-sample serve
```

`prepare` 生成前后期 RGB 影像并复制仓库中的固定结果，`serve` 将两份结果登记为已完成任务。若要复核生成过程，对另一个目录执行 `python -X utf8 -m tests.acceptance.ticket75_acceptance --directory .tmp/ticket75-rebuilt rebuild`。重建使用 GDAL 栅格化参考几何；读取和比对采用独立的像元中心坐标判断。固定版本的逐像元与 SHA256 检查同时通过后才能登记到隔离库。

在前端仓库执行 `npm run dev`，打开命令输出的地址，用隔离账号 `13900000058` / `Ticket58Pass1` 登录。另一个隔离账号为 `13900000059`，使用相同密码。

## 页面验收

1. 在“二值变化检测”选择“前期红色”、“后期蓝色”和“#75 受控验收样例 · 1.0.0”，点“开始检测”。应直接显示保存的成功结果，黑白变化图旁显示 8 公顷和 8%。图上白色变化块在左侧，内部透明孔洞在右侧，重叠区外透明。检查图与统计位于同一区域，黑色代表未变化。
2. 在该结果页点击“预览 PDF 报告”，再用预览内的下载按钮保存。检查 PDF 的“前期原图”为红色、“后期原图”为蓝色，黑白变化图排在原图下方。PDF 以灰色显示 NoData，变化块和孔洞位置与页面相同。核对 PDF 的面积与占比，并用浏览器或本地阅读器打开下载文件。另存“下载 GeoTIFF”的输出。
3. 从“变化历史 → 二值变化检测”打开对应记录。再次核对变化图和统计，预览、下载 PDF 并下载 GeoTIFF。验证两个入口的统计、影像顺序及栅格一致。另一个测试账号访问同一历史详情链接时应被拒绝。
4. 回到二值页，把后期影像换成“后期绿色”，保持 1.0.0，重复结果页和历史详情检查。共同有效区保持 100 公顷，黑白图没有白色像元，页面和 PDF 的变化面积、占比均为 0。另存零变化 GeoTIFF。
5. 在本次隔离服务的模型仓库，打开“#75 受控验收样例”的版本列表，将 2.0.0 设为生产版本。回历史详情打开刚才的 8% 记录，重新预览并下载 PDF。核对原成果的 1.0.0、红／蓝原图、变化图及统计。也可用下列 PowerShell 命令切换；切换后留在历史页复验。

   ```powershell
   $api = 'http://127.0.0.1:8000/api'
   $login = Invoke-RestMethod "$api/users/login" -Method Post -ContentType 'application/json' -Body '{"telNum":"13900000058","password":"Ticket58Pass1"}'
   $headers = @{Authorization="Bearer $($login.data.token)"}
   $state = (Get-Content .tmp/ticket75-live/state.json -Raw -Encoding utf8 | ConvertFrom-Json).ticket75
   Invoke-RestMethod "$api/models/$($state.model_id)/versions/$($state.next_version_id)/production" -Method Post -Headers $headers
   ```

6. 分类回归使用含已完成分类对比记录的环境，例如按 [#74 分类操作](ticket-74-acceptance.md#隔离环境页面操作)保存的分类结果。在统一历史中切换“地物分类对比”过滤器，打开分类记录并预览、下载原报告；核对原来的两期影像、地物分类图和六类转移面积矩阵。然后切回“二值变化检测”并打开二值报告，检查各入口与当前记录类型一致。

将实际下载的两个栅格分别保存为 `.tmp/ticket75-live/changed-download.tif` 和 `.tmp/ticket75-live/zero-download.tif`，运行下面的验证。对另一个入口的两份下载再运行一次。

```powershell
& $py -X utf8 -m tests.acceptance.ticket75_acceptance --directory .tmp/ticket75-sample --changed .tmp/ticket75-live/changed-download.tif --zero .tmp/ticket75-live/zero-download.tif verify
if ($LASTEXITCODE -ne 0) { throw '#75 下载成果不符' }
```

隔离验收结束后，在第二个后端终端运行 `stop`，等服务终端退出后运行 `check`。核对临时库、临时副本和 Worker 凭据均已清理。

```powershell
& $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket75-live stop
& $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket75-live check
```

真实模型推理可复用 [#71](ticket-71-acceptance.md)、[#72](ticket-72-acceptance.md) 的参考样例和 [#74](ticket-74-acceptance.md#在业务环境做交付前检查) 的业务环境步骤。

## 本次隔离接口与 PDF 实测

用真实登录和二值任务提交接口复用两份结果。在本人历史查到相同任务，另一个测试账号读取原报告返回 404。8% 样例实测变化面积为 80,000.000002 平方米，共同有效面积为 1,000,000.000028 平方米，变化占比为 8%；零变化样例的共同有效面积相同。两份实下载的 GeoTIFF 均通过像元位置、空间元数据和 SHA256 校验。

用 Chrome 登录隔离服务，从二值结果页和历史详情分别预览、下载两份样例的 PDF 和 GeoTIFF。两处都显示 100 公顷共同有效面积，蓝色后期显示 8 公顷、8%，绿色后期显示 0 公顷、0%。14 × 12 像元的小图在桌面放大到 420 × 360，图中能看清左侧白色变化块和右侧孔洞。两个入口下载的栅格分别与固定样例逐像元、逐字节一致。

将隔离模型切换到 2.0.0 后，重新从历史页生成并下载 1.0.0 的报告。对照下载文件，前后期影像、变化图的像元位置、NoData 和统计均与切换前一致。分类报告由原接口和前端页面组件回归覆盖。隔离验收服务、临时库和临时资产已清理。

业务环境中运行了 #74 的只读 Worker 预检。15 个生产版本均匹配当前配置，包括 LCD-Net、HANet、Changer 1.1.0。另从一份原有的 Changer 结果读取到 2,015,658 个变化像元，与 #74 的记录一致。本次未在业务库提交新的推理任务。
