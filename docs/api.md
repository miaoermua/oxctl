# HTTP 接口文档

后端 `oxctl.py` 基于 `http.server.ThreadingHTTPServer`（TCP）与 `UnixStreamServer`（unix socket）实现，返回 JSON（`Content-Type: application/json; charset=utf-8`，`Cache-Control: no-store`）。

- 本地基址：`http://127.0.0.1:16767`（`deploy/oxctl.service` 启动参数为 `--tcp 127.0.0.1:16767`；代码默认值为 `0.0.0.0:16767`）
- 经 nginx 注入访问：`http://<host>:5666/oxctl/`（反代到 unix socket，路径改写为 `/app/oxctl/`，后端自动剥离 `/app/oxctl` 前缀）
- 所有路径同时兼容带 `/app/oxctl` 前缀（如 `/app/oxctl/api/state`）
- 运行中可随时 `GET /api/help` 获取程序自带的接口清单

## 认证

| 方式 | 示例 |
| --- | --- |
| 请求头 | `X-OxCtl-Token: <token>` |
| Authorization | `Authorization: Bearer <token>` 或 `Authorization: trim <token>` |
| 查询参数 | `?token=<token>` |
| Cookie | `Cookie: oxctl_token=<token>` |

- token 位于 `/var/lib/oxctl/api.token`（`oxctl-cli` 自动读取）。
- unix socket 请求（`server.is_unix = True`）始终视为已认证，因此经 nginx 的 `/oxctl/` 面板无需 token。
- 未认证统一返回 `401 {"ok": false, "error": "unauthorized"}`；GET 请求额外带 `"hint": "需要 X-OxCtl-Token 请求头或 ?token="`。
- token 比较使用 `secrets.compare_digest`。
- 免认证接口：`GET /`、`/index.html`、`/app.js`、`/style.css`、`/icon.png`、`/favicon.ico`、`/api/health`、`/api/help`、`/oxapp/...`。

## 通用约定

- **请求体**：JSON 对象，大小上限 2 MiB；为空视为 `{}`；非法 JSON 或超限返回 `400 {"ok": false, "error": "invalid json body"}`。
- **成功响应**：均带 `"ok": true`；业务失败为 `"ok": false` 并带 `"error"` 文本。
- **状态码**：

| 状态码 | 含义 |
| --- | --- |
| 200 | 成功（部分接口内部失败也会返回 200 并在 body 中带 `ok: false` 或 `warning`，见各接口说明） |
| 400 | 参数非法 / 请求体非法 |
| 401 | 未认证 |
| 404 | 资源不存在 / 未知路径（`{"ok": false, "error": "unknown endpoint", "path": "..."}`） |
| 405 | 方法不支持 |
| 409 | 重名冲突（服务 / 单元已存在） |
| 500 | 服务端执行失败 |
| 502 | `/oxapp/` 反代上游错误（仅应用路由） |

- **方法支持**：`GET`、`POST`、`DELETE`、`PUT`、`PATCH`、`HEAD`、`OPTIONS`（OPTIONS 返回 204，`Allow: GET, POST, DELETE, OPTIONS`）。
- **实时广播**：任何返回状态码 `< 400` 的 `POST` / `DELETE` 执行完成后，都会向所有 WebSocket 客户端广播 `{"notify": ["oxctl.state"]}`。
- **通用字段 `status`**（systemd 单元状态对象，来自 `systemctl show`）：

```json
{
  "exists": true,
  "load": "loaded",
  "active": "active",
  "sub": "running",
  "enabled": "enabled",
  "pid": 1234,
  "restarts": 0,
  "since": "Fri 2026-12-25 10:00:00 CST",
  "exit_code": "0"
}
```

  `exists=false` 时 `load` 为 `not-found`，其余字段为空/0。`enabled` 为 `UnitFileState`（如 `enabled`、`disabled`、`static`、空）。

## 接口总览

| 方法 | 路径 | 认证 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/health` | 否 | 健康检查 |
| GET | `/api/help` | 否 | 接口/CLI 自描述 |
| GET | `/api/state` | 是 | 全局总览 |
| GET | `/api/services/{name}/logs?lines=80` | 是 | 服务 / 注入应用的 journalctl 日志 |
| POST | `/api/services` | 是 | 新建 systemd 服务并启动 |
| POST | `/api/services/{name}/action` | 是 | 服务启停/重启/启用/禁用/重载 |
| DELETE | `/api/services/{name}` | 是 | 删除 oxctl 托管服务 |
| POST | `/api/adopt` | 是 | 登记已有 systemd 单元 |
| DELETE | `/api/adopt/{unit}` | 是 | 取消登记 |
| GET | `/api/systemd/units` | 是 | 可登记的系统 systemd 服务单元列表 |
| GET | `/api/apps` | 是 | 已注入应用列表 |
| POST | `/api/apps` | 是 | 注入/更新三方应用 |
| POST | `/api/apps/{name}/action` | 是 | 应用关联单元的启停操作 |
| DELETE | `/api/apps/{name}` | 是 | 移除注入应用 |
| GET | `/api/icon/{tpl\|app}/{id}` | 是 | 应用图标：联网拉取官方图标并缓存到数据目录 `icons/`；更新/移除时清空缓存，拉取失败返回 404（前端不显示） |
| GET | `/api/templates` | 是 | 应用模板列表（安装状态、可更新版本） |
| POST | `/api/templates/check` | 是 | 检查模板上游最新版本 |
| POST | `/api/templates/{id}/install` | 是 | 按模板部署为 fnOS 原生应用 |
| POST | `/api/templates/{id}/update` | 是 | 按模板当前版本重新部署并重启 |
| GET | `/api/templates/install/progress` | 是 | 模板部署/更新实时进度（`phase`：download/pull/unpack/config/icon/provision/register/start/done/failed、下载字节、停滞秒数），不持状态锁，安装期间可实时读取 |
| DELETE | `/api/templates/{id}` | 是 | 卸载模板应用（含数据目录） |
| GET | `/api/update` | 是 | oxctl 自更新状态（版本、升级任务、寄生服务快照） |
| GET | `/api/upgrade/progress` | 是 | 自更新实时进度（下载字节 / 停滞秒数） |
| POST | `/api/update/check` | 是 | 检查 GitHub `main` 最新版本/提交（可选 `mirror` 加速前缀） |
| POST | `/api/upgrade` | 是 | 从 GitHub `main` 覆盖更新 oxctl |
| GET | `/api/guard` | 是 | 系统控制状态（模式 + 分组） |
| POST | `/api/guard` | 是 | 切换模式（off/hosts/firewall）或分组开关并应用 |
| POST | `/api/guard/apply` | 是 | 按当前模式/开关重新应用（不修改设置） |
| WS | `/websocket?type=main` | 是* | 原生 WebSocket 实时通知 |

\* 经 nginx unix socket 访问时免 token；TCP 直连需 `?token=`（浏览器）或认证请求头。

---

## 面板「AI 接口」页对应内容

前端「AI 接口」标签页（`index.html` 的 `#panel-api`，渲染逻辑在 `app.js` 的 `renderApi` / `loadHelp`）就是本文档与 [cli.md](cli.md) 的面板形态，各卡片对应关系如下：

