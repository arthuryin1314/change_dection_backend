# #68 四个地物识别模型接入与验收

## 交付内容

WSSNet_Tiny、EMCAD、SelfReg-UNet 和 EfficientViM 已分别接入统一的单输入 `land-cover` 模型包契约。四份 manifest 均声明 `land-cover-6/v1`、六类输出、`inputs=1` 和 `overlap=128`。适配器只负责模型加载与概率前向，GeoTIFF 读取、切片、重叠融合、无效像素传播和分类掩膜写出仍由 `rs_runner` 负责。

前端识别页按 `land-cover` 业务目录动态加载模型。四个模型构建 Worker 验证成功后会进入同一个模型选择器，单个模型的验证失败不会影响其他模型。

## 产物与哈希

| 模型 | ZIP | 权重 SHA256 | `package_sha256` | ZIP 文件 SHA256 | `dependency_sha256` |
|---|---|---|---|---|---|
| WSSNet_Tiny | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/8. WSSNet_Tiny/WSSNet_Tiny/wssnet_tiny-1.0.1.zip` | `058fb12556c29e66c5f8b2b7a7e2cad3d5da814b7f8fa90507208ad7e96a86ba` | `728de14e2b680b64c19bff4453ca151492b1032ac47ac37d9db16217f5e7b55e` | `4479ce3774874a43936893451cff2dd039c8c514cffee7b8f41e2e6f9007c545` | `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24` |
| EMCAD | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/9. EMCAD/EMCAD/emcad-1.0.1.zip` | `770aadfad5e6511f9c556fa1af04b6a9f8feee712f6cedd5f5dab3bc2020c801` | `8664402d8b31552184bc2b2b6ebeefd67288b3bb660d87371f4136593502fc0c` | `78efab1879fbc9fbab0bf36a3dc9b2c0293ce1ad5e13cf68bcf28703c6149cfb` | `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24` |
| SelfReg-UNet | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/10. SelfReg-UNet/SelfReg-UNet/selfreg_unet-1.0.1.zip` | `faa201800f2212d734af9af69f94e4b784955953e6d06ada694e4f2175606c0b` | `e04ae51b7c827cf57133c5e2fb5534ad751797099ae55212e18b175a8e8976ef` | `bf84709bddb89fc55fce0e2cd1d89a502b35413928d6c38281a03dcca102852d` | `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24` |
| EfficientViM | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/11. EfficientViM/EfficientViM/efficientvim-1.0.2.zip` | `085eedf21076a3109220af60ec7680821455b31fd186ec9a9bc518cf83a8a3c1` | `c9eb96a5ab942934c08662b46573bc5b1018fdb346669e3be8dd7fad46b4e84f` | `bd28f25617e4a625a707d43cdf104d90ba2c21e3b0a3b37856ff844942e229d3` | `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24` |

## 自动验证

后端仓库执行：

```powershell
$env:KMP_DUPLICATE_LIB_OK = 'TRUE'
python -m pytest tests/test_land_cover_model_packages.py tests/test_model_packages.py -q -ra
python -m compileall -q model_packages/wssnet_tiny model_packages/emcad model_packages/selfreg_unet model_packages/efficientvim
```

前端仓库执行：

```powershell
node --test tests/identificationPage.test.mjs
npm run type-check
npm run build
```

四份环境声明哈希均匹配已批准的 `torch271-cu128` profile。2026-12-01 地物识别历史列表中，WSSNet_Tiny、EMCAD、SelfReg-UNet 和 EfficientViM 均有“面积已保存”的记录。

### 已归档 ZIP 的 GPU 验证

在后端根目录执行以下命令可以复验 WSSNet_Tiny。其余模型使用表中对应的路径和哈希。

```powershell
python -m scripts.verify_model_release `
  'E:/change_detection/模型库/地物识别模型库/地物识别模型库/8. WSSNet_Tiny/WSSNet_Tiny/wssnet_tiny-1.0.1.zip' `
  --profiles model_worker/runtime-profiles.example.json `
  --zip-sha256 4479ce3774874a43936893451cff2dd039c8c514cffee7b8f41e2e6f9007c545 `
  --package-sha256 728de14e2b680b64c19bff4453ca151492b1032ac47ac37d9db16217f5e7b55e `
  --dependency-sha256 1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24 `
  --weight-sha256 058fb12556c29e66c5f8b2b7a7e2cad3d5da814b7f8fa90507208ad7e96a86ba
```

