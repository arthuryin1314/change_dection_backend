# #56：模型包上传、版本身份与资产存储

管理员可以上传新逻辑模型或为已有模型追加版本。后端校验 ZIP 和 manifest，将资产按内容哈希保存在私有目录，记录不可变的版本身份。普通账号只能读取公开目录和版本摘要。

本票上传完成后的状态为 `UPLOADING`，页面显示“已接收，待构建”。没有运行构建 Worker、加载权重或执行推理。首个通过基础验证的版本自动成为生产版本的规则由内部服务及受控状态转换测试覆盖；没有允许浏览器直接标记验证成功的接口。

## 准备

前后端分支均为 `feature/56-model-package-upload`。已有数据库先完成 #55 的 `010_system_model_catalog.sql`，再停止后端并执行本票迁移：

```powershell
cd E:\change_detection\change_detection_backend
psql -h localhost -d change_detection -U postgres -v ON_ERROR_STOP=1 -f migrations/011_model_package_assets.sql
```

迁移增加模型包、manifest、依赖哈希和资产索引，并保护已有版本身份不可变；不会删除模型、用户或历史结果。已有库必须执行迁移，应用启动的 `create_all()` 只负责空库建表。

以上命令对应当前本机配置的 `localhost / change_detection / postgres`；若使用数据库 GUI，在 `change_detection` 库中打开并完整执行该 SQL 文件即可。

在后端原有无 Torch 环境安装更新后的依赖，然后生成上传验收包：

```powershell
conda run --no-capture-output -n change-detection-web python -m pip install -r requirements-dev.txt
conda run --no-capture-output -n change-detection-web python tests/acceptance/make_model_package_examples.py
```

文件生成在后端 `.tmp/ticket-56-packages/`，均是很小的合成文件，**只用于上传验收，不能通过模型运行验证或用于推理**。脚本会覆盖该目录中的同名示例 ZIP，不修改数据库。

启动后端和前端（两个终端）：

```powershell
cd E:\change_detection\change_detection_backend
conda run --no-capture-output -n change-detection-web python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

```powershell
cd E:\change_detection\change_detection
npm run dev
```

使用 #55 已设置的管理员和一个普通账号。建议在测试数据库操作：本票不提供物理删除模型的入口，合成模型会留在目录中。

## 页面验收

管理员登录后进入“模型仓库” `/modelDatabase`，按顺序检查：

| 操作 | 预期 |
| --- | --- |
| 点击“上传模型”，不选文件便提交 | 提示选择 ZIP，不发送上传请求，仍可继续操作 |
| 填名称“56 上传验收”，选择 `land-cover-v1.zip`，提交 | 上传期间按钮和输入锁定；完成显示版本 `1.0.0` 已接收；目录新增一条，显示“已接收，待构建”，业务仍不可调用 |
| 对该条目点击“追加版本”，上传 `land-cover-v2.zip` | 成功接收 `2.0.0`；逻辑模型总数不增加；原版本保留 |
| 对同一模型上传 `same-version-changed-weight.zip` | HTTP 409，提示版本号已存在；原 `1.0.0` 的权重和身份不被覆盖 |
| 新建上传时依次选择 `missing-manifest.zip`、`bad-path.zip`、`bad-resource.zip` | 拒绝上传，显示错误原因，停止加载；不会留下新模型记录 |
| 错误后换成合法 ZIP 并再次提交 | 无需刷新页面即可成功；“取消”始终能在请求结束后关闭弹窗 |
| 修改模型名称、描述、标签 | 目录信息改变，版本号、包哈希和资产身份不变 |
| 换普通账号打开模型仓库 | 看到相同的公开模型目录，没有上传、追加版本、编辑入口，也没有代码、权重、依赖文件或内部存储路径 |

追加版本后，已有生产版本的模型仍展示生产版本摘要；没有生产版本时展示最新接收的版本。这不代表追加上传自动切换了生产版本。

撤权检查：管理员先打开上传弹窗，使用数据库工具将**该测试账号**的 `is_admin` 改为 `false`，再提交。请求应返回 403；错误保留、加载结束，上传和追加入口消失，弹窗仍可取消。恢复该测试账号权限并刷新页面后，可以重新上传。

## HTTP 与身份验收

在已登录页面的开发者工具 Console 执行以下只读查询，将 `模型ID` 替换为上传返回的整数 ID。代码读取当前登录凭据但不打印它：

```javascript
const modelId = 模型ID
const session = JSON.parse(localStorage.getItem('users'))
const response = await fetch(`/api/models/${modelId}/versions`, {
  headers: { Authorization: `Bearer ${session.token}` },
})
console.log(response.status, await response.json())
```

应能读到 `1.0.0` 和 `2.0.0` 的公开摘要。普通账号的响应不得包含 `manifest`、`storage_key`、`asset_index`、资产哈希、镜像摘要或主机路径。

普通账号绕过前端直接请求上传（不需要实际传文件）：

```javascript
const session = JSON.parse(localStorage.getItem('users'))
const response = await fetch('/api/models/upload', {
  method: 'POST',
  headers: { Authorization: `Bearer ${session.token}` },
  body: new FormData(),
})
console.log(response.status, await response.json())
```

预期 HTTP 403。不能通过增加 `status`、`production_version_id` 等表单字段绕过验证或发布模型；管理员的非法字段同样被拒绝。

数据库工具中执行只读查询，对比追加版本及目录编辑前后的身份：

```sql
SELECT m.id AS model_id, m.model_name, m.production_version_id,
       v.id AS version_id, v.version, v.status,
       v.package_sha256, v.code_config_sha256, v.weight_sha256,
       v.manifest_sha256, v.dependency_sha256, v.image_digest
