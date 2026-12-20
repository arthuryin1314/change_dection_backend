# S04 模型材料迁出验收

[工单 #37](https://github.com/arthuryin1314/change_detection/issues/37) 对应 [Spec #17](https://github.com/arthuryin1314/change_detection/issues/17) §4.5、§4.6、T01-07。基准为后端 `9b338525`，平台与模型库分别验证。参见[27 个入口的去向](../../../docs/script-disposition.md)和[模型目录表](../../../docs/agents/model-artifacts.md)。

## 文件与恢复

以下路径以 `模型库` 为根。Git 只保存清单、哈希和验收结果。恢复独立工程还需要外部归档、原始工程和对应权重。

- [原件清单](source.sha256)记录后端原相对路径及工作区字节 SHA256。迁出前逐文件比对了 171 份推理源码及配置、12 个模型工具、9 个专项测试和 2 个退役脚本。原样备份 `公共工具/历史归档/S04-9b338525.zip` 的 SHA256 为 `a71ab86e2a07d02ab73097cb16353f7c0bca4b8ae4efe5c510052051f05d7209`。备份中的旧工具仅供追溯。
- 独立工程快照 `公共工具/历史归档/S04-独立工程.zip` 包含 204 个文件，SHA256 为 `d71a15c99417f8854897fc7e4139ad7701670b1312ab4a46e8ffd96eb3c23b6d`。全部成员已与当前文件逐字节比对。恢复到空目录后，按 `公共工具/原始工程索引.json` 重新建立原始工程联接，或显式传入权重。正式包按清单恢复到各模型的 `03-发布包`。
- [正式归档](releases.json)列出 15 个模型对应的 23 个 ZIP，包含 8 份历史包。逐个比较旧路径与新路径的完整 ZIP 哈希，并读取包内权重校验。15 个当前发布包另与原始工程的生产权重、`source.json` 核对。清单中的 `current` 表示与本次迁出源码的 manifest 版本一致。是否投入生产由系统登记决定。
- [重新构包](builds.json)记录版本、目录、CLI、权重、文件 SHA256、包内容身份和依赖身份。使用真实权重，从仓库外逐个启动隔离解释器，清空 `PYTHONPATH`，确认无法导入后端 `services`、`schemas`、`rs_runner` 或原模型目录。15 个新 ZIP 均通过后端通用解析，权重、依赖、版本与正式包一致。14 个 ZIP 的文件 SHA256 也一致。DeepLab 文本按 LF 打包，避免 Windows 检出换行改变环境摘要。
- SAM_RS 的迁出源码比正式版多了未调用的 `normalize_imagenet` 和两个常量。重建 ZIP 仅 `land_cover_adapter_contract.py` 有差异，单独放在 `03-发布包/复验样本-未发布`。1.0.0 原正式包未替换。未据此推断数值等价。

## 仓库外复现

在模型库的 `公共工具` 目录用 Python 3.11+ 和 `requirements-build.txt` 构包。以下两例还从独立工程快照解出到空目录实测，通过 `--weights` 传入实际权重，重建 ZIP 均与对应正式包逐字节一致。

```powershell
$env:PYTHONPATH = $null
python -I -B -X utf8 scripts/build_deeplab_xception_package.py --weights '../地物识别/01-DeepLabV3+/01-原始工程/production_weights/best_epoch_weights.pth' --output .tmp/s04-land.zip
if ($LASTEXITCODE) { throw '单期构包失败' }
python -I -B -X utf8 scripts/build_lcd_net_package.py --weights '../变化检测/03-LCD-Net/01-原始工程/output/binary92/LCD_Net_best_iou.pth' --output .tmp/s04-pair.zip
if ($LASTEXITCODE) { throw '双时相构包失败' }
Get-FileHash -Algorithm SHA256 -LiteralPath .tmp/s04-land.zip,.tmp/s04-pair.zip
```

其余模型以 `python -I -B -X utf8` 加清单中的 `cli`，再加 `--weights` 和相对模型库的 `weights_path`（从公共工具执行时前加 `../`），输出指定新临时文件。包内环境以对应平台工程的 `environment.yml` 为准。

## 专项和通用回归

原样拷贝时，9 份专项测试在独立进程收集有 8 个错误，包括找不到平台 Manifest 模块。调整后，6 份源码测试与 3 份容器测试保留在 `公共工具/tests`，另有 13 个 CLI 用例。按该目录 README 安装依赖，禁用 pytest 第三方插件自动加载并清除 `PYTHONPATH`。

- `python -X utf8 -B -m pytest -p no:cacheprovider -q -rs` 在有 Torch 的环境中通过 73 项，4 项 GPU 测试默认跳过。覆盖全部 11 个构包入口拒绝不匹配权重、DeepLab 独立构包、正式包防覆盖和适配器行为。复验输出用临时目录。Windows 下构包工具拒绝替换已有的 `03-发布包` 文件。
- `python -X utf8 -B -m pytest -p no:cacheprovider -q -m model_container --run-model-containers` 在本机已批准的 Torch 和 Open-CD 镜像通过 4 项。验证 DeepLab、LCD-Net、HANet、Changer 的真实检查点与概率输出。LCD-Net 数组预测测试隔离对齐入口，实际空间对齐由平台测试和构建 Worker 执行。
- 四项外部 ZIP 解析移交 `tests/model/test_external_model_packages.py`。上传、首个生产版本、二值目录、失败和下线隔离由 `tests/model/test_external_model_package_containers.py` 验证。网格、有效范围、NoData 和 GeoTIFF 回归见 `tests/inference/test_change_alignment.py`、`tests/inference/test_rs_runner.py`、`tests/inference/test_inference_output_spatial.py`。平台不再注册 `model_source` 或按目录有无跳过专项。

## 后端验证

Windows、Python 3.11.17、pytest 9.1.1。先按 [S02 方法](../platform-tests/README.md)将本次工作树的跟踪文件和新增文件复制到空目录，排除原件清单中的所有路径，不带 .env。确认 `find_spec("model_packages") is None`，仅有 5 个运维入口。原件与备份逐项校验、独立构包和隔离回归成功后，再按清单移出后端原件。运行资产、运行镜像和版本规则未改动。

采用[分级检查入口](../../../docs/backend-checks.md)与其隔离目标核验。下表命令均以 `python scripts/verify_torch_free_backend.py` 开头。正式 ZIP 变量按文档分别指向 DeepLab 1.0.0 及 LCD-Net、HANet、Changer 的 1.1.0 归档。

| 范围 | 参数和环境 | 实测 |
| --- | --- | --- |
| 隔离副本，无库且未提供外部包 | `--level daily -q` | 415 通过，429 跳过 |
| 移出后，无库，提供四个外部包 | `--level daily -q` | 419 通过，425 跳过 |
| 无 Torch Web 启停、迁移、隔离 PostgreSQL/PostGIS 和全套回归 | `-q`，提供四包 | 799 通过，45 项容器测试默认跳过 |
| 正式 ZIP 上传、真实构建、GPU 小图校验、目录与版本隔离 | `--level postgres tests/model/test_external_model_package_containers.py -q`，另设 `RUN_CONTAINER_INTEGRATION=1` | 首轮显存不足，清理后按原配置重跑，8 项通过。覆盖数据库迁移和 ORM 两种建表方式 |

所有写库测试由脚本创建随机验收库，核对数据库实际名称和运行标记，独立目录存放资产，退出后删除临时库。全量执行与外部包容器专项之后，调整了共享会话和测试夹具的注册方式，随后针对正式包解析、DeepLab 和 LCD-Net GPU 上传、上传存储、构建 Worker 和矢量验收定点复验，62 项通过，68 项未选。审查后合并三处重复的 Worker 启动与清理逻辑，追加 `-k migration` 复验上述 8 项中的 4 项，全部通过。未运行其余 37 个 GPU 用例。

- `python -m scripts.model_worker_preflight --run-config-dir .idea/runConfigurations` 只读核对实际构建和推理配置。14 个在用生产版本全部匹配，并在只读事务中确认 14 个包内容身份均可追溯到 15 份当前归档。EfficientViM 有归档，未列为当前生产版本。15 份归档在两个配置中均匹配到唯一受控环境。
- 四个支持帮助的运维入口使用新进程从仓库外执行 `--help`。回填工具以不可用 DSN 仅验证导入，未执行回填。8 个测试工具入口也通过独立帮助检查。教程生成回归覆盖单期六类、双时相二值两个结构样例。
- 按 [#72 复验命令](../../../docs/ticket-72-acceptance.md#复验命令)，用 `scripts.verify_model_release` 对 LCD-Net、HANet、Changer 的正式包执行 `before.tif` 与 `after-partial.tif` 小图 GPU 推理。三份输出均保持前期 CRS、仿射变换和 16 × 20 尺寸，逐像素匹配 `expected-partial-valid.tif`，139 个有效像素，181 个 NoData。HANet 和 Changer 还与各自的历史参考掩膜逐像素一致。
- 本机临时静态服务器提供前端 public 目录，按教程链接请求 `/model-package-examples/lcd-net-1.1.0.zip` 返回 200，9,695,717 字节，与正式 ZIP 完全相同。随后完成了[业务页面与真实大图联合验收（AC10）](joint-acceptance.md)，覆盖隔离站点的上传、推理、历史、下载和版本切换。未执行线上发布。
- 20 个涉及的后端 Python 文件通过 `python -m mypy --ignore-missing-imports --follow-imports=silent --explicit-package-bases --disable-error-code import-untyped`，环境未安装 PyYAML 类型存根。Ruff 检查中 `test_binary_change_tasks.py` 的 24 条旧夹具导入诊断与基准相同，其余受检文件通过。模型库工具及专属测试通过 Ruff。
