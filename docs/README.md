# OxCtl 文档

OxCtl 是 fnOS 的本地底层组件管理面板：**直接命令注入**，不经过 fpk / fnpack / 应用中心。整体按与 fnOS 原生应用相似的方式构建（应用中心登记 + 桌面图标 + iframe 展示）；原生应用通常需要下载并携带各自的运行时依赖，而 OxCtl 直接依赖系统内置的 python3 标准库（`app/server/oxctl.py`），无需额外下载依赖；除应用模板的版本检查与部署会访问上游发布源外，不发起外部网络请求。前端为纯原生 HTML/CSS/JS，以 fnOS 原生应用 iframe 形式展示。

## 文档索引

| 文档 | 内容 |
| --- | --- |
| [api.md](api.md) | HTTP API：认证方式、全部接口、请求/响应字段、状态码、WebSocket 实时通知、拦截（guard）接口、面板「AI 接口」页各卡片与文档/接口的对应关系 |
| [apps.md](apps.md) | 应用注入：创建三方应用、静态目录 / 反向代理两种模式、appcenter 落盘布局、桌面入口、路由规则、应用管理（启停 / 移除 / 更新） |
| [templates.md](templates.md) | 应用模板：内置 EasyTier Web / Tailscale / PeerBanHelper / Cloudflare Tunnel / DDNS-GO / AdGuard Home / Immich、Docker 应用登记 fnOS Docker Compose 与启停桥接、模板 JSON 格式、检查更新、部署/更新/卸载 API、GitHub Actions 自动更新机器人 |
| [systemd.md](systemd.md) | systemd 服务管理：新建自建服务、unit 模板、启停 / 自启 / 日志 / 删除、登记已有单元（adopt）、oxctl 自身单元与安装 / 卸载 |
| [cli.md](cli.md) | `oxctl-cli` 命令行参考（对应面板「AI 接口」页的 CLI 用法）：全部子命令、参数格式、环境变量、输出说明 |

## 架构概览

```
                    fnOS 桌面 / 浏览器
                           │
              ┌────────────┴─────────────┐
              │ /oxctl/   /oxapp/<name>/ │  (宿主 nginx 注入的 location)
              └────────────┬─────────────┘
                           │ unix socket（免 token，仅本机 nginx 可访问）
                           ▼
   /run/oxctl/oxctl.sock ──► oxctl.py  ◄── TCP 127.0.0.1:16767（需 token）
                               │
        ┌──────────────┬───────┴────────┬──────────────────┐
        ▼              ▼                ▼                  ▼
  systemctl /    /etc/hosts +     trim_sac / appcenter   journalctl
  journalctl     apt 定时器       PostgreSQL + /var/apps  （服务日志）
  (自建服务/系统单元) (系统控制: hosts/nft) (注入应用与桌面入口)
```

- 所有路径统一支持 `/app/oxctl/` 前缀（nginx 反代时改写用），后端会自动剥离。
- 写操作（POST / DELETE）使用进程内 `RLock` 串行化，执行成功后通过 WebSocket 广播 `{"notify":["oxctl.state"]}`，前端收到后重新拉取 `/api/state`。
- 后台线程 `_watch_units` 每 8 秒检查登记单元的状态签名，外部（如 `systemctl` 手工）启停时也会经 WebSocket 推送变更通知。

## 运行环境

- 目标系统：fnOS（x86），需要 root 运行。
- Python 运行时：直接使用系统内置的 `python3` 及其标准库，无需 pip、虚拟环境或额外下载依赖。
- 依赖系统命令：`systemctl`、`journalctl`、`su`、`psql`（postgres 用户，应用注入写 appcenter 用）、`getent` / `groupadd` / `useradd` / `usermod` / `setfacl`（应用注入建用户用）、`resolvectl`（可选）。
- 宿主 nginx：`/usr/trim/nginx`，配置目录 `/usr/trim/nginx/conf/conf.d`，并需要把配置追加进 `/usr/trim/share/.restore/ng.conf.zip`（fnOS 重启 nginx 会按此包还原配置，包内条目为加密存储，只能追加不能读取重写）。

