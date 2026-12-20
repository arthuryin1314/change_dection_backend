# #71 LCD-Net 双时相对齐与推理验收

## 归档和运行环境

| 项目 | 已验收值 |
|---|---|
| LCD-Net 版本 | `1.1.0` |
| 归档 ZIP | `E:/change_detection/模型库/变化检测/lcd-net-1.1.0.zip` |
| ZIP SHA256 | `b046f010311e8fab61d933ff4fc29231802d3407e4dcd130a74aae3e512f3077` |
| 包内容 SHA256 | `ba982cd8558c0faf5f4ffc0ee92b3e4d6f5b2d3bdf602f1718a77db46384a2c5` |
| 权重 SHA256 | `107cb9a00768bc70e3eafca89659150364f9570cfd35957b7bc34e87ecb4c6b6` |
| 依赖 SHA256 | `9031c1a51ec82377fab3b67176ae74923fdfb130d5c97c7e8c201025aa72a9a9` |
| 批准镜像 | `sha256:41aee04dd50c079d38ab47f5810b54919a8433990cb4817f50efe23ab536ace7` |

构建产物与最终归档的 ZIP SHA256 一致。生产权重沿用 `weights/LCD_Net_best_iou.pth`。原 `lcd-net-1.0.0.zip` 保留，旧包同网格样例在同一批准镜像中得到 61 个有效像素。

## 运行约定

双时相包通过 manifest 声明 `alignment: first-grid-nearest/v1`，并在适配器中提供 `align_pair(inputs, outputs, bands)`。`inputs` 是有序的前期和后期原始 GeoTIFF，`outputs` 是 runner 给出的两条临时写入路径，`bands` 是 manifest 的输入波段。LCD-Net 以完整的前期像素网格为基准，后期影像按地理坐标做最近邻重采样。有效范围由两期的所选波段掩膜取交集。

平台以原始影像核对两份对齐结果的 CRS、仿射、像素大小、行列数和共同有效范围。校验通过后才加载权重，沿用切片、概率融合和 GeoTIFF 写出。未声明对齐的双时相旧包沿用同网格输入约定。

通过校验的 `mask.tif` 保存同一结果网格和共同有效范围，像素值 `1` 为变化，`0` 为未变化，`255` 为 NoData，包含覆盖区内的无效孔洞。页面、历史、面积和矢量导出可从同一张已保存的 GeoTIFF 恢复这一区域。业务提交、历史关联及页面读取由后续票接入。

## 正式入口复验

在后端仓库根目录执行。工作区本次验收的输入和独立有效范围参考位于 `.tmp/ticket71/manual`。在另一台机器可用同样参数传入本地两期原始 GeoTIFF。

```powershell
python -X utf8 -m scripts.verify_model_release `
  'E:/change_detection/模型库/变化检测/lcd-net-1.1.0.zip' `
  --profiles model_worker/runtime-profiles.example.json `
  --zip-sha256 b046f010311e8fab61d933ff4fc29231802d3407e4dcd130a74aae3e512f3077 `
  --package-sha256 ba982cd8558c0faf5f4ffc0ee92b3e4d6f5b2d3bdf602f1718a77db46384a2c5 `
  --dependency-sha256 9031c1a51ec82377fab3b67176ae74923fdfb130d5c97c7e8c201025aa72a9a9 `
  --weight-sha256 107cb9a00768bc70e3eafca89659150364f9570cfd35957b7bc34e87ecb4c6b6 `
  --inputs .tmp/ticket71/manual/before.tif .tmp/ticket71/manual/after-partial.tif `
  --result .tmp/ticket71/manual/lcd-net-result.tif
```

本工作区也可执行 `powershell -File .tmp/ticket71/manual/verify.ps1`，一次运行归档验收并重新打开结果，与参考 GeoTIFF 逐像素核对。

## 验收结果

真实权重在 NVIDIA RTX 5060 Ti 上完成推理。前期为 1 米像素，后期为 2 米像素并与前期部分重叠。重新打开保存结果，CRS 为 `EPSG:32650`，宽 20 列、高 16 行，像素为 `1 m × 1 m`，仿射系数为 `[1, 0, 500000, 0, -1, 3200000]`。共同有效像素为 139，NoData 像素为 181。前期孔洞 `(500012.5, 3199992.5)` 和后期孔洞 `(500015.5, 3199989.5)` 均恢复为 NoData。独立读取归档对齐实现，已知地物中心 `(500010.5, 3199991.5)` 对应参考网格的零基行 8、列 10，后期 RGB 为 `[141, 172, 203]`。

本真实权重小样的 139 个有效像素均预测为 `0`。`tests/inference/test_change_alignment.py` 另以预期位置已知的输入重开结果，验证了 `0`、`1` 和 `255` 三种像素值及逐像素掩膜。

| 验收情形 | 正式入口结果 |
|---|---|
| 两期外框不重叠 | `NO_SPATIAL_OVERLAP`，提示重新选择影像 |
| 两期外框相交，掩膜交集为空 | `NO_COMMON_VALID_PIXELS`，提示重新选择影像 |
| 包返回错位的 GeoTIFF 网格 | `ALIGNMENT_VALIDATION_FAILED`，提示检查模型包 |

三种失败均在加载权重前结束，未保存结果。错位样例来自独立的测试 ZIP，正式归档保持上述哈希。
