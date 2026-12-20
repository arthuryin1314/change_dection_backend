# S09B 影像与资源清理归位

[#44](https://github.com/arthuryin1314/change_detection/issues/44) 对应 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) 的 T02-11、T06-01 和 AC09 后端部分。迁移基准为 `9bb00b3ae6bff5092b856b3fe737e27fb57031ee`。沿用 [#43 的提交与恢复规则](../image-commit-recovery/README.md)。

## 代码归属

| 原路径 | 迁移后 | 职责 |
| --- | --- | --- |
| `router/image/images.py` | `router/image/routes.py` | HTTP 参数、认证依赖、错误映射和响应。目录分页直接调用 CRUD。 |
| `schemas/images.py` 和路由中的表单字段 | `schemas/image/contracts.py` | 上传会话、分片文件、创建与编辑表单、影像响应。保留 multipart 字段别名及必填规则。 |
| `crud/images.py` | `crud/image/records.py` | 影像、边界和资源引用查询及写入。 |
| `router/image/upload_sessions.py` | `services/image/upload_sessions.py`、`errors.py` | 分片、上传会话、锁、过期清理及共享异常。 |
| `router/image/image_lifecycle.py` 和影像路由中的版本判断、旧图层兼容 | `services/image/lifecycle.py` | 影像读写、图层发布、事务与账号影像删除准备。 |
| `router/image/image_lifecycle.py` 中的锁和查询 | `crud/resource/cleanup.py` | 清理记录的事务锁与二值结果行锁。 |
| 同一文件中的清理与恢复 | `services/resource/cleanup.py`、`recovery.py` | 清理记录、文件和图层回收、提交结果核实、启动恢复与定时重试。 |

`main.py` 在启动时先恢复遗留记录，再启动上传临时目录和资源清理任务，关闭时停止两项任务。历史删除和二值任务直接调用资源服务，账号注销分别调用影像和资源服务。GeoServer 仍由 `utils/gis/geoserver.py` 访问。数据库表、影像存放位置、会话和清理记录格式不变。

## 测试迁移

在后端根目录使用无 Torch Web 环境，迁移前后执行 `python -X utf8 -m pytest --collect-only -q -p no:cacheprovider`。按下表替换文件路径，逐项比较测试名称、参数和出现次数。

| 原路径 | 新路径 | 保留用例数 | 核对内容 |
| --- | --- | ---: | --- |
| `tests/test_images_router.py` | [tests/image/test_images_router.py](../../../tests/image/test_images_router.py) | 23 | 目录分页、版本校验、分片上传、创建编辑、错误响应与重放 |
| `tests/test_upload_sessions.py` | [tests/image/test_upload_sessions.py](../../../tests/image/test_upload_sessions.py) | 5 | 会话恢复、分片与锁、过期清理 |
| `tests/test_image_lifecycle.py` | [tests/resource/test_image_lifecycle.py](../../../tests/resource/test_image_lifecycle.py) | 6 | 删除与注销、越界保护、边界回滚、图层重试 |
| `tests/test_image_commit_recovery_postgres.py` | [tests/resource/test_image_commit_recovery_postgres.py](../../../tests/resource/test_image_commit_recovery_postgres.py) | 14 | #43 增补的回执丢失、仅编辑边界、旧记录、定时恢复和并发保护 |

工单原列的 3 份文件与 #43 新增的 1 份文件共 48 项。迁移前后均为 64 份测试文件，原有 858 项全部保留，无拆分、替换或减少。[独立导入测试](../../../tests/acceptance/test_backend_without_torch.py) 增加 `services.binary_change_tasks` 和 `services.history_deletion` 两组参数。迁移前这两个入口会加载影像路由，迁移后新解释器分别导入服务时没有加载路由模块。审查后又增加 3 项 HTTP 校验顺序回归，最终收集 863 项。

## 验收结果

以下参数接在 `python -X utf8 scripts/verify_torch_free_backend.py` 后。数据库检查先核对临时 PostgreSQL 库名及本轮随机标记，启用 PostGIS，运行真实 Web 启停及迁移。首次在沙箱内连接超时，未建库。随后在本机环境运行隔离验收。

| 检查 | 参数 | 结果 |
| --- | --- | --- |
| 迁移前 #43 基准 | `--level postgres tests/test_image_commit_recovery_postgres.py -q` | 14 项通过 |
| 迁移后专项 | `--level postgres tests/resource/test_image_commit_recovery_postgres.py tests/test_history_deletion_postgres.py tests/test_binary_change_tasks.py -k "image_commit_recovery or history_deletion or binary_history_cleanup" -q` | 26 项通过，68 项未选中 |
| 审查前无库回归 | `--level daily tests -q` | 417 项通过，443 项跳过，其中 394 项需要隔离库 |
| 审查前全量回归（`94aa9a97`） | `--level all tests -q` | 811 项通过，49 项跳过，0 项失败，用时 322.13 秒 |
| 审查后影像与清理 | `--level daily tests/image tests/resource/test_image_lifecycle.py -q` | 37 项通过 |
| 审查后恢复与二值加锁 | `--level postgres tests/resource/test_image_commit_recovery_postgres.py tests/test_binary_change_tasks.py -k "image_commit_recovery or binary_history_cleanup" -q` | 20 项通过，68 项未选中 |

全量回归包含无 Torch Web 启停、迁移和独立 Worker 入口检查。未启用真实 GPU 容器和外部正式模型包，分别跳过 45 和 4 项。各轮临时库均已删除。审查后复跑受影响的专项和浏览器联调，未重复全量。

专项覆盖 #43 的 14 项恢复用例、[历史删除的 6 项用例](../../../tests/test_history_deletion_postgres.py)，以及[二值历史清理](../../../tests/test_binary_change_tasks.py)的 6 项参数组合。分别核对提交和回滚后重启恢复的结果，以及旧清理任务重试时保留同输入重新生成的文件。GeoServer 发布和删除故障使用测试替身。

另用本机无头 Chrome、现有前端构建和临时 Uvicorn 服务联调。启动前在临时目录放入旧补偿记录，启动后确认无引用的文件已清理，仍被引用的源文件保留。使用隔离账号登录后，清空影像名称可见校验提示，补填后编辑成功并刷新列表。取消删除未发出删除请求，确认后仅发出一次，列表记录、对应 TIFF 和三份边界文件均已移除，清理目录无残留记录。服务已关闭，临时库已删除。此项使用本地临时脚本和样例文件，未连接实际 GeoServer。

## 契约和静态检查

- 审查发现表单改用依赖注入后，同一请求含多处错误时，表单错误可能先于认证和路径错误返回。新增的 `test_image_form_errors_preserve_authentication_and_path_priority` 三组参数均先失败。调整依赖顺序，并将编辑路径参数与表单一同解析后，缺少认证时先报 `Authorization`，已认证但路径和表单均无效时先报 `image_id`。对比基准和修复后的 8 组异常请求，HTTP 状态码及完整错误消息一致。
- 在两个独立解释器中将 `DATABASE_URL` 指向不可用地址，比较 `json.dumps(app.openapi(), sort_keys=True)`。62 个路径、65 项操作和 29 个模式定义的序列化内容逐字节一致，SHA256 为 `9c857cdc7f5f993ea622d62dcefc32082bacc18a41c513cc2c5d59b8e10e3a28`。
- 对迁移模块、直接调用方和相关测试执行 `python -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped` 和 `ruff check --ignore E402 --output-format concise`。两项检查仍返回非零。mypy 前后均有 55 条错误，按诊断内容和次数对照无新增。Ruff 从 6 条减至 4 条，保留 `main.py` 原有的 ORM 注册导入提示。
