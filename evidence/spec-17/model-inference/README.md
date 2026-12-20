# S07 模型与推理归位

[#41](https://github.com/arthuryin1314/change_detection/issues/41) 对应 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) 的 T01-08、T02-11、T02-12、T05-06 和 T05-07 模型权限部分。基准为 `578b1ca68629d23f6e51dcbbf359bf894cac9165`。保留现有 URL、ORM 表结构、模型包契约、Worker 入口和运行目录。

## 代码路径和职责

| 原路径 | 现路径与边界 |
| --- | --- |
| `router/ml_models.py` | `router/model/routes.py` 处理 HTTP 和认证依赖，保留目录、摘要及诊断的简单查询。重试、切换、下线、删除、上传和更新的业务判断由 `services/model/registry.py` 负责。 |
| `utils/model_permissions.py`、`utils/model_upload_request.py` | `router/model/permissions.py`、`router/model/upload.py` 处理管理员依赖、请求大小上限和 HTTP 错误。仍在管理员身份通过后才消费上传表单。 |
| `schemas/ml_models.py`、路由中的表单及查询参数校验 | `schemas/model/contracts.py` 定义列表参数、上传表单、目录编辑和响应结构。新模型与追加版本的字段约束、错误顺序保留。 |
| `schemas/model_manifest.py`、`utils/classification_contract.py` | `schemas/model/manifest.py`、`schemas/model/classification.py`。同步更新 `model_worker/runtime.py` 的只读复制清单、`container_entry.py`、`rs_runner/__init__.py`、配置、脚本及跨业务导入，仍复制 `rs_runner/alignment.py`。 |
| `services/model_packages.py`、`utils/model_asset_storage.py` | `services/model/packages.py` 解析 ZIP 并计算身份，`services/model/storage.py` 存放和读取私有资产。 |
| `services/model_registry.py`、`model_worker/worker.py` 内的构建状态处理 | `services/model/registry.py` 管理不可变版本与生产指针，`services/model/builds.py` 负责认领、阶段提交、发布与中断恢复。构建与推理共用 `model_worker/runtime.py` 的阻塞调用及资产还原校验。 |
| `crud/ml_models.py`、`crud/system_models.py` 以及路由、服务和构建进程中的 SQL | `crud/model/legacy.py`、`crud/model/catalog.py`、`crud/model/builds.py` 负责旧模型、目录、版本、引用及构建记录。生产切换和提交沿用先锁模型的顺序。 |
| `services/inference_runtime.py`、`services/queued_inference.py`、`utils/inference_failures.py` | `services/inference/queue.py` 维护运行入口和队列，`services/inference/errors.py` 维护推理错误。排队服务抛出业务异常，识别和分类对比路由复用 `router/identification/errors.py` 转换 HTTP 状态。 |
| `inference_worker/worker.py` 内的作业事务，两个 Worker 原有锁操作 | `services/inference/execution.py` 管理认领、所有权、恢复及结果提交。`crud/inference/jobs.py` 和 `locks.py` 负责作业与会话锁。进程保留容器、GPU、工作目录和文件操作。 |
| 识别、二值检测的任务操作 | 通用作业读写归 `crud/inference/`，分类结果和二值产物仍归各自 CRUD。识别输出字段使用 SQLAlchemy 的 `Mapped` 标注，核对 PostgreSQL 建表及索引 SQL 与基准一致。 |

## 测试收集对照

在基准及当前版本使用 `python -X utf8 scripts/verify_torch_free_backend.py --level daily --collect-only -q`，按完整 pytest 节点名（含参数）比较。下表文件原来均直接位于 `tests/`，文件名保持不变。工单的 19 个文件和 [#37](https://github.com/arthuryin1314/change_detection/issues/37) 新增的两份外部 ZIP 测试共 364 项。目录过滤测试按其实际调用的模型目录接口归入 model，Runner 与双时相对齐测试归入 inference。

| 原文件名 | 新目录 | 原项数 | 现项数 |
| --- | --- | ---: | ---: |
| [test_binary_worker.py](../../../tests/inference/test_binary_worker.py) | `tests/inference/` | 6 | 6 |
| [test_change_alignment.py](../../../tests/inference/test_change_alignment.py) | `tests/inference/` | 12 | 12 |
| [test_inference_containers.py](../../../tests/inference/test_inference_containers.py) | `tests/inference/` | 16 | 16 |
| [test_inference_jobs.py](../../../tests/inference/test_inference_jobs.py) | `tests/inference/` | 3 | 3 |
| [test_inference_output_spatial.py](../../../tests/inference/test_inference_output_spatial.py) | `tests/inference/` | 30 | 30 |
| [test_inference_worker.py](../../../tests/inference/test_inference_worker.py) | `tests/inference/` | 92 | 98 |
| [test_rs_runner.py](../../../tests/inference/test_rs_runner.py) | `tests/inference/` | 42 | 42 |
| [test_external_model_package_containers.py](../../../tests/model/test_external_model_package_containers.py) | `tests/model/` | 8 | 8 |
| [test_external_model_packages.py](../../../tests/model/test_external_model_packages.py) | `tests/model/` | 4 | 4 |
| [test_inference_catalog.py](../../../tests/model/test_inference_catalog.py) | `tests/model/` | 4 | 4 |
| [test_model_asset_storage.py](../../../tests/model/test_model_asset_storage.py) | `tests/model/` | 2 | 2 |
| [test_model_build_worker.py](../../../tests/model/test_model_build_worker.py) | `tests/model/` | 16 | 16 |
| [test_model_deletion_references_postgres.py](../../../tests/model/test_model_deletion_references_postgres.py) | `tests/model/` | 5 | 5 |
| [test_model_package_tutorial_examples.py](../../../tests/model/test_model_package_tutorial_examples.py) | `tests/model/` | 2 | 2 |
| [test_model_package_upload_postgres.py](../../../tests/model/test_model_package_upload_postgres.py) | `tests/model/` | 28 | 28 |
| [test_model_packages.py](../../../tests/model/test_model_packages.py) | `tests/model/` | 37 | 37 |
| [test_model_worker_containers.py](../../../tests/model/test_model_worker_containers.py) | `tests/model/` | 21 | 21 |
| [test_model_worker_preflight.py](../../../tests/model/test_model_worker_preflight.py) | `tests/model/` | 10 | 10 |
| [test_model_worker_profiles.py](../../../tests/model/test_model_worker_profiles.py) | `tests/model/` | 7 | 7 |
| [test_system_model_catalog_postgres.py](../../../tests/model/test_system_model_catalog_postgres.py) | `tests/model/` | 11 | 11 |
| [test_system_model_permissions.py](../../../tests/model/test_system_model_permissions.py) | `tests/model/` | 8 | 8 |

全仓 904 → 930 项，新增 26 项。逐项映射上述路径，独立导入参数 `services.queued_inference` 改为 `services.inference.queue`，分割接口的 3 个错误参数增加业务异常类型，原状态码和提示保留。没有删减、合并或用跳过替代原用例。修正了测试的工作目录、栅格样例路径、生产切换的锁观察点和对齐诊断的日志来源。

- [上传表单](../../../tests/model/test_upload_validation.py)新增 4 项，检查重复字段、扩展名、新增与追加互斥、无效 ZIP 的报错顺序。
- [独立导入](../../../tests/acceptance/test_backend_without_torch.py)新增 3 项，覆盖目录、构建和推理执行服务。[分割接口](../../../tests/identification/test_segment_router.py)新增清理冲突 409。
- [排队等待](../../../tests/inference/test_queue.py)新增 2 项，覆盖轮询释放事务、旧记录无错误详情。[所有权竞争](../../../tests/inference/test_inference_worker.py)新增 6 项。
- [独立进程](../../../tests/inference/test_standalone_workers.py)新增 10 项。迁移和 ORM 两种建表方式各运行受控单期、受控双时相、正式单期、正式双时相和中断恢复。复用 [run_standalone_cli](../../../tests/support/inference.py)，子进程先核对隔离库身份，再运行真实模块入口，断言没有加载 Web 应用或 Torch。受控场景只替换外部容器和设备命令。

## 验收环境与命令

使用 Python 3.11.17 无 Torch 环境。只读核对本机维护库、PostgreSQL 15.13 及 PostGIS 3.5.2。按[分级检查](../../../docs/backend-checks.md)由脚本创建临时库，校验实际库名及本轮标记后运行迁移、测试和清理。未向业务库写入。按[发布清单](../model-archive/releases.json)将四个当前归档 ZIP 的路径传入 `WORKER_XCEPTION_PACKAGE`、`WORKER_LCD_PACKAGE`、`WORKER_HANET_PACKAGE`、`WORKER_CHANGER_PACKAGE`。

```powershell
python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings --tb=short
python -X utf8 scripts/verify_torch_free_backend.py --level all tests -q --disable-warnings --tb=short
python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/inference/test_inference_worker.py tests/binary_change/test_binary_change_tasks.py -k "late_worker or lost_acknowledgement or orphan_published or production_switch_while" -q --disable-warnings --tb=short
python -X utf8 -m scripts.model_worker_preflight --run-config-dir .idea/runConfigurations
$env:RUN_CONTAINER_INTEGRATION='1'
python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/inference/test_standalone_workers.py -k formal -q --disable-warnings --tb=short
```

- 两版分别解析 23 份 ZIP，逐项比对发布清单的 ZIP SHA256、权重文件 SHA256 和版本号。比对迁移前后的包、权重、配置、Manifest 身份及匹配环境，全部一致。未挂载模型开发源码，未改批准配置、原 ZIP 或生产资产。
- 基准与当前应用的 OpenAPI 按键排序后完全相同。以 PostgreSQL 方言编译分类结果表及索引，输出一致。
- [#40 的旧记录行为](../detection-modules/README.md)沿用 [识别恢复](../../../tests/identification/test_identification_results_postgres_integration.py) 和 [分类对比心跳](../../../tests/change/test_change_results_postgres_integration.py) 验证。仅过期且没有推理作业的旧识别记录可被恢复。分类对比核对阶段和心跳跨会话持久化。推理作业沿用会话锁，未引入新的计时租约。
- [推理 Worker](../../../tests/inference/test_inference_worker.py) 在旧执行者持锁时验证第二个执行者不可认领，仅中断测试库中该作业的锁连接，再验证替代者认领、旧执行者迟到无法发布。两种建表方式均实测。构建与推理在丢失提交确认后仍保留成功记录。版本切换覆盖 [排队中的二值任务](../../../tests/binary_change/test_binary_change_tasks.py) 和原版本历史追溯。
- 无库回归 471 项通过，459 项因环境条件跳过。全量回归 881 项通过，49 项需要显式启用的容器测试跳过。Web 启停、迁移和隔离库清理通过。全量含[账号角色及模型权限](../../../tests/accounts/test_registration_roles_postgres.py)、[删除引用](../../../tests/model/test_model_deletion_references_postgres.py)和[上传回滚与确认丢失](../../../tests/model/test_model_package_upload_postgres.py)。
- 审查前的真实 GPU 专项（`429ff9e2`）4 项通过，6 项按名称筛除。使用项目批准镜像，在 RTX 5060 Ti 上由独立构建进程完成归档 Xception 1.0.0 和 LCD-Net 1.1.0 的小样验证，再由独立推理进程消费业务作业。单期核对六类范围、面积成功、62 个有效像素。双时相通过下载接口核对二值输出、61 个共同有效像素、CRS 和 NoData。首次单期面积校验暴露测试图横坐标与 EPSG:4528 不匹配，新用例使用该带正确的假东坐标，未放宽断言。
- 正式包运行使用隔离库和项目批准配置，未向生产队列提交作业，未操作前端页面，未逐个执行全部模型预测或评估精度。

## 已登记版本和历史资产

只读预检按 PyCharm 两份实际启动配置匹配 Manifest、框架、CUDA、依赖和固定镜像。14 个生产版本均通过构建及推理配置检查，推理配置仍保留 3600 秒超时。另在本机只读事务内查询所有有存储键的版本，按每条记录的资产索引重算包身份，并读取索引文件逐一核对大小与 SHA256。20 条记录的 239 个索引项全部一致。

20 个版本中有 17 个与[归档](../model-archive/releases.json)的版本、整包身份、权重、代码配置和 Manifest 全部相符，包含全部 14 个生产版本。另 3 个非生产版本与同版本归档 ZIP 的权重相同，但以下文件不同。运行时仍按原索引还原，不以同名 ZIP 替换旧资产。

| 已登记版本 | 登记状态 | 与归档不同的文件 |
| --- | --- | --- |
| Changer 1.0.0 | AVAILABLE | `adapter.py` |
| EMCAD 1.0.0 | VALIDATION_FAILED | `emcad_compat_timm.py`、`environment.yml`、`lib/decoders.py`、`lib/pvtv2.py` |
| SelfReg-UNet 1.0.0 | VALIDATION_FAILED | `environment.yml`、`network/swin_transformer_unet_skip_expand_decoder_sys.py`、`selfreg_compat_timm.py` |

## 审查后复核

以下结果对应代码提交 `bf6e71d5`。无库和全量统计也采用这个版本。

- 旧执行者在提交 RUNNING 后失锁，替代者可能先完成。扩展测试后两种建表方式都复现了旧执行者误删新的分类栅格或留下自己工作目录的问题，首次 4 项失败、2 项通过。单期和双时相现在都在持有作业行锁并验证执行者后清理旧结果，提交确认丢失时也核对成功记录的执行者。迟到、确认丢失、孤立文件和生产版本切换专项共 14 项通过。
- 生产切换测试改在提交方已经锁定版本后才观察切换方的加锁请求。修正了[教程](../../../docs/ticket-79-acceptance.md)的解析器导入。Web 和两类 Worker 复用模型资产存储入口，排队单例和可覆盖的依赖函数放在同一模块。
- 使用 `python -m mypy --explicit-package-bases --ignore-missing-imports --no-error-summary --no-pretty --show-error-codes main.py router services crud schemas utils inference_worker model_worker`，基准 95 条错误，当前 87 条。按错误文本与出现次数比较无新增。遗留问题包括 ORM 类型推断、结果行数类型和容器入口类型。此项未通过。
- 对变更后仍存在的 90 个 Python 文件运行 `ruff check --per-file-ignores "main.py:E402,main.py:F401"` 通过，沿用应用入口的模型注册和导入顺序例外。

### 正式容器复测

`bf6e71d5` 的 4 个正式 GPU 场景分批全部通过。首次运行 `-k formal` 时，迁移建表的 Xception 通过，LCD-Net 构建后推理进程返回 `processed=false`，ORM 建表的两种构建进程均在 180 秒后超时。复测期间 GPU 空闲显存多次低于批准配置要求的 2048 MiB。未修改批准配置或中断其他 GPU 进程。

显存恢复后仍使用上述命令，只调整 `-k` 选择条件。各轮隔离库均已清理。

| 选择条件 | 当轮结果 |
| --- | --- |
| `migration and formal and binary` | 迁移建表的 LCD-Net 通过 |
| `formal and orm and not migration` | ORM 建表的 Xception 通过，LCD-Net 的推理进程返回 `processed=false` |
| `formal and binary and not migration` | ORM 建表的 LCD-Net 通过 |

全量跳过的 49 项中，以上 4 项单独启用并跑通。其余 45 项为可选容器矩阵，未展开其他运行环境、环境重建和容器故障注入专项。
