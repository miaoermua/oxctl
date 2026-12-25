# AGENT.md

给后续 AI / 维护者的操作说明：**怎么连 fnOS、怎么更新 oxctl、哪些坑不要再踩**。功能细节见 [docs/](docs/README.md)。

## 环境与连接

| 项 | 值 |
| --- | --- |
| 目标机 | fnOS（x86），下文用 `<fnOS-IP>` 代指，由 `FNNAS_HOST` 提供 |
| SSH | 用户 `admin`，密码见 `FNNAS_PASS`；`sudo -S` 用同一密码提权到 root |
| fnOS 桌面 | `http://<fnOS-IP>:5666/` |
| oxctl 面板 | `http://<fnOS-IP>:5666/oxctl/`（nginx → unix socket） |
| oxctl TCP API | `http://127.0.0.1:16767`，token 在 `/var/lib/oxctl/api.token` |
| 本地仓库 | `D:\Git\oxctl`（Windows，Git Bash） |

连接信息用环境变量覆盖：`FNNAS_HOST`（目标机 IP）/ `FNNAS_USER` / `FNNAS_PASS`。

开发机没有 sshpass，统一用 Python + paramiko：

```python
import paramiko, shlex
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect("<fnOS-IP>", username="admin", password="<password>", timeout=15)
cmd = "systemctl is-active oxctl"
# 需要 root 时再包一层：
cmd = "echo <password> | sudo -S -p '' bash -c " + shlex.quote(cmd)
_, out, err = c.exec_command(cmd, timeout=120)
print(out.read().decode())
```

本次会话留下的现成脚本在 `D:/workbuddy/2026-12-24-14-18-05/tools/`（会话产物，路径可能变动）：`sudo_run.py '命令'`（root 执行）、`deploy_ws.py`（SFTP 上传 + 覆盖 + reload nginx + 重启 + 校验）、`probe_ui_final.py` / `probe_disc.py` / `probe_desktop_disc.py`（Playwright 验证）、`web-state.json`（fnOS 已登录态）。

## 更新 oxctl

改完 `app/` 或 `deploy/` 后，两条路：

**A. 整包重装（推荐，幂等）**：把仓库同步到目标机任意目录，`sudo bash deploy/install.sh`。它会部署 `/usr/local/oxctl`、写 systemd 单元、注入 nginx 并追加 `ng.conf.zip`、写 appcenter 四表注册、装 CLI，最后自检 health / `/oxctl/` / entry。

**C. 面板「关于」页覆盖更新**（导航栏最底部）：从 GitHub `main` 下载源码并跑 `deploy/install.sh`（`POST /api/upgrade`；可选自己填写的 GitHub 加速前缀 `mirror`，后端只拼 `mirror + 原始地址`，不内置）。下载校验在请求线程同步完成，随后经 `systemd-run --unit=oxctl-upgrade --collect` 以独立单元执行安装脚本（先 `sleep 1.5` 再 install，避免重启 oxctl 时把自己杀掉），结果写 `/var/lib/oxctl/upgrade-state.json`、日志写 `upgrade.log`；升级前记录由 oxctl 托管的服务/注入应用，升级后自动核对 `stopped_after`。下载进度经 `GET /api/upgrade/progress` 显示在按钮里（字节数、停滞秒数）。注意：该流程按 GitHub 上已推送的 `main` 覆盖本地，未推送的本地改动会被覆盖。

**B. 只改前端或后端的热更新**（不重跑 install）：

1. SFTP 上传并**校验字节数**（曾出现 0 字节，见踩坑）。
2. 覆盖：`/usr/local/oxctl/server/oxctl.py`(755)、`/usr/local/oxctl/www/*`(644)、CLI → `/usr/local/bin/oxctl-cli`(755)、单元 → `/etc/systemd/system/oxctl.service`(644)。
3. `systemctl daemon-reload && systemctl restart oxctl`。
4. 只有改了 `deploy/oxctl*.nginx.conf` 才需要：把配置追加进 `/usr/trim/share/.restore/ng.conf.zip`（install.sh 已处理）→ `nginx -t` → HUP。
5. 验证：

```bash
systemctl is-active oxctl
curl -s http://127.0.0.1:16767/api/health
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:5666/oxctl/   # 200
ss -ltnp | grep 16767   # 应只监听 127.0.0.1:16767
```

前端验证用 Playwright（`channel="chrome"`，参数 `--no-proxy-server`）：看 `pageerror`、`/api/state` 请求数（加载/变更时才有，不应轮询）、WS 握手 101 与 ping→pong。

## 硬约束与踩坑

