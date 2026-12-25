#!/bin/bash
# 卸载 OxCtl 直接注入的系统组件。
#
# 默认只卸载 oxctl 自身（运行文件、oxctl.service、nginx 路由、oxctl 自己的桌面入口与 appcenter 记录）；
# 以下三类“oxctl 装的东西”默认保留，会在终端里逐项询问（回车 = 保留）：
#   1. 注入的三方应用（桌面入口、appcenter 记录、/var/apps 目录、oxapp-*.service）
#   2. 「系统服务」页创建的 oxctl-*.service 单元
#   3. 数据目录 /vol1/@appdata/oxctl（旧版为 /var/lib/oxctl）与应用数据（@appdata）
#
# 非交互环境（stdin 不是终端）不询问，直接按默认值（全部保留）执行；也可用参数预设：
#   --clean-apps      清理注入的三方应用
#   --clean-services  清理「系统服务」页创建的 oxctl-*.service
#   --purge           删除 /vol1/@appdata/oxctl（及旧版 /var/lib/oxctl）与 @appdata（oxctl 及被清理应用的数据）
set -euo pipefail
if [ "$(id -u)" != "0" ]; then
    echo "uninstall.sh 需要 root 权限" >&2
    exit 1
fi

DATA=/vol1/@appdata/oxctl
LEGACY_DATA=/var/lib/oxctl

CLEAN_APPS=0
CLEAN_SERVICES=0
PURGE=0
while [ $# -gt 0 ]; do
    case "$1" in
        --clean-apps) CLEAN_APPS=1 ;;
        --clean-services) CLEAN_SERVICES=1 ;;
        --purge) PURGE=1 ;;
        -h|--help)
            sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "未知参数：$1（可用：--clean-apps --clean-services --purge）" >&2
            exit 2
            ;;
    esac
    shift
done

ask_yn() {
    local ans
    if [ ! -t 0 ]; then return 1; fi
    read -r -p "$1 [y/N] " ans || true
    case "${ans}" in
        y|Y|yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

if [ "${CLEAN_APPS}" != "1" ] && ask_yn "清理 oxctl 注入的三方应用（桌面图标、appcenter 记录、/var/apps 目录、oxapp-* 单元）？"; then
    CLEAN_APPS=1
fi
if [ "${CLEAN_SERVICES}" != "1" ] && ask_yn "清理「系统服务」页创建的 oxctl-*.service 单元？"; then
    CLEAN_SERVICES=1
fi
if [ "${PURGE}" != "1" ] && ask_yn "删除数据目录 ${DATA}（及旧版 ${LEGACY_DATA}）与应用数据（@appdata）？"; then
    PURGE=1
fi

# 从 state.json 读取 oxctl 建过的应用 / 服务（只输出合法标识，避免路径或 SQL 注入）
state_list() { # state_list apps | app_units | services
    local sf=""
    for f in "${DATA}/state.json" "${LEGACY_DATA}/state.json"; do
        if [ -f "${f}" ]; then sf="${f}"; break; fi
    done
    [ -n "${sf}" ] || return 0
    python3 - "$1" "${sf}" <<'PY' 2>/dev/null || true
import json, re, sys
mode = sys.argv[1]
try:
    d = json.load(open(sys.argv[2], encoding="utf-8"))
except Exception:
    sys.exit(0)
name_re = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
unit_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,119}$")
if mode == "apps":
    for a in d.get("apps", []):
        n = (a or {}).get("name", "")
        if name_re.match(n):
            print(n)
elif mode == "app_units":
    for a in d.get("apps", []):
        a = a or {}
        u = a.get("unit") or ""
        if a.get("own_unit") and unit_re.match(u):
            print(u)
elif mode == "services":
    for s in d.get("services", []):
        u = (s or {}).get("unit") or ""
        if unit_re.match(u):
            print(u)
PY
}

mapfile -t APP_NAMES < <(state_list apps)
mapfile -t APP_UNITS < <(state_list app_units)
mapfile -t SVC_UNITS < <(state_list services)

# ---------- 1. oxctl 自身 ----------
systemctl disable --now oxctl.service 2>/dev/null || true
rm -f /etc/systemd/system/oxctl.service
systemctl daemon-reload || true

NGINX_ZIP=/usr/trim/share/.restore/ng.conf.zip
rm -f /usr/trim/nginx/conf/conf.d/oxctl.conf /usr/trim/nginx/conf/conf.d/oxctl-apps.conf
# 注：fnOS 的 ng.conf.zip 条目为加密存储、无法无损重写，卸载时保留其中的 oxctl.conf / oxctl-apps.conf 条目，
# 下次 nginx 重启最多恢复指向已卸载 socket 的 location（不影响其他服务）；重装即恢复。
if [ -x /usr/trim/nginx/sbin/nginx ]; then
    master="$(pgrep -o -f 'nginx: master process /usr/trim/nginx/sbin/nginx' || true)"
    if [ -n "${master}" ]; then kill -HUP "${master}" || true; fi
fi

