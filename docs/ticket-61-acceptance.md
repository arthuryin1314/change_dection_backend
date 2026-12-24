# 前端仓库 #61（A4）独立页面的表单和操作提示

[工单 #61](https://github.com/arthuryin1314/change_detection/issues/61) 对应 [#57](https://github.com/arthuryin1314/change_detection/issues/57) 第 01、15 项。下方原有的后端同号工单记录保留。两仓起点为前端 `798a9a6`、后端 `cd69b694`，本次业务版本为前端 `1fbe579`、后端 `3a453397`。检查日期为 2026-12-24。**前端 493 项通过，后端分批验收 1,148 项全部通过，包含 53 项正式模型包和真实 GPU 检查。**

## 员工能做什么，管理员多哪些操作

下表各行由 A4 负责，可供 G5（#110）按角色复验。使用测试账号，在两个独立会话中分别以普通员工和管理员登录。所有影像均为隔离库的合成数据。[请求记录](../evidence/ticket-61/browser.json) 按场景保留方法、路径、状态及地图图片响应数，不记录口令、令牌或短信值。

| 页面与角色 | 重现步骤和结果 |
| --- | --- |
| 登录，两种角色 | 输入超长旧密码，页面[标出长度与找回入口](../evidence/ticket-61/login-error.png)，不发登录请求。修正后双击登录只提交一次，进入影像数据管理。 |
| 注册，未登录 | 输入 51 个字符，检查[用户名错误](../evidence/ticket-61/register-error.png)。改为单字名，保留其他输入，获取并填写验证码，双击注册。只注册一次，自动登录后在[个人资料](../evidence/ticket-61/registered.png)可见新名字。保留普通用户和管理员两个选项，管理员仍须确认。 |
| 找回密码，未登录 | 用已验证手机号接收验证码并核验。两次密码不一致可原地改正。另一轮设置与原密码相同的值，收到 400 后[错误定位到新密码](../evidence/ticket-61/same-error.png)。沿用本次授权换成 20 个字符的新密码，[重设成功](../evidence/ticket-61/same-ok.png)，新密码可登录。 |
| 本人资料，两种角色 | 点击头像，输入 51 个字符，前端提示超长。改成他人用户名，服务端返回 409，[保留输入并提示重名](../evidence/ticket-61/profile-duplicate.png)。换成首尾带空格的可用名称，确认并重开，[读取保存后的名称](../evidence/ticket-61/profile-ok.png)。身份只读。 |
| 修改密码，两种角色 | 从设置打开，取消后重开，填错原密码并提交。[原密码旁提示错误](../evidence/ticket-61/password-error.png)，新密码仍在。改正后双击一次提交，返回登录页并用新密码登录。 |
| 更换登录手机号，两种角色 | 从资料页打开并取消，再打开，输入过短的[当前密码](../evidence/ticket-61/phone-error.png)。改正，获取新号码验证码并确认。换绑后回到资料，再用新号码登录。短信冷却期间另见 429 和倒计时，等待后可重试。 |
| 用户管理，管理员 | 进入用户管理，选普通用户，先取消[权限确认](../evidence/ticket-61/promote.png)，再打开并双击升级。仅提交一次，列表[显示新身份](../evidence/ticket-61/promoted.png)。普通员工直接进入页面返回影像数据管理，直接请求列表、升级和编辑模型均为 403。 |
| 菜单，两种角色 | [普通员工](../evidence/ticket-61/employee-menu.png)和[管理员](../evidence/ticket-61/admin-menu.png)均无统计菜单，用户管理只向管理员展示。两者直接访问 `/statistic` 仍显示原占位页，再点模型仓库均可进入。 |
| 影像目录与预览，两种角色 | 两个账号只在各自目录中看到自己的影像。搜索 101 个字符会提示超限，改为可匹配名称再点[影像预览](../evidence/ticket-61/preview.png)，查看影像名、分辨率和地图，关闭后重新打开。 |
| 影像比对，两种角色 | 在左右表格分别选择本人影像。切到[卷帘](../evidence/ticket-61/compare.png)，交换左右。在 1152×760 窗口将分隔线拖向右端，仍能[在右表换图](../evidence/ticket-61/compare-edge.png)。重置清空选择，再返回影像仓库。 |
| 模型目录，两种角色 | 目录可读，管理操作仅管理员可见。将管理员目录的真实响应延后，退出并换普通员工登录，再放行旧响应。[普通员工页面](../evidence/ticket-61/switched.png)未出现编辑和用户管理入口。 |
| 模型资料，管理员 | 搜索输入 256 个字符，改正后打开编辑。用单字名及 41 字符标签触发[字段错误](../evidence/ticket-61/model-error.png)，描述保留。改正并双击保存，只有一次 PUT，[重开读取已保存资料](../evidence/ticket-61/model-ok.png)。保存后浏览器后退，待响应返回再进仓库，[重开仍是新资料](../evidence/ticket-61/saved-after-back.png)。 |

## 约定与兼容性

- 用户名去掉首尾空白后 1～50 个字符。密码保留首尾空白，登录、改密、换绑、注册及找回均为 6～20 个字符。设置新密码还须包含英文字母和数字，允许特殊字符。确认值须相同，修改或重设时须不同于原密码。手机号为 11 位数字，验证码为 6 位数字。
- 在登录框输入不满 6 或超过 20 个字符的旧密码，前端拦截。直接请求 `POST /api/users/login` 返回 422 和 `INVALID_FIELD`，定位到 `password`。重设时 `PUT /api/users/resetPassword` 提交原密码返回 400 和 `INVALID_REQUEST`，也标明 `field=password`，可继续使用同一次有效授权。
- 已验证手机号的历史账号用超长旧密码无法登录，本轮以合成账号验证了找回后登录。**手机号未验证且密码不合新规则的旧账号没有自助恢复路径。** 库中仅存密码散列，不能由此推断长度。未查询或修改业务库，未统计此类账号。未新增表或迁移。
- 模型名去除首尾空白后 2～40 个字符，描述选填、最多 200 个字符，标签选填、每个 1～40 个字符、最多 20 个。多个标签用中英文逗号分隔。影像和模型的搜索词上限分别是 100 和 255 个字符。
- 影像上传、资料与地图鉴权由 B 组负责，其中瓦片访问控制归 B8（#80）。模型版本与包受理由 C 组负责，任务和成果由 D、E 组负责，注销确认归 F3（#107）。本单只核对这些页面共用的现有规则和导航，不引入后续功能。

## 验证与审查

- Chrome 连接本机 Vite 生产构建、真实 FastAPI、隔离 PostgreSQL/PostGIS 与临时 GeoServer。复用 `tests.benchmark.server` 创建独立账号、模型和影像，设定测试管理员和已验证手机号，用 `tests.support.sms.FakePnvs` 替代外部短信商。实际执行账号认证、验证码校验、权限、保存和查询，未发送真实短信。两轮联调的隔离库、临时账号文件与影像已由项目脚本清理并核验，临时地图容器已移除。延迟场景通过 Playwright 暂缓交付原接口响应，未改响应内容。
- 代码审查按业务核对前端、后端和验收条目。模型保存并刷新目录由仓库页负责，已离开的编辑框不处理迟到响应。浏览器后退的失败顺序已在修改前后复现和复验。比对页仅在图层加载中忽略对同一行的重复点击，加载后重新点击仍可定位。预览和比对显示米/像素。新建模型的两个共用字段移除会截断补充平面字符的原生长度限制，仍由共享规则校验，浏览器实测名称 40、描述 200 个字符可完整输入并取消，未在此场景提交模型包。
- 前端在 1fbe579 执行 `npm run check`。493 项全部通过，跳过 0 项，类型检查、Oxlint、ESLint 和生产构建通过。Vite 仍提示个别分块大于 500 kB。初轮 491 项有 2 项仍从旧标题读名称，现改为从左右面板核对改名、交换、删除和清空，并补了同图重选和模型缓存回归。
- 后端使用无 Torch 的 Python 3.11.17、PostgreSQL/PostGIS、Docker、RTX 5060 Ti。按归档清单核实 Xception、LCD-Net、HANet 和 Changer 四包 SHA256，开启 RUN_CONTAINER_INTEGRATION，执行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`。初轮 1,148 项中 1,122 通过、26 失败，无跳过。全量启动后补充的找回密码字段定位另跑 27 项全部通过，不重复计数。环境、Web 启停、迁移和隔离库清理通过。
- 初轮有 26 项因 `GPU_UNAVAILABLE` 失败，复核时空闲显存为 1,742 MiB，低于两个批准配置要求的 2,048 MiB。显存恢复到 13,936 MiB 后，重新核对四个正式包的 SHA256，沿用原配置和真实 GPU，在新隔离库按初轮失败的完整用例名及参数串行补跑。正式包容器 6 项、模型 Worker 容器 20 项均通过，耗时 305.60 秒，无跳过。隔离库已删除，未遗留测试容器。
- [正式模型包和 GPU 逐项清单](../evidence/ticket-61/formal-and-gpu.txt) 保留首轮与补测结果。按用例名和参数核对，补测集合与首轮失败集合完全一致。两批通过用例的并集与本轮收集的 1,148 项一致，无漏项。53 项专项包括正式包检查 4 项、模型 Worker 容器 21 项、正式包容器 8 项、推理容器 16 项和独立 Worker 正式模型 4 项。

---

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
