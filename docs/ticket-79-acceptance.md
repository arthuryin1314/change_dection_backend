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
