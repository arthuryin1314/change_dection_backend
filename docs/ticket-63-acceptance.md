# #63 LCD-Net 模型库接入与验收

LCD-Net 以 `change-detection`、版本 `1.0.0` 登记；构建 Worker 使用两幅空间一致的合成 GeoTIFF 进行基础运行检验，通过后显示“技术可用”。本票只接入模型库。当前地物识别页，以及“分别识别两期影像后相减”的变化检测页，都使用 `land-cover` 模型，均不可选择 LCD-Net。直接双影像变化检测业务留到另一个 spec，不新增业务入口、变化结果、面积或报告。

复用已有上传、独立构建 Worker、批准环境、`rs_runner`、目录权限及业务能力过滤。无需数据库迁移或前端生产代码变更；首个通过验证的版本可成为模型的生产版本，但 `business_capabilities` 仍为 `[]`，生产标识不代表业务可调用。ADR 0003 的基础运行检验覆盖 ADR 0002 的旧效果门槛，不设 IoU/F1 发布门槛，也无需等待 HANet／Changer。

## 包与推理契约

#63 当时将源资产放在 `model_packages/lcd_net/`，`source.json` 记录来源、原始源码哈希及参数证据。正式 ZIP 固定包含以下六个文件，不包含训练脚本、日志、数据集、开发工具、其他检查点或原 `predict_large.py`：

```text
adapter.py
environment.yml
manifest.yml
network/LCD_Net.py
network/MobileNetV2.py
weights/LCD_Net_best_iou.pth
```

生产权重来自本地模型库的 `LCD-Net-main/output/binary92/LCD_Net_best_iou.pth`，文件 SHA256 为：

```text
107cb9a00768bc70e3eafca89659150364f9570cfd35957b7bc34e87ecb4c6b6
```

构包前和解析 ZIP 后均校验权重，成功后才原子发布输出；权重不进入 Git。固定文件顺序、时间、权限及 UTF-8/LF 文本内容，使 Git 的 CRLF 检出设置不改变包身份。目录/API 的 `weight_sha256` 是资产集合身份，不等同于以上单文件哈希。

| 项目 | 行为及依据 |
|---|---|
| 输入 | 两个 RGB、float32 NCHW 批次；manifest 波段 `[1,2,3]`、公共归一化 scale `1` / offset `0` |
| 模型归一化 | 适配器分别执行 `x/127.5-1`，与原 `predict_large.py:86-88` 一致，runner 不重复归一化 |
| 输出 | 对网络第一个输出头应用 sigmoid，沿用原 `predict_large.py:90-91`；转换为 `[1-p, p]`，形状 `N,2,H,W`、float32，通道依次为未变化、变化 |
| 融合与阈值 | `tile_size:256`、`overlap:48`、`size_divisor:32`、`batch_size:1`；runner 先融合概率，再按显式 `threshold:0.5` 生成二类掩膜 |
| 空间与无效值 | runner 负责原生网格、边缘填充、两幅影像共同有效范围和 nodata `255`；CRS、transform、分辨率、尺寸不一致时拒绝，不保留原脚本 `--ref` 自动重采样 |
| 权重与离线运行 | `weights_only=True`、`strict=True`；关闭骨干 ImageNet 预训练下载，完整生产权重提供全部网络参数；ChannelExchange 掩膜与输入位于同一设备 |
| 环境 | 复用 PyTorch `2.7.1` / CUDA `12.8`、1 GPU、2 CPU、4096 MiB；推理容器非 root、禁网、模型只读挂载 |

上游本地项目未附独立 LICENSE；已保留来源和原始源码哈希，本票不新增许可声明。模型包只证明运行契约，不证明模型精度、训练标签正确性或概率校准。

## 重建正式包

当前构包入口位于模型库 `公共工具/scripts/build_lcd_net_package.py`。运行前按[模型开发和归档指引](agents/model-artifacts.md)指定输出及归档位置。下列命令和输出路径记录 #63 当时的构建方式。