# ---------- 2. 桌面入口与 appcenter 记录 ----------
if id postgres >/dev/null 2>&1; then
    # oxctl 自己的桌面入口始终删除；三方应用的入口仅在 --clean-apps 时删除
    su -s /bin/bash postgres -c "psql -q -d trim_sac -c \"DELETE FROM entry WHERE source IN ('oxctl','oxctl-app') OR (source='trim.app-center' AND app_name='oxctl')\"" 2>/dev/null || true
    if [ "${CLEAN_APPS}" = "1" ]; then
        for app in "${APP_NAMES[@]}"; do
            su -s /bin/bash postgres -c "psql -q -d trim_sac -c \"DELETE FROM entry WHERE app_name='${app}'\"" 2>/dev/null || true
        done
    fi
    # appcenter 四表：oxctl 自身始终删除；三方应用仅在 --clean-apps 时按 /oxapp/ 路由一并删除
    app_cond="a.app_name = 'oxctl'"
    if [ "${CLEAN_APPS}" = "1" ]; then
        app_cond="${app_cond} OR s.url LIKE '%/oxapp/%'"
    fi
    su -s /bin/bash postgres -c "psql -q -d appcenter -f -" 2>/dev/null <<SQL || true
CREATE TEMP TABLE _oxapp AS
  SELECT DISTINCT a.id FROM app a LEFT JOIN app_service s ON s.app_id = a.id
  WHERE ${app_cond};
DELETE FROM app_shortcut WHERE app_id IN (SELECT id FROM _oxapp);
DELETE FROM app_open WHERE app_id IN (SELECT id FROM _oxapp);
DELETE FROM app_service WHERE app_id IN (SELECT id FROM _oxapp);
DELETE FROM app WHERE id IN (SELECT id FROM _oxapp);
DROP TABLE _oxapp;
SQL
fi

# ---------- 3. appcenter 落盘目录（等价 fnpack 安装后的布局） ----------
rm -f /var/apps_ui/oxctl /var/log/apps/oxctl.log
rm -rf /var/apps/oxctl
for d in @appcenter @appconf @apphome @appmeta @apptemp; do rm -rf "/vol1/${d}/oxctl"; done
if [ "${PURGE}" = "1" ]; then rm -rf /vol1/@appdata/oxctl; fi

if [ "${CLEAN_APPS}" = "1" ]; then
    for app in "${APP_NAMES[@]}"; do
        rm -f "/var/apps_ui/${app}" "/var/log/apps/${app}.log"
        rm -rf "/var/apps/${app}"
        for d in @appcenter @appconf @apphome @appmeta @apptemp; do
            rm -rf "/vol1/${d}/${app}"
        done
        if [ "${PURGE}" = "1" ]; then rm -rf "/vol1/@appdata/${app}"; fi
    done
fi

# ---------- 4. oxctl 创建的系统服务单元 ----------
if [ "${CLEAN_SERVICES}" = "1" ] && [ "${#SVC_UNITS[@]}" -gt 0 ]; then
    for unit in "${SVC_UNITS[@]}"; do
        systemctl disable --now "${unit}" 2>/dev/null || true
        rm -f "/etc/systemd/system/${unit}"
    done
    systemctl daemon-reload || true
fi

# ---------- 5. 应用自建的后端单元 oxapp-*.service ----------
if [ "${CLEAN_APPS}" = "1" ] && [ "${#APP_UNITS[@]}" -gt 0 ]; then
    for unit in "${APP_UNITS[@]}"; do
        systemctl disable --now "${unit}" 2>/dev/null || true
        rm -f "/etc/systemd/system/${unit}"
    done
    systemctl daemon-reload || true
fi

# ---------- 6. oxctl 运行文件与数据 ----------
rm -rf /usr/local/oxctl
rm -f /usr/local/bin/oxctl-cli
if [ "${PURGE}" = "1" ]; then
    rm -rf "${DATA}" "${LEGACY_DATA}"
fi

echo "---- 卸载结果 ----"
echo "oxctl 自身：已移除（服务 / nginx 路由 / 桌面入口 / appcenter 记录 / /usr/local/oxctl / CLI）"
if [ "${CLEAN_APPS}" = "1" ]; then
    echo "三方应用：已清理 ${#APP_NAMES[@]} 个（入口、appcenter 记录、磁盘目录、oxapp-* 单元；数据目录$([ "${PURGE}" = "1" ] && echo 已删除 || echo 保留)）"
else
    echo "三方应用：保留（${#APP_NAMES[@]} 个；桌面入口与磁盘目录未动，重装 oxctl 后可用）"
fi
if [ "${CLEAN_SERVICES}" = "1" ]; then
    echo "oxctl 创建的服务：已清理 ${#SVC_UNITS[@]} 个"
else
    echo "oxctl 创建的服务：保留（${#SVC_UNITS[@]} 个；unit 文件仍在，重装后重新纳入管理）"
fi
echo "数据目录 ${DATA}：$([ "${PURGE}" = "1" ] && echo 已删除 || echo 保留)"
echo "OxCtl 已卸载"
