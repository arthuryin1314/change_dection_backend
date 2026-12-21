# #59 DeepLabV3+（Xception）正式模型包与验收

正式模型包为 `.tmp/ticket59/deeplab-xception-1.0.0.zip`，上传时登记一个逻辑模型 **DeepLabV3+（Xception）**、版本 `1.0.0`。沿用现有上传、独立 Worker、模型目录和首个可用版本自动生产的流程；本票无需数据库迁移或前端改动。基础验证通过后显示“技术可用”和“当前生产版本”，业务能力仍显示“暂不可调用”，业务推理接入属于后续工单。

## 包内资产与来源

#59 当时将可版本控制的资产放在 `model_packages/deeplab_xception/`，`source.json` 记录来源、原始源码哈希及参数证据。原始目录为：

```text
E:/change_detection/模型库/地物识别模型库/地物识别模型库/0. DeeplabV3-plus/
```

打包器只纳入固定清单：`manifest.yml`、`environment.yml`、`config.json`、`adapter.py`、`nets/deeplabv3_plus.py`、`nets/xception.py`、`nets/mobilenetv2.py`，以及唯一的 `weights/best_epoch_weights.pth`。三份网络源码保留原实现、增加完整 MIT 许可注释并清理行尾空白；`mobilenetv2.py` 仅满足上游 DeepLab 的顶层导入依赖，没有登记 MobileNetV2，也没有携带它的权重。不纳入训练脚本、训练数据、`model_data` 的 VOC 21 类权重、`logs/ep0xx`、旧 `6312b321…` 检查点或开发环境。

生产权重来自 `production_weights/best_epoch_weights.pth`，文件 SHA256 必须精确为：

```text
7bd7e4e82257e14c999ac28b1d3d52e307dc465b29461843910d1a9e747c474e
```

打包前校验原文件，打包后用正式上传解析器再次校验资产与包内权重，成功后才发布 ZIP。权重不进入 Git；其他机器需先取得这份归档权重，再按下方命令重建。固定 ZIP 时间、权限和文件顺序，使相同资产可以重建；平台身份仍采用内容哈希，不依赖 ZIP 元数据。目录/API 中的 `weight_sha256` 是“路径及文件哈希集合”的身份，不等于上面的单个文件 SHA256。

| 声明 | 来源及处理 |
|---|---|
| `xception`、6 类、下采样 16 | 原 `deeplab.py` 与 `train.py` 参数；`pretrained=False`，禁止下载预训练权重；`load_state_dict(strict=True)`，缺键、多键或形状不符均失败 |
| 源通道 0..5 → 规范类别 0..5 | 原 `predict.py:36` 的顺序为背景、水系、林地、道路、种植土地、建（构）筑物；对应 `land-cover-6/v1` 的其他／背景、水系、林地、道路、种植土地、房屋建筑 |
| RGB、float32、除以 255 | 原 `cvtColor` 与 `preprocess_input`；manifest 明确输入波段 `[1,2,3]`、scale `1/255`、offset `0`；适配器收到已经归一化的 NCHW，不再重复归一化 |
| 图块 512、重叠 128、batch 1 | 原预测使用 512×512；沿用平台已有的 512/128 图块约定；平台 runner 按原生地理网格填充边缘、融合概率和写出掩膜，适配器不再做 PIL 的整图缩放/letterbox |
| PyTorch 2.7.1 / CUDA 12.8、1 GPU、2 CPU、4096 MiB 内存 | 精确复用 #58 已批准环境及不可变镜像；由 Worker 筛选并隔离可用 GPU，不绑定显卡型号或物理序号 |

适配器显式关闭 CUDA matmul 和 cuDNN 的 TF32。实际对照中，默认 TF32 导致相同影像逐张/批量预测的概率最大绝对差约 `0.00144`；关闭后通过 `rtol=1e-4, atol=1e-5` 的批次一致性检查。保留 FP32 数值路径，不以放宽测试容差掩盖偏差。

类别名称对应来自现有项目的六类约定。源码中的色表还将第 5 类称为“建设用地”；本票没有新的标注集来重新核实该类训练语义、分类精度或概率校准。原生网格切块流程也不声称与旧 PIL 整图缩放逐像素相同。

## 重建正式上传包

当前构包入口位于模型库 `公共工具/scripts/build_deeplab_xception_package.py`。运行前按[模型开发和归档指引](agents/model-artifacts.md)指定输出及归档位置。下列命令和输出路径记录 #59 当时的构建方式。

在后端目录执行，无需安装 Torch。打包器不导入模型源码，也不操作数据库或 Docker：

```powershell
cd E:\change_detection\change_detection_backend
$py = 'E:\anaconda3\envs\change-detection-web\python.exe'
$env:PYTHONUTF8 = '1'
& $py scripts/build_deeplab_xception_package.py `
  --weights 'E:/change_detection/模型库/地物识别模型库/地物识别模型库/0. DeeplabV3-plus/production_weights/best_epoch_weights.pth'
