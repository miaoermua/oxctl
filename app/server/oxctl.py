#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 miaoermua
"""OxCtl —— fnOS 本地应用与服务管理面板后端。

纯 Python 标准库实现，不依赖第三方包；仅应用模板检查/部署时访问上游发布源。
同时监听两个入口：
  * unix socket（/run/oxctl/oxctl.sock）—— 直接注入宿主 nginx（/oxctl/ -> /app/oxctl/）；
  * TCP 127.0.0.1:16767 —— 本机直连与 AI CLI 调用（需 token）。
"""
import argparse
import base64
import hashlib
import html
import http.client
import json
import mimetypes
import os
import posixpath
import re
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import ThreadingMixIn, UnixStreamServer
from urllib.parse import urlparse, parse_qs, unquote

APP_NAME = "oxctl"
APP_VERSION = "1.0.0"
TZ = timezone(timedelta(hours=8))

UNIT_DIR = "/etc/systemd/system"
HOSTS_FILE = "/etc/hosts"
MARK_BEGIN = "# >>> oxctl guard begin >>>"
MARK_END = "# <<< oxctl guard end <<<"
APT_TIMERS = ["apt-daily.timer", "apt-daily-upgrade.timer"]
TOKEN_HEADER = "X-OxCtl-Token"
ENTRY_DB = "trim_sac"
APP_DB = "appcenter"
APP_ENTRY_SOURCE = "trim.app-center"
APP_ROUTE_PREFIX = "/oxapp/"

# fnOS 实测外联域名（只读审计结论），按用途分组；拦截 = /etc/hosts 指向 0.0.0.0
# ips/ips6 为各域名实测解析结果（2026-12-25 复核），作为防火墙规则预留数据，暂不下发；
# ips_extra 为 conntrack 观测到、归属未确认的地址。CDN 域名（static2）的 IP 会轮换，启用前需重采。
# scope 为作用域：该组被拦截时对应受限的应用/服务（fnOS 进程名）；impact 为对功能的影响说明；details 为逐域名用途。
ALB_IPS = ["39.108.138.95", "47.106.94.205", "47.113.120.89", "119.23.47.110", "120.77.175.196"]
GUARD_GROUPS = {
    "telemetry": {
        "label": "遥测与配置外联",
        "desc": "trim_sac 心跳/安全配置下发（cnf）、trim_license 软授权校验（swl）、ai_manager 白名单拉取",
        "scope": "trim_license（swl 软授权）、trim_sac（cnf 配置/心跳）、ai_manager（nvidia 白名单）",
        "impact": "只停在线校验与配置拉取；已生效的授权、策略与 AI 运行时白名单继续在本地生效，不会立即失效，只是不再跟随云端更新。",
        "domains": ["swl.fnnas.com", "cnf.fnnas.com"],
        "details": {
            "swl.fnnas.com": "trim_license 软授权校验（/api/v2/license/check）",
            "cnf.fnnas.com": "trim_sac 安全配置/心跳下发；ai_manager 拉取 nvidia runtime 白名单（/api/v2/vals?keys=ai-manager）",
        },
        "ips": ALB_IPS + ["120.79.144.119", "119.23.67.10"],
        "ips6": [],
        "ips_extra": ["112.74.35.103"],
        "default": False,
    },
    "appcenter": {
        "label": "应用中心轮询",
        "desc": "trim_app_center 后台轮询（实测每 5.1 秒一次短 TLS 连接）",
        "scope": "trim_app_center",
        "impact": "仅应用中心的后台轮询；已安装应用运行、桌面入口与其他服务不受影响，依赖该接口的在线列表/备份还原任务领取可能延迟或不可用。",
        "domains": ["aps.fnnas.com"],
        "details": {
            "aps.fnnas.com": "trim_app_center 后台轮询（https://aps.fnnas.com/api/v1；二进制内相邻字符串含 backup_restore_task_consumer）",
        },
        "ips": ALB_IPS,
        "ips6": [],
        "ips_extra": [],
        "default": False,
    },
    "liveupdate": {
        "label": "实时更新与热修复",
        "desc": "updatemgr / liveupdate 的实时更新检查报告与热修复包下载",
        "scope": "updatemgr（liveupdate）",
        "impact": "仅实时更新的检查、上报与热修复包下载；不影响系统更新源（见「系统更新源」）与已安装版本。",
        "domains": ["apiv2-liveupdate.fnnas.com", "hotfix-liveupdate.fnnas.com"],
        "details": {
            "apiv2-liveupdate.fnnas.com": "liveupdate 检查/上报（https://apiv2-liveupdate.fnnas.com/report?mi=）",
            "hotfix-liveupdate.fnnas.com": "liveupdate 热修复（hotfix）包下载",
        },
        "ips": ALB_IPS + ["47.106.162.249", "47.106.10.160", "47.106.134.244"],
        "ips6": [],
        "ips_extra": [],
        "default": False,
    },
    "events": {
        "label": "事件埋点",
        "desc": "fnOS 各服务共用的事件上报（resmon_service 日志中的 Send/Submit EventTracker）",
        "scope": "trim_sac、trim_app_center、trim_license、updatemgr、resmon_service",
        "impact": "仅云端事件统计（使用行为/资源监控埋点）；只上报数据，本机功能与资源监控页面不受影响。",
        "domains": ["event.fnnas.com"],
        "details": {
            "event.fnnas.com": "事件上报（https://event.fnnas.com/api/v1/be）；字符串嵌在 trim_sac / trim_app_center / trim_license / updatemgr / resmon_service",
        },
        "ips": ALB_IPS,
        "ips6": [],
        "ips_extra": [],
        "default": False,
    },
    "mediasvc": {
        "label": "影视刮削与字幕",
        "desc": "trim_app_center 内嵌配置中的影视刮削源与字幕服务地址",
        "scope": "trim_app_center（影视刮削与字幕，按需触发）",
        "impact": "仅影视刮削（海报/元数据）与在线字幕搜索下载；不影响播放、本地文件与已刮削数据，只在触发刮削/字幕功能时访问。",
        "domains": ["mediasvc.fnnas.com", "subtitle-service.fnnas.com"],
        "details": {
            "mediasvc.fnnas.com": "影视元数据/图片刮削（item_url，image_scrap）",
            "subtitle-service.fnnas.com": "在线字幕搜索与下载（subtitle_url /v1）",
        },
        "ips": ALB_IPS,
        "ips6": [],
        "ips_extra": [],
        "default": False,
    },
    "update": {
        "label": "系统更新源",
        "desc": "阻止 updatemgr / apt 拉取 fnOS 更新（repo、static2），并同时暂停 apt 每日定时器",
        "scope": "updatemgr、apt 每日定时器",
        "impact": "停止 fnOS 系统更新检查与更新包下载，并暂停两个 apt 每日定时器；不影响已安装版本、应用与当前运行服务。",
        "domains": ["repo.fnnas.com", "static2.fnnas.com"],
        "details": {
            "repo.fnnas.com": "fnOS 系统更新仓库（updatemgr / apt 拉取）",
            "static2.fnnas.com": "系统更新静态资源/更新包（CDN，IP 会轮换）",
        },
        "ips": ["118.212.232.41", "112.90.45.172", "112.90.45.175"],
        "ips6": [
            "2408:874c:0:12::76d4:e829",
            "2408:8756:e2ff:201:8000:0:b00:80",
            "2408:8756:e2ff:201:8000:0:b00:89",
        ],
        "ips_extra": [],
        "default": False,
    },
    "docker": {
        "label": "Docker 官方镜像源",
        "desc": "fnOS 内置 Docker 的镜像加速域名（可选，启用后无法从官方源拉取镜像）",
        "scope": "dockermgr（Docker 守护进程镜像加速）",
        "impact": "仅 fnOS 内置 Docker 的官方镜像加速域名；启用后无法从官方源拉取镜像，不影响已拉取的本地镜像与运行中的容器。",
        "domains": ["docker.fnnas.com"],
        "details": {
            "docker.fnnas.com": "fnOS 内置 Docker 的官方镜像加速源",
        },
        "ips": ["171.15.36.24"],
        "ips6": [],
        "ips_extra": [],
        "default": False,
    },
}

# 外联拦截模式（等级递增）：off 禁用（不拦截） < hosts（/etc/hosts 0.0.0.0） < firewall（Hosts + nftables 按 IP 丢包）
GUARD_MODES = ("off", "hosts", "firewall")
GUARD_MODE_LABELS = {"off": "禁用", "hosts": "Hosts", "firewall": "Firewall"}
GUARD_FIREWALL_TABLE = "inet oxctl_guard"

# 应用模板：模板 JSON 位于 <安装目录>/templates（安装后 /usr/local/oxctl/templates），
# 模板部署的二进制/配置放在 TEMPLATE_ROOT/<name>，持久数据放在 /vol1/@appdata/<name>。
TEMPLATE_ROOT = "/opt/oxctl-apps"
TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
# fnOS Docker 管理服务（dockermgr）的工程清单：docker 类型模板部署后登记到 projects，
# 重启 dockermgr.service 后 fnOS「Docker -> Compose」列表即可看到并启停。
DOCKERMGR_CONF = "/usr/trim/etc/dockermgr.conf"

# oxctl 自更新（关于页「从 GitHub 覆盖更新」）：从 main 分支下载 codeload tar.gz，
# 由独立 systemd 单元（systemd-run）执行 deploy/install.sh，避免 install.sh 重启
# oxctl.service 时把更新进程自己杀掉。不用 api.github.com（未认证容易 403 限流）。
SELF_REPO = "miaoermua/oxctl"
SELF_BRANCH = "main"
SELF_REPO_URL = "https://github.com/%s" % SELF_REPO
SELF_RAW_BASE = "https://raw.githubusercontent.com/%s/%s" % (SELF_REPO, SELF_BRANCH)
SELF_TARBALL_URL = "https://codeload.github.com/%s/tar.gz/refs/heads/%s" % (SELF_REPO, SELF_BRANCH)
SELF_ATOM_URL = "https://github.com/%s/commits/%s.atom" % (SELF_REPO, SELF_BRANCH)
SELF_VERSION_RE = re.compile(r'^APP_VERSION\s*=\s*"([^"]+)"', re.M)
SELF_SOURCE_FILES = [
    "deploy/install.sh", "deploy/oxctl.service", "deploy/oxctl.nginx.conf", "deploy/oxctl-apps.nginx.conf",
    "app/server/oxctl.py", "app/server/oxctl-cli",
    "app/ui/www/index.html", "app/ui/www/app.js", "app/ui/www/style.css", "app/ui/www/icon.png",
]
UPGRADE_JOB_FILE = "upgrade-state.json"
UPGRADE_LOG_FILE = "upgrade.log"


def now_str():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def run(cmd, timeout=20):
    """执行命令，返回 (rc, stdout, stderr)。"""
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C", "LANG": "C"},
        )
        return p.returncode, p.stdout.decode("utf-8", "replace").strip(), p.stderr.decode("utf-8", "replace").strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except FileNotFoundError:
        return 127, "", "not found: %s" % cmd[0]
    except Exception as e:  # noqa
        return 1, "", str(e)


def sctl(*args, timeout=25):
    return run(["systemctl", *args], timeout=timeout)


# ---------- 原生 WebSocket（对齐 fnOS 官方 /websocket?type=main 协议） ----------
# 官方前端（index-ChoLSUiy.js）使用原生 WebSocket，不是 socket.io：
# 心跳 15s 发 {"req":"ping"}，服务端回 {"res":"pong"}；
# 服务端变更推送 {"notify":[...]} / {"sysNotify":"..."}。
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_frame(opcode, payload=b""):
    b = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
    n = len(b)
    hdr = bytearray([0x80 | opcode])
    if n < 126:
        hdr.append(n)
    elif n < 65536:
        hdr.append(126)
        hdr += struct.pack("!H", n)
    else:
        hdr.append(127)
        hdr += struct.pack("!Q", n)
    return bytes(hdr) + b


def _ws_recv(fp):
    """从请求缓冲流读取一帧，返回 (fin, opcode, payload)。"""
    def _readn(n):
        b = fp.read(n)
        if not b or len(b) < n:
            raise EOFError("websocket closed")
        return b

    h = _readn(2)
    fin = (h[0] & 0x80) != 0
    opcode = h[0] & 0x0F
    masked = (h[1] & 0x80) != 0
    n = h[1] & 0x7F
    if n == 126:
        n = struct.unpack("!H", _readn(2))[0]
    elif n == 127:
        n = struct.unpack("!Q", _readn(8))[0]
    if n > 1 << 20:
        raise ValueError("websocket frame too large")
    mask = _readn(4) if masked else None
    data = _readn(n)
    if mask:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return fin, opcode, data


class WsClient:
    def __init__(self, wfile):
        self.wfile = wfile
        self.send_lock = threading.Lock()

    def send(self, frame):
        with self.send_lock:
            self.wfile.write(frame)
            self.wfile.flush()


class WsHub:
    def __init__(self):
        self.clients = set()
        self.lock = threading.Lock()
        self.unit_sig = None

    def add(self, c):
        with self.lock:
            self.clients.add(c)

    def remove(self, c):
        with self.lock:
            self.clients.discard(c)

    def broadcast(self, obj):
        frame = _ws_frame(0x1, json.dumps(obj, ensure_ascii=False))
        with self.lock:
            clients = list(self.clients)
        for c in clients:
            try:
                c.send(frame)
            except Exception:
                self.remove(c)

    def broadcast_state(self):
        self.broadcast({"notify": ["oxctl.state"]})


def _default_templates_dir():
    env = os.environ.get("OXCTL_TEMPLATES", "").strip()
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    cand = os.path.normpath(os.path.join(here, "..", "templates"))
    if os.path.isdir(cand):
        return cand
    return "/usr/local/oxctl/templates"


class Ctx:
    def __init__(self, data_dir, appdest, www_dir, socket_path, tcp_addr, templates_dir=""):
        self.data_dir = data_dir
        self.appdest = appdest
        self.www_dir = www_dir
        self.socket_path = socket_path
        self.tcp_addr = tcp_addr
        self.templates_dir = templates_dir or _default_templates_dir()
        self.hub = WsHub()
        self.lock = threading.RLock()
        self.tpl_lock = threading.Lock()
        self.docker_lock = threading.Lock()
        self.upg_lock = threading.Lock()
        self.upgrade_progress = None  # 自更新实时进度（下载字节等），供「关于」页按钮内轮询显示
        self.install_progress = None  # 模板部署/更新实时进度（阶段、下载字节），供部署按钮内轮询显示
        self.log_path = os.path.join(data_dir, "oxctl.log")
        os.makedirs(data_dir, exist_ok=True)
        self.token = self._load_token()
        self.state = self._load_state()

    # ---------- 持久化 ----------
    def _load_token(self):
        p = os.path.join(self.data_dir, "api.token")
        try:
            t = open(p, "r", encoding="utf-8").read().strip()
            if len(t) >= 16:
                return t
        except Exception:
            pass
        t = secrets.token_hex(20)
        try:
            with open(p, "w", encoding="utf-8") as f:
                f.write(t + "\n")
            os.chmod(p, 0o600)
        except Exception:
            pass
        return t

    def _load_state(self):
        p = os.path.join(self.data_dir, "state.json")
        default = {
            "version": 1,
            "services": [],
            "apps": [],
            "adopted": [],
            "guard": {"mode": "off", **{k: v["default"] for k, v in GUARD_GROUPS.items()}},
            "timers_original": None,
            "history": [],
            "template_latest": {},
        }
        try:
            d = json.load(open(p, "r", encoding="utf-8"))
            if isinstance(d, dict):
                for k, v in default.items():
                    d.setdefault(k, v)
                for k in GUARD_GROUPS:
                    d["guard"].setdefault(k, False)
                return d
        except Exception:
            pass
        return default

    def save(self):
        p = os.path.join(self.data_dir, "state.json")
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)

    def add_history(self, action, detail, actor="ui"):
        self.state["history"].append({"ts": now_str(), "action": action, "detail": str(detail)[:500], "actor": actor or "ui"})
        self.state["history"] = self.state["history"][-80:]
        self.save()

    def log(self, msg):
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (now_str(), msg))
        except Exception:
            pass


# ---------- systemd 工具 ----------
def unit_path(unit):
    return os.path.join(UNIT_DIR, unit)


def unit_status(unit):
    rc, out, err = sctl("show", unit, "-p",
                        "LoadState,ActiveState,SubState,UnitFileState,MainPID,NRestarts,ActiveEnterTimestamp,ExecMainStatus")
    d = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    exists = d.get("LoadState") not in (None, "", "not-found")
    return {
        "exists": exists,
        "load": d.get("LoadState", "not-found"),
        "active": d.get("ActiveState", "inactive") if exists else "inactive",
        "sub": d.get("SubState", "dead") if exists else "dead",
        "enabled": d.get("UnitFileState", "") if exists else "",
        "pid": int(d.get("MainPID") or 0) if exists else 0,
        "restarts": int(d.get("NRestarts") or 0) if exists else 0,
        "since": d.get("ActiveEnterTimestamp", "") if exists else "",
        "exit_code": d.get("ExecMainStatus", "") if exists else "",
    }


def find_service(ctx, key):
    """按 name / unit 查找服务记录，返回 (record, kind)。"""
    if not key:
        return None, None
    k = key.strip()
    if not k.endswith(".service"):
        cand = k + ".service"
    else:
        cand = k
    for s in ctx.state["services"]:
        if k == s["name"] or cand == s["unit"]:
            return s, "managed"
    for a in ctx.state["adopted"]:
        if cand == a["unit"] or k == a["unit"]:
            return a, "adopted"
    return None, None


def list_services(ctx):
    out = []
    for s in ctx.state["services"]:
        st = unit_status(s["unit"])
        out.append({
            "name": s["name"],
            "unit": s["unit"],
            "title": s.get("title") or s["name"],
            "desc": s.get("desc") or "",
            "managed": True,
            "exec": s.get("exec", ""),
            "workdir": s.get("workdir", "/"),
            "user": s.get("user", "root"),
            "restart": s.get("restart", "on-failure"),
            "enabled_desired": bool(s.get("enabled", True)),
            "file_exists": os.path.exists(unit_path(s["unit"])),
            "created_at": s.get("created_at", ""),
            "status": st,
        })
    for a in ctx.state.get("adopted", []):
        st = unit_status(a["unit"])
        out.append({
            "name": a["unit"].replace(".service", ""),
            "unit": a["unit"],
            "title": a.get("title") or a["unit"],
            "desc": a.get("desc") or "已登记的系统服务",
            "managed": False,
            "adopted": True,
            "exec": "(systemd 单元由系统维护)",
            "workdir": "",
            "user": "",
            "restart": "",
            "enabled_desired": st.get("enabled") == "enabled",
            "file_exists": st.get("exists", False),
            "created_at": a.get("created_at", ""),
            "status": st,
        })
    return out


# ---------- 服务创建 / 操作 ----------
def render_unit(svc):
    lines = [
        "[Unit]",
        "Description=%s (oxctl)" % svc["title"],
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        "ExecStart=%s" % svc["exec"],
        "WorkingDirectory=%s" % (svc.get("workdir") or "/"),
        "User=%s" % (svc.get("user") or "root"),
        "Restart=%s" % (svc.get("restart") or "on-failure"),
        "RestartSec=3",
    ]
    env = svc.get("env") or {}
    if isinstance(env, dict):
        for k, v in env.items():
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(k)):
                lines.append("Environment=%s=%s" % (k, str(v).replace("\n", " ")))
    lines += ["", "[Install]", "WantedBy=multi-user.target", ""]
    return "\n".join(lines)


def _clean(v, maxlen=400):
    if v is None:
        return ""
    v = str(v).replace("\r", " ").replace("\n", " ").strip()
    return v[:maxlen]


def create_service(ctx, body, actor="ui"):
    name = _clean(body.get("name")).lower()
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", name):
        return 400, {"ok": False, "error": "name 仅允许小写字母/数字/-/_，长度 1–32，且以字母或数字开头"}
    unit = "oxctl-%s.service" % name
    if any(s["unit"] == unit for s in ctx.state["services"]):
        return 409, {"ok": False, "error": "同名服务已存在：%s" % unit}
    if os.path.exists(unit_path(unit)):
        return 409, {"ok": False, "error": "systemd 单元文件已存在：%s" % unit}
    exec_cmd = _clean(body.get("exec"), 600)
    if not exec_cmd.startswith("/"):
        return 400, {"ok": False, "error": "exec 必须是绝对路径，例如 /usr/bin/python3 /opt/app.py"}
    workdir = _clean(body.get("workdir"), 300) or "/"
    if not workdir.startswith("/"):
        return 400, {"ok": False, "error": "workdir 必须是绝对路径"}
    user = _clean(body.get("user"), 40) or "root"
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", user):
        return 400, {"ok": False, "error": "user 非法"}
    restart = _clean(body.get("restart"), 20) or "on-failure"
    if restart not in ("no", "on-success", "on-failure", "on-abnormal", "on-abort", "always"):
        return 400, {"ok": False, "error": "restart 取值非法"}
    title = _clean(body.get("title"), 80) or name
    desc = _clean(body.get("desc"), 200)
    env = body.get("env") if isinstance(body.get("env"), dict) else {}
    enabled = bool(body.get("enabled", True))

    svc = {
        "name": name,
        "unit": unit,
        "title": title,
        "desc": desc,
        "exec": exec_cmd,
        "workdir": workdir,
        "user": user,
        "restart": restart,
        "env": env,
        "enabled": enabled,
        "created_at": now_str(),
    }
    try:
        with open(unit_path(unit), "w", encoding="utf-8") as f:
            f.write(render_unit(svc))
        os.chmod(unit_path(unit), 0o644)
    except Exception as e:
        return 500, {"ok": False, "error": "写入 unit 文件失败：%s" % e}

    sctl("daemon-reload")
    rc_e, out_e, err_e = (0, "", "")
    if enabled:
        rc_e, out_e, err_e = sctl("enable", unit)
    rc_s, out_s, err_s = sctl("start", unit)
    st = unit_status(unit)
    ctx.state["services"].append(svc)
    ctx.add_history("service.create", "%s (%s)" % (unit, exec_cmd), actor)
    res = {"ok": True, "service": svc, "status": st, "unit_file": unit_path(unit)}
    if rc_s != 0 or st.get("active") != "active":
        res["warning"] = "unit 已写入，但启动未成功：%s" % (err_s or out_s or st.get("sub") or "unknown")
    if rc_e != 0:
        res["enable_warning"] = err_e or out_e
    return 200, res


