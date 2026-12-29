# 前端 #79 · 搜索全国省、市、区县及个人常用值

本节对应 [#79 B5](https://github.com/arthuryin1314/change_detection/issues/79) 和 [#57](https://github.com/arthuryin1314/change_detection/issues/57) 第 01、03、15 项。下方保留同号的后端模型打包说明验收记录。

两仓使用 `feature/79-image-metadata-suggestions`。前端从 `1af4825` 到 `4ee3580`，后端从 `f6b15eff` 到 `56777866`。已核对 [#77 资料与原图版本](ticket-77-acceptance.md) 和 [#78 预填](ticket-78-acceptance.md)。沿用上传、编辑与替换入口，个人候选不参与原图版本计算。

## 影像表单及数据归属

- 用户在原表单输入关键词，或聚焦字段查看下拉选项。影像页私有控件处理查询等待、过期响应和手动输入。弹窗保留影像原有资料和本次选择，通过原上传流程提交。候选加载失败仍可继续填写。
- 登录后调用 `GET /api/images/suggestions`，参数 `field` 取 `satellite`、`imageType`、`regionCode`，`q` 可留空。每个候选提供实际值、显示名称和来源。正式区划另含版本、提供方和更新时间。个人候选按当前账号最近使用顺序展示，公共候选与同用途的个人候选合并去重。空关键词时提供全部 34 个省级选项，可直接输入区县名。
- 卫星内置“高分一号”“高分二号”，类型内置“多光谱”。依据是 #57 第 03 项示例及前端 [影像流程样例](https://github.com/arthuryin1314/change_detection/blob/4ee3580/tests/image/imageWorkflow.test.mjs)。初始选项不限制手填范围。
- 行政区划模块负责名录校验、整版导入和检索。影像模块按选中的 `regionCode` 和 `regionVersion` 向目录核实正式名称，将名称与代码一并保存。查询影像直接返回 `region_name` 和 `region_code`。不根据旧代码推断历史名称。手填项目代码不写入公共表。
- 编辑时省略区域字段保留原值，明确清空代码则清空名称。旧客户端只回传原代码时保留原名称。用户明确改选同码个人值时，同时提交原代码和空字符串版本，清除正式名称。正式区划和相同数字的项目代码可分别选用。
- 常用值与影像一起提交或回滚。每个账号按字段、值及区划用途去重，记录成功提交的非空值。清空影像字段保留曾用记录。外键随账号删除，完整注销验收由 [#107](https://github.com/arthuryin1314/change_detection/issues/107) 衔接。

## 版本、升级与恢复

[区划对账与更新说明](administrative-division-catalog.md) 记录了各来源、固定提交和哈希。2025 年末快照含 34 个省级、333 个地级、2,845 个县级条目。港澳台只收录到省级。核对时民政部发布页及接口返回 403，采用固定版本的原接口响应存档与多份名录交叉核对。未直接从官网取得本次全量数据。

空库由应用建表并初始化内置版本。已有库应先备份并执行 [迁移 034](../migrations/034_image_metadata_suggestions.sql)，再启动后端。旧行保留原代码，新增名称为空。显式更新使用导入命令，整版在同一事务发布。隔离 PostgreSQL 已验证升级、重复执行、回退和再升级，以及同版导入重试和同版不同内容拒绝。

[回退脚本](../migrations/rollback/034_image_metadata_suggestions.sql) 会删除新增名称列、个人常用值表和区划表。再次升级不能恢复这些已删除的数据，需从备份还原。本轮只操作隔离库，未迁移开发库或生产库。

## 真实浏览器与后端联调

使用无头 Chrome、Edge、真实 Vue 页面、FastAPI 登录、两个普通账号和一个管理员、隔离 PostgreSQL/PostGIS 与独立 GeoServer 工作区。浏览器上传合成 GeoTIFF。历史报告样本由项目现有的合成推理夹具准备，下载走真实报告接口。模型容器和 GPU 在后端检查中另行验证。

| 实测场景 | 结果 |
| --- | --- |
| [区划候选](../evidence/ticket-79/b5/districts.png)及[选中回显](../evidence/ticket-79/b5/selected.png) | 按名称及代码检索江苏省、南通市、两个通州区和湖北省仙桃市。北京和南通的同名区按完整层级区分，省直辖县级市直接选择。 |
| 查询和保存恢复 | 浏览器断网时保留输入，恢复联网后重新查询并选中内置值。取消不记录。无效 TIFF 触发 422，查询不到尝试保存的项目代码。更换有效文件后在同一弹窗成功重试，三项资料均保留。 |
| [重复保存、换浏览器及换号](../evidence/ticket-79/b5/browser.json) | Chrome 重复保存，Edge 同账号查到每项各 1 条。切换普通账号及管理员后，页面与接口都查不到原账号私有值。附带原账号 ID 也不能访问。匿名请求返回 401。公共表没有 NT-001。 |
| 区划更新副本 | 在隔离库发布测试版本 2099-12-31，将 320612 临时改名为“验收新区”。新候选返回测试版本，旧影像、个人值、项目代码不变。仅修改卫星后仍保留原区划名和原图版本。更新前后重新下载同一历史报告，提取文本并仅排除报告生成时间后内容一致。两次 PDF 字节哈希分别记录。 |
| [键盘、替换和清空](../evidence/ticket-79/b5/keys.json) | 快速改词后回车不会误选旧高亮项。用键盘选择仙桃市上传成功，替换原图改变内容版本并保留区划。单独点清空按钮后名称和代码同时清空，原图版本不变。另验证三个选填项一起清空。 |
| [相同数字的两种用途](../evidence/ticket-79/b5/same-code.png) | 429004 同时作为正式区划和个人代码时均可选择。改选个人项只保留代码。表单中先选正式项又改选同码个人项也不会带入正式名称。 |

三轮隔离页面服务均已停止，核验临时数据库、凭据、原图和独立 GeoServer 工作区均已清理。

## 审查与自动检查

- 规范审查核对了影像页面、请求与类型、路由、表单、影像生命周期、区划目录和数据读写的依赖方向。将新增与编辑重复组织常用值的逻辑收回到同一个写入函数。
- 需求审查及真实控件复测发现并修复两类误选。查询期间回车会命中上一轮高亮项，切换同码用途会残留正式名称。已复测有效键盘选择、个人值、历史资料和原图替换。
- 前端 `npm run check` 测试 616 项通过，类型检查、Oxlint、ESLint 和生产构建通过。构建保留大代码块提示。
- [检查明细](../evidence/ticket-79/b5/checks.json) 按完整用例名和参数去重。无 Torch Web 环境执行 `python -X utf8 scripts/verify_torch_free_backend.py --level all tests -v`。全量轮启动时收集 1,428 项，审查中新增同码切换测试。在新库按最终代码补跑全部影像、区划及影像提交恢复 138 项，其中 137 项与此前清单重复。最终重新收集 1,429 项，与两轮通过清单并集逐项比对。无失败、跳过或遗漏。全量轮报告 1,780 条警告，含已有的依赖弃用、合成栅格及重复文件名提示。两轮隔离库、迁移及应用启停检查通过。
- 真实 GPU 使用 RTX 5060 Ti。核对归档内 4 个正式模型包的 SHA-256，并确认 53 项基线均在通过清单内，分别为正式包 4 项、模型 Worker 容器 21 项、外部包容器 8 项、推理容器 16 项和独立 Worker 正式包 4 项。验收结束后核对 Docker 只剩原有的 postgres-gis，三个验收端口和前端端口均释放。

---

# #79 模型打包说明验收

单期地物识别和双时相变化检测的教程 ZIP 已通过平台 `parse_model_package` 结构校验。示例包含合成权重和待替换的模型源码，供练习打包和检查结构。用户于 2026-12-05 确认业务页面验收通过。

## 业务验收结论

用户在原业务系统自行完成验收，并确认 #79 通过。交付内容包括新建模型和追加版本共用的打包说明、互斥折叠的 Agent 提示词与七步手工教程、第 3 步中的单期和双时相配置示例，以及教程末尾的 LCD-Net 1.1.0 完整包下载。

本次业务验收结论由用户确认。代理未启动验收服务，也未重新运行模型推理；LCD-Net 的真实推理依据仍为 #71 的已有验收记录。

## 生成两类教程 ZIP

从后端仓库根目录使用已安装后端依赖的 Python 执行。

```powershell
python -X utf8 -m tests.acceptance.make_model_package_examples --tutorial --output .tmp/ticket-79-packages
if ($LASTEXITCODE -ne 0) { throw '教程 ZIP 生成失败' }
python -X utf8 -m pytest -q tests/model/test_model_package_tutorial_examples.py tests/model/test_model_packages.py
if ($LASTEXITCODE -ne 0) { throw '模型包结构回归失败' }
```

### 2026-12-05 归档与校验记录

以下哈希对应 #79 当时归档的结构样例。S02 更新了双时相样例中的 `alignment.py`，重新生成的双时相 ZIP 会得到新的哈希。

脚本分别在临时目录整理文件，从目录内打包，并在写出前用真实平台解析器验证。两类 ZIP 的第一层均可见 `manifest.yml` 和 `environment.yml`。结构回归共 39 项通过。两份归档另外用 PowerShell 解压到临时目录，从目录内手工重新压缩，均通过解析，根文件及包内资产身份哈希与各自归档一致。

| 教程 | 模型库归档 | ZIP 文件 SHA256 |
| --- | --- | --- |
| 单期地物识别 | `E:/change_detection/模型库/地物识别模型库/#79 打包教程（结构样例）/land-cover-structure-example.zip` | `429622911b9be1cd36fdb3649e5ae9a36e871e33252bfb06770f918cf640a04b` |
| 双时相变化检测 | `E:/change_detection/模型库/变化检测/#79 打包教程（结构样例）/change-detection-structure-example.zip` | `114364e76212e789dbadd69766cca9f2f16e002e846a4544a69c57e1d1a6d285` |

归档件与构建产物的 `Get-FileHash -Algorithm SHA256` 一致。表中为 ZIP 文件的哈希，解析器的 `package_sha256` 基于包内资产。结构校验读取 manifest、检查路径及引用资产并计算哈希。环境构建、权重加载、真实推理和 GPU 验证需使用真实模型包执行。

## 用自己的模型手工打包

将对应示例解压到一个新建临时目录。下列文件直接放在该目录下。

```text
manifest.yml
environment.yml
adapter.py
model.py
alignment.py       # 双时相示例包含此文件
config.json
weights/
  model.pth
```

1. 将原来预测所需的模型源码、配置和实际权重复制进临时目录，按模型需要安排目录。通过 `adapter.py` 增加平台入口，保留原训练和预测脚本。`load()` 加载包内配置和真实权重，`predict(...)` 返回 CPU 上浮点 NCHW 概率，每个像素的通道概率和为 1。平台会先应用 manifest 的 `normalization`，适配器应避免再次应用相同归一化。
2. 更新 `manifest.yml`，填写版本、`entrypoint`、波段、输入类型、预处理、切片参数、依赖框架和资源，声明实际使用的相对路径。单期声明 `inputs: 1` 和 `land-cover-6/v1`，双期声明 `inputs: 2`、`change-detection-2/v1` 和实际阈值。根据原模型输出通道填写 `class_mapping`，将每个通道映射到平台的类别编号。根据真实推理环境更新 `environment.yml`，包含所需 Python、框架、依赖，以及使用 GPU 时相匹配的 CUDA 版本和资源声明。
3. 双时相示例中的 `align_pair(inputs, outputs, bands)` 按前期、后期顺序接收两份原始 GeoTIFF，写到平台给出的两个目标路径。示例为小影像编写，会将整张影像读入内存。前期提供基准网格，后期按地理坐标以最近邻重采样，两期所选波段的有效掩膜决定共同有效范围。平台核对 CRS、仿射、尺寸和共同有效范围，再调用 `load()` 和 `predict(batch_before, batch_after)`。推理入口接收对齐后切出的图块，输出未变化和变化的概率，平台写出 `0`、`1` 和 NoData `255`。
4. 从临时目录内选择文件和子目录压缩为 ZIP。打开 ZIP，检查第一层的两个 YAML 文件和 manifest 引用的源码、权重、配置。将下例 ZIP 路径改成自己的包路径，从后端仓库根目录运行结构检查。

```powershell
@'
from pathlib import Path
import sys

from services.model.packages import parse_model_package

with Path(sys.argv[1]).open("rb") as source, parse_model_package(source) as package:
    print(package.manifest.model_type, package.manifest.version)
    for asset in package.assets:
        if asset.kind == "weight":
            print(asset.path, asset.sha256)
'@ | python -X utf8 - 'E:/path/to/model.zip'
if ($LASTEXITCODE -ne 0) { throw '模型包结构校验失败' }
```

## 用户在业务环境验收

1. 在 PyCharm 启动平时使用的后端，沿用业务配置和数据库。打开原业务前端并使用有模型管理权限的账号登录。
2. 在「系统模型库」点击「上传模型」，在「选择文件」旁打开「打包说明」。确认 Agent 提示词和手工教程默认都收起，打开其中一项会收起另一项。展开 Agent 提示词并复制到文本编辑器，确认提示词包含保留原训练及预测方式、自行决定目录、采用实际预测权重、列出有歧义的候选权重、询问不明类别编号并列出缺失权重或输入信息。
3. 展开手工教程，确认单期地物识别和双时相变化检测的 `manifest.yml`、`environment.yml` 示例都在第 3 步。核对临时目录、源码、权重、配置、依赖和 ZIP 根目录检查，以及双时相对齐入口和推理入口的各自职责。
4. 在手工教程第 7 步后下载 `lcd-net-1.1.0.zip`。打开 ZIP 核对根目录的 `manifest.yml` 和 `environment.yml`。运行 `Get-FileHash -Algorithm SHA256 -LiteralPath 'C:/下载目录/lcd-net-1.1.0.zip'`，将路径换为实际下载位置。文件 SHA256 应为 `b046f010311e8fab61d933ff4fc29231802d3407e4dcd130a74aae3e512f3077`。
5. 在现有模型上点击「追加版本」，从同一位置打开打包说明，重复检查折叠、复制提示词、配置示例和下载，确认两个入口行为一致。
6. 使用上面的命令复验两份结构示例，通过 ZIP 根目录和解析结果核对内容。待实际模型包的源码、真实权重和环境准备完毕，再用正常上传流程创建模型或追加版本。

## 前端与教程验证

- 模型目录组件测试 28 项通过。`vue-tsc`、全仓 ESLint 和 Oxlint 只读检查、前端生产构建均通过，构建仍有既有的大代码块提示。
- 从最终的 `ModelPackagingGuide.vue` 原样取出两套 `manifest.yml`、`environment.yml` 和 `zipfile` 命令，使用归档结构样例的源码与合成权重在临时目录重建两份 ZIP。两份均通过平台 `parse_model_package` 校验，教程 YAML 与对应归档的语义一致，归档 ZIP 的文件 SHA256 复核通过。
- 页面下载示例采用 [#71 已通过真实推理验收的 LCD-Net 1.1.0](ticket-71-acceptance.md) 归档。#79 的两份合成权重结构示例用于上文的打包练习。此次重新解析 LCD-Net 原归档，核对了 `change-detection` 类型、双时相输入、`first-grid-nearest/v1` 对齐声明。ZIP 文件 SHA256、包内资产身份哈希及 `weights/LCD_Net_best_iou.pth` 的文件 SHA256 均与 #71 记录一致。前端静态文件 `public/model-package-examples/lcd-net-1.1.0.zip`、生产构建产物 `dist/model-package-examples/lcd-net-1.1.0.zip` 与模型库原归档均为 9,695,717 字节，ZIP 文件 SHA256 一致。
- 自动验证覆盖组件交互、教程 ZIP 结构和 LCD-Net 归档完整性。代理未启动验收服务，本轮未重新运行真实模型推理；业务页面验收已由用户于 2026-12-05 确认通过。
