# 前端 #95 · 核对和修复二值检测受损成果

[工单 #95](https://github.com/arthuryin1314/change_detection/issues/95) 属于[父项 #57](https://github.com/arthuryin1314/change_detection/issues/57)。沿用 [#62 的损坏样例](ticket-62-acceptance.md)和 [#85 的成功历史保护](ticket-85-acceptance.md)。同号的后端找回密码记录见 [ticket-95-acceptance.md](ticket-95-acceptance.md)。

## 版本与职责

两仓分支均为 `feature/95-binary-result-repair`。

| 仓库 | 集成起点 | 功能提交 |
| --- | --- | --- |
| 前端 | `3534010` | `22b21e2`、`17f8c51`、`e53e6e1`、`25b1b6e` |
| 后端 | `69de0bcd` | `1005cf19`、`48b52f13`、`c29af280`、`66d3db8d` |

检测页和变化历史共用二值详情，修复面板负责确认和说明，组合式函数按账号、任务和请求编号跟进受理结果。任务中心只跳回本人仍可访问的历史。删除页通过变化历史提供的提示显示将停止的修复数。

后端在 `binary_change` 下组织核对、受理和修复文件校验。独立的修复记录和个人任务使用原推理队列，原成功作业不改为执行中。修复不使用 #85 的失败重试。本人确认后核实原始影像、掩膜、前后顺序、版本、阈值和资产。先暂存文件，再核对全部字节的 SHA256、网格、有效像素与已知统计，发布前复查原历史、作业归属和文件状态。只有受损栅格可被替换。

## 接口与迁移

下表中的结果路径为 `/api/binary-change-tasks/{task_id}/result`。

| 入口 | 行为 |
| --- | --- |
| GET 结果路径 | 返回原统计、栅格状态、原版本情况、修复条件及最近一次修复。查看不启动推理。 |
| POST 结果路径下的 `/check` | 重新核对。确认缺损后，优先查找本人同源且摘要一致的已保存副本。内部恢复不另发消息。 |
| POST 结果路径下的 `/repairs` | 接收 `request_id`。处理中返回 202，终态回放返回 200。相同请求和在途重复操作只关联一次修复。 |
| GET 结果路径下的 `/repairs/requests/{request_id}` | 查受理凭据。原历史仍归本人且查不到请求时，允许同编号手动补交。已删除的已知凭据返回 410。 |
| POST `/api/change-results/history/delete-preview` 和 `delete-confirm` | 预览列出将停止的修复数和能确认存在的栅格数。新增修复、更换修复或补回成果导致范围扩大时返回 409，用户重新核对并再次确认。 |

后端需要 [047 迁移](../migrations/047_binary_result_repairs.sql)。在独立 PostGIS 库从 046 升级、重复升级、使用前回退再升级，旧历史和原作业均保持不变。在途任务能关联读取，已有修复记录时[回退脚本](../migrations/rollback/047_binary_result_repairs.sql)拒绝删除数据。[迁移结果](../evidence/ticket-95-binary-repair/migration.json)。未改本地业务库。

## 真实前后端联调

2026-12-31，以无头 Chrome 访问 Vite 生产构建，连接真实 FastAPI、一次性 PostgreSQL/PostGIS、真实登录和独立的测试影像目录。使用两名临时用户，第二名有管理权限。正式推理镜像通过 Docker 在 RTX 5060 Ti 执行，使用两期研究区影像的 256 × 256 裁片，坐标系 EPSG:4528。借助验收进程控制队列领取、进程退出和故障文件，页面请求不使用伪造响应。

[三模型作业、消息与比对记录](../evidence/ticket-95-binary-repair/trio.json)。每个模型均从页面提交，在历史页下载原件，模拟丢失或损坏，确认修复后重新下载。三份 GeoTIFF 各 66,006 字节。浏览器对下载前后的完整文件逐字节比较，服务端由原成果存档的摘要、空间范围及统计判定。三条原历史的编号、完成时间和统计均保留。

| 模型 | 变化像素 | 下载字节 | 证据 |
| --- | ---: | --- | --- |
| LCD-Net 1.1.0 | 230 | 一致 | [排队中可查原统计](../evidence/ticket-95-binary-repair/LCD-Net-queued.png) |
| HANet 1.1.0 | 139 | 一致 | [文件损坏](../evidence/ticket-95-binary-repair/HANet-corrupt.png) |
| Changer 1.1.0 | 0 | 一致 | [零变化修复完成](../evidence/ticket-95-binary-repair/Changer-restored.png) |

| 场景 | 结果与证据 |
| --- | --- |
| 临时占用、同源副本 | [独占文件](../evidence/ticket-95-binary-repair/occupied.png)时不提供重推，解锁即可读取。另构造本人同源副本，[重新检查后恢复](../evidence/ticket-95-binary-repair/copy.json)，没有新增作业和消息。 |
| 版本、重放、权限 | 原版停用后拒绝重推，恢复原版后成功。另一管理员账号无法修复或打开本人消息。多次请求得到同一修复编号，原成功消息仍在。[接口与结果](../evidence/ticket-95-binary-repair/repair.json) · [停用提示](../evidence/ticket-95-binary-repair/offline.png) · [消息中心](../evidence/ticket-95-binary-repair/messages.png) |
| 断网 | 确认提交时断网，联网后先核对受理情况，[手动补交](../evidence/ticket-95-binary-repair/resubmit.png)沿用同一请求编号。[受理记录](../evidence/ticket-95-binary-repair/offline.json) |
| 栅格内容相同、文件字节不同 | 给原 TIFF 增加标签，形成另一种字节表示，记录对应摘要后再模拟丢失。重推的空间与统计一致，但字节摘要不同，保留原记录且只发一条失败消息。[比较结果](../evidence/ticket-95-binary-repair/fail.json) · [失败详情](../evidence/ticket-95-binary-repair/mismatch.png) |
| 原有矢量 | 在固定原成果后导出 GeoPackage。缺图前、缺图时及重推不一致后均下载同一份 98,304 字节文件。[三次下载摘要](../evidence/ticket-95-binary-repair/vector.json) · [失败后仍可下载](../evidence/ticket-95-binary-repair/vector-after-failure.png) |
| 保持所选格式 | 在同一页选择 Shapefile，重新检查和修复失败后[仍选中该格式](../evidence/ticket-95-binary-repair/shape-after-failure.png)。[三次下载的 ZIP](../evidence/ticket-95-binary-repair/shape.json)均为 1,796 字节，内容一致。 |
| 运行中重启 | 强制中断隔离服务与 Worker 进程，再启动并恢复原作业。没有重复受理或多发消息。[作业序列](../evidence/ticket-95-binary-repair/restart.json) · [运行中](../evidence/ticket-95-binary-repair/LCD-Net-running.png) · [重启后](../evidence/ticket-95-binary-repair/after-restart.png) |
| 删除与修复并发 | [两个页面的操作序列](../evidence/ticket-95-binary-repair/stale.json)显示旧预览被拒绝，重新核对提示[将停止 1 项修复](../evidence/ticket-95-binary-repair/impact.png)。取消后继续，确认后停止。[运行中删除](../evidence/ticket-95-binary-repair/delete.json)后文件未挂回，消息重查返回已删除。 |
| 删除与副本恢复并发 | 一个页面预览删除，另一页[核实并恢复副本](../evidence/ticket-95-binary-repair/copyrace.json)。没有新增修复作业，[旧确认仍返回 409](../evidence/ticket-95-binary-repair/after-copy.png)。重新预览显示[将删除 1 个栅格](../evidence/ticket-95-binary-repair/copy-impact.png)，取消后原图可读。 |

## 审查与复验

- 修复和注销使用同一账号锁。在隔离 PostgreSQL 上分别让两个请求先获取该锁。修复先受理时注销返回 409，注销先完成时修复返回 404。浏览器也验证了修复在途时注销被拒绝。另一账号查自己的历史成功，无法通过原用户的编号读取或修复。
- 删除确认在锁内复查修复记录和文件。用例覆盖待停止任务数量相同但任务已更换、缺失和损坏件由副本补回、部分历史已被另一页删除。升级前的预览令牌不含文件信息，文件身份核对从新预览生效。
- 栅格发布前再核对暂存件和目标文件。Worker 测试覆盖已完成文件替换但作业尚未提交时重启、暂存后历史被删除，以及面积相同但有效范围不同的候选文件。
- [受理与删除测试](../tests/binary_change/test_binary_repairs.py)和 [Worker 测试](../tests/inference/test_binary_repair.py)可在后端隔离验收环境复跑。前端测试覆盖断网核对、修复进度、删除影响变化和矢量格式保留。

## 检查与边界

- 前端 `npm run check` 通过 743 项测试，类型检查、Oxlint、ESLint 和生产构建通过。Vite 提示部分分块超过 500 kB。
- 后端变更 Python 文件通过 Ruff，29 个业务源文件定向 mypy 检查通过。用无 Torch 的 Web 环境执行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`，设置 `RUN_CONTAINER_INTEGRATION=1`，核对归档 SHA256 并启用正式模型包和真实 GPU。首轮 1,706 项通过、1 项失败。通知权限用例的普通用户类型清单漏列 `binary_repair`。补齐清单后，通知目录 24 项全部通过，保留了降权和过期断言。
- 首轮启动后新增 22 项测试。使用同一验收入口补测二值检测、修复 Worker、历史、注销、任务和通知相关用例，251 项通过，覆盖全部新增项。两次最终收集的用例名称及参数一致。[按用例核对结果](../evidence/ticket-95-binary-repair/checks.json)记录了首轮、补测和通知复验。最终清单 1,729 项全部有通过记录，含正式模型包与真实 GPU 基线 53 项。未在最后一次修正后重跑整套。三个验收库和浏览器联调临时库均清理通过。

正式 Worker 只读预检核对了本机两个启动配置，推理超时 3600 秒，14 个当前生产版本均通过。实际提交、故障注入和下载使用隔离环境。本机业务库页面、整图重推及生产部署未验。旧矢量与 PDF 成品在 #97、#98 各自接入相应成品流程时仍要复验。本次不评价模型精度。