def action_service(ctx, key, action, actor="ui"):
    rec, kind = find_service(ctx, key)
    if not rec:
        return 404, {"ok": False, "error": "未找到服务：%s" % key}
    unit = rec["unit"]
    mapping = {
        "start": ["start", unit],
        "stop": ["stop", unit],
        "restart": ["restart", unit],
        "enable": ["enable", unit],
        "disable": ["disable", unit],
        "reload": ["daemon-reload"],
    }
    if action not in mapping:
        return 400, {"ok": False, "error": "action 需为 start/stop/restart/enable/disable"}
    rc, out, err = sctl(*mapping[action])
    st = unit_status(unit)
    ctx.add_history("service." + action, unit, actor)
    res = {"ok": rc == 0, "unit": unit, "action": action, "status": st}
    if rc != 0:
        res["error"] = err or out or ("rc=%d" % rc)
    return (200 if rc == 0 else 500), res


def delete_service(ctx, key, actor="ui"):
    rec, kind = find_service(ctx, key)
    if not rec:
        return 404, {"ok": False, "error": "未找到服务：%s" % key}
    if kind == "adopted":
        return 400, {"ok": False, "error": "登记的系统服务请用 /api/adopt/{unit} 取消登记，不会改动系统单元"}
    unit = rec["unit"]
    sctl("stop", unit)
    sctl("disable", unit)
    try:
        if os.path.exists(unit_path(unit)):
            os.unlink(unit_path(unit))
    except Exception as e:
        return 500, {"ok": False, "error": "删除 unit 文件失败：%s" % e}
    sctl("daemon-reload")
    ctx.state["services"] = [s for s in ctx.state["services"] if s["unit"] != unit]
    ctx.add_history("service.delete", unit, actor)
    return 200, {"ok": True, "unit": unit, "removed": True}


def adopt_service(ctx, body, actor="ui"):
    unit = _clean(body.get("unit"), 120)
    if unit and not unit.endswith(".service"):
        unit += ".service"
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9@._:\\-]{0,119}$", unit or ""):
        return 400, {"ok": False, "error": "unit 名称非法"}
    if any(s["unit"] == unit for s in ctx.state["services"]) or any(a["unit"] == unit for a in ctx.state["adopted"]):
        return 409, {"ok": False, "error": "已登记：%s" % unit}
    st = unit_status(unit)
    if not st["exists"]:
        return 404, {"ok": False, "error": "systemd 中不存在该单元：%s" % unit}
    title = _clean(body.get("title"), 80) or unit.replace(".service", "")
    ctx.state["adopted"].append({"unit": unit, "title": title, "desc": _clean(body.get("desc"), 200), "created_at": now_str()})
    ctx.add_history("adopt", unit, actor)
    return 200, {"ok": True, "unit": unit, "title": title, "status": st}


def unadopt_service(ctx, unit, actor="ui"):
    u = unit if unit.endswith(".service") else unit + ".service"
    before = len(ctx.state["adopted"])
    ctx.state["adopted"] = [a for a in ctx.state["adopted"] if a["unit"] != u]
    if len(ctx.state["adopted"]) == before:
        return 404, {"ok": False, "error": "未登记：%s" % u}
    ctx.add_history("unadopt", u, actor)
    return 200, {"ok": True, "unit": u}


def _app_unit_by_key(ctx, key):
    """按应用 name 或 unit 名找到注入应用的 systemd 单元（无单元返回空串）。"""
    k = (key or "").strip()
    if not k:
        return ""
    cand = k if k.endswith(".service") else k + ".service"
    for a in ctx.state.get("apps", []):
        u = a.get("unit") or ""
        if u and (a.get("name") == k or u == cand or u == k):
            return u
    return ""


def service_logs(ctx, key, lines=80):
    rec, kind = find_service(ctx, key)
    unit = rec["unit"] if rec else _app_unit_by_key(ctx, key)
    if not unit:
        return 404, {"ok": False, "error": "未找到服务：%s" % key}
    lines = max(5, min(500, int(lines or 80)))
    rc, out, err = run(["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"], timeout=15)
    text = out if rc == 0 else (out + "\n" + err).strip()
    if len(text) > 30000:
        text = text[-30000:]
    return 200, {"ok": True, "unit": unit, "lines": lines, "log": text or "(暂无日志)"}


def list_adoptable_units(ctx):
    """列出可登记的 systemd 服务单元：排除已登记（服务/登记/应用单元）与 oxctl 自身。"""
    rc, out, err = run(["systemctl", "list-unit-files", "--type=service", "--no-legend", "--no-pager"], timeout=15)
    if rc != 0:
        rc, out, err = run(["systemctl", "list-units", "--type=service", "--all", "--no-legend", "--no-pager"], timeout=15)
    if rc != 0:
        return 200, {"ok": True, "units": [], "error": (err or out or "systemctl 不可用")[-200:]}
    with ctx.lock:
        taken = {s["unit"] for s in ctx.state.get("services", [])}
        taken |= {a["unit"] for a in ctx.state.get("adopted", [])}
        taken |= {a["unit"] for a in ctx.state.get("apps", []) if a.get("unit")}
    taken |= {"oxctl.service"}
    units = []
    for line in (out or "").splitlines():
        s = line.strip()
        if s.startswith("●"):
            s = s[1:].strip()
        parts = s.split()
        if not parts:
            continue
        u = parts[0]
        if not u.endswith(".service") or u in taken:
            continue
        units.append(u)
    units = sorted(set(units))[:400]
    return 200, {"ok": True, "units": units}


# ---------- 遥测 / 更新拦截 ----------
def _strip_hosts_block(text):
    out, skipping = [], False
    for line in text.splitlines():
        s = line.strip()
        if s == MARK_BEGIN:
            skipping = True
            continue
        if s == MARK_END:
            skipping = False
            continue
        if not skipping:
            out.append(line)
    return out


def read_hosts_block():
    try:
        text = open(HOSTS_FILE, "r", encoding="utf-8").read()
    except Exception:
        return []
    res, inside = [], False
    for line in text.splitlines():
        s = line.strip()
        if s == MARK_BEGIN:
            inside = True
            continue
        if s == MARK_END:
            inside = False
            continue
        if inside and s and not s.startswith("#"):
            res.append(s)
    return res


def write_hosts(ctx):
    try:
        cur = open(HOSTS_FILE, "r", encoding="utf-8").read()
    except Exception:
        cur = ""
    base = _strip_hosts_block(cur)
    # 去掉尾部空行后追加新区块
    while base and base[-1].strip() == "":
        base.pop()
    entries = []
    if guard_mode_of(ctx) != "off":
        for g, meta in GUARD_GROUPS.items():
            if ctx.state["guard"].get(g):
                for d in meta["domains"]:
                    entries.append("0.0.0.0 %s" % d)
    new = "\n".join(base) + "\n"
    if entries:
        new += "\n%s\n%s\n%s\n" % (MARK_BEGIN, "\n".join(entries), MARK_END)
    else:
        new += "\n"
    # 备份一次原始 hosts（仅当原文件不含 oxctl 块时）
    bak = os.path.join(ctx.data_dir, "hosts.before-oxctl")
    if not os.path.exists(bak) and MARK_BEGIN not in cur:
        try:
            with open(bak, "w", encoding="utf-8") as f:
                f.write(cur)
        except Exception:
            pass
    tmp = "/etc/.hosts.oxctl.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new)
    os.chmod(tmp, 0o644)
    os.replace(tmp, HOSTS_FILE)
    return entries


def _timer_state(t):
    rc, out, _ = sctl("is-enabled", t)
    rc2, out2, _ = sctl("is-active", t)
    return {"enabled": out.strip() or "unknown", "active": out2.strip() or "unknown"}


def guard_mode_of(ctx):
    """当前拦截模式；旧版 state 没有 mode 字段时按现有开关/hosts 区块迁移为 hosts 或 off。"""
    g = ctx.state.get("guard") or {}
    m = g.get("mode")
    if m in GUARD_MODES:
        return m
    if any(g.get(k) for k in GUARD_GROUPS) or read_hosts_block():
        return "hosts"
    return "off"


def apply_guard(ctx, want=None, actor="ui"):
    guard = ctx.state.setdefault("guard", {})
    if isinstance(want, dict):
        m = str(want.get("mode") or "").strip().lower()
        if m in GUARD_MODES:
            guard["mode"] = m
        for g in GUARD_GROUPS:
            if g in want:
                guard[g] = bool(want[g])
        # 记录拦截前的 timer 原始状态（仅记录一次，直到恢复为空）
        if ctx.state.get("timers_original") is None and guard_mode_of(ctx) != "off" and guard.get("update"):
            ctx.state["timers_original"] = {t: _timer_state(t)["enabled"] for t in APT_TIMERS}
    mode = guard_mode_of(ctx)
    write_hosts(ctx)
    write_firewall_plan(ctx)
    fw = apply_firewall(ctx)
    guard["firewall_error"] = fw.get("error", "")
    # apt 定时器：仅拦截生效（非 off）且开启 update 分组时暂停
    if mode != "off" and guard.get("update"):
        sctl("disable", "--now", *APT_TIMERS)
    else:
        orig = ctx.state.get("timers_original") or {}
        for t in APT_TIMERS:
            if orig.get(t, "enabled") == "enabled":
                sctl("enable", "--now", t)
    # 尝试刷新解析缓存（fnOS 默认无本地缓存，失败忽略）
    run(["resolvectl", "flush-caches"], timeout=5)
    guard["applied_at"] = now_str()
    ctx.save()
    ctx.add_history("guard", json.dumps({"mode": mode, **{k: guard.get(k) for k in GUARD_GROUPS}}, ensure_ascii=False), actor)
    return guard_status(ctx)


