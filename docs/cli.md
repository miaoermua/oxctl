# oxctl-cli 命令行参考

`oxctl-cli` 是面向终端与 AI 的薄封装脚本（`app/server/oxctl-cli`），所有子命令都通过 `curl` 调用本地 HTTP API（默认 `http://127.0.0.1:16767`），直接输出后端返回的 JSON。安装位置 `/usr/local/bin/oxctl-cli`。

## 环境与约定

| 项 | 说明 |
| --- | --- |
| `OXCTL_DATA` | 指定数据目录（读取其中 `api.token`）；未设置时依次尝试 `/var/lib/oxctl`、`/vol*/@appdata/oxctl` |
| `OXCTL_URL` | API 基址，默认 `http://127.0.0.1:16767` |
| 请求头 | 自动带 `X-OxCtl-Token: <token>` 与 `X-OxCtl-Actor: ai`（写操作历史 `actor` 记为 `ai`） |
| curl 参数 | `--noproxy '*'`、`-m 30`（`help` 为 `-m 15`） |
| 输出 | 原样输出 JSON 并追加换行；脚本本身不做错误格式化，失败时仍返回后端 JSON（如 `{"ok":false,"error":"..."}`） |
| token 缺失 | 任何子命令（包括 `help`）都会输出 `{"ok":false,"error":"api.token not found; set OXCTL_DATA"}` 并以退出码 1 结束 |

## 子命令总览

| 子命令 | HTTP 调用 | 说明 |
| --- | --- | --- |
| `state` | `GET /api/state` | 全局总览 |
| `guard-get` | `GET /api/guard` | 系统控制状态（模式/分组）+ conntrack 外联快照 |
| `guard mode <off\|hosts\|firewall>` | `POST /api/guard` | 切换拦截模式（Firewall 含 Hosts） |
| `guard <group> <on\|off>` | `POST /api/guard` | 开关某组拦截（当前模式为 off 时仅记忆） |
| `add <name> <exec...> [选项]` | `POST /api/services` | 新建 systemd 服务 |
| `action <name> [op]` | `POST /api/services/<name>/action` | 服务操作，默认 `restart` |
| `rm <name>` | `DELETE /api/services/<name>` | 删除托管服务 |
| `logs <name> [lines]` | `GET /api/services/<name>/logs?lines=` | 服务日志，默认 80 行 |
| `adopt <unit> [title]` | `POST /api/adopt` | 登记已有单元 |
| `unadopt <unit>` | `DELETE /api/adopt/<unit>` | 取消登记 |
| `apps` | `GET /api/apps` | 已注入应用列表 |
| `app-add <name> <title> [target] [选项]` | `POST /api/apps` | 注入/更新三方应用 |
| `app-action <name> [op]` | `POST /api/apps/<name>/action` | 应用启停操作，默认 `restart` |
| `app-rm <name>` | `DELETE /api/apps/<name>` | 移除注入应用 |
| `templates` | `GET /api/templates` | 应用模板列表 |
| `tpl-check` | `POST /api/templates/check` | 检查模板上游最新版本 |
| `tpl-install <id> [key=value ...]` | `POST /api/templates/<id>/install` | 按模板部署（超时 900s） |
| `tpl-update <id>` | `POST /api/templates/<id>/update` | 重新部署并重启（超时 900s） |
| `tpl-rm <id>` | `DELETE /api/templates/<id>` | 卸载模板应用 |
| `upgrade-check [mirror]` | `POST /api/update/check` | 检查 GitHub `main` 最新版本（可选加速前缀，超时 900s） |
| `upgrade [mirror]` | `POST /api/upgrade` | 从 GitHub `main` 覆盖更新 oxctl（会重启服务，超时 900s） |
| `help`（或无参数 / 未知子命令） | `GET /api/help` | 后端自带帮助，含全部接口说明 |

## state

```bash
oxctl-cli state
```

等价 `GET /api/state`，返回 `app`、`system`、`services`、`apps`、`guard`、`history`（最新 20 条，倒序）。

## guard 相关

