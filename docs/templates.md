# 应用模板（一键部署为 fnOS 原生应用）

面板左侧导航的 **应用** 页（`data-tab="templates"`）提供「应用模板」：按模板 JSON 下载/拉取软件，并复用 oxctl 的应用注入能力创建 fnOS 原生应用（写入 appcenter 四表、`/var/apps/<name>` 布局、桌面图标与 `/oxapp/<name>/` 路由）。安装后可检查上游版本并一键更新。

> 与「应用注入」页的区别：应用注入面向任意程序（自带 `exec` / 静态目录 / 反向代理）；应用模板面向内置的常用软件，由 `app/templates/*.json` 描述下载源、校验方式、systemd / Docker 启动参数与更新来源。

## 内置模板

| 模板 id | 软件 | 部署方式 | 默认端口 | 上游版本源 |
| --- | --- | --- | --- | --- |
| `easytier-web` | EasyTier Web 控制台（`easytier-web-embed`） | 二进制解压 + systemd | Web/API `11211` TCP、配置下发 `22020` UDP | GitHub Release `EasyTier/EasyTier`（`v` 前缀） |
| `tailscale` | Tailscale（`tailscaled` + `tailscale web`） | 二进制解压 + 包装脚本 systemd | Web 管理 `127.0.0.1:8088`（经 `/oxapp/tailscale/` 访问）、WireGuard `41641` UDP | `https://pkgs.tailscale.com/stable/?mode=json` |
| `peerbanhelper` | PeerBanHelper（Docker） | `docker compose` + 登记 fnOS Docker Compose | `9898`（`network_mode: host`） | GitHub Release `PBH-BTN/PeerBanHelper`（`v` 前缀） |
| `cloudflared` | Cloudflare Tunnel 客户端 | 单文件二进制 + systemd | 本机状态/指标 `127.0.0.1:20241`（`/ready`、`/metrics`） | GitHub Release `cloudflare/cloudflared`（无前缀） |
| `ddns-go` | DDNS-GO（动态域名） | 二进制解压 + systemd | Web 面板 `9876` | GitHub Release `jeessy2/ddns-go`（`v` 前缀） |
| `adguardhome` | AdGuard Home（DNS 广告拦截） | 二进制解压 + systemd | Web 面板 `3000`、DNS `53` | GitHub Release `AdguardTeam/AdGuardHome`（`v` 前缀） |
| `immich` | Immich（自托管相册） | `docker compose`（多服务）+ 登记 fnOS Docker Compose | Web 面板 `2283` | GitHub Release `immich-app/immich`（`v` 前缀） |
| `qbittorrent` | qBittorrent（BT/PT 下载器） | `docker compose`（LinuxServer 镜像）+ 登记 fnOS Docker Compose | WebUI `8080`、BT `6881` TCP/UDP | GitHub Release `qbittorrent/qBittorrent`（`release-` 前缀） |
| `transmission` | Transmission（BT/PT 下载器） | `docker compose`（LinuxServer 镜像）+ 登记 fnOS Docker Compose | WebUI `9091`、BT `51413` TCP/UDP | GitHub Release `transmission/transmission`（无前缀） |

### 各模板落盘与行为

所有模板应用：

