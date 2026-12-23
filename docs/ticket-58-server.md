# #58 A1 服务端计时与隔离样本

服务端工具在后端仓库 `tests/benchmark/server`。它启动现有 FastAPI 应用和推理 Worker，保留账号认证、数据库事务、队列、分类对比、成果发布和分类图渲染。样本使用两期合成 GeoTIFF，容器边界以确定性的栅格变换提供掩膜，因此该轮耗时只用于验证计时和关联，也适合复查同一账号下的任务与作业数量。GPU 和真实模型性能由后续基线用代表性样本另测。

## 启动与清理

激活装有后端依赖的无 Torch Python 环境，从后端仓库目录执行。PostgreSQL 实例需要允许创建数据库并安装 PostGIS。连接参数从当前进程 `DATABASE_URL` 读取，未设置时读取后端 `.env` 的相应项。工具确认连接到 `postgres` 维护库后，以 `template0` 创建本轮唯一数据库。业务应用启动前再次核对实际库名和本轮标记，上传目录、结果、快照和模型资产均指向本轮 `.tmp` 私有子目录。隔离入口仅监听 `127.0.0.1`，短信与 GeoServer 配置指向隔离设置。

```powershell
$run = '.tmp/a1-business-01'
python -X utf8 -m tests.benchmark.server --directory $run --port 8258 --accounts 158 serve
```

工具为 `u001` 到 `u158` 分别创建账号行、不同手机号和两张本人影像。各自登录得到独立身份和浏览器会话，随机验收密码只用于本轮夹具。`u001` 使用本人 `before`、`after` 影像新提交，`u002` 打开预先用业务流程生成的对比结果，切换到变化前分类图。`--accounts 2` 可快速检查同一业务路径。准备完成后输出 `fixture.json` 和 `state.json`，前者供浏览器脚本读取，后者提供 `runId` 和后端 PID，供同一资源采样器分别记录驱动和后端进程树。

另开终端，根据[浏览器业务说明](ticket-58-business.md)构建前端并使用本轮 `fixture.json` 采集样本。

浏览器完成后停止服务，等待终端退出，再核对数据库、测试文件和凭据均已删除。普通权限访问回环端口失败的沙箱环境，可在获得授权后让两个终端都使用同一宿主网络环境。

```powershell
python -X utf8 -m tests.benchmark.server --directory $run stop
python -X utf8 -m tests.benchmark.server --directory $run check
```

`check` 通过后，`server.jsonl`、`business.json` 和本轮无凭据的 `state.json` 可用于复核。将 `server.jsonl` 和 `business.json` 复制到证据目录即可导出样本。下轮选择新的 `.tmp` 目录，会重新准备 PostgreSQL、账号、随机密码、模型和测试影像。浏览器脚本为两名用户分别创建并关闭上下文，也会检查本轮 `runId`。强行结束进程可能跳过清理，务必运行 `check` 核实实际状态。

## 对时与阶段记录

浏览器通过 Vite 代理调用隔离入口 `GET /api/__a1/clock`。浏览器记录发出和读取响应头时刻，服务端记录接收和构造响应时刻。按每组往返扣除服务端处理时间估计偏差及误差上限，选往返最短样本，保留每组原始值。各自进程内只用单调时钟算耗时，跨端对照时使用偏差校正后的绝对时刻。有时钟误差重叠的短事件不能仅凭绝对时刻判定先后。

业务请求沿用基线的 `x-baseline-request` 请求头，格式为 `runId/账号代号/业务/尝试/序号`。HTTP 接收、响应头和最后一段响应数据交给 ASGI 服务器各记一条，浏览器另外记录收齐和页面可用。`server.jsonl` 每行包含本轮 ID、事件名、服务端绝对时刻与单调时刻。浏览器按 `requestId` 匹配完成记录，后端按 `submissionId` 和 `businessResultId` 关联受理与发布，并以 `jobId`、`classificationResultId` 区分单期内部作业。记录保留测试账号代号、必要的测试 ID、HTTP 状态和字节数。

| 业务 | 服务端记录 | 复核方式 |
| --- | --- | --- |
| 登录 | `account_lookup`、`credential_verification`、`account_record_lookup`、`session_creation`、`transaction_commit` | 按顺序核对手机号对应的账号查找、密码核验、账户读取、签发会话及事务完成。比较登录响应、本人影像目录请求和页面可操作时间。 |
| 分类对比受理 | `source_identity_check`、`source_identity_recheck`、`model_version_resolution`、`internal_staged`、`transaction_commit`、`business_accepted` | 区分原图文件身份的核对、入队准备和事务完成。合成小图以栅格内 nodata 表示无效区域，本次路径没有单独外置掩膜。单条业务结果可关联前后期两个作业。 |
| 排队与执行 | `business_scheduled`、`business_execution`、`internal_queued`、`internal_running`、`internal_predict`、`internal_artifact_publish`、`internal_completed` | 对比事务落库、任务排队、Worker 持久化运行状态、实际计算及最终任务状态。作业标为 `internal_job`，对比标为 `business_task`。 |
| 计算与发布 | `transition_matrix`、`business_artifact_publish`、`business_published`、`business_execution` | 成果文件落地与成功事务分别记时。页面还需查询并可操作。任务失败时用 `business_failed` 或内部作业最终状态判别。 |
| 已有分类图 | `request_received`、`response_started`、`response_sent` | 匹配历史详情与分类 PNG。图层渲染以浏览器记录的真实画布为准。 |

`*_started` 和 `*_finished` 是同一调用的进出时刻。事务事件取应用收到提交结果的时刻，队列事务与进程调度可并行。日志写入和 Playwright 拦截也产生开销，158 会话自身采样开销、发令同步和资源判据统一使用 [A1 并发标定](ticket-58-calibration.md)。该业务样本使用 158 个备用隔离身份中的两名，集中操作需由对应工单另行执行。