- **不走 fpk / fnpack / 应用中心**。桌面图标依赖：appcenter 四表（`app` / `app_service` / `app_open` / `app_shortcut`）最小登记 + `/var/apps/oxctl` 布局 + `/var/apps_ui/oxctl` 软链 + 图标在 `ui/images/icon_{64,256}.png`；`trim_sac.entry` 由 appcenter 自动同步（`source='trim.app-center'`，`url={"path":"/oxctl/"}`）。手工写 `source='oxctl'` 的 entry 会双图标，install.sh 会清掉。
- `appcenter.app_user_group` 必须带 `app_id`（oxctl 为 15，uid=989/appuser，gid=984/appgroup）。缺了会让 appcenter **每 30 秒 panic** → 触发 `app.stopped` → 桌面窗口打开几秒自动关闭。
- `app` 行必须 `status='running'` 且 `is_non_manual_stop=false`，否则桌面图标显示非运行；上传写坏导致 `APP_CRASH` 时按此修。
- **nginx 自愈**：`nginx -t` 会按 `ng.conf.zip` 还原 conf.d，包内条目加密、只能追加不能读改，同名取最后一条。新配置必须追加进 zip，否则 nginx 重启后还原，`/oxctl/` 404 或 WS 断。
- **WebSocket 与官方同协议**：`/oxctl/websocket?type=main`，文本帧 `{"req":"ping"}` → `{"res":"pong"}`，**不是 socket.io**；写操作后广播 `{"notify":["oxctl.state"]}`，前端 120ms 防抖拉 `/api/state`、断线指数退避重连。不要再加轮询或手动刷新。
- **字体与弹窗对齐原生**：字体栈 `"PingFang SC","SF Pro Text","Helvetica Neue","Helvetica","Arial",sans-serif`；弹窗按 Semi Modal 令牌（遮罩浅色 `rgba(255,255,255,.7)` / 深色 `rgba(0,0,0,.6)`、12px 圆角、1px 边框、24px 内边距、18px/600 标题、36px 按钮）。免责声明只弹一次，localStorage 键 `oxctl_disclaimer_v1`；仪表板「运行权限 · 免责声明」可重开。
- **系统控制（guard）**：模式 `guard.mode` 为 `off`（禁用）/ `hosts` / `firewall`（等级递增，firewall 包含 hosts）。分组定义在 `GUARD_GROUPS`（7 组：`telemetry` swl/cnf、`appcenter` aps、`liveupdate` apiv2-liveupdate/hotfix-liveupdate、`events` event、`mediasvc` mediasvc/subtitle-service、`update` repo/static2、`docker` docker），每组带 `scope`（作用域=受限 fnOS 应用/服务名）、`impact`（影响说明）与 `details` 逐域名用途。`off` 清空 hosts 区块并删除 nft 表；`hosts` 只写 `# >>> oxctl guard begin >>>` 区块；`firewall` 在 hosts 基础上按已开启分组把 IP 写入 `table inet oxctl_guard`（`nft delete table` 后 `nft -f /var/lib/oxctl/guard-firewall.nft`）。前端「系统控制」页用模式下拉（仿 Semi Select）切换，首次切换弹警告“禁用后系统服务无法外联，请谨慎控制”；模式行把「重新应用规则 / 全部关闭并还原」并排在右侧（`.mode-row`，760px 以下换行）。
- **空状态 / 异常插画**：不打包进仓库，直接引用 fnOS 同源静态资源 `/assets/`（`FN_ILL`：`NoDataLight/Dark-*.svg`、`LoadFailedLight/Dark-*.png`），浅/深色按 `html[data-theme=dark]` 切换。文件名带内容哈希，**fnOS 系统前端升级后哈希可能变化，需同步更新 `app/ui/www/app.js` 里的 `FN_ILL`**；直连 16767 端口而非 nginx `/oxctl/` 时 `/assets/` 不可用。应用管理统计只保留「服务总数 / 运行中」，「已拦截域名」在系统控制页状态卡（`#st-domain`）。
- 端口固定 **16767**（`--tcp` 默认与 `deploy/oxctl.service` 一致）；旧端口 18765 已废弃。
- `deploy/uninstall.sh` 默认**保留**注入应用 / `oxctl-*` 服务 / 数据目录，终端逐项询问；oxctl 自身始终卸载。
- 权限：oxctl 以 root 运行（unit 无 `User=`）；`/oxctl/` 经 unix socket 免 token、**未接 fnOS 会话鉴权**；`api.token` 为 `0600 root`，普通用户调 CLI/API 需 sudo。

## 未决 / 待办

- 面板是否接 fnOS 鉴权：A 仅管理员 / B 普通用户只读、写操作限管理员 / C 维持现状补文档。
- `api.token` 是否改 `0640 root:admin`、unix socket 改 `0660 root:www-data`。
- Firewall 模式的 IP 集合需随 CDN 轮换（如 `static2.fnnas.com`）重新采集。