- 程序/配置目录：`/opt/oxctl-apps/<name>/`（二进制在 `bin/`，脚本、compose 文件、`icon.png`/`icon_64.png` 在此目录）
- 数据目录：`/vol1/@appdata/<name>/`（应用中心布局，卸载时随应用删除）
- 应用名为模板里的 `name`，与「应用注入」共用同一命名空间；若 `apps` 里已存在同名应用则提示已存在。
- 桌面图标：`_provision_app` 写 `/var/apps/<name>/ICON*.PNG` 与 `/vol1/@appcenter/<name>/ui/images/icon_{64,256}.png`，并注册 appcenter 四表；`trim_sac.entry` 由 `trim_sac` 在应用经 `appcenter-cli start` 启动/停止时同步生成（有 `unit` 的模板和 docker 模板都先登记 `status='stopped'`，再用 `appcenter-cli start` 走 `cmd/main` 启动并生成 fnOS 桌面图标与应用中心条目；直接 `systemctl start` 不会触发生成）（模板支持 `icon_url` + `icon_urls` 候选列表，按顺序回退下载官方图标；面板卡片图标经 `/api/icon/tpl/<id>` 运行时拉取并缓存到数据目录 `icons/`，不存仓库）。`appcenter.app` 的 `install_volume_id` / `data_volume_id` 写为卷 ID（`1` = `/vol1`，`data_share_volume_id=0`、`version_id='0'`）：留空会让 `appcenter-cli start` 报 `APP_START_FAILED_INSTALL_VOLUME_NOT_FOUND`（code 11012）。
- **binary 类型**：创建 `/etc/systemd/system/oxapp-<name>.service`（`ExecStart` 为模板渲染出的 `exec`），appcenter 的 `cmd/main` 桥接到 `systemctl start/stop/restart/status <unit>`；安装/更新时由 `create_app` 调 `appcenter-cli start <name>` 启动并同步 appcenter 状态与桌面入口（`appcenter-cli` 不可用或失败时回退 `systemctl start`，失败记 `warning`）。
- **docker 类型**（不建 systemd 单元，也不依赖 `exec`）：
  1. `install.compose` 渲染写入 `{{app_dir}}/<compose_file>`（建议顶层写 `name: "{{name}}"`，与项目名保持一致），并执行 `docker compose -f <compose> pull`；
  2. 生成 `oxctl-ctl.sh`（`start` = `compose -p <project> -f <compose> up -d --remove-orphans`，`stop` = `compose ... stop`，`restart` = stop + up，`status` = 按 label `com.docker.compose.project=<project>` 判断是否有 running 容器）；`start.sh` 仅为兼容入口，等价于 `oxctl-ctl.sh start`；
  3. 写入 `/var/apps/<name>/cmd/main` 桥接到 `oxctl-ctl.sh`，fnOS 桌面 / 应用中心点击启动、停止即调用 `docker compose`；
  4. **登记到 fnOS Docker 的 Compose 列表**：读取 `/usr/trim/etc/dockermgr.conf`，在 `projects` 数组插入 `{"config_file","created","folder","name","source":1}`（保留未知字段与其他项目；按项目名/目录去重；名字冲突时自动改用 `<name>-oxctl` 等后缀并记入 `app.docker.project`），随后 `systemctl restart dockermgr.service` 让 dockermgr 重新加载（dockermgr 内存缓存 `projects`，不重启 UI 不刷新）。登记失败不阻塞部署，结果里带 `warning`，应用仍可由 oxctl 启停；`/usr/trim/etc/dockermgr.conf` 不存在（非 fnOS）时跳过。
  5. **安装默认自动启动，复杂模板可关闭**：默认部署后会启动容器并同步 appcenter（失败只记 `warning` 不阻塞安装）；模板在 `install.auto_start: false`（当前为 `immich`、`qbittorrent`、`transmission`）时只拉镜像、写 compose、登记 dockermgr 与 appcenter 登记（`appcenter.app.status='stopped'`），不自动 `compose up`，方便先改 `/opt/oxctl-apps/<name>/docker-compose.yml` 等文件再启动；安装接口返回一次性的 `notice` 字段，前端仅弹一次提醒（不写入应用 `warning`，之后刷新不重复提示）。启动/停止/重启统一经 `_docker_app_action`：fnOS 上有 `/usr/trim/bin/appcenter-cli` 时优先调用 `appcenter-cli start|stop <name>`（由 appcenter 执行 `cmd/main` → `oxctl-ctl.sh` 并同步 `appcenter.app.status` 与桌面入口 `trim_sac.entry.state`；`restart` 为 stop 后 start；`start` 遇到 appcenter 已是 `running` 时直接走 `oxctl-ctl.sh start` 拉起容器），没有该命令时回退 `oxctl-ctl.sh`。
  6. 更新：重写 compose 并 `pull`；若更新前容器在运行，自动重启（有 `appcenter-cli` 时以 `stopped → start` 重放完整启动流程，否则 `oxctl-ctl.sh restart`）重建；卸载：`docker compose -p <project> -f <compose> down --remove-orphans`，从 `dockermgr.conf` 移除项目并重启 dockermgr，再删除应用与目录。
  7. **与 fnOS Docker 页面双向对齐**：oxctl 后台线程 `_watch_docker_apps` 每 5 秒检查已登记 docker 应用——容器在运行但 `appcenter-cli status` 不是 `running`（例如在 fnOS Docker → Compose 页面点过停止/启动，appcenter 把退出记为 `status='start'`、`is_non_manual_stop=true`，之后不会自动恢复，桌面图标一直不出现）时调用 `appcenter-cli start` 恢复 `running` 并同步桌面入口。`appcenter.app.status` 的 `running/stopped` 与 `trim_sac.entry.state` 一致时桌面图标才显示。

