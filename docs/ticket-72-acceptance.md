# #72 HANet 与 Changer 包内对齐验收

HANet 和 Changer 各交付 `1.1.0`。两个归档均通过真实权重 GPU 推理及隔离模型库验证，可独立登记和选择版本。归档目录为 `E:/change_detection/模型库/变化检测`。

## 模型包与运行环境

| 模型 | 归档 ZIP | ZIP SHA256 | 包内容 SHA256 | 生产权重 SHA256 |
| --- | --- | --- | --- | --- |
| HANet | `hanet-1.1.0.zip` | `a826b06c4c9a1389e2a64ff897885037e9039963c690801ad8efbe5c80a43032` | `463d931960041e7157743bc65db831151aa25fee39f2329b18ccce2b8152d78a` | `7c3427b662c1f74f53488fb7afc6a120f80552bc6d21ed89aa176485dfc1b10e` |
| Changer | `changer-1.1.0.zip` | `9cf8e5bc3fa7b8709df464878624aa6db1ff278af75a3767e7daf5d0c7215183` | `dd65e5b3977251aa722c4e6f7c9ec81b934d2c9ffc290d32f31389f53bfa9a8d` | `14e27c9b5edd3be8c3e9478b735427e671378afbb6288244e583be8139290401` |

最终归档与构建输出的 ZIP SHA256 逐一相同。HANet 使用 `weights/best_mIoU_epoch_91.pth`，Changer 使用 `weights/best_mIoU_epoch_88.pth`。原 `hanet-1.0.0.zip` 和 `changer-1.0.0.zip` 已保留，归档前后 SHA256 分别为 `1f40775e217d678c95b7de1b2d1f6ddd538d138533c2aea92393d3ecd5920180` 和 `edc36d99fd7e42609ceb0ca33d567d11f11f38e318fb9d4c2e294b4227c2907a`。

两个包使用 `opencd110-torch271-cu128`，其批准镜像为 `sha256:01c37f01ce37de34856e4c53b153b352c8c571d845203922437d49a3e24d777b`，依赖 SHA256 为 `6f0cf7c63b98740059f7aabff0ff86d63fa00d99e2aaaad71d350ddc732113d5`。验收使用 `model_worker/runtime-profiles.example.json` 中的该配置和一块 NVIDIA RTX 5060 Ti。

两个包各自包含 `alignment.py`，逐字节与 LCD-Net `1.1.0` 归档中的同名文件一致。它们声明 `first-grid-nearest/v1`，在推理前把后期影像按最近邻对齐到完整的前期像素网格。分块为 256 像素，重叠为 48，批量为 1，尺寸除数为 32。两个模型分别使用自身配置和检查点，沿用前期 RGB、后期 RGB 的六通道输入顺序、各自预处理器的归一化、沿类别维的 softmax、变化类别 1 和 `0.5` 阈值。新旧版本中的 Open-CD 源码、配置、依赖文件和权重逐字节一致。

## 正式 GPU 推理与空间检查

每个场景均从 `scripts.verify_model_release` 运行最终归档，核对 ZIP、包内容、权重和依赖哈希。所有场景以前期 `before.tif` 为基准。

| 场景与后期输入 | HANet 1.1.0 | Changer 1.1.0 |
| --- | --- | --- |
| 外框相同但分辨率不同 `after-resolution.tif` | `hanet-resolution-mask.tif`，315 个有效，5 个 NoData | `changer-resolution-mask.tif`，315 个有效，5 个 NoData |
| 部分重叠 `after-partial.tif` | `hanet-partial-mask.tif`，139 个有效，181 个 NoData | `changer-partial-mask.tif`，139 个有效，181 个 NoData |
| 外框相交且无共同有效像素 `after-empty.tif` | `NO_COMMON_VALID_PIXELS`，退出码 1 | `NO_COMMON_VALID_PIXELS`，退出码 1 |
| 外框不重叠 `after-disjoint.tif` | `NO_SPATIAL_OVERLAP`，退出码 1 | `NO_SPATIAL_OVERLAP`，退出码 1 |