| 页面元素 | 数据来源 / 对应文档 |
| --- | --- |
| 本地地址 `http://127.0.0.1:16767` | 本机 TCP 入口（见「认证」） |
| 桌面内路由 `/oxctl/` | nginx 注入的 unix socket 入口 |
| 访问令牌（`X-OxCtl-Token`） | `GET /api/state` 的 `app.api_token`，即 `/var/lib/oxctl/api.token`；「复制令牌」按钮写入剪贴板，前端也会存入 `localStorage.oxctl_token` 并随请求头 `X-OxCtl-Token` 发送（401 时弹出令牌输入框） |
| 数据目录（本地） | `GET /api/state` 的 `app.data_dir`（默认 `/var/lib/oxctl`） |
| 「oxctl-cli 用法」代码块 | 静态示例文本（`renderApi` 中 `cli-help`），逐条对应 [cli.md](cli.md) 的子命令：`state`、`add`、`action`、`logs`、`rm`、`adopt`、`unadopt`、`guard`、`apps`、`app-add`、`app-action`、`app-rm`、`guard-get`、`help` |
| 「curl 示例」代码块 | 3 个示例：`POST /api/services`、`POST /api/guard`、`GET /api/state`，均带 `X-OxCtl-Token` 头，见「systemd 服务接口」「拦截（guard）接口」及「示例：完整 curl 流程」 |
| 「API 文档（`/api/help` 实时返回）」 | 点击「AI 接口」标签时实时 `GET /api/help`（免认证），展示后端自描述的 JSON（`auth`、`base`、`endpoints`、`cli`、`example_curl`） |