#### `easytier-web`

1. 从 `https://github.com/EasyTier/EasyTier/releases/download/v<ver>/easytier-linux-x86_64-v<ver>.zip` 下载发布包，同版本的 `SHA256SUMS` 用于校验（`sha256sums`）。
2. 仅解压 `easytier-web-embed` 到 `/opt/oxctl-apps/easytier-web/bin/`。
3. 启动命令：

   ```text
   /opt/oxctl-apps/easytier-web/bin/easytier-web-embed \
     --api-server-port <port> --api-host http://<host_ip>:<port> \
     --config-server-port <config_port> --config-server-protocol udp \
     --db /vol1/@appdata/easytier-web/et.db
   ```

   `api-host` 由安装时探测的本机局域网 IP 拼接，浏览器打开 Web 控制台（`http://<host_ip>:<port>/`）后可直接登录/注册并管理节点。
4. 节点接入示例：其他机器 `easytier-core -w udp://<host_ip>:<config_port>/<用户名>`。
5. 面板路由 `/oxapp/easytier-web/` 反代到 `127.0.0.1:<port>`；「打开」按钮使用直连地址 `http://<host_ip>:<port>/`。
6. 更新：替换二进制并重启 `oxapp-easytier-web.service`，`/vol1/@appdata/easytier-web/et.db` 保留。

#### `tailscale`

1. 从 `https://pkgs.tailscale.com/stable/tailscale_<ver>_amd64.tgz` 下载官方静态包，配套 `.sha256` 文件校验（`hex`）。
2. 解压 `tailscaled`、`tailscale` 到 `/opt/oxctl-apps/tailscale/bin/`，写入 `start.sh`：

   ```bash
   tailscaled --state=/vol1/@appdata/tailscale/tailscaled.state \
              --socket=/run/tailscale/tailscaled.sock --port=<port> &
   tailscale --socket=/run/tailscale/tailscaled.sock web \
             --listen 127.0.0.1:<web_port> \
             --prefix /oxapp/tailscale --origin <origin>
   ```

   - `tailscale web` 非 CGI 模式下自身只监听根路径，`--prefix` 仅作为 `URLPrefix` 下发给前端路由（`<Router base={node.URLPrefix}>`）；页面用相对路径加载 `./assets/...` 与请求 `api/...`。oxctl 代理 `/oxapp/tailscale/` 时会去掉该前缀再转发，因此反代目标写根地址 `http://127.0.0.1:<web_port>`，两者配合后浏览器地址、静态资源和 API 都落在 `/oxapp/tailscale/` 下。
   - `--origin` 需要填 `主机[:端口]`（默认 `{{host_ip}}:5666`，**不含** `http://`）：上游 `csrfProtect` 把它与请求 `Origin` 头解析出的 `Host` 做字符串比较，带协议头会不匹配。
   - 首次使用：打开界面登录 Tailscale 账号，或在终端执行 `tailscale --socket=/run/tailscale/tailscaled.sock up`。
3. 需要内核支持 `/dev/net/tun`。

#### `peerbanhelper`

1. 生成 `/opt/oxctl-apps/peerbanhelper/docker-compose.yml`，镜像默认 `ghostchu/peerbanhelper:v<ver>`（Docker Hub 官方镜像，锁定版本），`name: peerbanhelper`、`network_mode: host`、数据卷 `/vol1/@appdata/peerbanhelper:/app/data`、`TZ=Asia/Shanghai`。
2. 执行 `docker compose -f docker-compose.yml pull` 拉取镜像，生成 `oxctl-ctl.sh` 并把项目 `peerbanhelper` 登记进 `/usr/trim/etc/dockermgr.conf` 的 `projects`（重启 `dockermgr.service` 后 fnOS「Docker → Compose」可见，可在那里或 oxctl「应用」页启动/停止/重启）。安装后自动启动容器。
3. 应用图标使用官方仓库图标：`icon_url` = `https://cdn.jsdelivr.net/gh/PBH-BTN/PeerBanHelper@master/src/main/resources/assets/icon.png`，`icon_urls` 依次回退到 `https://raw.githubusercontent.com/miaoermua/fnapp-peerbanhelper/main/ICON_256.PNG` 与官方 raw 地址，分别写入 `ICON_256.PNG`/`icon_256.png` 与 `ICON.PNG`/`icon_64.png`。
4. 面板路由 `/oxapp/peerbanhelper/` 反代 `127.0.0.1:9898`；「打开」按钮为直连地址 `http://<host_ip>:9898/`（PBH 前端使用相对资源路径，子路径代理也可用）。
5. 依赖 fnOS 已安装 Docker（`docker compose` 插件或 `docker-compose`，后端自动探测）。国内拉取失败可在部署弹窗把 `image` 改为镜像源地址（如 `registry.cn-hangzhou.aliyuncs.com/ghostchu/peerbanhelper:latest`）。
6. 更新：重写 compose 镜像标签并 `pull`，若容器原本在运行则自动重启重建容器（有 `appcenter-cli` 时 `stopped → start`，否则 `oxctl-ctl.sh restart`），原本未启动则保持未启动；`/vol1/@appdata/peerbanhelper` 数据保留。卸载会 `compose down` 并从 fnOS Compose 列表注销。

