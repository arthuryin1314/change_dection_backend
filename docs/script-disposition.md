# S04 后端脚本去向

原有 27 个入口均已登记。后端保留 5 个运维脚本，8 个测试工具从后端根目录通过 `python -m tests.子目录.模块名` 运行。外部路径以模型库为根。参见[迁移记录](../evidence/spec-17/model-archive/README.md)。

## 留在后端 `scripts/`（5 个）

| 脚本 | 用途 |
| --- | --- |
| `model_worker_preflight.py` | 核对 Worker 配置、平台依赖和模型生产版本。 |
| `verify_model_release.py` | 验证传入的模型 ZIP 及试跑结果。 |
| `verify_torch_free_backend.py` | 运行分级后端检查并管理隔离验收库。 |
| `build_opencd_runtime.py` | 构建后端 Worker 使用的 OpenCD 运行时镜像。 |
| `backfill_content_hashes.py` | 对现有业务资产执行内容哈希回填。 |

## 随模型源码迁出（12 个）

统一位于 `公共工具/scripts/`。从 `公共工具/` 运行，构包使用 Python 3.11+ 和 PyYAML。模型目录、版本、依赖、权重、构包命令见[模型清单](../evidence/spec-17/model-archive/builds.json)。

| 脚本 | 目标位置 |
| --- | --- |
| `build_afenet_package.py` | 地物识别模型库的 AFENet 打包入口，随通用打包器迁移。 |
| `build_da_dlv3_package.py` | 地物识别模型库的 DA-DLV3+ 打包入口，随通用打包器迁移。 |
| `build_deepkanseg_package.py` | 地物识别模型库的 DeepKANSeg 打包入口，随通用打包器迁移。 |
| `build_deeplab_xception_package.py` | 地物识别模型库的 DeepLabV3+ Xception 打包工具。 |
| `build_land_cover_package.py` | 地物识别模型库的通用打包工具。 |
| `build_lcd_net_package.py` | 变化检测模型库的 LCD-Net 打包工具。 |
| `build_opencd_package.py` | 变化检测模型库的 HANet/Changer 打包工具，携带这两个包使用的对齐实现。 |
| `build_sam_rs_package.py` | 地物识别模型库的 SAM_RS 打包工具。 |
| `build_transunet_package.py` | 地物识别模型库的 TransUNet 打包入口，随通用打包器迁移。 |
| `build_unet_package.py` | 地物识别模型库的 U-Net 打包入口，随通用打包器迁移。 |
| `build_unetformer_package.py` | 地物识别模型库的 UNetFormer 打包入口，随通用打包器迁移。 |
| `verify_efficientvim_parity.py` | EfficientViM 专项验证工具，用同一检查点对照训练实现与模型包的概率和分类。 |

## 平台测试工具或历史归档（10 个）

两项历史入口仅作为原件保存在 `公共工具/历史归档/S04-9b338525.zip` 的 `scripts/` 中。

| 脚本 | 目标位置 | 依据 |
| --- | --- | --- |
| `benchmark_area_evidence.py` | `tests/benchmark/` | 面积计算、哈希和文件句柄的性能复测工具。 |
| `benchmark_classification.py` | 历史归档 | #36 退役同步分类服务后，旧版基准入口退出。现有排队、推理和历史追溯见 `tests/inference/test_inference_worker.py`。 |
| `make_model_package_examples.py` | `tests/acceptance/` | 生成模型上传和打包教程用的结构样例。双时相教程 ZIP 现在携带 `tests/fixtures/pair_alignment.py` 的小影像对齐示例。 |
| `make_worker_examples.py` | `tests/acceptance/` | 生成构建和推理 Worker 验收输入，包含版本及失败样例。 |
| `measure_valid_area.py` | `tests/benchmark/` | 按窗口测量历史有效面积基准。 |
| `model_worker_acceptance.py` | `tests/acceptance/` | 为手动验收准备、启动和清理隔离环境。 |
| `rs_runner_demo.py` | `tests/acceptance/` | 使用通用适配器复现 runner 的正常与失败场景。 |
| `ticket75_acceptance.py` | `tests/acceptance/` | 生成并核对固定二值栅格结果，供手动验收和自动测试共享。 |
| `ticket78_acceptance.py` | `tests/acceptance/` | 核验矢量下载结果，供手动验收和自动测试共享。 |
| `verify_identification_flow.py` | 历史归档 | 早期地物识别流程验收依赖现有用户、影像、模型记录及外部任务处理。当前自动化覆盖采用隔离库内构造的工作流。 |