失败场景均提示重新选择影像，在加载权重前结束，且未保存结果。四个成功结果重新打开后的元数据均为 `EPSG:32650`、20 列 × 16 行、`1 m × 1 m`，仿射系数为 `[1, 0, 500000, 0, -1, 3200000]`，单波段类型为 `uint8`，NoData 为 `255`。有效掩膜和每个 `255` 像素的位置均与场景参考掩膜 `expected-resolution-valid.tif` 或 `expected-partial-valid.tif` 逐像素一致。前期孔洞中心 `(500012.5, 3199992.5)` 与两场景各自的后期孔洞中心 `(500007.5, 3199993.5)`、`(500015.5, 3199989.5)` 均正确恢复为 NoData。

分别从两个归档提取对齐实现复核空间位置。地面坐标 `(500010.5, 3199991.5)` 对应零基第 8 行、第 10 列。分辨率场景该处后期 RGB 为 `[63, 94, 125]`，部分重叠场景为 `[141, 172, 203]`，与各自原始后期影像在该坐标的像素值一致。四个正式结果的有效像素均为类别 `0`。受控回归使用已知变化位置验证了 `0`、`1`、`255` 三类像素及掩膜位置。

## 独立模型库基础验证

在隔离 PostgreSQL/PostGIS 库分别登记两个归档，保留各自已通过验证的 `1.0.0`，通过独立构建 Worker 验证新增的 `1.1.0` 后分别选择为生产版本。两个模型的新旧版本均为 `AVAILABLE`，旧版同网格小样各有 61 个有效像素；新版基础小样各有 44 个有效像素和 19 个 NoData，均使用一块 GPU 严格加载对应真实权重，使用各自 manifest 的 `0.5` 阈值。诊断摘要位于本机 `.tmp/ticket72-registry/evidence-1.1.0.json`。

Open-CD GPU 专项通过 6 项，覆盖两个适配器的真实概率输出和严格权重加载，以及 ORM 和 SQL 迁移两种库初始化路径下的版本独立性。后端无 Torch 全量回归通过 608 项、跳过 72 项，跳过项包括 49 项需单独开启的容器验收、22 项需要主机 Torch 的测试和 1 项需指定 DeepLabV3+ 正式归档的测试。本次另外通过 4 项主机 Torch 的 Open-CD 适配器回归。两次自动验收使用的独立 PostgreSQL/PostGIS 库均已清理。

### 手动模型库验收

1. 从后端仓库根目录启动隔离后端，在前端复用 #64 的启动方式，代理目标端口改为 `8172`，并使用隔离管理员登录。若是新建的隔离库，先从模型库目录上传两份 `1.0.0`，各创建一个逻辑模型，按第 3 步运行 Worker 后再追加新版本。见 [#64 隔离服务及前端启动说明](ticket-64-acceptance.md#页面与独立-cli)。

   ```powershell
   $py = 'E:/anaconda3/envs/change-detection-web/python.exe'
   & $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket72-live --port 8172 serve
   ```

