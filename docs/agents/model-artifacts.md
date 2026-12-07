# 模型包产物归档

构建或重新生成地物识别模型包后，先完成包解析和权重哈希校验，再将最终 `.zip` 归档到模型库对应目录：

- `DA-DLV3+` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\1. DA-DLV3+（创新模型）\DA-DLV3+`
- `U-Net` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\2. U-Net\unet-pytorch-main`
- `UNetFormer` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\3. UNetFormer\Unetformer\GeoSeg-main`
- `TransUNet` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\4. TransUnet\4. TransUnet\TransUNet-main`
- `AFENet` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\6. AFENet\AFENet-main`
- `DeepKANSeg` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\7. DeepKANSeg\DeepKANSeg`
- `WSSNet_Tiny` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\8. WSSNet_Tiny\WSSNet_Tiny`
- `EMCAD` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\9. EMCAD\EMCAD`
- `SelfReg-UNet` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\10. SelfReg-UNet\SelfReg-UNet`
- `EfficientViM` → `E:\change_detection\模型库\地物识别模型库\地物识别模型库\11. EfficientViM\EfficientViM`

后端 `.tmp` 目录只用于构建和验收中间产物。完成验收时，核对归档 ZIP 与构建输出的 SHA256 一致，并在验收记录中写明最终归档路径。

默认 ZIP 文件名从模型自己的 `manifest.yml` 读取版本。修正会改变预测的适配器时提升版本，在模型库中保留原版本，方便对照已有结果。

上传前使用 `python -m scripts.verify_model_release` 检查归档 ZIP，具体参数见 [#68 的可执行示例](../ticket-68-acceptance.md#已归档-zip-的-gpu-验证)。使用实际批准的 GPU 镜像、真实权重和小 GeoTIFF，确认加载、预测和写出分类掩膜均成功。若替换过训练框架算子，还要用相同权重、预处理和非均匀输入，对照原实现的逐类概率和分类图。

修改环境批准项前，运行 `python -m scripts.model_worker_preflight`，通过 `--build-config` 和 `--inference-config` 分别指定两个进程实际加载的配置，通过 `--env-file` 指定数据库配置。保留仍有生产版本使用的批准项，或先完成版本切换再清理。

## 二值变化检测的空间验收

修改模型包对齐、runner 或 Worker 的空间校验后，在后端仓库根目录先运行 CPU 回归。两份 `tests/fixtures/cgcs2000-zone40-*.tif` 保留了真实影像的 GeoKeys 和仿射变换，像素为合成数据。pytest 默认收集这两组回归，无需业务库或 GPU。

```powershell
python -X utf8 -m pytest -q tests/test_change_alignment.py tests/test_inference_output_spatial.py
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

