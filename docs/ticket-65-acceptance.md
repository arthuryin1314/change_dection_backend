# #65 DA-DLV3+ / U-Net / UNetFormer / TransUNet 模型包接入

四个模型各自登记为 `land-cover`、版本 `1.0.0`，均声明 `land-cover-6/v1`、RGB 三波段、六类双射映射和独立权重。适配器只接收 `rs_runner` 提供的 float32 NCHW 块概率输入；GeoTIFF 读取、原生网格、分块、融合、nodata 和整图输出仍由 runner 负责。

正式权重不进入 Git。构包入口为 `scripts/build_land_cover_package.py --model {da_dlv3,unet,unetformer,transunet} --weights <path>`，四个兼容入口分别为 `build_*_package.py`。构包前检查外部生产权重 SHA256，解析 ZIP 后再次核对；任何不匹配均不会发布输出。

本次本机执行：

- 四个正式包均构建并解析成功，唯一权重哈希分别为 `82fb5f88152243874749f94b115b023fc6fd9950567458fa659087c5f3e1ad56`、`99e5532d10117349d2a64f434549eb43ccb35db4bab57f31d0ebe49ff1919077`、`2dd82589848f87685dbd3bb9b6b482927254f153f61f652759b2c3d3c43904c3`、`741a5e8c0961033b1037a37e95dd3a8b1fde057477cc5ad79968cec33d6a49a5`。
- `pytest tests/test_land_cover_model_packages.py tests/test_rs_runner.py tests/test_inference_catalog.py tests/test_model_worker_profiles.py -q -ra`：54 passed、6 skipped。4 个 adapter 数值用例因当前 Web 解释器无 Torch 跳过，2 个目录集成用例因无 PostgreSQL 跳过；这些跳过不计为通过。
- 前端 `npm run type-check`、`npx eslint src/views/identification tests/identificationPage.test.mjs --no-cache`、`node --test tests/identificationPage.test.mjs`（4 passed）和 `npm run build` 均通过。新增回归确认四个已完成 Worker 验证的地物模型会出现在地物识别选择器。

未执行真实 GPU/容器 Worker 验收：当前会话未启用批准的 Torch/CUDA 容器和隔离 PostgreSQL。部署环境应分别上传四个 ZIP，运行独立 Build/Inference Worker，并在管理员和普通用户页面确认四个模型的 `AVAILABLE`、生产版本和地物识别业务过滤。