```

输出路径为 `E:/change_detection/change_detection_backend/.tmp/ticket59/deeplab-xception-1.0.0.zip`，输出摘要包含文件权重哈希、包内容身份和依赖身份。若本机沙箱临时目录没有写权限，可先为当前 PowerShell 进程设置 `$env:TEMP` 和 `$env:TMP` 到仓库现有的 `.tmp`，再执行。不要将不匹配的旧权重改名来替代归档权重；打包器会拒绝。

该包的 `dependency_sha256` 为 `9031c1a51ec82377fab3b67176ae74923fdfb130d5c97c7e8c201025aa72a9a9`，可直接匹配 `model_worker/runtime-profiles.example.json`。本机已有批准镜像：

```text
sha256:41aee04dd50c079d38ab47f5810b54919a8433990cb4817f50efe23ab536ace7
```

其他机器应先按 [#58 部署与运行契约](ticket-58-acceptance.md) 准备部署者控制的离线镜像；修改上传包中的依赖不会让 Worker 自动联网安装。

## 亲手上传并验收（隔离环境）

复用已有真实后端、认证、一次性 PostgreSQL/PostGIS 和资产清理工具。下面只在独立验收库登记模型，不改 `.env` 指向的业务库。终端 A 从后端启动：

```powershell
cd E:\change_detection\change_detection_backend
$py = 'E:\anaconda3\envs\change-detection-web\python.exe'
$env:PYTHONUTF8 = '1'
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket59-live --port 8159 serve
```

终端 B 从前端启动隔离代理（临时配置放在已忽略的 `.tmp`）：

```powershell
cd E:\change_detection\change_detection
New-Item -ItemType Directory -Force .tmp | Out-Null
@'
import base from '../vite.config'
const proxy = Object.fromEntries(Object.entries(base.server.proxy).map(([path, settings]) => [
  path, path.startsWith('/api') || path.startsWith('^/api')
    ? { ...settings, target: 'http://127.0.0.1:8159' } : settings,
]))
export default { ...base, server: { ...base.server, host: '127.0.0.1', port: 5179, strictPort: true, proxy } }
'@ | Set-Content -Encoding utf8 .tmp/ticket59-vite.config.mts
npm run dev -- --config .tmp/ticket59-vite.config.mts
```

1. 打开 `http://127.0.0.1:5179/modelDatabase`。以隔离管理员 `13900000058` / `Ticket58Pass1` 登录。点击“上传模型”，名称填 `DeepLabV3+（Xception）`，选择正式 ZIP，再点击“开始上传”。版本来自 manifest，不需要手工填写。尚未启动 Worker 时，点击“查看构建状态”，应为“已上传，等待构建”。
2. 终端 C 从后端目录运行持续 Worker。它每两秒领取新版本，保持运行后，后续上传会自动开始验证，无需每上传一次都手工执行命令：

   ```powershell
   cd E:\change_detection\change_detection_backend
   $py = 'E:\anaconda3\envs\change-detection-web\python.exe'
   & $py -m model_worker --env-file .tmp/ticket59-live/worker.env `
     --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket59-live/jobs
   ```

   需要逐步观察时，可在首次运行加 `--once`，只处理一个待构建版本后退出。Worker 静默退出不能证明成功，以下页面和诊断结果才是验收依据。
3. 版本状态经“构建中”“验证中”进入“技术可用”（处理很快时轮询可能略过中间阶段）。版本弹窗会轮询，但背景目录表不会跟随刷新；关闭弹窗并刷新页面，再确认目录仅有一个新登记逻辑模型，版本 `1.0.0`，标记“当前生产版本”。管理员诊断包含 `strict_weights: true`、`model_device: cuda:0`；合成输入应有 `valid_pixels: 62`、`gpu_count: 1`。不要求某一固定类别直方图，模型的真实预测不是固定样例。
4. 换隔离普通用户 `13900000059` / `Ticket58Pass1` 登录，确认同一目录显示“技术可用”和“当前生产版本”，没有上传、重试或诊断入口。业务能力显示“暂不可调用”符合本票范围。
5. 不要为重新观察流程在业务库重复创建同名逻辑模型。同一逻辑模型重复上传 `1.0.0` 应返回 409；本票只登记 Xception 这一个模型。基础运行验证失败时，在原版本查看失败原因并修复部署环境后“重新验证”；只有模型资产或推理契约改变才创建新版本。

日常部署也应保持独立 Worker 常驻，并让它与 Web 后端使用相同的数据库及私有模型资产目录；部署者提供自己的受控环境配置和环境文件。上面的隔离 `worker.env` 只用于当前一次性验收，环境结束后自动删除。

结束时先在终端 C 按 Ctrl+C 停止持续 Worker，然后从后端目录执行：

```powershell
& $py -m model_worker --env-file .tmp/ticket59-live/worker.env `
  --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket59-live/jobs --recover-only
docker ps -a --filter label=rs.model-validation=true --format '{{.Names}}'
Get-ChildItem .tmp/ticket59-live/jobs -Force
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket59-live stop
# 等终端 A 正常退出后：
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket59-live check
```

