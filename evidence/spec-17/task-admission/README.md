# 任务受理与注销并发保护

后端 [#47（S12）](https://github.com/arthuryin1314/change_detection/issues/47) 对应 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) 的 D02、D03、D05。基准提交为 `bdfac6b4`。

## 并发顺序

1. 受理前在行锁外计算实际输入哈希。先后期按请求顺序保留。计算期间注销可以先完成，已认证的请求仍须在写入前重新确认账号存在。
2. 提交和注销先锁同一账号行。提交按影像 ID 升序锁定并重新读取本人影像及关联边界，再锁逻辑模型，选择精确版本。分类对比沿用分类准备锁和分类结果引用锁。历史删除沿用相同的分类准备锁。编辑和删除通过影像行锁与受理互斥。
3. 首次有效受理在同一事务中保存结果、必要作业及请求绑定。事务回滚时不留下绑定。对比提交成功后才启动编排。Worker 按作业的版本读取资产，两期、历史与合法重试保留同一精确版本。
4. 注销查到仍受保护的工作时返回 409，不取消任务。注销成功后，原会话访问资料接口返回 401。已独立记录、能够安全重试的普通清理不阻止注销。账号专属资源的完整清理范围由 [#48](https://github.com/arthuryin1314/change_detection/issues/48) 补齐。

只有分类对比使用 `request_id`。同账号、同标识、同输入返回原绑定，成功和失败均可重放。更改请求输入返回 409。失败后从专用重试接口提供新标识。不同标识是否复用取决于完整结果身份和在途状态。

锁外计算覆盖本次提交的原始输入。复用成功结果时仍执行原有的分类栅格像素检查或二值产物摘要校验，这些结果文件的检查仍会占用受理事务。结果较大时，同账号的其他提交、注销和相关影像编辑可能等待。

## F07 账号接口

两个接口均要求有效的 `Authorization: Bearer …`，无需请求体。响应必有整数 `code`、字符串 `message` 和 `data`。本次涉及的响应中，`code` 等于 HTTP 状态码，失败时 `data` 为 null。页面按状态码分支，向用户显示公开原因。

| 请求 | HTTP | 业务结果 |
| --- | --- | --- |
| `DELETE /api/users/deleteUser` | 200 | `data.id` 是注销账号的整数 ID，`data.deleted_images` 是本次删除的影像记录数，为非负整数。两项均必有 |
| 同上 | 409 | 受保护任务、必要清理或影响资源归属的提交尚待确认。保留会话，稍后可重试 |
| 同上 | 404 / 500 | 认证后账号已不存在，或注销操作失败。提交结果未确认时先核实会话 |
| `GET /api/users/info` | 200 | `data.id` 为整数，`username`、`telNum` 为字符串，`phone_verified`、`is_admin` 为布尔值。五项均必有 |
| 两个接口 | 401 | 令牌无效、失效或账号已注销 |

旧账号没有手机号验证时间时，`phone_verified` 为 false。资料接口从当前账号记录生成完整资料，不依赖客户端缓存是否已有这些字段。两接口均没有新增必填参数。

注销被阻止时，`message` 取以下公开原因之一。前端无需解析字符串来判断状态。

- 单期地物识别任务仍在处理或等待清理，请稍后再注销
- 单期地物识别正在补算面积，请稍后再注销
- 地物分类对比任务仍在处理，请稍后再注销
- 二值变化检测任务仍在处理或等待清理，请稍后再注销
- 资源变更的提交结果待核实，请稍后再注销

### 同一会话的实测顺序

[账号注销集成测试](../../../tests/accounts/test_account_closure_postgres.py) 通过真实登录取得隔离库账号的凭证。下列样例已替换账号标识、名称和电话。

单期识别未完成时调用 `DELETE /api/users/deleteUser`，随后用相同凭证调用 `GET /api/users/info`。

```json
{"code":409,"message":"单期地物识别任务仍在处理或等待清理，请稍后再注销","data":null}
```

```json
{"code":200,"message":"获取用户信息成功","data":{"id":7,"username":"示例用户","telNum":"139****0071","phone_verified":true,"is_admin":false}}
```

任务结束后再次注销，再用原凭证读取资料。

```json
{"code":200,"message":"注销成功","data":{"id":7,"deleted_images":1}}
```

```json
{"code":401,"message":"token过期或无效","data":null}
```

### Worker 输入副本

[Worker 集成测试](../../../tests/inference/test_inference_worker.py) 在隔离工作目录执行真实文件复制和内容验证，容器调用使用可控替身。单期与二值均在副本校验合格后使用独立副本，不再依赖原文件。

| 源文件变化时间 | 单期识别 | 二值检测 |
| --- | --- | --- |
| 复制前已缺失 | `WORKER_ERROR` | `INPUT_CHANGED` |
| 复制期间被改写，副本摘要不符 | `INPUT_CHANGED` | `INPUT_CHANGED` |
| 已通过副本校验后删除 | 继续执行 | 继续执行 |

影像写入服务为替换的 TIFF 和边界目录分配新名称，更新时持有影像行锁。受理既检查记录的版本信息，也比较实际文件身份、大小和时间。二值输入同时检查外部 `.msk` 的增删和内容。单期 Worker 只复制 TIFF，沿用原有输入约定。平台外部直接原位覆写并恢复时间戳不属于应用的替换流程，Worker 仍会对复制的内容进行摘要校验。

## 专项验证

| 条款 | 观察方式 |
| --- | --- |
| T06-07 | [账号接口](../../../tests/accounts/test_account_closure_postgres.py) 检查单期、对比准备、已失败但仍须清理的作业。[二值任务](../../../tests/binary_change/test_binary_change_tasks.py) 检查超时与必要清理。已确认归属的普通清理可以在账号注销后重试 |
| T06-08 | [三种任务受理](../../../tests/inference/test_task_admission.py) 暂停先行事务提交，观察 PostgreSQL 中另一请求实际等待先行事务。分别检验提交优先和注销优先，覆盖 ORM 与迁移两种初始化方式。对比用例事先完成两期识别，单独验证对比任务的阻塞效果 |
| T06-12 | [影像输入](../../../tests/image/test_task_inputs.py) 覆盖哈希中替换、锁前删除、保留大小和修改时间的同名替换、边界和外部掩膜变化。[历史删除](../../../tests/history/test_history_deletion_postgres.py) 覆盖准备期引用和删除的两种顺序。[账号接口](../../../tests/accounts/test_account_closure_postgres.py) 核对提交结果未确认时的阻塞和恢复后共享资产的归属 |
| T07-12 | [分类对比工作流](../../../tests/change/test_change_registry_workflow.py) 验证同一请求并发抵达、不同输入冲突、跨账号独立绑定、成功及失败重放、重试期间注销和在途候选转为终态 |
| T07-13 | [分类对比工作流](../../../tests/change/test_change_registry_workflow.py) 注入提交失败，确认没有绑定和可执行作业。再次提交时在第一期读取后切换生产版本，检查两期最终记录同一新版本。已受理任务的合法重试仍用原版本 |
| BR18 | [单期识别](../../../tests/identification/test_identification_results_postgres_integration.py) 暂停面积扫描，确认注销返回 409，扫描完成后可以注销，未新增推理作业。已缓存的面积可直接读取 |

独立面积统计在获得扫描名额后使用账号范围的 PostgreSQL 事务级共享咨询锁，再次读取结果并核实身份。注销方持有账号行锁后尝试取得同一把锁的独占模式，失败就返回 409。请求排队等待扫描名额时不占数据库连接。无需引入新服务或迁移数据库。

旧上传会话没有 `ownership_verified` 标记时，归属未确认的 `prepared` 和 `completing` 状态阻止注销。只有恢复流程已核实原始提交、剩余文件或图层可以独立重试时，才记录该标记并允许注销。恢复结束时移除标记。清理日志中已完成归属核实的普通 `cleanup_pending` 和注销自身生成的后续操作不阻止注销。

## 首次提交的运行记录

使用 `change-detection-web` 环境和[仓库检查脚本](../../../docs/backend-checks.md)。脚本验证本机维护库、随机库名和本次运行标记后，仅在一次性库中执行迁移与业务写入。专项结果与全量结果有重叠，不累加。

| 检查 | 结果 |
| --- | --- |
| `python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings` | 468 项通过，522 项因数据库或可选环境要求跳过。该轮在最后一组对比并发用例加入前执行 |
| `python -X utf8 scripts/verify_torch_free_backend.py tests -q --disable-warnings` | 939 项通过，53 项跳过。无 Torch Web 启停、迁移、PostgreSQL/PostGIS 验证和临时库清理通过。49 项需要真实 GPU 容器，4 项需要正式外部模型包，本次均未启用 |
| `ruff check --ignore E402 --output-format concise` | 对提交中新增或修改的 Python 文件检查通过 |
| `python -X utf8 -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped` | 31 个 Python 文件中尚有 9 条既有诊断，位于识别与分类对比 CRUD 的 SQLAlchemy `rowcount` 和布尔表达式推断。按文件、诊断内容及次数对照基准，无新增 |

隔离库验证使用项目脚本，本机沙箱无法访问 PostgreSQL 时在获准的本机环境运行。测试中用合成影像和受控容器验证受理、输入复制和结果处理。未执行前端请求序列联合验收。

## 审查修复与复验

首次提交 `4c4a88c5` 后，隔离库复现了两种问题。合并请求时，新请求可能在绑定转移后才关联到即将失效的记录。删除合并目标后，重放旧请求会触发唯一约束，并显示与账号注册有关的错误。

修复后，复用在途结果会持有共享行锁。合并方先保护目标结果，确认仍拥有旧任务并将其标记为合并，再转移绑定。原绑定因历史删除而消失、旧合并记录仍占用请求 ID 时，返回 409 和 `REQUEST_ID_CONFLICT`，提示使用新标识。首次提交和重试共用同一套重放及影像记录校验。测试夹具统一隔离了上传会话目录。

下列复验覆盖审查改动，结果有重叠。全量结果对应首次提交。

| 命令 | 结果 |
| --- | --- |
| `python scripts/verify_torch_free_backend.py --level daily tests/change tests/identification/test_identification_results_router.py -q` | 122 项通过，30 项等待隔离库验证 |
| `python scripts/verify_torch_free_backend.py --level postgres tests/change tests/inference/test_task_admission.py tests/identification/test_identification_results_postgres_integration.py -q` | 50 项通过，包括合并期间新请求到达、删除合并目标后的重放和三类受理的两种顺序 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/identification/test_identification_results_postgres_integration.py tests/binary_change/test_binary_change_tasks.py tests/history/test_history_deletion_postgres.py -k 'account_closure or area_scan or reference_and_deletion or binary_submission_rejects' -q --disable-warnings` | 14 项通过，临时库已清理 |

在独立进程以隔离配置导入账号注销、影像输入、推理队列、分类对比和二值检测服务，未加载 Router。按上文参数复查变更后的 32 个 Python 文件，Ruff 通过，mypy 保留同样的 9 条既有诊断。
