# S02 平台测试与模型源码解耦

[#35](https://github.com/arthuryin1314/change_detection/issues/35) 对应 [Spec #17](https://github.com/arthuryin1314/change_detection/issues/17) 的 US56 和 T02-12。参见 [27 个脚本的去向](../../../docs/script-disposition.md)。原仓库保留模型源码和构包工具。

## 复现方法

使用 Windows x64、Python 3.11.17、pytest 9.1.1 的无 Torch Web 环境。在后端根目录将待验提交导出到空目录，排除根目录的模型源码，保留平台 ZIP 解析服务 `services/model_packages.py`。以 PowerShell 为例，在没有设置外部正式包路径的临时会话执行以下命令。对照组导出时省略 `-- . ':(exclude)model_packages'`，在另一空目录执行同一日常检查，跳过针对源码缺失的断言。

```powershell
$work = Join-Path (Resolve-Path ..) ("s02-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Path "$work/repo" | Out-Null
git archive --format=tar --output="$work/backend.tar" HEAD -- . ':(exclude)model_packages'
if ($LASTEXITCODE) { throw "导出失败" }
tar -xf "$work/backend.tar" -C "$work/repo"
if ($LASTEXITCODE) { throw "解包失败" }
Set-Location -LiteralPath "$work/repo" -ErrorAction Stop
$env:PYTHONPATH = $null
$env:PYTHON_DOTENV_DISABLED = "1"
$env:RUN_CONTAINER_INTEGRATION = "0"
python -c "from pathlib import Path; from importlib.util import find_spec; assert not Path('model_packages').exists() and find_spec('model_packages') is None"
if ($LASTEXITCODE) { throw "仍可访问模型源码" }
python scripts/verify_torch_free_backend.py --level daily --collect-only -q
if ($LASTEXITCODE) { throw "收集失败" }
python scripts/verify_torch_free_backend.py --level daily -q "--junitxml=$work/daily.xml"
if ($LASTEXITCODE) { throw "日常检查失败" }
```

## 实测结果

改动前，缺源码时 `test_change_alignment.py` 和 `test_binary_artifacts.py` 因加载 LCD-Net 失败而无法收集。教程工具读取同一模型的 `alignment.py`，使两种教程 ZIP 的生成测试均失败。现在测试与教程共用[小影像对齐样例](../../../tests/fixtures/pair_alignment.py)，使用固定像元和空间元数据核对平台输出。样例按整幅影像读取，仅用于小图演示。

| 日常无库检查 | 收集 | 通过 | 跳过 | 失败 |
| --- | ---: | ---: | ---: | ---: |
| 基线 `1a14b15b`，含源码 | 966 | 511 | 455 | 0 |
| `80a96b8d`，含源码 | 963 | 508 | 455 | 0 |
| `80a96b8d`，无源码 | 963 | 486 | 477 | 0 |

三次均发现 74 个测试文件。逐项比对 JUnit XML 中的测试类、用例名和参数，确认了以下变化。

- [Runner](../../../tests/inference/test_rs_runner.py) 里原有 3 项网格检查与 LCD-Net 文件中 5 项检查合并为 5 项。CRS、原点、分辨率、宽度和高度不一致时，都要求加载前拒绝、提示不自动重采样、无输出文件。其余 958 项名称保留。
- 缺源码只影响 44 项 `model_source` 专项。它们在含源码副本中有 22 项通过，另有 22 项因缺 Torch 跳过。其余 919 项在两份副本中的结果和跳过原因一致。无库模式另跳过 380 项隔离库测试、49 项 GPU 容器测试和 4 项需要显式提供正式 ZIP 的测试。
- 两份副本都通过了 [空间对齐](../../../tests/inference/test_change_alignment.py) 12 项、[二值产物](../../../tests/binary_change/test_binary_artifacts.py) 9 项、[教程结构](../../../tests/model/test_model_package_tutorial_examples.py) 2 项和 [ZIP 解析](../../../tests/model/test_model_packages.py) 37 项。对齐测试仍检查 CGCS2000 样例的 39 个有效像素、24 个 NoData，以及错误 CRS、仿射偏移和掩膜孔洞。
- [上传和版本隔离](../../../tests/model/test_model_package_upload_postgres.py)、[构建和失败恢复](../../../tests/model/test_model_build_worker.py) 等数据库用例仍被发现，按无库约定跳过。未建库，未运行真实推理或独立 Worker 业务验收。

## 静态检查

对本次修改的 13 个 Python 文件执行 `mypy --ignore-missing-imports --follow-imports=silent` 通过。另对相关测试和辅助文件运行 `ruff check` 通过。给 mypy 增加 `--check-untyped-defs` 时，基线有 34 处错误，修改后仍有 28 处，涉及旧的动态导入、Torch 类型和测试适配器签名。按文件和诊断内容比对，无新增错误。

## 外部 ZIP 与教程样例

在无源码副本中，另将 `WORKER_XCEPTION_PACKAGE`、`WORKER_LCD_PACKAGE`、`WORKER_HANET_PACKAGE` 和 `WORKER_CHANGER_PACKAGE` 分别指向模型库的 DeepLabV3+ Xception 1.0.0、LCD-Net 1.1.0、HANet 1.1.0 和 Changer 1.1.0 正式 ZIP。Open-CD 用例根据 [#72 的验收记录](../../../docs/ticket-72-acceptance.md) 校验权重文件名和摘要，不再读取源码目录的 `source.json`。

```powershell
python scripts/verify_torch_free_backend.py --level daily -q tests/test_deeplab_xception_package.py::test_built_package_contains_only_the_archived_checkpoint_and_inference_assets tests/test_lcd_net_package.py::test_formal_package_contains_only_inference_assets_and_verified_weights tests/test_opencd_package.py::test_formal_packages_are_independent_and_share_only_runtime
if ($LASTEXITCODE) { throw "正式 ZIP 校验失败" }
```

四项均通过，只解析归档和校验资产。该专项与表中未提供 ZIP 的日常检查分开统计。

在无源码副本运行 `python -X utf8 -m scripts.make_model_package_examples --tutorial --output ../tutorial`，重新解析两个结构样例，核对合成权重摘要及归档 ZIP 的 SHA256。单期样例与 [#79 原归档](../../../docs/ticket-79-acceptance.md) 一致。双时相样例另存为 `E:/change_detection/模型库/变化检测/#79 打包教程（结构样例）/change-detection-structure-example-s02.zip`，SHA256 为 `c2a82c26dfb9f9112b6853052f0bd4b10c40fde79e942d7b46c137c564642cdb`。原归档保留。
