# systemd 服务管理

OxCtl 的「系统服务」能力分三类：

| 类型 | 单元命名 | 单元文件归属 | 说明 |
| --- | --- | --- | --- |
| oxctl 自建服务 | `oxctl-<name>.service` | oxctl 创建 / 删除 | 通过面板或 `POST /api/services` 新建，托管 unit 文件 |
| 登记的系统单元（adopt） | 原单元名 | 系统 / 其他组件维护 | 仅登记进面板显示与操作，不改动单元文件 |
| 注入应用托管单元 | `oxapp-<name>.service` | oxctl 创建 / 删除 | `POST /api/apps` 带 `exec` 时自动创建，见 [apps.md](apps.md) |

所有服务记录的 `status` 都来自 `unit_status(unit)`，即 `systemctl show <unit> -p LoadState,ActiveState,SubState,UnitFileState,MainPID,NRestarts,ActiveEnterTimestamp,ExecMainStatus` 的解析结果。

## 状态字段

| 字段 | 来源 | 说明 |
| --- | --- | --- |
| `exists` | `LoadState` | `LoadState` 非空且不为 `not-found` |
| `load` | `LoadState` | 缺省 `not-found` |
| `active` | `ActiveState` | 单元不存在时固定 `inactive` |
| `sub` | `SubState` | 单元不存在时固定 `dead` |
| `enabled` | `UnitFileState` | 如 `enabled`、`disabled`、`static`、`masked` |
| `pid` | `MainPID` | 主进程 PID，无则 0 |
| `restarts` | `NRestarts` | 重启次数 |
| `since` | `ActiveEnterTimestamp` | 进入 active 的时间 |
| `exit_code` | `ExecMainStatus` | 主进程退出码 |

## 新建服务（`POST /api/services` / 面板「添加服务」/ `oxctl-cli add`）

### 参数

| 字段 | 必填 | 默认 | 规则 |
| --- | --- | --- | --- |
| `name` | 是 | — | 转小写；`^[a-z0-9][a-z0-9_-]{0,31}$`，1–32 位小写字母/数字/`-`/`_`，字母或数字开头 |
| `exec` | 是 | — | `ExecStart`，必须以 `/` 开头，最长 600 字符 |
| `title` | 否 | `name` | 最长 80 字符，写入 `Description` |
| `desc` | 否 | `""` | 最长 200 字符，仅面板展示 |
| `workdir` | 否 | `/` | 必须以 `/` 开头 |
| `user` | 否 | `root` | `^[A-Za-z_][A-Za-z0-9_-]*$` |
| `restart` | 否 | `on-failure` | `no` / `on-success` / `on-failure` / `on-abnormal` / `on-abort` / `always` |
| `env` | 否 | `{}` | 环境变量字典；键名需匹配 `^[A-Za-z_][A-Za-z0-9_]*$`，值中换行替换为空格 |
| `enabled` | 否 | `true` | 是否 `systemctl enable` |

### 流程

1. 校验参数；若 `state.services` 中已有同名单元，或 `/etc/systemd/system/oxctl-<name>.service` 文件已存在 → `409`。
2. 写入 unit 文件（0644）。
3. `systemctl daemon-reload`。
4. `enabled` 为真时 `systemctl enable oxctl-<name>.service`（失败记录到 `enable_warning`）。
5. `systemctl start oxctl-<name>.service`（失败仍返回 200，`ok: true`，并带 `warning`）。
6. 记录加入 `state.json` 的 `services`，写入历史 `service.create`。

响应示例：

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
  "status": {"exists": true, "load": "loaded", "active": "active", "sub": "running", "enabled": "enabled", "pid": 1234, "restarts": 0, "since": "...", "exit_code": ""},
  "unit_file": "/etc/systemd/system/oxctl-demo.service",
  "warning": "unit 已写入，但启动未成功：...",
  "enable_warning": "..."
}
```

### unit 文件模板

`render_unit(svc)` 生成的内容：

```ini
[Unit]
Description=<title> (oxctl)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=<exec>
WorkingDirectory=<workdir>
User=<user>
Restart=<restart>
RestartSec=3
Environment=<KEY>=<VALUE>   # 仅 env 中键名合法的项，每个一行

