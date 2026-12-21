# #58 构建 Worker 与隔离验证验收

上传请求只安全解析和保存不可变资产。独立 `python -m model_worker` 从 PostgreSQL 领取已上传版本，在受控环境中构建/复用镜像，再启动临时验证容器；Web 后端没有 Docker 或模型框架调用。技术可用后仍不开放后续业务票中的推理入口。

## 部署与运行契约

- 已有业务库部署时应用 `migrations/012_model_build_attempts.sql`；新数据库的 ORM 初始化也会建立同一运行记录表。下面的隔离验收会自动建表，**无需对业务库执行迁移**。原版本身份触发器不变。
- Worker 与后端使用同一个 `DATABASE_URL`、同一个私有 `MODEL_ASSET_DIR`。只有 Worker 用户需要 Docker、NVIDIA Container Toolkit 和 `nvidia-smi` 权限。Worker 工作目录必须可被 Docker 引擎绑定挂载。
- 从 `model_worker/runtime-profiles.example.json` 或下面生成的配置开始。配置由部署者管理，不能由上传包提供。**依赖内容哈希、框架名称/版本、CUDA 声明必须同时精确匹配**，不匹配时 `BUILD_FAILED / ENVIRONMENT_NOT_APPROVED`，不会自动联网安装依赖。
- 固定镜像使用不可变 image ID。`build_context` 可指向部署者批准的离线 Docker 构建目录，基础镜像必须固定摘要并已缓存，构建命令禁网且不拉取新基础镜像。当前批准目录使用锁定 wheelhouse、`--no-index --require-hashes`，没有模型代码或权重。
- 新的受控环境可配置 `image_digest: null` 和 `build_context`，首次构建后记录实际摘要；之后同资产重试只复用该摘要。固定镜像或已绑定版本重建产生不同摘要时拒绝漂移。`--rebuild --once` 可显式检查离线重建；Docker 导出时间/元数据可能使重建 ID 改变，不能把这种变化覆盖到已有版本。
- 验证容器 UID/GID 为 `65534:65534`，禁网、只读根目录，移除 capabilities，禁止提权；只挂载此尝试的模型、合成输入、平台 runner 和输出目录，不挂载仓库、`.env` 或 Docker socket。限制 CPU、内存及 swap、共享内存、PID、文件大小、临时目录、日志和运行时间。
- GPU 按本机实际架构、驱动版本和当前空闲显存筛选，并按空闲显存排序，通过 UUID 绑定。配置中没有显卡型号、物理序号或 UUID。当前列出的架构是镜像支持范围；**真实硬件实测仅覆盖本机 GPU**。
- 首版使用数据库会话级锁，只运行一个串行构建 Worker；锁释放前完成容器清理，避免同卡并发。Worker 中断后，下次启动先清理未完成尝试并记录 `WORKER_INTERRUPTED`，管理员再点击重试。清理失败时保留未完成记录和工作目录，拒绝重试及继续消费队列；恢复 Docker 后重新启动 Worker，或使用 `--recover-only`。
- 模型入口格式为 `module:Class`，容器在 `/model` 工作目录中无参数构造适配器，随后执行既有 `load()`、`predict(batch)` 或 `predict(batch_t1,batch_t2)`。适配器通过相对路径读取包内权重/配置。模型入口和真实框架只在验证容器内导入。
- Worker 在容器退出后独立检查掩膜 GeoTIFF 的 CRS、transform、宽高、uint8、nodata=255、有效掩膜及类别范围；以 Docker 的退出状态/OOM 标志认定结果，不能仅靠日志文字成功。仅在输出检验、容器和目录清理均成功后标记 `AVAILABLE`。

## 生成本机 GPU 验收包

以下 PowerShell 命令从后端目录执行，使用已经准备好的 GPU 镜像。路径是这台机器的验收输入，部署配置可换到其他受控目录。

```powershell
cd E:\change_detection\change_detection_backend
$py = 'E:\anaconda3\envs\change-detection-web\python.exe'
$env:PYTHONUTF8 = '1'
& $py tests/acceptance/make_worker_examples.py `
  --output .tmp/ticket58-examples `
  --gpu-prep E:/change_detection/runtime-prep/ticket58-gpu `
  --real-model-source E:/change_detection/runtime-prep/ticket58-gpu/model-source.json
