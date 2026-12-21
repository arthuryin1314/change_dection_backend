# #50 地物识别历史查询

[工单 S15A](https://github.com/arthuryin1314/change_detection/issues/50) · [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) T09-05 至 T09-08、D06

## 对照条件

核对了 [S01 采样说明](../baseline/README.md)、[原始报告](../baseline/history/20261219T060520033980Z.json) 和 `tests/benchmark/` 的造数及计时逻辑。从 S01 的 `1a14b15b` 到本次基准，采集脚本和样本准备只调整了模块引用和 ZIP 观测位置。原报告与[迁移后、优化前的本次采样](../baseline/history/20261221T053037527016Z.json) 的环境、样本组合、返回行数、版本分布、可用记录数及 SQL 计数一致。原报告完整可比，无需另从 `6d16de76` 补测。

两次都从后端根目录用无 Torch 的 Python 3.11.17 运行同一命令。

```powershell
python scripts/verify_torch_free_backend.py --level postgres tests/benchmark/performance_baseline.py -q -s
```

脚本创建随机命名的临时库，核对实际库名和本轮标记后安装 PostGIS。迁移前和 pytest 收集前再次核对目标。用两个独立登录的普通账号各查询自己的 100 条成功记录，分别覆盖同一模型的单个版本和均匀分布的五个版本。两组使用只保存版本标识和版本号的旧模型快照。单个 Uvicorn 进程、本机回环 HTTP、单请求串行访问第 1 页。每组预热 1 次，随后记录 5 次从发出请求至收完响应的耗时，中位数不含预热。采集脚本随后运行的 ZIP 对照不计入本工单。

## 本次实测与预算依据

下表对照[优化前 `2552d689`](../baseline/history/20261221T053037527016Z.json) 与[优化后 `be24f1ee`](../baseline/history/20261221T053640153596Z.json)。每格按优化前 → 优化后排列。两轮环境一致，使用 PostgreSQL 15.13、PostGIS 3.5.2 和 SQLAlchemy 2.1.6。

| 样本 | 每页条数 | SQL 总数 | 模型关联 SQL | 响应中位数（毫秒） |
| --- | ---: | ---: | ---: | ---: |
| 同版本 | 20 | 43 → 5 | 40 → 2 | 31.472 → 7.536 |
| 同版本 | 100 | 203 → 5 | 200 → 2 | 133.512 → 8.721 |
| 混合版本 | 20 | 43 → 5 | 40 → 2 | 31.767 → 7.417 |
| 混合版本 | 100 | 203 → 5 | 200 → 2 | 141.863 → 8.711 |

包含预热的 48 次历史请求全部返回 HTTP 200，无失败。逐次比对返回条数、总数、版本集合和可用记录数，前后一致。同版本页全部可用，混合版本页中仅生产版本可用，分别为 4 条和 20 条。

**D06** 以每页最多 2 条模型关联 SQL 作为回归上限。带注册版本的页面各查一次版本表和模型表，空页或全为旧式无版本记录时跳过两次查询。另 3 条 SQL 来自鉴权、总数和分页。耗时可用表中各组优化前的中位数做同环境回归对照。本次优化后 20 次正式采样介于 7.034 和 17.143 毫秒之间。工单未指定业务等待时限，合成样本也未覆盖生产网络、并发及浏览器渲染，生产延迟预算仍需结合业务时限和线上负载确定。

## 行为与回归

- **T09-05、T09-06**　[隔离库查询次数用例](../../../tests/identification/test_identification_results_postgres_integration.py) 在迁移建表和 ORM 建表两种配置下先复现 8 条同版本记录发出 16 条模型 SQL，再验证按页批量读取。审查后在 `0252a15a` 把同页样本扩展为三个模型和版本交替出现，防止退化为每种模型单独查询。两种配置均通过。
- **T09-07**　上述用例核对相同完成时间下按结果 ID 倒序、第二页内容、记录来源和总数，另一个账号在普通用户和管理员两种角色下都看不到原账号的记录，空页不查模型。[识别接口测试](../../../tests/identification/test_identification_results_router.py) 核对列表的五个字段、分页和读取无写入。
- **T09-08**　[推理与历史用例](../../../tests/inference/test_inference_worker.py) 核对旧快照按原版本补齐且不回写、普通用户和管理员字段差异、模型下架和生产版本切换。新旧版本同页时各自保留原身份。有效旧成果仍可展示，重新分析资格仍取决于原版本是否为可用生产版本。

## 检查记录

下表省略共同前缀 `python scripts/verify_torch_free_backend.py`。首次在沙箱内连接本机 PostgreSQL 超时，未创建临时库。后续在可访问本机数据库的环境中使用同一隔离入口，未向业务库写入数据。

| 参数 | 结果 |
| --- | --- |
| `--level postgres tests/benchmark/performance_baseline.py -q -s` | 优化前后各 1 项通过，启停、迁移、隔离库清理通过 |
| `--level postgres tests/identification/test_identification_results_postgres_integration.py -k bounds_model_queries_per_page -q --disable-warnings` | 原实现 2 项如期失败，优化后 2 项通过，扩展多模型后 2 项通过 |
| `--level postgres tests/identification/test_identification_results_postgres_integration.py tests/inference/test_inference_worker.py -k "history or resolve_scopes_legacy" -q --disable-warnings` | 修正混合版本断言所在用例后，18 项通过 |
| `--level daily tests -q --disable-warnings` | 523 项通过，556 项跳过，含需隔离库的用例 |
| `tests -q --disable-warnings` | 含多模型回归的完整测试集通过 1,026 项，失败 0 项。未启用真实 GPU 容器，跳过 49 项。未指定正式模型包，跳过 4 项。无 Torch Web 启停、迁移、隔离库清理均通过 |

对本单 6 个 Python 文件运行 `ruff check` 通过。`python -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped` 仍报告 15 条诊断。用 `--shadow-file` 对照 `2552d689` 的同名文件，按文件名、诊断内容和次数核对，无新增。既有问题涉及 ORM 列类型、更新结果的行数属性和模型引用查询的类型推断。来源快照的 ORM 注解已与可空 JSON 字段保持一致，数据库结构未变。

本次覆盖后端接口和数据库查询，未测前端页面加载时间或真实 GPU 推理耗时。