def external_conns(limit=12):
    """只读读取 conntrack，汇总非内网目的地连接（用于核对拦截是否生效）。"""
    counts = {}
    try:
        with open("/proc/net/nf_conntrack", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "src=10." not in line and "dst=" not in line:
                    pass
                kv = dict(re.findall(r"(dst|dport)=([^\s]+)", line))
                dst = kv.get("dst", "")
                dport = kv.get("dport", "")
                if not dst or not dport:
                    continue
                if dst.startswith(("10.", "127.", "172.16.", "172.17.", "172.18.", "172.19.", "172.2", "172.30.", "172.31.",
                                   "192.168.", "224.", "239.", "255.", "0.0.0.0", "169.254.")):
                    continue
                key = "%s:%s" % (dst, dport)
                counts[key] = counts.get(key, 0) + 1
    except Exception:
        return []
    items = sorted(counts.items(), key=lambda x: -x[1])[:limit]
    return [{"dst": k.split(":")[0], "port": k.split(":")[1], "conns": v} for k, v in items]


def _nft(args, timeout=10):
    return run(["nft"] + args, timeout=timeout)


def firewall_table_exists():
    rc, out, err = _nft(["list", "table"] + GUARD_FIREWALL_TABLE.split(), timeout=8)
    return rc == 0


def guard_firewall_plan(ctx):
    """按已开启分组生成 nftables 规则文本；firewall 模式实际下发，hosts 模式仅落盘预览。"""
    guard = ctx.state.get("guard") or {}
    body = []
    rules = []
    for key, meta in GUARD_GROUPS.items():
        if not guard.get(key):
            continue
        v4 = meta.get("ips") or []
        v6 = meta.get("ips6") or []
        if v4:
            body.append("    set %s_v4 {\n        type ipv4_addr\n        elements = { %s }\n    }" % (key, ", ".join(v4)))
            rules.append("        ip daddr @%s_v4 counter drop comment \"%s\"" % (key, key))
        if v6:
            body.append("    set %s_v6 {\n        type ipv6_addr\n        elements = { %s }\n    }" % (key, ", ".join(v6)))
            rules.append("        ip6 daddr @%s_v6 counter drop comment \"%s\"" % (key, key))
    if rules:
        body.append("    chain output {\n        type filter hook output priority 0; policy accept;\n%s\n    }" % "\n".join(rules))
        script = "table %s {\n%s\n}\n" % (GUARD_FIREWALL_TABLE, "\n".join(body))
    else:
        script = ""
    mode = guard_mode_of(ctx)
    return {
        "engine": "nftables",
        "table": GUARD_FIREWALL_TABLE,
        "mode_active": mode == "firewall",
        "applied": (mode == "firewall" and bool(script) and firewall_table_exists()),
        "plan_file": os.path.join(ctx.data_dir, "guard-firewall.nft"),
        "script": script,
        "error": guard.get("firewall_error", ""),
    }


def write_firewall_plan(ctx):
    """把当前启用分组的 nftables 规则写到数据目录（firewall 模式下再经 nft -f 下发）。"""
    try:
        plan = guard_firewall_plan(ctx)
        with open(plan["plan_file"], "w", encoding="utf-8") as f:
            f.write(plan["script"])
    except Exception:
        pass


def apply_firewall(ctx):
    """按当前模式下发/清理 oxctl_guard 表：仅 firewall 模式加载规则，其余模式删除该表。"""
    mode = guard_mode_of(ctx)
    plan = guard_firewall_plan(ctx)
    _nft(["delete", "table"] + GUARD_FIREWALL_TABLE.split(), timeout=8)
    if mode != "firewall" or not plan["script"]:
        return {"applied": False, "error": ""}
    rc, out, err = _nft(["-f", plan["plan_file"]], timeout=10)
    if rc != 0:
        return {"applied": False, "error": (err or out or ("nft rc=%d" % rc)).strip()[-300:]}
    return {"applied": firewall_table_exists(), "error": ""}


def guard_status(ctx):
    g = ctx.state["guard"]
    timers = {}
    for t in APT_TIMERS:
        timers[t] = _timer_state(t)
    mode = guard_mode_of(ctx)
    return {
        "mode": mode,
        "modes": [{"key": m, "label": GUARD_MODE_LABELS[m]} for m in GUARD_MODES],
        "enabled": {k: bool(g.get(k)) for k in GUARD_GROUPS},
        "groups": GUARD_GROUPS,
        "hosts_file": HOSTS_FILE,
        "hosts_block": read_hosts_block(),
        "hosts_backup": os.path.join(ctx.data_dir, "hosts.before-oxctl"),
        "firewall": guard_firewall_plan(ctx),
        "timers": timers,
        "external_conns": external_conns(),
        "applied_at": g.get("applied_at", ""),
    }


def system_info(ctx):
    try:
        u = os.uname()
        host, kern, arch = u.nodename, u.release, u.machine
    except Exception:
        host, kern, arch = "", "", ""
    try:
        up = float(open("/proc/uptime").read().split()[0])
    except Exception:
        up = 0
    trim_v = ""
    try:
        trim_v = open("/usr/trim/etc/version").read().strip()
    except Exception:
        pass
    os_pretty = ""
    try:
        for line in open("/etc/os-release", "r", encoding="utf-8", errors="replace"):
            if line.startswith("PRETTY_NAME="):
                os_pretty = line.split("=", 1)[1].strip().strip('"')
                break
    except Exception:
        pass
    return {
        "hostname": host,
        "kernel": kern,
        "arch": arch,
        "os": os_pretty,
        "trim_version": trim_v,
        "uptime_sec": int(up),
        "time": now_str(),
    }



# ---------- 仪表板统计（只读计数；外部查询结果短缓存） ----------
_STATS_CACHE = {}
_STATS_TTL = 5.0


def _stats_cached(key, fn):
    now = time.time()
    exp = _STATS_CACHE.get("_exp", 0.0)
    if now >= exp:
        _STATS_CACHE.clear()
        _STATS_CACHE["_exp"] = now + _STATS_TTL
    if key not in _STATS_CACHE:
        try:
            _STATS_CACHE[key] = fn()
        except Exception:
            _STATS_CACHE[key] = None
    return _STATS_CACHE[key]


def _count_systemd_services():
    rc, out, _err = run(["systemctl", "list-units", "--type=service", "--all", "--plain", "--no-legend", "--no-pager"], timeout=8)
    if rc != 0:
        return None
    return sum(1 for ln in out.splitlines() if ln.split() and ln.split()[0].endswith(".service"))


def _count_docker_compose():
    if not shutil.which("docker"):
        return 0
    rc, out, _err = run(["docker", "compose", "ls", "-a", "--format", "json"], timeout=8)
    if rc != 0:
        return 0
    try:
        data = json.loads(out) if out.strip() else []
    except Exception:
        return 0
    return len(data) if isinstance(data, list) else 0


def _count_native_apps():
    names = set()
    ok = False
    rc, out, _err = run_psql("select app_name from entry where source='built-in'", ENTRY_DB)
    if rc == 0:
        ok = True
        names.update(x.strip() for x in out.splitlines() if x.strip())
    rc, out, _err = run_psql("select app_name from app where source='official'", APP_DB)
    if rc == 0:
        ok = True
        names.update(x.strip() for x in out.splitlines() if x.strip())
    return len(names) if ok else None


def system_stats(ctx):
    apps = ctx.state.get("apps") or []
    return {
        "systemd_services": _stats_cached("systemd_services", _count_systemd_services),
        "oxctl_managed": len(ctx.state.get("services") or []) + len(ctx.state.get("adopted") or [])
                         + sum(1 for a in apps if a.get("own_unit")),
        "docker_compose": _stats_cached("docker_compose", _count_docker_compose),
        "native_apps": _stats_cached("native_apps", _count_native_apps),
    }


# ---------- 三方应用注入（直写 appcenter 库，由 trim_sac 自动同步桌面入口；路由反向代理，不走 fpk） ----------
def _sqlq(v):
    return "'" + str("" if v is None else v).replace("'", "''") + "'"


def run_psql(sql, db=ENTRY_DB):
    """以 postgres 用户执行 SQL（stdin 传入，避免转义问题）。"""
    cmd = ["su", "-s", "/bin/bash", "postgres", "-c", "psql -v ON_ERROR_STOP=1 -q -At -d %s -f -" % db]
    try:
        p = subprocess.run(cmd, input=sql.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        return p.returncode, p.stdout.decode("utf-8", "replace").strip(), p.stderr.decode("utf-8", "replace").strip()
    except Exception as e:
        return 1, "", str(e)


def _psql_at(sql, db=APP_DB):
    """执行 SQL 并返回首行（strip）；失败返回 ("", err)。"""
    rc, out, err = run_psql(sql, db)
    if rc != 0:
        return "", (err or out or "psql failed")
    return (out.splitlines() or [""])[0].strip(), ""


APP_SERVICE_CONTROL = ('{"show":0,"showRoute":1,"auth":1,"port":2,"path":2,"fullUrl":2,'
                       '"accessPerm":"readonly","portPerm":"","pathPerm":"","fullUrlPerm":""}')


def _appcenter_register(name, title, desc, route, icon="ui/images/icon_{0}.png",
                        app_path="/var/apps/oxctl", micro_app=True, service_name=None,
                        version=None, status="running"):
    """把应用写进 appcenter 库（app / app_service / app_open / app_shortcut）。

    fnOS 桌面入口 trim_sac.entry 由 trim_sac 服务从 appcenter 库自动同步生成：
    入口的 uri（protocol/host/port/path）来自 app_service.url，图标来自 app_service.icon
    （相对 app.path 的 ui/images/icon_{0}.png，即 /var/apps/<app>/target/ui/images/，
    由 _provision_app 落盘）。因此按官方应用的数据布局写入 appcenter 四张表并同步落盘，
    桌面端刷新后即出现应用并按 iframe 微应用方式内嵌打开。
    返回 (rc, err, app_id)。
    """
    name = (name or "").strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", name):
        return 1, "应用名非法：%s" % name, ""
    svc_name = service_name or (name + ".Application")
    q = _sqlq
    micro = "true" if micro_app else "false"
    route = route if route.startswith("/") else "/" + route
    if not route.endswith("/"):
        route = route + "/"

    # 1) app
    i18n = json.dumps({"zh-CN": {
        "Maintainer": "local", "Distributor": "local", "MaintainerUrl": "", "DistributorUrl": "",
        "Desc": desc, "ChangeLog": "", "DisplayName": title, "BackupGuide": "",
    }}, ensure_ascii=False)
    version = str(version or APP_VERSION)
    st = status if status in ("running", "stopped") else "running"
    app_id, err = _psql_at("SELECT id FROM app WHERE app_name=%s ORDER BY id LIMIT 1;" % q(name))
    if err:
        return 1, "查询 appcenter.app 失败：%s" % err, ""
    if app_id:
        # install_volume_id/data_volume_id 必须写成卷 ID（1 = /vol1），留空会让
        # appcenter-cli start 报 APP_START_FAILED_INSTALL_VOLUME_NOT_FOUND（code 11012）
        sql = """
UPDATE app SET name=%(title)s, version=%(ver)s, version_id='0', source='thirdparty', status=%(status)s,
    install_volume_id=1, data_share_volume_id=0, data_volume_id=1,
    manual_install=true, is_stop=true, is_uninstall=true, is_non_manual_stop=false,
    micro_app=%(micro)s, native_app=false, path=%(path)s, install_type='volume',
    i18n_matadata=%(i18n)s, updated_at=now()
WHERE id=%(id)s;
""" % {"title": q(title), "ver": q(version), "status": q(st), "micro": micro, "path": q(app_path),
       "i18n": q(i18n), "id": app_id}
        rc, out, err = run_psql(sql, APP_DB)
        if rc != 0:
            return 1, "更新 appcenter.app 失败：%s" % (err or out), ""
    else:
        sql = """
INSERT INTO app (
    app_name, name, version, version_id, maintainer, distributor, download_count, install_type, path,
    install_volume_id, data_share_volume_id, data_volume_id,
    manual_install, is_stop, is_uninstall, is_beta, is_docker, min_size, source, status,
    is_non_manual_stop, is_systemd_uint, disable_authorization_path, features, micro_app,
    native_app, support_backup, backup_check_storage, platform, file_types, is_power_off_stop,
    i18n_matadata, created_at, updated_at, appmeta_disabled, signature_trusted
) VALUES (
    %(name)s, %(title)s, %(ver)s, '0', 'local', 'local', 0, 'volume', %(path)s,
    1, 0, 1,
    true, true, true, false, false, 0, 'thirdparty', %(status)s,
    false, false, false, NULL, %(micro)s,
    false, false, false, 'x86', '{}', 0,
    %(i18n)s, now(), now(), 0, false
) RETURNING id;
""" % {"name": q(name), "title": q(title), "ver": q(version), "status": q(st), "path": q(app_path),
       "micro": micro, "i18n": q(i18n)}
        app_id, err = _psql_at(sql)
        if err or not app_id:
            return 1, "写入 appcenter.app 失败：%s" % (err or "no id"), ""
    if not app_id.isdigit():
        return 1, "appcenter.app 返回异常 id：%s" % app_id, ""

    # 2) app_service
    svc_id, err = _psql_at("SELECT id FROM app_service WHERE app_id=%s AND service_name=%s ORDER BY id LIMIT 1;" % (app_id, q(svc_name)))
    if err:
        return 1, "查询 appcenter.app_service 失败：%s" % err, app_id
    svc_url = "http://${host}" + route
    if svc_id:
        sql = """
UPDATE app_service SET title=%(title)s, "desc"=%(desc)s, icon=%(icon)s, type='iframe',
    url=%(url)s, default_url=%(url)s, is_admin=%(admin)s, control=%(control)s, full_url='',
    no_display=false, gateway_socket='', gateway_prefix='', updated_at=now()
WHERE id=%(id)s;
""" % {"title": q(title), "desc": q(desc), "icon": q(icon), "url": q(svc_url),
       "admin": "true" if name == "oxctl" else "false", "control": q(APP_SERVICE_CONTROL), "id": svc_id}
        rc, out, err = run_psql(sql, APP_DB)
        if rc != 0:
            return 1, "更新 appcenter.app_service 失败：%s" % (err or out), app_id
    else:
        sql = """
INSERT INTO app_service (
    app_id, service_name, title, "desc", icon, type, url, default_url, is_admin, control,
    full_url, no_display, gateway_socket, gateway_prefix, feature, file_types, i18n_matadata,
    created_at, updated_at
) VALUES (
    %(app_id)s, %(svc)s, %(title)s, %(desc)s, %(icon)s, 'iframe', %(url)s, %(url)s, %(admin)s, %(control)s,
    '', false, '', '', '{}', '[]', '',
    now(), now()
) RETURNING id;
""" % {"app_id": app_id, "svc": q(svc_name), "title": q(title), "desc": q(desc), "icon": q(icon),
       "url": q(svc_url), "admin": "true" if name == "oxctl" else "false", "control": q(APP_SERVICE_CONTROL)}
        svc_id, err = _psql_at(sql)
        if err or not svc_id:
            return 1, "写入 appcenter.app_service 失败：%s" % (err or "no id"), app_id

    # 3) app_open
    open_id, err = _psql_at("SELECT id FROM app_open WHERE app_id=%s ORDER BY id LIMIT 1;" % app_id)
    if err:
        return 1, "查询 appcenter.app_open 失败：%s" % err, app_id
    if open_id:
        sql = "UPDATE app_open SET open_type='iframe', content=%s WHERE id=%s;" % (q(svc_name), open_id)
    else:
        sql = "INSERT INTO app_open (app_id, open_type, content) VALUES (%s, 'iframe', %s);" % (app_id, q(svc_name))
    rc, out, err = run_psql(sql, APP_DB)
    if rc != 0:
        return 1, "写入 appcenter.app_open 失败：%s" % (err or out), app_id

    # 4) app_shortcut（桌面快捷方式，若已存在则不重复写）
    if svc_id and svc_id.isdigit():
        has_sc = _psql_at("SELECT id FROM app_shortcut WHERE app_id=%s AND service_id=%s AND type='desktop' LIMIT 1;" % (app_id, svc_id))[0]
        if not has_sc:
            rc, out, err = run_psql(
                "INSERT INTO app_shortcut (app_id, service_id, type, created_at, updated_at) VALUES (%s, %s, 'desktop', now(), now());" % (app_id, svc_id),
                APP_DB)
            if rc != 0:
                return 1, "写入 appcenter.app_shortcut 失败：%s" % (err or out), app_id
    # 5) app_user_group：appcenter 的 class=check 按 app_id 读取应用用户/组，
    #    缺失会空指针 panic，每 30s 上报 APP_CRASH -> app.stopped，
    #    桌面收到 app.stopped 会关闭已打开的任务窗口（表现为打开几秒自动退出）。
    rc, err = _appcenter_ensure_user_group(name, app_id)
    if rc != 0:
        return 1, "登记 appcenter.app_user_group 失败：%s" % err, app_id
    return 0, "", app_id


def _appcenter_ensure_user_group(name, app_id):
    """确保应用有系统用户/组，并在 appcenter.app_user_group 按 app_id 登记 uid/gid。"""
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", name):
        return 1, "应用名非法：%s" % name
    if not str(app_id).isdigit():
        return 1, "app_id 非法：%s" % app_id

    def _getent(kind, key):
        try:
            out = subprocess.check_output(["getent", kind, key], text=True, stderr=subprocess.DEVNULL).strip()
            parts = out.split(":")
            return parts[2] if len(parts) > 2 else ""
        except Exception:
            return ""

    def _run(cmd):
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        except Exception:
            pass

    gid = _getent("group", name)
    if not gid:
        _run(["groupadd", name])
        gid = _getent("group", name)
    uid = _getent("passwd", name)
    if not uid:
        cmd = ["useradd", "-M", "-s", "/usr/sbin/nologin"]
        appusers = _getent("group", "AppUsers")
        if appusers:
            cmd += ["-g", appusers]
        cmd.append(name)
        _run(cmd)
        uid = _getent("passwd", name)
    if uid and gid:
        _run(["usermod", "-aG", name, name])
        for d in ("@appconf", "@apphome", "@appmeta", "@appcenter", "@apptemp", "@appdata"):
            _run(["setfacl", "-m", "u:%s:rwx" % name, "%s/%s/%s" % (APP_VOL, d, name)])

    sql = "DELETE FROM app_user_group WHERE app_id=%s;" % app_id
    if uid and gid:
        sql += ("INSERT INTO app_user_group (app_id, user_group_id, type, created_at) VALUES "
                "(%s, %s, 'appuser', now()), (%s, %s, 'appgroup', now());" % (app_id, uid, app_id, gid))
    rc, out, err = run_psql(sql, APP_DB)
    return rc, err or out


def _appcenter_delete(name, service_name=None):
    svc_name = service_name or (name + ".Application")
    q = _sqlq
    sql = """
DELETE FROM app_shortcut WHERE app_id IN (SELECT id FROM app WHERE app_name=%(n)s)
   AND service_id IN (SELECT s.id FROM app_service s JOIN app a ON a.id=s.app_id WHERE a.app_name=%(n)s AND s.service_name=%(s)s);
DELETE FROM app_open WHERE app_id IN (SELECT id FROM app WHERE app_name=%(n)s);
DELETE FROM app_service WHERE app_id IN (SELECT id FROM app WHERE app_name=%(n)s) AND service_name=%(s)s;
DELETE FROM app_user_group WHERE app_id IN (SELECT id FROM app WHERE app_name=%(n)s);
DELETE FROM app WHERE app_name=%(n)s;
""" % {"n": q(name), "s": q(svc_name)}
    rc, out, err = run_psql(sql, APP_DB)
    if rc != 0:
        return rc, err or out
    # trim_sac.entry 跨库，单独清理（应用中心同步行 + 历史手工注入行）
    run_psql("DELETE FROM entry WHERE app_name=%s AND source IN ('trim.app-center','oxctl','oxctl-app');" % q(name), ENTRY_DB)
    return 0, ""


APP_STORE_ROOT = "/var/apps"
APP_UI_ROOT = "/var/apps_ui"
APP_VOL = "/vol1"
APP_SELF_ICON = "/usr/local/oxctl/www/icon.png"
APP_LIFECYCLE = ("install_init", "install_callback", "uninstall_init", "uninstall_callback",
                 "upgrade_init", "upgrade_callback", "config_init", "config_callback")


def _write_text(path, content, mode=0o644):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _is_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _main_script(unit=None, docker_ctl=None):
    """appcenter 的 cmd/main：有受管 systemd 单元则委托 systemctl；
    docker 应用委托 compose 生命周期脚本（oxctl-ctl.sh）；否则空实现。"""
    if docker_ctl:
        body = """#!/bin/bash
# oxctl generated lifecycle bridge -> docker compose (%s)
CTL=%s
case "$1" in
  start|stop|restart|status) exec "$CTL" "$1" ;;
  *) exit 0 ;;
esac
""" % (docker_ctl, shlex.quote(docker_ctl))
    elif unit:
        body = """#!/bin/bash
# oxctl generated lifecycle bridge -> systemd unit %s
UNIT=%s
case "$1" in
  start)   systemctl start "$UNIT" ;;
  stop)    systemctl stop "$UNIT" ;;
  restart) systemctl restart "$UNIT" ;;
  status)  systemctl is-active --quiet "$UNIT"; exit $? ;;
  *)       exit 0 ;;
esac
""" % (unit, unit)
    else:
        body = """#!/bin/bash
# oxctl generated lifecycle stub (no managed systemd unit)
exit 0
"""
    return body


def _entry_config(name, title, desc, route, service_name):
    """target/ui/config：桌面入口声明（写法与官方微应用 trim.vm 一致：同主机 iframe + nginx 路由）。"""
    obj = {".url": {service_name: {
        "title": title,
        "desc": desc,
        "icon": "images/icon_{0}.png",
        "type": "iframe",
        "protocol": "http",
        "url": route,
        "allUsers": True,
        "control": {"auth": 1, "port": 2, "path": 2, "fullUrl": 2},
    }}}
    return json.dumps(obj, ensure_ascii=False, indent=4) + "\n"


def _dockermgr_conf_path():
    return os.environ.get("OXCTL_DOCKERMGR_CONF", DOCKERMGR_CONF)


def _dockermgr_load(path):
    """读取 fnOS dockermgr.conf；文件不存在返回 None。"""
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("dockermgr.conf 不是 JSON 对象")
    if not isinstance(data.get("projects"), list):
        data["projects"] = []
    return data


def _dockermgr_save(path, data):
    tmp = path + ".oxctl-new"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    try:
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
    except OSError:
        pass
    os.replace(tmp, path)


def _dockermgr_restart():
    """dockermgr 内存缓存了 projects，改完 conf 必须重启服务才会在 Docker UI 生效。"""
    rc, out, err = sctl("restart", "dockermgr.service")
    if rc == 0:
        return True, ""
    return False, (err or out or ("systemctl rc=%d" % rc))[:300]


def _dockermgr_save_and_restart(path, data):
    _dockermgr_save(path, data)
    return _dockermgr_restart()


def _pick_docker_project(name, folder, config_file):
    """给模板选一个 dockermgr 合法的 Compose 项目名（冲突时追加 -oxctl 后缀）。"""
    base = name if re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", name or "") else "oxctl-app"
    try:
        data = _dockermgr_load(_dockermgr_conf_path())
    except Exception:
        data = None
    projects = [p for p in ((data or {}).get("projects") or []) if isinstance(p, dict)]
    for p in projects:
        if p.get("folder") == folder and p.get("config_file") == config_file and p.get("name"):
            return p["name"]
    used = set(p.get("name") for p in projects if p.get("name"))
    cand, i = base, 0
    while cand in used:
        i += 1
        suf = "-oxctl" if i == 1 else "-oxctl%d" % i
        cand = base[:32 - len(suf)] + suf
    return cand


def dockermgr_register_project(folder, config_file, name):
    """把 compose 项目登记进 fnOS Docker 的 Compose 列表。

    返回 (ok, changed, msg)：ok=False 表示未登记（非 fnOS / 无 dockermgr.conf / 失败），
    调用方应把 msg 作为告警而非安装失败。
    """
    path = _dockermgr_conf_path()
    if not os.path.isfile(path):
        return False, False, "未找到 %s（非 fnOS 或未安装 Docker）" % path
    folder = os.path.abspath(folder)
    config_file = config_file or "docker-compose.yml"
    try:
        data = _dockermgr_load(path)
        if data is None:
            return False, False, "未找到 %s" % path
        projects = data["projects"]
        entry, changed = None, False
        for p in projects:
            if isinstance(p, dict) and p.get("name") == name:
                entry = p
                break
        if entry is None:
            entry = {
                "config_file": config_file,
                "created": int(time.time() * 1000),
                "folder": folder,
                "name": name,
                "source": 1,
            }
            projects.append(entry)
            changed = True
        else:
            for k, v in (("folder", folder), ("config_file", config_file)):
                if entry.get(k) != v:
                    entry[k] = v
                    changed = True
            if "created" not in entry:
                entry["created"] = int(time.time() * 1000)
                changed = True
            if "source" not in entry:
                entry["source"] = 1
                changed = True
        if not changed:
            return True, False, ""
        _dockermgr_save(path, data)
        ok, msg = _dockermgr_restart()
        if not ok:
            return False, True, "已写入 dockermgr.conf，但重启 dockermgr 失败：%s" % msg
        return True, True, ""
    except Exception as e:  # noqa
        return False, False, str(e)


def dockermgr_unregister_project(name, folder=None):
    """从 fnOS Docker Compose 列表移除项目；返回 (ok, changed, msg)。"""
    path = _dockermgr_conf_path()
    if not os.path.isfile(path) or not name:
        return True, False, ""
    try:
        data = _dockermgr_load(path)
        if data is None:
            return True, False, ""
        before = len(data["projects"])
        data["projects"] = [
            p for p in data["projects"]
            if not (isinstance(p, dict) and p.get("name") == name and (folder is None or p.get("folder") == folder))
        ]
        if len(data["projects"]) == before:
            return True, False, ""
        _dockermgr_save(path, data)
        ok, msg = _dockermgr_restart()
        if not ok:
            return False, True, "已从 dockermgr.conf 移除，但重启 dockermgr 失败：%s" % msg
        return True, True, ""
    except Exception as e:  # noqa
        return False, False, str(e)


def _docker_ctl_script(project, cpath, dc):
    """docker 应用的生命周期脚本（appcenter cmd/main 与 oxctl action_app 共用）。"""
    docker = shutil.which("docker") or "docker"
    dc_arr = " ".join(shlex.quote(x) for x in dc)
    return """#!/bin/bash
# oxctl generated docker compose lifecycle bridge
PROJECT=%s
FILE=%s
DOCKER=%s
DC=(%s)
running() {
  "$DOCKER" ps -q --filter "label=com.docker.compose.project=$PROJECT" --filter "status=running" 2>/dev/null | grep -q .
}
case "$1" in
  start)   exec "${DC[@]}" -p "$PROJECT" -f "$FILE" up -d --remove-orphans ;;
  stop)    exec "${DC[@]}" -p "$PROJECT" -f "$FILE" stop ;;
  restart) "${DC[@]}" -p "$PROJECT" -f "$FILE" stop >/dev/null 2>&1 || true
           exec "${DC[@]}" -p "$PROJECT" -f "$FILE" up -d --remove-orphans ;;
  status)  running ;;
  *) echo "usage: $0 start|stop|restart|status" >&2; exit 2 ;;
esac
""" % (shlex.quote(project), shlex.quote(cpath), shlex.quote(docker), dc_arr)


def _docker_ctl_path(docker):
    return os.path.join(docker.get("folder") or "", "oxctl-ctl.sh")


def _docker_status(docker):
    """docker 应用状态（按 compose 项目标签统计容器），字段与 unit_status 保持一致。"""
    empty = {"exists": False, "load": "", "active": "", "sub": "", "enabled": "", "pid": "", "restarts": 0, "since": "", "exit_code": ""}
    if not isinstance(docker, dict) or not docker.get("project"):
        return empty
    folder = docker.get("folder") or ""
    cfile = docker.get("config_file") or "docker-compose.yml"
    exists = bool(folder) and os.path.isdir(folder)
    st = dict(empty)
    st["exists"] = exists
    st["load"] = "loaded" if exists else ""
    if not exists:
        return st
    d = shutil.which("docker") or "docker"
    rc, out, _err = run([d, "ps", "-a", "--filter", "label=com.docker.compose.project=%s" % docker["project"],
                         "--format", "{{.State}}"], timeout=10)
    states = [s.strip().lower() for s in (out or "").splitlines() if s.strip()] if rc == 0 else []
    running = sum(1 for s in states if s == "running")
    if states:
        if running == len(states):
            st["active"], st["sub"] = "active", "running"
        elif running > 0:
            st["active"], st["sub"] = "active", "running %d/%d" % (running, len(states))
        else:
            st["active"], st["sub"] = "inactive", "exited"
    else:
        st["active"], st["sub"] = "inactive", "stopped"
    return st


APPCENTER_CLI = "/usr/trim/bin/appcenter-cli"


def _appcenter_cli_path():
    if os.path.isfile(APPCENTER_CLI):
        return APPCENTER_CLI
    return shutil.which("appcenter-cli") or ""


def _appcenter_cli_call(args, timeout=300):
    """调用飞牛 appcenter-cli；返回 (rc, out, err)。[Error] 前缀也视为失败（其退出码常为 0）。"""
    cli = _appcenter_cli_path()
    if not cli:
        return 127, "", "appcenter-cli 不存在"
    rc, out, err = run([cli] + list(args), timeout=timeout)
    if rc == 0 and "[Error]" in ((out or "") + (err or "")):
        rc = 1
    return rc, out, err


def appcenter_cli_status(name):
    """appcenter 库里的应用状态（running / stopped / start / noinstall ...）；不可用时返回空串。"""
    cli = _appcenter_cli_path()
    if not cli:
        return ""
    rc, out, err = run([cli, "status", name], timeout=20)
    if rc != 0:
        return ""
    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    return lines[-1].lower() if lines else ""


def _docker_ctl_call(docker, action, timeout=300):
    ctl = _docker_ctl_path(docker or {})
    if not ctl or not os.path.isfile(ctl):
        return 500, "", "生命周期脚本缺失：%s" % ctl
    return run(["/bin/bash", ctl, action], timeout=timeout)


def _docker_app_action(name, docker, action):
    """docker 应用启停：优先 appcenter-cli 维护 fnOS 应用状态与桌面入口，不可用时回退 oxctl-ctl.sh。

    直接跑 compose 不经过 appcenter 时，appcenter.app.status 与桌面入口 trim_sac.entry.state
    不会同步（例如停止后 entry 仍为 running，桌面仍显示图标；或 appcenter 把退出当崩溃标成
    status='start' 后桌面图标消失且启动容器也不会自动恢复）。
    """
    if _appcenter_cli_path():
        if action == "start":
            ac = appcenter_cli_status(name)
            if ac == "running":
                # appcenter 记录已运行（可能只是容器被外部停掉），appcenter-cli 会直接说 already started
                return _docker_ctl_call(docker, "start")
            rc, out, err = _appcenter_cli_call(["start", name], timeout=300)
            if rc == 0 and _docker_status(docker).get("active") != "active":
                return _docker_ctl_call(docker, "start")
            return rc, out, err
        if action == "stop":
            rc, out, err = _appcenter_cli_call(["stop", name], timeout=300)
            if rc == 0 and _docker_status(docker).get("active") == "active":
                return _docker_ctl_call(docker, "stop")
            return rc, out, err
        if action == "restart":
            _appcenter_cli_call(["stop", name], timeout=300)
            rc, out, err = _appcenter_cli_call(["start", name], timeout=300)
            if rc == 0 and _docker_status(docker).get("active") != "active":
                return _docker_ctl_call(docker, "start")
            return rc, out, err
    return _docker_ctl_call(docker, action)


def _unit_app_action(name, unit, action):
    """systemd 单元应用启停：优先 appcenter-cli（同步 appcenter 状态与桌面入口 trim_sac.entry），
    不可用或失败时回退直接 systemctl。"""
    if _appcenter_cli_path() and action in ("start", "stop", "restart"):
        if action == "start":
            if appcenter_cli_status(name) == "running":
                # appcenter 记录已运行（可能只是 unit 被外部停掉），appcenter-cli 会直接说 already started
                return sctl("start", unit)
            rc, out, err = _appcenter_cli_call(["start", name], timeout=180)
            if rc != 0:
                return sctl("start", unit)
            return rc, out, err
        if action == "stop":
            rc, out, err = _appcenter_cli_call(["stop", name], timeout=180)
            if rc != 0:
                return sctl("stop", unit)
            return rc, out, err
        _appcenter_cli_call(["stop", name], timeout=180)
        rc, out, err = _appcenter_cli_call(["start", name], timeout=180)
        if rc != 0:
            return sctl("restart", unit)
        return rc, out, err
    return sctl(action, unit)


def _provision_app(name, title, desc, route, unit=None, service_name=None,
                   icon_src=None, icon_small_src=None, version=APP_VERSION, docker_ctl=None):
    """按 appcenter 安装后的真实布局落盘（等价于 fnpack + appcenter-cli install-local 的产物）。

    关键点（实测）：appcenter 启停应用时会读取 /var/apps_ui/<app> -> /var/apps/<app>/target/ui
    下的 ui/config 来构造环境，缺失或没有 config 会直接 nil pointer panic（code 10000），
    应用被标记为 stopped 且桌面图标消失。这里完整落盘：
      /var/apps/<name>/{cmd, config, manifest, ICON*.PNG, wizard, etc/home/meta/target/tmp/var}
      /var/apps_ui/<name> -> /var/apps/<name>/target/ui
      /vol1/@appcenter/<name>/{ui/config, ui/images/icon_{64,256}.png, config, ICON*.PNG}
      /vol1/@app{conf,home,meta,temp,data}/<name>
    返回 (rc, err)。
    """
    try:
        name = (name or "").strip()
        svc_name = service_name or (name + ".Application")
        route = route if route.startswith("/") else "/" + route
        appdir = os.path.join(APP_STORE_ROOT, name)
        vol = APP_VOL
        appcenter_dir = os.path.join(vol, "@appcenter", name)
        conf_dir = os.path.join(vol, "@appconf", name)
        home_dir = os.path.join(vol, "@apphome", name)
        meta_dir = os.path.join(vol, "@appmeta", name)
        temp_dir = os.path.join(vol, "@apptemp", name)
        data_dir = os.path.join(vol, "@appdata", name)

        os.makedirs(appdir, exist_ok=True)
        os.chmod(appdir, 0o755)
        for d in (appcenter_dir, conf_dir, home_dir, meta_dir, temp_dir, data_dir):
            os.makedirs(d, exist_ok=True)
        for sub in ("cmd", "config", "wizard"):
            os.makedirs(os.path.join(appdir, sub), exist_ok=True)

        # 生命周期目录软链（与 /var/apps/trim.vm 一致）
        for link, target in (("etc", conf_dir), ("home", home_dir), ("meta", meta_dir),
                             ("target", appcenter_dir), ("tmp", temp_dir), ("var", data_dir)):
            p = os.path.join(appdir, link)
            if not os.path.lexists(p):
                os.symlink(target, p)

        # manifest（字段与 appcenter-cli install-local 生成的一致）
        manifest = """appname               = %s
version               = %s
display_name          = %s
desc                  = %s
platform              = x86
source                = thirdparty
maintainer            = local
distributor           = local
desktop_uidir         = ui
desktop_applaunchname = %s
checksum              = %s
""" % (name, version, title, desc.replace("\n", " "), svc_name,
       __import__("hashlib").md5(("%s@%s" % (name, version)).encode("utf-8")).hexdigest())
        _write_text(os.path.join(appdir, "manifest"), manifest)

        # cmd/main + 其余生命周期脚本
        _write_text(os.path.join(appdir, "cmd", "main"), _main_script(unit, docker_ctl), 0o755)
        for s in APP_LIFECYCLE:
            _write_text(os.path.join(appdir, "cmd", s), "#!/bin/bash\nexit 0\n", 0o755)

        # config/privilege + config/resource（root 身份运行）
        priv = '{\n    "defaults": {\n        "run-as": "root"\n    }\n}\n'
        res = "{}\n"
        _write_text(os.path.join(appdir, "config", "privilege"), priv)
        _write_text(os.path.join(appdir, "config", "resource"), res)
        _write_text(os.path.join(appcenter_dir, "config", "privilege"), priv)
        _write_text(os.path.join(appcenter_dir, "config", "resource"), res)

        # 图标：包图标 + 桌面入口图标（ICON.PNG / icon_64 用 64px，ICON_256.PNG / icon_256 用 256px）
        def _read_icon(path):
            if path and os.path.isfile(path):
                try:
                    with open(path, "rb") as f:
                        return f.read()
                except OSError:
                    return None
            return None
        icon_big = _read_icon(icon_src) or _read_icon(APP_SELF_ICON)
        icon_small = _read_icon(icon_small_src) or icon_big
        if icon_big is not None:
            for p in (os.path.join(appdir, "ICON.PNG"), os.path.join(appcenter_dir, "ICON.PNG")):
                with open(p, "wb") as f:
                    f.write(icon_small)
            for p in (os.path.join(appdir, "ICON_256.PNG"), os.path.join(appcenter_dir, "ICON_256.PNG")):
                with open(p, "wb") as f:
                    f.write(icon_big)
            imgdir = os.path.join(appcenter_dir, "ui", "images")
            os.makedirs(imgdir, exist_ok=True)
            with open(os.path.join(imgdir, "icon_64.png"), "wb") as f:
                f.write(icon_small)
            with open(os.path.join(imgdir, "icon_256.png"), "wb") as f:
                f.write(icon_big)

        # target/ui/config（桌面入口声明）
        _write_text(os.path.join(appcenter_dir, "ui", "config"),
                    _entry_config(name, title, desc, route, svc_name))

        # /var/apps_ui/<name> 软链（appcenter 启停时必需）
        os.makedirs(APP_UI_ROOT, exist_ok=True)
        ui_link = os.path.join(APP_UI_ROOT, name)
        want = os.path.join(appdir, "target", "ui")
        if os.path.islink(ui_link):
            if os.readlink(ui_link) != want:
                os.unlink(ui_link)
                os.symlink(want, ui_link)
        elif not os.path.exists(ui_link):
            os.symlink(want, ui_link)

        # /var/log/apps/<name>.log（官方安装会建空日志）
        try:
            os.makedirs("/var/log/apps", exist_ok=True)
            lp = os.path.join("/var/log/apps", name + ".log")
            if not os.path.exists(lp):
                open(lp, "a").close()
        except OSError:
            pass
        return 0, ""
    except Exception as e:
        return 1, "写入 appcenter 应用目录失败：%s" % e


def _deprovision_app(name, keep_data=False):
    """删除 _provision_app 落盘的文件（卸载时调用）。"""
    try:
        link = os.path.join(APP_UI_ROOT, name)
        if os.path.islink(link):
            os.unlink(link)
        appdir = os.path.join(APP_STORE_ROOT, name)
        if os.path.isdir(appdir):
            import shutil
            shutil.rmtree(appdir, ignore_errors=True)
        vol_dirs = [os.path.join(APP_VOL, d, name) for d in
                    ("@appcenter", "@appconf", "@apphome", "@appmeta", "@apptemp")]
        if not keep_data:
            vol_dirs.append(os.path.join(APP_VOL, "@appdata", name))
        for d in vol_dirs:
            if os.path.isdir(d) and not os.path.islink(d):
                import shutil
                shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


def register_self():
    """把 oxctl 自己注册进 appcenter（安装时调用，幂等）：
    先按官方布局落盘并生成 cmd/main -> systemctl 桥接，再写 appcenter 四张表，
    最后清掉早期手工写入 trim_sac.entry 的 source='oxctl' 行。"""
    route = "/oxctl/"
    desc = "底层系统组件管理"
    rc, err = _provision_app("oxctl", "oxctl", desc, route, unit="oxctl.service",
                             service_name="oxctl.Application", icon_src=APP_SELF_ICON,
                             version=APP_VERSION)
    if rc != 0:
        return rc, err
    rc, err, _aid = _appcenter_register(
        "oxctl", "oxctl", desc, route,
        icon="ui/images/icon_{0}.png", app_path="/var/apps/oxctl", micro_app=True)
    if rc == 0:
        # 只清掉早期手工写入的行；trim.app-center 同步行由 trim_sac 按 appcenter 自动 UPDATE，
        # 删除它会导致桌面图标在下次同步前消失。
        run_psql("DELETE FROM entry WHERE app_name='oxctl' AND source IN ('oxctl','oxctl-app');", ENTRY_DB)
    return rc, err


def app_unit_name(name):
    return "oxapp-%s.service" % name


def find_app(ctx, name):
    for a in ctx.state.get("apps", []):
        if a.get("name") == name:
            return a
    return None


def _app_public(a):
    d = dict(a)
    unit = a.get("unit") or ""
    d["route"] = APP_ROUTE_PREFIX + a["name"] + "/"
    d["entry_source"] = APP_ENTRY_SOURCE
    if a.get("docker"):
        d["status"] = _docker_status(a["docker"])
    else:
        d["status"] = unit_status(unit) if unit else {"exists": False, "active": "", "sub": "", "enabled": "", "pid": ""}
    return d


def list_apps(ctx):
    out = []
    for a in ctx.state.get("apps", []):
        d = _app_public(a)
        try:
            d["has_icon"] = _app_has_icon(ctx, a)
        except Exception:
            d["has_icon"] = False
        out.append(d)
    return out


def _norm_app_target(v):
    v = _clean(v, 500)
    if not v:
        return ""
    if re.match(r"^\d{1,5}$", v):
        return "http://127.0.0.1:%s" % v
    if not re.match(r"^https?://", v):
        return ""
    return v


def create_app(ctx, body, actor="ui", prog=None):
    name = _clean(body.get("name")).lower()
    if not re.match(r"^[a-z0-9][a-z0-9._-]{0,31}$", name) or ".." in name:
        return 400, {"ok": False, "error": "name 仅允许小写字母/数字/./_/-，长度 1–32，且以字母或数字开头"}
    title = _clean(body.get("title"), 80) or name
    desc = _clean(body.get("desc"), 200)
    target = _norm_app_target(body.get("target") or body.get("url"))
    static_dir = _clean(body.get("static") or body.get("static_dir"), 500)
    if static_dir and not static_dir.startswith("/"):
        return 400, {"ok": False, "error": "静态目录必须是绝对路径"}
    if static_dir and not os.path.isdir(static_dir):
        return 400, {"ok": False, "error": "静态目录不存在：%s" % static_dir}
    if not target and not static_dir:
        return 400, {"ok": False, "error": "请填写目标地址（http://127.0.0.1:端口）或静态目录"}

    unit = _clean(body.get("unit"), 80)
    exec_cmd = _clean(body.get("exec") or body.get("command"), 600)
    if unit and not re.match(r"^[A-Za-z0-9_.@-]+\.service$", unit):
        return 400, {"ok": False, "error": "unit 必须是 xxx.service 形式"}
    if exec_cmd and not os.path.isabs(exec_cmd):
        return 400, {"ok": False, "error": "启动命令 exec 必须以绝对路径开头"}
    workdir = _clean(body.get("workdir"), 300) or "/"
    if not os.path.isabs(workdir):
        return 400, {"ok": False, "error": "workdir 必须是绝对路径"}
    user = _clean(body.get("user"), 40) or "root"
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", user):
        return 400, {"ok": False, "error": "user 非法"}
    restart = _clean(body.get("restart"), 20) or "on-failure"
    if restart not in ("no", "on-success", "on-failure", "on-abnormal", "on-abort", "always"):
        return 400, {"ok": False, "error": "restart 取值非法"}
    version = _clean(body.get("version"), 40) or APP_VERSION
    icon_file = _clean(body.get("icon_file"), 400)
    if icon_file and not os.path.isabs(icon_file):
        return 400, {"ok": False, "error": "icon_file 必须是绝对路径"}
    icon_small_file = _clean(body.get("icon_small_file"), 400)
    if icon_small_file and not os.path.isabs(icon_small_file):
        return 400, {"ok": False, "error": "icon_small_file 必须是绝对路径"}
    docker = body.get("docker")
    docker_ctl = None
    if docker is not None:
        if not isinstance(docker, dict):
            return 400, {"ok": False, "error": "docker 必须是对象"}
        d_project = _clean(docker.get("project"), 64)
        d_folder = _clean(docker.get("folder"), 400)
        d_cfile = _clean(docker.get("config_file"), 64) or "docker-compose.yml"
        if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", d_project):
            return 400, {"ok": False, "error": "docker.project 仅允许小写字母/数字/_/-，长度 1–32"}
        if not os.path.isabs(d_folder):
            return 400, {"ok": False, "error": "docker.folder 必须是绝对路径"}
        if d_cfile not in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
            return 400, {"ok": False, "error": "docker.config_file 非法"}
        docker = {"project": d_project, "folder": d_folder, "config_file": d_cfile}
        docker_ctl = _docker_ctl_path(docker)

    existing = find_app(ctx, name)
    own_unit = bool(existing.get("own_unit")) if existing else False
    created_unit = False
    if exec_cmd:
        unit = app_unit_name(name)
        own_unit = True
        if not existing or not existing.get("own_unit"):
            if os.path.exists(unit_path(unit)) and not unit_managed_by_app(ctx, unit):
                return 409, {"ok": False, "error": "systemd 单元已存在：%s" % unit}
        svc = {
            "title": "oxapp: " + title,
            "exec": exec_cmd,
            "workdir": workdir,
            "user": user,
            "restart": restart,
        }
        try:
            with open(unit_path(unit), "w", encoding="utf-8") as f:
                f.write(render_unit(svc))
            os.chmod(unit_path(unit), 0o644)
        except Exception as e:
            return 500, {"ok": False, "error": "写入 unit 文件失败：%s" % e}
        created_unit = True
    elif unit:
        own_unit = False

    icon = _clean(body.get("icon"), 300)
    if not icon:
        if static_dir and os.path.isfile(os.path.join(static_dir, "icon.png")):
            icon = APP_ROUTE_PREFIX + name + "/icon.png"
        else:
            icon = "/oxctl/icon.png"

    app = {
        "name": name,
        "title": title,
        "desc": desc,
        "target": target,
        "static": static_dir,
        "icon": icon,
        "unit": unit,
        "own_unit": own_unit,
        "workdir": workdir,
        "user": user,
        "restart": restart,
        "exec": exec_cmd,
        "version": version,
        "created_at": (existing or {}).get("created_at") or now_str(),
        "updated_at": now_str(),
    }
    if docker:
        app["docker"] = docker
    route = APP_ROUTE_PREFIX + name + "/"
    icon_src = ""
    if icon_file and os.path.isfile(icon_file):
        icon_src = icon_file
    elif static_dir:
        cand = os.path.join(static_dir, "icon.png")
        if os.path.isfile(cand):
            icon_src = cand
    icon_small_src = icon_small_file if (icon_small_file and os.path.isfile(icon_small_file)) else ""
    if prog:
        prog(phase="provision", label="", index=0, count=0)
    rc_p, err_p = _provision_app(name, title, desc, route, unit=(unit or None),
                                 service_name=name + ".Application", icon_src=icon_src or None,
                                 icon_small_src=icon_small_src or None,
                                 version=version, docker_ctl=docker_ctl)
    if rc_p != 0:
        if created_unit and unit:
            sctl("stop", unit)
            try:
                os.remove(unit_path(unit))
            except Exception:
                pass
            sctl("daemon-reload")
        return 500, {"ok": False, "error": err_p}
    # 有 systemd 单元或 docker 的应用先登记为 stopped，再用 appcenter-cli start 启动：
    # appcenter-cli 会经 cmd/main 启动应用（docker -> oxctl-ctl.sh，systemd 单元 -> systemctl start）
    # 并通知 trim_sac 同步桌面入口 trim_sac.entry（直接 systemctl start 不会触发 trim_sac 同步，
    # 桌面图标/快捷方式不出现）。docker 应用是否安装后自动启动由模板 install.auto_start 决定
    # （默认启动；false 时保持 stopped，等用户后续显式启动）；单元应用在本函数内立即拉起。
    has_cli = bool(_appcenter_cli_path())
    cli_start = has_cli and (bool(docker) or bool(unit))
    reg_status = "stopped" if cli_start else "running"
    if prog:
        prog(phase="register", label="", index=0, count=0)
    rc2, err2, appcenter_id = _appcenter_register(
        name, title, desc, route, icon="ui/images/icon_{0}.png",
        app_path="/var/apps/" + name, micro_app=True, version=version, status=reg_status)
    if rc2 != 0:
        _deprovision_app(name)
        if created_unit and unit:
            sctl("stop", unit)
            try:
                os.remove(unit_path(unit))
            except Exception:
                pass
            sctl("daemon-reload")
        return 500, {"ok": False, "error": "写入 appcenter 失败：%s" % err2}
    app["appcenter_id"] = appcenter_id

    if created_unit and unit:
        sctl("daemon-reload")
        if body.get("enabled", True) is not False:
            sctl("enable", unit)
    if not docker:
        if prog and (cli_start or created_unit) and unit:
            prog(phase="start", label="", index=0, count=0)
        if cli_start and unit:
            rc_s, out_s, err_s = _appcenter_cli_call(["start", name], timeout=180)
            if rc_s != 0:
                # appcenter-cli 失败时仍直接启动单元（此时桌面入口可能未同步，仅告警）
                rc_f, out_f, err_f = sctl("start", unit)
                if rc_f == 0:
                    rc_s, out_s, err_s = 0, out_f, err_f
                else:
                    err_s = err_f or out_f or err_s
            if rc_s != 0:
                app["warning"] = "应用启动失败：%s" % ((err_s or out_s or "unknown")[-300:])
        elif created_unit and unit:
            rc_s, out_s, err_s = sctl("start", unit)
            app["warning"] = "" if rc_s == 0 else ("unit 已写入但启动失败：%s" % (err_s or out_s or "unknown"))

    if existing:
        existing.clear()
        existing.update(app)
    else:
        ctx.state.setdefault("apps", []).append(app)
    ctx.add_history("app.inject", "%s -> %s (%s)" % (name, APP_ROUTE_PREFIX + name + "/", "static" if static_dir else target), actor)
    res = {"ok": True, "app": _app_public(app), "entry_source": APP_ENTRY_SOURCE}
    if app.get("warning"):
        res["warning"] = app["warning"]
    return 200, res


def unit_managed_by_app(ctx, unit):
    return any(a.get("unit") == unit for a in ctx.state.get("apps", []) if a.get("own_unit"))


def action_app(ctx, name, action, actor="ui"):
    app = find_app(ctx, _clean(name))
    if not app:
        return 404, {"ok": False, "error": "未找到注入应用：%s" % name}
    unit = app.get("unit") or ""
    docker = app.get("docker")
    if docker and not unit:
        if action not in ("start", "stop", "restart"):
            return 400, {"ok": False, "error": "docker 应用 action 仅支持 start|stop|restart"}
        with ctx.docker_lock:
            rc, out, err = _docker_app_action(name, docker, action)
        st = _docker_status(docker)
        if rc != 0:
            return 500, {"ok": False, "error": "docker compose %s 失败：%s" % (action, (err or out or ("rc=%d" % rc))[-400:]),
                         "app": _app_public(app), "status": st}
        ctx.add_history("app." + action, "%s (compose %s)" % (name, docker.get("project")), actor)
        return 200, {"ok": True, "app": _app_public(app), "status": st}
    if not unit:
        return 400, {"ok": False, "error": "该应用未关联 systemd 单元"}
    mapping = {"start": ["start", unit], "stop": ["stop", unit], "restart": ["restart", unit],
               "enable": ["enable", unit], "disable": ["disable", unit]}
    if action not in mapping:
        return 400, {"ok": False, "error": "action 仅支持 start|stop|restart|enable|disable"}
    if action in ("start", "stop", "restart") and _appcenter_cli_path():
        # 经 appcenter-cli 启停：cmd/main 桥接 systemctl，并同步 appcenter.app.status 与
        # 桌面入口 trim_sac.entry.state（停止时桌面图标隐藏，启动时恢复）
        with ctx.docker_lock:
            rc_a, out_a, err_a = _unit_app_action(name, unit, action)
        if rc_a != 0:
            return 500, {"ok": False, "error": "应用 %s 失败：%s" % (action, (err_a or out_a or ("rc=%d" % rc_a))[-400:]),
                         "app": _app_public(app)}
    else:
        sctl(*mapping[action])
    st = unit_status(unit)
    ctx.add_history("app." + action, "%s (%s)" % (name, unit), actor)
    return 200, {"ok": True, "app": _app_public(app), "status": st}


def delete_app(ctx, name, actor="ui"):
    app = find_app(ctx, _clean(name))
    if not app:
        return 404, {"ok": False, "error": "未找到注入应用：%s" % name}
    docker = app.get("docker")
    if docker:
        folder = docker.get("folder") or ""
        cpath = os.path.join(folder, docker.get("config_file") or "docker-compose.yml")
        dc, _ = _docker_compose_cmd()
        if dc and os.path.isfile(cpath):
            run(dc + ["-p", docker.get("project") or app["name"], "-f", cpath, "down", "--remove-orphans"], timeout=180)
        dockermgr_unregister_project(docker.get("project") or "", folder or None)
    if app.get("own_unit") and app.get("unit"):
        unit = app["unit"]
        sctl("disable", "--now", unit)
        try:
            os.remove(unit_path(unit))
        except Exception:
            pass
        sctl("daemon-reload")
    rc2, err2 = _appcenter_delete(app["name"])
    if rc2 != 0:
        return 500, {"ok": False, "error": "清理 appcenter 记录失败：%s" % (err2 or "psql error")}
    _deprovision_app(app["name"])
    ctx.state["apps"] = [a for a in ctx.state.get("apps", []) if a.get("name") != app["name"]]
    try:
        clear_icon_cache(ctx, template_id=app.get("template"), app_name=app["name"])
    except Exception:
        pass
    ctx.add_history("app.remove", app["name"], actor)
    return 200, {"ok": True, "removed": app["name"]}


def _rewrite_root_urls(text, prefix):
    """把 HTML/CSS 中的根路径资源改写到 /oxapp/<name>/ 前缀下（已带前缀的不重复加）。"""
    esc = re.escape(prefix.lstrip("/"))
    guard = r"(?!/)(?!(?:" + esc + r"))" if esc else r"(?!/)"
    text = re.sub(r'(\b(?:href|src|action|poster)=["\'])/' + guard, lambda m: m.group(1) + prefix, text)
    text = re.sub(r'url\((["\']?)/' + guard, lambda m: "url(" + m.group(1) + prefix, text)
    return text


# ---------- 应用模板（一键部署为 fnOS 原生应用，支持检查更新与升级） ----------
class TemplateError(Exception):
    pass


_HOST_IP_CACHE = ""


def detect_host_ip():
    """探测本机局域网 IPv4（模板里用于生成浏览器可访问的地址）。"""
    global _HOST_IP_CACHE
    if _HOST_IP_CACHE:
        return _HOST_IP_CACHE
    ip = ""
    try:
        rc, out, _ = run(["hostname", "-I"], timeout=5)
        if rc == 0:
            for tok in out.split():
                if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", tok) and not tok.startswith("127."):
                    ip = tok
                    break
    except Exception:
        pass
    if not ip:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("8.8.8.8", 80))
                cand = s.getsockname()[0]
                if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", cand) and not cand.startswith("127."):
                    ip = cand
            finally:
                s.close()
        except Exception:
            pass
    _HOST_IP_CACHE = ip or "127.0.0.1"
    return _HOST_IP_CACHE


def render_tpl(s, vars_):
    return TEMPLATE_VAR_RE.sub(lambda m: str(vars_.get(m.group(1), m.group(0))), "" if s is None else str(s))


def _render_final(s, vars_):
    out = render_tpl(s, vars_)
    m = TEMPLATE_VAR_RE.search(out)
    if m:
        raise TemplateError("模板变量未解析：{{%s}}" % m.group(1))
    return out


def _ver_tuple(v):
    v = str(v or "").strip().lstrip("vV")
    parts = []
    for seg in re.split(r"[._+-]", v):
        m = re.match(r"^(\d+)", seg)
        parts.append(int(m.group(1)) if m else 0)
    return tuple(parts[:6])


def _vercmp(a, b):
    ta, tb = list(_ver_tuple(a)), list(_ver_tuple(b))
    n = max(len(ta), len(tb), 3)
    ta += [0] * (n - len(ta))
    tb += [0] * (n - len(tb))
    return (ta > tb) - (ta < tb)


def _parse_mode(v, default=0o644):
    if v is None or v == "":
        return default
    if isinstance(v, int):
        return v
    try:
        return int(str(v).strip(), 8)
    except ValueError:
        return default


def load_templates(ctx):
    out = []
    try:
        names = sorted(os.listdir(ctx.templates_dir))
    except OSError:
        return out
    for fn in names:
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(ctx.templates_dir, fn), "r", encoding="utf-8") as f:
                t = json.load(f)
            if not isinstance(t, dict):
                continue
            if not re.match(r"^[a-z0-9][a-z0-9._-]{0,31}$", str(t.get("id") or "")):
                continue
            if not re.match(r"^[a-z0-9][a-z0-9._-]{0,31}$", str(t.get("name") or "")):
                continue
            if not t.get("version"):
                continue
            inst = t.get("install")
            if not isinstance(inst, dict) or inst.get("type") not in ("binary", "docker"):
                continue
            if not inst.get("target"):
                continue
            out.append(t)
        except Exception as e:  # noqa
            try:
                ctx.log("template load failed %s: %s" % (fn, e))
            except Exception:
                pass
    out.sort(key=lambda t: (t.get("order", 100), t.get("id", "")))
    return out