### 启动参数（`oxctl.py`）

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--data` | `/var/lib/oxctl` | 数据目录：`api.token`、`state.json`、`oxctl.log`、`hosts.before-oxctl` |
| `--appdest` | 空 | 安装前缀标识，仅写入 `/api/state` 的 `app.appdest` |
| `--www` | `/usr/local/oxctl/www` | 前端静态文件目录 |
| `--socket` | `/run/oxctl/oxctl.sock` | unix socket 路径（启动时 chmod 0666，退出时删除） |
| `--tcp` | `0.0.0.0:16767` | TCP 监听地址；`deploy/oxctl.service` 中固定传 `127.0.0.1:16767` |
| `--templates` | 空（自动取 `<server>/../templates`） | 应用模板目录；也可用环境变量 `OXCTL_TEMPLATES` 覆盖 |
| `--register-self` | — | 把 oxctl 自身注册进 appcenter 后退出（供 `install.sh` 调用） |

## 关键路径

| 路径 | 用途 |
| --- | --- |
| `/usr/local/oxctl/server/oxctl.py` | 后端程序 |
| `/usr/local/oxctl/www/` | 前端静态文件（`index.html`、`app.js`、`style.css`、`icon.png`） |
| `/usr/local/oxctl/templates/` | 应用模板 JSON（`easytier-web.json`、`tailscale.json`、`peerbanhelper.json`、`cloudflared.json`、`ddns-go.json`、`adguardhome.json`、`immich.json`、`qbittorrent.json`、`transmission.json`） |
| `/opt/oxctl-apps/<name>/` | 模板应用的程序与配置目录（`bin/`、`start.sh`、`oxctl-ctl.sh`、`docker-compose.yml`、`icon.png`、`icon_64.png`） |
| `/usr/trim/etc/dockermgr.conf` | fnOS Docker 管理服务配置；docker 类型模板会把 Compose 项目登记进 `projects` 并重启 `dockermgr.service`，卸载时移除 |
| `/usr/local/bin/oxctl-cli` | CLI |
| `/var/lib/oxctl/` | 数据目录（权限 700）：`api.token`、`state.json`、`oxctl.log`、`hosts.before-oxctl`、`upgrade-state.json`、`upgrade.log` |
| `/etc/systemd/system/oxctl.service` | oxctl 自身 systemd 单元 |
| `oxctl-upgrade.service`（临时） | 「关于」页从 GitHub 覆盖更新时由 `systemd-run --unit=oxctl-upgrade --collect` 创建的独立单元，执行 `deploy/install.sh` 后自动回收（避免重启 oxctl 时杀掉更新进程） |
| `/etc/systemd/system/oxctl-<name>.service` | 面板新建的自建服务的单元 |
| `/etc/systemd/system/oxapp-<name>.service` | 注入应用自动创建的单元（`exec` 模式） |
| `/etc/hosts` | 系统控制拦截区块（带 `# >>> oxctl guard begin >>>` 标记；仅 Hosts / Firewall 模式写入，禁用时清空） |
| `/usr/trim/nginx/conf/conf.d/oxctl.conf` | `/oxctl/` 与 `/oxctl/websocket` 反代 |
| `/usr/trim/nginx/conf/conf.d/oxctl-apps.conf` | `/oxapp/` 统一入口反代 |
| `/var/apps/<name>/`、`/var/apps_ui/<name>` | 应用内容目录与 UI 软链 |
| `/vol1/@app{center,conf,home,meta,temp,data}/<name>` | 应用的数据/配置/元信息目录 |
| `/var/lib/oxctl/state.json` | 持久化状态（见下） |

### 数据文件

- **`api.token`**：首次启动生成 `secrets.token_hex(20)`（40 位十六进制），权限 0600；已有且长度 ≥ 16 时复用。
- **`state.json`**：原子写入（先写 `.tmp` 再 `os.replace`），结构：

