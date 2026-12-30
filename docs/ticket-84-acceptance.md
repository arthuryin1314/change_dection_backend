# 前端 #84（D6）单期识别找回原提交和明确重试

依据 [#84](https://github.com/arthuryin1314/change_detection/issues/84) 和[父项 #57](https://github.com/arthuryin1314/change_detection/issues/57)，2026-12-30 在两仓 `feature/84-identification-recovery-and-retry` 本地验证。后端旧同号注册功能记录保留在本文下方。

| 仓库 | 集成基线 | 本次代码 |
| --- | --- | --- |
| 前端 | `9e55690` | `008f39a44d4262d60798e14cdad2a8074b76f865` |
| 后端 | `a7a537a4` | `a702079be458ee710a9ddd01e08d2c915ef0b0a0` |

本次复用 [#72 推理恢复](ticket-72-acceptance.md)、[#73 个人任务](ticket-73-acceptance.md)、[#74 移除失败任务](ticket-74-acceptance.md)和 [#83 分类对比](ticket-83-acceptance.md) 已交付的能力。两仓均从包含这些改动的集成版本开始。

## 识别页面与接口

1. 原页面在发送前按账号、标签页和入口保存提交编号、原图内容版本及选择时的模型版本。断网、回执迟到和暂时查不到记录时继续按原编号核对。已知进度保留最近的有效值。仅在服务端明确允许且输入仍一致时自动同号补交一次。
2. `POST /api/identification-results` 和 `POST /api/segment` 共用单期受理逻辑。带编号的请求使用 `request_id`，可同时指定 `image_content_version`、`selected_model_version_id` 和 `selected_model_version`。后台入口返回识别状态，同步入口等待并返回图像。保留原有不带编号的调用。
3. `GET /api/identification-results/requests/{request_id}` 按本人核对原回执。旧编号仍对应原结果，另给出任务的最新尝试。未查到返回 404，已删除的旧编号返回 409 和 `IDENTIFICATION_REQUEST_DELETED`。查询响应禁止缓存。
4. `POST /api/identification-results/{result_id}/retry` 指定原任务、尝试序号和新的提交编号。重试锁定原版，核对原图、有效掩膜及模型。新建按受理时当前版本处理。相同输入可共用计算。每次独立受理按操作登记一条终态消息，同号重放、合并、直接复用及内部补算不额外发消息。
5. 历史保留成功成果，个人任务保存历次尝试、失败原因及时间。任务和消息入口重新核对权限与当前状态。用户仓库在更新资料和退出时核对共享登录状态，防止旧标签的过期响应抹掉另一标签的新会话。

## 数据库

[038 迁移](../migrations/038_identification_requests.sql)为单期识别增加独立提交记录，按账号与提交编号唯一，每项任务的每次尝试最多有一个主回执。其他合并编号仍可核对。旧编号删除后只保留辨认已删除请求所需的信息。[回退脚本](../migrations/rollback/038_identification_requests.sql)会丢失本次增加的提交关联及删除标记。已在隔离 PostgreSQL / PostGIS 库验证空库启动、带旧失败任务的升级、重复执行、跨账号同号、主回执唯一性、回退与重建，原有任务及尝试内容不变。未修改本地开发库。

## 真实联调

使用本机 Chrome 打开前端生产构建，连接真实后端与隔离库，真实登录。小图经过队列和推理 Worker，使用可控合成容器触发成功和失败。通过浏览器控制网络传输和延迟，不替换接口响应。正式模型与 GPU 在后端套件中另验。各轮使用独立数据，临时库、临时影像和登录凭据均已清理。

[浏览器操作与接口记录](../evidence/ticket-84/d6/browser.json)按场景列出提交与查询，按 `runId` 关联[任务、尝试、推理、操作及通知](../evidence/ticket-84/d6/ledger.json)。任务号仅在各自隔离库内有效。

| 场景 | 核对结果 |
| --- | --- |
| 两个标签页 | 两张影像分别恢复到失败与成功的任务，版本均为 1.0.1。重新登录后再放行另一页的旧 401，仍能找回各自记录。切换账号访问旧任务得到 404，页面不显示原影像和模型 |
| 未确认与临时未受理 | 断网、刷新、回执迟到只查原编号。旧作业清理阻塞时返回 409，恢复后只补交一次，第二次回执丢失也能核对到同一记录 |
| 版本与原图 | 选择 1.0.1 后切版，实际受理 1.0.2。原图替换后拒绝用旧选择新建及重试，原编号仍查到原结果。历史区分非当前可用、停用和文件异常 |
| 明确重试与新建 | 同输入同版本新建保留独立失败记录。原版停用时拒绝，恢复可用后沿用原任务重试。新旧任务地址分别刷新仍定位各自记录 |
| 同步、后台与分类对比 | 相同影像仅推理一次，独立识别和分类对比各获一条消息。停止消费队列后仍可直接复用已有结果。自动补算的历史成果在换图后重新打开仍指向原影像 |
| 多任务共用同一成果 | 两项失败任务重试后共用成功成果。从任务 2 进入历史再返回，仍定位任务 2。删除该成果后，两个任务的首次和重试共四个编号均提示已删除 |
| 移除与消息 | 逐条移除同条件失败任务，其余任务仍可查。首次、合并、重试编号均提示已删除。旧消息保留当时结果，打开时核对最新状态、失权、过期和删除 |
| 注销互斥 | 受理在先，注销返回 409。注销在先，注销返回 200 且提交返回 404。另一账号仍可查询 |

## 单人受理耗时

从点击到页面显示实际受理模型，并按原编号查到受理记录。单位为毫秒，取同次操作的实测时间，不合并不同轮次。整图有既存内容校验信息，测试只到入队，不代表推理完成时间。

| 单期识别 | 接收回执 | 页面显示 | 显示且查回原编号 | 后续 |
| --- | ---: | ---: | ---: | --- |
| 64 × 64，13,090 字节 | 113 | 128 | 151 | Worker 完成 |
| 26,426 × 28,311，2,261,866,770 字节 | 131 | 144 | 162 | 一项作业排队，未启动消费 |

[#83 分类对比回归](../evidence/ticket-84/d6/comparison-regression.json)小图首次 167 毫秒，两幅整图首次 238 毫秒。停止消费作业后复用小图成果 218 毫秒，整图第二次提交 183 毫秒，仍为同一任务。替换文件、保留大小及修改时间的原地覆写、增加掩膜，均拒绝新编号并保留原回执。以上为本机实测，未推算 158 人并发、云端性能或模型精度。

## 审查和自动检查

复核两仓相对集成基线的全部变更，按业务边界和工单行为分别检查。识别页面负责交互，识别会话负责恢复和重试，识别 API 校验服务端回执。后端两个入口在识别服务共用受理规则，分类对比与识别共用模型版本核验。个人任务、通知和推理队列继续由原模块管理。

- 前端 `npm run check` 通过。663 项测试无失败、无跳过，类型检查、Oxlint、ESLint 和 Vite 构建通过。构建仍提示部分包超过 500 kB。浏览器验收所用生产构建共 68 个文件，与最终构建逐文件比对一致。
- 后端 Ruff 检查本次改动的 Python 文件，mypy 检查 26 个生产文件，均通过。迁移专项单独通过，已清理隔离库。Starlette 仍提示测试客户端使用的 httpx 接口将弃用。
- [后端分批检查记录](../evidence/ticket-84/d6/checks.json)保留每批结果、失败用例、正式模型和 GPU 用例名称、模型包版本及 SHA256。最终收集 1,521 项，按完整测试名逐项核对各批最后一次执行，1,521 项通过，无跳过和缺项。

| 批次 | 结果及后续 |
| --- | --- |
| 后端全量，1,511 项 | 1,510 项通过。历史清理测试替身未提供账号锁查询所需的 `scalar_one_or_none`，1 项失败。修正后在下批通过 |
| 审查修正后的关联复验，412 项 | 覆盖识别、历史、个人任务、通知、分类对比和注销互斥，含新增的 10 项。379 项通过，33 项分类对比路由测试共用的测试替身仍引用迁移前的版本检查函数，准备阶段报错 |
| 分类对比路由，33 项 | 将测试替身挂到共享模型版本服务，保留原断言，33 项全部通过 |

全量批次设置 `RUN_CONTAINER_INTEGRATION=1`，校验 DeepLab Xception、LCD-Net、HANet、Changer 四个归档模型包，使用本机 RTX 5060 Ti。按 #60 基线核对正式包 4 项、模型 Worker 容器 21 项、正式模型包容器 8 项、推理容器 16 项、独立 Worker 的 formal 参数 4 项，共 53 项在同一批次全部通过。各批次均通过无 Torch Web 启停、数据库迁移与隔离库清理检查。

取消和停止操作由 #91、#94 承接，二值变化检测入口由 #85 承接。跨业务删除保护和恢复联合复验归 #102、#108、#110，压力下的延迟及多用户联合验收归 #109、#111。本次证据只覆盖本机单人和列出的并发冲突场景。

---

# #84 注册身份与管理员头像框

注册页提供“普通用户”和“管理员”，默认普通用户。注册成功即取得所选身份的实际权限，无邀请码或审批。个人资料只读显示真实身份；管理员的用户名首字头像外加橙金色细圆环和右上角小皇冠，普通用户保持原有头像。

## 在原业务系统准备

由用户按原方式重载更新后的前后端。后端分支为 `feature/84-registration-roles`，前端分支为 `feature/84-registration-roles-ui`。本票复用已有 `users.is_admin`，无需新增迁移或改动 Worker 配置。代理不启动业务或 HTTP 验收服务，不修改真实用户身份。

准备两个未注册的专用测试手机号，分别注册普通用户和管理员。两个账号使用不同的浏览器配置，例如一个普通窗口和一个无痕窗口；同一配置下另开窗口仍可能共享登录状态。

在注册之前，选定一个已经存在的模型及版本。推荐使用验收专用模型；从系统模型库“版本”请求的浏览器网络记录获得 `model_id` 和 `version_id`。两种账号必须请求同一个完整路径：

```text
GET /api/models/{model_id}/versions/{version_id}/diagnostics
```

这是已有管理员专属只读接口。管理员预期 HTTP 200，普通用户预期 HTTP 403；404 表示模型或版本选错，不能作为管理员成功的证据。`GET /api/models/list` 对普通用户也开放，不能用它替代权限验收。

## 注册原始会话：必须先验

1. 打开真实注册页，确认默认选中“普通用户”。填好专用账号信息并注册。预期直接进入系统，头像保持普通样式，个人资料身份为“普通用户”且不能编辑。
2. 在退出、重新登录、切换账号或更换凭证之前，用该次注册响应中的 token 请求上述诊断接口，预期 403。保留浏览器网络记录，核对请求所用凭证与 `POST /api/users/register` 响应中的 token 一致；不要把 token 发到聊天或写入验收记录。
3. 在另一浏览器配置中从真实注册页选择“管理员”并注册另一个专用账号。预期直接进入系统，头像立即出现橙金色圆环和小皇冠；点击头像打开个人资料，显示只读“管理员”，齿轮菜单入口仍可使用。
4. 同样在退出、重新登录或换凭证之前，用管理员本次注册响应的原始 token 请求相同诊断接口，预期 200。

可在各自注册成功后的页面开发者工具控制台运行下面的代码。先把两个数字改成准备好的同一模型、版本 ID。代码从当前页面持久化会话读取 token，不调用登录、不替换凭证，也不打印 token；它不能代替前面的真实注册操作和网络记录核对。

```javascript
(async () => {
  const modelId = 123;   // 改为已有的模型 ID
  const versionId = 456; // 改为该模型已有的版本 ID
  const { token } = JSON.parse(localStorage.getItem('users'));
  const response = await fetch(
    `/api/models/${modelId}/versions/${versionId}/diagnostics`,
    { headers: { Authorization: `Bearer ${token}` } },
  );
  console.log('注册原始会话诊断接口 HTTP 状态：', response.status);
})();
```

## 刷新、重新登录与资料保护

在完成两个账号的原始会话检查后，再分别执行：

1. 刷新页面，检查身份文字和头像样式保持正确；退出后重新登录，再检查一次。已有普通账号和管理员账号也应按原有实际身份展示，不要求重新注册。
2. 打开个人资料，修改专用账号用户名并保存，检查用户名首字头像同步更新，身份和头像框不变；手机号仍沿用原有编辑行为。
3. 对专用账号提交带相反 `is_admin` 的资料更新请求。预期正常资料字段可保存，角色字段不被采纳；随后读取身份并访问同一诊断接口，身份及权限均与提交前一致。

第 3 步可在当前专用账号页面运行下列代码。它沿用当前用户名和手机号，仅尝试提交相反角色，不修改其他账号：

```javascript
(async () => {
  const { token } = JSON.parse(localStorage.getItem('users'));
  const headers = {
    Authorization: `Bearer ${token}`,
    'Content-Type': 'application/json',
  };
  const beforeResponse = await fetch('/api/users/info', { headers });
  if (!beforeResponse.ok) throw new Error(`读取身份失败：${beforeResponse.status}`);
  const { data: before } = await beforeResponse.json();
  const updateResponse = await fetch('/api/users/updateInfo', {
    method: 'PUT', headers,
    body: JSON.stringify({
      username: before.username,
      telNum: before.telNum,
      is_admin: !before.is_admin,
    }),
  });
  if (!updateResponse.ok) throw new Error(`更新资料失败：${updateResponse.status}`);
  const { data: updated } = await updateResponse.json();
  const afterResponse = await fetch('/api/users/info', { headers });
  if (!afterResponse.ok) throw new Error(`复查身份失败：${afterResponse.status}`);
  const { data: after } = await afterResponse.json();
  console.table({
    更新前: { is_admin: before.is_admin },
    更新响应: { is_admin: updated.is_admin },
    更新后读取: { is_admin: after.is_admin },
  });
  console.assert(
    before.is_admin === updated.is_admin && before.is_admin === after.is_admin,
    '身份发生了不应出现的变化',
  );
})();
```

再次执行前面的诊断接口代码，管理员仍应 200，普通用户仍应 403；刷新界面后身份文字和头像也应保持原值。

## 已有管理功能

管理员进入系统模型库，对专用测试模型使用现有“编辑”功能，修改并保存测试描述，确认成功。普通用户没有相应管理入口，手动发送同一个编辑请求也应返回 403。仅隐藏按钮不算后端权限检查通过。不要通过删除正式模型或切换正式生产版本来验证权限。

本票不增加用户管理页面、其他账号身份升级、头像框选择器或头像上传功能。

## 自动验证与边界

2026-12-07，由 GPT-6.2 Sol high 实现代理执行 TDD 和回归，主代理核对代码、测试、后端日志及真实构建页面；Standards 与 Spec 两项独立审查均无发现。

- 后端组合回归 **39 项通过，0 失败、0 跳过**，11.46 秒。注册原始会话对同一真实诊断接口得到管理员 200、普通用户 403；另覆盖默认普通身份、刷新、登出重登、已有账号、资料角色注入前后真实模型编辑权限，以及相关账号关闭、模型权限和 #83 回归。无 Torch 的应用启动与关闭通过，隔离库创建后已删除。日志：`.tmp/ticket84-backend-regression.log`。有既有 Starlette/Rasterio 弃用提示。
- 前端 **240 项回归加 4 项静态代理配置检查通过**。其中新增 5 项组件测试保留真实 Element Plus 输入、表单校验和单选，以及 Pinia 持久化插件和内存 Router；覆盖两种注册、含特殊字符的真实登录表单、资料刷新、旧会话、只读身份、头像和资料提交字段。6 项需要临时 HTTP 监听的代理超时场景按本轮要求未运行。
- 前端类型检查、只读 ESLint、Oxlint、生产构建和两仓 `git diff --check` 均通过。Vite 仍提示存在较大的构建分块。
- 主代理将实际 `dist` 产物交给浏览器路由拦截器渲染，模拟 API 响应，未开启 HTTP 监听。核对默认普通单选、两种身份实际注册提交、普通/管理员头像样式、头像打开资料和只读身份。截图保存在本次 Codex 可视化输出目录，未加入仓库。

后端复现命令（后端仓库根目录）：

```powershell
& E:/anaconda3/envs/change-detection-web/python.exe -X utf8 scripts/verify_torch_free_backend.py `
    tests/accounts/test_registration_roles_postgres.py `
    tests/acceptance/test_backend_without_torch.py `
    tests/accounts/test_account_closure.py `
    tests/model/test_system_model_permissions.py `
    tests/model/test_system_model_catalog_postgres.py `
    tests/model/test_model_deletion_references_postgres.py -q
if ($LASTEXITCODE -ne 0) { throw '#84 后端回归失败' }
```

前端复现命令（前端仓库根目录，每个检查失败即停止）：

```powershell
$roleTestFiles = Get-ChildItem tests -Filter '*.test.mjs' |
    Where-Object Name -ne 'viteProxy.test.mjs' |
    ForEach-Object { $_.FullName }
node --import jiti/register --test --test-concurrency=1 $roleTestFiles
if ($LASTEXITCODE -ne 0) { throw '#84 前端回归失败' }
node --test --test-name-pattern '识别结果代理使用|模型包上传使用|长时间推理和普通 API|GeoServer 代理' tests/viteProxy.test.mjs
if ($LASTEXITCODE -ne 0) { throw '代理配置检查失败' }
npm run type-check
if ($LASTEXITCODE -ne 0) { throw '类型检查失败' }
node node_modules/eslint/bin/eslint.js . --max-warnings 0
if ($LASTEXITCODE -ne 0) { throw 'ESLint 失败' }
.\node_modules\.bin\oxlint.cmd . --deny-warnings
if ($LASTEXITCODE -ne 0) { throw 'Oxlint 失败' }
npm run build
if ($LASTEXITCODE -ne 0) { throw '构建失败' }
```

进程内 API 与隔离 PostgreSQL 测试验证真实认证和角色权限；组件和构建页面测试模拟网络响应，不等同于原业务系统端到端验收。上述原业务流程由用户执行后才能标记完成。实现验证阶段未提交、推送或更新公开工单；后续授权收尾见下节。

## 用户业务页面验收反馈（2026-12-07）

用户已在原业务系统确认：

- 个人资料显示身份，页面上无法修改身份。
- 可以从注册页面注册管理员账号。
- 管理员头像有皇冠，普通用户头像没有皇冠。

以上三项页面表现已验收。尚未收到以下原业务验证结果：两种账号用注册返回的原始会话访问同一个管理员专属接口（管理员 200、普通用户 403）；刷新和退出重登后身份及权限保持正确；向资料接口提交相反角色后真实身份及实际访问权限不变。相应自动测试已通过，但不将页面反馈扩展为这些业务流程也已验收。

## 授权收尾与集成（2026-12-07）

用户在上述验证边界已说明的情况下，明确授权完成两仓提交前核对、提交、合并到 `integration/70-change-analysis`、推送并核对远端，然后更新记录并关闭 #84。工单按此授权收尾，不将关闭状态解释为未反馈的业务手动场景已经完成。

- 后端实现提交：`0dac8147842ea90995f786bee44bd7d8561f9693`。
- 前端实现提交：`39d868f776f25aae3f7438f103c76e4166a060ce`。
- 两仓暂存区空白检查通过，文件范围与已审查实现一致，未混入截图、临时日志或无关改动。沿用本票已通过的自动验证；后续只有记录文字变化，未重复运行测试或启动验收服务。
- 两仓功能分支均已快进合并到 `integration/70-change-analysis` 并正常推送。随后使用实际 `git ls-remote` 核对，两仓远端 SHA 分别与上述本地实现提交相同。记录补充另作后端文档提交。
- 最终保留两仓在 `integration/70-change-analysis`；实现分支保留，不执行删除。

公开收尾结果及文档补充提交以 [#84 工单记录](https://github.com/arthuryin1314/change_dection_backend/issues/84) 为准。
