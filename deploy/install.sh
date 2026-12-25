#!/bin/bash
# OxCtl 直接写入 fnOS 系统（不走 fpk / fnpack / appcenter）
# 做五件事：
#   1. 部署运行文件到 /usr/local/oxctl，数据目录 /vol1/@appdata/oxctl（飞牛应用数据目录，/var/apps/oxctl/var）
#   2. 写入原生 systemd 单元 /etc/systemd/system/oxctl.service 并启动
#   3. 在 fnOS nginx conf.d 注入 /oxctl/ 反代（unix socket），并登记进
#      /usr/trim/share/.restore/ng.conf.zip（fnOS 重启 nginx 时会用该包还原配置）
#   4. 直接向 trim_sac 数据库 entry 表写入桌面入口（不经过应用中心）
#   5. 安装 CLI 到 /usr/local/bin/oxctl-cli
set -euo pipefail

if [ "$(id -u)" != "0" ]; then
    echo "install.sh 需要 root 权限（请用 sudo 运行）" >&2
    exit 1
fi
if ! grep -qs ' /vol1 ' /proc/mounts; then
    echo "install.sh 需要 /vol1 已挂载（数据目录 ${DATA}）" >&2
    exit 1
fi

SRC="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX=/usr/local/oxctl
DATA=/vol1/@appdata/oxctl
LEGACY_DATA=/var/lib/oxctl
UNIT=/etc/systemd/system/oxctl.service
NGINX_BIN=/usr/trim/nginx/sbin/nginx
NGINX_CONF_DIR=/usr/trim/nginx/conf/conf.d
NGINX_CONF="${NGINX_CONF_DIR}/oxctl.conf"
NGINX_APPS_CONF="${NGINX_CONF_DIR}/oxctl-apps.conf"
NGINX_ZIP=/usr/trim/share/.restore/ng.conf.zip
CLI=/usr/local/bin/oxctl-cli
DB=trim_sac

echo "[1/5] 部署运行文件 -> ${PREFIX}"
systemctl stop oxctl.service 2>/dev/null || true
mkdir -p "${PREFIX}/server" "${PREFIX}/www" "${PREFIX}/backup" "${PREFIX}/templates" "${DATA}"
install -m 0755 "${SRC}/app/server/oxctl.py" "${PREFIX}/server/oxctl.py"
install -m 0644 "${SRC}/app/ui/www/index.html" "${PREFIX}/www/index.html"
install -m 0644 "${SRC}/app/ui/www/app.js" "${PREFIX}/www/app.js"
install -m 0644 "${SRC}/app/ui/www/style.css" "${PREFIX}/www/style.css"
install -m 0644 "${SRC}/app/ui/www/icon.png" "${PREFIX}/www/icon.png"
# 应用模板（一键部署）：保留旧版本模板文件，覆盖同名 JSON，新增的也一并安装
if [ -d "${SRC}/app/templates" ]; then
    for f in "${SRC}/app/templates/"*.json; do
        [ -f "${f}" ] && install -m 0644 "${f}" "${PREFIX}/templates/$(basename "${f}")"
    done
fi
# 旧版数据目录 /var/lib/oxctl -> 飞牛应用数据目录：首次升级时自动迁移，旧目录保留作备份
if [ -f "${LEGACY_DATA}/state.json" ] && [ ! -f "${DATA}/state.json" ]; then
    cp -a "${LEGACY_DATA}/." "${DATA}/"
    echo "已迁移旧数据 ${LEGACY_DATA} -> ${DATA}（旧目录保留）"
fi
chmod 700 "${DATA}"
if [ -f "${SRC}/app/ui/www/favicon.ico" ]; then
    install -m 0644 "${SRC}/app/ui/www/favicon.ico" "${PREFIX}/www/favicon.ico"
fi

echo "[2/5] 安装 systemd 单元 -> ${UNIT}"
install -m 0644 "${SRC}/deploy/oxctl.service" "${UNIT}"
systemctl daemon-reload
systemctl enable oxctl.service >/dev/null
systemctl restart oxctl.service

echo "[3/5] 注入 nginx 路由 -> ${NGINX_CONF}, ${NGINX_APPS_CONF}"
install -m 0644 "${SRC}/deploy/oxctl.nginx.conf" "${NGINX_CONF}"
install -m 0644 "${SRC}/deploy/oxctl-apps.nginx.conf" "${NGINX_APPS_CONF}"
if [ -f "${NGINX_ZIP}" ]; then
    [ -f "${PREFIX}/backup/ng.conf.zip.orig" ] || cp -a "${NGINX_ZIP}" "${PREFIX}/backup/ng.conf.zip.orig"
    # 注意：fnOS 的 ng.conf.zip 内部条目是加密的，只能追加、不能读取重写
    append_zip_conf() { # append_zip_conf <zip> <zip内条目名> <源文件>
        python3 - "$1" "$2" "$3" <<'PY'
import sys, zipfile
zip_path, arcname, conf_path = sys.argv[1], sys.argv[2], sys.argv[3]
data = open(conf_path, "rb").read()
# fnOS 恢复配置时取同名条目的最后一个；重复追加即可覆盖旧版本（原 zip 条目可能加密，不可重建）
with zipfile.ZipFile(zip_path, "a", zipfile.ZIP_DEFLATED) as z:
    z.writestr(arcname, data)
print("ng.conf.zip 已更新 " + arcname)
PY
    }
    append_zip_conf "${NGINX_ZIP}" "conf.d/oxctl.conf" "${NGINX_CONF}"
    append_zip_conf "${NGINX_ZIP}" "conf.d/oxctl-apps.conf" "${NGINX_APPS_CONF}"
