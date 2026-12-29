# 私有影像地图部署与验证

浏览器通过 `GET /api/images/{image_id}/map` 请求预览图片、比对切片和识别底图。请求头使用应用当前账号的 `Authorization: Bearer …`。查询参数为 `layer_name`、`content_version`、`bbox`、`width` 和 `height`。旧记录的内容版本为空时省略 `content_version`。地图范围使用 `EPSG:3857` 下的 `minx,miny,maxx,maxy`，单边支持 1 至 2048 像素。

后端逐次检查登录及本人影像，再核对当前图层和内容版本。地图服务地址、工作区、凭据、WMS 操作与单图层参数由服务端确定。图片响应为 `image/png`，带 `Cache-Control: private, no-store`。反向代理应转发 `Authorization` 并禁用此路径的缓存，覆盖旧路径的代理或 CDN 缓存应在切换时清退。

## GeoServer 配置

切换前先限制 GeoServer 原生端口的访问范围。前后端应配套上线，旧前端仍会尝试直接访问 GeoServer。若删除再创建同名工作区，GeoServer 可能随删除操作一并清除该工作区的读取规则。恢复发布前重新核对规则并用匿名请求复验，不能只看工作区名称。

1. 备份 GeoServer 数据目录中的 `security/layers.properties`，在同版本隔离实例中验证。将 [`geoserver-layers.properties.example`](../config/geoserver-layers.properties.example) 中的工作区规则合入当前配置，将 `change-detection` 替换为 `GEOSERVER_WORKSPACE` 的实际值。可在管理界面的 **Security → Data** 添加对应工作区、全部图层、Read 规则。
2. 将 `ROLE_MAP_BACKEND` 仅授予后端使用的 GeoServer 服务账号，或在工作区规则中填入该服务账号已有的专用角色。`GEOSERVER_USER` 和 `GEOSERVER_PASSWORD` 仅存放在后端环境配置，并保持该服务账号原有的发布和清理权限。应用中的普通账号及管理员均使用应用登录，GeoServer 权限不授予这些账号。
3. 检查个人影像所在工作区的具体图层规则和包含这些图层的工作区或全局图层组。移除个人图层的匿名读取例外，公开图层组中移出个人图层。若同一工作区同时包含必须公开的图层，将它们归到公开工作区或逐个配置经确认的公开图层规则。保留其他工作区原有规则。按部署流程重载后重新核对生效规则。[GeoServer 图层访问规则](https://docs.geoserver.org/stable/en/user/security/layer/)
4. 在 **Tile Caching → Caching defaults** 开启 **Enable Data Security**，确保 GeoWebCache 按图层权限处理请求。检查私有工作区旧的 Tile Layers 和磁盘缓存，将该工作区既有私人图层的缓存条目失效或清除。无需 GeoWebCache 的独立实例可关闭 WMS 直连集成、WMS-C、WMTS、TMS 和自动为新增图层创建缓存。若公开图层仍需使用缓存服务，保留所需服务并逐条验证私有图层被拒绝。[GeoWebCache 权限](https://docs.geoserver.org/stable/en/user/geowebcache/config/#geoserver-data-security) · [GeoWebCache 缓存设置](https://docs.geoserver.org/stable/en/user/geowebcache/webadmin/defaults/)
5. GeoServer 原生入口只对后端和地图运维网络开放。办公端公开入口与 Vite 开发代理均不得转发 `/geoserver`。单独部署的 GeoWebCache 或其他代理也须阻断对私有工作区的读取。部署时检查以前公开过的 `/geoserver/wms`、`/geoserver/{workspace}/wms`、`/geoserver/ows`、`/geoserver/gwc/service/*` 及历史反向代理路径。

## 验证步骤

1. 在隔离环境选用一张有可辨认内容的私有影像，准备图层名、工作区和影像范围。使用浏览器打开甲账号的预览、双图比对和识别叠加，检查 Network 中每个私有地图图片都走应用 `/api/images/{id}/map`，响应为 PNG，路径无登录令牌，且服务端返回禁止缓存的响应头。GeoServer 运维侧用后端服务账号确认同一工作区 WMS 可以返回有效地图，并核对真正的图片像素。
2. 记录一条成功请求的路径和参数。分别清除 Authorization、使用乙账号和应用管理员重放。匿名应返回 401，乙和管理员应返回 404，响应不可包含影像。甲退出后用旧登录凭据重放也应返回 401。替换原图、移除原图、模拟重发图层后以当前甲账号重放旧请求。旧图层或旧内容返回 409，影像已删除返回 404，当前有效的其他图层仍能加载。
3. 从办公端或无 GeoServer 服务凭据的客户端验证历史工作区 WMS、全局 WMS/OWS 和开发代理入口。若仍开放 GeoWebCache，用已知私有图层的有效瓦片坐标验证 WMTS、TMS、WMS-C，以及 WMS 加 `tiled=true` 的路径。若开启了 WCS，同时检查私有工作区和全局入口的 GetCoverage。测试一次未缓存请求、一次重复请求及切换前已经缓存过的地址。各路径均不得返回私有图或切片。GeoServer 的拒绝也可能表现为 HTTP 200 的 XML 服务异常，需查看响应类型、正文和像素；代理返回的 HTML 页面同样不能视为瓦片。
4. 在打开浏览器常规缓存的情况下重复步骤 1 至 3。通过开发代理及实际部署入口分别记录首屏地图加载时间、每张图或切片的请求路径、身份和状态。隔离后端用数据库查询事件测量每片的认证查询及本人影像查询次数与耗时，对照接口总耗时和浏览器实际加载时间。记录本轮测试数据、入口和配置，供同路径负载复测。
5. 若地图服务临时不可用，应用应显示加载失败且不揭示内部地图地址。恢复服务后重新加载同一有效图层，应能重新显示。需要恢复应用旧版本时，应保留 GeoServer 私有工作区防护，继续检查旧入口不能匿名返回受限影像。
