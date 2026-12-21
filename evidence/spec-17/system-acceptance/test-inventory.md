# 测试迁移清单与已知问题

按 [#54 受验范围](README.md)追溯前端 28 份、后端 72 份基线。现行仓库分别有 42 个前端测试文件和 77 个后端测试文件。实际执行数量见分级检查记录。

## 附录 A · 前端基线逐文件落点

原路径均为 `tests/<文件>`，新路径相对 `tests/`。通过数来自 #19 JUnit 历史执行，不代表当前各文件的用例数。

| 原文件 | #19 通过 | 当前落点与主要行为 |
| --- | ---: | --- |
| `accountRoles.test.mjs` | 46 | `auth/signUp.test.mjs` 注册与管理员确认。`auth/login.test.mjs` 登录。`auth/passwordRecovery.test.mjs` 找回。`user/accountProfile.test.mjs` 资料与换绑改密。`user/userManagement.test.mjs` 角色守卫及升级。#22 五份实际为 11、1、13、14、7，全数保留。 |
| `areaUnits.test.mjs` | 2 | `utils/areaUnits.test.mjs` 单位和换算 |
| `authExpiry.test.mjs` | 6 | `auth/authExpiry.test.mjs` 会话过期和旧请求 |
| `binaryChangePage.test.mjs` | 5 | `change/binaryChangePage.test.mjs` 二值页面流程 |
| `changeHistoryModelAvailability.test.mjs` | 17 | `change/changeHistoryModelAvailability.test.mjs` 混合历史、权限错误和文件可用性 |
| `changePageErrors.test.mjs` | 7 | `change/changePageErrors.test.mjs` 受理、超时、错误、重试和展示 |
| `changeReport.test.mjs` | 5 | `change/changeReport.test.mjs` 报告请求、错误、下载和 URL 释放 |
| `changeResultArtifacts.test.mjs` | 3 | `change/changeResultArtifacts.test.mjs` 分类转移结果文件 |
| `changeResultVisualization.test.mjs` | 8 | `change/changeResultVisualization.test.mjs` 地图请求、图层及结果文件 |
| `changeSession.test.mjs` | 31 | `change/changeSession.test.mjs` 任务确认、暂停、刷新、阶段、面积和重试 |
| `compareMapReset.test.mjs` | 6 | `compare/compareMapReset.test.mjs` 重置和地图状态 |
| `compareSession.test.mjs` | 15 | `compare/compareSession.test.mjs` 双图、联动、范围、卷帘和清理 |
| `historyImagePreview.test.mjs` | 3 | `history/historyImagePreview.test.mjs` 来源影像预览和过期响应 |
| `historyRoutes.test.mjs` | 3 | `history/historyRoutes.test.mjs` 历史路由 |
| `identificationHistoryRender.test.mjs` | 8 | `identification/identificationHistoryRender.test.mjs` 识别历史成果渲染 |
| `identificationPage.test.mjs` | 7 | `identification/identificationPage.test.mjs` 识别页面 |
| `identificationResults.test.mjs` | 9 | `identification/identificationResults.test.mjs` 识别成果及 API 契约 |
| `identificationSession.test.mjs` | 38 | `identification/identificationSession.test.mjs` 识别会话、提交、区域渲染 |
| `imageCatalog.test.mjs` | 8 | `image/imageCatalog.test.mjs` 影像目录 |
| `imagePreviewDialog.test.mjs` | 6 | `image/imagePreviewDialog.test.mjs` 预览弹窗 |
| `imageWorkflow.test.mjs` | 6 | `image/imageWorkflow.test.mjs` 影像上传与保存 |
| `modelCatalogPage.test.mjs` | 29 | `model/modelCatalogPage.test.mjs` 模型管理页。另有 `model/modelUpload.test.mjs`、`model/modelVersions.test.mjs` 和 `model/productionCatalog.test.mjs` |
| `openlayers.test.mjs` | 3 | `map/openlayers.test.mjs` 地图加载器和坐标 |
| `passwordRules.test.mjs` | 6 | `auth/passwordRules.test.mjs` 密码规则 |
| `resultHistorySession.test.mjs` | 5 | `history/resultHistorySession.test.mjs` 历史会话和翻页。单位改由账号偏好和跨历史页面用例核对 |
| `useResultHistoryPage.test.mjs` | 2 | `history/useResultHistoryPage.test.mjs` 历史复用组合函数 |
| `viteDependencies.test.mjs` | 1 | `config/viteDependencies.test.mjs` 前端依赖预处理 |
| `viteProxy.test.mjs` | 11 | `config/viteProxy.test.mjs` Vite 代理路由和超时 |

分类对比提交超时由 `changePageErrors.test.mjs` 的「提交超时立即按原编号确认，404 后用户可以继续查询同一个任务」和 `changeSession.test.mjs` 的原编号查询参数组验证。原来分别验证识别、分类对比模型目录的用例，由 `model/productionCatalog.test.mjs` 的共用完整分页、第二页选中和过滤业务不可用模型等用例承接。报告 Blob 用例改为核对公开错误、下载不重发、下载和预览 URL 各自释放。历史删两类、非法标识和缺件提示仍在 `changeHistoryModelAvailability.test.mjs` 按新历史契约验证。拆分后的账号导航和状态竞争用例覆盖守卫共用资料、按保存结果判断及换号后废弃迟到响应。

历史可视化的组合断言发生了变化。[可视化组件用例](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/tests/change/changeResultVisualization.test.mjs)和[图例用例](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/tests/change/changeResultArtifacts.test.mjs)分别覆盖历史资源来源、缺失图例与当前结果图层叠加。没有找到在同一个历史详情场景重演这三个条件的用例。

## 附录 B · 后端 72 份基线逐文件落点

原文件均在 `tests/` 根。下表把 59 份同名文件按当前目录列出。各文件名统一省略前缀 `test_` 和后缀 `.py`，原数量与执行计数可查 [S01 原始 CSV](../checks/before.csv)。

| 当前目录 | 数量 | 同名基线文件 |
| --- | ---: | --- |
| `tests/acceptance/` | 2 | backend_without_torch、ticket75_acceptance_sample |
| `tests/accounts/` | 6 | account_closure、account_flows_postgres、account_interleaving_postgres、change_phone_postgres、password_reset_postgres、registration_roles_postgres |
| `tests/binary_change/` | 2 | binary_artifacts、binary_change_tasks |
| `tests/change/` | 11 | change_artifact_download、change_artifacts、change_input_freeze、change_orchestration_cancellation、change_registry_workflow、change_report_service、change_results_postgres_integration、change_results_router、change_vector_export、directed_transition_stats、transition_matrix |
| `tests/gis/` | 4 | classification_area、classification_result_lock、classification_storage、pixel_area |
| `tests/history/` | 2 | history_deletion_postgres、history_migration |
| `tests/identification/` | 7 | classification_result_invalidation、generation_lifecycle、identification_result_claims、identification_result_persistence、identification_results_postgres_integration、identification_results_router、segment_router |
| `tests/image/` | 2 | images_router、upload_sessions |
| `tests/inference/` | 7 | binary_worker、change_alignment、inference_containers、inference_jobs、inference_output_spatial、inference_worker、rs_runner |
| `tests/model/` | 12 | inference_catalog、model_asset_storage、model_build_worker、model_deletion_references_postgres、model_package_tutorial_examples、model_package_upload_postgres、model_packages、model_worker_containers、model_worker_preflight、model_worker_profiles、system_model_catalog_postgres、system_model_permissions |
| `tests/report/` | 1 | change_report_pdf |
| `tests/resource/` | 1 | image_lifecycle |
| `tests/sms/` | 1 | sms_verification_postgres |
| `tests/utils/` | 1 | content_hash |

无同名当前后端文件的 13 份基线如下。

| 原文件 | 当前对应行为和边界 |
| --- | --- |
| `test_classification_generation.py` | 旧同步生成退役。队列生成、原生网格、六类面积和掩膜、失败后无可复用成果、提交回执丢失、损坏时重算、清理及复用由 `inference/test_inference_worker.py` 和 `gis/test_classification_storage.py` 承接。旧固定条带、占位预测器不可用、同步发布回调退出。 |
| `test_classification_source.py` | 同步 RGB 读取器退役。有效黑像元、掩膜孔洞、共同有效范围承接于 `inference/test_inference_worker.py`、`change/test_change_results_postgres_integration.py`、`gis/test_classification_storage.py`。旧的重采样公式、读取次数和 RGB 合并实现退出。 |
| `test_streaming_classification.py` | 旧同步覆盖式流推理退役。Runner 的阻断不匹配网格、零有效块、输出 NoData、空间元数据与正式包的接线由 `inference/test_rs_runner.py`、`inference/test_inference_output_spatial.py`、`inference/test_standalone_workers.py` 分别验证。原算法的逐像素覆盖有不同实现范围。 |
| `test_tif_reader.py` | 旧 RGB 窗口读取和像素上限退役。分割使用已保存分类栅格，范围、投影与输出尺寸见 `identification/test_segment_router.py`。 `gis/test_raster.py` 另验证真实 TIFF 边界读取无需 GeoServer 配置。 |
| `test_deeplab_xception_containers.py`、`test_lcd_net_containers.py`、`test_opencd_containers.py` | 三份同名模型专属容器测试位于 `模型库/公共工具/tests/`。真实检查点和概率输出属于模型工程。平台在 `model/test_external_model_package_containers.py` 验证外部 ZIP 上传、构建、生产目录、失败和下架隔离。 |
| `test_deeplab_xception_package.py`、`test_lcd_net_package.py`、`test_opencd_package.py` | 三份同名测试位于模型库。承接 manifest、预处理、拒绝错误权重及模型适配器行为。 `model/test_external_model_packages.py` 承接四个发布包的资产、权重、依赖和包间隔离。 `inference/test_rs_runner.py`、`test_change_alignment.py` 承接平台空间契约。 |
| `test_issue68_runtime_dependencies.py`、`test_land_cover_model_packages.py`、`test_sam_rs_model_package.py` | 三份同名测试留在模型库，覆盖各模型源码、依赖、构包与六类适配器。平台从通用 ZIP、Worker 和样例输入验证相同的接入契约，正式包集成需另显式运行。 |

旧同步链的其他改写（占位器 503、旧同步快照、准备与并发、旧结果租约、同步识别和分割）按 [S03 逐节点对照](../retire-legacy-inference/collection-delta.md) 追溯。当时从 963 调整到 903，移除或改名 87 个节点，新增 27 个。另可核对 [S04 原件清单](../model-archive/source.sha256) 与 [专项和通用回归证据](../model-archive/README.md#专项和通用回归)。

## 已知业务问题和证据边界

| 项目 | 当前具名回归与已有实测边界 |
| --- | --- |
| B01 登录迟到 | `auth/login.test.mjs` 的 T04-01 挂载真实登录表单，用模拟 HTTP 控制进入找回前后的响应时机，断言旧响应无法写会话或跳转。覆盖真实前端组件与受控网络，实际 HTTP 迟到链路需看专项联调记录。 |
| B02 资料并发 | `user/userManagement.test.mjs` 的 T04-02、T04-03 验证守卫与 Layout 共用身份、保存的新资料压过旧返回、换号后延迟响应失效。依赖模拟响应顺序。真实普通用户/管理员菜单与直达另见 [#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md)。 |
| B03 无效短信 200 | `auth/smsReceipts.test.mjs` 三类入口均验证缺字段、非法类型和等待时间不会提示成功，并可恢复重发。历史专项和真实边界见 [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md)。 |
| B04 404 后轮询与重提 | `change/changeSession.test.mjs` 对常规 GET 的 404 验证刷新保持暂停，及主动继续查原任务。`change/changePageErrors.test.mjs` 挂载页面核对超时后只核实一次。#53 的实际 GPU 已确认失败与处理中回页首次看见失败是不同操作场景，当时观察到明确失败后刷新清空选择、重试按钮消失，Spec 未明确要求保留已经确认的失败终态。 |
| B05 二值完成与文件可用性 | `change/changeHistoryModelAvailability.test.mjs` 覆盖列表已完成、详情缺件、返回、恢复和混合删除。#31 与 #53 有真实历史缺件或损坏证据，后者记录 409、还原并复核下载原件。 |
| B06 注销保护与回写 | `inference/test_task_admission.py::test_task_submission_and_account_closure_serialize` 覆盖受理先和注销先。 `accounts/test_account_closure_postgres.py` 还有识别或对比阻止注销、Worker 清理、提交状态未知、共享资产、丢回执和新进程恢复。实际隔离库记录见 [#47](../task-admission/README.md)、[#48](../account-closure/README.md)。 |

#37 的大图 PDF 并发轮询出现代理断开和 500、转移图生成期间读取分类图因文件锁返回 409，在迁移前复现。前者根因未定位，后者等待结束后可继续。#53 未重演这两项。#54 [本次大图复验](replay.md#大图并发复现)在二值状态查询和分类渲染分别复现 500、409，实测了恢复路径。V01 分类转移图在横向等距列与 GDAL 默认值的差异，以及 LCD-Net 1.0.0 对不同网格输入拒绝，也各有单列的原因和限制。这些专项限制仍需保留。见 [#37 并发证据](../model-archive/joint-acceptance.md#边界与并发)、[#53 问题与限制](../platform-acceptance/README.md#问题与限制)。
