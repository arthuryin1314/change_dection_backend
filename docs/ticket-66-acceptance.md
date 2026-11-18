# #66 AFENet / DeepKANSeg 模型包接入与验收

## 交付内容

AFENet 和 DeepKANSeg 各自作为独立的 `land-cover` 模型包接入统一运行契约。适配器只负责模型加载、块内归一化和前向概率输出；GeoTIFF 读取、切片、`overlap=128` 的 Hann 概率融合、无效像素传播和分类掩膜写出由 `rs_runner` 负责。两份 manifest 的输出契约均为 `land-cover-6/v1`，版本均为 `1.0.0`。

前端识别页已经有按 `modelType=land-cover` 和 `business=land-cover` 动态加载模型的能力，本票补充六模型选择器回归，生产组件无需增加固定模型枚举。

## 资产与哈希

正式包已归档到模型库：

| 模型 | ZIP | 权重 SHA256 | `package_sha256` | ZIP 文件 SHA256 |
|---|---|---|---|---|
| AFENet | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/6. AFENet/AFENet-main/afenet-1.0.0.zip` | `e8bcb931bb32e65e1c4582fef938a4fc23a67fed5f4489dfe86c9695e21db266` | `5c0f4e36fb1c0708002f43b52f3d54bf3f332ba818c7a01d4f65c28fb26bc03d` | `2825a2389b24bbdac010629f94a4f91e6b4c7b818cfe961eba8461e23f4ba254` |
| DeepKANSeg | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/7. DeepKANSeg/DeepKANSeg/deepkanseg-1.0.0.zip` | `2666bf46ef0037a143930b90e64bbf24ec5cdd0b6df20b9590c40f58ffc53589` | `c2156960adea78cd049bab92cf26231240af2803e8adca16f688e4c2ef2c24e5` | `0307978772456836e1e6750af8a890d2f70e46e32ea8ea2e59e32c64e2a018b1` |

两份包的 `dependency_sha256` 都是 `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24`，对应 `torch271-cu128` 已批准运行环境。重新构包时使用：

```powershell
$py = "E:\anaconda3\envs\change-detection-web\python.exe"
& $py scripts/build_afenet_package.py `
  --weights 'E:\change_detection\模型库\地物识别模型库\地物识别模型库\6. AFENet\AFENet-main\logs\voc2025\best_epoch_weights.pth' `
  --output 'E:\change_detection\模型库\地物识别模型库\地物识别模型库\6. AFENet\AFENet-main\afenet-1.0.0.zip'
if ($LASTEXITCODE -ne 0) { throw 'AFENet 构包失败' }

& $py scripts/build_deepkanseg_package.py `
  --weights 'E:\change_detection\模型库\地物识别模型库\地物识别模型库\7. DeepKANSeg\DeepKANSeg\logs\VOC2025_DeepKANSeg\best_miou_weights.pth' `
  --output 'E:\change_detection\模型库\地物识别模型库\地物识别模型库\7. DeepKANSeg\DeepKANSeg\deepkanseg-1.0.0.zip'
if ($LASTEXITCODE -ne 0) { throw 'DeepKANSeg 构包失败' }
```

## 自动验证

在后端仓库执行：

```powershell
python -m pytest tests/test_land_cover_model_packages.py -q --tb=short
python -m pytest tests/test_land_cover_model_packages.py tests/test_rs_runner.py tests/test_model_worker_profiles.py -q -ra
```

第一条验证六个地物识别包的 manifest、适配器概率形状、输入不变性和错误权重拒绝；第二条增加 runner 的 overlap、nodata、CRS/transform 与批准环境边界。当前 Web 解释器没有 PostgreSQL 时，目录集成测试按既有条件跳过；跳过项不计为通过。

在前端仓库执行：

```powershell
npm run test:identification-session
npm run type-check
npm run build
```

## 手动验收

1. 使用批准的 `torch271-cu128` GPU 运行环境和 `model_worker/runtime-profiles.example.json`，先启动后端，再启动前端 Vite。后端默认 `http://127.0.0.1:8000`，前端可使用已有的 `http://127.0.0.1:5184` 代理配置。
2. 以管理员登录模型库页面，分别上传两个 ZIP，目录名称填 `AFENet`、`DeepKANSeg`。上传完成后，两个版本应进入构建/验证队列；构建 Worker 和推理 Worker 使用同一个 `DATABASE_URL`、`MODEL_ASSET_DIR` 和批准环境配置。
3. 等待两个版本都显示“技术可用／当前生产版本”。打开版本诊断，确认 `model_type=land-cover`、`version=1.0.0`、`inputs=1`、`output.contract=land-cover-6/v1`、`overlap=128`，并确认验证结果包含有效像素、输出尺寸、CRS 和 transform。
4. 打开地物识别页面，模型下拉应同时出现 `DA-DLV3+`、`U-Net`、`UNetFormer`、`TransUNet`、`AFENet`、`DeepKANSeg`。选择 AFENet 执行一次识别，等待队列、推理和结果保存完成；再用 DeepKANSeg 重复一次。
5. 打开结果历史，确认两次结果分别记录正确的模型名称/版本、六类面积和分类图；下载或查看输出 GeoTIFF 时确认 CRS、transform、尺寸与输入一致，nodata 为 255。
6. 检查后台日志：适配器只报告模型加载和推理，不出现适配器打开 GeoTIFF、整图拼接或旧 `predict_large_image.py` 路径的日志；重叠 tile 的融合由 runner 完成。
7. 以普通用户登录，确认两个模型可在模型库中只读查看，不能上传、重试、下线或下载模型资产；识别页仍只显示具有 `land-cover` 业务能力且有生产版本的模型。
8. 收尾运行 Worker 的 `--recover-only` 和既有 `scripts/model_worker_acceptance.py ... stop/check`，确认容器、jobs 临时目录、隔离数据库和临时上传文件均已清理。

真实 GPU、Docker、PostgreSQL 和前端登录验收需要本机批准环境；没有这些环境时只能完成包解析、适配器 CPU 前向和前端自动测试，不能把跳过项写成完整通过。