后端使用现有无 Torch Python，无需安装训练依赖。以下临时目录只影响当前 PowerShell 进程，避免沙箱系统临时目录权限影响解析：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$env:PYTHONUTF8 = '1'
New-Item -ItemType Directory -Force .tmp/ticket63-temp | Out-Null
$env:TEMP = (Resolve-Path .tmp/ticket63-temp).Path
$env:TMP = $env:TEMP
& $py scripts/build_lcd_net_package.py `
  --weights 'E:/change_detection/模型库/变化检测/LCD-Net-main/output/binary92/LCD_Net_best_iou.pth'
if ($LASTEXITCODE -ne 0) { throw 'LCD-Net 构包失败' }
```

保留的上传包为 `E:/change_detection/change_detection_backend/.tmp/ticket63/lcd-net-1.0.0.zip`。本次包内容身份 `package_sha256` 为 `6d26643d3681c89c00f8c27fe5296903766ecc39e905e1ae026ecfc1f69080fb`，依赖身份为 `9031c1a51ec82377fab3b67176ae74923fdfb130d5c97c7e8c201025aa72a9a9`，直接匹配 `model_worker/runtime-profiles.example.json` 的已批准镜像：

```text
sha256:41aee04dd50c079d38ab47f5810b54919a8433990cb4817f50efe23ab536ace7
```

