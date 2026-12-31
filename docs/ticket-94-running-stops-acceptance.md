# 前端 #94 停止运行任务并确认资源释放

[工单 #94](https://github.com/arthuryin1314/change_detection/issues/94) 属于 [#57](https://github.com/arthuryin1314/change_detection/issues/57)。本次在两仓的 `feature/94-stop-running-tasks` 验收，沿用 [#91 取消排队](ticket-91-queued-cancellation-acceptance.md) 和 [#93 停止制图](ticket-93-acceptance.md)。保留原业务页、“我的任务”和原有 Worker 分工。

| 仓库 | 集成基线 | 代码提交 |
| --- | --- | --- |
| 前端 | `ba8ffa1f1c73723d71227d6ff74e82dd6c847cf1` | `1b2e5f2`、`3534010` |
| 后端 | `1fee2a2c5e4d98215466e7b8ab64ff9c9a92ff04` | `dff7b30a`、`a06fac82`、`19112dc4`、`36e7acfa`、`c1ef178a`、`625c57ca`、`0e18fa1c` |

## 使用和契约

- 单期识别、二值检测、地物分类对比共用确认交互。原页和任务页按服务端返回的 `can_cancel`、`can_stop` 展示操作。打开确认框会重新核对当前任务、尝试和进度，列出会停止的步骤、已有成果和原选择。选择“继续执行”直接关闭。见[二值确认](../evidence/ticket-94-running-stops/confirmation.png)、[两期已完成时的确认](../evidence/ticket-94-running-stops/matrix-stop.png)。
- 确认向 `POST /api/tasks/{task_id}/stop` 提交 `expected_attempt_no`。同一账号下与注销互斥。越权或已移除返回 404，尝试已变化或不可停止返回 409，重复确认返回当前状态。只撤回本人的本次使用关系。共享执行仍有使用者时继续，独占且尚未开始的后续作业直接取消。
- [正在停止](../evidence/ticket-94-running-stops/stopping.png)时禁止移除，查询和重启只继续收尾。任务记录 `stop_requested_at`、`stop_confirmed_at` 和 `stop_preserves_shared_work`。确认独占容器退出、文件清理和编排结束后，原业务只发一条已停止消息。沿用 #91，若旧尝试或合并尝试缺少通知编号，在终态时为该业务尝试补登记。停止本身不单设操作。打开旧消息重新查询本人权限和当前状态，不重做任务。
- 分类对比按矩阵提交的先后决定结果。停止先获准，保留已完整保存的期次，迟到的计算不能写入矩阵。矩阵先保存，沿用 #93 停图契约，保留统计表和补图入口。整项先完成则返回实际终态。明确新建可以复用已保存成果或仍在使用的共享作业。
- 既有库升级前备份，按顺序应用 [046](../migrations/046_running_task_stops.sql)，配套更新 Web、两个 Worker 和前端。[回退脚本](../migrations/rollback/046_running_task_stops.sql) 遇到不兼容的停止数据会拒绝回退。隔离环境从 045 升级并重复执行，保留旧尝试，回填已有验证的受理时间，验证回退、重升和拒绝不安全回退。见[迁移记录](../evidence/ticket-94-running-stops/migration.json)。未改开发库。

## 真实联调

2026-12-31 在本机通过 Chrome 登录两个隔离账号，连接 Vite 预览构建、实际 API、独立 PostgreSQL/PostGIS 库、Docker 和同一张 GPU。使用 768 × 768 样本及构造的第三期数据。测试进程启动实际 Worker 循环和心跳，对容器清理、矩阵计算、制图和领取时机加等待点，控制并发顺序。生产部署的独立进程入口另由后端正式包用例覆盖。以下记录来自本轮多个隔离运行，时间为本地 UTC+8。两组排队和重启的显存记录已排除其他测试容器同时运行的批次。

| 停止对象 | 停止受理 | 原容器退出 / 移除 | 已停止 | 下一项获卡、后续容器启动 |
| --- | --- | --- | --- | --- |
| [单期识别](../evidence/ticket-94-running-stops/gpu.json) | 11:49:03.576 | 11:49:04.119 / 11:49:04.131 | 11:49:04.355 | 11:49:05.105 观察到验证解除 GPU_BUSY，11:49:05.540 验证启动，11:49:26.481 二值启动 |
| [二值检测](../evidence/ticket-94-running-stops/gpu2.json) | 12:00:47.150 | 12:00:47.803 / 12:00:47.816 | 12:00:48.063 | 12:00:48.658 观察到单期领取，12:00:49.165 单期启动，12:01:02.935 验证启动 |

两组交换 HANet 验证与推理的受理次序。原页和任务页同时确认都收到正在停止，无提前消息。随后进入队列的任务按受理顺序运行并成功。另一账号尝试停止和打开消息均为 404，仍可查询自己的任务。移除后打开原消息得到已删除。晚到的停止请求未覆盖已经成功的任务。

[第一组显存](../evidence/ticket-94-running-stops/gpu.csv)在停止对象运行时最高 2215 MiB，移除后首个采样为 1832 MiB。[第二组](../evidence/ticket-94-running-stops/gpu2.csv)对应为 2047 和 1858 MiB。约每 250 ms 采整卡数据，不能分摊到单进程。执行边界以 Docker 事件、数据库记录与停止确认时间交叉核对。

| 场景 | 观察结果 |
| --- | --- |
| [一期运行、一期排队](../evidence/ticket-94-running-stops/restart.json) | 两页确认，容器移除前强制结束服务进程。重启窗口有三次查询经代理返回 500，恢复后只清理原执行，另一作业已取消，没有新容器、矩阵或重复通知。[恢复页面](../evidence/ticket-94-running-stops/recovered.png)和[显存采样](../evidence/ticket-94-running-stops/restart.csv) |
| [一期已保存](../evidence/ticket-94-running-stops/period.json) | 分别在第二期排队和运行时停止。明确新建只补第二期，两条原停止记录都未改写。从消息回原页和[再次刷新](../evidence/ticket-94-running-stops/reloaded.png)均保留两期选择及前期六类面积，数值与停止前一致。 |
| [停止单期，分类对比仍使用该期](../evidence/ticket-94-running-stops/shared.json) | 停止单期后共享容器继续，两个作业均成功。移除已停止任务后，仍查到独立识别历史和分类对比引用。 |
| [两项对比共享中间一期](../evidence/ticket-94-running-stops/overlap.json) | 停止一项，独占排队作业取消。通过[原页明确新建](../evidence/ticket-94-running-stops/overlap.png)复用运行中的同一期。最终三个成功作业，一个取消，原停止记录不变。 |
| [停止与矩阵保存竞争](../evidence/ticket-94-running-stops/matrix.json) | 停止先受理时即使计算返回也无矩阵和地图。另一轮先保存矩阵，随后提交停止，只停制图并发一条部分完成消息。按 #93，底层尝试为 FAILED，对外为 [PARTIAL](../evidence/ticket-94-running-stops/partial.png)。 |

JSON 的 `browser` 为浏览器操作、响应和断言观测值，接口时间带 Z 时为 UTC。`docker` 依次记录时间、动作、容器名。`events` 中数据库快照按变化记录，采样时间不等于精确提交时刻。`tasks` 是任务编号与尝试状态，`jobs` 是作业编号、状态、阶段、容器、模型版本引用，`builds` 是验证编号、阶段、容器、等待原因，`messages` 是目标编号、操作、结果，`matrices` 是对比编号、状态、阶段、有无矩阵和制图状态。引用记录按业务、任务编号、状态排列。

## 检查与限制

- 前端 `npm run check` 通过，736 项测试均通过，没有跳过。类型检查、两项 Lint 和构建通过。Vite 有分块大小提示。
- 后端改动的 Python 文件通过 Ruff。对比两个版本的 mypy 结果，当前检查 46 个生产文件，集成基线有其中 44 个。两者均有 7 条同文诊断，位于 `crud/change/results.py` 和 `crud/identification/results.py`，涉及 SQLAlchemy 返回类型、行数和条件表达式。未将类型检查计为通过。
- 后端在无 Torch Web 环境启用真实容器，核对四种正式模型包 SHA256 后运行 `scripts/verify_torch_free_backend.py --level all tests -v`。初次 1,686 项中 1,674 通过、12 失败。首轮收集时仍有修改在进行。两项旧测试模拟的查询接口过时，四项历史回填测试重建 027 表后缺 046 列，一项合并重试中间版本多发消息，另五项停止测试未按实际的已删除回执和空目标字段核对。已修正，合并重试仍沿用原有的消息规则。
- 同轮复测业务、Worker、引用及历史 531 项，最后复测通知、个人任务和停止 85 项，全部通过。按完整用例名对账，最终 1,692 项都有通过记录，无跳过，包括正式模型包与真实 GPU 基线 53 项。未在最后修改后重新从头运行全套。各轮 Web 启停、迁移、隔离库清理通过，复核 33 个临时库名无残留，两个 Worker 的容器均已清理。见[各轮统计和正式用例清单](../evidence/ticket-94-running-stops/checks.json)。

- [业务并发回归](../tests/personal_tasks/test_running_stops.py)覆盖持有账号锁时注销等待、停止中注销及删除模型被拒、停止后解除执行占用、消息过期、两种终态先后和共享二值作业。[Worker 回归](../tests/inference/test_inference_running_stops.py)覆盖准备阶段、清理恢复和同卡竞争。浏览器只在有需要时调用接口构造竞争或检查权限，未把每个接口用例计作页面点击。
- 已验证 #74 移除和引用查询。**原图删除仍存在缺口**。独立隔离样本移除已停止的单期任务后，成功的对比和识别历史依然存在，直接调用原图删除接口[返回 200](../evidence/ticket-94-running-stops/image-delete-gap.json)。当前删除路径尚未使用上述引用查询。由 [#102](https://github.com/arthuryin1314/change_detection/issues/102) 接入替换、删除防护后复验两种操作，包括停止中、已停止、移除后仍有其他使用者的情况。本次未将原图删除拦截或替换拦截计为通过，按工单约定由 #108、#110 最终核对。
- 仅在本机隔离环境验收，未合并、推送、部署或修改正式数据。