else
    echo "WARN: 未找到 ${NGINX_ZIP}，仅注入当前 conf.d（nginx 重启后可能被还原）" >&2
fi
if [ -x "${NGINX_BIN}" ]; then
    (cd /usr/trim/nginx && "${NGINX_BIN}" -t >/dev/null 2>&1) || {
        echo "WARN: nginx -t 未通过，请手动检查" >&2
        (cd /usr/trim/nginx && "${NGINX_BIN}" -t) || true
    }
    # fnOS 的 nginx 配置监听会在 conf.d 变更后自行重启 nginx（并从 ng.conf.zip 还原），
    # 这里对存活的 master 发 HUP 作为平滑兜底，不依赖 /run/nginx.pid。
    master=""
    for i in 1 2 3 4 5 6 7 8 9 10; do
        master="$(pgrep -o -x nginx 2>/dev/null || true)"
        [ -n "${master}" ] && break
        sleep 0.3
    done
    [ -n "${master}" ] && kill -HUP "${master}" 2>/dev/null || true
fi

echo "[4/5] 注册桌面应用（按 appcenter 布局落盘 + 直写 PostgreSQL ${DB}/appcenter）"
# 等价于 fnpack 安装后的布局，但完全不经 fnpack/appcenter-cli：
#   /var/apps/oxctl/{cmd,config,manifest,ICON*.PNG,wizard, etc/home/meta/target/tmp/var 软链}
#   /var/apps_ui/oxctl -> /var/apps/oxctl/target/ui      （appcenter 启停应用必需，缺了会 code 10000）
#   /vol1/@appcenter/oxctl/{ui/config, ui/images/icon_{64,256}.png, config}
#   appcenter 四表：app / app_service / app_open / app_shortcut
#   app_service.url = http://${host}/oxctl/；icon = ui/images/icon_{0}.png；open_type=iframe、micro_app=true
# cmd/main 桥接到 systemctl（oxctl.service），因此应用中心/开机自启都能正常控制 oxctl。
# trim_sac.entry 由 trim_sac 从 appcenter 库自动同步；清掉早期手工写的 source='oxctl' 行避免双图标。
if id postgres >/dev/null 2>&1; then
    su -s /bin/bash postgres -c "psql -q -d ${DB} -c \"DELETE FROM entry WHERE source='oxctl' AND app_name='oxctl'\"" 2>/dev/null || true
    python3 "${PREFIX}/server/oxctl.py" --register-self || echo "WARN: appcenter 注册失败（桌面应用可能无法打开）" >&2
else
    echo "WARN: 未找到 postgres 用户，跳过 appcenter 注册" >&2
fi

echo "[5/5] 安装 CLI -> ${CLI}"
install -m 0755 "${SRC}/app/server/oxctl-cli" "${CLI}"

ok=0
for i in $(seq 1 30); do
    if curl -fsS --noproxy '*' -m 2 http://127.0.0.1:16767/api/health >/dev/null 2>&1; then
        ok=1
        break
    fi
    sleep 0.2
done

echo "---- 自检 ----"
systemctl is-active --quiet oxctl.service && echo "oxctl.service: active" || echo "oxctl.service: FAILED"
if [ "${ok}" = "1" ]; then
    echo "health: $(curl -fsS --noproxy '*' -m 2 http://127.0.0.1:16767/api/health)"
else
    echo "health: FAILED (journalctl -u oxctl -n 50)"
fi
code="$(curl -s --noproxy '*' -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:5666/oxctl/ || true)"
echo "nginx /oxctl/: HTTP ${code}"
su -s /bin/bash postgres -c "psql -d ${DB} -Atc \"select id,source,app_name,service_name,open_type,icon,url,is_display from entry where app_name='oxctl' and source='trim.app-center'\"" 2>/dev/null || true
su -s /bin/bash postgres -c "psql -d appcenter -Atc \"select id,app_name,status,path,version from app where app_name='oxctl'\"" 2>/dev/null || true
[ -L /var/apps_ui/oxctl ] && echo "apps_ui: $(readlink /var/apps_ui/oxctl)" || echo "apps_ui: MISSING"
echo "完成。刷新 fnOS 桌面即可看到 oxctl 图标；数据目录 ${DATA}；CLI: ${CLI}"