[Install]
WantedBy=multi-user.target
```

说明：

- `Enabled` 体现在是否执行 `systemctl enable`，模板固定 `WantedBy=multi-user.target`。
- `env` 的值只做换行 → 空格替换，不做引号转义；含空格或 `%` 等特殊字符时请自行确认 systemd 语义。
- 保存后的 unit 不随 `state.json` 变化自动重写；修改参数请删除重建或手工编辑 unit 文件。

## 服务操作（`POST /api/services/{name}/action`）

`{name}` 可以是服务的 `name`，也可以是单元名（`oxctl-demo.service` 或 `oxctl-demo` 均可），查找顺序为先托管服务、后已登记单元。

| action | systemctl 命令 |
| --- | --- |
| `start` | `systemctl start <unit>` |
| `stop` | `systemctl stop <unit>` |
| `restart` | `systemctl restart <unit>` |
| `enable` | `systemctl enable <unit>` |
| `disable` | `systemctl disable <unit>` |
| `reload` | `systemctl daemon-reload` |

- 成功返回 `200 {"ok": true, "unit": "...", "action": "...", "status": {...}}`。
- systemctl 返回非 0 时返回 `500 {"ok": false, ..., "error": "stderr 或 stdout 或 rc=N"}`。
- 未知 action 返回 400（错误文案为 `action 需为 start/stop/restart/enable/disable`，但 `reload` 同样可用）。
- 每次操作写入历史 `service.<action>`，成功响应后经 WebSocket 广播状态变更。

前端「系统服务」页据此展示：运行中显示「重启 / 停止」，其他状态显示「启动」；按 `UnitFileState` 显示「取消自启 / 启用自启」；托管服务显示「删除」，登记单元显示「取消登记」。

## 服务日志（`GET /api/services/{name}/logs`）

- 查询参数 `lines` 默认 80，夹紧到 5–500。
- 执行：`journalctl -u <unit> -n <lines> --no-pager -o short-iso`（超时 15 秒）。
- 输出超过 30000 字符时保留末尾 30000 字符。
- 前端日志弹窗默认拉取 150 行。
- 服务必须仍存在于托管列表或登记列表中，否则 404。

## 删除服务（`DELETE /api/services/{name}`）

仅对 oxctl 托管的服务生效：

1. `systemctl stop <unit>`
2. `systemctl disable <unit>`
3. 删除 `/etc/systemd/system/<unit>`
4. `systemctl daemon-reload`
5. 从 `state.services` 移除，写历史 `service.delete`

已登记的单元删除时返回 400，提示改用 `DELETE /api/adopt/{unit}` 取消登记（不会改动系统单元）。删除 unit 文件失败返回 500。

## 登记已有单元（adopt）

适用于把系统自带或其他组件安装的单元（如 `docker.service`、`nginx.service`）显示在面板中统一查看和启停。

### POST `/api/adopt`

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `unit` | 是 | 单元名；未带 `.service` 时自动补全；正则 `^[A-Za-z0-9][A-Za-z0-9@._:\\-]{0,119}$`（支持 `@` 模板实例、`.`、`_`、`:`、`\`、`-`） |
| `title` | 否 | 默认去掉 `.service` 的单元名，最长 80 字符 |
| `desc` | 否 | 最长 200 字符，缺省展示为「已登记的系统服务」 |

- 校验单元在 systemd 中存在（`LoadState != not-found`），否则 404。
- 已在托管或登记列表中 → 409。
- 只写 `state.json` 的 `adopted`，写历史 `adopt`。
- 成功返回 `{"ok": true, "unit": "docker.service", "title": "Docker", "status": {...}}`。

### DELETE `/api/adopt/{unit}`

- `{unit}` 缺 `.service` 自动补全；未登记 404。
- 仅移除登记记录并写历史 `unadopt`，系统单元不变。

### 登记单元在面板中的差异

- 可执行 `/api/services/{name}/action` 的全部操作，可查看日志。
- 列表里 `managed: false`、`adopted: true`、`name` 为单元名去 `.service`、`exec` 固定为 `(systemd 单元由系统维护)`、`workdir/user/restart` 为空。
- 不可通过 `DELETE /api/services/{name}` 删除，只能取消登记。

## 注入应用的托管单元（`oxapp-<name>.service`）

- 由 `POST /api/apps` 的 `exec` 字段触发创建，写入同一 unit 模板（`Description=oxapp: <title> (oxctl)`）。
- 创建后：`daemon-reload`，`enabled` 不为 `false` 时 `enable`，然后 `start`；启动失败以响应 `warning` 返回。
- 应用删除时：`disable --now` → 删除 unit 文件 → `daemon-reload`。
- 应用启停通过 `POST /api/apps/{name}/action`。
- 详见 [apps.md](apps.md)。

## oxctl 自身 service 与安装卸载

### `/etc/systemd/system/oxctl.service`（`deploy/oxctl.service`）

```ini
[Unit]
Description=OxCtl - fnOS local system component manager
Documentation=https://github.com/miaoermua/oxctl
After=network.target
Wants=network.target
RequiresMountsFor=/vol1

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/oxctl/server/oxctl.py --data /vol1/@appdata/oxctl --appdest /usr/local/oxctl --www /usr/local/oxctl/www --socket /run/oxctl/oxctl.sock --tcp 127.0.0.1:16767
Restart=always
RestartSec=2
RuntimeDirectory=oxctl
RuntimeDirectoryMode=0755
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