#### `cloudflared`

1. 直接下载单文件 `https://github.com/cloudflare/cloudflared/releases/download/<ver>/cloudflared-linux-amd64`，通过 `install.fetch[].path` 落盘到 `/opt/oxctl-apps/cloudflared/bin/cloudflared`（无压缩包、上游未提供校验文件，模板未配置 `checksum`）。
2. 启动命令：`cloudflared tunnel --metrics 127.0.0.1:<port> run --token "<token>"`；`token` 为必填输入，在 Cloudflare Zero Trust → Networks → Tunnels 创建隧道后获取。
3. `install.target` 为 `http://127.0.0.1:<port>/ready`：oxctl 代理根请求 `/oxapp/cloudflared/` 时直达该路径，桌面图标打开即显示隧道就绪状态（已连接返回 200，未连接返回 503）；`/oxapp/cloudflared/metrics` 可看指标。
4. 更新：替换二进制并重启 `oxapp-cloudflared.service`（token 保存在 `template_inputs` 中复用）。

#### `ddns-go`

1. 下载 `ddns-go_<ver>_linux_x86_64.tar.gz` 与 `checksums.txt`，`sha256sums` 校验后解压 `ddns-go` 到 `bin/`。
2. 启动命令：`ddns-go -l :<port> -f <interval> -c /vol1/@appdata/ddns-go/ddns-go.yaml`，配置文件位于数据目录，卸载前不会丢失。
3. 打开 `http://<host_ip>:<port>/` 在 Web 面板配置 DNS 服务商/域名。

#### `adguardhome`

1. 下载 `AdGuardHome_linux_amd64.tar.gz` 与 `checksums.txt`，`sha256sums` 校验（条目前缀 `./`）后仅解压 `AdGuardHome/AdGuardHome` 到 `bin/`。
2. 启动命令：`AdGuardHome -w /vol1/@appdata/adguardhome --no-check-update`，工作目录（配置 `AdGuardHome.yaml`、过滤列表、统计）在数据目录。
3. 首次启动后打开 `http://<host_ip>:3000/` 按向导初始化；管理面板默认 `3000`，DNS 默认 `53`（若 53 被其他服务占用，需在 AdGuard Home 设置里改端口或停用占用方）。

#### `immich`

1. 按官方 `docker-compose.yml` 生成四服务 compose：`immich-server`、`immich-machine-learning`（CPU）、`valkey:9`（数字摘要与官方一致）与 `postgres:19-vectorchord1.5.0`；容器名带 `oxctl-` 前缀避免与官方示例冲突。
2. 输入：`port`（默认 `2283`）、`db_pass`（PostgreSQL 密码，默认 `immich`，仅字母数字）、`image_tag`（默认 `v{{version}}` 锁定版本，可改 `release` / `v4` 跟随官方发布）。
3. 数据全部落在 `/vol1/@appdata/immich/`：`library/`（上传媒体 → `/data`）、`cache/`（转码缓存）、`model-cache/`（机器学习模型缓存）、`postgres/`（数据库）。
4. 启动/停止/更新与 `peerbanhelper` 相同（登记 fnOS Docker Compose + `oxctl-ctl.sh`）；不同之处是 `install.auto_start: false`：**安装后只拉镜像并登记、默认不自动启动容器**，先弹一次提醒，用户按需改 `/opt/oxctl-apps/immich/docker-compose.yml` 等配置后再在「应用」页或 fnOS Docker → Compose 手动启动（首次拉取镜像体积较大（GB 级），请预留时间与磁盘空间）。

