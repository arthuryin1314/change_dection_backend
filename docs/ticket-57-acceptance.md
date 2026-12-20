# #57：统一推理契约与 rs_runner 验收

本票提供容器侧 Python 入口 `rs_runner.run(manifest, input_paths, output_path, adapter)`，不接入 Web 请求、真实模型、Worker、Docker 或业务页面。以下操作只使用 CPU、NumPy 和合成 GeoTIFF，无需前端、GPU、真实权重或数据库。

## 接口和责任

- 调用者提供已校验的 `ModelManifest`、按时间排列的一个/两个输入路径、输出路径和已配置的适配器实例。适配器只实现 `load()` 与单输入 `predict(batch)` 或双输入 `predict(batch_t1, batch_t2)`；`load()` 每次运行调用一次。模型配置/权重的位置由适配器构造阶段明确传入，不由 runner 查找宿主机目录。
- runner 读 manifest 的波段（从 1 起）、转换 `input_dtype`，再应用 `value * normalization.scale + normalization.offset`。传入适配器的 NCHW 始终为 float32，只有 `input_dtype: float64` 时为 float64；整数输入归一化后不会再转回整数。整数转换拒绝超范围或非整数有效值，避免静默溢出/截断。适配器负责模型特有的归一化、网络结构、权重、设备迁移、激活及块内后处理，勿重复应用公共线性归一化。
- 预测必须是 CPU NumPy 浮点数组 `(N,C,tile_size,tile_size)`，有限、每项在 `[0,1]`，逐像素类别概率和为 1（绝对容差 `1e-4`）。GPU 张量应由适配器转到 CPU NumPy；标签、logits、错误批次/类别/空间尺寸直接失败。
- 地物识别继续使用 `land-cover-6/v1` 六类及 `class_mapping`（源概率通道 → 规范类别 ID 的双射），融合后 argmax 再映射。不能完整映射的包在上传解析时被拒绝。
- 变化检测现在要求 `change-detection-2/v1`，类别表必须为 `0: 未变化`、`1: 变化`，显式填写 `threshold`（`0..1`）。runner 融合概率后按 `P(变化) >= threshold` 输出 1，否则输出 0。阈值是模型版本的 manifest 资产，修改它要上传新版本。
- LCD-Net 适配器将已 sigmoid 的 `(N,1,H,W)` 交给 `change_probabilities(value, change_channel=0)`；HANet/Changer 将已 softmax 的 `(N,2,H,W)` 传入，并明确哪个源通道表示变化。helper 返回 `[未变化, 变化]` 两通道，此时 manifest 填 `class_mapping: [0,1]`。helper 不将任意 logits 猜测为概率。也可自行完成等价转换；若保持源两通道顺序，manifest 必须准确映射。
- 旧地物包格式和 #56 地物上传样例仍有效。#56 仅有的一份双输入测试曾沿用地物六类，现改为合法二类样例；以前缺阈值或使用六类地物表的变化包须更新 manifest、作为新版本上传，不能用于新运行契约。未改写已有数据库记录或资产。
- `tile_size` 继续要求可被 `size_divisor` 整除；边缘补到完整 tile，补充值为归一化后的 0。双输入必须 CRS、transform、宽高、像素尺寸和网格完全一致，否则拒绝且不加载模型、不重采样。两期使用相同窗口和有效掩膜交集，只有选定波段均有效的像素参与推理/输出；黑色零值本身仍可有效。有效像素出现 NaN/Inf 会失败，已由 nodata/掩膜标记无效的 NaN 不参与推理。
- 每一 tile 行内按 `batch_size` 调度，包括尾批；全无效 tile 跳过前向。Hann 权重使用 `hanning(tile_size+2)[1:-1]` 的二维外积，让图像外边缘及无重叠时也有严格正权。先累积浮点概率再转换类别，不能先逐块 argmax 或末块覆盖。
- runner 持有并关闭栅格句柄及临时输出，不管理模型设备资源。返回 `RunResult(output_path, valid_pixels, batches, accumulator_bytes)`。输入/网格错误抛 `RunnerInputError`，概率契约错误抛 `AdapterContractError`，load/forward 异常包装为 `AdapterExecutionError` 并保留原始异常链；文件系统错误保持原始异常。
- 输出为原生 CRS/transform/宽高的单波段 uint8 GeoTIFF，`255` 独立表示 nodata，`0` 仍是有效背景/未变化；GDAL `BIGTIFF=IF_SAFER` 按输出大小选择 TIFF 格式。先在目标同目录写临时 TIFF，关闭成功后 `os.replace` 原子替换；替换前的正常异常路径清理临时文件并保留旧目标。拒绝输出与输入指向同一文件。强制终止进程/断电时的遗留临时文件回收属于 Worker 后续工作。

条带由 `C×min(tile_size,H)×W` 个 float64 概率、同高宽 float64 权重和 bool 有效掩膜组成，实际数组字节数为 `(8C+9)×min(tile_size,H)×W`。`accumulator_bytes` 只统计这三个常驻数组；不代表进程峰值。读块、批次、预测和浮点运算另有 `O(batch_size×tile_size²×(波段数×输入数+C))` 临时内存，GDAL 缓存限定 16 MiB，模型/GPU 的内存由适配器与后续 Worker 管理。内存随影像宽度、tile、批量和类别数增长，不随大图高度增长。测试还用 tracemalloc 对比不同高度的实际 Python/NumPy 峰值；它不测 GDAL 原生分配或 GPU 峰值。

## 准备和正向操作

