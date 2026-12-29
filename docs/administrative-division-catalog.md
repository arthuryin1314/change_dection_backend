# 影像区域代码的行政区划数据

内置目录包含 **34 条省级、333 条地级和 2845 条县级记录，共 3212 条**。目录版本 `2025-12-31` 对应来源数据截止日，平台整理更新日期为 `2026-12-29`。民政部每年 1 月发布截至上一年度末的全国各级区划代码，本目录只采用省级、地级和县级建制。[国家地名信息库发布页](https://dmfw.mca.gov.cn/XzqhVersionPublish.html) · [《行政区划代码管理办法》](https://www.gov.cn/gongbao/2025/issue_12226/202508/content_7036972.html)

本次核对时，发布页和公开接口返回 HTTP 403。快照以 dataxiv 留存的民政部名录为底稿，并用同一提交留存的原接口应答、历史代码资料和独立镜像逐条核对。2025 年末截止日期也与独立镜像的来源说明一致。[dataxiv 来源说明](https://github.com/dataxiv/data-district/blob/105e4a4e931ebeebad3b6e6160548418499ceda1/README.md) · [LionixQ 来源说明](https://github.com/LionixQ/administrative-division-code-of-China/blob/a08e4c87b04687b643c089730a75d89e956d99be/README.md)

## 来源与分级对账

| 固定来源 | 省级 | 地级 | 县级 | 与平台快照的差异 |
| --- | ---: | ---: | ---: | --- |
| [dataxiv 备份的 2025 名录](https://github.com/dataxiv/data-district/blob/105e4a4e931ebeebad3b6e6160548418499ceda1/民政部/2025/data.json) | 33 | 333 | 2845 | 3211 条代码、名称、层级一致。台湾省在源表中标记为「资料暂缺」，省级代码另行核实。 |
| [dataxiv 备份的 2025 接口响应](https://github.com/dataxiv/data-district/blob/105e4a4e931ebeebad3b6e6160548418499ceda1/民政部/2025/data-details.jsonl) | 31 | 333 | 2845 | 3209 条代码、名称、层级、`parentCode` 一致。此文件未收录台湾省、香港特别行政区和澳门特别行政区。 |
| [LionixQ 2025 名录](https://github.com/LionixQ/administrative-division-code-of-China/blob/a08e4c87b04687b643c089730a75d89e956d99be/RawData/data.csv) | 31 | 333 | 2845 | 3209 条代码、名称、层级、上级代码一致。此镜像未收录台湾省、香港特别行政区和澳门特别行政区。 |
| [areacodes 2025 名录](https://github.com/yescallop/areacodes/blob/325ae56384fd00cb7debd1889e6118449d11e66b/data/2025.txt) | 34 | 333 | 2845 | 3212 条代码、名称完全一致。 |
| [areacodes 2024 名录](https://github.com/yescallop/areacodes/blob/325ae56384fd00cb7debd1889e6118449d11e66b/data/2024.txt) | 34 | 333 | 2846 | 2025 年增加 `500157` 两江新区，撤销 `500105` 江北区和 `500112` 渝北区。其他代码及其名称一致。 |

- 省级、地级短代码按六位格式右补零。香港特别行政区、澳门特别行政区从名录的 `81`、`82` 转为 `810000`、`820000`。台湾省补 `710000`，与交通运输部公布的省级代码一致。港澳台均收录到省级。[《公路工程建设项目造价数据标准》表 6.2.1-2](https://xxgk.mot.gov.cn/jigou/glj/202009/P020240417546556797527.pdf#page=95)
- 上级代码和路径按真实层级，直辖市区县和省直辖县级行政区划直接挂在省级。例如 `110105` 北京市朝阳区、`429004` 湖北省仙桃市。`320612` 江苏省南通市通州区则经过 `320600` 南通市，可和 `110112` 北京市通州区区分。东莞、中山、儋州、嘉峪关以地级显示，其下无县级候选。
- 重庆市 2025 年区划代码公告独立确认两江新区及两个废止代码。现有影像曾保存的名称、代码仍由影像记录保留。[重庆市民政局公告](https://mzj.cq.gov.cn/zwgk_218/zfxxgkml/tzgg/202512/t20251205_15215632.html)

### 文件 SHA-256

| 文件 | SHA-256 |
| --- | --- |
| [平台快照 `2025-12-31.json`](../services/administrative_division/data/2025-12-31.json)（UTF-8、LF） | `35ac53b292f1e083e3fe456c9d98db8eed66c00f4fa416be774193475624d407` |
| dataxiv `data.json` | `4de3aceb420bb654d8bb9d34d8e0e9fa91922d4fa591f8b654d1b1cc402a3621` |
| dataxiv `data-details.jsonl` | `0de94871615653bfeaac1683a622019a88ad444124f0b9d482c1ea1a7607a333` |
| LionixQ `RawData/data.csv` | `3bce29c497b9efc4064981056ac957c5b0b610eb8cd5998e8197bd3eb2fdd9bf` |
| areacodes `data/2025.txt` | `73520f533c8e3f1aadb3bb55166656a491fb1e7703b2e2172e5694ec8845bab0` |
| areacodes `data/2024.txt` | `4bfd0a05caa1abdf6add54301eebb256156a0044010244ecdb659062cdbc0313` |

## 离线核对和更新

从后端仓库根目录运行核对命令。它验证日期、级别、代码唯一性和上级关系，并输出各级条数。

```powershell
python -m scripts.import_administrative_divisions --check
```

后端启动时会初始化随仓库发布的快照。已应用 [迁移 034](../migrations/034_image_metadata_suggestions.sql) 的环境也可以显式导入。命令使用配置的 `DATABASE_URL`，整个版本在同一事务内写入。

```powershell
python -m scripts.import_administrative_divisions
```

更新前，按新一版的正式发布数据复核各级条数、地区名称、代码和上级关系，记录变更及其依据。快照 JSON 沿用现有文件格式，`version` 填来源数据的截止日期，`updated_at` 填平台整理日期。先在隔离库核对文件、搜索及历史影像，再导入目标库。

```powershell
python -m scripts.import_administrative_divisions --check --snapshot <文件路径>
python -m scripts.import_administrative_divisions --snapshot <文件路径>
```

搜索使用已完整导入的最新版本。显式重复导入同一版本会比较内容，内容一致可安全重试，内容有差异会终止导入。旧版本可按版本与代码核对，既有影像直接读取保存时的名称和代码。让新部署随代码初始化新目录时，更新 `DEFAULT_SNAPSHOT` 指向经核对的新文件。
