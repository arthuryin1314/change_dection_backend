# #58 构建 Worker 与隔离验证验收

> 两个仓库各有一张 #58。本文上半部分保留后端构建 Worker 的验收记录。[前端仓库 #58 的浏览器计时与并发标定见文末](#a1)。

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

<a id="a1"></a>

## A1 · 建立浏览器计时和并发复测工具

2026-12-23，按 [前端仓库 #58](https://github.com/arthuryin1314/change_detection/issues/58) 和 [#57 第 16 项](https://github.com/arthuryin1314/change_detection/issues/57) 验证计时工具。前端页面取自 `b526793`，后端业务代码取自 `42e6474b`，工具与证据随本记录保存在后端仓库。两仓使用 `test/58-browser-timing-and-concurrency` 分支。

**A1 工具验收通过。** 最终七级标定均通过，两个隔离账号的登录、新任务受理和已有分类图首屏可与服务端逐条对账，四类异常均可定位。此次仅在后端仓库增加测试工具、说明和证据，未改两端生产代码。

### 三条业务路径的计时口径

| 业务 | 浏览器从哪里开始，到哪里结束 | 服务端对照 |
| --- | --- | --- |
| 登录 | 登录页已打开，从点击登录到本人影像目录显示并可搜索、上传。首次打开网址另计 | 账号查询、密码验证、建立会话、目录请求。登录成功提示早于目录可用 |
| 地物分类对比 | 从提交新的两期对比到页面显示该任务的真实状态 | 核对本人数据、模型版本及受理事务。另记排队、两期内部作业执行、结果发布，避免把轮询响应当作完成时间 |
| 已有分类图 | 从点击变化历史记录到变化前分类图绘入可见区域，另记切换分类标签的时刻 | 关联本人历史详情和分类图请求。接口返回、地图容器出现和底图加载均不能证明分类图已显示 |

按本轮编号、账号代号、业务、尝试次数和请求序号关联记录。以同一次浏览器操作的起止时刻计算员工等待时间。对时估算用于核对两端先后关系，误差范围内的差值不能解释为精确的单向网络耗时。

### 复跑与判定

固定延迟页用来检查发令、并发和采样能力。两个账号的业务样本用来核对时间线。后续 [A2](https://github.com/arthuryin1314/change_detection/issues/59) 另采优化前基线，G1、G2、G4、G7 共用标定规则。保留集中登录及提交各 158 人首次全部成功、每人不超过 1 秒和已有分类图首屏每次不超过 2 秒的业务目标。

1. 按[并发标定说明](ticket-58-calibration.md)独立执行固定延迟页，复跑沿用运行前已固定的判据。不要同时运行构建、业务采集或全套测试。
2. 按[隔离后端说明](ticket-58-server.md)准备一次性 PostgreSQL/PostGIS 数据库、158 个普通账号和 316 幅 64 × 64 合成 GeoTIFF。确认本轮服务就绪后，按[浏览器业务说明](ticket-58-business.md)采集两人正常路径和四类异常。停止服务后执行清理核验。
3. 仅保留脱敏的浏览器和服务端记录。复跑另用新目录，禁止将含临时登录凭据的 `fixture.json` 放入证据目录。

### 固定延迟页实测

[最终标定日志](../evidence/ticket-58/calibration/same-host-fresh-chrome.json)记录了 Chrome 159 在本机回环上的 7 个梯级，共 487 条会话样本。逐级核对会话和响应身份，独立计算浏览器发送至收完响应、服务端接收到准备响应两个区间的交集，全部梯级均达到对应并发数。每级重新启动和关闭 Chrome，预载时每批 4 个会话，批间隔 250 ms，所有页面均按同一目标时刻发令。

| 最终 158 会话 | 实测 | 判定 |
| --- | --- | --- |
| 样本和并发 | 158/158 条齐全，浏览器和服务端峰值均为 158 | 通过 |
| 同步 | 比目标晚 9.64～25.67 ms，首尾相差 16.03 ms | 通过 |
| 固定延迟和额外开销 | 服务端等待 500.97～515.29 ms。逐人额外耗时中位数 68.20 ms、P95 99.84 ms、最大 106.93 ms | 通过 |
| 驱动能力 | 主机 16 逻辑核、47.15 GiB 内存，启动时可用 15.50 GiB，目标盘可用约 10.34 GiB。158 会话阶段最低可用内存 7.20 GiB，预载与发令窗口均未触发饱和 | 通过 |

前两次尝试均保留。[首轮](../evidence/ticket-58/calibration/same-host.json)复核预载阶段后，32 至 158 的五级因进程 CPU 饱和改判未验证。[第二轮](../evidence/ticket-58/calibration/same-host-paced.json)分批预载后，96 和 128 会话两级仍未验证。[复测记录](ticket-58-calibration.md)列出环境变化和逐级结果。最终 158 会话的 P95 距 100 ms 上限仅 0.16 ms，后续高负载验收须重新标定。

此结果仅适用于预载对照页的同步发令和采样。真实业务页面的渲染、请求拦截、认证和任务处理会产生不同的开销，不能从员工等待时间中扣除对照页开销。

### 两个账号的人工对时

以下人工对时取 [02 轮浏览器记录](../evidence/ticket-58/business/02-browser.json) 和 [02 轮服务端记录](../evidence/ticket-58/server/02-server.jsonl)。核对每个请求的轮次、账号、路径和请求号后，将各自点击时刻设为零。下表单位为毫秒，服务端时刻按该账号操作前的最佳往返样本校正，甲、乙的估计不确定度分别为 0.95 和 1.30 毫秒。[浏览器对账明细](../evidence/ticket-58/business/README.md)与[作业及事务明细](../evidence/ticket-58/server/README.md)分别列出两端证据。

| 操作 | 浏览器发出主请求 | 后端收到 | 后端发完 | 浏览器收齐 | 页面可用 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 甲登录 | 9.09 | 23.96 | 340.69 | 346.24 | 577.30 |
| 乙登录 | 8.87 | 10.25 | 340.88 | 346.70 | 577.10 |
| 甲提交新对比 | 9.89 | 10.72 | 53.68 | 63.29 | 78.10 |
| 乙打开历史并查看变化前分类图，主请求为分类 PNG | 55.34 | 57.68 | 95.09 | 115.86 | 253.10 |

- 登录页首次打开另计，甲 460.0 ms、乙 394.6 ms。甲的账号查询、密码验证和会话生成分别在点击后约 27、180 和 340 ms 完成。登录回包后还需加载本人目录并验证搜索与上传可操作。
- 甲只有一次业务受理，提交事务在点击后约 49 ms 返回。两个内部推理作业分别在约 103 和 155 ms 完成，业务结果在约 1126 ms 发布。页面确认受理和最终发布分开记录。
- 乙的记录包含目标分类 PNG 的路径、绘制时刻和可见画布的非透明像素。调试时首屏探针未能确认实际成图，未将 HTTP 200 计为成功。正式样本屏蔽外部天地图底图请求，验证范围限于系统自己的分类层。
- 受控超时在 200 ms 截止时保留失败，约 866 ms 后收齐响应。漏采样本可从同编号服务端记录定位。首次 503 和第二次重试成图分别保留。错号样本预期历史编号 1，实际返回 1000001。四类均被定位。

两个账号实际使用 Chrome、Vue 构建产物和隔离 FastAPI。推理 Worker 使用合成栅格替代模型容器计算。上述时间只用于检查记录能否对齐，未测真实模型、完整大图、外部底图性能或公司多机网络。

### 审查修复后的独立复跑

普通历史页同时核对详情编号和分类图来源。缺少编号按漏采处理，错号演练还要核对实收值与注入值。状态轮询逐次记录失败与恢复，后一次成功不覆盖第一次失败。提交必须能匹配到一条新受理、一条发布和两个不同的成功作业。工具同时检查对时质量、驱动和服务资源。

审查后首次运行时页面均按预期反馈，但主机 CPU 持续饱和，工具退出非零并保留[未验证记录](../evidence/ticket-58/business/review-host-saturated.json)。负载恢复后，在全新隔离库用最终目录下的脚本复跑通过。[浏览器报告](../evidence/ticket-58/business/review-browser.json)和[服务端记录](../evidence/ticket-58/server/review-server.jsonl)的轮次号均为 `00fa690074c348928e2248cc3b165b5b`。

| 业务 | 最终复跑的点击到可用 | 核对结果 |
| --- | ---: | --- |
| 登录 | 甲 582.4 ms、乙 582.5 ms | 两人分别进入本人目录 |
| 提交分类对比 | 105.9 ms | 202、一条受理、两个新建作业成功、一次成果发布 |
| 已有分类图 | 283.0 ms | 详情编号和实际绘制的目标图层均匹配 |

四类受控异常均被识别。两侧各有 28 条资源记录，未触发饱和。再次使用同一轮夹具时，启动标记拒绝了重复执行，未产生第二份结果。停止服务后独立核验数据库、临时影像和凭据均已清理。

### 项目检查

- 前端 `npm run check` 通过。432 项测试通过，Vue 类型检查、Oxlint、ESLint 和生产构建通过。Vite 提示部分产物大于 500 kB。
- 后端使用无 Torch 的 Python 3.11 执行 `python -X utf8 scripts/verify_torch_free_backend.py`。隔离 PostgreSQL/PostGIS 准备、Web 启停、迁移和清理均通过，pytest 1038 项通过，53 项跳过，1315 条警告。跳过项为 49 项需显式启用的 GPU 容器测试和 4 项需另提供正式模型包的测试。
- 后端仓库执行 `node --test tests/benchmark/business/report.test.mjs tests/benchmark/calibration/calibration.test.mjs`，18 项通过。新增的 6 个 Python 文件通过 Ruff 和 mypy 检查，mypy 使用 `--check-untyped-defs --ignore-missing-imports --follow-imports=skip`。
