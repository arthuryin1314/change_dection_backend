# #96 跨入口并发、自动化回归与配置切换

前端仓库同号工单的记录见 [#96 分类对比矩阵与转移图耗时](ticket-96-transition-acceptance.md)。

2026-12-16 按 [#88](https://github.com/arthuryin1314/change_dection_backend/issues/88) 的 T1～T8 和 [#96](https://github.com/arthuryin1314/change_dection_backend/issues/96) 第 3.2 节验收。所有账号均为隔离样本，PNVS 由 HTTP 传输替身响应。下文的 A、B 表示同一账号先后使用的两个号码，下标表示绑定版本。

## 复跑组合场景

在后端仓库的无 Torch Web 环境执行。脚本需要创建临时数据库和启用 PostGIS 的权限。它先验证应用启动与关闭，随后运行真实 FastAPI 路由、鉴权和独立 PostgreSQL 事务，最后删除临时库。

```powershell
python -X utf8 scripts/verify_torch_free_backend.py -q tests/accounts/test_account_interleaving_postgres.py tests/accounts/test_account_flows_postgres.py tests/accounts/test_password_reset_postgres.py tests/accounts/test_change_phone_postgres.py tests/accounts/test_registration_roles_postgres.py tests/sms/test_sms_verification_postgres.py
```

在前端仓库执行。组件测试保留表单、路由、登录状态和请求拦截器，在 Axios 适配器处替换网络。

```powershell
node --test --test-concurrency=1 tests/accountRoles.test.mjs tests/authExpiry.test.mjs tests/passwordRules.test.mjs
```

## 事务顺序与结果

[交错提交测试](../tests/accounts/test_account_interleaving_postgres.py) 中的 `test_password_reset_commits_before_an_authenticated_phone_change` 按以下信号控制顺序。超时仅用于发现阻塞。

1. 登录已验证的 A₁，为 A₁ 取得重置授权，并为未占用的 B 取得换号验证码。记录绑定、验证时间和会话版本。
2. 换号请求通过鉴权、当前密码和号码占用检查，进入 PNVS 核验。替身发出到达信号，暂停返回核验结果。
3. 另一请求提交重置并收到 200。独立连接读到会话版本加一，号码、绑定版本和验证时间不变。此时才放行换号核验。
4. PNVS 返回通过，旧换号请求收到 401「token过期或无效」。再次独立读取仍是 A₁，旧会话读取资料返回 401，旧密码登录失败。用新密码登录 A、新验证码换到 B，再用 B 和新密码登录，账号 ID 不变。

| 场景与样本 | 操作与预期 | 实测 |
| --- | --- | --- |
| 换号先提交 | 分别保留 A 的旧码和旧授权，换到 B 后尝试找回 | 两次均要求重新验证。A 不能登录，B 可用原密码登录，再通过 B 找回并登录同一账号 |
| A₁ → B₂ → A₃ | 两组样本各保留一份未使用的旧码或重置授权，换回原号后在有效期内提交 | 按原请求标识读到第一组仍待核验，第二组短信结果已消费、授权仍在。两组凭据都未过期，版本为 1，当前绑定版本为 3。两次均被拒，原密码仍有效 |
| 重置授权竞争 | 两个独立请求使用同一授权，另测同账号两份有效授权 | 每组均一次 200、一次 400，仅赢家的新密码可登录。两份授权的前置状态由隔离库构造，避免重发替换旧请求 |
| 号码唯一性 | 两个不同的注册请求各自核验并在数据库写入前排队，再解除表锁。另测两次换号及注册与换号双向抢占 | 号码只有一个归属。注册和换号分别先提交时，另一方均收到 409，没有残留注册或部分换号 |
| 核验结果单次使用 | 注册、换号、签发重置授权各并发提交同一短信请求。另在短信服务或授权签发处用独立连接竞争同一份已核验结果 | 三个入口各只有一次成功。换号的两次消费一成一败，失败方收到 `reapply`，持久状态为 `consumed`。实际换号提交失败后仍为 `consumed` |
| 已消费后本地写入失败 | 让注册、换号、签发授权分别在提交时失败，解除故障后重放 | 不新增账号或登录凭证，换号保留原绑定，授权表不留半成品。旧结果不能重放，重新申请并验证可继续 |
| 密码保存失败 | 在密码更新提交时注入故障，复查原会话并重试 | 原会话和原密码有效，新密码无效。短信核验结果仍不可重放，原重置授权随事务回滚，解除故障后可成功保存一次 |

单项并发和回滚复用 [注册](../tests/accounts/test_registration_roles_postgres.py)、[换号](../tests/accounts/test_change_phone_postgres.py)、[重置](../tests/accounts/test_password_reset_postgres.py) 和 [短信服务](../tests/sms/test_sms_verification_postgres.py) 测试。

## T1～T8 对照

| 项目与原证据 | 本次操作 | 验收结果 |
| --- | --- | --- |
| T1 [密码规则与菜单改密](ticket-89-acceptance.md) | 重跑登录、注册、菜单改密和找回表单，浏览器实际提交含空格及特殊字符的密码 | 合规的 6、20 位通过，5、21 位及缺字母或数字的输入被拒。旧长密码仍可验证，特殊字符按原样提交 |
| T2 [找回流程](ticket-95-acceptance.md) | 浏览器从登录页进入，等待重发、错码后更正，先提交不一致和相同密码，再成功重置并返回登录 | 失败可重试，成功后新密码可登录。登录与找回页面在 1440、375、320 像素宽度检查时控件没有重叠或越界。返回、刷新与重发另见 #95 |
| T3 [注册](ticket-92-acceptance.md) | 普通用户、管理员分别注册、自动登录并重新登录，重跑缺码、错码、过期和号码冲突 | 失败未创建账号。成功后验证状态及身份正确，模型诊断对普通用户返回 403，对管理员返回 200 |
| T4 [资料](ticket-90-acceptance.md)与[换号](ticket-94-acceptance.md) | 仅改用户名，再验证换号前后身份、数据、原号码登录和冲突处理 | 改名不发短信，成功换号保留原账号及访问权限，原号登录失败。错误证明、已占号码或绕过换号流程不能改绑定 |
| T5 [找回接口](ticket-95-acceptance.md) | 在注册、换号、找回之间分别交换请求标识和验证码数字，重跑跨号码、未验证、未知号码、过期和重放 | 六个方向的错误标识均被拒，未请求 PNVS。保留正确标识、换用其他用途的数字时，即使替身返回通过，仍提示错码，改正后成功。未验证或未知号码不发信。旧核验响应不能覆盖新号码、签名和输入 |
| T6 [会话](ticket-95-acceptance.md) | 两个独立 Chrome 上下文登录并读取资料，第三个上下文重置，原两端重新读取资料 | 两端均从 200 变为 401，清除登录状态并回登录页。表单测试另验证授权本地到期或服务端拒绝时仍保留原登录 |
| T7 [升级](ticket-90-acceptance.md) | 全新建表和带历史数据依次执行 016、017、018，各跑两种身份的注册、登录、资料、换号和找回 | 四组流程通过。已有密码哈希、身份、影像、历史、模型版本保留。旧账号未被自动标记为已验证 |
| T8 [短信配置](ticket-91-acceptance.md) | 在[组合测试](../tests/accounts/test_account_flows_postgres.py)中重载同一应用，分别检查三种用途的发码、核验和签名 | 方案、号码、请求标识一一对应，发送模板、签名与回执匹配。切换方案后旧请求须重发。缺配置或超时返回 503，限频返回 429，核验未通过可纠正，密码登录仍可用 |

## 浏览器与配置对照

两次独立运行使用同一份前端生产构建、本机 FastAPI 应用、一次性 PostgreSQL 和 PNVS 替身。每次实际注册、换号、找回，分别检查三个页面所显示的签名与该用途的配置一致。

| 配置与身份 | 注册、换号、找回签名 | 结果 |
| --- | --- | --- |
| A，普通用户，桌面注册 | 验收AREGISTRATION、验收ACHANGE_PHONE、验收APASSWORD_RESET | 三处匹配，绑定版本从 1 到 2，会话版本从 0 到 1 |
| B，管理员，窄屏注册 | 验收BREGISTRATION、验收BCHANGE_PHONE、验收BPASSWORD_RESET | 三处匹配，身份保留，绑定和会话版本各加一 |

本次修复了旧会话的 401 迟到导致新登录丢失的问题。复现步骤是先挂起旧资料请求，完成找回并用新密码登录，再返回旧请求的 401。修复前会跳回登录页，修复后只有携带当前登录凭证的请求能触发全局退出。新会话的路由和持久登录状态保持不变。

## 检查范围

- 前端全量串行执行 `node --import jiti/register --test --test-concurrency=1 tests/*.test.mjs`，294 项通过。账号专项 58 项通过。类型检查、两份改动文件的 ESLint 和 Oxlint、生产构建通过。Vite 仍提示部分分块超过 500 kB。
- 后端审查前运行 `python -X utf8 scripts/verify_torch_free_backend.py tests -q -rs`，866 项通过，75 项跳过，跳过项依赖 Torch、真实 GPU 容器或正式模型包。账号专项分两次运行，共 113 项通过。无 Torch 应用启动与关闭通过。
- 审查后复跑 6 项提交顺序及竞争测试、7 项流程及配置测试和 2 项换回原号测试，15 项全部通过。新增换号核验结果竞争用例并加强提交失败断言后，换号文件 18 项全部通过。4 个变更测试文件通过 Ruff 和 mypy（含未标注类型的函数体检查）。审查后只复跑受影响的专项。
- 两组 Chrome 联调通过。临时服务已关闭，隔离库已删除。浏览器检查未在请求网址、浏览器历史状态、持久及会话存储或控制台中发现所用密码、验证码或重置授权。

原号验证 #93 未接入用户入口，本次不适用。未发真实短信，实收签名、送达和云端核验留给 #97。沿用 #95 的限制，云端超时期间，只有已验证号码会调用 PNVS，因此不同号码的错误反馈和耗时可能有差异。
