# S09B 影像与资源清理归位

[#44](https://github.com/arthuryin1314/change_detection/issues/44) 对应 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) 的 T02-11、T06-01 和 AC09 后端部分。迁移基准为 `9bb00b3ae6bff5092b856b3fe737e27fb57031ee`。沿用 [#43 的提交与恢复规则](../image-commit-recovery/README.md)。

## 交付验收

影像创建、编辑和上传会话由 `image` 服务负责，清理、重试和恢复由 `resource` 服务负责。历史删除和二值任务直接调用资源服务。应用启动时核实未完成的操作，运行期间定时重试。提交结果不确定时沿用 #43 的规则，先核实数据库引用，再回收失效资源。

| 验收范围 | 版本与结果 |
| --- | --- |
| 最后一次生产代码改动 | `ca29d011` 全量回归 837 项通过、49 项跳过、0 项失败。无 Torch Web 启停、迁移、隔离库清理均通过。跳过的 45 项需要真实 GPU 容器，4 项需要正式模型包。 |
| 最后一次测试补充 | `9e50b3ad` 仅增加两个独立导入用例。[验收测试文件](../../../tests/acceptance/test_backend_without_torch.py) 13 项全部通过。无库回归 442 项通过、446 项跳过、0 项失败，未重复运行数据库及容器验收。 |
| 接口和恢复 | OpenAPI 与迁移基准一致。恢复专项覆盖提交回执丢失、仅替换边界、并发锁、重启与定时重试。浏览器联调覆盖编辑和删除。GeoServer 故障使用测试替身，未连接真实 GeoServer。 |

在无 Torch Web 环境执行 `python -X utf8 -m pytest --collect-only -q -p no:cacheprovider`，最终收集 65 份文件、888 项用例。相对 `ca29d011` 的 886 项，仅新增 `services.image.lifecycle` 和 `services.resource.recovery` 两个参数。两者都会导入上传会话。与历史删除、二值任务一样，每个入口都在独立进程中检查是否加载了 `router.*`。在内存中模拟额外导入影像路由，两个新增用例均按预期失败。

复跑无库回归使用 `python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings`。以下各节按实施阶段列出迁移对照、专项命令、实测结果及限制。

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

工单原列的 3 份文件与 #43 新增的 1 份文件共 48 项。迁移前后均为 64 份测试文件，原有 858 项全部保留，无拆分、替换或减少。[独立导入测试](../../../tests/acceptance/test_backend_without_torch.py) 增加 `services.binary_change_tasks` 和 `services.history_deletion` 两组参数。迁移前这两个入口会加载影像路由，迁移后新解释器分别导入服务时没有加载路由模块。审查后又增加 3 项 HTTP 校验顺序回归，首轮收集 863 项。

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

专项覆盖 #43 的 14 项恢复用例、[历史删除的 6 项用例](../../../tests/history/test_history_deletion_postgres.py)，以及[二值历史清理](../../../tests/binary_change/test_binary_change_tasks.py)的 6 项参数组合。分别核对提交和回滚后重启恢复的结果，以及旧清理任务重试时保留同输入重新生成的文件。GeoServer 发布和删除故障使用测试替身。

另用本机无头 Chrome、现有前端构建和临时 Uvicorn 服务联调。启动前在临时目录放入旧补偿记录，启动后确认无引用的文件已清理，仍被引用的源文件保留。使用隔离账号登录后，清空影像名称可见校验提示，补填后编辑成功并刷新列表。取消删除未发出删除请求，确认后仅发出一次，列表记录、对应 TIFF 和三份边界文件均已移除，清理目录无残留记录。服务已关闭，临时库已删除。此项使用本地临时脚本和样例文件，未连接实际 GeoServer。

## 契约和静态检查

- 审查发现表单改用依赖注入后，同一请求含多处错误时，表单错误可能先于认证和路径错误返回。新增的 `test_image_form_errors_preserve_authentication_and_path_priority` 三组参数均先失败。调整依赖顺序，并将编辑路径参数与表单一同解析后，缺少认证时先报 `Authorization`，已认证但路径和表单均无效时先报 `image_id`。对比基准和修复后的 8 组异常请求，HTTP 状态码及完整错误消息一致。
- 在两个独立解释器中将 `DATABASE_URL` 指向不可用地址，比较 `json.dumps(app.openapi(), sort_keys=True)`。62 个路径、65 项操作和 29 个模式定义的序列化内容逐字节一致，SHA256 为 `9c857cdc7f5f993ea622d62dcefc32082bacc18a41c513cc2c5d59b8e10e3a28`。
- 对迁移模块、直接调用方和相关测试执行 `python -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped` 和 `ruff check --ignore E402 --output-format concise`。两项检查仍返回非零。mypy 前后均有 55 条错误，按诊断内容和次数对照无新增。Ruff 从 6 条减至 4 条，保留 `main.py` 原有的 ORM 注册导入提示。

## 分层复审后的四项修正

本轮以 `06d462db` 为基准，沿用上面的 Web 环境和隔离库检查入口。

| 范围 | 调整与验证 |
| --- | --- |
| 会话和恢复 | `upload_sessions` 提供会话遍历、完成锁检查与清除、有序分片路径。`resource/recovery` 仍先取事务锁、重读会话，再按 #43 核实提交结果并决定是否清锁。 |
| 查询参数 | `schemas/image/contracts.py` 统一约束页码、每页数量、关键词和 `expected_sha256`。保留 `pageSize` 等外部参数名、默认值及认证顺序。 |
| 边界记录 | 展示与编辑优先选择有路径且 ID 最小的记录。全部为空时复用 ID 最小的一条，没有记录时才新增。单图删除从已加锁的影像收集全部边界路径，校验和记录清理目标共用同一份清单。CRUD 只写入选定记录或删除已锁定记录。 |
| 拍摄日期 | 表单按原有格式解析日期。服务先核实会话和重放结果，创建时还要保留分片及文件校验的错误顺序。无效日期不写入影像和边界资产。 |

使用临时 Uvicorn、无头 Chrome 和真实隔离库复现了多条边界记录的问题。原先编辑返回成功后，页面仍展示第二条记录的 `source.shp`，新文件落在第一条空记录。修正后同样操作显示 `boundary.shp`，第一条仍为空，日期更新，旧文件移除，源影像保留。数据库回归另覆盖共享文件保留、全空记录复用和第二条记录路径越界时拒绝删除。联调使用本地临时脚本，未连接真实 GeoServer。

### 本轮验证

- 按前述命令重新收集 64 份测试文件，基准 863 项全部保留，最终 873 项。新增 [7 项 HTTP 用例](../../../tests/image/test_images_router.py)覆盖无效日期下的分片、MD5、TIFF 错误顺序和会话重放，新增 [3 项 PostgreSQL 用例](../../../tests/resource/test_image_commit_recovery_postgres.py)覆盖边界选择和删除。原单图删除用例补充多条边界和共享路径断言。
- 复审期间执行 `--level all tests -q`，822 项通过、49 项跳过，用时 317.97 秒。跳过项包括 45 项真实 GPU 容器检查和 4 项外部正式模型包检查。
- 复审后统一分片路径和单图删除清单，并补齐日期与文件同时出错的两组用例。最终执行 `--level daily tests -q`，427 项通过、446 项跳过。按上表「迁移后专项」的 PostgreSQL 命令复跑，29 项通过、68 项未选中。包括 #43 原有 14 项恢复用例。Web 启停、迁移及各轮隔离库清理通过。Chrome 再次验证取消、确认删除及提交后清理。最后调整后未重复全量。
- OpenAPI 逐字节比较结果与上文相同。用临时 TestClient 脚本和基准对照 60 组请求的状态码及完整 JSON。54 组覆盖认证、分页、摘要、日期、上传和重放，另 6 组验证错误日期与 MD5 不符、不可读 TIFF、单片或多片 GeoTIFF 有无坐标系的组合。最初日期错误盖过文件错误，修正后 60 组均一致。仅创建时日期无效且分片齐全才使用 GDAL 只读查看分片，保留文件错误的优先级。正常上传仍在合并时一次性完成流式校验。
- 对前述 35 份 Python 文件复跑静态检查。mypy 从 55 条降至 50 条，按诊断内容和次数比较无新增。Ruff 仍有 `main.py` 原有的 4 条导入提示，本轮改动的 10 份 Python 文件均通过 Ruff。服务层未发现导入 Router，本轮影像及资源 CRUD 未发现导入 Service。

## 全分支复审后的五项修正

本轮基准为 `14e8e8d3`。账号、历史、二值任务及其他业务的既有逻辑保持原样。

| 职责 | 实现与验证 |
| --- | --- |
| 上传 ID | [Schema](../../../schemas/image/upload_id.py) 统一校验 32 位十六进制格式并规范化请求值。扫描磁盘时仅接受规范目录名，恢复写入使用已校验的 ID。编辑先检查影像归属和边界文件，保留 404、422 的先后顺序。 |
| 拍摄日期 | [影像表单](../../../schemas/image/contracts.py) 提供解析方法，服务先核实已提交的结果，再按需解析。重放不受错误日期影响。正常创建只读每个分片一次。 |
| 边界文件 | [文件名定义](../../../services/image/boundary_files.py) 由上传校验、写入和恢复共用。恢复仍独立检查目录范围。 |
| WMS 地址 | [GeoServer 工具](../../../utils/gis/geoserver.py) 统一构造发布与旧图层的地址。服务决定是否兼容旧数据，已有图层名或地址时保留原值。 |
| 栅格读取 | [栅格工具](../../../utils/gis/raster.py) 独立读取 GeoTIFF 及分片。移除 GeoServer 环境变量后，真实单文件和分片的像素、仿射变换、尺寸、坐标系相同。EPSG:4326、EPSG:3857 的 WGS84 范围及缺坐标系时的错误均与基准一致。 |

沿用上文收集命令，测试文件从 64 份增至 65 份，873 项增至 884 项。原创建表单成功用例改名为 `test_create_image_accepts_the_multipart_contract_and_reads_each_chunk_once`，保留 HTTP 成功断言并检查真实双分片读取和三个边界文件。4 个错误日期用例的参数名中新增日期值。按这 5 项映射核对，原用例全部保留。新增 11 项覆盖编辑 ID 及缺文件顺序（5）、旧图层地址（3）、空白日期（1）、异常会话目录（1）和[无 GeoServer 配置的分片读取](../../../tests/gis/test_raster.py)（1）。

沿用 `python -X utf8 scripts/verify_torch_free_backend.py`，数据库检查使用脚本创建并验证的临时 PostgreSQL/PostGIS 库。

| 检查 | 命令参数与结果 |
| --- | --- |
| 重构前恢复基准 | `--level postgres tests/resource/test_image_commit_recovery_postgres.py -q`，17 项通过 |
| 重构后恢复、历史删除及二值清理 | 沿用上文「迁移后专项」命令，29 项通过，68 项未选中 |
| 无库回归 | `--level daily tests -q`，438 项通过，446 项跳过 |
| 全量回归 | `--level all tests -q`，835 项通过、49 项跳过、0 项失败，用时 356.73 秒。未启用真实 GPU 容器（45 项）及外部正式模型包（4 项）。无 Torch Web 启停、迁移及各轮隔离库清理均通过 |

对照基准代码和当前代码，OpenAPI 的 62 个路径、65 项操作和 29 个模式定义序列化结果逐字节一致。用临时 TestClient 脚本比较 109 组 HTTP 状态码和完整 JSON，覆盖认证、分页、摘要、上传 ID、表单错误顺序、日期、真实栅格和会话重放，未发现差异。

复用临时 Uvicorn 与 Chrome 联调脚本，从实际页面登录、创建会话并上传损坏的 TIFF 分片。页面显示原有错误，重新打开编辑窗口后仍能取到原影像。修改日期并替换边界后，列表与数据库均已更新，原有空记录和源影像保留，旧边界文件已清理。隔离库已删除。GeoServer 发布地址通过 HTTP 测试替身核对，未连接真实 GeoServer。

按上文静态检查命令对照原 35 份文件与新增的 4 份文件。mypy 仍有 50 条既有诊断，按文件、内容及次数对照无新增。Ruff 保留 `main.py` 原有的 4 条导入提示，本轮 13 份 Python 文件均通过 Ruff。

## 清理记录、存储目录和旧模型

本轮基准为 `5442aed3`。仅替换边界和删除单张影像时，[影像服务](../../../services/image/lifecycle.py) 决定清理目标和提交时点，[资源服务](../../../services/resource/cleanup.py) 生成操作 ID、通过 CRUD 获取事务锁，再用同一个 ID 保存记录。上传会话、补偿、账号注销和二值清理沿用原流程。

[影像存储路径](../../../services/image/storage.py) 统一定义上传根目录、正式影像和边界目录。会话和清理记录仍各自管理 `tmp`、`operations`，按需创建目录。分别在空目录启动独立解释器导入影像、资源恢复、二值任务、历史删除模块。基准均创建了三个子目录，调整后均未创建 `uploads`。已有创建接口测试补充首次写入后 TIFF 字节及三份边界文件的检查。

前后端工作区检索仅找到 `ImageCreate` 和 `BoundaryFileResponse` 的定义，已删除这两项旧声明。创建表单继续使用 `ImageCreateForm`。与基准对照，OpenAPI 的 62 个路径、65 项操作和 29 个模式定义逐字节一致，临时脚本核对的 109 组 HTTP 状态码和完整 JSON 均一致。

### 验收

- 沿用上文收集命令。65 份测试文件中，原 884 项均保留。[资源生命周期测试](../../../tests/resource/test_image_lifecycle.py) 增加导入不创建目录、锁冲突不写记录两项，共 886 项。二值任务测试仅调整路径替身。
- 改动前用 `--level postgres tests/resource/test_image_commit_recovery_postgres.py -q` 复跑，17 项通过。调整后另用本地临时脚本对删除、仅换边界分别模拟提交成功但回执丢失和回滚，4 项通过。每项均在提交前用第二个 PostgreSQL 事务竞争记录 ID 对应的锁，确认恢复任务跳过未结束的事务。事务结束后可取得同一把锁，重复恢复两次后仍被引用的文件保留，失效文件和清理记录移除。
- 复用临时 Uvicorn、Chrome 和隔离账号验证损坏 TIFF 提示、重新编辑、仅换边界、取消和确认删除，检查列表、数据库与文件清理结果。两轮联调通过，未连接真实 GeoServer。
- 首轮无库检查发现测试替身缺少 `cleanup` 导入，补回后执行 `--level daily tests -q`，440 项通过、446 项跳过。按上文静态检查命令对比原 39 份及新增 1 份 Python 文件，mypy 保留 50 条既有诊断，Ruff 保留 `main.py` 的 4 条既有导入提示。本轮改动的 10 份 Python 文件均通过 Ruff。
- 首轮全量检查除上述 3 项导入失败外，二值任务有 1 项在创建套接字时遇到 `WinError 10055`。补回导入后复跑 `--level all tests -q`，837 项通过、49 项跳过、0 项失败。跳过项中 45 项需要真实 GPU 容器，4 项需指定正式模型包。无 Torch Web 启停和迁移均通过，两轮隔离库均已清理。