WSSNet_Tiny、EMCAD、SelfReg-UNet 的 1.0.1 归档和 EfficientViM 的 1.0.2 归档均通过批准镜像 `sha256:41aee04dd50c079d38ab47f5810b54919a8433990cb4817f50efe23ab536ace7` 的正式 runner 验证。四张输出均为 7 行 × 9 列，保留 EPSG:4528、原始仿射变换、62 个有效像素和 1 个 nodata 像素。该小图用于检查接口和栅格写出，模型精度需要独立样本评估。

### EfficientViM 与训练代码的数值对照

使用 `scripts/verify_efficientvim_parity.py`，传入原始独立训练包目录（`--training-root`）、归档 ZIP（`--package`）和 VOC2025 的非均匀影像 `01575.jpg`（`--tile`）。参考输出来自 checkpoint 内的 MMSeg 配置和原始推理代码。打包适配器使用同一权重和同一张 512 × 512 RGB 图。判据为六类概率的最大绝对误差不超过 `1e-5`，且逐像素分类完全相同。

| EfficientViM 版本 | 最大概率绝对误差 | 分类不同的像素 / 总像素 |
|---|---:|---:|
| 1.0.1 | 0.4572 | 12,256 / 262,144 |
| 1.0.2，恢复解码头中间的双线性上采样 | 5.72 × 10⁻⁶ | 0 / 262,144 |

2026-12-01 02:48:25，用户在地物识别历史详情中确认，“2024裁剪的影像”（影像 ID 40）使用 EfficientViM 生产版本 1.0.2（模型 ID 23，版本 ID 31）完成识别。详情记录的镜像摘要与上述 GPU 验证一致，推理流水线为 `rs-runner/v1`，分类方案为 `land-cover-6/v1`。分类图可读取，面积已保存。四个模型的地物识别业务验收完成。

### 生产配置预检

```powershell
python -m scripts.model_worker_preflight --env-file .env --build-config model_worker/runtime-profiles.example.json --inference-config .tmp/inference-runtime-large.json
```

2026-12-01 从 PostgreSQL 只读查询 15 个生产版本，#68 四个模型均通过两份实际配置的匹配。另有 HANet 和 Changer 在推理配置中缺少 `opencd110-torch271-cu128`。在临时配置副本补入构建配置中已有的这条批准记录后，15 个版本均通过。实际推理配置中的这一缺项仍待部署方处理。

## 手动验收

1. 配置共用的数据库和模型资产目录，核对构建与推理 Worker 各自使用的配置均批准目标版本的依赖与镜像。启动后端、两个 Worker 和前端。
2. 以管理员登录模型库，分别上传四个归档 ZIP，目录名称填写 `WSSNet_Tiny`、`EMCAD`、`SelfReg-UNet` 和 `EfficientViM`。
3. 等待 Worker 分别完成构建和基础验证。四个版本应独立显示技术可用状态，确认一个版本失败时其他版本仍可继续验证。
4. 查看版本诊断，将版本与对应 ZIP 的 manifest 核对。确认 `model_type=land-cover`、`inputs=1`、`output.contract=land-cover-6/v1`、`overlap=128`，并核对输出尺寸、CRS、transform、有效像素和 `nodata=255`。
5. 打开地物识别页面，确认四个模型都出现在模型选择器。分别选择每个模型执行一次识别，确认任务完成、分类图和六类面积结果正常保存。
6. 打开结果历史，确认每条结果记录了正确的模型名称和版本。检查输出 GeoTIFF 的 CRS、transform、尺寸与输入一致。
7. 以普通用户登录，确认可以使用已发布的业务模型，不能查看构建日志、内部路径和权重哈希，也不能上传、重试、下线或下载模型资产。
8. 收尾执行 Worker 的恢复和清理命令，确认容器、临时任务目录和上传临时文件已清理。