def find_template(ctx, tid):
    for t in load_templates(ctx):
        if t.get("id") == tid:
            return t
    return None


def _builtin_vars(tpl, host_ip_val=None):
    name = tpl["name"]
    v = {
        "version": str(tpl.get("version", "")),
        "id": tpl["id"],
        "name": name,
        "title": tpl.get("title") or name,
        "app_dir": os.path.join(TEMPLATE_ROOT, name),
        "data_dir": os.path.join(APP_VOL, "@appdata", name),
        "host_ip": host_ip_val or detect_host_ip(),
    }
    if tpl.get("port") not in (None, ""):
        v["port"] = str(tpl["port"])
    return v


def _preview_inputs(tpl):
    """给前端展示具体默认值（渲染 {{host_ip}} / {{port}} / {{version}} 等内置变量）。"""
    vars_ = _builtin_vars(tpl)
    out = []
    for inp in tpl.get("inputs") or []:
        key = inp.get("key", "")
        if not re.match(r"^[a-z][a-z0-9_]{0,31}$", key):
            continue
        val = render_tpl(inp.get("default", ""), vars_)
        vars_.setdefault(key, val)
        out.append({
            "key": key,
            "label": inp.get("label") or key,
            "default": val,
            "type": inp.get("type", "text"),
            "help": inp.get("help", ""),
            "required": bool(inp.get("required", False)),
        })
    return out