FROM system_models m
JOIN system_model_versions v ON v.model_id = m.id
ORDER BY m.id, v.id;
```

两个合成版本均未经过运行验证，`production_version_id` 和 `image_digest` 应保持空值；v2 修改了权重和批量参数，其包/权重/代码配置身份与 v1 不同。再次上传同一个版本号得到 409 后，原行保持不变。

## 包格式与存储

首版接收 ZIP，包根直接包含 `manifest.yml`、`environment.yml` 和统一适配器源码；不再包一层外部文件夹。权重与配置路径在 manifest 中明确列举。生成的 `land-cover-v1.zip` 可解开查看完整示例。

manifest 包含模型类型、版本、入口、单/双输入、类别表、`class_mapping`、输出契约、波段、数据类型、归一化、分块/重叠/尺寸倍数、批量、框架/CUDA、CPU/内存/GPU 和资产相对路径。地物识别采用 `land-cover-6/v1`，类别 ID 为 0 其他／背景、1 水系、2 林地、3 道路、4 种植土地、5 房屋建筑；`class_mapping` 表示源概率通道到规范类别 ID 的双射，允许模型内部类别顺序不同。

默认限制：ZIP 512 MiB，解压总量 2 GiB，单文件 1 GiB，最多 2000 个条目，单文件压缩比不超过 200，manifest 64 KiB。首版不支持 ZIP64；拒绝加密包、非法路径、链接/特殊文件、未声明资产及不允许的类型。权重必须为非空的受支持权重文件，不能用 manifest 或依赖文件冒充；不执行包内代码。

资产目录由 `MODEL_ASSET_DIR` 设置，默认后端工作目录下 `uploads/private-model-assets`。每个版本使用独立存储标识，内部文件按 SHA-256 命名；目录不挂载为静态下载服务。数据库仅保存存储标识和包内相对路径。生产环境反向代理的上传大小和超时应与此契约匹配；开发环境上传客户端及 Vite 代理均使用十分钟预算。

存储发布或事务提交前失败时，回滚记录并清理该次资产。若数据库已经开始 COMMIT，但连接中断导致无法确认结果，保守保留资产，防止删除已提交版本依赖的文件；这时应先查版本记录再决定重试。没有数据库引用的资产目录需人工核实，本票未增加自动恢复或垃圾回收服务。

## 自动验证

后端完整检查入口创建并删除隔离 PostgreSQL 数据库，不写业务库；覆盖无 Torch 启动、SQL 迁移、自动建表、包解析、权限、不可变身份和首个验证成功版本自动投产：

```powershell
conda run --no-capture-output -n change-detection-web python scripts/verify_torch_free_backend.py
```

前端检查：

```powershell
node --import jiti/register --test --test-concurrency=1 tests/*.test.mjs
npm run type-check
npx eslint .
npx oxlint .
npm run build
```

构建 Worker、真实模型运行验证、手动切换生产版本和地物识别调用由后续票实现。不能用本票合成包在页面上验收“技术可用”或推理效果，也不应直接改数据库伪造验证结果。

## 2026-10-24 验证记录

- 后端最终完整无 Torch 验收：352 项通过、无跳过；包含真实应用启动、真实 PostgreSQL、迁移和 ORM 自动建表两条路径。检查后删除隔离数据库。
- 前端完整测试 176 项通过、无跳过；共享表单校验提取后，再执行 11 项相关真实组件测试、类型检查、ESLint/Oxlint、构建，全部通过。构建保留已有的大包提示。
- 真实浏览器连接独立 PostgreSQL 和真实后端认证，验证合法包新增/追加、重复版本 409、缺 manifest/非法路径/错误资源 422、失败后更换文件重试、权限撤销 403 及完整交互恢复；同时完成 36 项 HTTP/数据库/文件内容检查。未模拟模型目录或上传响应。
- Standards 初审的共享表单校验建议已处理；Spec 初审的 ZIP64 预检绕过及框架字段长度问题已修复并有回归测试。另补齐提交确认丢失时的资产保护、保留文件冒充权重/配置及空权重拒绝。双轴复审均通过，无未解决发现。
- 验收服务已关闭，隔离数据库及私有资产目录已删除。没有对业务表执行 `011` 迁移，也没有修改业务账号权限或模型记录；本机业务库仍需按“准备”部分执行迁移。
