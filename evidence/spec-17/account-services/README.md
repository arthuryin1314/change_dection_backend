# S10 账号服务抽取

对照 [#45](https://github.com/arthuryin1314/change_detection/issues/45) 与 [Spec #17](https://github.com/arthuryin1314/change_detection/issues/17) 的 T05-01～05、T05-07 和 AC01 账号流程。后端基准为 `bd29aba0`。

## 行为与对应测试

| 业务 | 保留的行为 | 主要用例文件 |
| --- | --- | --- |
| 注册与登录 | 手机号和用户名唯一，默认普通用户，管理员选择有效，注册写入失败后凭证不能重用 | [注册和角色](../../../tests/accounts/test_registration_roles_postgres.py)、[管理权限](../../../tests/model/test_system_model_permissions.py) |
| 换绑 | 验证期间账号可能变化，写入前锁定并重新核对。号码冲突和事务回滚均不恢复已使用的短信凭证 | [换绑](../../../tests/accounts/test_change_phone_postgres.py)、[并发写入](../../../tests/accounts/test_account_interleaving_postgres.py) |
| 登录后改密 | 核验原密码和会话版本，成功后原有会话失效 | [注册和角色](../../../tests/accounts/test_registration_roles_postgres.py)、[服务测试](../../../tests/accounts/test_credentials.py) |
| 找回密码 | 重置授权只可使用一次，过期、换号或换回原号后均不可用。保存失败时回滚密码和授权变更 | [找回密码](../../../tests/accounts/test_password_reset_postgres.py) |
| 短信与跨流程 | 跨用途、跨号码及旧绑定凭证不可用。并发消费只允许一次，账号角色和资料保持一致 | [短信验证](../../../tests/sms/test_sms_verification_postgres.py)、[账号流程](../../../tests/accounts/test_account_flows_postgres.py) |

## 验证环境

Windows，Python 3.11.17，无 Torch Web 环境。数据库检查使用项目脚本创建的独立 PostgreSQL/PostGIS 库，校验实际库名和本轮随机标记。短信供应商使用项目的 `FakePnvs`，不发送真实短信。

## 检查记录

所有命令在后端根目录执行。各轮有重叠用例，结果分别统计。

| 命令 | 结果 |
| --- | --- |
| `python scripts/verify_torch_free_backend.py --level postgres tests/accounts/test_registration_roles_postgres.py tests/accounts/test_change_phone_postgres.py -q` | 首轮 53 项通过，临时库已删除 |
| `python scripts/verify_torch_free_backend.py --level daily tests -q` | 523 项通过，跳过隔离库 501 项、真实 GPU 容器 49 项及正式模型包 4 项 |
| `python scripts/verify_torch_free_backend.py tests -q` | 1,024 项通过，跳过真实 GPU 容器 49 项及正式模型包 4 项。无 Torch Web 启停、迁移、删库通过。测试清理期间的人工干预见下文 |
| `python scripts/verify_torch_free_backend.py --level postgres tests/accounts tests/sms -q` | 审查修正后 125 项通过，按标签排除 7 项无库测试。Web 启停、迁移和删库均通过 |
| `python scripts/verify_torch_free_backend.py --level daily tests/accounts/test_credentials.py -q` | 修正后独立服务测试 4 项通过 |
| `python -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped router/accounts/routes.py services/accounts crud/accounts tests/accounts tests/acceptance/test_backend_without_torch.py` | 19 个文件通过。Ruff 检查本次修改的 Python 文件也通过 |

全量回归运行期间，审查修正了会话与绑定版本的变量名、密码写入函数名和服务测试的替身位置。上表的 125 项数据库专项与 4 项服务测试在修正后重新运行。

分类对比用例清理临时 schema 时，隔离库中的空闲事务阻塞了 `DROP SCHEMA`。核对本轮库名、标记和阻塞关系后，仅断开该空闲测试连接，全量回归继续并通过。另用新库执行 `python scripts/verify_torch_free_backend.py --level postgres tests/change/test_change_registry_workflow.py::test_comparison_reports_after_ready_while_before_prepares_and_then_infers -q`，自动建表与迁移两项均通过，无需干预。未改动分类对比代码。

在基准和抽取后分别导入 `main.app`，对 `app.openapi()` 使用 `json.dumps(..., sort_keys=True)` 序列化并取 SHA256。完整文档一致，单独筛选的 15 个 `/api/users/` 路径也一致。新进程直接导入注册、换绑、登录与改密、密码重置模块，未加载 Router。

## 页面联调

前端基准 `0568168`。用 Vite 临时构建页面，在无头 Chrome 中访问本机 FastAPI 和独立 PostgreSQL 库。页面使用真实接口，短信服务保留验证和凭证消费逻辑，仅替换外部供应商。此项使用本地临时验收脚本，不属于仓库常规测试集。

1. 从注册页创建普通用户，密码包含 `!`，自动登录后资料显示手机号已验证。
2. 在个人资料中换绑，输入错误的当前密码，接口返回 400，页面提示“当前密码错误”。改正密码后沿用同一验证码成功换绑，账号 ID 保持不变，资料显示新号码。
3. 登录后改密，页面跳回登录，原会话访问资料返回 401。用新手机号和新密码登录成功。
4. 从找回密码页验证新号码并重置密码。重置前的会话访问资料返回 401，原密码登录返回 400，页面提示“密码错误”。再次使用新密码登录，账号 ID 与注册时一致。

上述流程通过。浏览器、前端预览和验收后端已关闭，临时库已删除。未连接真实短信供应商。
