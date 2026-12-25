# oxctl

fnOS 的本地底层组件管理面板：**直接命令注入**，不走 fpk / fnpack / 应用中心，可以让 Agent 和用户直接用最熟悉 Linux 结构操作管理 fnOS 侧载应用，并以与 fnOS 原生应用相似的方式构建起来（应用中心 + 桌面图标 + iframe 展示）；原生应用通常需要下载并携带各自的运行时依赖，而 oxctl 直接依赖系统内置的 python3 标准库，无需额外下载依赖。

- 仿照 fnOS 原生应用方式构建，桌面端以原生应用 iframe 形式展示 panel
- nginx 注入 `/oxctl/`（面板）与 `/oxapp/<name>/`（oxctl 托管的三方应用），均反代到 `/run/oxctl/oxctl.sock`
- 管理 systemd 服务、三方应用注入（静态目录 / 反向代理 + 自动建 unit）、遥测与更新拦截（/etc/hosts + 定时器）
- **应用模板**（「应用」页）：内置 EasyTier Web 控制台、Tailscale、PeerBanHelper（Docker）、Cloudflare Tunnel（cloudflared）、DDNS-GO、AdGuard Home、Immich（Docker）、qBittorrent、Transmission 等模板，一键部署为 fnOS 原生应用（应用中心 + 桌面图标 + `/oxapp/` 路由）；Docker 应用自动登记到 fnOS「Docker → Compose」并支持在 fnOS 与 oxctl 两侧启停，支持检查上游版本、保留数据更新与卸载；GitHub Actions 机器人每日检查上游版本并自动提交更新模板
- 仪表板展示本机系统环境（不做资源占用采样）；状态同步走原生 WebSocket（`/oxctl/websocket?type=main`，与 fnOS 官方同协议），无轮询与手动刷新
- **关于**（导航栏最底部）：查看版本并从 GitHub `main` 分支覆盖更新 oxctl——下载进度（字节数 / 停滞秒数）实时显示在按钮里；可选 GitHub 加速前缀（不内置预留，自己填写并拼接，如 `https://gh-proxy.com/`）；只重启 oxctl 自身，更新结束后自动核对由 oxctl 托管 / 注入的服务是否仍在运行，有异常会在页面提示
- 首次打开显示免责声明弹窗（对齐 fnOS Semi Modal），提示 oxctl 以 root 权限运行；可在仪表板「运行权限」处再次查看
- 仅用系统自带 python3 标准库，无第三方依赖（仅应用模板检查/部署时访问上游发布源）

## 部署

```bash
sudo bash deploy/install.sh     # 幂等，可重复执行（更新入口字段/路由）
sudo bash deploy/uninstall.sh   # 卸载 oxctl 自身；注入的应用/自建服务/数据默认保留，终端逐项询问（--clean-apps --clean-services --purge 可预设）
```

安装后文件：`/usr/local/oxctl`、`/var/lib/oxctl`（token、state.json）、`/etc/systemd/system/oxctl.service`、`/usr/local/bin/oxctl-cli`。

## CLI

```bash
oxctl-cli apps
oxctl-cli app-add demo "演示应用" 18081
oxctl-cli app-add site "静态站" --static=/srv/site
oxctl-cli app-add svc "自建服务" 18082 --exec=/usr/local/bin/myapp --restart=always
oxctl-cli app-action demo restart
oxctl-cli app-rm demo

# 应用模板（一键部署为 fnOS 原生应用）
oxctl-cli templates
oxctl-cli tpl-install easytier-web port=11211 config_port=22020
oxctl-cli tpl-install tailscale
oxctl-cli tpl-install peerbanhelper
oxctl-cli tpl-check
oxctl-cli tpl-update easytier-web
oxctl-cli tpl-rm peerbanhelper

# 自更新（关于页同款；可选加速前缀，自己拼接）
oxctl-cli upgrade-check
oxctl-cli upgrade https://gh-proxy.com/
```

## 文档

完整文档见 [docs/](docs/README.md)：

- [docs/api.md](docs/api.md)：HTTP 接口、认证、WebSocket、拦截开关
- [docs/apps.md](docs/apps.md)：应用注入（创建 / 更新 / 启停 / 移除、appcenter 落盘与路由）
- [docs/templates.md](docs/templates.md)：应用模板（EasyTier Web / Tailscale / PeerBanHelper、模板 JSON 格式、检查更新与 GitHub Actions 机器人）
- [docs/systemd.md](docs/systemd.md)：systemd 服务管理、登记已有单元、oxctl 自身单元与安装卸载
- [docs/cli.md](docs/cli.md)：`oxctl-cli` 子命令参考
- [AGENT.md](AGENT.md)：维护者向：连接 fnOS、更新 oxctl 的流程与踩坑速查

## 免责声明

oxctl 以 **root** 权限运行，可直接管理 systemd 服务、向 appcenter / trim_sac 写入，并修改 `/etc/hosts` 与 nginx 配置。**能力越大，责任越大**：面板里的每一项操作都会真实作用于系统，请确认后再执行；因误操作或配置不当造成的后果由使用者自行承担。批量或删除类操作前建议先备份重要数据。

首次打开面板会弹出免责声明，确认后不再打扰；之后可在仪表板「运行权限 · 免责声明」处再次查看。

## 许可证

本项目以 **GNU General Public License v3.0 或更高版本（GPL-3.0-or-later）** 发布，许可证全文见 [LICENSE](LICENSE)。

Copyright (C) 2026 miaoermua

可自由使用、修改与分发（含商业用途）；分发本程序或其修改版时，需保留许可证与版权声明，并以相同许可证开源对应源码。
