# #67（F1）跨进程通知、模型验证与个人消息中心

以 [#67 v0.4](https://github.com/arthuryin1314/change_detection/issues/67) 及 [#57 第 12 项](https://github.com/arthuryin1314/change_detection/issues/57) 为验收依据。开发基线为前端 `9fe37b9`、后端 `d1f6e1fd`。本文后部保留同号 SAM_RS 模型接入的旧记录。

## 版本与检查

| 仓库 | 实现与复核 | 验证 |
| --- | --- | --- |
| 前端 | `cf3d154`、`45dde124` | `npm run check` 最终执行 546 项，全部通过，无跳过。类型检查、oxlint、ESLint 和生产构建通过。Vite 提示主文件超过 500 kB。 |
| 后端 | `954ca643`、`f56885ca`、`ad6fdfaf`、`07053e3e`、`b3d68b72` | 18 个改动的生产文件通过 mypy。下述各批按完整用例名及参数核对，最终 1,240 项均有通过记录。 |

在无 Torch 的 Web 环境中设置四个正式包的路径及 GPU 构建目录，核对归档 SHA256 后启用 `RUN_CONTAINER_INTEGRATION=1`。使用本机 RTX 5060 Ti、Docker 和一次性 PostgreSQL/PostGIS 库。

1. `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v` 首轮 1,236 项通过、1 项失败。模型目录测试夹具预先把普通用户设为管理员，导致旧库迁移的角色检查失败。恢复原始建表，仅为上传测试显式授权，保留原断言。目录、上传和 Worker 的 74 项定向回归通过。
2. 审查后增加三条跨页并发用例。通知专项 12 项通过。修正共享夹具后用相同配置执行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests/model tests/notification -v`，221 项通过，其中包括原失败项及全部新增测试。
3. 各轮结果按最终收集清单逐项匹配，无遗漏、无跳过。正式包检查 4 项、模型 Worker 容器 21 项、外部模型容器 8 项、推理容器 16 项、独立 Worker 正式包 4 项，合计 53 项。保留既有依赖弃用及重复文件名样例提示。核实全量、通知、性能复验和模型复验的隔离库已移除，联调端口、验证及推理容器无残留。[正式包与 GPU 清单](../evidence/ticket-67/f1/formal-and-gpu.txt) · [通知用例清单](../evidence/ticket-67/f1/notifications.txt)

## 受理、终态和恢复

Web、推理 Worker 和模型 Worker 共用 [通知服务入口](../services/notifications/operations.py)。调用方先在业务事务内锁定并校验发起账号，调用 `register_operation(db, operation_type=..., initiator_id=...)`，把返回的独立操作编号存入业务受理证据。Web 提交受理时一并提交登记。处理完成时，模型 Worker、推理 Worker 或 Web 在实际业务终态事务内调用 `finish_operation(db, operation_type=..., operation_id=..., outcome=..., title=..., reason=..., target_id=...)`。终态和消息同事务提交。五种终态为 `success`、`failed`、`partial`、`cancelled`、`stopped`。本票实际接入模型上传、追加和重验。其他业务的受理证据、终态调用和目标页面由各业务工单接入，F4（#108）逐笔复验。

| 情形 | 业务入口及核对方法 |
| --- | --- |
| 模型上传及追加 | 两种请求均提交 `POST /api/models/upload`。追加带 `model_id`，每个通过受理的包生成自己的验证操作编号。 |
| 同版重验 | `POST /api/models/{model_id}/versions/{version_id}/retry` 登记此次重验的管理员。Worker 将此次实际构建尝试与受理操作对应。版本仍使用原资产。 |
| 重复回写与重启 | 使用同类型和编号重放终态，只有首次写入产生消息。旧消息文案保留当时的结果。 |
| 有效操作缺登记 | Worker 按尝试对应的 `model_validation_operations` 核实原操作编号和发起账号，再按实际验证结果补登记和终态。日志含操作类型和编号，可从隔离库受理记录对账。旧版没有发起证据的待处理模型、已注销账号的操作可继续验证。 |
| 注销和删除 | 注销清理该账号的登记、消息和提醒游标，共享模型验证继续。模型删除解除消息与版本的关联，文字快照保留。 |

## 个人消息接口与阅读流程

所有接口都使用当前登录账号。打开消息时核对当前角色和对象，返回可查看、已删除、失权或已过期。只有可查看时提供模型和版本 ID。失权消息的受限标题、结果和原因不返回，授权检查随每次请求更新。

| 接口 | 使用方式 |
| --- | --- |
| `GET /api/notifications/unread` | 返回 `unread_count`、本账号最新可列消息的 `latest_id`、当前可查看的 `allowed_types`。已登录的可见页面在上次刷新结束 5 秒后再查，隐藏或断网停止刷新，回来立即查。 |
| `GET /api/notifications?limit=20&before_id=...` | 由新到旧分页。默认 20 条，最大 100 条，可以用 `next_before_id` 继续查。 |
| `POST /api/notifications/reminders` | `{"mode":"offline"}` 汇总新到结果，`{"mode":"online"}` 最多领取 20 个实时提醒。服务端共同维护同账号游标，领取不改变未读。 |
| `POST /api/notifications/{id}/open` | 更新首次已读时间，返回消息快照、目标状态和未读计数。对旧失败的消息可按当前权限进入原版本。 |
| `POST /api/notifications/{id}/read`、`POST /api/notifications/read-all` | 单条或全部标为已读。全部已读返回本次处理的上限 `read_through_id`，后续新消息仍未读。首次已读起保留 30 天，重复打开和标记不延长。 |
| `GET /api/notifications/read`、`DELETE /api/notifications/read?before=...` | 先取 `count` 和确认边界 `before`，取消时无需提交，确认只清当时已读且仍在保留期的消息。 |

## 数据结构和隔离复跑

在后端仓库根目录使用项目的无 Torch Web 环境运行。脚本创建并清理随机命名 PostgreSQL/PostGIS 验收库。每个用例独立创建模式，使用真实认证、业务接口、模型 Worker 和 PostgreSQL 事务。模型容器准备和验证返回由受控运行环境提供。

```powershell
python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/notification/test_integration_postgres.py -q -s
```

在修改前，甲上传失败、乙原包重验成功和 Worker 重启已能走完，第一次查询个人消息返回 HTTP 404，定向红测退出 1。迁移复跑从基线的当前版本、停用版本和旧验证尝试起步，验证 025 正向执行、重复执行、回退和重放保留旧模型状态、生产指针、尝试和不可变约束。回退会移除本票通知数据，保留数据需要先备份。 [迁移记录](../evidence/ticket-67/f1/migration.json)

### 定向验收结果

7 项 PostgreSQL 用例全部通过，Web 启停、迁移和隔离库清理通过。测试保留既有依赖的弃用提示。

| 验收情形 | 实际结果 |
| --- | --- |
| 同版初次验证及重验 | 甲上传失败、乙按原资产重验成功、丙仅查询。三人的消息分别为 1、1、0 条。重复失败回写、恢复和多次查询均未增加消息。乙的成功提示尚未启用。打开甲的旧失败消息定位同一版本。 |
| 删除及注销 | 删除模型后快照仍可见且目标状态为已删除。甲在追加版本的验证期间注销，其登记清除，旧登录失效，该版本和乙排队的版本均完成验证，乙只收到自己的结果。 |
| 缺登记恢复 | 移除甲已受理操作的通知登记，Worker 日志保留独立操作编号，根据实际成功结果补回甲的登记和一条通知。重复恢复和查询未增加消息。 |
| 离线和多页 | 16 条构造结果中，成功 10、失败 2、部分完成 1、已取消 2、已停止 1。两个页面同时领取仅一页取得汇总，重登领取为 0，下一条只计新增。领取和查询未把消息改为已读。 |
| 阅读及留存 | 构造 90 天前未读仍可见。已读 29 天可见，重复阅读保留原时间。已读超过 30 天不再列出，直接打开返回 404。清空预览无写入、确认只清当时已读，预览后才读的消息保留。 |
| 当前权限 | 使用隔离数据模拟角色变化和目标过期。失权后列表、详情和离线汇总均遮蔽受限内容。跨账号打开或标记返回 404，过期目标无可跳转 ID。 |

Chrome 三个独立账号连接隔离 Web 与实际模型 Worker，验证了同版甲失败、乙重验成功、丙只查看，以及追加版本成功和旧消息定位。用构造样本验证跨页提醒叠加、关闭、滚动、清空预览取消及确认；重登时五类共 16 条只汇总一次，下次只统计新增。另在独立推理 Worker 进程运行一次空队列，然后用共用接口写入构造的模型验证终态。再次用同操作编号写冲突结果返回 `false`，页面仅显示首次结果。推理业务自动通知及真实跳转由相应工单接入并由 F4（#108）复验。 [浏览器联调](../evidence/ticket-67/f1/live/browser.json) [独立进程记录](../evidence/ticket-67/f1/live/worker.txt)

### 浏览器操作与计时

Chrome 159.0.8154.113 在本机通过生产构建访问隔离后端。甲从模型仓库上传受控包后切到数据管理页。测试在隔离资产目录中临时移开一份权重文件触发真实失败，恢复文件后乙重新验证原版本。甲从失败通知进入同一版本，页面显示当前验证通过、尚未启用。追加版本成功后模型目录随通知刷新。组件测试另外核对了筛选和分页保持。

使用 8 条构造消息验证通知区。在 1540 × 990 的窗口内，通知区宽 380、高 592 像素。关闭中间一条后剩余卡片按原序补位，轮询和切页后仍保留，未读数不变。点击底部提示和滚轮均可查看下方消息。[失败提醒](../evidence/ticket-67/f1/live/first.png) · [叠加与限高](../evidence/ticket-67/f1/live/stack.png) · [全部消息](../evidence/ticket-67/f1/live/all.png) · [离线汇总](../evidence/ticket-67/f1/live/offline.png)

另补入构造消息使账号总数达到 100 条。按实际页面每页 20 条，计时从 Playwright 发起点击到目标行可见、可点击并经过两次动画帧回调。最近 5 条用时 56.3 毫秒，全部消息首屏用时 36.8 毫秒。继续加载至 40、60、80、100 条分别用时 835.1、55.6、53.6、48.1 毫秒。审查修正后再走一遍三账号流程，按相同顺序用时 58.9、36.7、826.0、55.8、55.1、37.3 毫秒。两轮每一步均在 1 秒内。该记录用于核对页面操作，不能据此推算多用户的 P95。[最终联调记录](../evidence/ticket-67/f1/live/final.json)

### 审查后的回归

- **消息阅读**。在真实 PostgreSQL 的两条连接中，让打开消息、单条标读、全部标读分别停在更新完成但提交前。修正前另一页能预览 0 条而实际清除 1 条。修正后，同账号的读取、清空预览和确认按账号加锁，三例均预览 1 条、清除 1 条。另用延迟到达的回执验证新消息不会被先前的全部已读覆盖，旧提醒也不会因返回较晚而再次弹出。
- **模型定位**。首次从消息打开模型仓库时，版本信息可能先于目录权限返回。修正前真实页面出现“暂时无法确认失败原因”，修正后可查看超时原因和重新验证按钮。此项在隔离库中用受理的测试包和构造的超时结果验证。[失败版本](../evidence/ticket-67/f1/live/failure-target.png)
- **重连与权限**。保持空列表打开，断网期间新增一条，重连后列表直接显示。撤销管理员权限后，旧提醒与缓存不再显示模型信息，详情提示无权查看。[撤权截图](../evidence/ticket-67/f1/live/revoked.png) · [Chrome 复验记录](../evidence/ticket-67/f1/live/review.json)

### 两账号接口性能复验

未读查询增加可见类型后，用同一套整图夹具、两名独立账号及新的隔离库再次执行，采集和复核均退出 0。沿用下面的预热、客户端及服务端计时范围。生成的新 PDF 为 16,817,383 字节，耗时 8.254 秒。重载 60 次查询全部在 7.787 秒读图到排版窗口内到达。两侧各 52 个资源样本，发压端及主机未饱和，服务端仍有单核高负载标记。

| 接口 | 正常 / 重载样本 | 含鉴权 SQL | 正常 P95 ms | 重载 P95 ms | P95 增量 ms | 两组最慢 ms | 服务端正常 / 重载 P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 未读 | 20 / 20 | 2 | 6.446 | 11.165 | 4.720 | 63.214 | 5.430 / 7.144 |
| 20 条 | 20 / 20 | 2 | 5.097 | 6.532 | 1.435 | 8.277 | 4.453 / 5.150 |
| 100 条 | 20 / 20 | 2 | 6.294 | 7.094 | 0.801 | 60.384 | 5.523 / 6.294 |

最慢的是重载时第 17 次未读查询，客户端用时 63.214 毫秒，其中服务端记录 5.985 毫秒。未对剩余时间作归因。增量按未取整的原始样本计算，全部低于 200 毫秒，每次查询均低于 1 秒。[最终客户端数据](../evidence/ticket-67/f1/performance-final/measurements.json) · [最终服务端记录](../evidence/ticket-67/f1/performance-final/server.jsonl) · [最终复核](../evidence/ticket-67/f1/performance-final/assessment.json)

### 首轮对照与判据核对

用空闲时同一份数据作对照。甲调用既有分类报告入口，以 #59 的 2024／2025 两期完整原图及对应分类成果实际生成新 PDF。乙登录独立账号，对同一批 100 条构造消息重复读取，其中每条消息指向不同模型版本。先预热 HTTP 客户端及数据库连接池，随后在同一个 Node 客户端计时。计时从调用 `fetch` 到收到并解析 JSON，使用本机回环链路。连接池有机会复用连接，证据未逐条记录套接字编号。服务器按同一请求编号另记接收至发送完响应的时间。两组各类各 20 条，全部取得正确状态码及条数。重载 60 条均在后端真实读图和排版窗口内到达。PDF 返回 200，含 16,817,374 字节，文件签名为 `%PDF`，耗时 8.378 秒。读图到排版结束用时 7.893 秒。

| 接口 | 正常 / 重载样本 | 含鉴权 SQL | 正常 P95 ms | 重载 P95 ms | P95 增量 ms | 两组最慢 ms | 服务端正常 / 重载 P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 未读 | 20 / 20 | 2 | 6.016 | 6.341 | 0.325 | 51.859 | 4.954 / 5.534 |
| 20 条 | 20 / 20 | 2 | 4.936 | 5.399 | 0.463 | 5.569 | 4.303 / 4.494 |
| 100 条 | 20 / 20 | 2 | 6.405 | 6.563 | 0.158 | 59.914 | 5.757 / 5.661 |

三类接口均满足单次 ≤ 1 秒、重载 P95 增量 ≤ 200 毫秒，列表 SQL 数量没有随条数增加。P95 按 #58 最近秩计算。最慢条目出现在正常组的 100 条列表，该请求的大部分时间位于服务端记录的 59.16 毫秒内。浏览器操作计时另见上节。

发压端及同机主机均未触发 #58 的饱和判据。两侧各 52 份资源样本，主机 CPU 峰值 43.4%，可用内存最低 21.55 GiB，发压端进程树峰值为单核口径下的 39.0%。服务进程树峰值为 117.1%，读图及排版窗口触发 `process_cpu`。原采集脚本把服务进程的正常业务负载也写成失败条件，退出 1。按 #57 第 8 条及 #59 的已用规则重放同一份原始数据，核对两侧采样齐全、主机和发压端状态，并单列服务端 CPU 标记，复核退出 0。计时范围为两账号 HTTP，158 人混合办公由 G4（#109）验收。 [判定口径](ticket-59-acceptance.md#158-人开关试验) [原始客户端数据](../evidence/ticket-67/f1/performance/measurements.json) [服务器日志](../evidence/ticket-67/f1/performance/server.jsonl) [复核结果](../evidence/ticket-67/f1/performance/assessment.json)

用 #59 浏览器整图夹具提供 `originals`、`classification_dirs`、`pair_evidence` 和 `resource_python`。采集和只读重放分别运行以下命令。每次新采集使用新的输出路径。 [整图夹具准备](ticket-59-imagery.md)

```powershell
$env:TICKET67_PDF_FIXTURE = (Resolve-Path .tmp/issue59/imagery/browser-formal-config.json).Path
$env:TICKET67_LATENCY_OUTPUT = ".tmp/ticket67-latency-$([guid]::NewGuid().ToString('N'))"
python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/benchmark/notification_latency.py -q -s
python -X utf8 -m tests.benchmark.notification_latency evidence/ticket-67/f1/performance
```

---

# #67 SAM_RS 接入与验收

## 交付内容

SAM_RS 作为独立的 `land-cover` 模型包接入统一单输入运行契约。适配器只负责 CUDA 模型加载、权重校验后的前向推理和六类概率输出；GeoTIFF 读取、分块、`overlap=128` 融合、无效像素传播和分类掩膜写出仍由 `rs_runner` 负责。

当前实现保留 CUDA 不可用时的明确失败路径：版本进入 `VALIDATION_FAILED`，记录结构化原因，且不会影响其他模型版本。

## 产物与哈希

- 归档 ZIP：`E:/change_detection/模型库/地物识别模型库/地物识别模型库/5. SAM_RS/SAM_RS/sam-rs-1.0.0.zip`
- 权重 SHA256：`2860d0fb9a288590df023ec76f51578ba7a83f030ea0296b870a3872f284b68c`
- `package_sha256`：`f500bc9dedd2d66361982fd0023ffaa76a8528359e6bc9d21ca35205f92afa0e`
- ZIP 文件 SHA256：`903a9801be07628ce2ea119a38ece95a42520cb95600ea8954fb997c0c54a83c`
- `dependency_sha256`：`1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24`

## 自动验证

在模型库运行 [SAM_RS 专项测试](agents/model-artifacts.md)。在后端仓库执行平台回归：

```powershell
python -m pytest tests/inference/test_rs_runner.py tests/model/test_model_worker_profiles.py -q -ra
```

在前端仓库执行：

```powershell
npm run test:model-catalog
npm run type-check
npm run build
```

前端模型目录和识别选择器使用服务端 `land-cover` 契约动态加载，本票不增加固定模型枚举。

## 手动验收

1. 使用批准的 `torch271-cu128` GPU 运行环境、同一 `DATABASE_URL`、`MODEL_ASSET_DIR` 和 `model_worker/runtime-profiles.example.json`，启动后端、构建 Worker、推理 Worker 和前端 Vite。
2. 以管理员进入模型库，上传归档的 `sam-rs-1.0.0.zip`，模型名称填写 `SAM_RS`。
3. 若验证通过，确认版本显示“技术可用／当前生产版本”，诊断中包含 `model_type=land-cover`、`version=1.0.0`、`inputs=1`、`output.contract=land-cover-6/v1`、`overlap=128`，并确认 CRS、transform、尺寸和有效像素结果存在。
4. 在地物识别页选择 `SAM_RS` 执行一次识别，确认任务完成、结果历史记录模型名称/版本、六类面积和分类图；输出 GeoTIFF 的 CRS、transform、尺寸与输入一致，nodata 为 `255`。
5. 若验证失败，确认模型库显示“验证失败/暂不兼容”，诊断中有结构化失败码和原因；随后确认其他已有地物模型仍可用、生产版本不变。
6. 以普通用户登录，确认只能查看公开目录，不能看到日志、内部路径、哈希，也不能上传、重试、下线或下载模型资产。
7. 收尾运行 Worker 的 `--recover-only` 及既有 `tests/acceptance/model_worker_acceptance.py ... stop/check`，确认容器、临时任务目录和上传临时文件已清理。

真实 GPU、Docker、PostgreSQL 和登录态页面验收依赖本机批准环境；缺少这些环境时，不能将跳过项报告为完整通过。