Docker 容器和 jobs 检查均应无输出；`check` 应报告隔离数据库、资产及凭据已清理。停止终端 B 的 Vite 后，可删除本次配置 `E:/change_detection/change_detection/.tmp/ticket59-vite.config.mts`。保留正式包用于后续上传，不删除其他任务目录。

## 自动验收

使用现有统一无 Torch、隔离 PostgreSQL 入口，显式启用真实容器和正式权重。未启用时的 skip 不能算 GPU 或生产权重通过：

```powershell
cd E:\change_detection\change_detection_backend
$py = 'E:\anaconda3\envs\change-detection-web\python.exe'
$env:PYTHONUTF8 = '1'
$env:RUN_CONTAINER_INTEGRATION = '1'
$env:WORKER_XCEPTION_PACKAGE = (Resolve-Path '../模型库/地物识别/01-DeepLabV3+/03-发布包/deeplab-xception-1.0.0.zip').Path
& $py scripts/verify_torch_free_backend.py tests/model/test_external_model_packages.py tests/model/test_external_model_package_containers.py -k 'archived_checkpoint or first_production' -q
```

后端命令检查固定资产、权重文件哈希，以及正式包经过上传、Worker 和普通用户目录查询后首版自动生产（迁移和 ORM 两种数据库初始化）。适配器的 `load()/predict(batch)` 严格加载、缺键拒绝及批次概率检查在[模型库专项测试](agents/model-artifacts.md)中运行。

尚无 CI/hooks 自动执行真实 GPU 验收；这些命令需在具备受控镜像和硬件的环境显式运行。合成 GeoTIFF 与概率契约检查只证明基础运行正确，不证明真实影像精度、六类效果、类别训练语义或模型校准。

## 本次实际验收记录（2026-10-25）

最终正式包的内容身份 `package_sha256` 为 `390a84371ec62243b37b2677c7885eeb048125fccb3c324e6bf29d63d66d1c8f`，权重文件及依赖哈希与上文一致。主代理在全新隔离数据库中，通过真实管理员页面上传该包，并运行真实 CLI Worker，约 13.6 秒后进入 `AVAILABLE`。刷新目录后，模型名称为 `DeepLabV3+（Xception）`、版本 `1.0.0`，显示“技术可用”和“当前生产版本”。真实普通用户在独立浏览器登录后可见同一模型，管理按钮数量为 0，版本弹窗无诊断或重试入口。最终目录截图保存在 `.tmp/ticket59/catalog-available.png`。

Worker 日志确认 `strict_weights: true`、`model_device: cuda:0`。输出为 7×9 掩膜 GeoTIFF，62 个有效像素和 1 个 nodata 像素，CRS 为 `EPSG:4528`，transform 保持 `[0.8, 0, 500000, 0, -0.8, 3200000]`，`gpu_count: 1`。正式适配器的批概率及缺键严格拒绝检查通过；数值修复后的测试没有在测试入口额外禁用 TF32，也没有放宽比较容差。

完整启用无 Torch 启动、隔离 PostgreSQL/PostGIS 与 GPU 的套件运行结果为 **438 passed、1 failed、0 skipped，耗时 298.63 秒**，其中本票新增六项全部通过。唯一失败是既有 `test_real_gpu_worker_contract_and_cleanup[migration-nonzero-False-NONZERO_EXIT]`：预期容器退出码对应 `NONZERO_EXIT`，该次实际等待约 90 秒后报告 `TIMEOUT`。未修改代码或超时配置，立即定点复跑该项为 **1 passed，耗时 4.10 秒**。该次超时未复现，根因尚未确定；不能将这次完整运行记为首次全量通过，也没有证据断定其为环境抖动。

独立 Standards 与 Spec 两轴审查及最终差异复核均无残留项；Standards 指出的两条适配器内部字段断言已删除，保留公开输出行为和真实容器/Worker 证据。

两轮页面验收的清理检查均通过：隔离数据库、资产和 Worker 凭据已清理，两个 jobs 目录为空，8159/5179 无监听，Vite 和隔离后端已退出，临时 Vite 配置已删除，前端工作区干净。完整套件及定点复跑的一次性数据库均已删除，最终 `docker ps -a --filter label=rs.model-validation=true` 无输出。没有向业务库登记模型，也没有提交或推送代码。
