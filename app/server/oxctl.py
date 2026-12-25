#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 miaoermua
"""OxCtl —— fnOS 本地应用与服务管理面板后端。

纯 Python 标准库实现，不依赖第三方包、不发起任何外部网络请求。
同时监听两个入口：
  * unix socket（/run/oxctl/oxctl.sock）—— 直接注入宿主 nginx（/oxctl/ -> /app/oxctl/）；
  * TCP 127.0.0.1:16767 —— 本机直连与 AI CLI 调用（需 token）。
"""
import argparse
import base64
import hashlib
import http.client
import json
import mimetypes
import os
import re
import secrets
import shlex
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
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
GUARD_GROUPS = {
    "telemetry": {
        "label": "遥测与配置外联",
        "desc": "trim_sac 心跳/安全配置下发（cnf）、trim_license 软授权校验（swl）、ai_manager 白名单拉取",
        "domains": ["swl.fnnas.com", "cnf.fnnas.com"],
        "ips": [
            "39.108.138.95", "47.106.94.205", "47.113.120.89", "119.23.47.110", "120.77.175.196",
            "120.79.144.119", "119.23.67.10",
        ],
        "ips6": [],
        "ips_extra": ["112.74.35.103"],
        "default": False,
    },
    "update": {
        "label": "系统更新源",
        "desc": "阻止 updatemgr / apt 拉取 fnOS 更新（repo、static2），并同时暂停 apt 每日定时器",
        "domains": ["repo.fnnas.com", "static2.fnnas.com"],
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
        "domains": ["docker.fnnas.com"],
        "ips": ["171.15.36.24"],
        "ips6": [],
        "ips_extra": [],
        "default": False,
    },
}

# 防火墙规则预留：按分组生成 nftables 规则文本，但目前只展示、不下发（applied=False）
GUARD_FIREWALL_TABLE = "inet oxctl_guard"
GUARD_FIREWALL_APPLIED = False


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


class Ctx:
    def __init__(self, data_dir, appdest, www_dir, socket_path, tcp_addr):
        self.data_dir = data_dir
        self.appdest = appdest
        self.www_dir = www_dir
        self.socket_path = socket_path
        self.tcp_addr = tcp_addr
        self.hub = WsHub()
        self.lock = threading.RLock()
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
            "guard": {k: v["default"] for k, v in GUARD_GROUPS.items()},
            "timers_original": None,
            "history": [],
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


def service_logs(ctx, key, lines=80):
    rec, kind = find_service(ctx, key)
    if not rec:
        return 404, {"ok": False, "error": "未找到服务：%s" % key}
    unit = rec["unit"]
    lines = max(5, min(500, int(lines or 80)))
    rc, out, err = run(["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"], timeout=15)
    text = out if rc == 0 else (out + "\n" + err).strip()
    if len(text) > 30000:
        text = text[-30000:]
    return 200, {"ok": True, "unit": unit, "lines": lines, "log": text or "(暂无日志)"}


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


def apply_guard(ctx, want=None, actor="ui"):
    if isinstance(want, dict):
        for g in GUARD_GROUPS:
            if g in want:
                ctx.state["guard"][g] = bool(want[g])
        # 记录拦截前的 timer 原始状态（仅记录一次，直到恢复为空）
        if ctx.state.get("timers_original") is None and ctx.state["guard"].get("update"):
            ctx.state["timers_original"] = {t: _timer_state(t)["enabled"] for t in APT_TIMERS}
    entries = write_hosts(ctx)
    write_firewall_plan(ctx)
    # apt 定时器
    if ctx.state["guard"].get("update"):
        sctl("disable", "--now", *APT_TIMERS)
    else:
        orig = ctx.state.get("timers_original") or {}
        for t in APT_TIMERS:
            if orig.get(t, "enabled") == "enabled":
                sctl("enable", "--now", t)
    # 尝试刷新解析缓存（fnOS 默认无本地缓存，失败忽略）
    run(["resolvectl", "flush-caches"], timeout=5)
    ctx.state["guard"]["applied_at"] = now_str()
    ctx.save()
    ctx.add_history("guard", json.dumps({k: ctx.state["guard"].get(k) for k in GUARD_GROUPS}, ensure_ascii=False), actor)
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


