# #52 后端结果完整性与报告单位

交付版本为 Spec #17 V1.1 的 S16，基准提交 `0d42c14f9951e786f386bbee7febe6fbf61d646a`。供前端 #33 接入使用的 [15 份实测响应](report-responses.json) 由 FastAPI TestClient、合成 GeoTIFF 和真实 PDF 生成器产生。样例中的编号和地理数据均为合成值。PDF 样例记录实测响应头和从文件提取的正文。

## 报告接口

| 业务 | 方法与路径 | 路径参数 |
| --- | --- | --- |
| 地物分类对比 | `GET /api/change-results/history/{result_id}/report.pdf` | `result_id` 为历史结果整数标识 |
| 二值变化检测 | `GET /api/binary-change-tasks/{task_id}/result/report.pdf` | `task_id` 为原始字符串任务标识，无 `binary:` 前缀 |

两路的查询参数 `unit` 均为可选字符串，允许 `m2`、`ha`、`km2`，省略时按 `ha` 生成。指定空值或其他值时，在资源符合请求条件的情况下返回 422。分类报告先核对历史记录与矩阵，再校验单位。二值报告由请求参数校验返回非法单位的 422。成功响应为 200、`Content-Type: application/pdf`、`Cache-Control: no-store`。两路每次按请求单位生成报告，只转换显示值，面积计算和持久化仍使用平方米。

| 状态 | 分类对比 | 二值变化 |
| --- | --- | --- |
| 401/403 | 沿用认证与权限依赖 | 沿用认证与权限依赖 |
| 404 | 历史不存在或非本人可访问记录 | 任务不存在、未成功或非本人可访问记录 |
| 409 | 历史数据不完整，或报告所需统计和影像资源不可用 | 已成功任务所需的结果栅格或原图不可用 |
| 422 | `面积单位无效` | 请求校验指出 `unit` 的允许值 |

错误响应含 `code`、`message` 和 `data`。可定位的缺件在 `data.missing_items` 返回对象数组，每项含字符串 `resource`，涉及期次时还含 `period`（`before` 或 `after`）。分类报告沿用 `classification`、`image`、`original`、`mask`、`area` 和 `transition_artifact`（图、图例或转移快照），无具体缺件时返回空数组。二值报告使用 `original` 和 `raster`，`raster` 无期次。二值的一般错误返回 `data: null`。先以公开说明展示错误，再使用有值的期次及资源键补充细节。

## 旧记录与部分缺件

- 单期识别历史在分类栅格或有效掩膜不可读时仍能查到已保存的面积。历史读取不写回任务状态。
- 旧分类对比无转移产物元数据时仍可生成保留历史矩阵的报告，两期影像和统计须可用。已有产物的报告依赖转移图和图例。仅缺转移 TIFF 时报告仍可用，矢量导出需要有效转移 TIFF。当前与历史的单文件下载独立校验所需文件，完整 ZIP 要求 TIFF、PNG、JSON 三件齐全。
- 旧二值栅格元数据省略 `changed_pixels` 时仍从已保存栅格读取面积。无外置掩膜时，历史输入可省略 `mask_sha256`。缺某期原图仅影响 PDF。统一历史仅凭已保存的栅格校验元数据给出 `result_status`，文件丢失后历史仍保留成功完成的任务，进入结果页或下载时才校验实际资源。
- 分类对比单文件及 ZIP 对 TIFF 检查可打开性、空间元数据、数据类型及 NoData 标识，未逐块解码整幅影像。矢量与报告会读取各自实际使用的数据。ZIP 压缩性能由 #51 验证。

## 已知答案 GIS 样例

分类样例采用 EPSG:6933 的 100 m 方格。两期各 4 列 × 2 行，后期起点向东错开一列。两期各自有效面积为 70,000 和 60,000 平方米。共同区域网格为 3 列 × 2 行，其中三个共同有效像元分别为其他／背景 → 水系、林地 → 林地、种植土地 → 其他／背景。6×6 矩阵这三格各 10,000 平方米，其余为 0。转移 TIFF 的变化编码依次核对为第一行 `1, 255, 255`、第二行 `24, 255, 255`，`255` 为变化产物的 NoData 标识，未变化格仍计入矩阵。导出 GPKG 的两个变化方格各 10,000 平方米，分别覆盖 `(100, 100, 200, 200)` 及 `(100, 0, 200, 100)`，报告共同面积为 30,000 平方米／3 公顷／0.03 平方公里。

二值样例使用同样大小的等积投影方格，其中 2 格变化、3 格未变化、1 格无数据。变化面积为 20,000 平方米，共同有效面积为 50,000 平方米，变化占比 40%。切换报告单位后占比保持一致。

## 检查记录

在后端仓库根目录用无 Torch 的 `change-detection-web` Python 环境执行。

| 检查 | 实测结果 |
| --- | --- |
| `python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings` | 508 通过，554 跳过。未连接数据库，也未启动业务 Web 和 GPU Worker。跳过项需要隔离数据库、可选容器或外部正式模型包。 |
| `python -X utf8 scripts/verify_torch_free_backend.py --level http tests/change/test_change_report_service.py -k 'known_area or independently' -q --disable-warnings` | 4 通过。核对已知面积、矩阵、栅格、矢量、PDF 单位和报告资源边界。 |
| 变更 Python 文件的 `ruff check` | `utils/report/pdf.py` 的 9 条诊断与基准相同，其余变更文件通过。 |
| 变更的 13 个生产文件的 `mypy --explicit-package-bases --ignore-missing-imports --follow-imports=silent --check-untyped-defs` | 10 条既有识别结果 ORM 类型诊断，与基准逐项一致。 |

关键测试见 [识别历史](../../../tests/identification/test_identification_results_router.py)、[分类下载](../../../tests/change/test_change_artifact_download.py)、[分类报告与 GIS](../../../tests/change/test_change_report_service.py)、[二值详情与报告](../../../tests/binary_change/test_binary_result_routes.py)和[统一历史 PostgreSQL](../../../tests/history/test_unified_history_postgres.py)。前端页面接入与真实浏览器联调随 #33 验证。
