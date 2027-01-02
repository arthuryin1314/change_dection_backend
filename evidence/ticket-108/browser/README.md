# #108 Chrome 联验

已构建的 Vue 应用通过本机代理连接真实 FastAPI 和本轮新建的 PostGIS。两个隔离账号通过登录表单认证，同一账号的两页使用独立浏览器会话。后端复用项目验收工具，通过真实推理 Worker 推进任务，在模型容器边界使用受控输出。

首轮完整验收使用 Chrome 159.0.8154.113 验证 23 步，无页面运行错误。前端和后端通知摘要分别使用 `b425190f`、`b1249f2c` 对应源码。

- [修复前跨页和矢量取消](before-multipage-and-vector.json)记录标读、全部标读、清除时另一页的旧状态，以及取消提醒中的错误文案。
- [修复前旧二值通知](before-binary-navigation.json)记录保存结果被旧任务弹窗覆盖。该轮后续按键被在线提醒挡住，验证在这一点中止。
- [修复前跨页旧提醒](before-reminder-withdrawal.json)记录列表同步后，已由另一页读过的在线提醒仍留在原页面。该轮随后提交单期样本时命中了已有成果复用。
- [修复前任务中心入口](before-task-center-navigation.json)记录打开完整任务中心的二值结果时，后续导航又将页面带回任务中心。
- [浏览器记录](browser.json)列出操作及消息编号、收件人、未读数、页面落点和实际下载文件。五类离线样本、矢量取消提醒和补图消息由隔离夹具登记。分类对比、二值、单期识别及重试、PDF、两种矢量格式、普通 ZIP、二值修复走应用业务入口。ZIP 与矢量过期通过调整实际产物的到期时间触发。Web 重启为同一 Python 进程内结束并重新启动 Uvicorn 与应用生命周期，保留同一份隔离库。
- [影像目录红测](before-reminder-without-inbox.json)记录另一会话清除消息后，始终停留在影像目录的收件页仍显示旧卡。[影像目录补验](browser-reminder-followup.json)扩展到 24 步，全数通过，无页面运行错误。补验覆盖 `66659d2` 中未打开列表的提醒核对路径，同提交把列表尚未载入的情况接到同一处理，最终通知专项 29 项通过。

最后一轮使用前端 `66659d22` 独立构建和后端 `7e647099`，再次执行 24 步并更新上面的影像目录补验记录。两个旧提醒场景和所有下载均通过，无页面运行错误。九轮均已核实各自临时数据库、样例文件和一次性凭据清理完成。

从后端仓库运行下列命令。第一条在独立终端执行，前端预先执行 `npm run build`。Playwright 独立安装时，用 `A1_PLAYWRIGHT` 提供其入口绝对路径。

```powershell
python -X utf8 -m tests.acceptance.ticket108_browser_fixture serve --directory .tmp/ticket108-browser-new --port 0 --accounts 2 --scenario small --timing off
node tests/acceptance/ticket108_browser.mjs .tmp/ticket108-browser-new
python -X utf8 -m tests.acceptance.ticket108_browser_fixture stop --directory .tmp/ticket108-browser-new
python -X utf8 -m tests.acceptance.ticket108_browser_fixture check --directory .tmp/ticket108-browser-new
```
