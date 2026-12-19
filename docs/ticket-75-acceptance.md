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
