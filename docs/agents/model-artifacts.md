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

