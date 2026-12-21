# S06A 公共工具、账号、短信归位

后端基准为 `3866a66055a899f75bcfb370f2b3c2a945918f43`。本次对照 US53、Q23–Q26、Q28、T02-11 及 AC09 中的后端目录、依赖和启动部分。[#39](https://github.com/arthuryin1314/change_detection/issues/39) [Spec #17](https://github.com/arthuryin1314/change_detection/issues/17)

## 源码与契约

- `router/users/` 迁至 `router/accounts/`，Web 入口直接加载 `routes.py`。`crud/users.py`、`schemas/users.py` 分别迁至同层的 `accounts/users.py`，现有密码重置模块迁至 `services/accounts/password_reset.py`。短信服务及供应商适配分别迁至 `services/sms/verification.py` 和 `services/sms/pnvs.py`。
- GeoServer、栅格渲染和存储、像元面积及矢量导出归 `utils/gis/`，令牌、密码及认证依赖归 `utils/security/`，共有 PDF 排版和报告图像读取归 `utils/report/`，HTTP 响应和公共异常归 `utils/web/`。内容哈希和日期解析保留独立模块。
- Web 异常处理器、推理排队和分割路由共同使用 `utils/web/errors.py` 的异常类型。屏蔽 `services.inference_runtime` 后，迁移前独立导入异常处理器报错，迁移后导入成功。工具层仍只有模型资产存储、模型上传请求依赖模型包服务，归 S07 处理。
- 对 Git 基准和迁移后工作区的 Python 源码抽取函数与方法 AST，比较时忽略所属文件和行号。生产源码 593 个定义逐项相同。禁用 dotenv、使用不可用的数据库地址，在无 Torch 的新解释器分别导出 OpenAPI。前后 62 个路径、65 项操作、29 个模式定义，排序序列化后的 JSON 字节一致，SHA256 为 `a3f070e1725b6cf16529e388bb92bbfbd5b539904e58f74d137b623d4b13aef9`。
- `utils/classification_contract.py`、`schemas/model_manifest.py`、`rs_runner/`、容器入口与复制清单保持原位置。Web、Worker、测试替身和现行文档中的相关引用已更新。

## 测试迁移对照

迁移前后各执行 `python scripts/verify_torch_free_backend.py --level daily --collect-only -q`。依据下表映射文件路径，63 份测试文件的 844 个节点 ID 及参数逐项一致。移动 13 份文件、162 项用例，保留每个用例。短信测试中引用 SQL 迁移的相对路径上移一级，保留 ORM 和迁移两条路径。

| 原路径 | 新路径 | 用例数 | 保留的行为 |
| --- | --- | ---: | --- |
| `tests/test_account_closure.py` | `tests/accounts/test_account_closure.py` | 3 | 缺失账号、事务失败和提交后清理 |
| `tests/test_account_flows_postgres.py` | `tests/accounts/test_account_flows_postgres.py` | 7 | 注册、换号、找回与短信配置组合 |
| `tests/test_account_interleaving_postgres.py` | `tests/accounts/test_account_interleaving_postgres.py` | 6 | 并发提交、会话与绑定版本一致性 |
| `tests/test_change_phone_postgres.py` | `tests/accounts/test_change_phone_postgres.py` | 18 | 换号、冲突、凭证消费与失败恢复 |
| `tests/test_password_reset_postgres.py` | `tests/accounts/test_password_reset_postgres.py` | 27 | 找回授权、旧会话失效与并发 |
| `tests/test_registration_roles_postgres.py` | `tests/accounts/test_registration_roles_postgres.py` | 35 | 注册、登录、角色、资料和改密 |
| `tests/test_sms_verification_postgres.py` | `tests/sms/test_sms_verification_postgres.py` | 21 | 短信限频、核验、独立连接消费和供应商失败 |
| `tests/test_classification_area.py` | `tests/gis/test_classification_area.py` | 8 | 分类面积、无效像元和块尺寸 |
| `tests/test_classification_result_lock.py` | `tests/gis/test_classification_result_lock.py` | 1 | 并发读写等待结果锁 |
| `tests/test_classification_storage.py` | `tests/gis/test_classification_storage.py` | 6 | 原子写入、栅格网格校验和失败清理 |
| `tests/test_pixel_area.py` | `tests/gis/test_pixel_area.py` | 12 | 像元面积参考值、窗口与不支持的网格 |
| `tests/test_change_report_pdf.py` | `tests/report/test_change_report_pdf.py` | 15 | 数字、字体、版面和 PDF 生成 |
| `tests/test_content_hash.py` | `tests/utils/test_content_hash.py` | 3 | 内容身份与缓存失效 |

## 验收记录

在 Windows 的无 Torch Web 环境中验证，使用 Python 3.11.17 和 pytest 9.1.1。脚本核实 PostgreSQL 实际库名与随机标记，启用 PostGIS 并运行迁移。Web 启停及 pytest 子进程使用该轮新建的隔离库，各轮结束后删库。短信接口测试使用供应商替身。

| 检查 | 命令或方法 | 结果 |
| --- | --- | --- |
| 定点无库 | `python scripts/verify_torch_free_backend.py --level daily tests/acceptance/test_backend_without_torch.py tests/gis tests/report tests/utils -q` | 54 项通过。 |
| 无库回归 | `python scripts/verify_torch_free_backend.py --level daily tests -q` | 415 项通过，429 项跳过。跳过包括 380 项隔离数据库、45 项真实 GPU 容器和 4 项正式 ZIP 用例。 |
| 隔离 PostgreSQL | 使用下列专项命令，然后定点复跑 `test_consumption_survives_a_deferred_registration_rollback` 和 `test_password_validation_does_not_log_submitted_values` | 初次沙箱连接超时，未建库。获准后首次专项 118 项通过，两个注册测试仍引用旧异常模块而失败。更新导入后两项复跑均通过。 |
| Web 启停和独立推理 Worker | 已有脚本运行应用 lifespan 和 `/openapi.json`，已有测试以新解释器启动推理 Worker 的 `--once`、`--recover-only`，并覆盖超时返回 503 | Web 启停通过。Worker 和队列超时共 6 项通过，覆盖 ORM 和迁移两种建表方式。子进程核对实际隔离库并确认未载入 Web 和 Torch。 |
| 最终隔离全量 | `python scripts/verify_torch_free_backend.py --level all tests -q` | 795 项通过、49 项跳过、0 项失败。与无库结果逐项对照，380 项由跳过转为通过，其余结果一致。45 项 GPU 容器及 4 项正式 ZIP 验收保持跳过。Web 启停、PostgreSQL 迁移和隔离库清理全部通过。 |
| 真实登录联调 | Chrome 使用既有前端构建、本地 Uvicorn 与隔离 PostgreSQL | 错误密码返回 400 并提示密码错误。随后用含 `!` 的正确密码登录返回 200，进入 `/database`，`/api/users/info` 返回匹配的身份。服务已关闭，隔离库已删除。 |
| 静态对照 | 对比迁移前后的涉及文件，Ruff 使用 `check --ignore E402`，mypy 使用 `--ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped` | Ruff 两边各有 10 条既有诊断，包含 `main.py` 的 4 条模型注册导入；mypy 两边各有 79 条 error 和 9 条 note。按迁移后的路径逐项核对，均无新增。 |

```powershell
python scripts/verify_torch_free_backend.py --level postgres tests/accounts tests/sms `
  tests/inference/test_inference_worker.py::test_standalone_cli_persists_failure_without_web_model_registration `
  tests/inference/test_inference_worker.py::test_preview_queue_wait_is_bounded_and_returns_explicit_unavailable -q
```
