# #67 SAM_RS 接入与验收

## 交付内容

SAM_RS 作为独立的 `land-cover` 模型包接入统一单输入运行契约。适配器只负责 CUDA 模型加载、权重校验后的前向推理和六类概率输出；GeoTIFF 读取、分块、`overlap=128` 融合、无效像素传播和分类掩膜写出仍由 `rs_runner` 负责。

当前实现保留 CUDA 不可用时的明确失败路径：版本进入 `VALIDATION_FAILED`，记录结构化原因，且不会影响其他模型版本。

## 产物与哈希

- 归档 ZIP：`E:/change_detection/模型库/地物识别模型库/地物识别模型库/5. SAM_RS/SAM_RS/sam-rs-1.0.0.zip`
- 权重 SHA256：`2860d0fb9a288590df023ec76f51578ba7a83f030ea0296b870a3872f284b68c`
- `package_sha256`：`f500bc9dedd2d66361982fd0023ffaa76a8528359e6bc9d21ca35205f92afa0e`
- ZIP 文件 SHA256：`903a9801be07628ce2ea119a38ece95a42520cb95600ea8954fb997c0c54a83c`
- `dependency_sha256`：`1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24`

## 自动验证

在后端仓库执行：

```powershell
python -m pytest tests/test_sam_rs_model_package.py -q -ra
python -m pytest tests/test_sam_rs_model_package.py tests/test_land_cover_model_packages.py tests/test_rs_runner.py tests/test_model_worker_profiles.py -q -ra
```

在前端仓库执行：

```powershell
npm run test:model-catalog
npm run type-check
npm run build
```

前端模型目录和识别选择器使用服务端 `land-cover` 契约动态加载，本票不增加固定模型枚举。

## 手动验收

1. 使用批准的 `torch271-cu128` GPU 运行环境、同一 `DATABASE_URL`、`MODEL_ASSET_DIR` 和 `model_worker/runtime-profiles.example.json`，启动后端、构建 Worker、推理 Worker 和前端 Vite。
2. 以管理员进入模型库，上传归档的 `sam-rs-1.0.0.zip`，模型名称填写 `SAM_RS`。
3. 若验证通过，确认版本显示“技术可用／当前生产版本”，诊断中包含 `model_type=land-cover`、`version=1.0.0`、`inputs=1`、`output.contract=land-cover-6/v1`、`overlap=128`，并确认 CRS、transform、尺寸和有效像素结果存在。
4. 在地物识别页选择 `SAM_RS` 执行一次识别，确认任务完成、结果历史记录模型名称/版本、六类面积和分类图；输出 GeoTIFF 的 CRS、transform、尺寸与输入一致，nodata 为 `255`。
5. 若验证失败，确认模型库显示“验证失败/暂不兼容”，诊断中有结构化失败码和原因；随后确认其他已有地物模型仍可用、生产版本不变。
6. 以普通用户登录，确认只能查看公开目录，不能看到日志、内部路径、哈希，也不能上传、重试、下线或下载模型资产。
7. 收尾运行 Worker 的 `--recover-only` 及既有 `scripts/model_worker_acceptance.py ... stop/check`，确认容器、临时任务目录和上传临时文件已清理。

真实 GPU、Docker、PostgreSQL 和登录态页面验收依赖本机批准环境；缺少这些环境时，不能将跳过项报告为完整通过。