def guard_firewall_plan(ctx):
    """生成各分组的防火墙（nftables）规则文本，作为预留数据；当前不下发到内核。"""
    body = []
    rules = []
    for key, meta in GUARD_GROUPS.items():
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
    return {
        "engine": "nftables",
        "table": GUARD_FIREWALL_TABLE,
        "applied": GUARD_FIREWALL_APPLIED,
        "reserved": True,
        "plan_file": os.path.join(ctx.data_dir, "guard-firewall.nft"),
        "script": script,
    }


def write_firewall_plan(ctx):
    """把预留的防火墙规则写到数据目录，仅落盘不加载（IP 暂不加入防火墙）。"""
    try:
        plan = guard_firewall_plan(ctx)
        with open(plan["plan_file"], "w", encoding="utf-8") as f:
            f.write(plan["script"])
    except Exception:
        pass


def guard_status(ctx):
    g = ctx.state["guard"]
    timers = {}
    for t in APT_TIMERS:
        timers[t] = _timer_state(t)
    return {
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
                        version=None):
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
    app_id, err = _psql_at("SELECT id FROM app WHERE app_name=%s ORDER BY id LIMIT 1;" % q(name))
    if err:
        return 1, "查询 appcenter.app 失败：%s" % err, ""
    if app_id:
        sql = """
UPDATE app SET name=%(title)s, version=%(ver)s, source='thirdparty', status='running',
    manual_install=true, is_stop=true, is_uninstall=true, is_non_manual_stop=false,
    micro_app=%(micro)s, native_app=false, path=%(path)s, install_type='volume',
    i18n_matadata=%(i18n)s, updated_at=now()
WHERE id=%(id)s;
""" % {"title": q(title), "ver": q(version), "micro": micro, "path": q(app_path),
       "i18n": q(i18n), "id": app_id}
        rc, out, err = run_psql(sql, APP_DB)
        if rc != 0:
            return 1, "更新 appcenter.app 失败：%s" % (err or out), ""
    else:
        sql = """
INSERT INTO app (
    app_name, name, version, maintainer, distributor, download_count, install_type, path,
    manual_install, is_stop, is_uninstall, is_beta, is_docker, min_size, source, status,
    is_non_manual_stop, is_systemd_uint, disable_authorization_path, features, micro_app,
    native_app, support_backup, backup_check_storage, platform, file_types, is_power_off_stop,
    i18n_matadata, created_at, updated_at, appmeta_disabled, signature_trusted
) VALUES (
    %(name)s, %(title)s, %(ver)s, 'local', 'local', 0, 'volume', %(path)s,
    true, true, true, false, false, 0, 'thirdparty', 'running',
    false, false, false, NULL, %(micro)s,
    false, false, false, 'x86', '{}', 0,
    %(i18n)s, now(), now(), 0, false
) RETURNING id;
""" % {"name": q(name), "title": q(title), "ver": q(version), "path": q(app_path),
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


def _main_script(unit=None):
    """appcenter 的 cmd/main：有受管 systemd 单元则委托 systemctl，否则空实现。"""
    if unit:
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


def _provision_app(name, title, desc, route, unit=None, service_name=None,
                   icon_src=None, version=APP_VERSION):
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
        _write_text(os.path.join(appdir, "cmd", "main"), _main_script(unit), 0o755)
        for s in APP_LIFECYCLE:
            _write_text(os.path.join(appdir, "cmd", s), "#!/bin/bash\nexit 0\n", 0o755)

        # config/privilege + config/resource（root 身份运行）
        priv = '{\n    "defaults": {\n        "run-as": "root"\n    }\n}\n'
        res = "{}\n"
        _write_text(os.path.join(appdir, "config", "privilege"), priv)
        _write_text(os.path.join(appdir, "config", "resource"), res)
        _write_text(os.path.join(appcenter_dir, "config", "privilege"), priv)
        _write_text(os.path.join(appcenter_dir, "config", "resource"), res)

        # 图标：包图标 + 桌面入口图标
        icon_bytes = None
        for cand in (icon_src, APP_SELF_ICON):
            if cand and os.path.isfile(cand):
                with open(cand, "rb") as f:
                    icon_bytes = f.read()
                break
        if icon_bytes is not None:
            for p in (os.path.join(appdir, "ICON.PNG"), os.path.join(appdir, "ICON_256.PNG"),
                      os.path.join(appcenter_dir, "ICON.PNG"), os.path.join(appcenter_dir, "ICON_256.PNG")):
                with open(p, "wb") as f:
                    f.write(icon_bytes)
            imgdir = os.path.join(appcenter_dir, "ui", "images")
            os.makedirs(imgdir, exist_ok=True)
            for fn in ("icon_64.png", "icon_256.png"):
                with open(os.path.join(imgdir, fn), "wb") as f:
                    f.write(icon_bytes)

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
    d["status"] = unit_status(unit) if unit else {"exists": False, "active": "", "sub": "", "enabled": "", "pid": ""}
    return d


def list_apps(ctx):
    return [_app_public(a) for a in ctx.state.get("apps", [])]


def _norm_app_target(v):
    v = _clean(v, 500)
    if not v:
        return ""
    if re.match(r"^\d{1,5}$", v):
        return "http://127.0.0.1:%s" % v
    if not re.match(r"^https?://", v):
        return ""
    return v


def create_app(ctx, body, actor="ui"):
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
    if exec_cmd and not exec_cmd.startswith("/"):
        return 400, {"ok": False, "error": "启动命令 exec 必须以绝对路径开头"}
    workdir = _clean(body.get("workdir"), 300) or "/"
    user = _clean(body.get("user"), 40) or "root"
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", user):
        return 400, {"ok": False, "error": "user 非法"}
    restart = _clean(body.get("restart"), 20) or "on-failure"
    if restart not in ("no", "on-success", "on-failure", "on-abnormal", "on-abort", "always"):
        return 400, {"ok": False, "error": "restart 取值非法"}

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
        "created_at": (existing or {}).get("created_at") or now_str(),
        "updated_at": now_str(),
    }
    route = APP_ROUTE_PREFIX + name + "/"
    icon_src = ""
    if static_dir:
        cand = os.path.join(static_dir, "icon.png")
        if os.path.isfile(cand):
            icon_src = cand
    rc_p, err_p = _provision_app(name, title, desc, route, unit=(unit or None),
                                 service_name=name + ".Application", icon_src=icon_src or None,
                                 version=APP_VERSION)
    if rc_p != 0:
        if created_unit and unit:
            sctl("stop", unit)
            try:
                os.remove(unit_path(unit))
            except Exception:
                pass
            sctl("daemon-reload")
        return 500, {"ok": False, "error": err_p}
    rc2, err2, appcenter_id = _appcenter_register(
        name, title, desc, route, icon="ui/images/icon_{0}.png",
        app_path="/var/apps/" + name, micro_app=True, version=APP_VERSION)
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
    if not unit:
        return 400, {"ok": False, "error": "该应用未关联 systemd 单元"}
    mapping = {"start": ["start", unit], "stop": ["stop", unit], "restart": ["restart", unit],
               "enable": ["enable", unit], "disable": ["disable", unit]}
    if action not in mapping:
        return 400, {"ok": False, "error": "action 仅支持 start|stop|restart|enable|disable"}
    sctl(*mapping[action])
    st = unit_status(unit)
    ctx.add_history("app." + action, "%s (%s)" % (name, unit), actor)
    return 200, {"ok": True, "app": _app_public(app), "status": st}