- `RuntimeDirectory=oxctl` 由 systemd 创建 `/run/oxctl`，socket 文件 `/run/oxctl/oxctl.sock` 权限 0666。
- 服务以 `root` 运行，`Restart=always`，异常退出 2 秒后自动拉起。
- 数据目录为飞牛应用数据目录 `/vol1/@appdata/oxctl`（应用文件夹 `/var/apps/oxctl/var` 指向此处），`RequiresMountsFor=/vol1` 确保 `/vol1` 挂载完成后再启动，避免启动早期在根分区误建同名目录。
- 旧版数据目录 `/var/lib/oxctl`：`install.sh` 首次升级时若新目录还没有 `state.json`，会把旧目录内容（含 `api.token`、`state.json`、`backup/` 等）复制到新目录，旧目录保留作备份；`oxctl-cli` 与 `uninstall.sh` 仍兼容旧目录。
- `--tcp 127.0.0.1:16767` 只监听本机回环；若需局域网直连可自行改为 `0.0.0.0:16767`（需 token）。
- 进程收到 `SIGTERM`/`SIGINT` 时优雅关闭两个监听并删除 socket 文件。
- 日志：`journalctl -u oxctl.service -n 100`；应用访问日志与异常另存于 `/vol1/@appdata/oxctl/oxctl.log`。

### 安装（`sudo bash deploy/install.sh`）

脚本要求 root，幂等，可重复执行（用于更新入口字段 / 路由）。步骤：

1. **部署运行文件**：先确认 `/vol1` 已挂载（否则报错退出）；停止旧 `oxctl.service`；创建 `/usr/local/oxctl/{server,www,backup}`、`/vol1/@appdata/oxctl`（0700，即 `/var/apps/oxctl/var`）；若旧版 `/var/lib/oxctl/state.json` 存在且新目录尚无 `state.json`，自动 `cp -a` 迁移全部数据（旧目录保留作备份）；安装 `oxctl.py`（0755）与前端文件到 `/usr/local/oxctl/www`；若存在 `favicon.ico` 一并安装。
2. **安装 systemd 单元**：复制 `deploy/oxctl.service` → `/etc/systemd/system/oxctl.service`，`daemon-reload`、`enable`、`restart`。
3. **注入 nginx 路由**：
   - `deploy/oxctl.nginx.conf` → `/usr/trim/nginx/conf/conf.d/oxctl.conf`
   - `deploy/oxctl-apps.nginx.conf` → `/usr/trim/nginx/conf/conf.d/oxctl-apps.conf`
   - 备份 `/usr/trim/share/.restore/ng.conf.zip` 到 `/usr/local/oxctl/backup/ng.conf.zip.orig`，并把两个 conf 作为 `conf.d/oxctl.conf`、`conf.d/oxctl-apps.conf` **追加**进该 zip（zip 内条目加密，只能追加；已存在则跳过）。
   - `nginx -t` 校验（失败仅告警）；向存活 nginx master 发 `HUP` 平滑重载（不依赖 `/run/nginx.pid`）。
