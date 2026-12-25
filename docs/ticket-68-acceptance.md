# #68 已有分类图并发读取与首屏验收

[工单 #68（A5）](https://github.com/arthuryin1314/change_detection/issues/68) 的开发机两人对照中，矩阵、制图和导出场景共 140 次看图，最慢 1,299.7 毫秒。各类 P95 增量均未超过 200 毫秒。2023 年使用构造样本，尚未验证 158 人容量。本文后部保留同号的四个模型接入旧记录。

## 版本和口径

- 起点为前端 `f8ab886`、后端 `6fe1cd05`。矩阵和制图联调对应前端 `a36b082`、后端 `a61cf84d` 的业务实现。导出复测使用前端 `a59a8ff`、后端 `5211e90b`。之后前端只调整 CSS 排版，后端 `fc089a5f` 让类型工具识别 Windows 和 Unix 分支。
- 沿用 [#59 的整图样本](ticket-59-acceptance.md) 和 [#64 的单期身份及共享引用规则](ticket-64-acceptance.md)。单期记录仍按本人查询，文件锁按实际成果目录共享，类别和掩膜分目录时同时保护两处。面积写回同时比对原来两个文件路径。单期看图与旧 `/api/segment` 共用两路渲染额度，单期面积扫描和矢量导出各一路，均为每个 Web 进程的上限。沿用原有接口结构，旧入口等待读锁超时时也使用已有的 409 繁忙提示。
- 真实 Chrome 159、本机生产构建、回环 HTTP、FastAPI 和隔离 PostgreSQL/PostGIS。两个普通账号各自持有成果副本。2024 和 2025 使用 #59 的原影像和已保存分类成果，大小分别为 21,141 × 22,649 和 26,426 × 28,311。使用隔离的模型登记和作业记录关联已有成果，不计模型推理。外部底图瓦片关闭，以便从画布读回像素。
- 分类对比从历史卡片的真实点击开始计时，进入详情后选“变化前分类”。单期从点击识别历史卡片开始。跟踪目标请求返回的 PNG、图像对象、OpenLayers 绘制和可见画布的非透明像素，再等浏览器绘制。检查同一组范围、尺寸、坐标系、六个类别及对应结果编号。切回缓存时从点击图层开始，须有新的绘制时间戳，且未再请求该 PNG。首次加载指新页面发出渲染请求，未清空操作系统文件缓存。
- 对比请求为 EPSG:4528、1493 × 1600，单期历史按 EPSG:3857、577 × 620。完整范围与逐次耗时见下方证据。每次首屏上限为 2,000 毫秒。逐类将时长从小到大排序，取向上取整的第 0.95 × 样本数项，干扰组 P95 减空闲组 P95 须 ≤ 200 毫秒。小样本下 P95 可能等于最大值。以下为开发机两人对照，158 人验收由 #109 负责。

## 分类对比和单期识别历史

[并发、删除和恢复记录](../evidence/ticket-68/concurrency.json) 中，改动前同一对比历史两次点击到真实分类像素分别为 4,493.9 和 5,023.9 毫秒。初次探测因外部底图污染画布无法读像素，已与 #59 一致禁用外部瓦片后重新测量。

甲同时提交 2023→2024 和 2024→2025。两个矩阵计算重叠 88.459 秒，两次制图重叠 87.665 秒。矩阵计算中第三次提交 2024→2025。三次均成功，共用同一个 2024 年分类编号，第三次复用了第二次的对比结果。甲另开一页查看正在读取的同一份分类，矩阵和制图期间分别耗时 751.5 和 707.0 毫秒。

本机未找到与研究区相交的 2023 年原图。本轮用 2025 年整图的隔离副本构造 2023 年输入，在中心 128 × 128 窗口修改第一波段，并将对应分类副本的有效类别循环移一位，保留掩膜和网格。这样能让两对任务均进入大图计算。没有修改归档文件。这组证据只验证共享、并发与读图行为，不能作为真实三年地物变化的依据。

乙在同一套页面操作中测量，每格为中位数 / P95，单位毫秒。每组 3 次，18 次均成功，另有上述 2 次甲本人同文件读取。覆盖两任务同时运行的实际区间。联调时同机还有自动化回归，未将这些结果外推为独占机器的容量。

| 页面 | 空闲 | 同时算矩阵 | 矩阵增量 | 同时制图 | 制图增量 |
|---|---:|---:|---:|---:|---:|
| 对比历史的 2024 分类 | 997.9 / 1187.9 | 1077.4 / 1097.2 | −90.7 | 1077.1 / 1107.4 | −80.5 |
| 单期历史的 2025 分类 | 957.5 / 1077.2 | 1037.0 / 1041.8 | −35.4 | 1131.5 / 1141.3 | +64.1 |

## 单期矢量导出和面积统计

甲从识别历史导出 2024 年 GPKG，同账号另一会话请求同一成果的面积，乙在对比和单期历史中看自己的分类图。空闲、干扰两组均按相同顺序各重复 20 轮。每轮包含对比首次打开、同页切出再切回、单期首次打开。

最初的探测误把切换前的绘制时间戳当成缓存返回，等待超时后还有样本越过导出区间。修正测量脚本后，[隔离导出前的对照](../evidence/ticket-68/before-export-isolation.json) 中 120 次首屏均未超过 2 秒，但单期 P95 从 912.6 升至 1,257.1 毫秒，增量 344.5 毫秒，未通过。用同一分类图提取第一个多边形，每 20 毫秒唤醒一次主线程。线程内执行时最大唤醒间隔 12,806.85 毫秒，独立进程执行时为 20.82 毫秒。两次提取本身均耗时约 12.8 秒。单期矢量导出因此在原有并发限制内使用一个独立子进程，避免 Web 进程受多边形提取阻塞。

[独立进程复测的逐次时间线](../evidence/ticket-68/classification-read.json) 中 120 次均通过。60 次干扰采样都在导出期间打开。面积实际扫描与导出重叠 4.744 秒，其中 4 个渲染请求同时与两者重叠。导出文件下载和面积计算均成功。乙在导出开始后首次请求历史列表，等待首字节 17.3 毫秒，从导航到可点击 266 毫秒。该项单独记录，不计入点击后的首屏耗时。

| 样本 | 空闲中位数 / P95 / 最大值（毫秒） | 干扰中位数 / P95 / 最大值（毫秒） | P95 增量（毫秒） |
|---|---:|---:|---:|
| 对比首次打开 | 977.8 / 1217.3 / 1299.7 | 987.8 / 1043.7 / 1216.2 | −173.6 |
| 对比同页缓存 | 37.5 / 42.9 / 67.9 | 35.1 / 41.5 / 42.6 | −1.4 |
| 单期首次打开 | 962.2 / 1022.8 / 1093.3 | 947.0 / 972.0 / 976.6 | −50.8 |

两组同机运行时还有 GPU 回归。负增量仅表示这一轮干扰组 P95 较低，不能据此断言导出会加速读图。

## 权限、完整性和交互

- 对比页面在选择分类图后独立加载该图，图例和转移主图不再挡住看图。图例返回前不显示“没有变化”。单期历史先定位有效范围，再请求分类图。切换时只接受当前会话、成果与显示参数匹配的响应。
- 在隔离库中，甲读取乙的独立样例返回 404。乙开始渲染后，通过删除预览和确认接口删除该记录。已有读者收到 200，PNG 与独立重建同一输入和网格后的 SHA256 一致。删除后再请求返回 404。Windows 本机和 Linux 离线容器均执行了独立进程的读写互斥测试。发布、重绑定、清理和面积写回另有回归覆盖。
- 临时移开隔离副本的有效掩膜，真实页面显示分类图不可用，另一时期仍可查看。恢复文件后点击重试成功。快速切换前后期，最后一张图对应所选的后期结果。账号会话销毁和同一成果不同类别的迟到响应另由前端自动测试覆盖。
- [同网格像素与资源对照](../evidence/ticket-68/render.json) 按原算法和本轮算法解码比较。原生网格、异网格、跨坐标系、部分重叠、类别筛选及实际浏览器范围共 9 个场景，另有 3 轮双图并发。类别颜色和透明度逐像素差异均为 0。保留原 GDAL 最近邻和重投影分块，按文件启用最多 8 路瓦片解压，复用进程内 128 MiB GDAL 块缓存。双图渲染独立进程峰值工作集由 2,134 MiB 降至 285 MiB，缓存上限只约束 GDAL 块缓存。已发布栅格的内容和格式、数据库结构及模型算法不变。

## 检查与复测

- 前端在图例修复后以及 CSS 整理后分别运行 `npm run check`，各 550 项通过，无跳过，类型检查、Oxlint、ESLint 和构建通过。Vite 提示部分产物超过 500 kB。排版提交 `80ee614` 和 `fffe9c7` 涉及分类对比公共组件与 20 个页面或子组件。以 PostCSS 核对选择器、声明、优先级、注释和顺序，样式块以外的代码保持一致。
- 后端使用无 Torch 的 Web 环境、隔离 PostgreSQL/PostGIS、Docker 和 RTX 5060 Ti，核对四份正式模型包的归档 SHA256，开启 `RUN_CONTAINER_INTEGRATION=1`。运行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`，1,246 项通过，包含全部 53 项正式模型包和真实 GPU 检查。补充旧入口和导出隔离用例后以相同环境对 `tests/identification tests/inference/test_inference_worker.py tests/benchmark` 重跑，241 项通过。按[完整用例名与参数](../evidence/ticket-68/test-coverage.json)去掉被替代的两个旧参数名，最终收集的 1,249 项均有通过记录。隔离库已清理，Docker 仅剩原有的数据库容器。
- 末次平台判断修改后，Windows 和离线 Linux 容器分别通过了 2 项文件锁测试，锁模块通过 Windows 与 Linux 目标的 mypy 检查。对 13 个变更的生产文件执行 `mypy --explicit-package-bases --follow-imports=silent --ignore-missing-imports` 仍报 7 项。与起点同一命令逐条核对，均为既有的 SQLAlchemy、Geod 与颜色元组类型问题。此次没有扩大范围处理。
- 删除用例覆盖实际 HTTP 请求，未对真实大图在线替换做浏览器验收。开发机对照不替代 #109 的 158 人验收。

复测导出场景时，先在前端构建 `dist`，按 [#59 整图说明](ticket-59-imagery.md) 准备相同的 `originals`、`classification_dirs`、`pair_evidence`、`frontend`、回环端口 `port` 和新的 `output`。在 JSON 顶层设 `"classification_reads": 20`，不设置 `report_group`。由 `A2_IMAGERY_CONFIG` 指向该文件，按需以 `A1_PLAYWRIGHT` 指向本地 Playwright 入口。在无 Torch 的后端环境运行以下命令，保留 `classification-read.json` 和 `server.jsonl`。

```powershell
python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/benchmark/imagery_browser.py -q -s
```

---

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

在模型库运行[模型专项测试](agents/model-artifacts.md)，检查适配器、依赖和构包入口。后端仓库执行包解析回归：

```powershell
python -m pytest tests/model/test_model_packages.py -q -ra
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

使用模型库的 `公共工具/scripts/verify_efficientvim_parity.py`，传入原始独立训练包目录（`--training-root`）、归档 ZIP（`--package`）和 VOC2025 的非均匀影像 `01575.jpg`（`--tile`）。参考输出来自 checkpoint 内的 MMSeg 配置和原始推理代码。打包适配器使用同一权重和同一张 512 × 512 RGB 图。判据为六类概率的最大绝对误差不超过 `1e-5`，且逐像素分类完全相同。

| EfficientViM 版本 | 最大概率绝对误差 | 分类不同的像素 / 总像素 |
|---|---:|---:|
| 1.0.1 | 0.4572 | 12,256 / 262,144 |
| 1.0.2，恢复解码头中间的双线性上采样 | 5.72 × 10⁻⁶ | 0 / 262,144 |

2026-12-01 02:48:25，用户在地物识别历史详情中确认，“2024裁剪的影像”（影像 ID 40）使用 EfficientViM 生产版本 1.0.2（模型 ID 23，版本 ID 31）完成识别。详情记录的镜像摘要与上述 GPU 验证一致，推理流水线为 `rs-runner/v1`，分类方案为 `land-cover-6/v1`。分类图可读取，面积已保存。四个模型的地物识别业务验收完成。

### 生产配置预检

2026-12-01 从 PostgreSQL 只读查询 15 个生产版本，#68 四个模型均通过两份实际配置的匹配。另有 HANet 和 Changer 在当时的推理配置中缺少 `opencd110-torch271-cu128`。在临时配置副本补入构建配置中已有的这条批准记录后，15 个版本均通过。当时实际使用的推理配置仍待补齐。

#42 的正式推理配置已包含该批准项。当前预检命令和启动参数见 [#74 业务环境交付前检查](ticket-74-acceptance.md#在业务环境做交付前检查)。

## 手动验收

1. 配置共用的数据库和模型资产目录，核对构建与推理 Worker 各自使用的配置均批准目标版本的依赖与镜像。启动后端、两个 Worker 和前端。
2. 以管理员登录模型库，分别上传四个归档 ZIP，目录名称填写 `WSSNet_Tiny`、`EMCAD`、`SelfReg-UNet` 和 `EfficientViM`。
3. 等待 Worker 分别完成构建和基础验证。四个版本应独立显示技术可用状态，确认一个版本失败时其他版本仍可继续验证。
4. 查看版本诊断，将版本与对应 ZIP 的 manifest 核对。确认 `model_type=land-cover`、`inputs=1`、`output.contract=land-cover-6/v1`、`overlap=128`，并核对输出尺寸、CRS、transform、有效像素和 `nodata=255`。
5. 打开地物识别页面，确认四个模型都出现在模型选择器。分别选择每个模型执行一次识别，确认任务完成、分类图和六类面积结果正常保存。
6. 打开结果历史，确认每条结果记录了正确的模型名称和版本。检查输出 GeoTIFF 的 CRS、transform、尺寸与输入一致。
7. 以普通用户登录，确认可以使用已发布的业务模型，不能查看构建日志、内部路径和权重哈希，也不能上传、重试、下线或下载模型资产。
8. 收尾执行 Worker 的恢复和清理命令，确认容器、临时任务目录和上传临时文件已清理。