注意：页面「oxctl-cli 用法」卡片里的 `oxctl-cli app-add demo Demo 8080 --title=演示` 只是展示文本，CLI 实际不解析 `--title=`，标题应写为第 2 个位置参数（`Demo`）；详见 [cli.md](cli.md#app-add)。

## 基础接口

### GET `/api/health`

```json
{"ok": true, "app": "oxctl", "version": "1.0.0"}
```

### GET `/api/help`

返回帮助对象（免认证）：

```json
{
  "ok": true,
  "name": "oxctl",
  "version": "1.0.0",
  "auth": "请求头 X-OxCtl-Token: <token>（token 位于 /var/lib/oxctl/api.token，或由 oxctl-cli 自动读取）；nginx 注入的 /oxctl/ 入口经 unix socket 免 token",
  "base": "http://127.0.0.1:16767",
  "endpoints": [ {"method": "GET", "path": "/api/state", "desc": "总览：服务、拦截状态、外联快照"} ],
  "cli": "oxctl-cli state | add ...",
  "example_curl": "curl -s -H 'X-OxCtl-Token: $(cat /var/lib/oxctl/api.token)' http://127.0.0.1:16767/api/state"
}
```

### GET `/api/state`

全局总览（前端 `app.js` 在页面初始化、每次操作完成后以及收到 WebSocket 状态通知时拉取）：

```json
{
  "ok": true,
  "app": {
    "name": "oxctl",
    "version": "1.0.0",
    "data_dir": "/var/lib/oxctl",
    "appdest": "/usr/local/oxctl",
    "tcp": "127.0.0.1:16767",
    "socket": "/run/oxctl/oxctl.sock",
    "api_token": "<40位十六进制token>",
    "route": "/oxctl/"
  },
  "system": {
    "hostname": "fnos",
    "kernel": "6.x.x-trim",
    "arch": "x86_64",
    "os": "Debian GNU/Linux 12 (bookworm)",
    "trim_version": "1.x.x",
    "uptime_sec": 123456,
    "time": "2026-12-25 10:18:05"
  },
  "services": [ /* 见下文「services 列表元素」 */ ],
  "apps": [ /* 见 apps.md「应用对象字段」 */ ],
  "guard": { /* 见「guard 状态对象」 */ },
  "update": { /* 见「自更新接口（关于页）」 */ },
  "history": [
    {"ts": "2026-12-25 10:00:00", "action": "guard", "detail": "{...}", "actor": "ui"}
  ]
}
```

- `system.trim_version` 读取 `/usr/trim/etc/version`，`os` 读取 `/etc/os-release` 的 `PRETTY_NAME`，`uptime_sec` 读取 `/proc/uptime`。
- `history` 只返回最近 20 条，按时间倒序（最新在前）。
- `services` 列表元素（托管服务）：

```json
{
  "name": "demo",
  "unit": "oxctl-demo.service",
  "title": "演示服务",
  "desc": "",
  "managed": true,
  "exec": "/usr/bin/sleep 3600",
  "workdir": "/",
  "user": "root",
  "restart": "on-failure",
  "enabled_desired": true,
  "file_exists": true,
  "created_at": "2026-12-25 10:00:00",
  "status": { /* unit_status 对象 */ }
}
```

- 已登记的系统单元（`adopted`）元素额外带 `"adopted": true`、`"managed": false`，`name` 为去掉 `.service` 的单元名，`exec` 固定为 `"(systemd 单元由系统维护)"`，`workdir`/`user`/`restart` 为空串，`desc` 缺省为 `"已登记的系统服务"`。

---

## systemd 服务接口

### POST `/api/services` — 新建服务

请求体：

| 字段 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `name` | string | 是 | — | 服务标识，会转小写；正则 `^[a-z0-9][a-z0-9_-]{0,31}$`（1–32 位小写字母/数字/`-`/`_`，字母或数字开头） |
| `exec` | string | 是 | — | `ExecStart`，必须以 `/` 开头，最长 600 字符 |
| `title` | string | 否 | 同 `name` | 显示名称，最长 80 字符 |
| `desc` | string | 否 | `""` | 备注，最长 200 字符 |
| `workdir` | string | 否 | `/` | `WorkingDirectory`，必须绝对路径 |
| `user` | string | 否 | `root` | 运行用户，正则 `^[A-Za-z_][A-Za-z0-9_-]*$` |
| `restart` | string | 否 | `on-failure` | 取值：`no`、`on-success`、`on-failure`、`on-abnormal`、`on-abort`、`always` |
| `env` | object | 否 | `{}` | 环境变量键值对；键名需匹配 `^[A-Za-z_][A-Za-z0-9_]*$`，值中的换行替换为空格 |
| `enabled` | bool | 否 | `true` | 是否 `systemctl enable` |

行为：生成 `/etc/systemd/system/oxctl-<name>.service`（权限 0644）→ `daemon-reload` → 若 `enabled` 则 `enable` → `start` → 读取状态 → 写入 `state.json` 与历史记录（`service.create`）。

```bash
curl -s -X POST -H "X-OxCtl-Token: $(cat /var/lib/oxctl/api.token)" \
  -H 'Content-Type: application/json' \
  -d '{"name":"demo","title":"演示服务","exec":"/usr/bin/sleep 3600","workdir":"/","user":"root","restart":"on-failure","enabled":true}' \
  http://127.0.0.1:16767/api/services
```

响应（200）：

```json
{
  "ok": true,
  "service": {
    "name": "demo",
    "unit": "oxctl-demo.service",
    "title": "演示服务",
    "desc": "",
    "exec": "/usr/bin/sleep 3600",
    "workdir": "/",
    "user": "root",
    "restart": "on-failure",
    "env": {},
    "enabled": true,
    "created_at": "2026-12-25 10:00:00"
  },
  "status": { /* unit_status 对象 */ },
  "unit_file": "/etc/systemd/system/oxctl-demo.service",
  "warning": "unit 已写入，但启动未成功：...",
  "enable_warning": "..."
}
```

- 即使启动失败仍返回 200 且 `ok: true`，并在 `warning` 中说明；`enable` 失败追加 `enable_warning`。
- 冲突返回 409：同名服务已登记，或 `/etc/systemd/system/oxctl-<name>.service` 文件已存在。
- 写入 unit 文件异常返回 500。
- unit 文件模板见 [systemd.md](systemd.md#unit-文件模板)。

### POST `/api/services/{name}/action` — 服务操作

`{name}` 可以是服务 `name`，也可以是 unit 名（带或不带 `.service` 均可，匹配托管服务与已登记单元）。

请求体：`{"action": "start"}`

| action | 执行的 systemctl |
| --- | --- |
| `start` | `systemctl start <unit>` |
| `stop` | `systemctl stop <unit>` |
| `restart` | `systemctl restart <unit>` |
| `enable` | `systemctl enable <unit>` |
| `disable` | `systemctl disable <unit>` |
| `reload` | `systemctl daemon-reload`（同样接受，但错误提示文案未列出） |

响应：

- 成功：`200 {"ok": true, "unit": "...", "action": "start", "status": { ... }}`
- 命令返回非 0：`500 {"ok": false, "unit": "...", "action": "...", "status": {...}, "error": "..."}`
- 未知 action：`400 {"ok": false, "error": "action 需为 start/stop/restart/enable/disable"}`
- 未找到服务：`404 {"ok": false, "error": "未找到服务：<key>"}`

每次调用都会写入历史（`service.<action>`）。

### GET `/api/services/{name}/logs?lines=80` — 服务日志

- `lines` 会被夹紧到 `5–500`，非数字按 80 处理。
- 执行 `journalctl -u <unit> -n <lines> --no-pager -o short-iso`（超时 15 秒），输出截取末尾最多 30000 字符。
- 响应：`200 {"ok": true, "unit": "...", "lines": 100, "log": "..."}`；无日志时 `log` 为 `"(暂无日志)"`。
- `{name}` 支持托管服务 name / unit 名、已登记单元，以及注入应用 name 或 `oxapp-*` 单元（即应用日志）。未找到返回 404。

### DELETE `/api/services/{name}` — 删除服务

- 仅支持 oxctl 托管的服务：依次 `stop`、`disable`、删除 unit 文件、`daemon-reload`，并从 `state.json` 移除，写入历史 `service.delete`。
- 已登记的系统服务（adopted）返回 `400 {"ok": false, "error": "登记的系统服务请用 /api/adopt/{unit} 取消登记，不会改动系统单元"}`。
- 删除 unit 文件失败返回 500。
- 成功：`200 {"ok": true, "unit": "...", "removed": true}`；未找到 404。

### POST `/api/adopt` — 登记已有 systemd 单元

把系统中已有的单元登记进面板显示与操作（不修改系统单元文件）。

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `unit` | 是 | 单元名，缺 `.service` 自动补全；正则 `^[A-Za-z0-9][A-Za-z0-9@._:\\-]{0,119}$` |
| `title` | 否 | 显示名称，默认去掉 `.service` 的单元名，最长 80 字符 |
| `desc` | 否 | 备注，最长 200 字符 |

- 单元在 systemd 中不存在（`LoadState` 为 `not-found`）返回 `404 {"ok": false, "error": "systemd 中不存在该单元：<unit>"}`。
- 已在 `services` 或 `adopted` 中返回 `409 {"ok": false, "error": "已登记：<unit>"}`。
- 成功：`200 {"ok": true, "unit": "docker.service", "title": "Docker", "status": { ... }}`，写入历史 `adopt`。

```bash
curl -s -X POST -H "X-OxCtl-Token: $(cat /var/lib/oxctl/api.token)" \
  -H 'Content-Type: application/json' \
  -d '{"unit":"docker.service","title":"Docker"}' \
  http://127.0.0.1:16767/api/adopt
```

### DELETE `/api/adopt/{unit}` — 取消登记

- `{unit}` 缺 `.service` 自动补全；未登记返回 404；成功返回 `200 {"ok": true, "unit": "docker.service"}`，写入历史 `unadopt`。
- 只删除登记记录，**不会**改动系统单元。

### GET `/api/systemd/units` — 可登记的 systemd 单元

- 执行 `systemctl list-unit-files --type=service --no-legend --no-pager`（失败时回退 `list-units --type=service --all`），取每个单元名，仅保留 `.service`。
- 排除已在 `services` / `adopted` / `apps`（关联 unit）中的单元，以及 `oxctl.service`；排序去重，最多返回 400 个。
- 响应：`200 {"ok": true, "units": ["docker.service", "ssh.service", ...]}`；`systemctl` 不可用时 `units` 为空数组并带 `error` 字段（仍为 200）。
- 供前端「登记已有服务」下拉选择，不修改任何单元。

---

## 应用注入接口

> 完整的参数语义、appcenter 落盘布局、路由与改写规则见 [apps.md](apps.md)。

### GET `/api/apps`

```json
{"ok": true, "apps": [ /* 应用对象，见 apps.md */ ]}
```

### POST `/api/apps` — 注入/更新三方应用

请求体字段：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `name` | string | 是 | 应用标识，转小写；正则 `^[a-z0-9][a-z0-9._-]{0,31}$` 且不含 `..` |
| `title` | string | 否 | 显示名称，默认同 `name`，最长 80 字符 |
| `desc` | string | 否 | 备注，最长 200 字符 |
| `target` / `url` | string | 与 `static` 二选一 | 上游地址：纯数字端口（1–5 位，如 `18081`）会规范化为 `http://127.0.0.1:18081`；否则必须是 `http://` 或 `https://` 开头 |
| `static` / `static_dir` | string | 与 `target` 二选一 | 静态目录绝对路径，必须存在且为目录 |
| `icon` | string | 否 | 图标 URL（仅存入应用记录）；缺省：静态目录存在 `icon.png` 时为 `/oxapp/<name>/icon.png`，否则 `/oxctl/icon.png` |
| `icon_file` | string | 否 | 256px 图标文件绝对路径（写入 `ICON_256.PNG` / `icon_256.png`，模板部署使用） |
| `icon_small_file` | string | 否 | 64px 图标文件绝对路径（写入 `ICON.PNG` / `icon_64.png`）；缺省复用 `icon_file` |
| `unit` | string | 否 | 关联的已有 systemd 单元，必须匹配 `^[A-Za-z0-9_.@-]+\.service$` |
| `exec` / `command` | string | 否 | 启动命令，必须以 `/` 开头；填写后自动创建并管理 `oxapp-<name>.service` |
| `docker` | object | 否 | `{"project":"<compose 项目名>","folder":"<绝对目录>","config_file":"docker-compose.yml"}`：声明为 Docker Compose 应用，生成 `cmd/main -> <folder>/oxctl-ctl.sh` 生命周期桥接并存入应用记录；`project` 需匹配 `^[a-z0-9][a-z0-9_-]{0,31}$` |
| `workdir` | string | 否 | 默认 `/` |
| `user` | string | 否 | 默认 `root`，正则 `^[A-Za-z_][A-Za-z0-9_-]*$` |
| `restart` | string | 否 | 默认 `on-failure`，取值同服务创建 |
| `version` | string | 否 | 写入 appcenter `app.version` 与 manifest，默认 `APP_VERSION` |
| `enabled` | bool | 否 | 仅当本次新建了 `oxapp-<name>.service` 时生效，默认 `true`（`false` 时不 enable） |

约束：

- `target` 和 `static` 至少填一个，否则 `400 {"ok": false, "error": "请填写目标地址（http://127.0.0.1:端口）或静态目录"}`。
- 同时传两者时，行为上静态目录优先（`_serve_app` 先判断 `static` 是否为现有目录）。
- `exec` 存在时忽略请求里的 `unit`，强制使用 `oxapp-<name>.service`；若该单元文件已存在且不属于任何 oxctl 应用，返回 409。
- 同名应用再次 POST 为更新：覆盖 `state.json` 中的记录并复用原 `created_at`，重新落盘与写库。
- 成功：`200 {"ok": true, "app": { ... }, "entry_source": "trim.app-center"}`；若本次创建的 unit 启动失败，追加 `"warning": "unit 已写入但启动失败：..."`。
- 写入应用目录或 appcenter 失败会回滚本次新建的 unit 并返回 500。
- 成功后写入历史 `app.inject`。

```bash
# 反向代理本机端口
curl -s -X POST -H "X-OxCtl-Token: $(cat /var/lib/oxctl/api.token)" \
  -H 'Content-Type: application/json' \
  -d '{"name":"demo","title":"Demo","target":"18081"}' \
  http://127.0.0.1:16767/api/apps

# 静态目录
curl -s -X POST -H "X-OxCtl-Token: $(cat /var/lib/oxctl/api.token)" \
  -H 'Content-Type: application/json' \
  -d '{"name":"docs","title":"Docs","static":"/opt/docs/www"}' \
  http://127.0.0.1:16767/api/apps

# 自动创建托管单元
curl -s -X POST -H "X-OxCtl-Token: $(cat /var/lib/oxctl/api.token)" \
  -H 'Content-Type: application/json' \
  -d '{"name":"svc","title":"自建服务","target":"18082","exec":"/usr/local/bin/myapp","restart":"always"}' \
  http://127.0.0.1:16767/api/apps
```

### POST `/api/apps/{name}/action` — 应用启停操作

请求体：`{"action": "start|stop|restart|enable|disable"}`

- **systemd 应用**（有 `unit`）：存在 `/usr/trim/bin/appcenter-cli` 且 `action` 为 `start|stop|restart` 时优先经 `appcenter-cli start|stop <name>`（`restart` 为 stop 后 start），由其执行 `cmd/main` → `systemctl` 并同步 `appcenter.app.status` 与桌面入口 `trim_sac.entry.state`；失败时回退 `systemctl <action> <unit>`，仍失败返回 `500 {"ok": false, "error": "应用 ... 失败：...", "app": {...}}`。无 `appcenter-cli` 时直接执行 `systemctl <action> <unit>`，返回 `200 {"ok": true, "app": {...}, "status": {...}}`（注意：该回退路径无论 systemctl 返回码如何都返回 200，实际结果以 `status` 为准）。`enable|disable` 始终直接 `systemctl`。
- **Docker 应用**（无 `unit`、有 `docker`）：`action` 仅支持 `start|stop|restart`（`enable|disable` 返回 400）；执行 `/bin/bash <folder>/oxctl-ctl.sh <action>`（内部为 `docker compose -p <project> -f <compose> up -d --remove-orphans` / `stop` / stop+up），成功返回 `200 {"ok": true, "app": {...}, "status": {...}}`，compose 返回非 0 时返回 `500 {"ok": false, "error": "docker compose ... 失败：...", "app": {...}, "status": {...}}`。
- 应用既无 `unit` 也无 `docker` 时返回 `400 {"ok": false, "error": "该应用未关联 systemd 单元"}`。
- 应用不存在返回 404；action 非法返回 400。
- 写入历史 `app.<action>`。

### DELETE `/api/apps/{name}` — 移除应用

执行顺序：

1. 若应用带 `docker`：`docker compose -p <project> -f <compose> down --remove-orphans`，并从 `/usr/trim/etc/dockermgr.conf` 的 `projects` 移除该项目（如有改动则重启 `dockermgr.service`）。
2. 若应用的 unit 属于 oxctl 自动创建（`own_unit: true`）：`systemctl disable --now <unit>`、删除 unit 文件、`daemon-reload`；关联的已有单元（`own_unit: false`）不动。
3. 删除 appcenter 中的 `app_shortcut`、`app_open`、`app_service`、`app_user_group`、`app`，并删除 `trim_sac.entry` 中 `source` 为 `trim.app-center` / `oxctl` / `oxctl-app` 的记录。
4. 删除落盘：`/var/apps_ui/<name>` 软链、`/var/apps/<name>`、`/vol1/@app{center,conf,home,meta,temp,data}/<name>`（含 `@appdata` 数据目录）。
5. 从 `state.json` 移除记录，写入历史 `app.remove`。

响应：`200 {"ok": true, "removed": "<name>"}`；清理 appcenter 失败返回 500，应用不存在 404。

---

## 应用模板接口

模板格式、字段与部署行为详见 [templates.md](templates.md)。

### GET `/api/templates`

返回 `{"ok":true,"templates":[...]}`，每项含 `id`、`name`、`title`、`desc`、`category`、`homepage`、`docs`、`version`、`kind`（`binary`/`docker`）、`inputs`（默认值已渲染）、`installed`、`installed_version`、`app_name`、`compose_project`、`dockermgr_registered`、`open_url`、`inputs_value`、`latest`、`latest_error`、`checked_at`、`best_version`、`update_available`。`/api/state` 返回的 `templates` 与此一致。

### POST `/api/templates/check`

无请求体（`{}`）。逐个请求模板 `upstream` 最新版本并缓存到 `state.json.template_latest`，返回 `{"ok":true,"checked_at":"...","templates":[...]}`；单个上游失败记录到该项 `latest_error`，不使整个请求失败。同步执行，上游较慢时耗时数秒。

### POST `/api/templates/{id}/install`

```json
{ "inputs": { "port": "11211", "config_port": "22020" } }
```

- 400：参数校验失败（如端口越界、必填项缺失）
- 404：模板不存在
- 409：同名应用已存在
- 500：下载、校验、解压、`docker compose pull` 或写入 appcenter 失败（`error` 为具体原因）
- 200：`{"ok":true,"app":{...},"template":{...},"warning":"...","notice":"..."}`（`warning` 在 unit 写入但启动失败、Docker 模板启动容器失败，或 Docker 模板部署成功但未登记到 fnOS Docker Compose 时出现；`notice` 仅在模板声明 `install.auto_start: false`（如 immich、qbittorrent、transmission）时出现，说明已登记但默认未启动容器、需先配置再手动启动，前端只弹一次提醒）

同步执行：二进制模板会下载并校验压缩包、解压、写文件、创建应用；Docker 模板会生成 compose 并拉取镜像、生成 `oxctl-ctl.sh`、把项目登记进 `/usr/trim/etc/dockermgr.conf` 并重启 `dockermgr.service`。`install.auto_start` 默认 `true`，会继续经 `appcenter-cli start` / `oxctl-ctl.sh` 启动容器；为 `false`（当前为 immich、qbittorrent、transmission）时不自动启动，appcenter 登记为 `stopped`，由用户在「应用」页或 fnOS Docker → Compose 点击启动，经 `appcenter-cli` / `oxctl-ctl.sh` 托管。Docker 部署在创建应用阶段失败时会回滚已登记的 Compose 项目（`compose down` + 注销）。CLI 已放宽超时到 900 秒。

### POST `/api/templates/{id}/update`

无请求体。使用已保存的 `template_inputs` 与模板当前 `version` 重新部署，更新 appcenter 版本与 manifest，随后 binary 应用 `systemctl restart oxapp-<name>.service`、Docker 应用若原本在运行则重新启动容器（`appcenter-cli start` / `oxctl-ctl.sh restart`），原本未启动则保持未启动；保留 `/vol1/@appdata/<name>` 数据。返回 `{"ok":true,"from":"旧版本","to":"新版本","app":{...},"template":{...}}`；重启失败时带 `warning`。

### DELETE `/api/templates/{id}`

删除对应应用（桌面入口、appcenter 记录、unit、`/vol1/@appdata/<name>`）并清理 `/opt/oxctl-apps/<name>`；Docker 模板先执行 `docker compose -p <project> down --remove-orphans` 并从 `dockermgr.conf` 注销项目。返回 `{"ok":true,"removed":"<name>","template":"<id>"}`。

## 自更新接口（关于页）

面板「关于」页（`#panel-about`，导航栏最底部）用于查看版本并从 GitHub `main` 分支覆盖更新 oxctl：下载 codeload tar.gz → 解压校验 → 由独立 systemd 单元 `oxctl-upgrade.service`（`systemd-run --unit=oxctl-upgrade --collect`）执行 `deploy/install.sh`，因此重启 `oxctl.service` 不会中断更新进程；`/var/lib/oxctl` 数据与已部署应用保持不变。

**GitHub 加速前缀（可选）**：不内置预留，由调用方自行填写，后端只做 `mirror + GitHub 原始地址` 拼接（末尾自动补 `/`），留空直连。`{"mirror":"https://gh-proxy.com/"}` 时实际请求示例：
`https://gh-proxy.com/https://raw.githubusercontent.com/miaoermua/oxctl/main/app/server/oxctl.py`、`https://gh-proxy.com/https://codeload.github.com/miaoermua/oxctl/tar.gz/refs/heads/main`。

### GET `/api/update`

返回当前版本、上次检查结果、最近一次升级任务与 oxctl 寄生服务快照（不联网；`/api/state` 的 `update` 字段与此一致）：

```json
{
  "ok": true,
  "current_version": "1.0.0",
  "repo": "miaoermua/oxctl",
  "branch": "main",
  "repo_url": "https://github.com/miaoermua/oxctl",
  "checked_at": "2026-12-25 16:00:00",
  "latest_version": "1.0.1",
  "latest_sha256": "<sha256>",
  "latest_commit": "<40位sha>",
  "latest_commit_title": "feat: ...",
  "latest_commit_time": "2026-12-25T08:00:00Z",
  "update_available": true,
  "update_reason": "版本更新",
  "mirror": "https://gh-proxy.com/",
  "job": {
    "state": "done",
    "started_at": "2026-12-25 16:00:00",
    "finished_at": "2026-12-25 16:00:12",
    "from_version": "1.0.0",
    "to_version": "1.0.1",
    "commit": "<7位或完整sha>",
    "commit_title": "",
    "rc": 0,
    "error": "",
    "hosted_before": [ /* 升级前寄生服务快照 */ ],
    "stopped_after": [ /* 升级前运行、升级后未运行的寄生服务 */ ],
    "hosted_checked": true,
    "log_tail": "<upgrade.log 末尾>"
  },
  "hosted": [
    { "kind": "service", "name": "demo", "title": "演示服务", "unit": "oxctl-demo.service", "docker": false, "project": "", "running": true },
    { "kind": "app", "name": "peerbanhelper", "title": "PeerBanHelper", "unit": "", "docker": true, "project": "peerbanhelper", "running": true }
  ]
}
```

- `job.state`：`idle` / `running` / `done` / `failed`。
- `update_available` 实时比较：GitHub `APP_VERSION` 更高，或远端 `oxctl.py` 的 sha256 与本地文件不同即视为有更新（`update_reason` 为 `版本更新` 或 `main 分支代码有变更`）；升级完成后 sha256 一致自动变为已是最新。
- `hosted`（oxctl 寄生服务）= `state.services` 中登记的 systemd 托管服务 + `state.apps` 中带 `unit` 或 `docker` 的注入应用。它们各自是独立 unit / 容器，**升级 oxctl 不会停止它们**；`stopped_after` 是升级结束后自动核对出的异常项（`systemctl is-active` / `docker ps`），前端会提示。
- `progress` 为下载/准备阶段的实时进度，与 `GET /api/upgrade/progress` 同结构：

```json
{"ok": true, "progress": {"active": true, "phase": "download", "bytes": 123456, "total": 0, "stalled_sec": 0.4, "elapsed_sec": 2.1, "error": ""}}
```

`phase`：`download`（流式下载中，`bytes` 为已下载字节；`total` 取响应 `Content-Length`，codeload 通常不返回为 0）→ `prepare`（解压校验）→ `starting`（systemd-run 启动安装）→ `started` / `failed`（`active=false`）。`stalled_sec` 为距最近一次进度更新的秒数，前端在按钮里显示下载字节并在 `stalled_sec ≥ 3` 时追加「停滞 N 秒」，用于判断网络是否卡住。下载在 `POST /api/upgrade` 的请求线程内同步进行，进度接口由另一线程响应（服务为多线程 HTTP）。

### POST `/api/update/check`

```json
{ "mirror": "https://gh-proxy.com/" }
```

读取 `https://raw.githubusercontent.com/miaoermua/oxctl/main/app/server/oxctl.py` 解析 `APP_VERSION` 与 sha256，并从 `https://github.com/miaoermua/oxctl/commits/main.atom` 读取最新提交（atom 失败不影响检查；不调用 `api.github.com`，避免未认证 403 限流）。结果写入 `state.json.self_update`，记历史 `self.check`。返回 `GET /api/update` 同结构，另带 `hosted`。GitHub 请求失败返回 502；`mirror` 非 `http(s)://` 返回 502（`error` 说明原因）。同步执行，通常数秒。

### POST `/api/upgrade`

```json
{ "mirror": "" }
```

同步完成：清理旧 `tmp/oxctl-self-*` → 下载 codeload tar.gz（走 `mirror`，期间可通过 `GET /api/upgrade/progress` 读取字节进度）→ 解压并校验必含文件（`deploy/install.sh`、`deploy/oxctl.service`、nginx 配置、`app/server/oxctl.py`、`oxctl-cli`、前端文件）→ 记录寄生服务快照写 `upgrade-state.json` → 写 `run-upgrade.sh` 并以 `systemd-run` 启动 `oxctl-upgrade.service`（脚本 `sleep 1.5` 后执行 `deploy/install.sh`，输出追加到 `upgrade.log`；结束后把任务置为 `done`/`failed`，核对升级前运行中的寄生服务并写 `stopped_after`）。随后 oxctl 重启，前端轮询 `/api/state` 直到 `job.state` 变为 `done`/`failed`。

- 200：`{"ok":true,"started":true,"from_version":"1.0.0","to_version":"1.0.1","commit":"…","commit_title":"…","note":"…","hosted":[...],"update":{...}}`
- 400：`mirror` 非 http(s)
- 403：非 root 运行
- 409：已有 `oxctl-upgrade.service` 正在执行
- 500：`systemd-run` 启动失败
- 502：下载 / 解压 / 校验失败

## 系统控制（guard）接口

外联拦截分三个模式（`guard.mode`，等级递增）：

| 模式 | 行为 |
| --- | --- |
| `off`（禁用） | 不拦截：清空 hosts 区块、删除 `table inet oxctl_guard`、恢复 apt 定时器；分组开关仅保留为下次启用的记忆 |
| `hosts`（Hosts） | 按已开启分组把域名写入 `/etc/hosts` → `0.0.0.0`，不加载 nftables |
| `firewall`（Firewall） | **包含 Hosts**，并叠加 nftables：把已开启分组的 IP 写入 `table inet oxctl_guard`（output 链按 `ip daddr @<组>_v4` / `ip6 daddr @<组>_v6` `counter drop`） |

分组定义在 `oxctl.py` 的 `GUARD_GROUPS`。每个分组包含 `label`、`desc`、**`scope`（作用域：该组被拦截时对应受限的 fnOS 应用/服务，如 `trim_app_center`、`updatemgr`）**、**`impact`（对功能的影响说明）**、`domains`、**`details`（逐域名用途，`域名 → 说明`）**，以及 `ips`（IPv4）、`ips6`（IPv6）、`ips_extra`（conntrack 观测到但归属未确认）作为 nftables 规则元素。旧版 `state.json` 无 `mode` 字段时按现有开关/hosts 区块迁移：有任一组开启或 hosts 有条目 → `hosts`，否则 `off`。

| 分组 | 名称 | 作用域（受限应用/服务） | 域名（Hosts） | IP（Firewall 下发） | 默认 | 影响 | 附加行为 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `telemetry` | 遥测与配置外联 | `trim_license`、`trim_sac`、`ai_manager` | `swl.fnnas.com`、`cnf.fnnas.com` | `39.108.138.95`、`47.106.94.205`、`47.113.120.89`、`119.23.47.110`、`120.77.175.196`、`120.79.144.119`、`119.23.67.10`（`112.74.35.103` 未确认） | 关 | 只停在线校验与配置拉取（`trim_license` 软授权校验、`trim_sac` 配置/心跳、`ai_manager` nvidia 白名单）；已生效的授权、策略与 AI 运行时白名单继续本地生效，只是不再跟随云端更新 | — |
| `appcenter` | 应用中心轮询 | `trim_app_center` | `aps.fnnas.com` | `39.108.138.95`、`47.106.94.205`、`47.113.120.89`、`119.23.47.110`、`120.77.175.196` | 关 | 仅应用中心后台轮询（实测每 5.1 秒一次短 TLS 连接）；已安装应用、桌面入口与其他服务不受影响，在线列表/备份还原任务领取可能延迟 | — |
| `liveupdate` | 实时更新与热修复 | `updatemgr`（liveupdate） | `apiv2-liveupdate.fnnas.com`、`hotfix-liveupdate.fnnas.com` | `39.108.138.95`、`47.106.94.205`、`47.113.120.89`、`119.23.47.110`、`120.77.175.196`、`47.106.162.249`、`47.106.10.160`、`47.106.134.244` | 关 | 仅实时更新检查、上报与热修复包下载；不影响系统更新源与已安装版本 | — |
| `events` | 事件埋点 | `trim_sac`、`trim_app_center`、`trim_license`、`updatemgr`、`resmon_service` | `event.fnnas.com` | `39.108.138.95`、`47.106.94.205`、`47.113.120.89`、`119.23.47.110`、`120.77.175.196` | 关 | 仅云端事件统计；只上报数据，本机功能与资源监控页面不受影响 | — |
| `mediasvc` | 影视刮削与字幕 | `trim_app_center`（按需触发） | `mediasvc.fnnas.com`、`subtitle-service.fnnas.com` | `39.108.138.95`、`47.106.94.205`、`47.113.120.89`、`119.23.47.110`、`120.77.175.196` | 关 | 仅影视刮削（海报/元数据）与在线字幕搜索下载；不影响播放、本地文件与已刮削数据 | — |
| `update` | 系统更新源 | `updatemgr`、`apt` 每日定时器 | `repo.fnnas.com`、`static2.fnnas.com` | `118.212.232.41`、`112.90.45.172`、`112.90.45.175`；IPv6 `2408:874c:0:12::76d4:e829`、`2408:8756:e2ff:201:8000:0:b00:80`、`2408:8756:e2ff:201:8000:0:b00:89` | 关 | 停止系统更新检查与更新包下载；不影响已安装版本、应用与当前运行服务 | 拦截生效时 `disable --now` 两个 apt 定时器 |
| `docker` | Docker 官方镜像源 | `dockermgr` | `docker.fnnas.com` | `171.15.36.24` | 关 | 仅内置 Docker 官方镜像加速域名；不影响已拉取本地镜像与运行中容器 | — |

> 前 5 组（`telemetry`、`appcenter`、`liveupdate`、`events`、`mediasvc`）来自 2026-12-25 对 NAS 侧外联的实测与飞牛二进制字符串审计：临时关闭 telemetry 拦截后抓 8 分钟，实际出现的是 `aps.fnnas.com`（`trim_app_center` 每 5.1 秒一次，94 次）与 `apiv2-liveupdate.fnnas.com`（`updatemgr` 1 次）；`aps.fnnas.com` 在恢复拦截后的 90 秒对照抓包中仍然每 5 秒出现，说明它此前未被任何拦截覆盖。`event.fnnas.com`、`mediasvc.fnnas.com`、`subtitle-service.fnnas.com`、`hotfix-liveupdate.fnnas.com`、`swl.fnnas.com`、`cnf.fnnas.com` 在该窗口内未触发，来源为各进程二进制内嵌域名。
>
> CDN 域名（`static2.fnnas.com`）的 IP 会轮换，Firewall 模式实际丢包以 `ips` 元素为准，启用前可重新采集。

### GET `/api/guard`

返回 `{"ok": true, ...guard 状态对象}`：

```json
{
  "ok": true,
  "mode": "off",
  "modes": [{"key": "off", "label": "禁用"}, {"key": "hosts", "label": "Hosts"}, {"key": "firewall", "label": "Firewall"}],
  "enabled": {"telemetry": false, "appcenter": false, "liveupdate": false, "events": false, "mediasvc": false, "update": false, "docker": false},
  "groups": {
    "telemetry": {
      "label": "遥测与配置外联", "desc": "...",
      "scope": "trim_license（swl 软授权）、trim_sac（cnf 配置/心跳）、ai_manager（nvidia 白名单）",
      "impact": "只停在线校验与配置拉取；已生效的授权、策略与 AI 运行时白名单继续在本地生效，不会立即失效，只是不再跟随云端更新。",
      "domains": ["swl.fnnas.com", "cnf.fnnas.com"],
      "details": {
        "swl.fnnas.com": "trim_license 软授权校验（/api/v2/license/check）",
        "cnf.fnnas.com": "trim_sac 安全配置/心跳下发；ai_manager 拉取 nvidia runtime 白名单（/api/v2/vals?keys=ai-manager）"
      },
      "ips": ["39.108.138.95", "..."], "ips6": [], "ips_extra": ["112.74.35.103"],
      "default": false
    }
  },
  "hosts_file": "/etc/hosts",
  "hosts_block": ["0.0.0.0 swl.fnnas.com"],
  "hosts_backup": "/var/lib/oxctl/hosts.before-oxctl",
  "firewall": {
    "engine": "nftables", "table": "inet oxctl_guard", "mode_active": false,
    "applied": false, "error": "",
    "plan_file": "/var/lib/oxctl/guard-firewall.nft",
    "script": "table inet oxctl_guard { ... }"
  },
  "timers": {
    "apt-daily.timer": {"enabled": "enabled", "active": "active"},
    "apt-daily-upgrade.timer": {"enabled": "disabled", "active": "inactive"}
  },
  "external_conns": [{"dst": "1.2.3.4", "port": "443", "conns": 2}],
  "applied_at": "2026-12-25 10:00:00"
}
```

- `mode`：当前拦截模式；`modes` 为可选值及显示名。
- `firewall.applied`：仅 `mode=firewall`、`script` 非空且 `nft list table inet oxctl_guard` 成功时为 true；`script` 只包含已开启分组；`error` 为最近一次下发失败原因（hosts 模式下失败也照常写入 hosts）。
- `hosts_block`：`/etc/hosts` 中 `# >>> oxctl guard begin >>>` 与 `# <<< oxctl guard end <<<` 之间的条目。
- `external_conns`：只读解析 `/proc/net/nf_conntrack`，汇总非内网目的地（排除 `10.*`、`127.*`、`172.16–31.*`、`192.168.*`、`224.*`、`239.*`、`255.*`、`0.0.0.0`、`169.254.*`）的 `dst:port` 连接数，取前 12 条；文件不可读时为空数组。

### POST `/api/guard`

请求体可含模式与分组开关，**只更新 body 中出现的键**，未出现的保持原值：

```json
{"mode": "firewall"}
```

- 也可一次设置多个：`{"mode": "hosts", "telemetry": true, "appcenter": true, "update": true, "docker": false}`；未知分组键忽略。
- `mode` 仅支持 `off` / `hosts` / `firewall`，非法返回 `400 {"ok": false, "error": "mode 仅支持 off / hosts / firewall"}`。
- 行为：
  1. 首次在非 `off` 模式且开启 `update` 时，把两个 apt 定时器的原始 `is-enabled` 状态记入 `state.json` 的 `timers_original`。
  2. 重写 `/etc/hosts`：`mode=off` 时清空 oxctl 区块；`hosts` / `firewall` 按已开启分组的域名追加新区块（无条目时不留标记）；写入前备份原始 hosts 到 `<data>/hosts.before-oxctl`（仅当备份不存在且原 hosts 无 oxctl 标记）；通过 `/etc/.hosts.oxctl.tmp` 原子替换，权限 0644。
  3. 生成 `guard-firewall.nft`（仅已开启分组的 set 与 output 规则）；`mode=firewall` 时先 `nft delete table inet oxctl_guard`，再 `nft -f guard-firewall.nft`；其他模式只删除该表以清理旧规则。失败原因记入 `firewall.error`，hosts 仍生效。
  4. 拦截生效（非 `off`）且开启 `update`：`disable --now` 两个 apt 定时器；否则对 `timers_original` 中原本 `enabled` 的定时器执行 `enable --now`。
  5. 尝试 `resolvectl flush-caches`（超时 5 秒，失败忽略）。
  6. `guard.applied_at` 记录应用时间，写入历史 `guard`（detail 含 `mode` 与各组开关）。
- 响应：`200 {"ok": true, ...guard 状态对象}`（即同 GET 返回结构）。

### POST `/api/guard/apply`

不修改模式与开关，按当前模式/开关重新应用 hosts、nftables 与 apt 定时器（用于手工修复 hosts 被覆盖等场景）。请求体可为空 `{}`。响应同上。

---

## WebSocket 实时通知

协议对齐 fnOS 官方 `/websocket?type=main`（原生 RFC 6455，不是 socket.io）：

- TCP：`ws://127.0.0.1:16767/websocket?type=main&token=<token>`
- 经 nginx：`ws://<host>:5666/oxctl/websocket?type=main`（免 token；前端 `app.js` 会自动带 `&token=`），nginx 对 `/oxctl/websocket` 设 `proxy_read_timeout 3600s` 并转发 `Upgrade`。
- 握手要求 `Sec-WebSocket-Version: 13` 与非空 `Sec-WebSocket-Key`；认证失败返回 401，握手非法返回 400。
- 支持文本帧与分片帧；单帧上限 1 MiB。

### 消息方向

| 方向 | 消息 | 说明 |
| --- | --- | --- |
| 客户端 → 服务端 | `{"req":"ping"}` | 心跳（官方前端每 15 秒发送） |
| 服务端 → 客户端 | `{"res":"pong"}` | 心跳应答 |
| 服务端 → 客户端 | `{"notify":["oxctl.state"]}` | 状态变更通知（写接口成功、外部单元状态变化） |
| 客户端 → 服务端 | `{"req":"state","reqid":"任意"}` | 主动拉取全量状态 |
| 服务端 → 客户端 | `{"reqid":"任意","result":"success","state":{...}}` | 对 `state` 请求的应答，`state` 同 `GET /api/state` |

- 服务端空闲 50 秒无数据时会发送标准 ping 控制帧（opcode 0x9），客户端应回 pong；收到客户端 ping 帧会回 pong（0xA），收到 close 帧（0x8）会回应并关闭连接。
- 前端 `app.js` 收到 `notify` 包含 `oxctl.state` 或 `sysNotify` 时，120ms 防抖后重新 GET `/api/state`；断线后按 1s、2s、4s… 最高 5s 退避重连。
- `_watch_units` 后台线程每 8 秒计算所有登记单元的状态签名（active/sub/enabled/pid/restarts/exists），与上次不同即广播 `{"notify":["oxctl.state"]}`。

## 示例：完整 curl 流程

```bash
TOK=$(cat /var/lib/oxctl/api.token)
BASE=http://127.0.0.1:16767
H=(-H "X-OxCtl-Token: $TOK" -H 'Content-Type: application/json')

# 1) 看总览
curl -s "${H[@]}" "$BASE/api/state"

# 2) 新建服务
curl -s -X POST "${H[@]}" -d '{"name":"hello","title":"Hello","exec":"/usr/bin/python3 -m http.server 18888","workdir":"/"}' "$BASE/api/services"

# 3) 重启 / 看日志
curl -s -X POST "${H[@]}" -d '{"action":"restart"}' "$BASE/api/services/hello/action"
curl -s "${H[@]}" "$BASE/api/services/hello/logs?lines=100"

# 4) 注入应用
curl -s -X POST "${H[@]}" -d '{"name":"demo","title":"Demo","target":"18081"}' "$BASE/api/apps"

# 5) 开关遥测拦截
curl -s -X POST "${H[@]}" -d '{"telemetry":true}' "$BASE/api/guard"

# 6) 删除
curl -s -X DELETE "${H[@]}" "$BASE/api/apps/demo"
curl -s -X DELETE "${H[@]}" "$BASE/api/services/hello"
```