```bash
oxctl-cli guard-get                  # GET /api/guard（含 mode、各组 domains、details、scope 作用域、impact 影响）
oxctl-cli guard mode firewall        # 切到 Firewall：Hosts + nftables（等级最高，包含 Hosts）
oxctl-cli guard mode hosts           # 切到 Hosts：仅 /etc/hosts 0.0.0.0
oxctl-cli guard mode off             # 禁用拦截（清空 hosts 区块、删除 nft 表、恢复 apt 定时器）
oxctl-cli guard telemetry on         # 开启遥测与配置外联拦截（swl/cnf）
oxctl-cli guard appcenter on         # 拦截应用中心后台轮询（aps.fnnas.com）
oxctl-cli guard liveupdate on        # 拦截实时更新与热修复（apiv2-liveupdate / hotfix-liveupdate）
oxctl-cli guard events on            # 拦截事件埋点（event.fnnas.com）
oxctl-cli guard mediasvc on          # 拦截影视刮削与字幕（mediasvc / subtitle-service）
oxctl-cli guard update off           # 关闭更新拦截（按记录还原 apt 定时器）
oxctl-cli guard docker on
```

- 分组取值：`telemetry`、`appcenter`、`liveupdate`、`events`、`mediasvc`、`update`、`docker`（各组域名、逐域名用途 `details`、作用域 `scope`（受限应用）与影响 `impact` 见 [api.md](api.md#系统控制guard接口)）。
- 模式取值：`off`（禁用）/ `hosts` / `firewall`（包含 hosts，并下发 nftables `table inet oxctl_guard`）。
- 第二个参数判定为开启的值：`on`、`1`、`true`、`yes`（缺省按 `on` 处理）；其他任意值均为关闭。
- 不校验分组名：未知分组会被后端忽略（不报错，仅按现有开关重写 hosts）。

## 服务相关

### add

```bash
oxctl-cli add <name> <exec...> [--title=] [--workdir=] [--user=] [--restart=] [--desc=]
```

- 第 1 个参数是服务 `name`（会由后端转小写并校验）。
- 之后**所有不以 `--xxx=` 开头的参数按顺序拼接为 `exec`**（用空格连接），支持把命令拆成多个参数或在引号内整体传入：

```bash
oxctl-cli add demo "/usr/bin/sleep 3600" --title=演示 --workdir=/ --desc="演示服务"
oxctl-cli add hello /usr/bin/python3 -m http.server 18888 --user=root --restart=on-failure
```

- 支持的可选参数：`--title=`、`--workdir=`（默认 `/`）、`--user=`（默认 `root`）、`--restart=`（默认 `on-failure`）、`--desc=`。
- 不支持通过 CLI 传 `enabled` 与 `env`（需要时直接用 HTTP API）。
- 返回 `POST /api/services` 的原始响应（含 `service`、`status`、`unit_file`，可能带 `warning` / `enable_warning`）。

### action

```bash
oxctl-cli action demo restart
oxctl-cli action oxctl-demo stop        # 也接受单元名
```

- 第 2 个参数缺省为 `restart`；取值 `start`、`stop`、`restart`、`enable`、`disable`（API 还支持 `reload`）。
- 响应含最新 `status`；systemctl 失败时后端返回 `ok: false`（HTTP 500），脚本仍原样输出。

### rm

```bash
oxctl-cli rm demo
```

等价 `DELETE /api/services/demo`；只删除托管服务（停止、取消自启、移除 unit 文件），登记单元请用 `unadopt`。

### logs

```bash
oxctl-cli logs demo 100
oxctl-cli logs demo
```

等价 `GET /api/services/demo/logs?lines=100`；`lines` 缺省 80，后端夹紧到 5–500。

### adopt / unadopt

```bash
oxctl-cli adopt docker.service Docker
oxctl-cli unadopt docker.service
```

- `adopt` 的 `title` 可省略（缺省为去掉 `.service` 的单元名）；单元必须在 systemd 中存在。
- `unadopt` 只移除登记记录，不改动系统单元。

## 应用相关

### apps

```bash
oxctl-cli apps
```

等价 `GET /api/apps`，返回 `{"ok":true,"apps":[...]}`。

### app-add

```bash
oxctl-cli app-add <name> <title> [target|port] [--icon=] [--unit=] [--exec=] [--static=] [--desc=] [--workdir=] [--user=] [--restart=]
```

位置参数：

1. `name`：应用标识；
2. `title`：显示名称（**必须是第 2 个位置参数**）；
3. `target`（可选）：只有当第 3 个参数不以 `--` 开头时才作为 `target`，传纯端口（如 `18081`）或 `http://127.0.0.1:18081`；使用 `--static=` 时可省略这一位。

可选参数（`--key=value` 形式）：

| 参数 | 对应字段 | 说明 |
| --- | --- | --- |
| `--icon=` | `icon` | 图标 URL |
| `--unit=` | `unit` | 关联已有 `.service` 单元 |
| `--exec=` | `exec` | 启动命令（绝对路径）；后端自动建 `oxapp-<name>.service` |
| `--static=` | `static` | 静态目录绝对路径 |
| `--desc=` | `desc` | 备注 |
| `--workdir=` | `workdir` | 默认 `/` |
| `--user=` | `user` | 默认 `root` |
| `--restart=` | `restart` | 默认 `on-failure` |

示例：

```bash
oxctl-cli app-add demo Demo 18081
oxctl-cli app-add docs Docs --static=/opt/docs/www --desc=文档站
oxctl-cli app-add svc 自建服务 18082 --exec="/usr/local/bin/myapp --port 18082" --workdir=/opt/myapp --restart=always --user=root
oxctl-cli app-add ext 外部站点 https://example.com --unit=ext.service
```

> 注意：
> - CLI **不解析 `--title=`**，标题请写在第 2 个位置参数；面板「AI 接口」页示例里的 `--title=演示` 会被忽略。
> - 同时给 `--static=` 和端口时，静态目录优先（与后端行为一致）。
> - 返回 `POST /api/apps` 原始响应，含 `app`、`entry_source`（可能带 `warning`）。

### app-action

```bash
oxctl-cli app-action svc restart
oxctl-cli app-action svc stop
```

- 第 2 个参数缺省为 `restart`；取值 `start`、`stop`、`restart`、`enable`、`disable`。
- 应用未关联 systemd 单元时后端返回 400 `该应用未关联 systemd 单元`。

### app-rm

```bash
oxctl-cli app-rm svc
```

等价 `DELETE /api/apps/svc`：移除桌面入口与 appcenter 记录、清理落盘文件；oxctl 自动创建的 `oxapp-<name>.service` 会一并 `disable --now` 并删除。

## 应用模板相关

```bash
oxctl-cli templates
oxctl-cli tpl-check
oxctl-cli tpl-install easytier-web port=11211 config_port=22020
oxctl-cli tpl-install tailscale
oxctl-cli tpl-install peerbanhelper
oxctl-cli tpl-update easytier-web
oxctl-cli tpl-rm peerbanhelper
```

- `tpl-install` 的 `key=value` 会组装为 `{"inputs":{...}}` 请求体；不传则使用模板默认值。
- `tpl-install` / `tpl-update` 可能下载二进制或拉取 Docker 镜像，curl 超时放宽到 900 秒。
- 模板与参数说明见 [templates.md](templates.md)。

## 自更新（关于页）

```bash
oxctl-cli upgrade-check                             # 直连 GitHub
oxctl-cli upgrade-check https://gh-proxy.com/       # 可选加速前缀，由自己拼接（不内置预留）
oxctl-cli upgrade https://gh-proxy.com/
```

- 加速前缀原样作为 `{"mirror": "..."}` 发送，后端只做「前缀 + GitHub 原始地址」拼接（末尾自动补 `/`），例：`https://gh-proxy.com/https://codeload.github.com/miaoermua/oxctl/tar.gz/refs/heads/main`；留空直连。前缀需以 `http://` 或 `https://` 开头。
- `upgrade` 返回后 oxctl 会重启（约数秒），之后用 `oxctl-cli state` 查看 `update.job`（`state`、`stopped_after` 等），或查看 `/var/lib/oxctl/upgrade.log`。
- 只重启 oxctl 自身；托管服务与注入应用不会被停止，升级结束后自动核对（`stopped_after` 非空表示有寄生服务未运行）。
- 进度查看：面板「关于」页按钮内实时显示下载字节/停滞秒数（`GET /api/upgrade/progress`）。

## help

```bash
oxctl-cli help
oxctl-cli            # 无参数等同 help
```

等价 `GET /api/help`（免认证），返回后端自描述的 `auth`、`base`、`endpoints`、`cli`、`example_curl`。

## 完整示例

```bash
# 1) 建一个常驻演示服务并看日志
oxctl-cli add demo "/usr/bin/python3 -m http.server 18081" --title=演示 --workdir=/tmp
oxctl-cli logs demo 50

# 2) 把它注入到fnOS桌面
oxctl-cli app-add demo 演示 18081 --desc="CLI 注入的演示应用"

# 3) 重启应用关联单元并查看总览
oxctl-cli app-action demo restart
oxctl-cli state

# 4) 清理
oxctl-cli app-rm demo
oxctl-cli rm demo
```
