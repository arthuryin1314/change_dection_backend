# #58（A1）浏览器业务计时复跑

工具位于后端仓库的 `tests/benchmark/business/`，使用相邻前端仓库完成构建的 Vue 页面，连接专用 FastAPI、PostgreSQL/PostGIS 和测试资产目录。业务样本固定使用 `u001`、`u002`，各自打开独立的 Chrome 浏览器上下文。账号登录、影像目录、分类对比受理、后台作业和历史成果读取都沿现有业务入口执行。隔离服务用合成小幅影像和受控推理输出来准备样本。

## 运行与清理

准备 Node.js 24、Chrome、已安装依赖并执行过 `npm run build` 的前端仓库、安装应用依赖的 Web Python、安装 `psutil` 的采样 Python，以及具备维护库 `postgres` 连接权限、建库和启用 PostGIS 权限的验收配置。Playwright 可安装在前端项目的本地 `node_modules`，或用 `A1_PLAYWRIGHT` 指向现有安装的绝对入口文件。安装到本地时可用 `npm.cmd install --no-save --package-lock=false playwright@1.62.1`。本次复跑使用 Vite 7.3.1、Playwright 1.62.1 和 `psutil` 7.0.0，Chrome 使用本机安装版。

在后端仓库根目录开启隔离站点。每次复跑都用全新的 `.tmp/` 子目录，记录终端输出的目录名。

```powershell
$a1WebPython = 'C:/path/to/web/python.exe'
$a1Run = ".tmp/a1-business-$([guid]::NewGuid().ToString('N'))"
Write-Output $a1Run
& $a1WebPython -m tests.benchmark.server --directory $a1Run --port 8258 --accounts 158 serve
```

隔离站点输出就绪提示后，在第二个终端使用同一个 `$a1Run`。`--frontend` 可指定相邻仓库以外的前端路径，默认 Vite 预览端口为 5258，可用 `--port` 更改。`--anomalies` 追加四类受控异常。每轮生成一份独占的输出文件，启动标记阻止同一隔离库再次提交。脚本先通过隔离时钟接口核对 `runId`，再校验同轮服务进程记录。

```powershell
$a1Run = '<第一终端输出的目录>'
$a1SamplePython = 'C:/path/to/psutil/python.exe'
node tests/benchmark/business/run.mjs --fixture "$a1Run/fixture.json" --output "$a1Run/business.json" --python $a1SamplePython --anomalies
node --test tests/benchmark/business/report.test.mjs
```

浏览器和 Vite 随驱动退出。在后端仓库根目录执行 `stop`，等第一终端确认服务已退出，再执行 `check`。保留 `business.json` 和 `server.jsonl` 供对账。隔离服务清除本轮数据库、资产和 `fixture.json`。退出或失败都要进行清理核验。

```powershell
& $a1WebPython -m tests.benchmark.server --directory $a1Run stop
& $a1WebPython -m tests.benchmark.server --directory $a1Run check
```

## 计时和人工对账

| 业务 | 浏览器起止点 | 对账方法 |
| --- | --- | --- |
| 登录 | 已打开登录页的可信点击，至本人影像清单可见，搜索和上传按钮可操作，经两个浏览器帧确认。首次打开登录页另记。 | 每个上下文核对登录回执的隔离账号编号和本人影像条目。HTTP 200、影像目录 API、页面可操作分别有时间。 |
| 新分类对比 | 点击开始检测，至页面显示匹配本次回执的真实进度。继续记录可查询的同编号响应及最终页面状态。 | 比对请求体和回执业务 UUID，服务端以受理事务为界。202 后以同一 UUID 的真实浏览器查询验证可查。排队、执行、完成和发布从服务端记录读取。 |
| 已有分类图 | 点击历史条目，至切换到变化前分类后，实际覆盖层画入可见画布并经两个浏览器帧确认。 | 用本人历史结果编号关联详情和渲染请求。浏览器探针沿实际 PNG、图像解码、OpenLayers 画布追踪到可见非透明像素。历史会话隔离外部天地图瓦片，以便直接采样同源分类层。 |

在 `business.json` 按 `runId / account / business / round` 找到尝试，同轮请求由末尾序号区分。`sentEpochMs` 使用 Chromium 的 `startTime + requestStart`。`initiatedEpochMs` 记录网络计时时基，`observedByDriverEpochMs` 另存驱动观察时刻。`headersEpochMs`、`finishedEpochMs` 和 `readyEpochMs` 依次记录收到响应头、响应结束和页面可用。异常注入后，完成时刻的来源以 `completionClock` 标注。每条带 `requestId` 的 `server.jsonl` 记录可与浏览器同编号请求直接关联。业务受理 UUID 与请求编号分列，后台作业有自己的编号。

`clocks` 为两个会话分别记录前后五次四时间点交换。`offsetMs` 以服务端时钟减浏览器时钟为正，`uncertaintyMs` 是所选最窄区间的一半。对时将服务端时间减去该偏差，区间之内的差异保留测量不确定性。`resources` 分别采样驱动及其 Chrome 子进程、服务进程及子进程、同机 CPU／内存／磁盘。同机主机数值来自两边采样时刻，分别读取即可。沿用标定的资源饱和规则、25 毫秒时钟不确定度上限和 30 毫秒漂移上限。缺样或超限会判为未验证，原因写入 `verificationFailures`。

正常样本的主请求须捕获 Chromium 实际发送时间。新对比样本还须取得 202，并按同一采集请求号和受理 UUID 核对各一次受理及发布、两个各自成功的内部作业。`serverSubmission` 保留受理核对结果。`requestIssues` 保留每次必要请求的失败、漏采或身份错配，后续查询恢复时追加恢复请求号。历史详情、提交和状态查询均核对响应编号。编号缺失按漏采记录，响应含另一编号时记录预期与实际值。

## 受控异常

| 异常 | 注入和可核对结果 |
| --- | --- |
| 超时和晚到 | 正常读取已有分类图，浏览器代理在真实后端回包后再持有 800 毫秒。测试工具按历史行点击后的 200 毫秒判超时，同一请求晚到及随后成图继续追加在原轮。 |
| 漏采 | 页面仍收到真实分类图，采集器受控遗漏浏览器请求完成时间。服务端同编号 `response_sent` 和页面像素证据共同定位缺口。 |
| 失败重试 | 第一次读图仍到达隔离后端，浏览器代理返回受控 503。页面显示“重试变化前分类”，从该按钮再次请求，第二轮成图。两轮各有请求编号，第一次 HTTP 503 独立保留。 |
| 错号返回 | 浏览器代理只在该次历史详情响应替换结果编号，采集器对照所点历史编号并保存预期和实收值。 |

首轮开发调试样本保留在 [first-debug.json](../evidence/ticket-58/business/first-debug.json)。该轮已经完成双账号登录和一次分类对比，画布探针和部分异常触发点的验证随后修正。A1 的业务样本规模为两人，158 会话由固定延迟对照页单独标定。G1 和 G2 在各自业务复测时沿用登录和受理终点，成果类复测继续以实际显示或下载为终点。