其他机器先按 [#58 离线环境配置](ticket-58-acceptance.md) 准备部署者批准的镜像及可用 GPU；上传包不能自行授权联网安装依赖。

## 隔离页面验收

只操作一次性验收数据库，不向 `.env` 所指业务库登记模型。已有本票服务占用端口时，先按后面的 stop/check 结束原环境。终端 A：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$env:PYTHONUTF8 = '1'
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket63-live --port 8163 serve
```

终端 B 从前端启动隔离代理，临时配置仅供本次验收，结束后删除，不纳入提交：

```powershell
cd E:/change_detection/change_detection
New-Item -ItemType Directory -Force .tmp | Out-Null
@'
import base from '../vite.config'
const proxy = Object.fromEntries(Object.entries(base.server.proxy).map(([path, settings]) => [
  path, path.startsWith('/api') || path.startsWith('^/api')
    ? { ...settings, target: 'http://127.0.0.1:8163' } : settings,
]))
export default { ...base, server: { ...base.server, host: '127.0.0.1', port: 5183, strictPort: true, proxy } }
'@ | Set-Content -Encoding utf8 .tmp/ticket63-vite.config.mts
npm run dev -- --config .tmp/ticket63-vite.config.mts
```

1. 打开 `http://127.0.0.1:5183/modelDatabase`。使用隔离管理员 `13900000058` / `Ticket58Pass1` 实际登录，上传正式 ZIP，名称填 `LCD-Net`。manifest 决定模型类型与版本。未启动 Worker 时应为等待构建。
2. 终端 C 运行实际独立构建入口：

   ```powershell
   cd E:/change_detection/change_detection_backend
   $py = 'E:/anaconda3/envs/change-detection-web/python.exe'
   & $py -m model_worker --env-file .tmp/ticket63-live/worker.env `
     --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket63-live/jobs --once
   if ($LASTEXITCODE -ne 0) { throw '构建 Worker 失败' }
   ```

3. 返回版本状态并刷新目录。应显示变化检测模型、`1.0.0`、“技术可用”“当前生产版本”“暂不可调用”。管理员诊断应包含 `strict_weights:true`、`model_device:cuda:0`、`gpu_count:1`。实际双影像基础验证应为 `valid_pixels:61`；不要求固定预测类别直方图。
4. 分别打开地物识别页面和现有变化检测页面，两个模型选择器都不应出现 LCD-Net。现有变化检测使用同一个 land-cover 模型分别识别两期再计算变化，不接入 LCD-Net 的双输入推理。
5. 退出并使用普通用户 `13900000059` / `Ticket58Pass1` 实际登录。模型库可见同一模型和技术状态，但没有上传、诊断、重试或生产管理按钮；两个业务页面仍不可选择 LCD-Net。API 的无过滤目录包含该记录，而 `business=land-cover` 或 `modelType=land-cover` 目录不包含它。
6. 在该隔离环境点击现有 LCD-Net 模型的“追加版本”，再次上传同一 `1.0.0` 包，应被拒绝为重复版本；不要使用“上传新模型”创建同名逻辑模型来验证此规则。部署环境故障修复后，可在资产不变时重新验证；模型资产或推理契约发生变化才创建新版本。

本票没有业务推理任务，不需要启动推理 Worker。需要保持后续上传自动处理时，可去掉构建命令的 `--once`，结束时先 Ctrl+C 停止常驻 Worker。

结束前从后端终端回收并检查本次资源：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
& $py -m model_worker --env-file .tmp/ticket63-live/worker.env `
  --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket63-live/jobs --recover-only
if ($LASTEXITCODE -ne 0) { throw 'Worker 回收失败' }
docker ps -a --filter label=rs.model-validation=true --format '{{.Names}}'
Get-ChildItem .tmp/ticket63-live/jobs -Force
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket63-live stop
# 等终端 A 正常退出后：
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket63-live check
if ($LASTEXITCODE -ne 0) { throw '隔离资源清理检查失败' }
```

容器与 jobs 检查应无残留，check 确认隔离数据库、临时资产和 Worker 凭据已清理。终端 B 停止 Vite 后，删除本次前端配置 `E:/change_detection/change_detection/.tmp/ticket63-vite.config.mts`，确认 8163／5183 不再监听；保留正式 ZIP，不清理其他任务的目录。

## 自动验收

现有统一工具在新进程启动无 Torch 应用，并创建／清理隔离 PostgreSQL/PostGIS。正式模型与 GPU 验收必须显式启用，跳过不能算通过：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$env:PYTHONUTF8 = '1'
$env:RUN_CONTAINER_INTEGRATION = '1'
$env:WORKER_LCD_PACKAGE = (Resolve-Path '../模型库/变化检测/03-LCD-Net/03-发布包/lcd-net-1.0.0.zip').Path
& $py scripts/verify_torch_free_backend.py `
  tests/model/test_external_model_packages.py tests/model/test_external_model_package_containers.py tests/model/test_inference_catalog.py -k 'lcd or only_inference_assets or business_catalog_lists' -q -ra
if ($LASTEXITCODE -ne 0) { throw 'LCD-Net 接缝验收失败' }
```

- 后端包契约检查生产权重哈希、固定资产、环境身份和 manifest。
- 双输入归一化、首输出头、通道语义、权重严格加载与批次概率属于[模型库专项测试](agents/model-artifacts.md)。通用双 GeoTIFF runner 空间回归在后端 `tests/inference/test_binary_worker.py` 及 `tests/inference/test_change_alignment.py` 中运行。
- 正式包经上传、BuildWorker 和目录 API 验证技术可用及两个角色的业务目录过滤，同时覆盖 ORM 建表和 SQL 迁移两种初始化。

前端沿用已有业务过滤和目录组件测试，无生产代码改动：

```powershell
cd E:/change_detection/change_detection
node --import jiti/register --test --test-concurrency=1 `
  tests/identificationPage.test.mjs tests/identificationSession.test.mjs `
  tests/changeSession.test.mjs tests/modelCatalogPage.test.mjs
```

这些组件测试替换网络边界；真实登录、两角色页面及两个业务选择器按上面的页面步骤另行验收。完整后端回归由主代理协调通过 `scripts/verify_torch_free_backend.py tests -q -ra` 执行一次，不把本票接缝结果当作全量结果。

## 本次验证记录与限制（2026-10-28）

- TDD 红测：模型包尚未存在时，manifest、适配器和构包入口分别因缺失而失败；补齐后进入契约断言。构包后依赖身份红测发现 CRLF 影响，文本统一 LF 后精确匹配批准环境身份。
- 无 Torch 包与空间接缝：`tests/test_lcd_net_package.py`，8 passed、2 skipped；两个跳过为需要 Torch 的 CPU 适配器／runner 算例。正式包解析和五类空间不一致拒绝已通过。
- 在已有 Torch 环境以 CPU 运行独立已知 logits 算例，归一化、首头选择、二类概率和输入不变通过。未安装依赖或在此子任务占用 GPU。
- 本机旧 Torch 环境的 Rasterio/PROJ 数据库版本不兼容，未据此修改模型或放宽空间检查；双 GeoTIFF 数值算例随后由批准的真实 GPU 容器复核。

主代理完成的自动验收分开记录：

- 正式 GPU 接缝：`scripts/verify_torch_free_backend.py tests/test_lcd_net_package.py tests/test_lcd_net_containers.py -q -ra`，**11 passed、2 skipped，56.95 秒**。两项跳过为无 Torch 环境中的 CPU 变体，对应数值和双 GeoTIFF 算例已在真实 GPU 容器执行；完整生产权重、严格缺键拒绝、批概率及目录行为通过。
- 最终后端全量：指定 LCD-Net 和 Xception 正式包，真实容器接缝另行执行；`scripts/verify_torch_free_backend.py tests -q -ra` 为 **556 passed、45 skipped，91.46 秒**。无 Torch 应用真实启动／关闭、隔离 PostgreSQL/PostGIS 创建和清理通过。45 项跳过包括 43 项需显式启用的容器测试和 2 项无 Torch CPU 变体，不能据此宣称所有 GPU 回归均已执行。日志保留在 `.tmp/ticket63/full-backend.log`。
- 前端最初全量共 200 项，**197 passed、3 failed**。三项失败来自沙箱内 Vite 临时目录 rename 的 `EPERM` 和 localhost 监听的 `EACCES`；随后在正常权限下定点执行 `viteDependencies` 为 1 passed、`viteProxy` 为 6 passed，未重复完整前端套件。最终新增过滤测试所在的 `changeSession` 文件为 **30 passed**，`npm run type-check` 通过。不能将补跑结果表述为前端全量一次通过。

真实页面与独立 Worker 验收使用一次性隔离数据库及实际登录，未向业务库登记模型。管理员通过页面上传正式包后，独立 CLI 构建 Worker `--once` 将其验证为 `AVAILABLE`。管理员诊断显示 `inputs:2`、`shape:[7,9]`、`valid_pixels:61`、直方图 `0:61 / 255:2`、`EPSG:4528`、transform `[0.8,0,500000,0,-0.8,3200000]`、`gpu_count:1`，日志包含 `strict_weights:true` 和 `model_device:cuda:0`。

普通用户实际登录后，目录显示“LCD-Net／变化检测／1.0.0／技术可用／当前生产版本／暂不可调用”，管理按钮数量为 0，版本弹窗无诊断入口。管理员与普通用户均实际打开地物识别和现有变化检测的模型下拉，均无 LCD-Net；业务目录没有为该模型授予调用能力。截图保留在 `.tmp/ticket63/catalog-admin.png`、`catalog-reader.png`、`identification-no-lcd.png` 和 `change-no-lcd.png`。

浏览器请求存在尚未定位的间歇异常：首次约 9.7 MB 上传请求卡住数分钟且未进入数据库；刷新后同一正式包通过页面在 1.68 秒上传成功，带原描述再次上传在 2.21 秒成功。后续一次目录 GET 也曾等待 60 秒超时。相同认证下，httpx 禁用环境代理后的直连／开发代理上传分别为 0.16／0.23 秒；只读代理的 8 次对照，以及页面原生 fetch／Axios 的 6 次对照均快速通过，数据库没有锁等待。未稳定复现或证实根因，没有据此修改模型、代理或超时配置，也不将此次对照表述为“已修复”。诊断用临时 probe 模型已全部删除。

最终审查覆盖新增文件及两仓工作区差异。Standards 为 0 项硬性违规，保留 1 项非阻断 P3 建议：CPU／GPU 契约算例有重复；本票沿用既有独立容器脚本惯例，未为此增加测试框架。Spec 为 0 项问题。审查时尚未提交或推送。

主代理已完成清理核对：`model_worker_acceptance.py --directory .tmp/ticket63-root-live stop` 和 `check` 均成功，隔离数据库、临时资产、Worker 凭据、本次容器及工作目录均已清理；独立 CLI 退出码为 0，8163／5183 已无监听，本次前端配置 `.tmp/ticket63-root-vite.config.mts` 已删除。正式 ZIP 与验收截图保留，未向业务库登记模型。上述浏览器间歇请求异常的根因仍未定位。

2026-10-28，用户按日常 `backend_with_worker` 启动方式完成手动验收并确认“都是正常的”：模型库登记与技术可用状态正常，两个现有业务入口均不可选择 LCD-Net。此次用户验收正常，不据此宣称此前间歇上传异常的根因已修复。
