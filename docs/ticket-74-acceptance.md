# #74 双模式菜单和统一历史手动验收

前端使用 `feature/74-change-modes-ui`，后端使用 `feature/74-unified-change-history`。前端的 `/api` 代理指向本机 8000 端口。已有验收环境可直接从“页面操作”开始。三种二值模型都要有已验证的生产版本，分类对比还需要一个可用的地物识别生产模型。

## 在本机准备隔离环境

1. 在后端仓库根目录启动隔离服务。使用空闲的 8000 端口，沿用 #73 的临时 PostgreSQL/PostGIS 库、角色和真实鉴权。工具为两个账号各登记一份影像。在影像管理页面可把不同记录的拍摄日期设成同一天。

   ```powershell
   $py = 'E:/anaconda3/envs/change-detection-web/python.exe'
   $samples = 'E:/change_detection/模型库/变化检测/ticket-72-acceptance'
   & $py -X utf8 scripts/model_worker_acceptance.py --directory .tmp/ticket74-manual --port 8000 --image "$samples/before.tif" --image "$samples/after-partial.tif" --image "$samples/after-empty.tif" serve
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

## 页面操作

1. 展开“遥感影像分析模块 → 变化检测”，分别进入“地物分类对比”和“二值变化检测”。各选一个可用模型，先把同一条记录选作前后期，检查页面提示重选且不能开始。改为同日的两条不同记录后，可以提交。
2. 在二值页选 `before`、`after-partial` 和 LCD-Net，点击“开始检测”。刷新页面，按原顺序重选再提交。两次提交应显示相同进度，浏览器网络面板中两次提交响应的 `task_id` 应相同。离开页面并启动推理 Worker，完成后从“变化历史 → 二值变化检测”打开任务。用相同输入再次提交可从结果页打开原结果，历史中应只有一条该模型和输入组合的记录。
3. 用同一对输入分别提交 HANet、Changer。三种模型都要在结果页和历史详情核对实际版本、阈值、共同有效像素及图例，并各点击一次“下载 GeoTIFF”。使用 GIS 读取栅格，或用下表所列参考图逐像素和逐网格比较。
4. 把后期改为 `after-empty`。完成后应提示“两期影像没有共同有效区域，请重新选择影像”。该任务不计入成功历史。换用另一个账号，统一历史应只列该账号的结果；访问复制来的他人二值详情链接也不能读取结果。
5. 仅在隔离库给 LCD-Net 追加并验证归档的 `1.0.0`，切换生产版本。重新进入二值页确认下拉框显示 `1.0.0`，再打开先前的历史确认保存的版本仍为 `1.1.0`、阈值为 `0.5`。
6. 在分类页选择地物模型和两条影像，点击“开始检测”。检查两期分类、转移主图、六行六列的原始矩阵。若要复验零变化，可先在影像管理中登记同一 TIFF 的另一个记录，再选择两条记录提交。两个结果入口都应显示“检测完成，未发现变化（0 个图斑）”，同时保留对应的成功历史。
7. 在“变化历史”切换“全部模式”“地物分类对比”“二值变化检测”。在保有旧分类记录的验收库中，用旧链接 `/changeDetection/change-history?resultId=<数字>` 重新打开原矩阵。对地类总面积相同但互换位置的样例，应看到两个方向的非对角单元格有值。全新隔离库起始没有旧记录，旧格式矩阵和空间互换亦有受控回归用例。
8. 隔离复验结束后，停止这次启动的前端和两个 Worker。在后端根目录执行以下命令，等 `serve` 终端退出，再执行第二条核对清理结果。

   ```powershell
   & 'E:/anaconda3/envs/change-detection-web/python.exe' scripts/model_worker_acceptance.py --directory .tmp/ticket74-manual stop
   & 'E:/anaconda3/envs/change-detection-web/python.exe' scripts/model_worker_acceptance.py --directory .tmp/ticket74-manual check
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
& 'E:/anaconda3/envs/change-detection-web/python.exe' -X utf8 scripts/verify_torch_free_backend.py tests/test_binary_change_tasks.py tests/test_change_registry_workflow.py -q
```

### CGCS2000 真实影像对齐回归

从二值页面提交 2024 年裁剪影像（1 米）与 2025 年裁剪影像（0.8 米），使用 LCD-Net 1.1.0、阈值 0.5 和 3600 秒的大图推理配置。离开提交页后，从统一历史找回并下载 GeoTIFF。下载结果沿用前期网格，EPSG:4528、21,141 列 × 22,649 行。逐块统计得到 474,015,741 个未变化像素、4,762,970 个变化像素和 43,798 个 NoData 像素。抽查的 361 个位置均与原两期影像的共同有效性一致。

快速复验使用 `tests/test_change_alignment.py` 和两份保留原始 GeoKeys 的小图，覆盖 GeoTIFF 重写后的等价坐标系、不同基准、中央经线变化、错位及掩膜不符。
