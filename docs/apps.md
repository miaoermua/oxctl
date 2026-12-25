# 应用注入（创建与管理）

OxCtl 的「应用注入」不走 fpk / fnpack / 应用中心安装流程，而是**直接写入 appcenter 数据库与官方应用目录布局**，由 `trim_sac` 自动把 `appcenter` 库同步成桌面入口 `trim_sac.entry`，桌面图标以 iframe 微应用方式内嵌打开；访问路由 `/oxapp/<name>/` 由 oxctl 后端分发（静态目录直接读盘，或反向代理到本机上游端口）。

对应前端「应用管理」标签页的「注入应用」分组，或 API `POST /api/apps` 与 `oxctl-cli app-add`。

## 两条访问路径、三种来源组合

| 模式 | `target` | `static` | `exec` | 说明 |
| --- | --- | --- | --- | --- |
| 反向代理 | 必填 | — | 可选 | 把本机已有服务（或任意 http/https 地址）挂到桌面路由下 |
| 静态目录 | — | 必填 | 可选 | 直接提供静态站点文件，支持 SPA 回退与根路径改写 |
| 自带进程（托管单元） | 可选 | 可选 | 必填 | 自动创建 `oxapp-<name>.service`，应用启停与 systemd 同步 |

- `exec` 存在时总会创建并托管 `oxapp-<name>.service`；启动该 unit 后由 `target`（或 `static`）对外提供页面。
- 仅传 `unit`、不传 `exec` 时，只是把应用关联到一个**已存在**的 systemd 单元（`own_unit: false`），移除应用时不会动该单元。
- `target` 和 `static` 至少提供一个，否则 400。

## 请求参数（POST /api/apps）

| 字段 | 类型 | 必填 | 默认 | 规则 |
| --- | --- | --- | --- | --- |
| `name` | string | 是 | — | 转小写；`^[a-z0-9][a-z0-9._-]{0,31}$`，且不能包含 `..`；最长 32 位 |
| `title` | string | 否 | `name` | 显示名称，最长 80 字符 |
| `desc` | string | 否 | `""` | 备注/应用描述，最长 200 字符 |
| `target`（别名 `url`） | string | 二选一 | — | 纯数字 1–5 位视为端口 → `http://127.0.0.1:<端口>`；否则必须 `http://` 或 `https://` 开头；最长 500 字符 |
| `static`（别名 `static_dir`） | string | 二选一 | — | 绝对路径，且必须是已存在的目录；最长 500 字符 |
| `icon` | string | 否 | 自动 | 图标 URL，仅写入应用记录；缺省时：若静态目录下存在 `icon.png` 则为 `/oxapp/<name>/icon.png`，否则 `/oxctl/icon.png` |
| `unit` | string | 否 | — | 关联已有单元，需匹配 `^[A-Za-z0-9_.@-]+\.service$`；有 `exec` 时被忽略 |
| `exec`（别名 `command`） | string | 否 | — | 必须以 `/` 开头，最长 600 字符；填写后创建 `oxapp-<name>.service` |
| `workdir` | string | 否 | `/` | 写入 unit 的 `WorkingDirectory` |
| `user` | string | 否 | `root` | 写入 unit 的 `User`，正则 `^[A-Za-z_][A-Za-z0-9_-]*$` |
| `restart` | string | 否 | `on-failure` | 取值：`no` / `on-success` / `on-failure` / `on-abnormal` / `on-abort` / `always` |
| `enabled` | bool | 否 | `true` | 仅当本次**新建** unit 时决定是否 `systemctl enable` |

