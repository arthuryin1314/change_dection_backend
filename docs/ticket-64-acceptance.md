# 前端仓库 #64（D2）按所选影像保存单期记录，复用同一计算

[工单 #64](https://github.com/arthuryin1314/change_detection/issues/64) 属于 [Spec #57](https://github.com/arthuryin1314/change_detection/issues/57) 第 04、08、09、10 项。两仓分支均为 `fix/64-classification-result-reuse`。前端 `046f0b8` 至 `f4bf555`，后端 `edcf9b16` 至 `b3478607`，其中功能代码至 `f09dc4cf`。前置 [D1 的验收记录](ticket-63-acceptance.md) 对应当前两仓基线，提交编号、补交条件和删除标记继续生效。文末保留后端同号模型接入工单的原记录。

## 同一份影像登记两次

在 Chrome 中登录隔离账号，将内容相同的两幅 64 × 64 GeoTIFF 依次用于地物识别，再选第一幅为变化前、第二幅为变化后。两期名称和拍摄日期各自保留。两条单期记录引用同一作业和同一套栅格。首次识别至对比完成，Worker 的推理调用计数为 **1**。

| 影像编号 | 名称 | 拍摄日期 | 单期业务编号 | 识别响应 |
| --- | --- | --- | --- | --- |
| 1 | A1-u001-before | 2024-03-01 | `6cd1b7895b8e4554b7e1b9365c43770f` | 202，已排队 |
| 2 | A1-u001-after | 2025-03-01 | `54fe7a1e4c34432c852ecb2ac117b83b` | 200，直接复用 |

作业 `87a50154f1a14d888a8e12c06b49ee6f` 产生的 `classes.tif` 和 `valid_mask.tif` 位于第一条记录的成果目录。对比结果 1 按上表顺序引用两个业务编号。[两期面积和选择](../evidence/ticket-64/periods.png)及[浏览器、文件关联和执行计数](../evidence/ticket-64/browser.json)可复核。证据中的 jobs 每行依次为作业编号、主记录编号、状态、实际模型版本编号，changes 每行依次为对比编号、状态、前后影像编号、前后单期编号。

## 文件异常和补件

- 在真实文件锁被占用时点“重新查询”，两期分别报告 `BUSY`，12 项面积原样保留。单期历史刷新同样保留六类面积。释放锁后再查恢复可读。
- 在隔离目录临时移走有效范围掩膜，历史提示缺失的具体文件。此时记录、面积、作业数和执行次数均未变化。还原后正常显示。[读取途中移走掩膜的单独联调](../evidence/ticket-64/render-race.json)中，渲染接口返回 409，原记录仍可核对。
- 再次移走掩膜，员工在第二条历史点“补回缺失文件”。`POST /api/identification-results` 提交 `image_id=2`、`model_id=1`、`repair_result_id=54fe7a1e4c34432c852ecb2ac117b83b`，收到 202。第二次推理生成补件记录 `03e9217a250848218e1e8ddb08e8ad32`。仅补写掩膜，原分类图的 SHA256 和修改时间均未改变。两条原记录都指向补回的掩膜。刷新先核对补件任务，再读原记录，避免同一页面同时争用文件锁。
- 补件后将 2025 年影像选作前期、2024 年影像选作后期。页面和接口均按此顺序展示，未增加推理。另在隔离库将原记录的来源外键置空，模拟关联已丢失的旧历史。详情保留资料快照和六类面积，隐藏无法核实来源的补件按钮。
- 联调使用 Vite 构建产物、FastAPI、真实登录、隔离 PostgreSQL/PostGIS、实际推理队列与 Worker。沿用 `tests.benchmark.server` 的受控推理容器和合成数据，无伪造 HTTP 响应。GPU 检查单列。联调库、样例文件和临时凭据已通过 `tests.benchmark.server check` 清理核验。

## 迁移、删除和恢复

[迁移 023](../migrations/023_classification_result_jobs.sql) 解除每个计算只能保留一条记录的限制。按已有作业外键回填关联，缺少证据的旧记录不按名称匹配。合入集成分支时，因 022 已用于非空约束调整，本迁移从 022 顺延到 023，SQL 内容不变。以下验收记录保留当时的编号。

旧 SQL 独立索引、旧 ORM 唯一约束两种数据库都实测写入同内容第二条记录，连续重放两轮 001 至 022，并检查升级前后恢复副本。旧对比、原请求编号、已完成且释放版本的失败作业均保留。为支持这两类已有数据，005 回填请求时显式提供创建时间，014 重放时沿用 015 的已终结作业版本规则。详见[旧库副本及恢复记录](../evidence/ticket-64/restore.json)。恢复方式为同一 PostgreSQL 实例的模板复制，10 个临时库均已清理，未操作生产数据。

删除共享计算的主记录时，先在同一事务内把作业关联转给仍使用它的记录。资源清理核对实际文件目录，删除对比保留自动补算的单期历史。账号注销与模型引用统计分别覆盖共享文件清理和独立历史计数。

## 契约和代码审查

- **单期识别**。沿用 `POST /api/identification-results` 和按业务编号查询的接口。单期服务负责实际版本、内容和计算条件的匹配以及业务记录登记。准备阶段释放数据库事务后核验像素和补算缺少的面积，受理时重新核对账号、影像、版本和文件身份。仅缺面积的测试在扫描中用 `FOR UPDATE NOWAIT` 确认可以取得模型行锁，Worker 没有新增推理。
- **任务状态**。推理作业只向仍在处理的关联记录写入终态。中断后重试使用新编号，旧编号查询仍保留受理时间、失败时间和原因。文件状态通过 `artifact_check` 单独表示，取值为 `AVAILABLE`、`BUSY`、`UNREADABLE`、`UNVERIFIED` 或 `MISSING`。已确认缺损时 `missing` 指出需要补回的文件。单期查询不改终态，分类对比原有的 D1 心跳过期处理保留，过期只结算该对比任务。
- **分类对比**。提交服务复用单期登记。按请求编号重放与按内容复用分开处理。前端会话核对请求、前后影像和结果编号，展示组件读取各期快照。单期历史的补件提交和状态核对在页面专属逻辑中处理。换账号、换记录后丢弃迟到的响应。
- **审查范围**。比较上述两仓基准至交付提交，按项目职责划分和工单验收条目分别核对。审查中修正旧唯一索引未解除、分类值和掩膜缺少联合核验、同页并发刷新误报占用，以及渲染中缺件返回 500 的问题。

## 验证结果与边界

- 前端 `npm run check` 成功，518 项通过，0 项跳过。类型、oxlint、ESLint、生产构建均通过。Vite 提示既有大分块。最后补入的来源已删除场景另行定向复验，最终构建产物通过上述 Chrome 联调。
- 另用 mypy 2.4.0 的 `--explicit-package-bases --follow-imports=silent --ignore-missing-imports` 检查改动的 24 个后端源文件，并与相同范围的基准文件对照。基准有 20 条，当前有 17 条，均为原有 SQLAlchemy 类型推断诊断，未发现新增。此项未通过。
- 后端使用无 Torch Web 环境、PostgreSQL/PostGIS、Docker 和 RTX 5060 Ti，按归档清单核实 DeepLabV3+ Xception、LCD-Net、HANet、Changer 四个正式 ZIP 的 SHA256，开启 `RUN_CONTAINER_INTEGRATION=1` 并指定批准的离线构建目录。运行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`，首轮 1,163 项通过、24 项失败，0 跳过。正式包 4 项、真实推理容器 16 项、独立 Worker 正式包 4 项、正式包容器 8 项、模型 Worker 容器 21 项，[53 项逐项记录](../evidence/ticket-64/formal-and-gpu.txt)均为首轮通过。
- 全量启动后补齐了对比来源字段核对和部分代码调整。在最终功能版本上用同一验收入口复验 `tests/change`、`tests/identification`、`tests/gis` 和 `tests/inference/test_inference_worker.py`，413 项通过，含首轮 10 项按旧响应结构比对失败的用例。中断恢复旧断言仍要求覆盖失败记录，修正后两种建库路径均通过。模型上传的独立测试库缺少作业关联字段，补用正式迁移 022 后，原失败的 12 项及该文件其余 16 项均通过。后两次提交仅修改测试和夹具。
- 以最终提交重新收集的用例名和参数为准，用复验结果覆盖同名项。[首轮失败项复验明细](../evidence/ticket-64/rechecked.txt)与首轮通过项合并后，**1,187 项全部有通过记录，0 缺失、0 跳过**。各轮 Web 启停、迁移、隔离库清理均成功。未遗留验收容器。

本次只在隔离环境验收。单期页面重试与提交编号由 #84 补验，共享作业撤销由 #91 和 #94 处理，历史删除后续规则由 #101 承接。消息能力交付后由 #108 联验独立操作和内部复用的消息数量。本次没有生产迁移、正式部署或公司多机测试。

---

# #64 HANet / Changer 模型库接入与验收

HANet 与 Changer 分别以 `change-detection`、`1.0.0` 打包、上传、验证和上线；共用批准的 Open-CD 运行环境镜像。复用 #58 独立构建 Worker（`python -m model_worker`、`model_worker.worker.BuildWorker`）和 #63 双输入 runner，不新增业务入口、数据库迁移或前端生产代码。CGNet 不在本票内。

两个模型基础运行检验通过后各自显示“技术可用”。它们的 `business_capabilities` 均为 `[]`；地物识别页面及当前“两期分别分类后相减”的变化检测页面均不可选择。一个模型新版本验证失败或旧版本下线，不修改另一个逻辑模型的状态和生产版本。

## 包内容与契约

#64 当时将源资产分别放在 `model_packages/hanet/` 和 `model_packages/changer/`，`source.json` 记录本地 Open-CD 1.1.0 原始源码哈希、配置来源、权重和修改说明。两个包只包含各自的 `adapter.py`、`manifest.yml`、`environment.yml`、`config.json`、精简 `opencd/` 推理源码及一个权重；不包含训练数据、日志、原大图脚本、其他模型或额外检查点。上游 Apache-2.0 LICENSE 原文随 `config.json` 的 `license_notice` 字段保留。

| 模型 | 唯一生产权重 | 文件 SHA256 |
|---|---|---|
| HANet | `work_dirs/hanet_256x256_100e_tz92_cd/best_mIoU_epoch_91.pth` | `7c3427b662c1f74f53488fb7afc6a120f80552bc6d21ed89aa176485dfc1b10e` |
| Changer | `work_dirs/changer_ex_mit-b0_256x256_100e_tz92_cd/best_mIoU_epoch_88.pth` | `14e27c9b5edd3be8c3e9478b735427e671378afbb6288244e583be8139290401` |

权重目录相对本地 `模型库/变化检测/open-cd-main`。权重不进入 Git；构包前及解析 ZIP 后均检查单文件哈希，成功后原子替换输出。构包统一 UTF-8/LF、文件顺序、时间及权限，不受 Git autocrlf 影响。

适配器用 `Config.fromfile("config.json")` 和 Open-CD 注册表构建真实网络，以 `torch.load(weights_only=True)` 读取检查点并严格加载完整 `state_dict`。原始检查点包含 MMEngine HistoryBuffer 和 NumPy 数值训练元数据；基于实际文件的 pickle GLOBAL 分析，仅在加载作用域允许观察到的 HistoryBuffer、NumPy ndarray/dtype/reconstruct/scalar、getattr 及 Float32/Float64/Int64 dtype，不使用 unrestricted pickle。Changer 关闭训练时的骨干预训练下载，完整生产权重提供全部参数。两个模型仅注册当前模型依赖的组件，无需 mmdet；Changer 的 Channel/SpatialExchange 索引显式放到输入设备。

输入为两幅 RGB、float32 NCHW 批次，公共归一化 `scale:1 / offset:0`。沿用原 `predict_large_hanet.py` / `predict_large_changer.py`：按 T1 RGB、T2 RGB 拼接六通道，使用网络 `data_preprocessor.mean/std` 缓冲区归一化，不再反转已经是 RGB 的 runner 输入；`encode_decode` 后沿类别维 softmax，返回 `[未变化, 变化]` 的 `N,2,H,W`、float32 概率，变化类为通道 1。runner 统一负责 tile 256、overlap 48、batch 1、divisor 32、概率融合、阈值 0.5、共同有效范围、nodata 255 和原始空间元数据。两期输入网格不一致时拒绝，不沿用旧脚本自动重采样。

## 共享运行环境

`model_worker/opencd-runtime/` 是部署者准备镜像的受控构建上下文，使用 PyTorch 2.7.1 / CUDA 12.8 基础镜像，支持 RTX 5060 Ti 的 sm_120。旧 Open-CD torch1.11/cu113 Dockerfile 不复制、不调用。`scripts/build_opencd_runtime.py` 先严格核对本地基础 tag 的不可变镜像 ID，才执行部署构建：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
& $py scripts/build_opencd_runtime.py
if ($LASTEXITCODE -ne 0) { throw 'Open-CD 镜像构建失败' }
```

基础镜像必须为 `sha256:41aee04dd50c079d38ab47f5810b54919a8433990cb4817f50efe23ab536ace7`，本地 tag 为 `rs-runtime:torch2.7.1-cu128-v1`。部署构建需要依赖下载权限；上传包和 Worker 均不能触发联网安装。构建层临时使用 root、仅安装命令覆盖 `PIP_NO_INDEX=0`，完成后恢复 UID/GID 65534，保留运行时的 `PIP_NO_INDEX=1`。

精确依赖见该目录 `requirements.txt`，核心为 mmengine 0.10.7、mmcv-lite 2.2.0、mmsegmentation 1.2.2。仅安装一个 opencv-python，补齐它的系统动态库。MMSeg 1.2.2 原始上界拒绝 mmcv 2.2.0，`patch_mmseg.py` 明确验证这两个锁定版本后调整上界，并在构建日志记录兼容例外；该修改本身不证明兼容，必须通过两个真实模型推理。

原 `fix_mmcv_ext.py` 随镜像应用，只允许框架导入 mmcv.ops；其编译算子桩一旦实际执行即抛错，不提供退化计算。真实 GPU 契约测试要求 `mmcv._ext` 不存在且两个模型完成推理，以验证这条路径不调用编译算子。推理容器继续非 root、禁网、只读模型挂载和资源限制。

两个包共同依赖身份为 `6f0cf7c63b98740059f7aabff0ff86d63fa00d99e2aaaad71d350ddc732113d5`。本机已构建的共享镜像为 `sha256:01c37f01ce37de34856e4c53b153b352c8c571d845203922437d49a3e24d777b`，tag 为 `rs-opencd-cu128:ticket64`；`model_worker/runtime-profiles.example.json` 的独立 `opencd110-torch271-cu128` profile 固定此镜像和依赖身份，`build_context:null`。其他机器由部署者准备并批准其实际镜像 ID；批准环境配置仍保留原 torch 镜像，模型状态与资产独立。

## 构包

当前构包入口位于模型库 `公共工具/scripts/build_opencd_package.py`。运行前按[模型开发和归档指引](agents/model-artifacts.md)指定输出及归档位置。下列命令和默认输出记录 #64 当时的构建方式。

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$env:PYTHONUTF8 = '1'
New-Item -ItemType Directory -Force .tmp/ticket64-temp | Out-Null
$env:TEMP = (Resolve-Path .tmp/ticket64-temp).Path
$env:TMP = $env:TEMP
& $py scripts/build_opencd_package.py --model hanet `
  --weights 'E:/change_detection/模型库/变化检测/open-cd-main/work_dirs/hanet_256x256_100e_tz92_cd/best_mIoU_epoch_91.pth'
if ($LASTEXITCODE -ne 0) { throw 'HANet 构包失败' }
& $py scripts/build_opencd_package.py --model changer `
  --weights 'E:/change_detection/模型库/变化检测/open-cd-main/work_dirs/changer_ex_mit-b0_256x256_100e_tz92_cd/best_mIoU_epoch_88.pth'
if ($LASTEXITCODE -ne 0) { throw 'Changer 构包失败' }
```

默认输出 `.tmp/ticket64/hanet-1.0.0.zip`、`.tmp/ticket64/changer-1.0.0.zip`；包内容身份分别为 `70a9df2498147538803d18ac9492227f4ae41f7658d23d9cda70b99a8ecb484f`、`54cacd23f04df96620c853320f76273b7d5649def84cbb2392ca2aa5cebe7c19`。API 的资产集合权重身份不等于单个权重文件哈希。

## 自动验收

在后端根目录沿用现有无 Torch 启动与一次性 PostgreSQL/PostGIS 初始化工具，不向 `.env` 所指业务库登记模型：

```powershell
$env:RUN_CONTAINER_INTEGRATION = '1'
$env:WORKER_HANET_PACKAGE = (Resolve-Path '../模型库/变化检测/01-HANet/03-发布包/hanet-1.0.0.zip').Path
$env:WORKER_CHANGER_PACKAGE = (Resolve-Path '../模型库/变化检测/02-Changer/03-发布包/changer-1.0.0.zip').Path
& $py scripts/verify_torch_free_backend.py `
  tests/model/test_external_model_packages.py tests/model/test_external_model_package_containers.py -k independent -q -ra
if ($LASTEXITCODE -ne 0) { throw 'HANet/Changer 契约验收失败' }
```

后端命令检查两个包的独立资产、唯一权重及依赖身份，并通过真实 BuildWorker 的双 GeoTIFF 基础检验验证双方独立 AVAILABLE、相同镜像、任一失败／下线不影响另一方及双角色业务目录排除，覆盖 ORM 和 SQL 迁移两种初始化。禁止外来权重、双输入概率和严格缺键拒绝在[模型库专项测试](agents/model-artifacts.md)中检查。

## 页面与独立 CLI

以下步骤只操作一次性隔离验收库。先在终端 A 启动独立后端，保留终端供后面 stop 正常退出：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$env:PYTHONUTF8 = '1'
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket64-live --port 8164 serve
```

终端 B 启动指向隔离后端的前端代理，临时配置仅用于本次验收：

```powershell
cd E:/change_detection/change_detection
New-Item -ItemType Directory -Force .tmp | Out-Null
@'
import base from '../vite.config'
const proxy = Object.fromEntries(Object.entries(base.server.proxy).map(([path, settings]) => [
  path, path.startsWith('/api') || path.startsWith('^/api')
    ? { ...settings, target: 'http://127.0.0.1:8164' } : settings,
]))
export default { ...base, server: { ...base.server, host: '127.0.0.1', port: 5184, strictPort: true, proxy } }
'@ | Set-Content -Encoding utf8 .tmp/ticket64-vite.config.mts
npm run dev -- --config .tmp/ticket64-vite.config.mts
```

1. 打开 `http://127.0.0.1:5184/modelDatabase`，使用隔离管理员 `13900000058` / `Ticket58Pass1` 实际登录。点击“上传新模型”，分别上传 `.tmp/ticket64/hanet-1.0.0.zip`、`.tmp/ticket64/changer-1.0.0.zip`，名称分别填 `HANet`、`Changer`；manifest 决定类型和版本。尚未运行 Worker 时应等待构建。
2. 在终端 C 分别处理两个模型。每条原生命令非零立即停止，避免后一个成功掩盖前一个失败：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$env:PYTHONUTF8 = '1'
& $py -m model_worker --env-file .tmp/ticket64-live/worker.env `
  --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket64-live/jobs --once
if ($LASTEXITCODE -ne 0) { throw '第一个模型的独立构建 Worker 失败' }
& $py -m model_worker --env-file .tmp/ticket64-live/worker.env `
  --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket64-live/jobs --once
if ($LASTEXITCODE -ne 0) { throw '第二个模型的独立构建 Worker 失败' }
```

3. 刷新模型库。两个模型应分别显示“变化检测／1.0.0／技术可用／当前生产版本／暂不可调用”。分别打开版本诊断，应有 inputs 2、valid_pixels 61、gpu_count 1，日志包含 strict_weights true、model_device cuda:0。首个通过验证的版本可以成为自己的生产版本，无需等另一模型完成。
4. 管理员打开地物识别页面和现有变化检测页面，两个模型下拉均不出现 HANet／Changer。退出后用隔离普通用户 `13900000059` / `Ticket58Pass1` 实际登录；模型库仍可见两者和技术状态，但无上传、诊断、重试或生产管理按钮，两个业务选择器仍不可选择二者。API 无过滤目录包含两者，而 `business=land-cover`、`modelType=land-cover` 均排除两者。
5. 再登录隔离管理员，在其中一个模型版本上点击下线；另一个模型应保持技术可用及原生产版本。版本验证失败的相互独立性由自动验收分别覆盖两个方向，无需用户制造损坏包。重复上传同一 `1.0.0` 版本，应在原逻辑模型“追加版本”中验证重复版本拒绝，不用“上传新模型”制造同名逻辑模型。

一次 `--once` 最多处理一个待构建版本；CLI 退出 0 之后仍应通过目录／诊断核对实际模型状态。本票只做构建基础检验，不需要推理 Worker。需要后续上传自动处理时，可去掉 `--once` 启动常驻构建 Worker，结束前先 Ctrl+C。

结束后在终端 C 回收本次 Worker，再停止隔离后端并检查资源：

```powershell
cd E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
& $py -m model_worker --env-file .tmp/ticket64-live/worker.env `
  --config model_worker/runtime-profiles.example.json --work-dir .tmp/ticket64-live/jobs --recover-only
if ($LASTEXITCODE -ne 0) { throw 'Worker 回收失败' }
docker ps -a --filter label=rs.model-validation=true --format '{{.Names}}'
if ($LASTEXITCODE -ne 0) { throw '容器清理核对失败' }
Get-ChildItem .tmp/ticket64-live/jobs -Force
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket64-live stop
if ($LASTEXITCODE -ne 0) { throw '隔离后端停止失败' }
# 等终端 A 正常退出后执行：
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket64-live check
if ($LASTEXITCODE -ne 0) { throw '隔离资源清理检查失败' }
```

容器及 jobs 目录检查应无残留，check 应确认本次隔离数据库、资产和 Worker 凭据清理成功。终端 B Ctrl+C 结束 Vite，然后删除本次临时配置，核对两个端口不再监听：

```powershell
cd E:/change_detection/change_detection
Remove-Item -LiteralPath .tmp/ticket64-vite.config.mts
Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object LocalPort -In 8164,5184
```

端口检查应无输出。保留正式 ZIP 与必要验收证据，不清理其他任务资源。

## 验证记录与限制（2026-10-28）

- TDD manifest 红测：两个目录未存在时 2 failed，补齐后通过；无 Torch 环境 CPU 数值用例跳过。
- 已生成两个正式 ZIP 并通过平台安全解析。共享镜像构建成功，`pip check`、MMSeg 版本例外和 mmcv-lite 修复后的实际导入均通过。
- 已在现有 Torch 2.7.1 cu128 环境以 CPU 执行正式测试中的独立 KnownLogits 数值算例，两个适配器均通过；该环境未安装 pytest，仅提取相同算例函数直接调用，没有安装新依赖。另在已有 Open-CD / Torch 2.7.0 cu128 环境实际读取两个原始检查点：未允许 Float32 dtype 的红测被 weights-only 加载器拒绝，加入观察到的精确类型后，分别读得 230／201 个 state keys；最终 Torch 2.7.1 真实 GPU 镜像的严格加载随后通过。
- 正式 GPU／Worker 定点验收：`verify_torch_free_backend.py tests/test_opencd_package.py tests/test_opencd_containers.py -v -ra`，**12 passed、2 skipped、25 warnings，193.43 秒**。两个跳过仅为无 Torch 环境中的 CPU 数值变体，相同数值契约已在真实 GPU 测试执行。两个生产模型的严格权重加载、双输入概率及缺键拒绝通过；四个生命周期场景（SQL 迁移／ORM × 受影响模型 HANet／Changer）均通过，覆盖独立可用、任一验证失败／下线不影响另一方及业务目录排除。日志保留在 `.tmp/ticket64/gpu-contract.log`。
- 最终后端全量：`verify_torch_free_backend.py tests -q -ra`，**562 passed、53 skipped、466 warnings，93.46 秒**。该轮关闭容器测试，跳过为 49 项容器用例和 4 项无 Torch CPU 变体；#64 的六个真实容器用例已在上述定点验收执行，不能将本轮全量结果表述为所有历史模型 GPU 回归均已执行。日志保留在 `.tmp/ticket64/full-backend.log`；两次验收工具均确认各自隔离数据库已清理。
- 前端四个相关测试文件 **92 passed**，`type-check` 通过；未改前端生产代码。Standards／Spec 双轴审查均为 0 项确定问题，新增 profile 和完整手动验收文档的增量复核亦为 0 项问题。
- 运行环境切换曾中断前一次测试与服务，中断结果未计为通过；其遗留的三个临时数据库和一个测试容器已清理，再重新完整执行上述正式定点验收及全量回归。
- 真实页面与独立 CLI：管理员通过实际登录表单上传最终 HANet、Changer ZIP，两次新进程 `python -m model_worker ... --once` 均正常退出；页面随后分别显示“变化检测／1.0.0／技术可用／当前生产版本／暂不可调用”。两者诊断均为同一批准镜像、`inputs:2`、`valid_pixels:61`、`shape:[7,9]`、`EPSG:4528`、transform `[0.8,0,500000,0,-0.8,3200000]`、`gpu_count:1`，日志确认 `strict_weights:true`、`model_device:cuda:0`。测试图像直方图均为 `0:61 / 255:2`，仅说明基础运行有效，不代表模型精度。
- 管理员在真实页面下线 HANet 后，HANet 显示“已下线／未设置生产版本”，Changer 保持“技术可用／当前生产版本”。普通用户通过实际登录查看相同目录，管理按钮为 0，版本弹窗不显示管理员诊断。管理员在两模型可用时、普通用户在上述下线操作后，分别打开地物识别和现有变化检测的模型下拉，均无 HANet／Changer；双角色同时可用时的目录规则另由上述真实数据库集成用例覆盖。
- 页面证据保留在 `.tmp/ticket64/catalog-admin.png`、`changer-diagnostics.png`、`offline-independent.png`、`catalog-reader.png` 和四张 `admin/reader-identification/change-no-opencd.png`。浏览器曾出现一次导航卡住及一次版本查询中止，新标签页和刷新后恢复；同期直连 API／Vite 均返回 200，未证实根因，未据此修改业务或超时配置，也未将其标记为已修复。
- 收尾已实际执行 `--recover-only`、隔离工具 `stop/check`，确认本次数据库、临时资产、Worker 凭据、容器和 jobs 目录无残留；已停止本票 Vite、删除临时代理配置，8164／5184 均无监听。保留正式 ZIP、镜像和验收日志，未向业务库登记模型。
- 用户已在日常运行环境按手动步骤完成检查，并确认结果正常；#64 的手动验收通过。
- 仅基础运行契约属于本票验收，不设精度、IoU/F1 或概率校准门槛。

- 提交前检查：为保留第三方源码原貌，`.gitattributes` 仅对两个 `opencd/` 目录豁免行尾空格；自有代码正常检查。Changer 适配器仅删除文件末尾一个空行，Python AST 不变；重建包逐项比较确认其余文件完全相同，权重及依赖身份不变。上述 GPU／页面验收使用的 Changer 包身份为 `67c83c6d640f900f662f1f6976bb6f8f39d1237a0d4ae352b62cfca2128d5b79`，当前重建包身份见构包章节，原包保留为 `.tmp/ticket64/changer-1.0.0-gpu-validated.zip`；已上传版本无需重新上传。