4. **注册桌面应用**：若系统有 `postgres` 用户，先删除 `trim_sac.entry` 中 `source='oxctl' AND app_name='oxctl'` 的早期手工行，再执行 `python3 /usr/local/oxctl/server/oxctl.py --register-self`（落盘 + 写 appcenter 四张表 + `app_user_group`，把 oxctl 注册为 `micro_app=true`、`url=http://${host}/oxctl/`、`icon=ui/images/icon_{0}.png`、`app_service.type='iframe'`，`cmd/main` 桥接 `systemctl ... oxctl.service`）。失败仅告警。
5. **安装 CLI**：`app/server/oxctl-cli` → `/usr/local/bin/oxctl-cli`（0755）。

自检：等待 `http://127.0.0.1:16767/api/health`（最多约 6 秒）；打印 `oxctl.service` 是否 active、health 结果、`http://127.0.0.1:5666/oxctl/` 的 HTTP 状态码、`trim_sac.entry` 与 `appcenter.app` 中的登记行、`/var/apps_ui/oxctl` 软链。

### 卸载（`sudo bash deploy/uninstall.sh`）

**默认只卸载 oxctl 自身，其余由 oxctl 装的东西默认保留**：脚本在终端里逐项询问，回车即保留（非交互环境不询问，按默认值全部保留）。也可用参数预设：

| 参数 | 作用 |
| --- | --- |
| `--clean-apps` | 一并清理注入的三方应用：桌面入口、appcenter 记录、`/var/apps/<name>` 等目录、`oxapp-*.service` 单元 |
| `--clean-services` | 一并清理「系统服务」页创建的 `oxctl-*.service` 单元 |
| `--purge` | 删除 oxctl 数据目录 `/vol1/@appdata/oxctl`（旧版 `/var/lib/oxctl`）与 `@appdata`（oxctl 自身以及被清理应用的数据目录） |

步骤：

1. `systemctl disable --now oxctl.service`；删除 `/etc/systemd/system/oxctl.service`；`daemon-reload`。
2. 删除 `/usr/trim/nginx/conf/conf.d/oxctl.conf` 与 `oxctl-apps.conf`，向 nginx master 发 `HUP`。（`ng.conf.zip` 内条目为加密存储无法无损重写，保留其中 oxctl 条目；下次 nginx 重启最多恢复一个指向已卸载 socket 的 location，重装即恢复。）
3. 若存在 `postgres` 用户：
   - `trim_sac.entry`：始终删除 `source IN ('oxctl','oxctl-app')` 或 `source='trim.app-center' AND app_name='oxctl'` 的行；选了清理应用时，再按 `app_name` 删除各应用的入口。
   - `appcenter`：始终删除 `app_name='oxctl'` 及其 `app_shortcut`、`app_open`、`app_service`、`app` 记录；选了清理应用时，再删除 `app_service.url LIKE '%/oxapp/%'` 的记录。
4. 清理目录：始终清理 oxctl 自身的 `/var/apps_ui/oxctl`、`/var/log/apps/oxctl.log`、`/var/apps/oxctl`、`/vol1/@app{center,conf,home,meta,temp}/oxctl`；选了清理应用时，按 `/vol1/@appdata/oxctl/state.json` 里的 `apps` 逐个清理 `/var/apps/<name>`、`/var/apps_ui/<name>`、`/vol1/@app*/<name>` 与 `/var/log/apps/<name>.log`。
5. 选了清理服务时，按 `state.json` 的 `services` 逐个 `disable --now` 并删除 `/etc/systemd/system/oxctl-*.service`；选了清理应用时，按 `apps[].own_unit` 停用并删除 `oxapp-*.service`。
6. 删除 `/usr/local/oxctl`、`/usr/local/bin/oxctl-cli`。数据目录与 `@appdata` 默认保留，`--purge` 时删除。

> 说明：应用的页面 / 图标依赖 oxctl 的 `/oxapp/` 路由与 nginx 注入，卸载 oxctl 后即使保留记录也打不开；保留的意义是重装 oxctl 后原样恢复（记录、unit、目录都还在）。注意 `--purge` 会删掉 `state.json`，之后再卸载就没法找到保留的 `oxctl-*.service` / 应用清单，如需彻底清理请先选清理再删数据。

## 手工排查命令

```bash
systemctl status oxctl.service
journalctl -u oxctl.service -n 100 --no-pager
systemctl list-units 'oxctl-*' 'oxapp-*' --all
cat /vol1/@appdata/oxctl/state.json
cat /vol1/@appdata/oxctl/oxctl.log
```
