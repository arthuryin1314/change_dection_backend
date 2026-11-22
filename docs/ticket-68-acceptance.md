# #68 四个地物识别模型接入与验收

## 交付内容

WSSNet_Tiny、EMCAD、SelfReg-UNet 和 EfficientViM 已分别接入统一的单输入 `land-cover` 模型包契约。四份 manifest 均声明 `land-cover-6/v1`、六类输出、`inputs=1` 和 `overlap=128`。适配器只负责模型加载与概率前向，GeoTIFF 读取、切片、重叠融合、无效像素传播和分类掩膜写出仍由 `rs_runner` 负责。

前端识别页按 `land-cover` 业务目录动态加载模型。四个模型构建 Worker 验证成功后会进入同一个模型选择器，单个模型的验证失败不会影响其他模型。

## 产物与哈希

| 模型 | ZIP | 权重 SHA256 | `package_sha256` | ZIP 文件 SHA256 | `dependency_sha256` |
|---|---|---|---|---|---|
| WSSNet_Tiny | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/8. WSSNet_Tiny/WSSNet_Tiny/wssnet_tiny-1.0.0.zip` | `058fb12556c29e66c5f8b2b7a7e2cad3d5da814b7f8fa90507208ad7e96a86ba` | `92b0cc4d882abab99e88387aa605fe5eca5e9287a0d4ba90611592898e7e68e2` | `e168fc8ff6dc79dc201d9d1449124e40f6f8ca7ce427c581db8ee39364250e42` | `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24` |
| EMCAD | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/9. EMCAD/EMCAD/emcad-1.0.0.zip` | `770aadfad5e6511f9c556fa1af04b6a9f8feee712f6cedd5f5dab3bc2020c801` | `e56a082002559ce1b0777391c334b7ee7fd1cdc62235acc98120e2060354b55a` | `e3bbf25536baa66441ff62befbe7afec5da60a97c0503a9c35feb6839da25ed6` | `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24` |
| SelfReg-UNet | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/10. SelfReg-UNet/SelfReg-UNet/selfreg_unet-1.0.0.zip` | `faa201800f2212d734af9af69f94e4b784955953e6d06ada694e4f2175606c0b` | `8d7b0d899643322c38c5cab38f482042d724941202588e328e8346185bda0303` | `38aaec93a47e9b22aa36fca40d927f183006691f405d92c626cbe16343b6f82a` | `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24` |
| EfficientViM | `E:/change_detection/模型库/地物识别模型库/地物识别模型库/11. EfficientViM/EfficientViM/efficientvim-1.0.0.zip` | `085eedf21076a3109220af60ec7680821455b31fd186ec9a9bc518cf83a8a3c1` | `31e49e52de1ab29149a764f0c6db878684550cfafe642d744542fda2bd7cfd53` | `e5806bf3637a2ffdec3b4593f75f9202a10d163341c45ae80ce9a8091986f8ee` | `1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24` |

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

四个模型包已移除对运行镜像外部 `timm`、`einops`、mmcv 和 mmseg 的运行时依赖，四份环境声明哈希统一为已批准的 `torch271-cu128` profile。当前本机仍缺少 Docker、PostgreSQL 和 CUDA GPU，正式 Worker 验收需要批准的隔离运行环境。

## 手动验收

1. 使用批准的 `torch271-cu128` GPU 运行环境，配置同一份 `DATABASE_URL`、`MODEL_ASSET_DIR` 和 `model_worker/runtime-profiles.example.json`，启动后端、构建 Worker、推理 Worker 和前端。
2. 以管理员登录模型库，分别上传四个归档 ZIP，目录名称填写 `WSSNet_Tiny`、`EMCAD`、`SelfReg-UNet` 和 `EfficientViM`。
3. 等待 Worker 分别完成构建和基础验证。四个版本应独立显示技术可用状态，确认一个版本失败时其他版本仍可继续验证。
4. 查看版本诊断，确认 `model_type=land-cover`、`version=1.0.0`、`inputs=1`、`output.contract=land-cover-6/v1`、`overlap=128`，并确认输出尺寸、CRS、transform、有效像素和 `nodata=255`。
5. 打开地物识别页面，确认四个模型都出现在模型选择器。分别选择每个模型执行一次识别，确认任务完成、分类图和六类面积结果正常保存。
6. 打开结果历史，确认每条结果记录了正确的模型名称和版本。检查输出 GeoTIFF 的 CRS、transform、尺寸与输入一致。
7. 以普通用户登录，确认可以使用已发布的业务模型，不能查看构建日志、内部路径和权重哈希，也不能上传、重试、下线或下载模型资产。
8. 收尾执行 Worker 的恢复和清理命令，确认容器、临时任务目录和上传临时文件已清理。
