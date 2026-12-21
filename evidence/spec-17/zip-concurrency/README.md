# #51 分类对比 ZIP 压缩并发性能

[工单 S15B](https://github.com/arthuryin1314/change_detection/issues/51) · [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) T08-05 至 T08-09、D06

在本机同时下载两份大图 ZIP 时，改前 10 次用户信息查询都等到压缩结束后才返回。改后 10 次查询都在压缩期间完成，最慢一次 6.18 毫秒。当前结果和历史结果均使用原有线程池校验文件和压缩，鉴权及数据库查询仍在请求内完成。没有增加下载队列或永久 ZIP。

## T08-05、T08-08 性能对照

对照[迁移后同步压缩 e84b326e](../baseline/zip/20261221T055943759588Z.json) 和[线程池压缩 b708bc91](../baseline/zip/20261221T060629206203Z.json)。表内时间为中位数，单位为毫秒。每个入口分别预热一轮，再测五轮。每轮同时下载两份，压缩耗时和收完整包的时间各取十个样本，空闲和压缩期间的用户信息查询各取五个样本。

| 入口 | 实现 | 空闲时查询 | 压缩期间查询 | 单份压缩 | 单份下载全程 |
| --- | --- | ---: | ---: | ---: | ---: |
| 当前结果 | 同步 | 5.82 | 1620.31 | 798.51 | 2025.70 |
| 当前结果 | 线程池 | 5.01 | 4.88 | 885.43 | 1219.29 |
| 历史结果 | 同步 | 4.82 | 1644.74 | 804.16 | 2008.77 |
| 历史结果 | 线程池 | 4.38 | 5.40 | 876.87 | 1267.42 |

两组各 20 次正式下载、10 次空闲查询和 10 次并发查询都返回 HTTP 200，无失败。每份 ZIP 均为 45,928,685 字节。逐轮对照报告中的开始偏移量和耗时，改前两份压缩依次执行，改后每轮两份压缩重叠约 0.87 至 0.89 秒。单份压缩用时略有增加，同时下载时从发起请求到收完文件的时间缩短。轻量请求使用 `GET /api/users/info`，其发出时间和完成时间都落在同一次压缩区间内才算在压缩期间完成。

**D06 超时评估**　两个入口沿用前端默认 60 秒。改前、改后最慢一次完整下载分别为 2.09 秒和 1.33 秒，现有数据不支持延长超时。仅覆盖单个 Uvicorn 进程、本机回环网络和两份并发下载，未测生产网络、更多并发或更大文件。开发环境的 Vite 通用 API 代理另有 30 秒超时。本次未调整前端、代理或生产时限。

## 对照条件和复现

核对了 [S01 说明](../baseline/README.md)、[首测原始数据](../baseline/zip/20261219T060520033980Z.json) 和[采集工具](../../../tests/benchmark/performance_baseline.py)。从 S01 到本次，脚本随业务迁移更新了导入路径和 ZIP 观测位置。两入口、并发数、运行环境、8192 × 8192 合成样本及三份原件的 SHA-256 均与首测一致，无需从 `6d16de76` 快照补测。首测数据不计入本次前后对照。改后第一次采样和无库检查重叠，表中采用无库检查结束后单独采集的数据。

在后端根目录用无 Torch 的 Python 3.11.17 执行以下命令。首次沙箱内连接本机 PostgreSQL 超时，未建库。后续通过项目验收入口创建随机临时库，核对实际库名和本轮标记后写入样例，使用真实登录和 HTTP 请求。各次采集的 Web 启停、迁移、pytest 和隔离库清理均通过。

```powershell
python scripts/verify_torch_free_backend.py --level postgres tests/benchmark/performance_baseline.py -q -s
```

## T08-06、T08-07 下载和清理

- [分类下载专项](../../../tests/change/test_change_artifact_download.py) 在写入第一份文件时暂停压缩，验证同一事件循环能处理另一请求。两个入口改前均复现阻塞，改后均通过。两轮性能对照中，其他账号访问两个入口均返回 404。
- 当前入口按请求 ID 取结果，历史入口按结果 ID 取结果。测试核对附件名、文件类型、禁止缓存、解压后每个文件的字节，并比对请求前后的原件。正常发送、压缩写入失败、压缩中取消和发送响应体时断开均无临时 ZIP 残留。中断通过测试客户端注入，未模拟进程崩溃。
- [矢量导出](../../../tests/change/test_change_vector_export.py) 复用同一临时文件响应，保留原有格式和空间语义。单文件下载仍只校验所请求的文件。
- 真实页面联调使用临时验收脚本、隔离库中的两期已保存分类样例、本机后端和无头 Chrome。登录后从当前结果和历史详情各下载一次。临时移走历史结果的 PNG 后，下载返回 404，页面显示缺件提示。恢复后重试成功，提示消失。三份 ZIP 均包含与原件逐字节一致的 `transition.tif`、`visualization.png` 和 `legend.json`，服务端无临时 ZIP 残留。页面验收未运行模型推理。

## 回归记录

下表省略共同前缀 `python -X utf8 scripts/verify_torch_free_backend.py`。各级检查覆盖范围有交集，数量不累加。

| 参数 | 结果 |
| --- | --- |
| `--level http tests/change/test_change_artifact_download.py tests/change/test_change_vector_export.py -q` | 26 通过 |
| `--level http -q` | 218 通过，869 按标签筛除 |
| `--level daily -q` | 531 通过，556 跳过，未连接数据库 |
| `tests -q --disable-warnings` | 1034 通过，53 跳过。未启用真实 GPU 容器的 49 项及未指定外部正式模型包的 4 项。无 Torch Web 启停、迁移及临时库清理均通过 |

对 `router/change/routes.py`、`services/change/downloads.py` 和 `tests/change/test_change_artifact_download.py` 运行 `ruff check` 和 `python -m mypy --explicit-package-bases --ignore-missing-imports --follow-imports=silent --check-untyped-defs`，均通过。全套回归启动后，审查修订 `742f47ae` 仅合并了测试内重复读取原件的代码，随后单独复验分类下载文件的 19 项测试和该文件的两项静态检查，均通过。