在 PowerShell 中执行。路径可替换为另一套已安装项目开发依赖的 Python：

```powershell
Set-Location E:\change_detection\change_detection_backend
$runnerPython = 'E:\anaconda3\envs\change-detection-web\python.exe'
$env:PYTHONUTF8 = '1'
& $runnerPython tests/acceptance/rs_runner_demo.py prepare
& $runnerPython tests/acceptance/rs_runner_demo.py run land-cover
& $runnerPython tests/acceptance/rs_runner_demo.py run sigmoid
& $runnerPython tests/acceptance/rs_runner_demo.py run softmax
```

全部可重复执行。样例保存在 `.tmp/ticket-57`：三幅 9×7 三波段 GeoTIFF、两份可编辑 manifest、三份预测结果。输入采用 `EPSG:4528`，transform 为 `[0.8,0,500000,0,-0.8,3200000]`。每次运行先打印统计，再重新打开结果检查空间信息/有效数/直方图：

| 结果 | 有效像素 | 批次数 | 条带数组字节 | 预期直方图 |
|---|---:|---:|---:|---|
| land-cover.tif | 62 | 12 | 2052 | `0:7, 1:7, 2:7, 3:13, 4:14, 5:14, 255:1` |
| sigmoid.tif | 61 | 12 | 900 | `1:61, 255:2` |
| softmax.tif | 61 | 12 | 900 | `1:61, 255:2` |

可在 GIS 软件中打开 TIFF，或执行只读查看：

```powershell
& $runnerPython tests/acceptance/rs_runner_demo.py inspect .tmp/ticket-57/land-cover.tif
```

把 `.tmp/ticket-57/change.yml` 的 `threshold` 从 `0.7` 改成 `0.9`，重新运行 sigmoid/softmax，应均变为 `0:61, 255:2`。再次 `prepare` 可恢复初始样例。

## 错误和原子输出

```powershell
& $runnerPython tests/acceptance/rs_runner_demo.py run mismatch
$LASTEXITCODE  # 2，RunnerInputError：网格不一致
& $runnerPython tests/acceptance/rs_runner_demo.py run bad-probabilities
$LASTEXITCODE  # 2，AdapterContractError：NaN 概率
& $runnerPython tests/acceptance/rs_runner_demo.py run load-failure
$LASTEXITCODE  # 2，AdapterExecutionError：load 失败，并打印原因
& $runnerPython tests/acceptance/rs_runner_demo.py run late-failure
$LASTEXITCODE  # 2，已写首条带后 predict 失败，并打印原因
```

对应失败输出不应存在。已有成功目标受保护：

```powershell
$beforeHash = (Get-FileHash .tmp/ticket-57/land-cover.tif).Hash
& $runnerPython tests/acceptance/rs_runner_demo.py run late-failure --output .tmp/ticket-57/land-cover.tif
$LASTEXITCODE  # 2
$beforeHash -eq (Get-FileHash .tmp/ticket-57/land-cover.tif).Hash  # True
@(Get-ChildItem .tmp/ticket-57 -Force -Filter '*.tmp.tif').Count  # 0
```

## 自动验证

```powershell
$env:TEMP = 'E:\change_detection\change_detection_backend\.tmp'
$env:TMP = $env:TEMP
& $runnerPython -m pytest tests/inference/test_rs_runner.py tests/model/test_model_packages.py -q --tb=short
& $runnerPython scripts/verify_torch_free_backend.py
```

完整入口会创建、迁移并删除隔离 PostgreSQL 数据库，检查无 Torch 真实应用启动并执行全套测试；需要本机 `.env` 中数据库账号具备建库及 PostGIS 权限，不修改业务库。仓库没有另行配置的 Python 类型检查、lint 或 CI 入口，本票不新增通用检查框架。

这些操作验证统一契约、空间/掩膜、融合、原子写出与条带内存，不能证明真实网络精度、真实模型激活/映射正确性、GPU OOM 行为或容器/Worker 安全隔离；这些属于模型适配和后续运行票。未从旧 `predict_large_12models.py` 复制实现，沿用分块与批量的基本思路，按新契约实现概率融合和有效掩膜。

## 2026-10-25 实际验证记录

- 相关契约/包解析：77 项通过；最终完整入口：392 项通过、0 跳过，包含无 Torch 的真实应用启动、真实 PostgreSQL 迁移与 ORM 建表路径。脚本退出 0，确认删除本轮隔离库 `torch_free_check_c36d75978efd47569b3f8609a8d5e918`。保留依赖的弃用提示及原有重复 ZIP 条目测试警告。
- 沙箱首次运行在连接本机 PostgreSQL 时被权限边界拒绝，尚未建库；通过实际权限流程获准在沙箱外重跑后完整通过。未修改业务数据库。
- 实现代理及主代理分别实际运行样例；主代理在独立 `.tmp/ticket-57-parent-check` 目录复核三类正向直方图/空间信息、四类错误返回 2、晚期失败旧目标哈希保持不变及临时文件数为 0。阈值改为 0.9 后，两类变化预测均为 `0:61,255:2`。
- Standards / Spec 双轴审查无待修复 findings；Spec 另以 60 组 tile、overlap、宽高和 nodata 组合，将非恒定空间概率的条带输出与独立整图 float64 Hann 参考对比，一致。仓库测试另包含 `tile_size=1`、零重叠、尾批及真实 Python/NumPy 内存峰值验证。
- 工作区未提交、未推送、未关闭 issue；未接入真实模型或业务推理入口。