#### `qbittorrent`

1. 使用 Docker Hub 的 LinuxServer 镜像 `linuxserver/qbittorrent:<ver>`（镜像标签与模板版本一致，版本源为 GitHub Release `qbittorrent/qBittorrent` 的 `release-<ver>` 标签）；输入 `image` 可改为国内镜像源。
2. compose（`name: qbittorrent`，容器名 `oxctl-qbittorrent`）：
   - 端口：`{{port}}:{{port}}`（默认 `8080`，同时设 `WEBUI_PORT={{port}}`，LinuxServer 要求映射端口与变量一致）；`{{bt_port}}:{{bt_port}}` TCP 与 UDP（默认 `6881`，并设 `TORRENTING_PORT={{bt_port}}`）。
   - 卷：`/vol1/@appdata/qbittorrent/config:/config`（qBittorrent 配置）、`/vol1/@appdata/qbittorrent/downloads:/downloads`（下载目录）。
   - 环境：`PUID` / `PGID`（默认 `1000` / `1001`，即飞牛默认管理员 `admin`；`id admin` 可确认）、`TZ=Asia/Shanghai`。
3. 初始登录：用户名 `admin`，临时密码打印在容器日志（`docker logs oxctl-qbittorrent`，每次重启容器未改密码会重新生成），首次登录后请在 WebUI 设置里修改。
4. 打开 `http://<host_ip>:8080/` 或在「应用」页点图标（`/oxapp/qbittorrent/` 代理，页面资源为相对路径）；下载文件落在 `/vol1/@appdata/qbittorrent/downloads`。
5. 启动/停止/更新/卸载与 `peerbanhelper` 相同（登记 fnOS Docker Compose + `oxctl-ctl.sh`）；不同之处是 `install.auto_start: false`：**安装后只拉镜像并登记、默认不自动启动容器**，先弹一次提醒，用户按需改 `/opt/oxctl-apps/qbittorrent/docker-compose.yml`（端口、PUID/PGID、卷等）后再在「应用」页或 fnOS Docker → Compose 手动启动。

#### `transmission`

1. 使用 Docker Hub 的 LinuxServer 镜像 `linuxserver/transmission:<ver>`（版本源为 GitHub Release `transmission/transmission`）；输入 `image` 可改为国内镜像源。
2. compose（`name: transmission`，容器名 `oxctl-transmission`）：
   - 端口：`{{port}}:9091`（WebUI 固定容器内 9091，默认映射 `9091`）；`{{peer_port}}:{{peer_port}}` TCP 与 UDP（默认 `51413`，并设 `PEERPORT={{peer_port}}`）。
   - 卷：`/vol1/@appdata/transmission/config:/config`、`downloads:/downloads`、`downloads/complete:/downloads/complete`、`downloads/incomplete:/downloads/incomplete`（Transmission 默认下载目录是 `/downloads/complete`、未完成目录是 `/downloads/incomplete`，预挂载后 Docker 会创建目录并由 LinuxServer 启动脚本修正属主为 `PUID:PGID`）、`watch:/watch`。
   - 环境：`PUID` / `PGID`（默认 `1000` / `1001`）、`TZ=Asia/Shanghai`、`USER` / `PASS`（默认 `admin` / `oxctl`，写入 `settings.json` 的 RPC 认证；两者同时留空则关闭登录认证）。
3. 打开 `http://<host_ip>:9091/`（会 301 到 `/transmission/web/`，HTTP Basic 认证使用部署时的 `USER`/`PASS`）；`/oxapp/transmission/` 同样可用（`oxctl` 代理会把 301 的 `Location` 补上 `/oxapp/transmission` 前缀）。
4. 启动/停止/更新/卸载与 `peerbanhelper` 相同（登记 fnOS Docker Compose + `oxctl-ctl.sh`）；不同之处是 `install.auto_start: false`：**安装后只拉镜像并登记、默认不自动启动容器**，先弹一次提醒，用户按需改 `/opt/oxctl-apps/transmission/docker-compose.yml`（端口、USER/PASS、PUID/PGID、卷等）后再在「应用」页或 fnOS Docker → Compose 手动启动。


## 模板 JSON 格式（`schema: 1`）

模板位于 `app/templates/*.json`，安装后部署到 `/usr/local/oxctl/templates/`（也可用启动参数 `--templates <dir>` 或环境变量 `OXCTL_TEMPLATES` 指定）。目录内所有 `.json` 都会被加载，按 `order`、`id` 排序。