- 字段值统一清理：去掉 `\r`/`\n` 转空格并截断到上限。
- `exec` 自动创建的单元名为 `oxapp-<name>.service`；若 `/etc/systemd/system/oxapp-<name>.service` 已存在且不属于任何已登记应用，返回 `409 {"ok": false, "error": "systemd 单元已存在：oxapp-<name>.service"}`。
- 命令写入 unit 时的 `Description` 为 `oxapp: <title> (oxctl)`，模板与自建服务一致（见 [systemd.md](systemd.md#unit-文件模板)）。
- 启动失败不阻塞创建，返回带 `"warning": "unit 已写入但启动失败：..."`。

## 创建流程（`create_app`）

1. 校验参数；检查是否同名应用（`state.apps`）。
2. 若填写 `exec`：写 `/etc/systemd/system/oxapp-<name>.service`（0644），标记本次新建了 unit。
3. 计算图标：请求 `icon` > 静态目录 `icon.png` > `/oxctl/icon.png`。
4. 落盘应用目录（`_provision_app`，见下）。
5. 写 appcenter 数据库（`_appcenter_register`，见下），拿回 `appcenter_id`。
6. 若本次新建 unit：`daemon-reload` → `enable`（除非 `enabled: false`）→ `start`。
7. 写入/更新 `state.json` 的 `apps` 记录，写历史 `app.inject`。
8. 返回 `{"ok": true, "app": {...}, "entry_source": "trim.app-center", "warning"?: "..."}`。

失败回滚：

- 步骤 4 失败：停止并删除本次新建的 unit（如有），返回 500。
- 步骤 5 失败：调用 `_deprovision_app` 清理落盘，停止并删除本次新建的 unit（如有），返回 500 `"写入 appcenter 失败：..."`。

## 应用对象字段

`GET /api/apps`、`POST /api/apps`、`POST /api/apps/{name}/action` 返回的应用对象在 `state.json` 记录基础上附加以下字段：

```json
{
  "name": "demo",
  "title": "Demo",
  "desc": "",
  "target": "http://127.0.0.1:18081",
  "static": "",
  "icon": "/oxctl/icon.png",
  "unit": "oxapp-demo.service",
  "own_unit": true,
  "workdir": "/",
  "user": "root",
  "restart": "on-failure",
  "exec": "/usr/local/bin/myapp",
  "created_at": "2026-12-25 10:00:00",
  "updated_at": "2026-12-25 10:00:00",
  "appcenter_id": "12",
  "route": "/oxapp/demo/",
  "entry_source": "trim.app-center",
  "status": { /* unit_status；无 unit 时为 {"exists": false, "active": "", "sub": "", "enabled": "", "pid": ""} */ }
}
```

- `own_unit: true` 表示单元由 oxctl 创建并负责删除；`false` 表示只是关联 / 未关联单元。
- `route` 固定为 `/oxapp/<name>/`。
- `entry_source` 为桌面入口在 `trim_sac.entry` 中的 `source` 值（由 trim_sac 同步写入）。

## appcenter 落盘布局（`_provision_app`）

等价于官方 `fnpack` + `appcenter-cli install-local` 安装后的产物，关键路径缺失会导致 appcenter 启停应用时 panic：

```
/var/apps/<name>/
├── manifest                        # 应用清单（见下）
├── ICON.PNG / ICON_256.PNG         # 包图标（复制自静态目录 icon.png 或 oxctl 自带图标）
├── cmd/
│   ├── main                        # 生命周期入口 → systemctl 桥接（可执行 0755）
│   └── install_init / install_callback / uninstall_init / uninstall_callback /
│       upgrade_init / upgrade_callback / config_init / config_callback   # 均为 exit 0
├── config/
│   ├── privilege                   # {"defaults": {"run-as": "root"}}
│   └── resource                    # {}
├── wizard/                         # 空目录
├── etc   -> /vol1/@appconf/<name>
├── home  -> /vol1/@apphome/<name>
├── meta  -> /vol1/@appmeta/<name>
├── target -> /vol1/@appcenter/<name>
├── tmp   -> /vol1/@apptemp/<name>
└── var   -> /vol1/@appdata/<name>

/var/apps_ui/<name> -> /var/apps/<name>/target/ui     # appcenter 启停应用必需，缺失会 code 10000 并标记 stopped
/var/log/apps/<name>.log                              # 空日志文件

/vol1/@appcenter/<name>/
├── ICON.PNG, ICON_256.PNG
├── config/privilege, config/resource
└── ui/
    ├── config                      # 桌面入口声明
    └── images/icon_64.png, icon_256.png

/vol1/@appconf/<name>   /vol1/@apphome/<name>   /vol1/@appmeta/<name>
/vol1/@apptemp/<name>   /vol1/@appdata/<name>
```

### manifest

```ini
appname               = <name>
version               = 1.0.0
display_name          = <title>
desc                  = <desc 去换行>
platform              = x86
source                = thirdparty
maintainer            = local
distributor           = local
desktop_uidir         = ui
desktop_applaunchname = <name>.Application
checksum              = <md5("<name>@<version>")>
```

### `cmd/main` 生命周期桥接

有关联 systemd 单元（`unit` 非空，含 `exec` 自动创建或显式 `unit`）时：

```bash
#!/bin/bash
# oxctl generated lifecycle bridge -> systemd unit <unit>
UNIT=<unit>
case "$1" in
  start)   systemctl start "$UNIT" ;;
  stop)    systemctl stop "$UNIT" ;;
  restart) systemctl restart "$UNIT" ;;
  status)  systemctl is-active --quiet "$UNIT"; exit $? ;;
  *)       exit 0 ;;
esac
```

无关联单元时为空实现（`exit 0`）。因此应用中心 / 桌面入口的启停会落到对应 systemd 单元。

### `target/ui/config`（桌面入口声明）

```json
{
    ".url": {
        "<name>.Application": {
            "title": "<title>",
            "desc": "<desc>",
            "icon": "images/icon_{0}.png",
            "type": "iframe",
            "protocol": "http",
            "url": "/oxapp/<name>/",
            "allUsers": true,
            "control": {"auth": 1, "port": 2, "path": 2, "fullUrl": 2}
        }
    }
}
```

与官方微应用（如 `trim.vm`）写法一致：同主机 iframe + nginx 路由。

## appcenter 数据库写入（`_appcenter_register`）

通过 `su -s /bin/bash postgres -c "psql -v ON_ERROR_STOP=1 -q -At -d <db> -f -"` 以 stdin 传入 SQL（`appcenter` 库；`trim_sac` 库仅用于清理 entry）。按 `app_name` / `service_name` 判断存在则 UPDATE，否则 INSERT：

| 表 | 写入内容 |
| --- | --- |
| `app` | `app_name=<name>`、`name=<title>`、`version=1.0.0`、`version_id='0'`、`source='thirdparty'`、`status=...`（有 `unit` 或 docker 且存在 `appcenter-cli` 时先写 `stopped`，随后由 `appcenter-cli start` 走完整启动流程，同时触发 trim_sac 生成桌面入口；其他情况写 `running`）、`install_volume_id=1`、`data_volume_id=1`、`data_share_volume_id=0`（卷 ID 留空会导致 `appcenter-cli start` 报 `APP_START_FAILED_INSTALL_VOLUME_NOT_FOUND`/code 11012）、`manual_install=true`、`is_stop=true`、`is_uninstall=true`、`is_non_manual_stop=false`、`micro_app=true`、`native_app=false`、`path='/var/apps/<name>'`、`install_type='volume'`、`platform='x86'`、`maintainer/distributor='local'`、`i18n_matadata` 含 `zh-CN.DisplayName/Desc` 等 |
| `app_service` | `service_name=<name>.Application`、`title`、`desc`、`icon='ui/images/icon_{0}.png'`、`type='iframe'`、`url=default_url='http://${host}/oxapp/<name>/'`、`is_admin`（仅 `oxctl` 为 true）、`control` 固定为 `{"show":0,"showRoute":1,"auth":1,"port":2,"path":2,"fullUrl":2,"accessPerm":"readonly","portPerm":"","pathPerm":"","fullUrlPerm":""}`、`full_url=''`、`no_display=false` |
| `app_open` | `open_type='iframe'`、`content=<name>.Application` |
| `app_shortcut` | `type='desktop'`，存在则不重复插入 |
| `app_user_group` | 按 `app_id` 写入 `type='appuser'`（uid）与 `type='appgroup'`（gid）两行；缺失会导致 appcenter 每 30 秒上报 `APP_CRASH → app.stopped`，桌面已打开的任务窗口几秒后自动关闭 |

### 应用系统用户与 ACL（`_appcenter_ensure_user_group`）

- 若系统无同名组：`groupadd <name>`；无同名用户：`useradd -M -s /usr/sbin/nologin [-g <AppUsers 组 gid>] <name>`。
- 用户存在后：`usermod -aG <name> <name>`，并对 `/vol1/@app{conf,home,meta,center,temp,data}/<name>` 逐个 `setfacl -m u:<name>:rwx`（目录不存在时命令静默失败）。
- 随后重建 `app_user_group` 中该 `app_id` 的记录。
- 注意：移除应用时只删除 `app_user_group` 记录与目录，**不会删除**已创建的 Linux 用户/组。

### 自注册（`register_self`，安装时调用）

`oxctl.py --register-self` 把 oxctl 自身注册进 appcenter：

- `_provision_app("oxctl", "oxctl", "底层系统组件管理", "/oxctl/", unit="oxctl.service", service_name="oxctl.Application")`
- `_appcenter_register("oxctl", "oxctl", "底层系统组件管理", "/oxctl/", app_path="/var/apps/oxctl", micro_app=True)`
- 成功后删除 `trim_sac.entry` 中早期手工写入的 `source IN ('oxctl','oxctl-app')` 行；`trim.app-center` 同步行保留（由 trim_sac 自动 UPDATE）。

详见 [systemd.md](systemd.md#oxctl-自身-service-与安装卸载)。

## 路由分发：`/oxapp/<name>/...`

nginx `deploy/oxctl-apps.nginx.conf` 将 `/oxapp/` 整体反代到 `unix:/run/oxctl/oxctl.sock:/app/oxctl/oxapp/`，后端 `_serve_app` 解析 `name = /oxapp/` 后第一段（URL 解码），在 `state.apps` 中查找：

- 找不到：`404 {"ok": false, "error": "app not found"}`。
- 应用 `static` 存在且为目录 → 静态模式；否则若有 `target` → 反向代理；否则 `404 {"ok": false, "error": "app has no target"}`。
- 支持方法：`GET`、`POST`、`PUT`、`PATCH`、`DELETE`、`HEAD`。

### 静态模式（`_serve_app_static`）

- 根目录取 `realpath(static)`；请求子路径 `realpath(join(root, sub))` 必须仍在根目录内，否则 `403 {"ok": false, "error": "forbidden"}`（防目录穿越）。
- 目标是目录 → 追加 `index.html`。
- 目标不存在且请求路径无扩展名 → 回退到根目录 `index.html`（SPA 路由）。
- 仍不存在 → 404。
- `Content-Type` 由 `mimetypes.guess_type` 推断，缺省 `application/octet-stream`；`Cache-Control: no-cache`；`HEAD` 不输出 body。

### 反向代理模式（`_proxy_app`）

- 上游地址解析自 `target`：`https` 默认端口 443，`http` 默认 80；使用 `http.client`（超时 60 秒）。
- 转发路径 = `target.path` + `/` + 子路径（URL 解码后），保留原始查询串。
- 非 `GET`/`HEAD` 请求转发请求体。
- 请求头：去掉 `Host`、`Connection`、`Keep-Alive`、`Proxy-Authenticate`、`Proxy-Authorization`、`Te`、`Trailers`、`Transfer-Encoding`、`Upgrade`、`Accept-Encoding`、`Content-Length`；重设 `Host: <target netloc>`、`Accept-Encoding: identity`、`X-Forwarded-For`（追加客户端 IP）、`X-Forwarded-Prefix: /oxapp/<name>`。
- 响应头：去掉 `Connection`、`Keep-Alive`、`Transfer-Encoding`、`Content-Length`、`Content-Encoding`、`X-Frame-Options`（入口以 iframe 嵌在桌面中）；`Content-Security-Policy` 中的 `frame-ancestors` 指令被移除；`Location` 以 `/` 开头且未带 `/oxapp/<name>` 前缀时改写为 `/oxapp/<name>/...`。
- 上游异常返回 `502 {"ok": false, "error": "upstream error: <类型>: <信息>"}`。
- 已知限制：代理基于一次性 `http.client` 请求/应答，不隧道化 `Upgrade`，因此 `/oxapp/<name>/` 下不保证透传 WebSocket。

### 根路径改写（`_rewrite_root_urls`）

对 `text/*`、`javascript`、`json` 类型的文本响应（静态文件与无 `Content-Encoding` 的代理响应）做正则改写，把站点根路径资源挂到 `/oxapp/<name>/` 前缀下：

| 匹配 | 改写 |
| --- | --- |
| `href="/..."`、`src="/..."`、`action="/..."`、`poster="/..."`（含单引号；排除 `//` 协议相对地址） | 前缀插入 `/oxapp/<name>` |
| CSS `url(/...)` / `url("/...")` / `url('/...')`（排除 `//`） | 前缀插入 `/oxapp/<name>` |

注意：这是字符串级改写，不解析 HTML/JS，硬编码在 JS 里的接口路径（如 `fetch('/api/x')`）不会被改写，建议应用使用相对路径或自行适配。

## 更新与删除

### 更新（再次 POST 同名应用）

- 复用原 `created_at`，刷新 `updated_at`，重新落盘与写库（appcenter 中按名称/服务名 UPDATE）。
- 若本次填写 `exec`：沿用 `oxapp-<name>.service`，重写 unit 内容；仅当该单元文件已存在且不被任何 oxctl 应用托管时 409；`created_unit` 为真（每次带 `exec` 都置真）时执行 `daemon-reload`、按 `enabled` 执行 `enable`、`start`。
- 不带 `exec` 且带 `unit`：关联指定单元，`own_unit` 置为 `false`。

### 启停操作

`POST /api/apps/{name}/action`，body `{"action":"start|stop|restart|enable|disable"}`：
对应 `systemctl <action> <unit>`，返回应用对象与最新状态。未关联单元时 400；应用不存在 404。

### 删除（DELETE /api/apps/{name}）

1. 若 `own_unit` 为真且存在 `unit`：`systemctl disable --now <unit>` → 删除 `/etc/systemd/system/<unit>` → `daemon-reload`。关联的既有单元（`own_unit: false`）保持不变。
2. 清理 appcenter（`appcenter` 库）：
   ```sql
   DELETE FROM app_shortcut
    WHERE app_id IN (SELECT id FROM app WHERE app_name='<name>')
      AND service_id IN (SELECT s.id FROM app_service s JOIN app a ON a.id=s.app_id
                          WHERE a.app_name='<name>' AND s.service_name='<name>.Application');
   DELETE FROM app_open
    WHERE app_id IN (SELECT id FROM app WHERE app_name='<name>');
   DELETE FROM app_service
    WHERE app_id IN (SELECT id FROM app WHERE app_name='<name>')
      AND service_name='<name>.Application';
   DELETE FROM app_user_group
    WHERE app_id IN (SELECT id FROM app WHERE app_name='<name>');
   DELETE FROM app WHERE app_name='<name>';
   ```
   并清理 `trim_sac.entry`：`DELETE FROM entry WHERE app_name='<name>' AND source IN ('trim.app-center','oxctl','oxctl-app')`。
3. 清理落盘（`_deprovision_app`）：
   - `/var/apps_ui/<name>` 软链
   - `/var/apps/<name>` 整个目录
   - `/vol1/@appcenter/<name>`、`@appconf`、`@apphome`、`@appmeta`、`@apptemp`、`@appdata`（数据目录也删除）
4. 从 `state.json` 删除记录，写历史 `app.remove`。

## 桌面入口与同步机制

- 应用中心桌面入口 `trim_sac.entry` **不由 oxctl 直接写**（除清理历史遗留行外）；oxctl 只写 `appcenter` 库和官方目录布局，由 `trim_sac` 服务把 appcenter 应用同步生成 `trim_sac.entry`（`source='trim.app-center'`），入口的 `uri`（protocol/host/port/path）来自 `app_service.url`，图标来自 `app_service.icon`（相对 `app.path` 的 `ui/images/icon_{0}.png`）。**同步触发条件**：`trim_sac` 不会监听直接写库，只有通过 `/usr/trim/bin/appcenter-cli start|stop <name>` 等应用中心操作时才会同步该应用的入口；因此 `create_app` 对有 `unit` 的应用先登记 `status='stopped'`，再由 `appcenter-cli start` 经 `cmd/main` 启动并生成入口（docker 模板由安装流程调用 `_docker_app_action` 触发）；直接 `systemctl start` 不会产生桌面快捷方式。
- 刷新桌面后即出现应用图标，点击后以 iframe 微应用方式打开 `/oxapp/<name>/`（oxctl 自身为 `/oxctl/`）。图标只在入口 `trim_sac.entry.state='running'` 时显示；`appcenter.app.status` 变为 `start`/`stopped`（如应用停止、崩溃）时入口同步为对应状态并隐藏。
- 应用在前端列表的状态标签：无 `unit` → 「已发布」；有 `unit` → 按 systemd 状态显示「运行中 / failed / 其他」；docker 应用按容器状态显示「运行中 / 已停止 / 目录缺失」。
- **启停与 appcenter 同步**：应用启停优先调用 `/usr/trim/bin/appcenter-cli start|stop <name>`（systemd 单元应用由 `_unit_app_action`、docker 应用由 `_docker_app_action` 处理；其内部执行 `/var/apps/<name>/cmd/main` 并更新 `appcenter.app.status`/桌面入口 `trim_sac.entry.state`），没有该命令时回退 `systemctl` / `oxctl-ctl.sh`。docker 应用的后台线程 `_watch_docker_apps` 每 5 秒对齐一次：容器在运行而 `appcenter-cli status` 非 `running`（例如在 fnOS Docker → Compose 页面启停后 appcenter 把退出标成 `status='start'`、`is_non_manual_stop=true` 且不会自动恢复）时执行 `appcenter-cli start` 恢复 `running` 与桌面图标。

## 常见问题

| 现象 | 原因与处理 |
| --- | --- |
| 桌面图标不出现 | 入口只在 `appcenter.app.status='running'` 且 `trim_sac.entry.state='running'` 时显示。先确认 `trim_sac.entry` 是否有该应用（`psql -d trim_sac -c "select app_name,state,is_display from entry"`）：没有入口通常是只写了 appcenter 库、未经 `appcenter-cli` 触发同步，手工执行 `/usr/trim/bin/appcenter-cli start <name>`（或先 `stop` 再 `start`）即可生成入口；有入口但状态不对时再查 `psql -d appcenter -c "select id,app_name,status,is_non_manual_stop,install_volume_id,data_volume_id from app"`：`install_volume_id` 为空会导致 `appcenter-cli start` 报 code 11012；在 Docker 页面停止容器后 appcenter 会把状态记为 `start`（崩溃），容器再启动也不会自动恢复，docker 应用的 `_watch_docker_apps` 会在 5 秒内调 `appcenter-cli start` 修正 |
| appcenter-cli start 失败 code 11012 | `appcenter.app.install_volume_id` 为空（`APP_START_FAILED_INSTALL_VOLUME_NOT_FOUND`）；新版 `_appcenter_register` 会写 `1`/`1`/`0`，旧记录可执行 `UPDATE app SET install_volume_id=1, data_volume_id=1, data_share_volume_id=0 WHERE app_name='<name>'` |
| 打开应用几秒后自动退出 | 缺 `app_user_group` 记录或 `/var/apps_ui/<name>` 软链；`state.json` 记录里查看 `own_unit`/`unit`，重新 POST 同名应用可补齐，再检查 `ls -l /var/apps_ui/` |
| 静态站点了根路径资源 404 | 静态/代理响应会改写 `href/src/action/poster` 与 CSS `url(/...)`，但 JS 字符串拼接的绝对路径不会改；改用相对路径 |
| 应用启停无效 | 应用未关联 `unit`（`unit` 为空）时无法对进程做启停；`POST /api/apps` 时加 `exec` 或 `unit` |
| 移除应用后系统里仍有同名用户 | 设计如此：只清理 `app_user_group` 记录，不执行 `userdel`/`groupdel` |

## 操作示例（curl / CLI）

```bash
TOK=$(cat /var/lib/oxctl/api.token)
BASE=http://127.0.0.1:16767

# 端口反代
curl -s -X POST -H "X-OxCtl-Token: $TOK" -H 'Content-Type: application/json' \
  -d '{"name":"demo","title":"Demo","target":"18081"}' "$BASE/api/apps"

# 静态目录（目录下放 icon.png 会自动作为应用图标）
curl -s -X POST -H "X-OxCtl-Token: $TOK" -H 'Content-Type: application/json' \
  -d '{"name":"docs","title":"Docs","static":"/opt/docs/www"}' "$BASE/api/apps"

# 自带进程 + 自动 unit
curl -s -X POST -H "X-OxCtl-Token: $TOK" -H 'Content-Type: application/json' \
  -d '{"name":"svc","title":"自建服务","target":"18082","exec":"/usr/local/bin/myapp --port 18082","workdir":"/opt/myapp","restart":"always"}' "$BASE/api/apps"

# 管理
curl -s -X POST -H "X-OxCtl-Token: $TOK" -H 'Content-Type: application/json' \
  -d '{"action":"restart"}' "$BASE/api/apps/svc/action"
curl -s -H "X-OxCtl-Token: $TOK" "$BASE/api/apps"
curl -s -X DELETE -H "X-OxCtl-Token: $TOK" "$BASE/api/apps/svc"
```

```bash
# CLI 等价命令（第二个位置参数是 title，不是 --title=）
oxctl-cli app-add demo Demo 18081
oxctl-cli app-add docs Docs --static=/opt/docs/www --desc=文档站
oxctl-cli app-add svc 自建服务 18082 --exec="/usr/local/bin/myapp --port 18082" --restart=always
oxctl-cli apps
oxctl-cli app-action svc restart
oxctl-cli app-rm svc
```

> 注意：`oxctl-cli app-add` 的显示名称是第 2 个位置参数；代码中未解析 `--title=`（`app.js` 帮助文本里的 `--title=演示` 会被忽略）。完整说明见 [cli.md](cli.md#app-add)。
