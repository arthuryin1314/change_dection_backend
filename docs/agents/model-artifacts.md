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