```json
{
  "schema": 1,
  "id": "demo",
  "name": "demo",
  "title": "Demo 应用",
  "desc": "一句话说明",
  "category": "网络",
  "order": 10,
  "homepage": "https://github.com/owner/repo",
  "docs": "https://example.com/docs",
  "icon_url": "https://github.com/owner.png?size=256",
  "icon_urls": ["https://example.com/fallback-icon.png"],
  "version": "1.2.3",
  "port": 8080,
  "upstream": { "type": "github-release", "repo": "owner/repo", "prefix": "v" },
  "inputs": [
    { "key": "port", "label": "端口", "default": "8080", "type": "port" }
  ],
  "open": "http://{{host_ip}}:{{port}}/",
  "install": {
    "type": "binary",
    "fetch": [{ "url": "https://example.com/app-v{{version}}.zip", "as": "release.zip" }],
    "checksum": { "kind": "sha256sums", "file": "SHA256SUMS", "entry": "app-v{{version}}.zip", "target": "release.zip" },
    "extract": { "file": "release.zip", "format": "zip", "include": ["app"], "dest": "bin" },
    "files": [{ "path": "start.sh", "mode": "0755", "content": "#!/bin/bash\n..." }],
    "exec": "{{app_dir}}/bin/app --port {{port}}",
    "target": "http://127.0.0.1:{{port}}",
    "workdir": "{{app_dir}}",
    "restart": "on-failure"
  }
}
```

### 字段说明

| 字段 | 说明 |
| --- | --- |
| `id` / `name` | `id` 为模板标识；`name` 为应用名（`^[a-z0-9][a-z0-9._-]{0,31}$`），用于 appcenter、unit 与路由 |
| `version` | 当前模板锁定的上游版本（纯数字点分，如 `2.7.2`）；机器人只修改此字段 |
| `upstream` | 版本检查来源：`github-release`（`repo`、`prefix`）或 `json`（`url`、`version_key`） |
| `inputs` | 安装时用户可填参数。`type` 支持 `text` / `port`；`default` 支持 `{{host_ip}}`、`{{version}}`、`{{port}}` 等内置变量；实际填写的值保存在应用记录 `template_inputs` 中，更新/重装时复用 |
| `port`（顶层，可选） | 固定端口变量 `{{port}}`，当端口不开放为输入时使用 |
| `open` | 面板「打开」按钮地址；不支持时留空 |
| `icon_url` / `icon_urls` / `icon_small_url` | `icon_url` 为官方图标地址（优先 PNG）；`icon_urls` 可选，为失败时按顺序回退的候选列表；`icon_small_url` 可选，为 64px 图标。部署时先复用运行时图标缓存 `/var/lib/oxctl/icons/tpl-<id>.img`（模板页已拉取过则不再联网），未命中再按 `icon_url` 优先、`icon_urls` 顺序回退下载（单候选超时 8 秒并校验图片 magic）到 `app_dir/icon.png`、`icon_64.png` 并写入 appcenter；全部失败回退 oxctl 默认图标。面板卡片图标由 `/api/icon/tpl/<id>` 运行时拉取并缓存到 `/var/lib/oxctl/icons/`（模板更新/应用更新时清空缓存重拉），拉取失败则不显示图标 |
| `install.type` | `binary`（下载二进制/压缩包 + 可选写文件 + systemd）或 `docker`（compose 文件 + `docker compose pull` + 登记 fnOS Docker Compose + `oxctl-ctl.sh` 生命周期） |
| `install.auto_start` | 仅 `docker` 类型。默认 `true`：安装后自动启动容器；设为 `false` 时只拉镜像/写 compose/登记，不启动容器，返回一次性 `notice` 提醒用户配置后手动启动（当前 `immich`、`qbittorrent`、`transmission` 使用） |
| `install.target` | 反代上游；填入 `/oxapp/<name>/` 路由的目标地址，支持带路径（Tailscale 用根地址；cloudflared 用 `/ready`，根请求直达该路径） |
| `install.exec` | `binary` 类型：systemd `ExecStart`（绝对路径，可带参数）；`docker` 类型不使用 `exec`，由 `oxctl-ctl.sh` + appcenter `cmd/main` 管理 |
| `install.workdir` / `install.restart` | 透传给 `create_app`（默认 `{{app_dir}}` / `on-failure`） |
| `install.fetch` | `binary` 类型：`[{url, as}]`，`as` 为保存到临时目录的文件名（安全 basename）；可选 `path`（相对 `app_dir`）把下载文件直接落盘（单文件二进制，如 cloudflared），`mode` 默认 `0755` |
| `install.checksum` | 可选。`kind: sha256sums` 按 `SHA256SUMS` 行匹配 `entry`；`kind: hex` 取文件中首个 64 位十六进制；`target` 为 `fetch.as` 文件名 |
| `install.extract` | 单个对象或数组：`format` 为 `zip`/`tar.gz`/`tgz`/`tar`，`include` 为按 basename 匹配的文件名列表，`dest` 为相对 `app_dir` 的目录（默认 `bin`），解压后 `chmod` 为可执行（`mode` 可覆盖） |
| `install.files` | `[{path, content, mode}]`，`path` 相对 `app_dir` 且不允许 `..`；`content` 支持模板变量（如 Tailscale 的 `start.sh`）；`binary` 与 `docker` 类型都会写入 |
| `install.image` / `install.compose` | `docker` 类型：镜像（可含 `{{version}}`/输入变量，用于报错提示与 `docker compose pull` 所在 compose）与 compose YAML 内容（渲染模板变量）。compose 建议顶层 `name: "{{name}}"`；实际项目名由 `app.docker.project` 决定并显式传入 `-p`（登记 `dockermgr.conf` 时如遇同名项目会自动加 `-oxctl` 后缀） |
| `install.compose_file` | 可选，限定为 `docker-compose.yml` / `docker-compose.yaml` / `compose.yml` / `compose.yaml` |