def _resolve_template_vars(tpl, supplied, host_ip_val=None):
    vars_ = _builtin_vars(tpl, host_ip_val)
    supplied = supplied if isinstance(supplied, dict) else {}
    resolved = {}
    for inp in tpl.get("inputs") or []:
        key = inp.get("key", "")
        if not re.match(r"^[a-z][a-z0-9_]{0,31}$", key):
            raise TemplateError("模板输入定义非法：%s" % key)
        default = render_tpl(inp.get("default", ""), vars_)
        val = default
        if key in supplied and supplied[key] is not None and str(supplied[key]).strip() != "":
            val = _clean(supplied[key], 300)
        val = str(val).strip()
        typ = inp.get("type", "text")
        if typ == "port":
            if not re.match(r"^\d{1,5}$", val) or not (1 <= int(val) <= 65535):
                raise TemplateError("%s 需为 1–65535 的端口：%s" % (inp.get("label") or key, val or "(空)"))
            val = str(int(val))
        else:
            if not val and inp.get("required"):
                raise TemplateError("请填写：%s" % (inp.get("label") or key))
            if len(val) > 300:
                raise TemplateError("%s 过长" % (inp.get("label") or key))
        vars_[key] = val
        resolved[key] = val
    return vars_, resolved


def _safe_join(base, rel):
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    p = os.path.normpath(os.path.join(base, rel))
    base_n = os.path.normpath(base)
    if not (p == base_n or p.startswith(base_n + os.sep)):
        raise TemplateError("路径越界：%s" % rel)
    return p


def _http_request(url, timeout=30, accept="*/*"):
    req = urllib.request.Request(url, headers={"User-Agent": "oxctl/%s" % APP_VERSION, "Accept": accept})
    return urllib.request.urlopen(req, timeout=timeout)


def _http_get_json(url, timeout=20):
    try:
        with _http_request(url, timeout=timeout, accept="application/json") as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise TemplateError("请求上游失败 HTTP %s：%s" % (e.code, url))
    except Exception as e:
        raise TemplateError("请求上游失败：%s（%s）" % (url, e))


def _http_download(url, dest, timeout=300, progress=None):
    """流式下载到 dest。progress(done, total) 可选：每读取一块回调一次（total 为 Content-Length，未知时为 0）。"""
    try:
        with _http_request(url, timeout=timeout) as r, open(dest, "wb") as f:
            total = 0
            try:
                total = int(r.headers.get("Content-Length") or 0)
            except Exception:
                total = 0
            done = 0
            if progress:
                progress(done, total)
            while True:
                b = r.read(64 * 1024)
                if not b:
                    break
                f.write(b)
                done += len(b)
                if progress:
                    progress(done, total)
    except urllib.error.HTTPError as e:
        raise TemplateError("下载失败 HTTP %s：%s" % (e.code, url))
    except Exception as e:
        raise TemplateError("下载失败：%s（%s）" % (url, e))
    if not os.path.isfile(dest) or os.path.getsize(dest) <= 0:
        raise TemplateError("下载内容为空：%s" % url)


def _mkstaging(ctx):
    base = os.path.join(ctx.data_dir, "tmp")
    os.makedirs(base, exist_ok=True)
    return tempfile.mkdtemp(prefix="oxctl-tpl-", dir=base)


def _verify_checksum(spec, fdir, vars_):
    kind = spec.get("kind", "sha256sums")
    fpath = os.path.join(fdir, str(spec.get("file") or ""))
    target = os.path.join(fdir, str(spec.get("target") or ""))
    if not os.path.isfile(fpath) or not os.path.isfile(target):
        raise TemplateError("校验文件缺失：%s" % (spec.get("file") or "?"))
    data = open(fpath, "r", encoding="utf-8", errors="replace").read()
    want = ""
    if kind == "hex":
        m = re.search(r"\b([0-9a-fA-F]{64})\b", data)
        if m:
            want = m.group(1).lower()
    else:
        entry = _render_final(spec.get("entry", ""), vars_)
        for line in data.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1].lstrip("*") == entry and re.match(r"^[0-9a-fA-F]{64}$", parts[0]):
                want = parts[0].lower()
                break
    if not want:
        raise TemplateError("未在 %s 中找到校验值" % spec.get("file"))
    h = hashlib.sha256()
    with open(target, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    got = h.hexdigest()
    if got != want:
        raise TemplateError("SHA256 校验失败：%s（期望 %s…，实际 %s…）" % (spec.get("target"), want[:12], got[:12]))


def _extract_members(archive, fmt, include, dest_dir, mode=0o755):
    os.makedirs(dest_dir, exist_ok=True)
    inc = set(str(x) for x in (include or []))
    written = []

    def _put(basename, data):
        if basename in ("", ".", "..") or "/" in basename or "\\" in basename:
            raise TemplateError("压缩包内文件名非法：%s" % basename)
        p = os.path.join(dest_dir, basename)
        tmp = p + ".oxctl-new"
        with open(tmp, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, p)
        written.append(basename)

    fmt = (fmt or "zip").lower()
    if fmt == "zip":
        try:
            with zipfile.ZipFile(archive) as z:
                for zi in z.infolist():
                    if zi.is_dir():
                        continue
                    b = posixpath.basename(zi.filename.rstrip("/"))
                    if inc and b not in inc:
                        continue
                    _put(b, z.read(zi))
        except zipfile.BadZipFile:
            raise TemplateError("压缩包损坏：%s" % os.path.basename(archive))
    elif fmt in ("tar.gz", "tgz", "tar"):
        try:
            with tarfile.open(archive, "r:gz" if fmt in ("tar.gz", "tgz") else "r:*") as tf:
                for m in tf.getmembers():
                    if not m.isfile():
                        continue
                    b = posixpath.basename(m.name.rstrip("/"))
                    if inc and b not in inc:
                        continue
                    f = tf.extractfile(m)
                    if f is not None:
                        _put(b, f.read())
        except (tarfile.TarError, OSError):
            raise TemplateError("压缩包损坏：%s" % os.path.basename(archive))
    else:
        raise TemplateError("不支持的压缩格式：%s" % fmt)
    missing = inc - set(written)
    if missing:
        raise TemplateError("压缩包中缺少文件：%s" % ", ".join(sorted(missing)))
    return written


def _docker_compose_cmd():
    d = shutil.which("docker")
    if d:
        rc, _out, _err = run([d, "compose", "version"], timeout=10)
        if rc == 0:
            return [d, "compose"], ""
    dc = shutil.which("docker-compose")
    if dc:
        return [dc], ""
    return None, "未找到 docker compose（请先在 fnOS 安装并启用 Docker）"


def _template_icon_urls(tpl):
    """模板图标候选 URL：icon_url 优先，其后是 icon_urls 回退列表，最后 icon_small_url。"""
    urls = []
    for k in ("icon_url", "icon_small_url"):
        u = tpl.get(k)
        if isinstance(u, str) and u.strip():
            urls.append(u.strip())
    raw = tpl.get("icon_urls")
    if isinstance(raw, list):
        urls.extend([u.strip() for u in raw if isinstance(u, str) and u.strip()])
    out = []
    for u in urls:
        if u not in out:
            out.append(u)
    return out


TPL_ICON_FETCH_TIMEOUT = 8


def _fetch_template_icon(tpl, vars_, app_dir, ctx=None):
    """准备模板图标（写入 icon.png / icon_64.png），返回 (big_path, small_path)；全部失败返回空串。
    优先复用运行时图标缓存（模板页已拉取过，部署时无需重复联网）；未命中再按候选 URL 顺序下载，
    每个候选超时 8 秒并校验图片 magic，避免单个慢源长时间卡住部署。"""
    os.makedirs(app_dir, exist_ok=True)

    def _valid(path):
        try:
            if not path or not os.path.isfile(path) or os.path.getsize(path) < 64:
                return False
            with open(path, "rb") as f:
                return bool(_sniff_image_mime(f.read(1024)))
        except OSError:
            return False

    def _copy(src, dst):
        try:
            with open(src, "rb") as fi, open(dst, "wb") as fo:
                shutil.copyfileobj(fi, fo)
            return dst if _valid(dst) else ""
        except Exception:
            return ""

    if ctx is not None:
        cache = _icon_cache_path(ctx, "tpl", tpl.get("id") or "")
        if _valid(cache):
            big = _copy(cache, os.path.join(app_dir, "icon.png"))
            if big:
                return big, big

    def _one(urls, fn):
        dst = os.path.join(app_dir, fn)
        for url in urls:
            try:
                _http_download(_render_final(url, vars_), dst, timeout=TPL_ICON_FETCH_TIMEOUT)
                if _valid(dst):
                    return dst
            except Exception:
                continue
        return ""
    big = _one(_template_icon_urls(tpl), "icon.png")
    small = _one([tpl["icon_small_url"]], "icon_64.png") if tpl.get("icon_small_url") else ""
    if not big:
        big = small
    if not small:
        small = big
    return big, small


# ---------- 应用图标（运行时联网拉取官方图标，缓存在 fnOS 数据目录 icons/，不存仓库） ----------
ICON_FETCH_TIMEOUT = 12
ICON_MAX_BYTES = 2 * 1024 * 1024
_ICON_LOCK = threading.Lock()
_ICON_NEG = {}
_ICON_NEG_TTL = 300


def _sniff_image_mime(b):
    if not b:
        return ""
    if b.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if b.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b.startswith(b"\x00\x00\x01\x00") or b.startswith(b"\x00\x00\x02\x00"):
        return "image/x-icon"
    if b.startswith(b"BM"):
        return "image/bmp"
    head = b[:1024].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return "image/svg+xml"
    return ""


def _icon_cache_dir(ctx):
    d = os.path.join(ctx.data_dir, "icons")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def _icon_cache_key(s):
    return re.sub(r"[^a-z0-9._-]", "_", str(s or "").lower())[:80]


def _icon_cache_path(ctx, kind, key):
    return os.path.join(_icon_cache_dir(ctx), "%s-%s.img" % (kind, _icon_cache_key(key)))


def clear_icon_cache(ctx, template_id=None, app_name=None):
    """清空图标缓存（模板 / 应用更新或移除后调用），下次展示重新联网拉取。"""
    targets = []
    if template_id:
        targets.append(("tpl", template_id))
    if app_name:
        targets.append(("app", app_name))
    with _ICON_LOCK:
        for kind, key in targets:
            try:
                os.remove(_icon_cache_path(ctx, kind, key))
            except OSError:
                pass
            _ICON_NEG.pop((kind, _icon_cache_key(key)), None)


def _app_icon_info(ctx, app):
    """应用图标来源：返回 (本地图标文件, 网络候选 URL 列表)。
    模板应用优先用 appcenter 已写入的官方图标文件；普通注入应用优先静态目录 icon.png，
    再尝试 icon URL 与目标站点的 /favicon.ico。"""
    urls = []
    name = app.get("name") or ""
    tpl = find_template(ctx, app.get("template") or "") if app.get("template") else None
    if tpl:
        for c in (os.path.join("/vol1/@appcenter", name, "ui", "images", "icon_64.png"),
                  os.path.join("/var/apps", name, "ICON.PNG")):
            try:
                if c and os.path.isfile(c) and os.path.getsize(c) >= 64:
                    return c, []
            except OSError:
                pass
    if app.get("static"):
        cand = os.path.join(app["static"], "icon.png")
        try:
            if os.path.isfile(cand) and os.path.getsize(cand) >= 64:
                return cand, []
        except OSError:
            pass
    icon = (app.get("icon") or "").strip()
    if re.match(r"^https?://", icon):
        urls.append(icon)
    if tpl:
        urls.extend(_template_icon_urls(tpl))
    tgt = app.get("target") or ""
    if re.match(r"^https?://", tgt):
        try:
            u = urlparse(tgt)
            urls.append("%s://%s/favicon.ico" % (u.scheme, u.netloc))
        except Exception:
            pass
    out = []
    for u in urls:
        if u not in out:
            out.append(u)
    return "", out


def _app_has_icon(ctx, app):
    local, urls = _app_icon_info(ctx, app)
    return bool(local or urls)


def get_icon(ctx, kind, key):
    """获取图标，返回 (status, bytes, content_type)。成功即写入 icons/ 缓存；失败不落盘（内存短缓存 5 分钟）。"""
    cache = _icon_cache_path(ctx, kind, key)
    ck = (kind, _icon_cache_key(key))
    if os.path.isfile(cache):
        try:
            with open(cache, "rb") as f:
                data = f.read(ICON_MAX_BYTES + 1)
            mime = _sniff_image_mime(data)
            if mime and len(data) <= ICON_MAX_BYTES:
                return 200, data, mime
        except OSError:
            pass
    now = time.time()
    with _ICON_LOCK:
        if _ICON_NEG.get(ck, 0) > now:
            return 404, b"", ""
    local = ""
    urls = []
    if kind == "tpl":
        tpl = find_template(ctx, key)
        if tpl:
            urls = _template_icon_urls(tpl)
    else:
        app = find_app(ctx, key)
        if app:
            local, urls = _app_icon_info(ctx, app)
    data = b""
    mime = ""
    if local:
        try:
            with open(local, "rb") as f:
                raw = f.read(ICON_MAX_BYTES + 1)
            if 64 <= len(raw) <= ICON_MAX_BYTES:
                m = _sniff_image_mime(raw)
                if m:
                    data, mime = raw, m
        except OSError:
            pass
    if not data:
        for u in urls:
            try:
                req = urllib.request.Request(u, headers={
                    "User-Agent": "oxctl/%s" % APP_VERSION, "Accept": "image/*,*/*;q=0.8"})
                with urllib.request.urlopen(req, timeout=ICON_FETCH_TIMEOUT) as r:
                    raw = r.read(ICON_MAX_BYTES + 1)
                if len(raw) < 64 or len(raw) > ICON_MAX_BYTES:
                    continue
                m = _sniff_image_mime(raw)
                if not m:
                    continue
                data, mime = raw, m
                break
            except Exception:
                continue
    if not data or not mime:
        with _ICON_LOCK:
            _ICON_NEG[ck] = now + _ICON_NEG_TTL
        return 404, b"", ""
    try:
        tmp = os.path.join(_icon_cache_dir(ctx), ".%s-%s.%d.tmp" % (kind, _icon_cache_key(key), threading.get_ident()))
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, cache)
    except OSError:
        pass
    return 200, data, mime


