# #61 地物识别结果、六类面积与历史验收

成功推理会一次保存分类掩膜、有效掩膜、六类面积、空间网格、开始／完成时间及计算时的影像和生产模型身份。历史列表和详情只读取这些结果，不会提交推理任务。普通用户可看到逻辑模型及版本号；镜像摘要、代码／配置哈希、权重哈希和包哈希只返回给管理员。

本票复用 `source_snapshot` JSON，无新增表或迁移。旧 #60 结果只有版本 ID／版本号时，查询按原版本 ID 读取其不可变身份，不改写历史快照，也不采用当前生产版本的身份；原版本记录缺失时只能保留已记录字段，不能恢复未知哈希。面积计算失败会记录 `area_status: FAILED` 和公开原因，已成功保存的分类图仍可查看。

旧结果通过面积接口补算时，文件缺失／权限等底层错误只向普通用户返回“面积统计失败，请联系管理员”，超时返回“面积统计暂时繁忙，请稍后重试”；历史中的旧面积错误同样按角色裁剪。管理员可读取原始诊断，详细异常同时写入服务日志。

## 自动验收

在后端仓库使用无 Torch 环境运行受影响接缝；工具会创建并清理隔离 PostgreSQL/PostGIS 数据库，不改 `.env` 指向的业务库：

```powershell
cd E:/change_detection/change_detection_backend
& E:/anaconda3/envs/change-detection-web/python.exe scripts/verify_torch_free_backend.py `
  tests/inference/test_inference_worker.py tests/identification/test_identification_results_router.py tests/gis/test_classification_area.py -q
```

测试覆盖 ORM 自动建表和 SQL 队列迁移后的真实保存／查询、普通用户与管理员响应、原版本下线、生产版本切换、源影像文件移除后读取历史、旧快照只读兼容，以及六类各一个有效像元和三个 nodata 的独立面积算例。容器边界受控，不能将其当作真实 GPU 验收。

前端复用真实历史详情和来源组件，替换网络及地图外部边界：

```powershell
cd E:/change_detection/change_detection
node --test --test-concurrency=1 tests/identificationHistoryRender.test.mjs `
  tests/changeHistoryModelAvailability.test.mjs tests/identificationResults.test.mjs `
  tests/identificationSession.test.mjs tests/historyRoutes.test.mjs
```

## 用户页面验收

复用 [#60 隔离环境启动方式](ticket-60-acceptance.md#启动隔离环境和真实影像)、真实登录、前端代理和 Worker 配置。不要对业务库执行版本状态变更。已有受控 GPU 构建目录和运行配置仍按 [#58/#59 的验收要求](ticket-59-acceptance.md)准备。

1. 用 `tests/acceptance/make_worker_examples.py --output .tmp/ticket61-examples` 生成 `success-v1.zip`、`success-v2.zip`、`success-v3.zip`。如需生成可重建的 GPU 配置，追加 `--gpu-prep` 并指向已有受控离线构建目录。v3 预留给失败恢复，不在前两步消耗。
2. 生成一个量化验收影像（9×1，三波段，WGS84，六个有效像元／三个 nodata）：

   ```powershell
   @'
   import numpy as np
   import rasterio
   from rasterio.transform import from_origin
   data = np.full((3, 1, 9), 5, dtype=np.uint8)
   data[:, 0, [1, 7, 8]] = 0
   with rasterio.open('.tmp/ticket61-examples/area-nine.tif', 'w', driver='GTiff',
       width=9, height=1, count=3, dtype='uint8', crs='EPSG:4326',
       transform=from_origin(110, 30, .01, .01), nodata=0) as ds:
       ds.write(data)
   '@ | & E:/anaconda3/envs/change-detection-web/python.exe -
   ```

3. 启动 `tests/acceptance/model_worker_acceptance.py` 时通过 `--image` 加入该 TIFF。管理员通过页面登录并上传 v1，用构建 Worker 完成验证。普通用户登录后选择该影像和逻辑模型，提交地物识别；启动推理 Worker，等待成功。
4. 打开 `/changeDetection/identification-history`，列表应显示“面积已保存”；详情能显示分类图、六类面积、原影像／模型名称、生产版本 `1.0.0`、完成时间、CRS `EPSG:4326`、尺寸 `9 × 1`、范围 `[110, 29.99, 110.09, 30]`。默认 success 适配器将全部有效像元预测为类别 1，预期面积为 `[0, 6417760.699130058, 0, 0, 0, 0]` m²（允许浮点误差）；类别 0 必须是零。此样例证明有效范围和持久化，六类分布另由自动测试核算。
5. 在浏览器网络面板检查普通用户的结果查询、历史列表和详情：都能读取，`source.model` 含原模型 ID、名称、版本 ID／版本号；不含镜像摘要或资产哈希，详情也不含 `weight_content_sha256` 或 `inference_parameters.package_sha256`。以管理员账号对其自己的识别结果重复检查，应能看到完整生产身份及页面中的镜像、代码／配置和权重信息；不同账号不能读取对方的历史详情。
6. 记录结果 ID、生产版本 ID／版本号、六类面积及完成时间。点击详情“刷新”，返回列表并重新打开，再刷新浏览器：分类图、版本、面积和时间都应相同；网络请求只读取列表、详情和已保存分类图，不应创建新的识别任务或推理容器。
7. 管理员可给同一逻辑模型上传 v2 并完成验证。当前实现仅在逻辑模型尚未指定生产版本时自动选定生产版本，因此 v2 验证通过不会替换已有 v1。页面也没有生产版本切换／下线入口；不要把上传成功当作已经切换。普通用户再次打开历史，仍应显示原来的 `1.0.0` 和结果。
8. 结束时按隔离工具的 `stop`／`check` 入口清理，并核实本次数据库、服务、推理容器和任务工作目录已释放。仅中断进程不能替代清理核验。

## 生产切换／下线的隔离内部验证

这部分验证内部状态转换后的历史行为，不是用户页面操作。以下命令可直接运行；现有工具会创建隔离 PostgreSQL/PostGIS 数据库，测试在其中建立模型、执行受控状态转换，最后删除隔离数据库，不要求手工执行 SQL：

```powershell
cd E:/change_detection/change_detection_backend
& E:/anaconda3/envs/change-detection-web/python.exe scripts/verify_torch_free_backend.py `
  tests/inference/test_inference_worker.py `
  -k 'test_production_switch_keeps_history_pinned_and_never_enqueues_inference or test_history_keeps_complete_production_identity_and_hides_private_hashes or test_legacy_queue_history_resolves_exact_version_without_rewriting_snapshot' -q