### 模板变量

`{{name}}` 形式的占位符在后端渲染，未知变量报错：

| 变量 | 值 |
| --- | --- |
| `version` | 模板 `version` |
| `id` / `name` / `title` | 模板标识、应用名、显示名 |
| `app_dir` | `/opt/oxctl-apps/<name>` |
| `data_dir` | `/vol1/@appdata/<name>` |
| `host_ip` | 安装时探测到的本机局域网 IPv4（兜底 `127.0.0.1`） |
| `port` | 顶层 `port` 或输入 `port`（若声明） |
| 各 `inputs[].key` | 用户填写值（或渲染后的 `default`） |

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/templates` | 模板列表：元信息、`inputs`（默认值已渲染）、`installed`、`installed_version`、`latest`、`latest_error`、`update_available`、`best_version`、`open_url`、`inputs_value`、`compose_project`、`dockermgr_registered` |
| POST | `/api/templates/check` | 请求上游最新版本并缓存到 `state.json` 的 `template_latest`，返回更新后的模板列表；单个上游失败会写入该项 `latest_error`，不影响其他模板 |
| POST | `/api/templates/{id}/install` | body `{"inputs":{"port":"11211"}}`；已安装返回 409；校验/参数错误 400；下载、校验、解压或镜像拉取失败 500。Docker 类型默认拉镜像 + 登记后自动启动，`install.auto_start: false`（如 immich、qbittorrent、transmission）只拉到登记、不启动并在成功时返回一次性 `notice`；失败时回滚已登记的 Compose 项目；登记 fnOS Docker 失败只带 `warning` 不失败 |
| POST | `/api/templates/{id}/update` | 使用模板当前版本与已保存的 `inputs_value` 重新部署并 `systemctl restart`（docker 应用若原本在运行则 `oxctl-ctl.sh restart` 重建容器）；返回 `from`/`to` 与可能的 `warning` |
| DELETE | `/api/templates/{id}` | 卸载：`delete_app` 移除应用、unit、appcenter 记录与数据目录，docker 应用先 `compose -p <project> down --remove-orphans` 并从 `dockermgr.conf` 注销项目，再清理 `/opt/oxctl-apps/<name>` |

`GET /api/state` 的返回新增 `templates` 字段，与 `GET /api/templates.templates` 相同。模板安装/更新/删除与 `/api/apps` 一样记录操作历史（`template.install` / `template.update` / `template.remove` / `template.check`）。

### 应用记录扩展字段

由模板创建的应用在 `state.json` 的 `apps[]` 中额外保存：

```json
{
  "template": "easytier-web",
  "template_version": "2.7.2",
  "template_inputs": { "port": "11211", "config_port": "22020" },
  "template_kind": "binary",
  "template_compose_file": "docker-compose.yml",
  "template_compose_project": "",
  "template_dockermgr_registered": false,
  "template_open": "http://192.168.1.10:11211/",
  "homepage": "https://github.com/EasyTier/EasyTier",
  "version": "2.7.2"
}
```

Docker 类型应用另有：

```json
{
  "docker": { "project": "peerbanhelper", "folder": "/opt/oxctl-apps/peerbanhelper", "config_file": "docker-compose.yml" },
  "template_compose_project": "peerbanhelper",
  "template_dockermgr_registered": true
}
```

`GET /api/state` 中这类应用的 `status` 为容器状态（`active: "active"` 且有 running 容器 / `"inactive"`；`sub` 为 `running`、`running x/y`、`exited` 或 `stopped`）。

`POST /api/apps` 也新增可选字段：`version`（写入 appcenter `app.version` 与 manifest，默认 `APP_VERSION`）、`icon_file`（256px 图标文件，本机绝对路径）、`icon_small_file`（64px 图标文件，缺省复用 `icon_file`）、`docker`（`{project, folder, config_file}`，声明为 compose 应用，生成 `cmd/main` 桥接并支持 `/api/apps/{name}/action` 启停）。

## CLI

```bash
oxctl-cli templates                         # 模板列表
oxctl-cli tpl-check                         # 检查上游版本
oxctl-cli tpl-install easytier-web port=11211 config_port=22020
oxctl-cli tpl-install tailscale
oxctl-cli tpl-install peerbanhelper
oxctl-cli tpl-install cloudflared token=<Tunnel Token>
oxctl-cli tpl-install ddns-go port=9876 interval=300
oxctl-cli tpl-install adguardhome
oxctl-cli tpl-install immich db_pass=immich port=2283
oxctl-cli tpl-install qbittorrent port=8080 bt_port=6881
oxctl-cli tpl-install transmission user=admin pass=oxctl
oxctl-cli tpl-update easytier-web           # 按模板当前版本重装并重启
oxctl-cli tpl-rm peerbanhelper              # 卸载
```

`tpl-install` / `tpl-update` 的 curl 超时放宽到 900 秒（下载与 `docker pull` 可能较慢）。

## GitHub Actions 自动更新机器人

- `.github/workflows/update-templates.yml`：每天 04:17（Asia/Shanghai）及手动触发，运行 `python scripts/update_templates.py`，查询每个模板的 `upstream` 最新版本；有更新时仅改写 `app/templates/*.json` 的 `version` 字段，校验模板后由 `github-actions[bot]` 直接提交并推送到默认分支（提交信息为 `chore(templates): update app template versions`，正文列出 `旧版本 → 新版本` 与检查失败项），不再创建 PR。
- 下载地址、镜像标签、校验文件均按 `{{version}}` 拼接，所以机器人只改版本号；`install.fetch` 中引用的新版本文件若上游命名规则变化，仍需人工改模板。
- 若某个上游查询失败（限流、网络），该模板保留原版本并在提交正文「检查失败」中说明，其余模板照常更新。
- 直接推送要求默认分支允许 `github-actions[bot]` 推送（未被分支保护规则拦截）；由 `GITHUB_TOKEN` 推送的提交不会再次触发 `validate-templates.yml`，所以工作流内已先执行 `--validate`。
- `.github/workflows/validate-templates.yml`：修改模板或脚本时校验所有模板 JSON 结构、变量名、路径，并做 `py_compile` 与 `bash -n`。
- 本地演练：`python scripts/update_templates.py --validate` 或 `python scripts/update_templates.py`（未变化时不改文件）。

### 新增模板检查清单

1. 在 `app/templates/` 新建 `<id>.json`，确保 `name` 未与其他模板或已注入应用冲突。
2. 跑 `python scripts/update_templates.py --validate`。Docker 模板的 compose 可先渲染后用 `docker compose -f <file> config --quiet` 校验。
3. 真机安装：面板「应用」页点击「部署」或 `oxctl-cli tpl-install <id> key=value`。
4. binary 模板验证 `systemctl status oxapp-<name>.service`、`/oxapp/<name>/` 与桌面图标；docker 模板验证 `fnOS Docker → Compose` 出现项目、可启动/停止，以及 oxctl「应用」页的启动/停止/重启；声明 `install.auto_start: false` 的模板（如 immich、qbittorrent、transmission）还要验证安装后容器未启动、接口返回 `notice` 且前端只弹一次提醒，手动启动后容器与桌面入口变为 running；再测试「重新部署」与「卸载」（确认 `dockermgr.conf` 项目已清理、容器已移除）。