2. 在模型库找到已有的 `HANet` 和 `Changer`，各点「追加版本」，分别上传对应的 `1.1.0` 归档。
3. 在另一终端的后端仓库根目录运行独立构建 Worker，每次 `--once` 最多处理一个版本。两次执行均结束后再刷新目录。

   ```powershell
   $py = 'E:/anaconda3/envs/change-detection-web/python.exe'
   foreach ($attempt in 1..2) {
     & $py -X utf8 -m model_worker --env-file .tmp/ticket72-live/worker.env `
       --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket72-live/jobs --once
     if ($LASTEXITCODE -ne 0) { throw '构建 Worker 执行失败' }
   }
   ```

4. 分别打开「版本状态」。预期 `1.0.0`、`1.1.0` 都显示「技术可用」，新版本诊断为 44 个有效像素、19 个 NoData 和一块 GPU。分别将两个模型的 `1.1.0` 设为生产版本，确认各自的版本行显示「生产版本」。结束后停止前端，并在后端仓库根目录请求隔离后端停止。

   ```powershell
   $py = 'E:/anaconda3/envs/change-detection-web/python.exe'
   & $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket72-live --port 8172 stop
   if ($LASTEXITCODE -ne 0) { throw '隔离后端停止失败' }
   ```

5. `stop` 会写入停止信号。等待运行 `serve` 的终端退出，再检查隔离资源。

   ```powershell
   $py = 'E:/anaconda3/envs/change-detection-web/python.exe'
   & $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket72-live --port 8172 check
   ```

## #74 交接

可复用的输入、独立参考掩膜和正式输出在 `E:/change_detection/模型库/变化检测/ticket-72-acceptance`，与本次后端检出目录相互独立。两模型在本组小样上产生了字节相同的掩膜。每个版本保留自己正式入口写出的文件。

| 交接文件 | SHA256 |
| --- | --- |
| `before.tif` | `3440818d3191c63648e93d46ca8a474a08f645ff26a8202fc73822491e8c7dcb` |
| `after-resolution.tif` | `c8c27f6e84be79f106083301d5a8157cc7ebe9f1ff1fa3ba5ebd9504b0d8580d` |
| `after-partial.tif` | `32ae67f751055b7422e2e5066809189a5acc32fc7ff0d5066a23427bbd1af614` |
| `after-empty.tif` | `ab20deb23159c26862c81b43c522b679b8f65f139273ff5f2039ea0677e61183` |
| `after-disjoint.tif` | `da88e441863c48c46831f44f47e59775677db25f92cb469782e3df2a6da8238c` |
| `expected-resolution-valid.tif` | `5e954eb2f98b692df64a77307c8dea0658dc85807a1a36b4d25c32b857bded70` |
| `expected-partial-valid.tif` | `307076d77dac6a4f206d8cf10a51b7c727fcfd9f10ec656141ca8289b1bf0911` |
| `hanet-resolution-mask.tif`、`changer-resolution-mask.tif` | `f4a10690f274ff88118db22e603f95b326424e4977eeca2ebfb8350546236860` |
| `hanet-partial-mask.tif`、`changer-partial-mask.tif` | `aae68dce89bd04b270e04a0681b8c16dc684f1cbfb20479b65dec7a4d56aae32` |

#72 验收时，本机业务推理配置只有 `torch271-cu128`。当时 #74 页面联验还需要补入上述 Open-CD 批准镜像和依赖身份，并保留大图处理所需的超时。#42 的正式推理配置已包含该批准项，大图推理超时为 3600 秒。当前预检和启动命令见 [#74 业务环境交付前检查](ticket-74-acceptance.md#在业务环境做交付前检查)。

若验收需要非空变化矢量，请另准备含变化样本，或使用已知变化位置的受控样本验证矢量输出。

### 复验命令

在后端仓库根目录运行。以下命令复验两个模型的部分重叠样例。复验其他场景时按场景表替换后期影像和结果路径。成功场景重新打开输出，与对应参考文件逐像素核对。失败场景检查退出码 1、错误代码和结果文件是否缺失。重复复验时为结果指定新的文件名。

```powershell
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$library = 'E:/change_detection/模型库/变化检测'
$samples = Join-Path $library 'ticket-72-acceptance'
$deps = '6f0cf7c63b98740059f7aabff0ff86d63fa00d99e2aaaad71d350ddc732113d5'
& $py -X utf8 -m scripts.verify_model_release `
  (Join-Path $library 'hanet-1.1.0.zip') `
  --profiles model_worker/runtime-profiles.example.json `
  --zip-sha256 a826b06c4c9a1389e2a64ff897885037e9039963c690801ad8efbe5c80a43032 `
  --package-sha256 463d931960041e7157743bc65db831151aa25fee39f2329b18ccce2b8152d78a `
  --weight-sha256 7c3427b662c1f74f53488fb7afc6a120f80552bc6d21ed89aa176485dfc1b10e `
  --dependency-sha256 $deps `
  --inputs (Join-Path $samples 'before.tif') (Join-Path $samples 'after-partial.tif') `
  --result .tmp/ticket72/recheck-hanet-partial.tif
if ($LASTEXITCODE -ne 0) { throw 'HANet 正式入口验收失败' }

& $py -X utf8 -m scripts.verify_model_release `
  (Join-Path $library 'changer-1.1.0.zip') `
  --profiles model_worker/runtime-profiles.example.json `
  --zip-sha256 9cf8e5bc3fa7b8709df464878624aa6db1ff278af75a3767e7daf5d0c7215183 `
  --package-sha256 dd65e5b3977251aa722c4e6f7c9ec81b934d2c9ffc290d32f31389f53bfa9a8d `
  --weight-sha256 14e27c9b5edd3be8c3e9478b735427e671378afbb6288244e583be8139290401 `
  --dependency-sha256 $deps `
  --inputs (Join-Path $samples 'before.tif') (Join-Path $samples 'after-partial.tif') `
  --result .tmp/ticket72/recheck-changer-partial.tif
if ($LASTEXITCODE -ne 0) { throw 'Changer 正式入口验收失败' }
```
