# #65 DA-DLV3+ / U-Net / UNetFormer / TransUNet 模型包接入

四个模型各自登记为 `land-cover`、版本 `1.0.0`，均声明 `land-cover-6/v1`、RGB 三波段、六类双射映射和独立权重。适配器只接收 `rs_runner` 提供的 float32 NCHW 块概率输入；GeoTIFF 读取、原生网格、分块、融合、nodata 和整图输出仍由 runner 负责。

正式权重不进入 Git。在模型库 `公共工具/` 运行 `scripts/build_land_cover_package.py --model {da_dlv3,unet,unetformer,transunet} --weights <path>`，也可用对应的 `build_*_package.py`。构包前校验生产权重 SHA256，构包后再次核对 ZIP 中的权重。构包及输出归档见[模型开发和归档指引](agents/model-artifacts.md)。

本次本机执行：

- 四个正式包均构建并解析成功，唯一权重哈希分别为 `82fb5f88152243874749f94b115b023fc6fd9950567458fa659087c5f3e1ad56`、`99e5532d10117349d2a64f434549eb43ccb35db4bab57f31d0ebe49ff1919077`、`2dd82589848f87685dbd3bb9b6b482927254f153f61f652759b2c3d3c43904c3`、`741a5e8c0961033b1037a37e95dd3a8b1fde057477cc5ad79968cec33d6a49a5`。
- `pytest tests/test_land_cover_model_packages.py tests/inference/test_rs_runner.py tests/model/test_inference_catalog.py tests/model/test_model_worker_profiles.py -q -ra`：54 passed、6 skipped。4 个 adapter 数值用例因当前 Web 解释器无 Torch 跳过，2 个目录集成用例因无 PostgreSQL 跳过；这些跳过不计为通过。
- 前端 `npm run type-check`、`npx eslint src/views/identification tests/identificationPage.test.mjs --no-cache`、`node --test tests/identificationPage.test.mjs`（4 passed）和 `npm run build` 均通过。新增回归确认四个已完成 Worker 验证的地物模型会出现在地物识别选择器。

## 后续环境修正与容器验收（2026-11-17）

初始包的环境声明哈希未被批准的 `torch271-cu128` 镜像收录，导致 Worker 在加载模型前返回 `ENVIRONMENT_NOT_APPROVED`。四个包已统一到镜像中实际可用的 PyTorch 2.7.1/CUDA 12.8 与 torchvision 依赖身份 `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24`，并将该依赖身份加入 `model_worker/runtime-profiles.example.json`。TransUNet 的旧版配置对象和可选 scipy 路径改为包内兼容实现；UNetFormer 用 torchvision ResNet-18 特征骨干和包内注意力张量变换替代运行时 timm/einops 依赖。

重新构包输出位于 `.tmp/ticket65/`：`da_dlv3-approved.zip`、`unet-approved.zip`、`unetformer-approved.zip`、`transunet-approved.zip`，四个包的版本均为 `1.0.0`。此前数据库中的 DA-DLV3+ 失败版本已删除，因此该版本号可以重新上传。

在不可变镜像 `sha256:41aee04dd50c079d38ab47f5810b54919a8433990cb4817f50efe23ab536ace7`、GPU `RTX 5060 Ti` 上，四个真实权重均完成加载、前向推理和完整 `rs_runner` 容器契约验证；每个样例均返回 `valid_pixels=62`、`batches=1`。包解析与相关回归为 **58 passed、2 skipped**（仅隔离 PostgreSQL 用例跳过）。

管理员可将四个包分别上传为 `1.0.0`，并使用同一批准运行配置启动 Build Worker。

## 页面实测验收（用户，2026-11-17）

用户已在地物识别页面分别使用 DA-DLV3+、U-Net、UNetFormer 和 TransUNet 对影像执行识别，四次任务均成功完成并保存结果。页面结果列表显示四个模型对应的已保存结果，未再出现 `ENVIRONMENT_NOT_APPROVED`。