```

- `test_production_switch_keeps_history_pinned_and_never_enqueues_inference`：在隔离库把同一模型的生产指针从 v1 切到 v2；旧历史仍绑定 v1，面积和完成时间不变，原版本不可重新执行，移除源影像后仍能读取，Worker 没有新任务。
- `test_history_keeps_complete_production_identity_and_hides_private_hashes`：将原版本下线并清空生产指针；历史列表、详情和结果查询仍可读，返回“原模型不可用”，完整原身份保持不变，普通用户看不到内部哈希。
- `test_legacy_queue_history_resolves_exact_version_without_rewriting_snapshot`：旧快照按原版本 ID 读取身份，下线后仍可读，并确认查询没有重写持久快照。

每项同时覆盖 ORM 自动建表和 SQL 队列迁移两条初始化路径。容器运行边界受控；这些断言证明历史业务行为，不等于真实 GPU 执行结果。

## 本次验证记录

- 后端受影响接缝：103 项通过，无 Torch 启动成功，隔离数据库已清理。
- 后端全量：首次执行为 510 项通过、41 项跳过、1 项失败。唯一失败是跨账号鉴权测试身份缺少真实 `User` 的 `is_admin` 字段；补全测试身份后，对应 `tests/identification/test_identification_results_postgres_integration.py` 文件定点重跑 1 项通过。没有把这组结果表述为全量一次通过；41 项跳过仍属于该次全量验证的限制。
- 最后面积错误脱敏补丁：真实缺失 GeoTIFF／带路径超时先复现普通用户错误响应泄露，再验证普通／管理员 HTTP 和历史权限区别。补丁后定点运行 `tests/identification/test_identification_results_router.py`、`tests/identification/test_identification_results_postgres_integration.py`、`tests/test_classification_area.py` 共 54 项通过；无 Torch 启动和隔离库清理通过。未重复运行全量或 GPU 链路。
- 主代理最终组合回归：在上述三个文件基础上加入 `tests/inference/test_inference_worker.py`，最终代码共 **108 项通过、0 项跳过，41.28 秒**。无 Torch 应用启动／关闭和隔离数据库清理通过。
- 前端：195 项通过、0 项跳过；类型检查、修改文件的只读 ESLint／Oxlint、生产构建全部通过。构建仍有既有的 chunk 大于 500 KB 提示。
- 真实隔离 GPU：管理员与普通用户两角色均通过六类面积、结果身份保存、权限过滤、PNG 渲染及历史只读验证。该样例为六个有效像元、三个 nodata，六类各一个有效像元、各 `1069626.783188343` m²；与上面用户可复现的默认常量类别 success 适配器样例区分记录。
- 真实版本状态验证：v2 完成真实 GPU 构建后确认仍未自动成为生产版本，随后仅在隔离库受控切换生产指针、将原 v1 设为 `OFFLINE`。旧身份、面积、时间、空间网格和 PNG 均保留，任务数未增加。
- 真实页面：通过实际登录表单分别登录两角色。普通用户历史显示原版本 `1.0.0`、六行各 `106.9627` 公顷，不显示镜像或代码哈希；API 每类面积为 `1069626.7831878662` m²，与独立预期在容差内。管理员自己的历史显示镜像、代码／配置和权重。内部状态转换后，页面提示原模型不可用，原版本及六类面积仍可查看。
- 真实 GPU／页面链路发生在最后面积错误脱敏补丁前；补丁后执行上述相关 HTTP 回归。隔离工具 `stop`／`check` 已通过，数据库、临时资产、凭据、容器和任务工作目录已清理，端口 8161／5181 已释放，前端临时配置已删除。
- 最终双轴审查：Standards 无硬性违规或阻断项；Spec 发现的验收步骤与旧面积诊断权限两项均已修复并定向复审，未解决问题为 0。审查覆盖两仓工作区差异及本验收文档；未暂存、提交或推送。

真实模型/GPU 的效果质量不属于这组断言；受控 GPU 适配器只能证明真实容器、GPU、有效范围、结果保存和历史链路。
