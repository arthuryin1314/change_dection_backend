# S08 正式配置与环境清理

[工单 #42](https://github.com/arthuryin1314/change_detection/issues/42) 对应 [Spec #17 V1.1](https://github.com/arthuryin1314/change_detection/issues/17) 的 T01-01 至 T01-06、T02-09 和 AC08。基准提交为 `47ffb331`。

## 模型构建与推理

本机 Web 和两个 Worker 的 PyCharm 启动项都使用 `change-detection-web` 的 Python 3.11.17。两个 Worker 的本机启动项只改了 `--config`，环境文件、模块和工作目录不变。IDE 文件受 Git 忽略，其他部署须按[预检与启动说明](../../../docs/ticket-74-acceptance.md#在业务环境做交付前检查)指定以下配置。

| 用途 | 旧路径 | 新路径 | 实测配置 |
|---|---|---|---|
| 模型构建与基础验证 | `model_worker/runtime-profiles.example.json` | [正式构建配置](../../../model_worker/runtime-profiles.build.json) | 验证 90 秒，镜像构建 600 秒 |
| 业务推理 | `.tmp/inference-runtime-large.json` | [正式推理配置](../../../model_worker/runtime-profiles.inference.json) | 大图推理 3600 秒 |

用 `WorkerConfig.read` 将新旧配置分别解析后逐项比较，两个结果均相等，包括镜像、依赖、硬件准入和资源限制。示例配置仍可用于演示。连接参数和凭据继续由本机环境文件提供。迁移时保留旧文件和 IDE 参数备份，首次真实任务成功后才删除临时推理配置。需要恢复旧路径时，可将等价的正式推理 JSON 复制到原位置，构建端切回示例，复核两份配置后再启动。

## 本机目录清理

执行前核对 Git 已跟踪文件、工作树、IDE 启动参数和 SDK、脚本和其他工作区引用、运行进程、计划任务及服务。用户确认清单后，再核对绝对路径、链接、文件数与大小。逐项目录和旧配置的依据见[清理明细](cleanup.csv)。

- 删除 10 个根目录、36 个 `.tmp` 子目录和一份旧推理配置。共 44,449 个文件，按文件长度合计 1,927,848,005 字节（1.80 GiB）。删除前后卷可用空间从 10,354,688,000 变为 12,402,561,024 字节。卷差额受分配单元和同期写入影响。
- 另在以下历史测试路径下从内到外删除 186 个空目录。仅处理 `test_*` 目录及其空子目录，非递归删除，文件字节均为 0。

| `.tmp/` 下的测试路径 | 删除的空目录数 |
|---|---:|
| `issue34` | 48 |
| `p0-compact-green`、`p0-concurrent-green`、`p0-concurrent-red`、`p0-green`、`p0-red`、`p0-restoration-green` | 2、2、2、2、1、2 |
| `p46roots-green`、`p46tdd`、`p46verified` | 18、9、9 |
| `pytest-of-Administrator`、`s07` | 32、49 |
| `ticket63-web-green`、`ticket63-web-green2`、`ticket63-web-green3`、`ticket71` | 1、1、1、7 |

普通 `.venv` 仍登记为 PyCharm SDK，保留。保留两个 Worker 的作业目录、锁、包含链接的 `retro68-web-full`、未确认为废弃的脚本和样本。未清理 `uploads/`、`runtime-prep/`、模型资产、统一推理入口、有效 IDE 设置、`.codegraph`、`.omc` 和验收证据。

清理前后完整读取 [S01 基线](../baseline/README.md) 的 7 个文件。按完整路径排序，每行取大写 SHA256、一个空格和 Windows 仓库相对路径，使用 LF 连接，无末尾换行。两次 UTF-8 清单的 SHA256 均为 `D078B2E42B80CC1A8C9CBA4A6A26CB8963F565DF43D4ABC89AFA0EBBCE55340F`。

## 验证记录

在后端根目录使用上述 Web 解释器。按[模型发布清单](../model-archive/releases.json)核对当前 Xception、LCD-Net、HANet、Changer 四份 ZIP 的 SHA256，分别设置 `WORKER_XCEPTION_PACKAGE`、`WORKER_LCD_PACKAGE`、`WORKER_HANET_PACKAGE`、`WORKER_CHANGER_PACKAGE`。业务库仅执行只读预检。集成检查由项目脚本创建临时 PostgreSQL/PostGIS 库，校验库名和本轮标记，独立进程复核隔离目标。

```powershell
python -X utf8 -m pytest tests/model/test_model_worker_profiles.py tests/model/test_model_worker_preflight.py -q
python -X utf8 -m scripts.model_worker_preflight --run-config-dir .idea/runConfigurations --require-model 'DeepLabV3+（Xception）' --require-model LCD-Net --require-model HANet --require-model Changer
python -X utf8 scripts/verify_torch_free_backend.py --level daily tests -q --disable-warnings --tb=short
python -X utf8 scripts/verify_torch_free_backend.py --level all tests -q --disable-warnings --tb=short
```

另在独立 PowerShell 终端用相同的模型包环境运行以下专项。

```powershell
$env:RUN_CONTAINER_INTEGRATION = '1'
python -X utf8 scripts/verify_torch_free_backend.py --level postgres tests/inference/test_standalone_workers.py -k formal -q --disable-warnings --tb=short
```

- 新配置回归先因缺少两个文件失败，迁移后配置和预检测试共 19 项通过。3 个变更测试文件的 Ruff、常规 mypy 检查通过。附加 `--check-untyped-defs` 时，`tests/support/inference.py:189` 有 1 项既有类型错误，在基准复现。
- 沙箱内 Docker 管道和业务库连接受限。获得权限后，按本机 PyCharm 启动参数预检，清理前后均有 14 个生产版本同时匹配两份配置，失败 0 个。审查时发现无 IDE 的命令依赖上一个示例中的变量，现已在两条命令中分别列出四个必需模型。按 [#74 的无 IDE 命令](../../../docs/ticket-74-acceptance.md#在业务环境做交付前检查)复验也通过 14 个版本。
- 无库检查 537 项通过，552 项按环境条件跳过。
- 清理后全量回归 1040 项通过，49 项可选容器用例按默认设置跳过，耗时 463.69 秒。无 Torch Web 启停、数据库迁移、临时库清理均通过。跳过项中有 4 项在下述专项单独通过，其余 45 项未运行。
- 清理前、后各运行一次真实 GPU 专项，均为 4 项通过，6 项未选中。分别在迁移和 ORM 两种建表方式下，用 Xception、LCD-Net 运行上传、构建和新推理。独立入口直接读取正式文件，核对可用状态、严格加载权重、结果版本、分类栅格与面积、二值下载掩膜及作业目录。两轮 Web 启停、迁移和临时库清理均通过。
- 业务页面提交、历史找回及下载未在业务库执行。HANet 和 Changer 本次核对了版本和环境匹配，未实际跑这两个模型的推理。未做持续一小时的超时测试。
