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
