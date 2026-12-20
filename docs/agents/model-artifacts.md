# 模型包产物归档

模型库根目录为 `E:/change_detection/模型库`。在 `公共工具/` 运行构包脚本与专属测试，运行方法见该目录的说明和[迁移记录](../../evidence/spec-17/model-archive/README.md)。平台通过 ZIP 接收模型，不需要挂载模型库。

| 模型标识 | 模型目录（相对模型库） |
| --- | --- |
| `deeplab_xception` | `地物识别/01-DeepLabV3+` |
| `da_dlv3` | `地物识别/02-DA-DLV3+` |
| `unet` | `地物识别/03-U-Net` |
| `unetformer` | `地物识别/04-UNetFormer` |
| `transunet` | `地物识别/05-TransUNet` |
| `sam_rs` | `地物识别/06-SAM_RS` |
| `afenet` | `地物识别/07-AFENet` |
| `deepkanseg` | `地物识别/08-DeepKANSeg` |
| `wssnet_tiny` | `地物识别/09-WSSNet_Tiny` |
| `emcad` | `地物识别/10-EMCAD` |
| `selfreg_unet` | `地物识别/11-SelfReg-UNet` |
| `efficientvim` | `地物识别/12-EfficientViM` |
| `hanet` | `变化检测/01-HANet` |
| `changer` | `变化检测/02-Changer` |
| `lcd_net` | `变化检测/03-LCD-Net` |

- `01-原始工程/` 是现有训练工程的目录联接，权重仍在工程内。不要覆盖生产权重。Open-CD 两个模型、四模型独立训练包分别共享原始工程。
- `02-平台工程/` 保存参与打包的源码、适配器、环境和版本声明。保留 `source.json` 中的原始来源和权重哈希。HANet、Changer 还使用 LCD-Net 的 `alignment.py`。
- `03-发布包/` 保存正式 ZIP。先构建到临时目录，解析并核对版本、权重和 ZIP SHA256，再归档到对应模型目录。不得覆盖同名不同内容的历史包。记录构建与归档哈希和路径。

默认 ZIP 文件名从模型自己的 `manifest.yml` 读取版本。修正会改变预测的适配器时提升版本，在模型库中保留原版本，方便对照已有结果。

上传前使用 `python -m scripts.verify_model_release` 检查归档 ZIP，具体参数见 [#68 的可执行示例](../ticket-68-acceptance.md#已归档-zip-的-gpu-验证)。使用实际批准的 GPU 镜像、真实权重和小 GeoTIFF，确认加载、预测和写出分类掩膜均成功。若替换过训练框架算子，还要用相同权重、预处理和非均匀输入，对照原实现的逐类概率和分类图。

修改环境批准项前，运行 `python -m scripts.model_worker_preflight`，通过 `--build-config` 和 `--inference-config` 分别指定两个进程实际加载的配置，通过 `--env-file` 指定数据库配置。保留仍有生产版本使用的批准项，或先完成版本切换再清理。

## 二值变化检测的空间验收

修改模型包对齐、runner 或 Worker 的空间校验后，在后端仓库根目录先运行 CPU 回归。两份 `tests/fixtures/cgcs2000-zone40-*.tif` 保留了真实影像的 GeoKeys 和仿射变换，像素为合成数据。pytest 默认收集这两组回归，无需业务库或 GPU。

```powershell
python -X utf8 -m pytest -q tests/inference/test_change_alignment.py tests/inference/test_inference_output_spatial.py
if ($LASTEXITCODE -ne 0) { throw '空间回归失败' }
```

双时相正例须接受 GDAL 重写后的等价 CRS，沿用前期网格，并得到 39 个有效像素和 24 个 NoData。反例须拒绝更换基准、改变中央经线、移动仿射网格和填补无效孔洞。Worker 回归另外检查输出的 CRS、尺寸、类型、波段数和 NoData。

发布双时相模型包或修改 runner 的对齐行为时，用最终归档和 Worker 批准的 GPU 镜像运行正式包验收。两个成功场景应保留前期网格并与参考有效范围逐像素一致。两个预期失败场景均须退出 1 且无结果文件。

| 后期输入 | 预期 |
| --- | --- |
| `after-resolution.tif` | 不同分辨率，315 个有效像素和 5 个 NoData |
| `after-partial.tif` | 部分重叠，139 个有效像素和 181 个 NoData |
| `after-empty.tif` | 外框相交但无共同有效像素，`NO_COMMON_VALID_PIXELS` |
| `after-disjoint.tif` | 外框不重叠，`NO_SPATIAL_OVERLAP` |

沿用 [#72 正式包复验命令](../ticket-72-acceptance.md#复验命令)，按上表替换后期输入并为每个场景指定新的输出文件。业务页面的提交、历史找回和 GeoTIFF 下载另按 [#74 页面验收](../ticket-74-acceptance.md) 验证。