```

生成器先校验既有源码及生产权重哈希，不导入或执行模型。`success-v1.zip`、`paired-v1.zip` 使用假的适配器，但实际执行 CUDA 矩阵计算和权重读取；`deeplab-xception-v1.zip` 使用已归档的真实生产权重，在 GPU 容器严格加载并执行 CPU/GPU 前向对照。`success-v2.zip` 用于追加版本，**`success-v3.zip` 留给失败恢复后的额外验收**，不要提前使用全部版本号。

| 包 | 预期结果 |
|---|---|
| `success-v1.zip` | AVAILABLE；单输入，62 有效像素，直方图 `1:62,255:1` |
| `paired-v1.zip` | AVAILABLE；双输入，61 有效像素，直方图 `1:61,255:2`；业务仍暂不可调用 |
| `deeplab-xception-v1.zip` | AVAILABLE；日志含 `strict_weights: true`、`model_device: cuda:0`、CUDA 矩阵精确对照及 CPU/GPU 最大差；不保证分类效果 |
| `oom-v1.zip` | VALIDATION_FAILED，`OOM`，真实 cgroup 内存超限 |
| `nonzero-v1.zip` | VALIDATION_FAILED，`NONZERO_EXIT`，退出码 7 |
| `missing-v1.zip` | VALIDATION_FAILED，`OUTPUT_MISSING`，容器退出 0 但未写结果 |
| `load-failure-v1.zip` | VALIDATION_FAILED，`NONZERO_EXIT`，诊断含 load 失败原因 |
| `bad-probabilities-v1.zip` | VALIDATION_FAILED，`NONZERO_EXIT`，诊断含概率契约错误 |
| `timeout-v1.zip` | 使用 1 秒配置失败 `TIMEOUT`；改回 90 秒配置后可原资产重试成功 |

所有包都是合法上传包。对不同样例使用新逻辑模型，避免同一模型重复上传 `1.0.0` 触发预期的版本冲突。

## 隔离页面验收

此工具沿用已有隔离 PostgreSQL、真实应用与认证初始化方式，只在一次性数据库创建验收账号，结束后删除数据库和资产；不修改 `.env` 指向的业务库。账号需有创建数据库和启用 PostGIS 的权限。终端 A：

```powershell
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket58-live --port 8158 serve
```

终端 B 从前端目录创建临时 Vite 配置，使所有 API 代理指向隔离后端：

```powershell
cd E:\change_detection\change_detection
New-Item -ItemType Directory -Force .tmp | Out-Null
@'
import base from '../vite.config'
const proxy = Object.fromEntries(Object.entries(base.server.proxy).map(([path, settings]) => [
  path, path.startsWith('/api') || path.startsWith('^/api')
    ? { ...settings, target: 'http://127.0.0.1:8158' } : settings,
]))
export default { ...base, server: { ...base.server, host: '127.0.0.1', port: 5178, strictPort: true, proxy } }
'@ | Set-Content -Encoding utf8 .tmp/ticket58-vite.config.mts
npm run dev -- --config .tmp/ticket58-vite.config.mts
```

打开 `http://127.0.0.1:5178`。管理员手机号 `13900000058`，普通用户手机号 `13900000059`，仅此隔离环境的密码均为 `Ticket58Pass1`。使用两个浏览器配置文件或分别登录，避免共用本地登录状态。

1. 管理员在系统模型库上传 `success-v1.zip`，此时暂不启动 Worker。点击“查看构建状态”或目录中的“版本状态”，确认“已上传，等待构建”，没有识别业务按钮。
2. 终端 C 从后端目录执行以下命令。页面每 2 秒刷新活动版本，也可点击“刷新状态”；构建或验证很快时，轮询可能直接进入后续阶段。管理员可以看到尝试、失败原因、构建/验证日志、镜像摘要与资产身份。

   ```powershell
   cd E:\change_detection\change_detection_backend
   $py = 'E:\anaconda3\envs\change-detection-web\python.exe'
   & $py -m model_worker --env-file .tmp/ticket58-live/worker.env `
     --config .tmp/ticket58-examples/runtime-profiles.json --work-dir .tmp/ticket58-live/jobs --once
   ```

3. 按上表分别上传单输入、双输入、真实 DeepLab 和失败包，重复执行 `--once`（每次只处理最早一个待处理版本）。确认状态和结构化原因符合表格。真实模型日志里的 CPU/GPU 对照只证明运行一致性，不是遥感精度评估。
4. 上传 `timeout-v1.zip` 为新逻辑模型。用 `--config .tmp/ticket58-examples/runtime-profiles-timeout.json --once` 执行，页面应显示 `TIMEOUT`。记录该版本的不可变资产身份和尝试镜像摘要。点击“重新验证”，再用正常 `runtime-profiles.json --once` 执行。原版本应成为 `AVAILABLE`，显示两次尝试，五项资产哈希及运行镜像均不变；没有替换模型代码或重新上传。
5. 普通用户打开相同模型的“版本状态”：只显示版本和公开阶段，无“重新验证”、诊断、日志、路径或哈希。浏览器网络面板也不应收到管理员诊断响应。用普通用户 token 直接请求下面两个管理员接口，应为 403：

   ```text
   GET  /api/models/{model_id}/versions/{version_id}/diagnostics
   POST /api/models/{model_id}/versions/{version_id}/retry
   ```

6. 对已 AVAILABLE 的模型追加 `success-v2.zip`，原生产版本保持不变；首个通过的版本自动成为生产版本。用 `success-v3.zip` 验证后续修正/恢复操作，无需重用版本号。
7. 可选中断恢复：连续 Worker 去掉 `--once`，在验证中停止进程。重启时先恢复并清理；若上一尝试仍未完成，诊断为 `WORKER_INTERRUPTED`，管理员可以原资产重试。Docker 不可用导致 `CLEANUP_FAILED` 时，重试被拒绝；恢复 Docker 后先执行下面的 `--recover-only`，再重试。不要把数据库内部状态注入当作页面操作。

## 清理与自动验收

先停止连续运行的 Worker（`--once` 已自然退出），再确认恢复和清理，最后关闭隔离后端：

```powershell
cd E:\change_detection\change_detection_backend
& $py -m model_worker --env-file .tmp/ticket58-live/worker.env `
  --config .tmp/ticket58-examples/runtime-profiles.json --work-dir .tmp/ticket58-live/jobs --recover-only
docker ps -a --filter label=rs.model-validation=true --format '{{.Names}}'
Get-ChildItem .tmp/ticket58-live/jobs -Force
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket58-live stop
# 等终端 A 正常退出，再执行：
& $py tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket58-live check
```

