# #70 集中登录部署

主 Web 仍以一个进程运行。需要单独扩展登录计算能力时，可另外启动 `login_app:app`。两个入口使用同一账号库、密码校验、会话签发和账号版本校验。代理只将原有的 `POST /api/users/login` 发往独立入口。查询本人影像、上传和其他业务继续由主 Web 处理。

## 启动与代理

在后端目录使用项目的 Web Python 环境。主 Web 和登录进程使用同一个已完成迁移的 `DATABASE_URL`，以及相同的 `JWT_SECRET_KEY`、`JWT_ALGORITHM` 和 `JWT_ACCESS_TOKEN_EXPIRE_HOURS`。跨主机部署时，通过各自的服务环境注入这些配置。

主 Web 继续使用现有启动命令，例如 `python -m uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1`。需要独立登录时，在各登录服务的 PowerShell 会话设置下列变量。示例适用于代理与应用在同一主机的部署。

```powershell
$env:DB_POOL_SIZE = '10'
$env:DB_MAX_OVERFLOW = '0'
$env:LOGIN_DB_PREWARM = '10'
$env:LOGIN_PASSWORD_THREADS = '4'
```

**四端口按请求轮询。** 与 #70 的 A1 四进程测试使用同样的进程布置。将以下四条命令分别交给四个服务实例，每个实例运行一条。

```powershell
python -m uvicorn login_app:app --host 127.0.0.1 --port 8001 --workers 1
python -m uvicorn login_app:app --host 127.0.0.1 --port 8002 --workers 1
python -m uvicorn login_app:app --host 127.0.0.1 --port 8003 --workers 1
python -m uvicorn login_app:app --host 127.0.0.1 --port 8004 --workers 1
```

下方示例适用于已有的 NGINX 站点。将 `upstream` 和 `map` 放在 `http` 块中，将 `location` 放到现有站点的 `server` 块。等权上游按请求轮询，登录请求失败时保留首次结果。其他 `/api/` 路由，包括登录预检 `OPTIONS`，走主 Web。站点的其他路由按现有配置处理。[NGINX upstream](https://nginx.org/en/docs/http/ngx_http_upstream_module.html) · [NGINX map](https://nginx.org/en/docs/http/ngx_http_map_module.html) · [NGINX proxy](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)

```nginx
# http
upstream change_web {
    server 127.0.0.1:8000;
}
upstream change_login {
    zone change_login 64k;
    server 127.0.0.1:8001;
    server 127.0.0.1:8002;
    server 127.0.0.1:8003;
    server 127.0.0.1:8004;
}
map $request_method $change_login_target {
    ~^POST$ change_login;
    default change_web;
}

# 在现有 server 块内
location = /api/users/login {
    proxy_pass http://$change_login_target;
    proxy_next_upstream off;
}
location /api/ {
    proxy_pass http://change_web;
}
```

**单端口四进程。** 也可以只运行 `python -m uvicorn login_app:app --host 127.0.0.1 --port 8001 --workers 4`，让 `change_login` 只指向 8001。此时四个进程共享监听套接字，由操作系统调度连接，各进程收到的登录请求数量可能不同。

登录入口使用与主 Web 相同的 CORS 设置。启用分流后，用真实账号从网页登录，确认能读取本人目录并正常退出。回退时，将登录请求路由切回主 Web，再停止独立登录服务。

## 各进程参数

| 环境变量 | 默认 | 作用 |
| --- | ---: | --- |
| `LOGIN_PASSWORD_THREADS` | `min(32, CPU 数 + 4)` | 单个 Web 或独立登录进程的专用验密线程数，至少为 1。应用启动时预热线程，关闭时回收。 |
| `DB_POOL_SIZE` | `10` | 每进程常驻数据库连接池大小，至少为 1。可分别在主 Web、独立登录、构建 Worker 和推理 Worker 的启动环境中设置。 |
| `DB_MAX_OVERFLOW` | `20` | 每进程数据库连接池的额外连接上限，可以为 0。 |
| `LOGIN_DB_PREWARM` | `0` | 独立登录进程启动时预建的数据库连接数，范围为 0 到 `DB_POOL_SIZE`。0 表示按需建连。关闭时释放登录进程的数据库连接池。 |

四个登录进程各有四个验密线程和十条数据库连接，池最大占用合计为 40。A1 单进程对照只有主 Web 承担登录，四进程组由独立进程承担登录。两组主 Web 均沿用默认池，测试使用随主 Web 进程启动的隔离合成推理，应用池上限分别为 30 和 70。

生产环境还需计入后台进程。主 Web、构建 Worker 和推理 Worker 若都使用默认配置，会计入最多 90 条，加上独立登录后总上限为 130。按所有实例的 `进程数 × (DB_POOL_SIZE + DB_MAX_OVERFLOW)` 汇总，并为 PostgreSQL 保留连接、运维和其他应用留出空间。

例如，在 PostgreSQL 连接上限为 100、其中预留 3 条的环境，可分别为主 Web、构建 Worker、推理 Worker 配置 20、15、15 条上限。保持池大小为 10 时，三个进程各自的溢出设置为 10、5、5。加上 40 条登录连接，应用合计上限为 90，普通连接剩余最多 7 条。调整主 Web 或后台 Worker 的预算后，需要按实际业务负载复核。

四进程示例是同一台主机上的部署起点。#70 的性能验收仍需在实际部署资源上按同波 158 人、逐人登录到本人目录可操作的口径测量。