def delete_app(ctx, name, actor="ui"):
    app = find_app(ctx, _clean(name))
    if not app:
        return 404, {"ok": False, "error": "未找到注入应用：%s" % name}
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
    ctx.add_history("app.remove", app["name"], actor)
    return 200, {"ok": True, "removed": app["name"]}


def _rewrite_root_urls(text, prefix):
    """把 HTML/CSS 中的根路径资源改写到 /oxapp/<name>/ 前缀下。"""
    text = re.sub(r'(\b(?:href|src|action|poster)=["\'])/(?!/)', lambda m: m.group(1) + prefix, text)
    text = re.sub(r'url\((["\']?)/(?!/)', lambda m: "url(" + m.group(1) + prefix, text)
    return text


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
        "services": list_services(ctx),
        "apps": list_apps(ctx),
        "guard": guard_status(ctx),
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
            {"method": "GET", "path": "/api/guard", "desc": "遥测/更新拦截状态"},
            {"method": "POST", "path": "/api/guard", "desc": "开关拦截，body: {\"telemetry\":true,\"update\":false,\"docker\":false}"},
            {"method": "POST", "path": "/api/services", "desc": "新建 systemd 服务并启动，body: {\"name\":\"demo\",\"title\":\"演示\",\"exec\":\"/usr/bin/sleep 3600\",\"workdir\":\"/\",\"user\":\"root\",\"restart\":\"on-failure\",\"enabled\":true}"},
            {"method": "POST", "path": "/api/services/{name}/action", "desc": "启停/重启/启用/禁用，body: {\"action\":\"start|stop|restart|enable|disable\"}"},
            {"method": "GET", "path": "/api/services/{name}/logs?lines=100", "desc": "journalctl 日志"},
            {"method": "DELETE", "path": "/api/services/{name}", "desc": "删除 oxctl 创建的服务（停用并移除 unit）"},
            {"method": "POST", "path": "/api/adopt", "desc": "登记已有 systemd 单元显示在面板，body: {\"unit\":\"docker.service\",\"title\":\"Docker\"}"},
            {"method": "DELETE", "path": "/api/adopt/{unit}", "desc": "取消登记（不改动系统单元）"},
            {"method": "GET", "path": "/api/apps", "desc": "已注入的三方应用列表（不走 fpk）"},
            {"method": "POST", "path": "/api/apps", "desc": "注入三方应用并写入桌面入口，body: {\"name\":\"demo\",\"title\":\"Demo\",\"target\":\"http://127.0.0.1:8080\"}；也可用 static 指定静态目录，exec 自动建 oxapp-<name>.service"},
            {"method": "POST", "path": "/api/apps/{name}/action", "desc": "应用关联 unit 的 start|stop|restart|enable|disable"},
            {"method": "DELETE", "path": "/api/apps/{name}", "desc": "移除桌面入口、路由与 oxctl 创建的 unit"},
            {"method": "WS", "path": "/websocket?type=main", "desc": "原生 WebSocket 实时通知（同 fnOS 官方协议）：心跳 {\"req\":\"ping\"} -> {\"res\":\"pong\"}；变更推送 {\"notify\":[\"oxctl.state\"]}"},
        ],
        "cli": "oxctl-cli state | add <name> <exec> [title] [workdir] | action <name> <start|stop|restart|enable|disable> | rm <name> | adopt <unit> [title] | apps | app-add <name> <title> <target> [--icon=] [--unit=] [--exec=] [--static=] | app-action <name> <op> | app-rm <name> | guard <telemetry|update|docker> <on|off> | logs <name> [lines] | help",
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
        upath = base.path.rstrip("/") + "/" + unquote(sub or "").lstrip("/")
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
                if path == "/api/state":
                    with ctx.lock:
                        return self._json(200, build_state(ctx))
                if path == "/api/apps":
                    with ctx.lock:
                        return self._json(200, {"ok": True, "apps": list_apps(ctx)})
                if path == "/api/guard":
                    return self._json(200, {"ok": True, **guard_status(ctx)})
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
                    with ctx.lock:
                        res = apply_guard(ctx, body, actor)
                    return self._json(200, {"ok": True, **res})
                if path == "/api/guard/apply":
                    with ctx.lock:
                        res = apply_guard(ctx, None, actor)
                    return self._json(200, {"ok": True, **res})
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="/var/lib/oxctl")
    ap.add_argument("--appdest", default="")
    ap.add_argument("--www", default="/usr/local/oxctl/www")
    ap.add_argument("--socket", default="/run/oxctl/oxctl.sock")
    ap.add_argument("--tcp", default="0.0.0.0:16767")
    ap.add_argument("--register-self", action="store_true", help="把 oxctl 自己注册进 appcenter 库后退出")
    args = ap.parse_args()

    if args.register_self:
        rc, err = register_self()
        if rc == 0:
            print("oxctl appcenter registration: ok")
        else:
            print("oxctl appcenter registration: FAILED - %s" % err)
        return rc

    ctx = Ctx(args.data, args.appdest, args.www, args.socket, args.tcp)
    write_firewall_plan(ctx)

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
    t1.start()
    t2.start()
    t3.start()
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