Docker 和 jobs 两项应没有输出，check 应报告隔离数据库、临时资产和 Worker 凭据已清理。停止前端 Vite，再只删除本次创建的临时配置：

```powershell
Remove-Item -LiteralPath E:/change_detection/change_detection/.tmp/ticket58-vite.config.mts
```

生成的合法样例和批准镜像可保留复用，不要递归删除其他任务或用户的 `.tmp` 文件。强制关闭整个验收服务器而未执行 finally 时，应核对 `state.json` 所指的一次性数据库及临时目录，不能把“进程不在”当作清理成功。

自动验收沿用统一入口，真实 GPU 验收须显式启用，未启用时的 skip 不能当作通过：

```powershell
$env:RUN_CONTAINER_INTEGRATION = '1'
$env:WORKER_GPU_BUILD_CONTEXT = 'E:/change_detection/runtime-prep/ticket58-gpu'
$env:WORKER_REAL_MODEL_PACKAGE = (Resolve-Path .tmp/ticket58-examples/deeplab-xception-v1.zip).Path
# 最终完整无 Torch / 独立 PostgreSQL / GPU 回归：
& $py scripts/verify_torch_free_backend.py
```

`verify_torch_free_backend.py` 保留默认全量检查，也接受 pytest 参数用于相关切片。真实容器用例验证两种数据库初始化、GPU 单/双输入、真实 OOM/超时/退出/缺输出、原资产重试、真实 DeepLab，以及受控离线环境构建；CPU 业务测试通过受控容器边界覆盖阶段可见性、权限、镜像锁定和异常清理。前端 `node --test tests/modelCatalogPage.test.mjs` 保留真实组件，只替换网络/UI 适配边界，验证重试失败后的按钮和加载状态恢复。

目前没有有效 CI/hooks 自动执行这些入口；部署验证仍需显式运行。基础运行检验只针对合成影像和声明契约，不等于真实业务影像可用性或精度验证。

## 本次实际验收记录（2026-10-25）

主代理独立使用隔离数据库、真实认证、页面上传和 CLI Worker 复跑了单输入、双输入、超时后页面重试及真实 DeepLab。四个模型最终均为 `AVAILABLE`；单/双输入分别为 62/61 有效像素，GPU 数量为 1。超时前后五项资产身份逐字相同，两次尝试的镜像摘要一致。真实 DeepLab 使用严格权重加载，CUDA 矩阵精确对照通过，模型位于 `cuda:0`，CPU/GPU 前向最大差为 `4.00543212890625e-05`。

真实普通用户登录后，对诊断、重试和上传的直接请求均为 403；公开目录和版本响应递归检查未包含日志、内部路径或哈希。普通用户浏览器页面也没有管理或诊断入口。页面/CLI 复跑后，验证容器及该次 Worker 工作目录均为空。

最终完整无 Torch、隔离 PostgreSQL/PostGIS 和 GPU 套件为 **433 passed**，未跳过容器或生产权重用例；一次性数据库已删除。前端全套 178 项通过（其中 3 项因沙箱连接/目录权限限制在获准环境定点复跑），全仓类型、ESLint、Oxlint 和生产构建通过。保留现有依赖弃用及打包大 chunk 提示；隔离页面服务关闭时曾出现一次 Windows Proactor socket `WinError 10022` 警告，进程退出 0，端口、数据库、资产和凭据的清理检查均通过。