def _prepare_binary(ctx, tpl, vars_, staging, prog=None):
    inst = tpl["install"]
    app_dir = vars_["app_dir"]
    os.makedirs(app_dir, exist_ok=True)
    fdir = os.path.join(staging, "fetch")
    os.makedirs(fdir, exist_ok=True)
    fetch = inst.get("fetch") or []
    for i, f in enumerate(fetch):
        as_ = _clean(f.get("as"), 80)
        if not re.match(r"^[A-Za-z0-9._-]{1,80}$", as_):
            raise TemplateError("fetch.as 非法：%r" % f.get("as"))
        if prog:
            prog(phase="download", label=as_, index=i + 1, count=len(fetch), done=0, total=0)
        _http_download(_render_final(f.get("url", ""), vars_), os.path.join(fdir, as_),
                       progress=(lambda done, total: prog(done=done, total=total)) if prog else None)
    if prog:
        prog(phase="unpack", label="", index=0, count=0, done=0, total=0)
    cks = inst.get("checksum")
    if isinstance(cks, dict):
        cks = [cks]
    for c in cks or []:
        _verify_checksum(c, fdir, vars_)
    # fetch 条目带 path 时直接落到 app_dir（单文件二进制，无需解压）
    for f in inst.get("fetch") or []:
        rel = f.get("path")
        if not rel:
            continue
        src = os.path.join(fdir, _clean(f.get("as"), 80))
        if not os.path.isfile(src):
            raise TemplateError("待安装文件不存在：%s" % f.get("as"))
        dst = _safe_join(app_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".oxctl-new"
        shutil.copyfile(src, tmp)
        os.chmod(tmp, _parse_mode(f.get("mode"), 0o755))
        os.replace(tmp, dst)
    exts = inst.get("extract")
    if isinstance(exts, dict):
        exts = [exts]
    for ex in exts or []:
        archive = os.path.join(fdir, str(ex.get("file") or ""))
        if not os.path.isfile(archive):
            raise TemplateError("待解压文件不存在：%s" % ex.get("file"))
        dest_dir = _safe_join(app_dir, ex.get("dest") or "bin")
        _extract_members(archive, ex.get("format", "zip"), ex.get("include") or [], dest_dir,
                         _parse_mode(ex.get("mode"), 0o755))
    for f in inst.get("files") or []:
        p = _safe_join(app_dir, f.get("path") or "")
        _write_text(p, _render_final(f.get("content", ""), vars_), _parse_mode(f.get("mode"), 0o644))


def _prepare_docker(ctx, tpl, vars_, staging, prog=None):
    inst = tpl["install"]
    app_dir = vars_["app_dir"]
    dc, err = _docker_compose_cmd()
    if not dc:
        raise TemplateError(err)
    os.makedirs(app_dir, exist_ok=True)
    os.makedirs(vars_["data_dir"], exist_ok=True)
    image = _render_final(inst.get("image", ""), vars_)
    if not image:
        raise TemplateError("模板缺少镜像地址（install.image）")
    compose = _render_final(inst.get("compose", ""), vars_)
    cfile = inst.get("compose_file") or "docker-compose.yml"
    if cfile not in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        cfile = "docker-compose.yml"
    cpath = os.path.join(app_dir, cfile)
    old = None
    if os.path.isfile(cpath):
        try:
            old = open(cpath, "r", encoding="utf-8").read()
        except Exception:
            old = None
    _write_text(cpath, compose)
    for f in inst.get("files") or []:
        p = _safe_join(app_dir, f.get("path") or "")
        _write_text(p, _render_final(f.get("content", ""), vars_), _parse_mode(f.get("mode"), 0o644))
    rc, out, err = run(dc + ["-f", cpath, "pull"], timeout=900)
    if rc != 0:
        if old is not None:
            _write_text(cpath, old)
        raise TemplateError("拉取镜像失败（%s）：%s" % (image, (err or out or ("rc=%d" % rc))[-600:]))
    if prog:
        prog(phase="config", label="", index=0, count=0, done=0, total=0)
    project = _pick_docker_project(vars_["name"], app_dir, cfile)
    _write_text(os.path.join(app_dir, "oxctl-ctl.sh"), _docker_ctl_script(project, cpath, dc), 0o755)
    # 兼容旧文档/手工调用：start.sh 等价于 oxctl-ctl.sh start
    _write_text(os.path.join(app_dir, "start.sh"),
                "#!/bin/bash\nset -e\ncd %s\nexec ./oxctl-ctl.sh start\n" % shlex.quote(app_dir), 0o755)
    ok, changed, msg = dockermgr_register_project(app_dir, cfile, project)
    return {
        "compose_file": cfile,
        "project": project,
        "compose_path": cpath,
        "dockermgr_registered": ok,
        "dockermgr_changed": changed,
        "dockermgr_error": "" if ok else msg,
    }


def _deploy_template_files(ctx, tpl, vars_, staging, prog=None):
    typ = tpl["install"].get("type")
    if typ == "binary":
        _prepare_binary(ctx, tpl, vars_, staging, prog=prog)
        return {}
    elif typ == "docker":
        return _prepare_docker(ctx, tpl, vars_, staging, prog=prog) or {}
    else:
        raise TemplateError("不支持的模板类型：%s" % typ)


def _template_app_body(tpl, vars_, icon_path="", icon_small_path="", prep=None):
    inst = tpl["install"]
    body = {
        "name": vars_["name"],
        "title": tpl.get("title") or vars_["name"],
        "desc": tpl.get("desc", ""),
        "target": _render_final(inst.get("target", ""), vars_),
        "exec": _render_final(inst.get("exec", ""), vars_),
        "workdir": _render_final(inst.get("workdir") or vars_["app_dir"], vars_),
        "restart": inst.get("restart") or "on-failure",
        "version": vars_["version"],
        "icon_file": icon_path or "",
        "icon_small_file": icon_small_path or "",
        "enabled": True,
    }
    if prep and prep.get("project"):
        body["docker"] = {
            "project": prep["project"],
            "folder": vars_["app_dir"],
            "config_file": prep.get("compose_file") or "docker-compose.yml",
        }
    return body


def _prep_warning(prep):
    if prep and prep.get("project") and not prep.get("dockermgr_registered"):
        msg = prep.get("dockermgr_error") or "未知原因"
        return "已部署，但未登记到 fnOS Docker 的 Compose 列表：%s" % msg
    return ""


def _rollback_docker(prep, vars_):
    if not prep or not prep.get("project"):
        return
    try:
        dc, _ = _docker_compose_cmd()
        cpath = prep.get("compose_path")
        if dc and cpath and os.path.isfile(cpath):
            run(dc + ["-p", prep["project"], "-f", cpath, "down", "--remove-orphans"], timeout=120)
        dockermgr_unregister_project(prep["project"], vars_["app_dir"])
    except Exception:
        pass


def _render_optional(s, vars_):
    try:
        return _render_final(s or "", vars_)
    except TemplateError:
        return ""


def _mark_template_app(app, tpl, resolved, vars_, prep=None):
    inst = tpl.get("install") or {}
    app["template"] = tpl["id"]
    app["template_version"] = vars_["version"]
    app["template_inputs"] = resolved
    app["template_kind"] = inst.get("type", "")
    app["template_compose_file"] = inst.get("compose_file") or "docker-compose.yml"
    app["template_compose_project"] = (prep or {}).get("project") or ""
    app["template_dockermgr_registered"] = bool((prep or {}).get("dockermgr_registered"))
    app["template_open"] = _render_optional(tpl.get("open", ""), vars_)
    app["homepage"] = tpl.get("homepage", "")


def _template_public_info(ctx, tpl):
    latest_map = ctx.state.get("template_latest") or {}
    apps = ctx.state.get("apps") or []
    app = next((a for a in apps if a.get("template") == tpl["id"]), None)
    inst = tpl.get("install") or {}
    info = {
        "id": tpl["id"],
        "name": tpl["name"],
        "title": tpl.get("title") or tpl["name"],
        "desc": tpl.get("desc", ""),
        "category": tpl.get("category", ""),
        "homepage": tpl.get("homepage", ""),
        "docs": tpl.get("docs", ""),
        "version": tpl.get("version", ""),
        "port": tpl.get("port", ""),
        "kind": inst.get("type", ""),
        "has_icon": bool(_template_icon_urls(tpl)),
        "inputs": _preview_inputs(tpl),
    }
    latest = latest_map.get(tpl["id"]) or {}
    info["latest"] = latest.get("version", "")
    info["latest_error"] = latest.get("error", "")
    info["checked_at"] = latest.get("checked_at", "")
    info["installed"] = bool(app)
    info["installed_version"] = (app or {}).get("template_version") or ""
    info["app_name"] = (app or {}).get("name") or ""
    info["compose_project"] = (app or {}).get("template_compose_project") or ""
    info["dockermgr_registered"] = bool((app or {}).get("template_dockermgr_registered"))
    info["open_url"] = (app or {}).get("template_open") or ""
    info["inputs_value"] = (app or {}).get("template_inputs") or {}
    info["update_available"] = False
    if app and info["installed_version"]:
        best = tpl.get("version", "")
        if info["latest"] and _vercmp(info["latest"], best) > 0:
            best = info["latest"]
        info["update_available"] = _vercmp(best, info["installed_version"]) > 0
        info["best_version"] = best
    else:
        info["best_version"] = tpl.get("version", "")
    return info


def list_templates(ctx):
    return [_template_public_info(ctx, t) for t in load_templates(ctx)]


def _fetch_latest_version(tpl):
    up = tpl.get("upstream") or {"type": "github-release", "repo": tpl.get("repo", ""), "prefix": tpl.get("tag_prefix", "v")}
    typ = up.get("type")
    if typ == "github-release":
        repo = up.get("repo") or tpl.get("repo") or ""
        if "/" not in repo:
            raise TemplateError("模板缺少 upstream.repo")
        data = _http_get_json("https://api.github.com/repos/%s/releases/latest" % repo)
        ver = str(data.get("tag_name") or "")
        prefix = up.get("prefix", tpl.get("tag_prefix", "v"))
        if prefix and ver.startswith(prefix):
            ver = ver[len(prefix):]
    elif typ == "json":
        data = _http_get_json(up.get("url", ""))
        ver = str(data.get(up.get("version_key") or "version") or "")
    else:
        raise TemplateError("不支持的 upstream.type：%s" % typ)
    ver = ver.strip()
    if not re.match(r"^\d+(?:\.\d+){1,3}", ver):
        raise TemplateError("上游返回版本号异常：%r" % ver)
    return ver


def check_template_updates(ctx, actor="ui"):
    latest = {}
    for tpl in load_templates(ctx):
        try:
            v = _fetch_latest_version(tpl)
            latest[tpl["id"]] = {"version": v, "checked_at": now_str()}
        except Exception as e:  # noqa
            latest[tpl["id"]] = {"error": str(e)[:300], "checked_at": now_str()}
    with ctx.lock:
        ctx.state["template_latest"] = latest
        summary = ", ".join("%s=%s" % (k, v.get("version") or ("err" if v.get("error") else "?")) for k, v in latest.items())
        ctx.add_history("template.check", summary, actor)
        ctx.save()
        return 200, {"ok": True, "checked_at": now_str(), "templates": list_templates(ctx)}


def _tpl_prog_start(ctx, tid, tpl, action, phase):
    """开始记录一次部署/更新的实时进度，返回 prog(phase=..., done=..., total=...) 回调。"""
    t0 = time.time()
    ps = {"active": True, "tid": tid, "title": tpl.get("title") or tid, "action": action,
          "phase": phase, "label": "", "bytes": 0, "total": 0, "index": 0, "count": 0,
          "started_at": t0, "updated_at": t0, "error": ""}
    with ctx.lock:
        ctx.install_progress = ps

    def _prog(phase=None, label=None, index=None, count=None, done=None, total=None, active=None, error=None):
        with ctx.lock:
            if phase is not None:
                ps["phase"] = phase
            if label is not None:
                ps["label"] = label
            if index is not None:
                ps["index"] = index
            if count is not None:
                ps["count"] = count
            if done is not None:
                ps["bytes"] = done
            if total is not None:
                ps["total"] = total
            if active is not None:
                ps["active"] = active
            if error is not None:
                ps["error"] = error
            ps["updated_at"] = time.time()

    return _prog


def _tpl_progress_view(ctx):
    p = ctx.install_progress
    if not isinstance(p, dict):
        return None
    # 快照读取：进度查询不外套 ctx.lock，避免安装流程长时间持锁时进度接口被阻塞、界面停留在旧阶段
    p = dict(p)
    now = time.time()
    return {
        "active": bool(p.get("active")),
        "tid": p.get("tid", ""),
        "title": p.get("title", ""),
        "action": p.get("action", "install"),
        "phase": p.get("phase", ""),
        "label": p.get("label", ""),
        "bytes": int(p.get("bytes") or 0),
        "total": int(p.get("total") or 0),
        "index": int(p.get("index") or 0),
        "count": int(p.get("count") or 0),
        "started_at": round(float(p.get("started_at") or 0), 1),
        "stalled_sec": round(max(0.0, now - float(p.get("updated_at") or now)), 1),
        "elapsed_sec": round(max(0.0, now - float(p.get("started_at") or now)), 1),
        "error": p.get("error", ""),
    }


def install_template(ctx, tid, inputs, actor="ui"):
    with ctx.tpl_lock:
        tpl = find_template(ctx, tid)
        if not tpl:
            return 404, {"ok": False, "error": "未找到应用模板：%s" % tid}
        with ctx.lock:
            existing = next((a for a in ctx.state.get("apps", []) if a.get("template") == tid), None)
            name_busy = bool(find_app(ctx, tpl["name"]))
        if existing or name_busy:
            return 409, {"ok": False, "error": "应用已存在：%s（可执行更新，或先卸载）" % tpl["name"]}
        try:
            vars_, resolved = _resolve_template_vars(tpl, inputs)
        except TemplateError as e:
            return 400, {"ok": False, "error": str(e)}
        staging = _mkstaging(ctx)
        prep = {}
        kind = (tpl.get("install") or {}).get("type") or ""
        prog = _tpl_prog_start(ctx, tid, tpl, "install", "download" if kind == "binary" else "pull")
        try:
            prep = _deploy_template_files(ctx, tpl, vars_, staging, prog=prog) or {}
            prog(phase="icon", label="", index=0, count=0, done=0, total=0)
            icon_path, icon_small_path = _fetch_template_icon(tpl, vars_, vars_["app_dir"], ctx)
            body = _template_app_body(tpl, vars_, icon_path, icon_small_path, prep)
            with ctx.lock:
                code, res = create_app(ctx, body, actor, prog=prog)
                if code != 200:
                    _rollback_docker(prep, vars_)
                    prog(phase="failed", active=False, error=str(res.get("error") or "创建应用失败"))
                    return code, res
                app = find_app(ctx, tpl["name"])
                _mark_template_app(app, tpl, resolved, vars_, prep)
                warning = _prep_warning(prep) or app.get("warning") or ""
                notice = ""
                if app.get("docker") and (tpl.get("install") or {}).get("auto_start", True) is False:
                    # 需先改配置再启动的模板（如 immich、qbittorrent、transmission）声明 install.auto_start=false：只拉镜像 + 写 compose +
                    # 登记 dockermgr，不自动启动容器，等用户改好配置后再经 ctl 启动。
                    proj = (app.get("docker") or {}).get("project") or tpl["name"]
                    notice = ("已拉取镜像并登记到 fnOS Docker Compose（项目 %s），默认未启动容器。"
                              "请先按需完成配置，再到「应用」页或 fnOS Docker → Compose 点击启动。" % proj)
                elif app.get("docker"):
                    prog(phase="start", label="", index=0, count=0)
                    with ctx.docker_lock:
                        rc_s, o_s, e_s = _docker_app_action(app["name"], app["docker"], "start")
                    if rc_s != 0 and not warning:
                        warning = "容器启动失败：%s" % ((e_s or o_s or ("rc=%d" % rc_s))[-300:])
                if warning:
                    app["warning"] = warning
                try:
                    clear_icon_cache(ctx, template_id=tid, app_name=vars_["name"])
                except Exception:
                    pass
                ctx.add_history("template.install", "%s %s%s" % (tid, vars_["version"], "（已登记，未启动）" if notice else ""), actor)
                ctx.save()
                out = {"ok": True, "app": _app_public(app), "template": _template_public_info(ctx, tpl)}
                if warning:
                    out["warning"] = warning
                if notice:
                    out["notice"] = notice
                prog(phase="done", active=False)
                return 200, out
        except TemplateError as e:
            _rollback_docker(prep, vars_)
            prog(phase="failed", active=False, error=str(e))
            return 500, {"ok": False, "error": str(e)}
        except Exception as e:  # noqa
            _rollback_docker(prep, vars_)
            prog(phase="failed", active=False, error="%s: %s" % (type(e).__name__, e))
            return 500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        finally:
            shutil.rmtree(staging, ignore_errors=True)


def update_template(ctx, tid, actor="ui"):
    with ctx.tpl_lock:
        tpl = find_template(ctx, tid)
        if not tpl:
            return 404, {"ok": False, "error": "未找到应用模板：%s" % tid}
        with ctx.lock:
            app = next((a for a in ctx.state.get("apps", []) if a.get("template") == tid), None)
            stored_inputs = dict((app or {}).get("template_inputs") or {})
            old_ver = (app or {}).get("template_version") or ""
        if not app:
            return 404, {"ok": False, "error": "尚未部署：%s" % tid}
        was_running = bool(app.get("docker")) and _docker_status(app["docker"]).get("active") == "active"
        try:
            vars_, resolved = _resolve_template_vars(tpl, stored_inputs)
        except TemplateError as e:
            return 400, {"ok": False, "error": str(e)}
        staging = _mkstaging(ctx)
        prep = {}
        kind = (tpl.get("install") or {}).get("type") or ""
        prog = _tpl_prog_start(ctx, tid, tpl, "update", "download" if kind == "binary" else "pull")
        try:
            prep = _deploy_template_files(ctx, tpl, vars_, staging, prog=prog) or {}
            prog(phase="icon", label="", index=0, count=0, done=0, total=0)
            icon_path, icon_small_path = _fetch_template_icon(tpl, vars_, vars_["app_dir"], ctx)
            body = _template_app_body(tpl, vars_, icon_path, icon_small_path, prep)
            with ctx.lock:
                code, res = create_app(ctx, body, actor, prog=prog)
                if code != 200:
                    prog(phase="failed", active=False, error=str(res.get("error") or "创建应用失败"))
                    return code, res
                app = find_app(ctx, tpl["name"])
                _mark_template_app(app, tpl, resolved, vars_, prep)
                out = {"ok": True, "app": _app_public(app), "from": old_ver, "to": vars_["version"]}
                warn = _prep_warning(prep)
                if warn:
                    out["warning"] = warn
                unit = app.get("unit") or ""
                if unit:
                    prog(phase="start", label="", index=0, count=0)
                    rc_r, o_r, e_r = sctl("restart", unit)
                    if rc_r != 0:
                        out["warning"] = "文件已更新，但重启服务失败：%s" % (e_r or o_r or ("rc=%d" % rc_r))
                elif app.get("docker") and was_running:
                    # 有 appcenter-cli 时 create_app 已把状态登记为 stopped，用 start 重放完整启动流程；
                    # 否则回退 ctl restart（与原行为一致）
                    act = "start" if _appcenter_cli_path() else "restart"
                    prog(phase="start", label="", index=0, count=0)
                    with ctx.docker_lock:
                        rc_r, o_r, e_r = _docker_app_action(app["name"], app["docker"], act)
                    if rc_r != 0 and not out.get("warning"):
                        out["warning"] = "文件已更新，但重启容器失败：%s" % ((e_r or o_r or ("rc=%d" % rc_r))[-300:])
                try:
                    clear_icon_cache(ctx, template_id=tid, app_name=vars_["name"])
                except Exception:
                    pass
                ctx.add_history("template.update", "%s %s -> %s" % (tid, old_ver or "?", vars_["version"]), actor)
                ctx.save()
                out["app"] = _app_public(app)
                out["template"] = _template_public_info(ctx, tpl)
                if app.get("warning") and not out.get("warning"):
                    out["warning"] = app["warning"]
                prog(phase="done", active=False)
                return 200, out
        except TemplateError as e:
            prog(phase="failed", active=False, error=str(e))
            return 500, {"ok": False, "error": str(e)}
        except Exception as e:  # noqa
            prog(phase="failed", active=False, error="%s: %s" % (type(e).__name__, e))
            return 500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        finally:
            shutil.rmtree(staging, ignore_errors=True)


def uninstall_template(ctx, tid, actor="ui"):
    with ctx.tpl_lock:
        tpl = find_template(ctx, tid)
        if not tpl:
            return 404, {"ok": False, "error": "未找到应用模板：%s" % tid}
        with ctx.lock:
            app = next((a for a in ctx.state.get("apps", []) if a.get("template") == tid), None)
        if not app:
            return 404, {"ok": False, "error": "尚未部署：%s" % tid}
        name = app["name"]
        with ctx.lock:
            code, res = delete_app(ctx, name, actor)
            if code != 200:
                return code, res
        app_dir = os.path.join(TEMPLATE_ROOT, name)
        shutil.rmtree(app_dir, ignore_errors=True)
        with ctx.lock:
            ctx.add_history("template.remove", "%s (%s)" % (tid, name), actor)
            ctx.save()
        return 200, {"ok": True, "removed": name, "template": tid}


# ---------- oxctl 自更新（关于页：从 GitHub 覆盖更新） ----------
def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _self_local_file():
    return os.path.abspath(__file__)


def _self_local_sha():
    try:
        return _sha256_file(_self_local_file())
    except Exception:
        return ""


def _norm_self_mirror(v):
    """GitHub 加速前缀：由用户自行填写（不预留内置地址），oxctl 只做「前缀 + GitHub 原始地址」拼接。
    例：https://gh-proxy.com/ + https://codeload.github.com/... ；留空表示直连。"""
    v = _clean(v, 300).strip()
    if not v:
        return ""
    if not re.match(r"^https?://", v, re.I):
        raise TemplateError("加速地址需以 http:// 或 https:// 开头：%s" % v)
    if not v.endswith("/"):
        v += "/"
    return v


def _self_url(url, mirror=""):
    return (mirror + url) if mirror else url


def _self_remote_info(mirror="", timeout=25):
    """读取 GitHub main 分支：oxctl.py 的 APP_VERSION + 文件 sha256，以及 atom 里最新提交（尽力而为）。
    mirror 为可选的加速前缀（前缀 + 原始 URL）。不用 api.github.com（未认证容易 403 限流）。
    网络失败抛 TemplateError。"""
    mirror = _norm_self_mirror(mirror) if mirror else ""
    raw_url = _self_url(SELF_RAW_BASE + "/app/server/oxctl.py", mirror)
    try:
        with _http_request(raw_url, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise TemplateError("请求 GitHub 失败 HTTP %s：%s" % (e.code, raw_url))
    except Exception as e:
        raise TemplateError("请求 GitHub 失败：%s（%s）" % (e, raw_url))
    m = SELF_VERSION_RE.search(raw.decode("utf-8", "replace"))
    if not m:
        raise TemplateError("GitHub 返回的 oxctl.py 中未找到 APP_VERSION")
    info = {
        "remote_version": m.group(1).strip(),
        "remote_sha256": hashlib.sha256(raw).hexdigest(),
        "commit": "", "commit_title": "", "commit_time": "",
        "mirror": mirror,
    }
    try:
        with _http_request(_self_url(SELF_ATOM_URL, mirror), timeout=timeout, accept="application/atom+xml") as r:
            atom = r.read().decode("utf-8", "replace")
        entries = atom.split("<entry>")
        if len(entries) > 1:
            first = entries[1].split("</entry>")[0]
            mc = re.search(r"Commit/([0-9a-f]{40})", first)
            mt = re.search(r"<title>\s*(.*?)\s*</title>", first, re.S)
            mu = re.search(r"<updated>([^<]+)</updated>", first)
            if mc:
                info["commit"] = mc.group(1)
            if mt:
                info["commit_title"] = html.unescape(re.sub(r"\s+", " ", mt.group(1))).strip()[:200]
            if mu:
                info["commit_time"] = mu.group(1).strip()
    except Exception:
        pass
    return info


def _self_update_view(ctx):
    """当前版本 + 上次检查结果（是否可更新按当前本地文件实时计算，升级后自动变为已是最新）。"""
    last = ctx.state.get("self_update") or {}
    local_sha = _self_local_sha()
    avail, reason = False, ""
    if last.get("remote_version") and _vercmp(last["remote_version"], APP_VERSION) > 0:
        avail, reason = True, "版本更新"
    elif last.get("remote_sha256") and local_sha and last["remote_sha256"] != local_sha:
        avail, reason = True, "main 分支代码有变更"
    return {
        "current_version": APP_VERSION,
        "repo": SELF_REPO,
        "branch": SELF_BRANCH,
        "repo_url": SELF_REPO_URL,
        "checked_at": last.get("checked_at", ""),
        "latest_version": last.get("remote_version", ""),
        "latest_sha256": last.get("remote_sha256", ""),
        "latest_commit": last.get("commit", ""),
        "latest_commit_title": last.get("commit_title", ""),
        "latest_commit_time": last.get("commit_time", ""),
        "update_available": avail,
        "update_reason": reason,
        "mirror": last.get("mirror", ""),
    }


def self_hosted_items(ctx):
    """oxctl 寄生服务快照：托管 systemd 服务 + 注入应用（有 unit 或 docker）。
    它们各自是独立 systemd 单元 / docker 容器，升级 oxctl 不会停止它们；升级后会再次核对。"""
    items = []
    for s in ctx.state.get("services", []):
        st = unit_status(s["unit"])
        items.append({
            "kind": "service", "name": s["name"], "title": s.get("title") or s["name"],
            "unit": s["unit"], "docker": False, "project": "",
            "running": st.get("active") == "active",
        })
    for a in ctx.state.get("apps", []):
        docker = a.get("docker") if isinstance(a.get("docker"), dict) else None
        unit = a.get("unit") or ""
        if docker:
            st = _docker_status(docker)
            items.append({
                "kind": "app", "name": a["name"], "title": a.get("title") or a["name"],
                "unit": "", "docker": True, "project": docker.get("project") or a["name"],
                "running": st.get("active") == "active",
            })
        elif unit:
            st = unit_status(unit)
            items.append({
                "kind": "app", "name": a["name"], "title": a.get("title") or a["name"],
                "unit": unit, "docker": False, "project": "",
                "running": st.get("active") == "active",
            })
    return items


def _upgrade_job_path(ctx):
    return os.path.join(ctx.data_dir, UPGRADE_JOB_FILE)


def _read_upgrade_job(ctx):
    try:
        d = json.load(open(_upgrade_job_path(ctx), "r", encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _log_tail(path, max_lines=60, max_chars=6000):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        return "\n".join(lines[-max_lines:])[-max_chars:]
    except Exception:
        return ""


def self_update_status(ctx):
    view = _self_update_view(ctx)
    job = _read_upgrade_job(ctx)
    view["job"] = {
        "state": job.get("state", "idle"),
        "started_at": job.get("started_at", ""),
        "finished_at": job.get("finished_at", ""),
        "from_version": job.get("from_version", ""),
        "to_version": job.get("to_version", ""),
        "commit": job.get("commit", ""),
        "commit_title": job.get("commit_title", ""),
        "rc": job.get("rc"),
        "error": job.get("error", ""),
        "hosted_before": job.get("hosted_before", []),
        "stopped_after": job.get("stopped_after", []),
        "hosted_checked": bool(job.get("hosted_checked")),
        "log_tail": _log_tail(os.path.join(ctx.data_dir, UPGRADE_LOG_FILE)) if job else "",
    }
    view["hosted"] = self_hosted_items(ctx)
    view["progress"] = _upgrade_progress_view(ctx)
    return view


def _upgrade_progress_view(ctx):
    p = ctx.upgrade_progress
    if not isinstance(p, dict):
        return None
    now = time.time()
    return {
        "active": bool(p.get("active")),
        "phase": p.get("phase", ""),
        "bytes": int(p.get("bytes") or 0),
        "total": int(p.get("total") or 0),
        "stalled_sec": round(max(0.0, now - float(p.get("updated_at") or now)), 1),
        "elapsed_sec": round(max(0.0, now - float(p.get("started_at") or now)), 1),
        "error": p.get("error", ""),
    }


def check_self_update(ctx, body=None, actor="ui"):
    body = body if isinstance(body, dict) else {}
    try:
        mirror = _norm_self_mirror(body.get("mirror", ""))
        info = _self_remote_info(mirror)
    except TemplateError as e:
        return 502, {"ok": False, "error": str(e)}
    with ctx.lock:
        cached = dict(ctx.state.get("self_update") or {})
        cached.update(info)
        cached["checked_at"] = now_str()
        ctx.state["self_update"] = cached
        view = _self_update_view(ctx)
        detail = "当前 v%s，GitHub v%s%s%s" % (
            APP_VERSION, info["remote_version"],
            ("（%s）" % info["commit"][:7]) if info.get("commit") else "",
            ("，加速 %s" % mirror) if mirror else "")
        ctx.add_history("self.check", detail + ("：有更新" if view["update_available"] else "：已是最新"), actor)
        ctx.save()
    hosted = self_hosted_items(ctx)
    return 200, {"ok": True, **view, "hosted": hosted}


def _self_extract_tarball(tgz, dest):
    """解压 GitHub codeload tar.gz（去掉顶层目录），返回源码根目录。"""
    os.makedirs(dest, exist_ok=True)
    total = 0
    with tarfile.open(tgz, "r:gz") as tf:
        for m in tf.getmembers():
            name = m.name[2:] if m.name.startswith("./") else m.name
            parts = name.split("/", 1)
            if len(parts) < 2 or not parts[1]:
                continue
            rel = parts[1]
            if rel.startswith("/") or ".." in rel.split("/"):
                raise TemplateError("压缩包内路径非法：%s" % m.name)
            target = os.path.join(dest, rel)
            if m.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            if not m.isfile():
                continue
            total += m.size
            if total > 200 * 1024 * 1024:
                raise TemplateError("压缩包解压后过大")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            f = tf.extractfile(m)
            if f is None:
                continue
            with open(target, "wb") as out:
                shutil.copyfileobj(f, out)
            os.chmod(target, 0o755 if (m.mode & 0o111) else 0o644)
    return dest


def _self_validate_source(src):
    for rel in SELF_SOURCE_FILES:
        if not os.path.isfile(os.path.join(src, rel)):
            raise TemplateError("下载的源码缺少文件：%s" % rel)
    try:
        with open(os.path.join(src, "app/server/oxctl.py"), "r", encoding="utf-8", errors="replace") as f:
            head = f.read(20000)
    except Exception as e:
        raise TemplateError("读取下载的 oxctl.py 失败：%s" % e)
    m = SELF_VERSION_RE.search(head)
    if not m:
        raise TemplateError("下载的 oxctl.py 中未找到 APP_VERSION")
    return m.group(1).strip()


_SELF_UPGRADE_RUNNER = r'''#!/bin/bash
# oxctl 自更新执行脚本：由 oxctl 通过 systemd-run 以独立单元（oxctl-upgrade.service）启动，
# 因此 deploy/install.sh 重启 oxctl.service 时不会把本脚本一起杀掉。
set -u
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
DATA=__DATA__
SRC=__SRC__
LOG="$DATA/upgrade.log"
ts() { date '+%Y-%m-%d %H:%M:%S'; }
echo "[$(ts)] ===== oxctl 覆盖更新开始：v__FROM__ -> v__TO__ (__COMMIT__) =====" >> "$LOG"
sleep 1.5
# 统一 LF（仓库若经 Windows 检出可能带 CRLF，bash 会报 pipefail\r: invalid option name）
sed -i 's/\r$//' "$SRC/deploy/install.sh" "$SRC/deploy/oxctl.service" "$SRC/app/server/oxctl-cli" 2>/dev/null || true
echo "[$(ts)] 执行 deploy/install.sh" >> "$LOG"
bash "$SRC/deploy/install.sh" >> "$LOG" 2>&1
rc=$?
echo "[$(ts)] install.sh 退出码：$rc" >> "$LOG"
python3 - "$DATA" "$rc" "$SRC" >> "$LOG" 2>&1 <<'PYEOF'
import json, os, shutil, subprocess, sys, time
data, rc, src = sys.argv[1], int(sys.argv[2]), sys.argv[3]
jp = os.path.join(data, "upgrade-state.json")
try:
    job = json.load(open(jp, "r", encoding="utf-8"))
except Exception:
    job = {}
def run(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace").strip()
    except Exception as e:
        return 1, str(e)
stopped = []
checked = 0
for it in job.get("hosted_before") or []:
    if not it.get("running"):
        continue
    now_running = None
    if it.get("unit"):
        r, out = run(["systemctl", "is-active", it["unit"]])
        now_running = (out == "active")
        checked += 1
    elif it.get("docker") and it.get("project"):
        r, out = run([shutil.which("docker") or "docker", "ps", "-q",
                      "--filter", "label=com.docker.compose.project=%s" % it["project"],
                      "--filter", "status=running"])
        if r == 0:
            now_running = bool(out.strip())
            checked += 1
    if now_running is False:
        stopped.append({"kind": it.get("kind"), "name": it.get("name"), "title": it.get("title"),
                        "unit": it.get("unit", ""), "project": it.get("project", "")})
job["state"] = "done" if rc == 0 else "failed"
job["rc"] = rc
job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
job["stopped_after"] = stopped
job["hosted_checked"] = True
job["history_logged"] = False
if rc != 0:
    job["error"] = "install.sh 退出码 %d（详见 upgrade.log）" % rc
tmp = jp + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(job, f, ensure_ascii=False, indent=2)
os.replace(tmp, jp)
shutil.rmtree(src, ignore_errors=True)
print("[finish] state=%s rc=%s 核对托管服务=%d 未运行=%d" % (job["state"], rc, checked, len(stopped)))
PYEOF
exit $rc
'''


def _upgrade_runner_script(data_dir, src, from_ver, to_ver, commit_short):
    return (_SELF_UPGRADE_RUNNER
            .replace("__DATA__", shlex.quote(data_dir))
            .replace("__SRC__", shlex.quote(src))
            .replace("__FROM__", from_ver)
            .replace("__TO__", to_ver)
            .replace("__COMMIT__", commit_short or "latest"))


def upgrade_self(ctx, body=None, actor="ui"):
    """从 GitHub main 下载源码覆盖更新 oxctl：同步完成下载/校验/启动，实际安装由独立
    systemd 单元执行（会重启 oxctl，当前请求返回后服务才停）。body.mirror 为可选加速前缀。"""
    body = body if isinstance(body, dict) else {}
    if not _is_root():
        return 403, {"ok": False, "error": "升级需要 root 权限（oxctl.service 以 root 运行）"}
    try:
        mirror = _norm_self_mirror(body.get("mirror", ""))
    except TemplateError as e:
        return 400, {"ok": False, "error": str(e)}
    with ctx.upg_lock:
        rc, out, _err = run(["systemctl", "is-active", "oxctl-upgrade.service"], timeout=10)
        if rc == 0 and out.strip() in ("active", "activating", "deactivating"):
            return 409, {"ok": False, "error": "已有升级任务正在执行，请等待完成"}
        prog = {"active": True, "phase": "download", "bytes": 0, "total": 0,
                "updated_at": time.time(), "started_at": time.time(), "error": ""}
        with ctx.lock:
            ctx.upgrade_progress = prog

        def _prog(phase=None, done=None, total=None, active=None, error=None):
            with ctx.lock:
                if phase is not None:
                    prog["phase"] = phase
                if done is not None:
                    prog["bytes"] = done
                if total is not None:
                    prog["total"] = total
                if active is not None:
                    prog["active"] = active
                if error is not None:
                    prog["error"] = error
                prog["updated_at"] = time.time()

        tmp_base = os.path.join(ctx.data_dir, "tmp")
        os.makedirs(tmp_base, exist_ok=True)
        for nm in os.listdir(tmp_base):
            if nm.startswith("oxctl-self-"):
                shutil.rmtree(os.path.join(tmp_base, nm), ignore_errors=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        stage = os.path.join(tmp_base, "oxctl-self-" + stamp)
        os.makedirs(stage, exist_ok=True)
        tgz = os.path.join(stage, "src.tar.gz")
        try:
            _http_download(_self_url(SELF_TARBALL_URL, mirror), tgz, timeout=120,
                           progress=lambda done, total: _prog(done=done, total=total))
            _prog(phase="prepare")
            src = _self_extract_tarball(tgz, os.path.join(stage, "src"))
            remote_ver = _self_validate_source(src)
        except TemplateError as e:
            _prog(phase="failed", active=False, error=str(e))
            shutil.rmtree(stage, ignore_errors=True)
            return 502, {"ok": False, "error": str(e)}
        remote_sha = _sha256_file(os.path.join(src, "app/server/oxctl.py"))
        last = ctx.state.get("self_update") or {}
        known = bool(remote_sha) and last.get("remote_sha256") == remote_sha
        commit = last.get("commit", "") if known else ""
        commit_title = last.get("commit_title", "") if known else ""
        hosted = self_hosted_items(ctx)
        job = {
            "state": "running", "started_at": now_str(), "finished_at": "",
            "actor": actor,
            "from_version": APP_VERSION, "to_version": remote_ver,
            "commit": commit, "commit_title": commit_title,
            "rc": None, "error": "",
            "mirror": mirror,
            "hosted_before": hosted, "stopped_after": [], "hosted_checked": False,
            "history_logged": True,
        }
        _write_json_atomic(_upgrade_job_path(ctx), job)
        try:
            open(os.path.join(ctx.data_dir, UPGRADE_LOG_FILE), "w", encoding="utf-8").close()
        except Exception:
            pass
        with ctx.lock:
            ctx.state["self_update"] = {
                "checked_at": now_str(),
                "remote_version": remote_ver,
                "remote_sha256": remote_sha,
                "commit": commit,
                "commit_title": commit_title,
                "commit_time": last.get("commit_time", "") if known else "",
                "mirror": mirror,
            }
            ctx.save()
        runner = os.path.join(stage, "run-upgrade.sh")
        with open(runner, "w", encoding="utf-8", newline="\n") as f:
            f.write(_upgrade_runner_script(ctx.data_dir, src, APP_VERSION, remote_ver, commit[:7]))
        os.chmod(runner, 0o755)
        _prog(phase="starting")
        rc, out, err = run(["systemd-run", "--unit=oxctl-upgrade", "--collect", "--quiet",
                            "--description=oxctl self upgrade",
                            "--setenv=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                            "/bin/bash", runner], timeout=15)
        if rc != 0:
            job.update({"state": "failed", "finished_at": now_str(), "rc": rc, "history_logged": True,
                        "error": "启动升级任务失败：%s" % (err or out or "systemd-run failed")})
            _write_json_atomic(_upgrade_job_path(ctx), job)
            _prog(phase="failed", active=False, error=job["error"])
            return 500, {"ok": False, "error": job["error"]}
        _prog(phase="started", active=False)
        running_hosted = [h for h in hosted if h.get("running")]
        note = ""
        if running_hosted:
            note = ("升级只重启 oxctl 自身；%d 个运行中的 oxctl 托管/注入服务不会被停止，升级完成后会自动核对并在页面提示。"
                    % len(running_hosted))
        with ctx.lock:
            ctx.add_history("self.upgrade.start", "v%s -> v%s，已开始覆盖更新" % (APP_VERSION, remote_ver), actor)
            view = self_update_status(ctx)
        return 200, {
            "ok": True, "started": True, "from_version": APP_VERSION, "to_version": remote_ver,
            "commit": commit, "commit_title": commit_title, "note": note,
            "hosted": hosted, "update": view,
        }


def _reconcile_upgrade_history(ctx):
    """升级任务结束后（由独立 systemd 单元写入 upgrade-state.json）补记一条操作历史，只记一次。"""
    job = _read_upgrade_job(ctx)
    if job.get("state") not in ("done", "failed") or job.get("history_logged"):
        return
    ok = job.get("state") == "done"
    stopped = job.get("stopped_after") or []
    detail = "v%s -> v%s（%s）" % (job.get("from_version") or "?", job.get("to_version") or "?", job.get("commit", "")[:7] or "main")
    if ok:
        detail += "；核对托管服务 %d 个，未运行 %d 个" % (
            len([h for h in (job.get("hosted_before") or []) if h.get("running")]), len(stopped))
        if stopped:
            detail += "：" + "、".join((s.get("title") or s.get("name") or "?") for s in stopped)
    else:
        detail += "；" + (job.get("error") or "升级失败")
    with ctx.lock:
        job["history_logged"] = True
        try:
            _write_json_atomic(_upgrade_job_path(ctx), job)
        except Exception:
            pass
        ctx.add_history("self.upgrade.done" if ok else "self.upgrade.failed", detail, job.get("actor") or "system")


def build_state(ctx):
    return {
        "ok": True,
        "app": {
            "name": APP_NAME,
            "version": APP_VERSION,
            "data_dir": ctx.data_dir,
            "appdest": ctx.appdest,
            "tcp": ctx.tcp_addr,
            "socket": ctx.socket_path,
            "api_token": ctx.token,
            "route": "/oxctl/",
        },
        "system": system_info(ctx),
        "stats": system_stats(ctx),
        "services": list_services(ctx),
        "apps": list_apps(ctx),
        "templates": list_templates(ctx),
        "guard": guard_status(ctx),
        "update": self_update_status(ctx),
        "history": ctx.state["history"][-20:][::-1],
    }


def help_payload(ctx):
    return {
        "ok": True,
        "name": APP_NAME,
        "version": APP_VERSION,
        "auth": "请求头 %s: <token>（token 位于 /var/lib/oxctl/api.token，或由 oxctl-cli 自动读取）；nginx 注入的 /oxctl/ 入口经 unix socket 免 token" % TOKEN_HEADER,
        "base": "http://127.0.0.1:16767",
        "endpoints": [
            {"method": "GET", "path": "/api/state", "desc": "总览：服务、拦截状态、外联快照"},
            {"method": "GET", "path": "/api/guard", "desc": "系统控制状态：mode（off 禁用/hosts/firewall）、分组（含 scope 受限应用、impact 影响、domains/details、IP）与 hosts/nftables 状态"},
            {"method": "POST", "path": "/api/guard", "desc": "切换模式或分组开关，body 如 {\"mode\":\"firewall\"} 或 {\"telemetry\":true}；mode: off 禁用 / hosts / firewall（含 Hosts + nftables）"},
            {"method": "POST", "path": "/api/services", "desc": "新建 systemd 服务并启动，body: {\"name\":\"demo\",\"title\":\"演示\",\"exec\":\"/usr/bin/sleep 3600\",\"workdir\":\"/\",\"user\":\"root\",\"restart\":\"on-failure\",\"enabled\":true}"},
            {"method": "POST", "path": "/api/services/{name}/action", "desc": "启停/重启/启用/禁用，body: {\"action\":\"start|stop|restart|enable|disable\"}"},
            {"method": "GET", "path": "/api/services/{name}/logs?lines=100", "desc": "journalctl 日志（name 可为托管服务名/unit、已登记单元、注入应用名或 oxapp-* 单元）"},
            {"method": "DELETE", "path": "/api/services/{name}", "desc": "删除 oxctl 创建的服务（停用并移除 unit）"},
            {"method": "POST", "path": "/api/adopt", "desc": "登记已有 systemd 单元显示在面板，body: {\"unit\":\"docker.service\",\"title\":\"Docker\"}"},
            {"method": "DELETE", "path": "/api/adopt/{unit}", "desc": "取消登记（不改动系统单元）"},
            {"method": "GET", "path": "/api/systemd/units", "desc": "可登记的系统 systemd 服务单元列表（已排除已登记单元与 oxctl 自身）"},
            {"method": "GET", "path": "/api/apps", "desc": "已注入的三方应用列表（不走 fpk）"},
            {"method": "POST", "path": "/api/apps", "desc": "注入三方应用并写入桌面入口，body: {\"name\":\"demo\",\"title\":\"Demo\",\"target\":\"http://127.0.0.1:8080\"}；也可用 static 指定静态目录，exec 自动建 oxapp-<name>.service"},
            {"method": "POST", "path": "/api/apps/{name}/action", "desc": "应用启停：systemd 应用 start|stop|restart|enable|disable；docker 应用 start|stop|restart（docker compose）"},
            {"method": "DELETE", "path": "/api/apps/{name}", "desc": "移除桌面入口、路由与 oxctl 创建的 unit"},
            {"method": "GET", "path": "/api/icon/{tpl|app}/{id}", "desc": "应用图标：服务端联网拉取官方图标并缓存到数据目录 icons/，失败返回 404（前端不显示）"},
            {"method": "GET", "path": "/api/templates", "desc": "应用模板列表（含安装状态、可更新版本）"},
            {"method": "POST", "path": "/api/templates/check", "desc": "检查上游最新版本（GitHub Release / 版本 JSON）"},
            {"method": "GET", "path": "/api/templates/install/progress", "desc": "模板部署/更新实时进度（阶段 phase、当前下载文件、已下载 bytes/total、停滞秒数），供部署按钮内显示"},
            {"method": "POST", "path": "/api/templates/{id}/install", "desc": "按模板部署为 fnOS 原生应用，body: {\"inputs\":{\"port\":\"11211\"}}"},
            {"method": "POST", "path": "/api/templates/{id}/update", "desc": "按模板当前版本重新部署并重启（保留数据与输入参数）"},
            {"method": "DELETE", "path": "/api/templates/{id}", "desc": "卸载模板应用（移除应用、服务、数据目录与模板文件）"},
            {"method": "GET", "path": "/api/update", "desc": "oxctl 自更新状态：当前/最新版本、升级任务结果、oxctl 托管/注入服务快照"},
            {"method": "GET", "path": "/api/upgrade/progress", "desc": "自更新实时进度（阶段 phase、已下载 bytes/total、stalled_sec 停滞秒数），供关于页按钮内显示"},
            {"method": "POST", "path": "/api/update/check", "desc": "检查 GitHub main 分支最新版本与提交（读取 raw 文件 + atom，不用 API 限流），body: {\"mirror\":\"https://gh-proxy.com/\"}（可选 GitHub 加速前缀：前缀 + 原始地址拼接，留空直连）"},
            {"method": "POST", "path": "/api/upgrade", "desc": "从 GitHub main 下载源码覆盖更新 oxctl（保留数据目录；只重启 oxctl 自身，结束后自动核对托管服务），body: {\"mirror\":\"\"}"},
            {"method": "WS", "path": "/websocket?type=main", "desc": "原生 WebSocket 实时通知（同 fnOS 官方协议）：心跳 {\"req\":\"ping\"} -> {\"res\":\"pong\"}；变更推送 {\"notify\":[\"oxctl.state\"]}"},
        ],
        "cli": "oxctl-cli state | add <name> <exec> [title] [workdir] | action <name> <start|stop|restart|enable|disable> | rm <name> | adopt <unit> [title] | apps | app-add <name> <title> <target> [--icon=] [--unit=] [--exec=] [--static=] | app-action <name> <op> | app-rm <name> | templates | tpl-check | tpl-install <id> [key=value ...] | tpl-update <id> | tpl-rm <id> | upgrade-check [mirror] | upgrade [mirror] | guard <group> <on|off> | guard mode <off|hosts|firewall> | logs <name> [lines] | help",
        "example_curl": "curl -s -H 'X-OxCtl-Token: $(cat /var/lib/oxctl/api.token)' http://127.0.0.1:16767/api/state",
    }


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "oxctl/" + APP_VERSION
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # 精简访问日志到数据目录
        try:
            self.server.ctx.log("%s %s" % (self.address_string(), fmt % args))
        except Exception:
            pass

    # --- helpers ---
    def _ctx(self):
        return self.server.ctx

    def _strip_prefix(self):
        u = urlparse(self.path)
        path = u.path
        if path == "/app/oxctl":
            path = "/"
        elif path.startswith("/app/oxctl/"):
            path = path[len("/app/oxctl"):]
        return path, parse_qs(u.query)

    def _authed(self, query):
        srv = self.server
        if getattr(srv, "is_unix", False):
            return True
        tok = self.headers.get(TOKEN_HEADER, "") or ""
        if not tok:
            a = self.headers.get("Authorization", "")
            if a.startswith("Bearer "):
                tok = a[7:]
            elif a.startswith("trim "):
                tok = a[5:]
        if not tok:
            tok = (query.get("token") or [""])[0]
        if not tok:
            m = re.search(r"oxctl_token=([^;]+)", self.headers.get("Cookie", ""))
            tok = m.group(1) if m else ""
        try:
            return secrets.compare_digest(tok.strip(), srv.ctx.token)
        except Exception:
            return False

    def _actor(self):
        return _clean(self.headers.get("X-OxCtl-Actor", ""), 40) or ("ai" if self.headers.get(TOKEN_HEADER) else "ui")

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        if n > 2 * 1024 * 1024:
            return None
        raw = self.rfile.read(n)
        try:
            d = json.loads(raw.decode("utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return None

    def _json(self, code, obj):
        self._last_code = code
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _icon(self, kind, key):
        ctx = self._ctx()
        code, data, mime = get_icon(ctx, kind, key)
        if code != 200 or not data:
            return self._json(404, {"ok": False, "error": "icon not available"})
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, name, ctype):
        p = os.path.join(self.server.ctx.www_dir, name)
        if not os.path.isfile(p):
            return self._json(404, {"ok": False, "error": "not found"})
        b = open(p, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(b)

    # ---------- 注入应用的内容分发（静态目录 / 反向代理） ----------
    def _serve_app(self, method, path):
        ctx = self._ctx()
        rest = path[len(APP_ROUTE_PREFIX):]
        name, _, sub = rest.partition("/")
        app = find_app(ctx, unquote(name))
        if not app:
            return self._json(404, {"ok": False, "error": "app not found"})
        if app.get("static") and os.path.isdir(app["static"]):
            return self._serve_app_static(method, app, sub)
        if not app.get("target"):
            return self._json(404, {"ok": False, "error": "app has no target"})
        return self._proxy_app(method, app, sub)

    def _serve_app_static(self, method, app, sub):
        root = os.path.realpath(app["static"])
        raw = unquote(sub or "")
        full = os.path.realpath(os.path.join(root, raw.lstrip("/")))
        if not (full == root or full.startswith(root + os.sep)):
            return self._json(403, {"ok": False, "error": "forbidden"})
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if not os.path.isfile(full) and not os.path.splitext(raw)[1]:
            full = os.path.join(root, "index.html")  # SPA 回退
        if not os.path.isfile(full):
            return self._json(404, {"ok": False, "error": "not found"})
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        data = open(full, "rb").read()
        if ctype.startswith("text/") or "javascript" in ctype or "json" in ctype:
            try:
                txt = data.decode("utf-8")
                data = _rewrite_root_urls(txt, APP_ROUTE_PREFIX + app["name"] + "/").encode("utf-8")
            except Exception:
                pass
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(data)

    def _proxy_app(self, method, app, sub):
        base = urlparse(app["target"])
        host = base.hostname
        if not host:
            return self._json(502, {"ok": False, "error": "invalid target"})
        port = base.port or (443 if base.scheme == "https" else 80)
        qs = urlparse(self.path).query
        bpath = base.path.rstrip("/")
        sub = unquote(sub or "")
        if sub in ("", "/") and bpath:
            upath = bpath  # target 自带路径（如 /ready）时根请求直达该路径
        else:
            upath = bpath + "/" + sub.lstrip("/")
        if not upath.startswith("/"):
            upath = "/" + upath
        if qs:
            upath += "?" + qs
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        body = None
        if n > 0 and method not in ("GET", "HEAD"):
            body = self.rfile.read(n)
        headers = {}
        for k, v in self.headers.items():
            if k.lower() in ("host", "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
                             "te", "trailers", "transfer-encoding", "upgrade", "accept-encoding", "content-length"):
                continue
            headers[k] = v
        headers["Host"] = base.netloc
        headers["Accept-Encoding"] = "identity"
        xff = self.headers.get("X-Forwarded-For") or ""
        try:
            client_ip = self.client_address[0] if self.client_address else ""
        except Exception:
            client_ip = ""
        headers["X-Forwarded-For"] = ((xff + ", ") if xff else "") + client_ip
        headers["X-Forwarded-Prefix"] = APP_ROUTE_PREFIX + app["name"]
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn = None
        try:
            if base.scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=60)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=60)
            conn.request(method, upath, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
            ctype = r.getheader("Content-Type") or "application/octet-stream"
            enc = (r.getheader("Content-Encoding") or "").lower()
            prefix = APP_ROUTE_PREFIX + app["name"] + "/"
            if not enc and (ctype.startswith("text/") or "javascript" in ctype or "json" in ctype):
                try:
                    data = _rewrite_root_urls(data.decode("utf-8"), prefix).encode("utf-8")
                except Exception:
                    pass
            self.send_response(r.status)
            for k, v in r.getheaders():
                kl = k.lower()
                if kl in ("connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding", "x-frame-options"):
                    continue  # 入口以 iframe 嵌在fnOS桌面里，去掉上游的 X-Frame-Options
                if kl == "content-security-policy":
                    v = re.sub(r"(?i)(^|;)\s*frame-ancestors[^;]*", "", v).strip(" ;")
                    if not v:
                        continue
                if kl == "location" and v.startswith("/") and not v.startswith("/" + APP_ROUTE_PREFIX.strip("/") + "/" + app["name"]):
                    v = "/oxapp/%s%s" % (app["name"], v)
                self.send_header(k, v)
            if r.getheader("Content-Encoding"):
                self.send_header("Content-Encoding", r.getheader("Content-Encoding"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(data)
        except Exception as e:
            return self._json(502, {"ok": False, "error": "upstream error: %s: %s" % (type(e).__name__, e)})
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass

    def _handle_websocket(self):
        """原生 WebSocket 握手与消息循环；协议与 fnOS 官方 /websocket?type=main 一致。"""
        ctx = self._ctx()
        query = parse_qs(urlparse(self.path).query)
        if not self._authed(query):
            return self._json(401, {"ok": False, "error": "unauthorized"})
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key or self.headers.get("Sec-WebSocket-Version", "") != "13":
            return self._json(400, {"ok": False, "error": "invalid websocket handshake"})
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("utf-8")).digest()).decode("ascii")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        client = WsClient(self.wfile)
        ctx.hub.add(client)
        frags, frag_op = [], 0
        try:
            while True:
                self.connection.settimeout(50)
                try:
                    fin, opcode, data = _ws_recv(self.rfile)
                except socket.timeout:
                    client.send(_ws_frame(0x9))  # 标准 ping 帧保活
                    continue
                if opcode == 0x8:  # close
                    try:
                        client.send(_ws_frame(0x8, data[:2]))
                    except Exception:
                        pass
                    break
                if opcode == 0x9:  # ping
                    client.send(_ws_frame(0xA, data))
                    continue
                if opcode == 0xA:  # pong
                    continue
                if opcode in (0x1, 0x2):
                    frags, frag_op = [data], opcode
                elif opcode == 0x0 and frags:
                    frags.append(data)
                else:
                    continue
                if not fin:
                    continue
                payload = b"".join(frags)
                first_op = frag_op
                frags, frag_op = [], 0
                if first_op != 0x1:
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                req = msg.get("req")
                if req == "ping":  # 与官方前端心跳一致：{"req":"ping"} -> {"res":"pong"}
                    client.send(_ws_frame(0x1, '{"res":"pong"}'))
                elif req == "state":
                    with ctx.lock:
                        st = build_state(ctx)
                    client.send(_ws_frame(0x1, json.dumps(
                        {"reqid": msg.get("reqid"), "result": "success", "state": st}, ensure_ascii=False)))
        except (EOFError, socket.timeout, OSError, ValueError):
            pass
        finally:
            ctx.hub.remove(client)
        return None

    def _dispatch(self, method):
        r = self._dispatch_inner(method)
        if method in ("POST", "DELETE") and getattr(self, "_last_code", 0) < 400:
            try:
                self._ctx().hub.broadcast_state()
            except Exception:
                pass
        return r

    def _dispatch_inner(self, method):
        ctx = self._ctx()
        path, query = self._strip_prefix()
        try:
            if method == "GET" and path == "/websocket" and self.headers.get("Upgrade", "").lower() == "websocket":
                return self._handle_websocket()
            if path.startswith(APP_ROUTE_PREFIX) and method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
                return self._serve_app(method, path)
            if method == "GET":
                if path in ("/", "/index.html"):
                    return self._file("index.html", "text/html; charset=utf-8")
                if path == "/app.js":
                    return self._file("app.js", "application/javascript; charset=utf-8")
                if path == "/style.css":
                    return self._file("style.css", "text/css; charset=utf-8")
                if path in ("/icon.png", "/favicon.ico"):
                    return self._file("icon.png", "image/png")
                if path == "/api/health":
                    return self._json(200, {"ok": True, "app": APP_NAME, "version": APP_VERSION})
                if path == "/api/help":
                    return self._json(200, help_payload(ctx))
                if not self._authed(query):
                    return self._json(401, {"ok": False, "error": "unauthorized", "hint": "需要 %s 请求头或 ?token=" % TOKEN_HEADER})
                m = re.match(r"^/api/icon/(tpl|app)/([^/]+)$", path)
                if m:
                    return self._icon(m.group(1), unquote(m.group(2)))
                if path == "/api/state":
                    with ctx.lock:
                        return self._json(200, build_state(ctx))
                if path == "/api/apps":
                    with ctx.lock:
                        return self._json(200, {"ok": True, "apps": list_apps(ctx)})
                if path == "/api/templates":
                    with ctx.lock:
                        return self._json(200, {"ok": True, "templates": list_templates(ctx)})
                if path == "/api/templates/install/progress":
                    return self._json(200, {"ok": True, "progress": _tpl_progress_view(ctx)})
                if path == "/api/guard":
                    return self._json(200, {"ok": True, **guard_status(ctx)})
                if path == "/api/update":
                    with ctx.lock:
                        return self._json(200, {"ok": True, **self_update_status(ctx)})
                if path == "/api/upgrade/progress":
                    with ctx.lock:
                        return self._json(200, {"ok": True, "progress": _upgrade_progress_view(ctx)})
                if path == "/api/systemd/units":
                    code, res = list_adoptable_units(ctx)
                    return self._json(code, res)
                m = re.match(r"^/api/services/([^/]+)/logs$", path)
                if m:
                    lines = (query.get("lines") or ["80"])[0]
                    try:
                        lines = int(lines)
                    except ValueError:
                        lines = 80
                    code, res = service_logs(ctx, m.group(1), lines)
                    return self._json(code, res)
                return self._json(404, {"ok": False, "error": "unknown endpoint", "path": path})

            if method == "POST":
                if not self._authed(query):
                    return self._json(401, {"ok": False, "error": "unauthorized"})
                body = self._body()
                if body is None:
                    return self._json(400, {"ok": False, "error": "invalid json body"})
                actor = self._actor()
                if path == "/api/services":
                    with ctx.lock:
                        code, res = create_service(ctx, body, actor)
                    return self._json(code, res)
                m = re.match(r"^/api/services/([^/]+)/action$", path)
                if m:
                    with ctx.lock:
                        code, res = action_service(ctx, m.group(1), _clean(body.get("action")).lower(), actor)
                    return self._json(code, res)
                if path == "/api/apps":
                    with ctx.lock:
                        code, res = create_app(ctx, body, actor)
                        ctx.save()
                    return self._json(code, res)
                m = re.match(r"^/api/apps/([^/]+)/action$", path)
                if m:
                    with ctx.lock:
                        code, res = action_app(ctx, unquote(m.group(1)), _clean(body.get("action")).lower(), actor)
                    return self._json(code, res)
                if path == "/api/adopt":
                    with ctx.lock:
                        code, res = adopt_service(ctx, body, actor)
                        ctx.save()
                    return self._json(code, res)
                if path == "/api/guard":
                    if "mode" in body and str(body.get("mode") or "").strip().lower() not in GUARD_MODES:
                        return self._json(400, {"ok": False, "error": "mode 仅支持 off / hosts / firewall"})
                    with ctx.lock:
                        res = apply_guard(ctx, body, actor)
                    return self._json(200, {"ok": True, **res})
                if path == "/api/guard/apply":
                    with ctx.lock:
                        res = apply_guard(ctx, None, actor)
                    return self._json(200, {"ok": True, **res})
                if path == "/api/update/check":
                    code, res = check_self_update(ctx, body, actor)
                    return self._json(code, res)
                if path == "/api/upgrade":
                    code, res = upgrade_self(ctx, body, actor)
                    return self._json(code, res)
                if path == "/api/templates/check":
                    code, res = check_template_updates(ctx, actor)
                    return self._json(code, res)
                m = re.match(r"^/api/templates/([^/]+)/install$", path)
                if m:
                    inputs = body.get("inputs") if isinstance(body.get("inputs"), dict) else {}
                    code, res = install_template(ctx, unquote(m.group(1)), inputs, actor)
                    return self._json(code, res)
                m = re.match(r"^/api/templates/([^/]+)/update$", path)
                if m:
                    code, res = update_template(ctx, unquote(m.group(1)), actor)
                    return self._json(code, res)
                return self._json(404, {"ok": False, "error": "unknown endpoint", "path": path})

            if method == "DELETE":
                if not self._authed(query):
                    return self._json(401, {"ok": False, "error": "unauthorized"})
                actor = self._actor()
                m = re.match(r"^/api/services/([^/]+)$", path)
                if m:
                    with ctx.lock:
                        code, res = delete_service(ctx, m.group(1), actor)
                    return self._json(code, res)
                m = re.match(r"^/api/apps/([^/]+)$", path)
                if m:
                    with ctx.lock:
                        code, res = delete_app(ctx, unquote(m.group(1)), actor)
                        ctx.save()
                    return self._json(code, res)
                m = re.match(r"^/api/templates/([^/]+)$", path)
                if m:
                    code, res = uninstall_template(ctx, unquote(m.group(1)), actor)
                    return self._json(code, res)
                m = re.match(r"^/api/adopt/(.+)$", path)
                if m:
                    with ctx.lock:
                        code, res = unadopt_service(ctx, m.group(1), actor)
                        ctx.save()
                    return self._json(code, res)
                return self._json(404, {"ok": False, "error": "unknown endpoint", "path": path})

            return self._json(405, {"ok": False, "error": "method not allowed"})
        except Exception as e:
            try:
                ctx.log("ERROR %s %s: %s\n%s" % (method, path, e, traceback.format_exc()))
            except Exception:
                pass
            return self._json(500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Allow", "GET, POST, DELETE, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()


class UnixHTTPServer(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True
    is_unix = True

    def get_request(self):
        req, _addr = self.socket.accept()
        return req, ("unix", 0)


class TCPHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    is_unix = False


def _watch_units(ctx, stop_evt):
    """低频检查已登记 systemd 单元签名，外部启停时经 WebSocket 推送 notify。"""
    while not stop_evt.is_set():
        stop_evt.wait(8)
        if stop_evt.is_set():
            break
        try:
            _reconcile_upgrade_history(ctx)
        except Exception:
            pass
        try:
            with ctx.lock:
                units = sorted(
                    {s["unit"] for s in ctx.state.get("services", [])}
                    | {a["unit"] for a in ctx.state.get("adopted", [])}
                    | {a["unit"] for a in ctx.state.get("apps", []) if a.get("unit")}
                )
            sig = tuple((u, tuple(unit_status(u).get(k) for k in
                                  ("active", "sub", "enabled", "pid", "restarts", "exists"))) for u in units)
            if ctx.hub.unit_sig is None:
                ctx.hub.unit_sig = sig
            elif sig != ctx.hub.unit_sig:
                ctx.hub.unit_sig = sig
                ctx.hub.broadcast_state()
        except Exception:
            pass


def _watch_docker_apps(ctx, stop_evt):
    """低频对齐 docker 应用的实际容器状态与 fnOS appcenter 记录/桌面入口。

    fnOS Docker(Compose) 页面直接启停容器不经过 oxctl：容器退出后 appcenter 轮询会把它标成
    崩溃（status='start'、is_non_manual_stop=true，桌面入口 state='start' 隐藏），容器再次
    启动后 appcenter 不会自动恢复 running（桌面图标一直不回来）。有 appcenter-cli 时每 5s
    检查一次：容器在运行但 appcenter 非 running -> appcenter-cli start 恢复 running 并同步入口。
    """
    fail_until = {}
    while not stop_evt.wait(5):
        if stop_evt.is_set():
            break
        try:
            with ctx.lock:
                apps = [(a["name"], dict(a["docker"])) for a in ctx.state.get("apps", [])
                        if isinstance(a.get("docker"), dict) and not a.get("unit")]
            if not apps or not _appcenter_cli_path():
                continue
            for name, docker in apps:
                if time.time() < fail_until.get(name, 0):
                    continue
                if _docker_status(docker).get("active") != "active":
                    continue
                ac = appcenter_cli_status(name)
                if not ac or ac in ("noinstall", "running"):
                    continue
                with ctx.docker_lock:
                    rc, out, err = _appcenter_cli_call(["start", name], timeout=300)
                if rc == 0:
                    with ctx.lock:
                        ctx.add_history("app.sync", "%s: appcenter %s -> running（容器运行中）" % (name, ac), "system")
                else:
                    fail_until[name] = time.time() + 30
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="/var/lib/oxctl")
    ap.add_argument("--appdest", default="")
    ap.add_argument("--www", default="/usr/local/oxctl/www")
    ap.add_argument("--socket", default="/run/oxctl/oxctl.sock")
    ap.add_argument("--tcp", default="0.0.0.0:16767")
    ap.add_argument("--templates", default="", help="应用模板目录（默认 <server>/../templates）")
    ap.add_argument("--register-self", action="store_true", help="把 oxctl 自己注册进 appcenter 库后退出")
    args = ap.parse_args()

    if args.register_self:
        rc, err = register_self()
        if rc == 0:
            print("oxctl appcenter registration: ok")
        else:
            print("oxctl appcenter registration: FAILED - %s" % err)
        return rc

    ctx = Ctx(args.data, args.appdest, args.www, args.socket, args.tcp, args.templates)
    write_firewall_plan(ctx)
    try:
        _reconcile_upgrade_history(ctx)
    except Exception:
        pass

    host, _, port = args.tcp.rpartition(":")
    tcpd = TCPHTTPServer((host or "0.0.0.0", int(port)), Handler)
    tcpd.ctx = ctx

    try:
        if os.path.exists(args.socket):
            os.unlink(args.socket)
    except Exception:
        pass
    unixd = UnixHTTPServer(args.socket, Handler)
    unixd.ctx = ctx
    try:
        os.chmod(args.socket, 0o666)
    except Exception:
        pass

    stop_evt = threading.Event()
    t1 = threading.Thread(target=tcpd.serve_forever, name="tcp", daemon=True)
    t2 = threading.Thread(target=unixd.serve_forever, name="unix", daemon=True)
    t3 = threading.Thread(target=_watch_units, args=(ctx, stop_evt), name="watch-units", daemon=True)
    t4 = threading.Thread(target=_watch_docker_apps, args=(ctx, stop_evt), name="watch-docker", daemon=True)
    t1.start()
    t2.start()
    t3.start()
    t4.start()
    ctx.log("oxctl %s started: tcp=%s unix=%s data=%s" % (APP_VERSION, args.tcp, args.socket, args.data))

    def _stop(signum, frame):
        stop_evt.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    while not stop_evt.is_set():
        time.sleep(0.5)

    try:
        tcpd.shutdown()
        unixd.shutdown()
    except Exception:
        pass
    try:
        if os.path.exists(args.socket):
            os.unlink(args.socket)
    except Exception:
        pass
    ctx.log("oxctl stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
