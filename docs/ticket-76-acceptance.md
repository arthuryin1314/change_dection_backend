# #76 单期地物识别矢量导出验收

## 进入系统验收

后端分支为 `feature/76-identification-vector-export`，前端分支为 `feature/76-identification-vector-export-ui`。本机业务后端解释器 `E:/anaconda3/envs/change-detection-web/python.exe` 已安装 Fiona 1.10.1 和 Shapely 2.1.2。新环境按后端 `requirements.txt` 安装依赖。

在后端仓库根目录，用已有业务 `.env` 启动 API。

```powershell
& 'E:/anaconda3/envs/change-detection-web/python.exe' -m uvicorn main:app --host 127.0.0.1 --port 8000
```

在前端仓库根目录运行 `npm.cmd run dev`，打开终端显示的地址，使用本人的业务账号登录。

1. 打开「地物识别历史」，选择一条已完成且分类图可读取的本人记录。依次选择 GeoPackage、Shapefile ZIP，每次点击「导出矢量」。这些步骤直接读取保存结果，无需启动推理 Worker。
2. 打开「地物识别」，选择影像及可用生产模型，点击「地物识别」。结果显示后，从页面顶部按同样方式导出两种格式。提交需要重新推理的组合时，按日常配置启动推理 Worker。
3. 用 GIS 打开 `.gpkg`。将 ZIP 解压后打开 `.shp`，确认同目录包含 `.shx`、`.dbf`、`.prj`、`.cpg`。两个图层均沿用结果栅格的坐标系，`class_name` 可读出中文地类，`area_m2` 的单位是平方米。在缺少原始结果栅格的旧记录上操作，页面应显示「缺少原始结果栅格，无法导出矢量」。

## 隔离浏览器验收

真实浏览器经 Vite 代理连接隔离 API 和 PostgreSQL/PostGIS。用隔离账号选择已保存的 8 列 × 6 行样例，从结果页和本人历史详情各下载两种格式，共四件。Fiona 重新打开后，四件均为 EPSG:4326、5 个有效图斑，中文属性包含「其他／背景」「水系」「种植土地」「房屋建筑」。每个格式跨入口的几何和属性一致，图斑总面积约为 12,577,907.77 平方米。ZIP 各含 5 个配套文件。样例覆盖同类共边、仅对角接触、单像元、内部 NoData 孔洞和有效背景。

从旧历史详情导出时，浏览器显示规定提示，随后按钮恢复可操作。经同一代理用第二个隔离账号直接请求该成果返回 404。四件浏览器下载和旧记录提示截图保存在后端仓库本机的 `.tmp/ticket76-browser/`。

隔离验收结束后已停止 API 和 Vite，确认 8000、5173 端口释放，并通过现有工具核实隔离数据库、临时资产和 Worker 环境文件已清理。

## 自动检查和真实栅格复核

- 后端 `scripts/verify_torch_free_backend.py tests -q -ra` 共 698 项通过、75 项跳过。真实 API 的无 Torch 启动、PostgreSQL/PostGIS 集成及临时测试库清理通过。跳过项依赖显式启用的 GPU 或容器、正式模型包或含 Torch 的环境。定点测试用 Fiona 重开两种格式，覆盖 EPSG:4326、英尺投影 EPSG:2227、角单位为 grad 的 EPSG:4807，并以逐像元椭球面积作参考。
- 前端 `node --import jiti/register --test --test-concurrency=1 tests/*.test.mjs` 共 218 项通过。组件覆盖两入口选择与下载、旧记录提示、失败后重试、清除结果后取消下载。真实代理回归确认上游生成超过 30 秒仍可下载。生产构建、`vue-tsc`、Oxlint 和 ESLint 均通过。
- 对一份真实保存的 10,982 列 × 10,980 行 EPSG:32651 栅格执行只读导出并用 Fiona 重开，两个格式均读到 37,634 个图斑，确认 CRS、中文类别和正面积。直接调用导出服务实测 GeoPackage 约 29 秒、Shapefile ZIP 约 33 秒。