```json
{
  "version": 1,
  "services": [],
  "apps": [],
  "adopted": [],
  "guard": { "mode": "off", "telemetry": false, "appcenter": false, "liveupdate": false, "events": false, "mediasvc": false, "update": false, "docker": false },
  "timers_original": null,
  "history": [],
  "template_latest": {},
  "self_update": {}
}
```

  - `services`：oxctl 创建的自建 systemd 服务记录。
  - `apps`：注入的三方应用记录。
  - `adopted`：登记显示的已有系统单元。
  - `guard`：拦截模式 `mode`（`off` 禁用 / `hosts` / `firewall`，firewall 包含 hosts 并下发 nftables）、七组拦截开关（`telemetry` / `appcenter` / `liveupdate` / `events` / `mediasvc` / `update` / `docker`）、`firewall_error` 及 `applied_at`。
  - `timers_original`：首次开启 `update` 拦截前的 apt 定时器 enabled 状态（用于关闭拦截时还原）。
  - `history`：操作历史，最多保留最近 80 条（`ts`、`action`、`detail`、`actor`）。
  - `template_latest`：应用模板最近一次上游版本检查结果 `{ "<id>": { "version": "...", "checked_at": "..." } }`（失败时为 `error`）。
  - `self_update`：「关于」页最近一次检查 GitHub 的结果：`{ "checked_at", "remote_version", "remote_sha256", "commit", "commit_title", "commit_time", "mirror" }`；是否可更新在读取时按当前本地 `oxctl.py` 的 sha256 实时比较。
  - 模板创建的应用在 `apps[]` 中额外带 `template`、`template_version`、`template_inputs`、`template_kind` 等字段，见 [templates.md](templates.md)。
- **`oxctl.log`**：启动/停止日志与 HTTP 访问日志、异常堆栈。
- **`hosts.before-oxctl`**：首次写入 `/etc/hosts` 拦截区块前的原始备份。
- **`upgrade-state.json`**：「关于」页覆盖更新的任务状态（`state`：`running`/`done`/`failed`、`from_version`、`to_version`、`commit`、`mirror`、`hosted_before` 升级前寄生服务快照、`stopped_after` 升级后未运行的寄生服务、`hosted_checked`、`rc`、`error`、`started_at`、`finished_at`）。由独立单元 `oxctl-upgrade.service` 写入，重启后保留用于展示结果。
- **`upgrade.log`**：自更新 `deploy/install.sh` 的完整输出与核对结果，供失败排查（`/api/state.update.job.log_tail` 返回末尾）。
- **`tmp/oxctl-self-*`**：自更新暂存目录（下载的 tar.gz、解压源码、`run-upgrade.sh`），完成后清理源码目录，下一次更新开始时清掉全部旧目录。

## 快速开始

```bash
# 安装（幂等，可重复执行）
sudo bash deploy/install.sh

# 查看接口帮助（含 token 说明、全部 endpoint、CLI 摘要）
/usr/local/bin/oxctl-cli help

# 查看总览
/usr/local/bin/oxctl-cli state

# 直接调 HTTP API
TOK=$(cat /var/lib/oxctl/api.token)
curl -s -H "X-OxCtl-Token: $TOK" http://127.0.0.1:16767/api/state
```

安装后刷新 fnOS 桌面即可看到 oxctl 图标，面板入口为 `/oxctl/`。

## 权限与安全说明

| 入口 | 认证 |
| --- | --- |
| `http://127.0.0.1:16767`（TCP） | 需要 token（`X-OxCtl-Token` 请求头 / `Authorization: Bearer` / `?token=` / Cookie） |
| `http://unix:/run/oxctl/oxctl.sock`（经 nginx `/oxctl/`） | 免 token（socket 权限 0666，仅本机 nginx 访问；`/api/state` 会返回 token 供前端使用） |
| `/oxctl/` 下 `/api/health`、`/api/help`、静态前端文件 | 免 token |
| `/oxapp/<name>/` | 经 nginx 直接访问时免 token（随桌面入口暴露给局域网，与原应用自身暴露面一致，请按需注意） |
| `/websocket?type=main` | 与普通接口相同；经 nginx unix socket 免 token，TCP 直连需 `?token=` 或请求头 |

- 请求体上限 2 MiB（超出返回 400 `invalid json body`），仅接受 JSON 对象。
- 审计字段 `actor` 取请求头 `X-OxCtl-Actor`（最长 40 字符）；未提供时，带 `X-OxCtl-Token` 记为 `ai`，否则记为 `ui`。
- 所有跨域/同源说明：面板运行在 iframe 中，接口不设 CORS 头，仅同源访问。

## 相关文件

- `README.md`：项目简介与部署/CLI 速查。
- `deploy/install.sh`、`deploy/uninstall.sh`：安装与卸载脚本。
- `deploy/oxctl.service`：oxctl 自身 systemd 单元。
- `deploy/oxctl.nginx.conf`、`deploy/oxctl-apps.nginx.conf`：nginx 注入配置。
