# #68 四个地物识别模型接入与验收

## 交付内容

WSSNet_Tiny、EMCAD、SelfReg-UNet 和 EfficientViM 已分别接入统一的单输入 `land-cover` 模型包契约。四份 manifest 均声明 `land-cover-6/v1`、六类输出、`inputs=1` 和 `overlap=128`。适配器只负责模型加载与概率前向，GeoTIFF 读取、切片、重叠融合、无效像素传播和分类掩膜写出仍由 `rs_runner` 负责。

前端识别页按 `land-cover` 业务目录动态加载模型。四个模型构建 Worker 验证成功后会进入同一个模型选择器，单个模型的验证失败不会影响其他模型。

## 产物与哈希

| 模型 | ZIP | 权重 SHA256 | `package_sha256` | ZIP 文件 SHA256 | `dependency_sha256` |
|---|---|---|---|---|---|
| WSSNet_Tiny | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/8. WSSNet_Tiny/WSSNet_Tiny/wssnet_tiny-1.0.0.zip` | `058fb12556c29e66c5f8b2b7a7e2cad3d5da814b7f8fa90507208ad7e96a86ba` | `ee3c38a641452bb54d41736611697e7ce910c512203526906caa0aca3743e74b` | `4ca56e09ab54ee0df85884d8a72ddc7ca65032a123d8a7ef5d00c3db1c67872c` | `9f02cc6fc933ed269d3d4cd3548b70305128178b298ddf82f84120895487a9fd` |
| EMCAD | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/9. EMCAD/EMCAD/emcad-1.0.0.zip` | `770aadfad5e6511f9c556fa1af04b6a9f8feee712f6cedd5f5dab3bc2020c801` | `8642950c1ca8e357d475dd3527a0e57928059e93df0e301e9f3282652febccc6` | `5b4aea180b1d4b42c4ecae76f0d278bfcf0f0abbad8d42ea0af85537d5b2a76c` | `7bc35746b4edb287f1b56b10ec615e58259ef65f24fec706f1ae6e93d97dd5ac` |
| SelfReg-UNet | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/10. SelfReg-UNet/SelfReg-UNet/selfreg_unet-1.0.0.zip` | `faa201800f2212d734af9af69f94e4b784955953e6d06ada694e4f2175606c0b` | `c68494d898c46bebd4439ac0118cfed29b6e6196c115b9dd10ae8c4508eb8e38` | `5675be581761e2151e550e3e9721fbf165f05f09d795c65308c496058224bfa8` | `729996b8c70b5eda162e4baac2828a5d78855aec7df0527e67b3abbe767e5b23` |
| EfficientViM | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/11. EfficientViM/EfficientViM/efficientvim-1.0.0.zip` | `085eedf21076a3109220af60ec7680821455b31fd186ec9a9bc518cf83a8a3c1` | `87bf29481b7143cfd98f28bfe14e441bbf408159f996b3239c0dfa43d493fc89` | `8bb2eb63f31c006b6abc96135866a3c6606dc279308602e3cdf834fbbb0349c7` | `2ca8061e84404b302302ff4356573249b12c41bc93579b1a700f2990730dd1de` |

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

当前环境没有 mmcv/mmseg、Docker、PostgreSQL 和 CUDA GPU。EfficientViM 的实际模型加载和四模型正式 Worker 验收需要批准的隔离运行环境。

## 手动验收

1. 使用批准的 `torch271-cu128` GPU 运行环境，配置同一份 `DATABASE_URL`、`MODEL_ASSET_DIR` 和 `model_worker/runtime-profiles.example.json`，启动后端、构建 Worker、推理 Worker 和前端。
2. 以管理员登录模型库，分别上传四个归档 ZIP，目录名称填写 `WSSNet_Tiny`、`EMCAD`、`SelfReg-UNet` 和 `EfficientViM`。
3. 等待 Worker 分别完成构建和基础验证。四个版本应独立显示技术可用状态，确认一个版本失败时其他版本仍可继续验证。
4. 查看版本诊断，确认 `model_type=land-cover`、`version=1.0.0`、`inputs=1`、`output.contract=land-cover-6/v1`、`overlap=128`，并确认输出尺寸、CRS、transform、有效像素和 `nodata=255`。
5. 打开地物识别页面，确认四个模型都出现在模型选择器。分别选择每个模型执行一次识别，确认任务完成、分类图和六类面积结果正常保存。
6. 打开结果历史，确认每条结果记录了正确的模型名称和版本。检查输出 GeoTIFF 的 CRS、transform、尺寸与输入一致。
7. 以普通用户登录，确认可以使用已发布的业务模型，不能查看构建日志、内部路径和权重哈希，也不能上传、重试、下线或下载模型资产。
8. 收尾执行 Worker 的恢复和清理命令，确认容器、临时任务目录和上传临时文件已清理。
