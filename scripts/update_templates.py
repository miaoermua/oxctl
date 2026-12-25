#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 miaoermua
"""检查应用模板的上游版本并更新 app/templates/*.json。

用法：
  python scripts/update_templates.py            # 检查上游并写入新版本号（供 GitHub Actions 直接提交）
  python scripts/update_templates.py --validate # 只校验模板 JSON 结构

仅使用 Python 标准库。
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIR = os.path.join(ROOT, "app", "templates")
UA = "oxctl-template-bot/1.0"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
VER_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")


def ver_tuple(v):
    parts = []
    for seg in re.split(r"[._+-]", str(v or "").strip().lstrip("vV")):
        m = re.match(r"^(\d+)", seg)
        parts.append(int(m.group(1)) if m else 0)
    n = max(len(parts), 4)
    return tuple(parts + [0] * (n - len(parts)))


def http_get(url, accept="application/json", timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_latest(tpl):
    up = tpl.get("upstream") or {"type": "github-release", "repo": tpl.get("repo", ""), "prefix": tpl.get("tag_prefix", "v")}
    typ = up.get("type")
    if typ == "github-release":
        repo = up.get("repo") or tpl.get("repo") or ""
        if "/" not in repo:
            raise ValueError("缺少 upstream.repo")
        data = json.loads(http_get("https://api.github.com/repos/%s/releases/latest" % repo).decode("utf-8"))
        ver = str(data.get("tag_name") or "")
        prefix = up.get("prefix", tpl.get("tag_prefix", "v"))
        if prefix and ver.startswith(prefix):
            ver = ver[len(prefix):]
    elif typ == "json":
        data = json.loads(http_get(up.get("url", "")).decode("utf-8"))
        ver = str(data.get(up.get("version_key") or "version") or "")
    else:
        raise ValueError("不支持的 upstream.type：%s" % typ)
    ver = ver.strip()
    if not VER_RE.match(ver):
        raise ValueError("上游版本号异常：%r" % ver)
    return ver


def validate(tpl, fn):
    errs = []
    if not isinstance(tpl, dict):
        return ["不是 JSON 对象"]
    if tpl.get("schema") != 1:
        errs.append("schema 必须为 1")
    for k in ("id", "name"):
        if not ID_RE.match(str(tpl.get(k) or "")):
            errs.append("%s 非法（仅小写字母/数字/._-，1–32 位）" % k)
    if not VER_RE.match(str(tpl.get("version") or "")):
        errs.append("version 非法：%r" % tpl.get("version"))
    if not tpl.get("title"):
        errs.append("缺少 title")
    if not tpl.get("desc"):
        errs.append("缺少 desc")
    up = tpl.get("upstream") or {}
    if not isinstance(up, dict) or up.get("type") not in ("github-release", "json"):
        errs.append("upstream.type 必须为 github-release 或 json")
    else:
        if up.get("type") == "github-release" and "/" not in (up.get("repo") or tpl.get("repo") or ""):
            errs.append("upstream 缺少 repo（owner/name）")
        if up.get("type") == "json" and not str(up.get("url") or "").startswith("https://"):
            errs.append("upstream.url 必须为 https 地址")
    seen = set()
    for inp in tpl.get("inputs") or []:
        key = str(inp.get("key") or "")
        if not re.match(r"^[a-z][a-z0-9_]{0,31}$", key):
            errs.append("inputs.key 非法：%r" % key)
        if key in seen:
            errs.append("inputs.key 重复：%s" % key)
        seen.add(key)
        if inp.get("type") not in (None, "text", "port"):
            errs.append("inputs[%s].type 仅支持 text / port" % key)
        if "default" not in inp:
            errs.append("inputs[%s] 缺少 default" % key)
    inst = tpl.get("install") or {}
    if not isinstance(inst, dict):
        errs.append("install 必须是对象")
        return errs
    if inst.get("type") not in ("binary", "docker"):
        errs.append("install.type 必须为 binary 或 docker")
    if "auto_start" in inst and not isinstance(inst.get("auto_start"), bool):
        errs.append("install.auto_start 必须为布尔值")
    if not inst.get("target"):
        errs.append("install.target 缺失")
    if inst.get("type") == "binary":
        if not inst.get("exec"):
            errs.append("binary 模板缺少 install.exec")
        fetch = inst.get("fetch") or []
        if not isinstance(fetch, list) or not fetch:
            errs.append("binary 模板缺少 install.fetch")
        for f in fetch:
            if not isinstance(f, dict) or not f.get("url") or not f.get("as"):
                errs.append("install.fetch 条目需要 url 与 as")
            elif not re.match(r"^[A-Za-z0-9._-]{1,80}$", str(f.get("as"))):
                errs.append("install.fetch.as 非法：%r" % f.get("as"))
            elif f.get("path"):
                rel = str(f.get("path"))
                if rel.startswith("/") or ".." in rel.replace("\\", "/").split("/"):
                    errs.append("install.fetch.path 非法：%r" % rel)
        for ex in (inst.get("extract") if isinstance(inst.get("extract"), list) else [inst.get("extract")] if inst.get("extract") else []):
            if ex.get("format", "zip") not in ("zip", "tar.gz", "tgz", "tar"):
                errs.append("extract.format 不支持：%r" % ex.get("format"))
        for f in inst.get("files") or []:
            rel = str(f.get("path") or "")
            if not rel or rel.startswith("/") or ".." in rel.replace("\\", "/").split("/"):
                errs.append("install.files.path 非法：%r" % rel)
    else:
        if not inst.get("image"):
            errs.append("docker 模板缺少 install.image")
        if not inst.get("compose"):
            errs.append("docker 模板缺少 install.compose")
    if not tpl.get("open") and tpl.get("id") != "oxctl":
        errs.append("缺少 open（面板「打开」地址）")
    # 占位符必须都是已知变量或自定义 input
    known = {"version", "id", "name", "title", "app_dir", "data_dir", "host_ip", "port"} | seen
    raw = json.dumps(tpl, ensure_ascii=False)
    for m in re.finditer(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}", raw):
        if m.group(1) not in known:
            errs.append("未知模板变量 {{%s}}" % m.group(1))
    return errs


def load_all(tdir):
    files = sorted(f for f in os.listdir(tdir) if f.endswith(".json"))
    out = []
    for fn in files:
        path = os.path.join(tdir, fn)
        with open(path, "r", encoding="utf-8") as f:
            tpl = json.load(f)
        out.append((fn, path, tpl))
    return out


def set_output(key, value):
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if not gh_out:
        return
    with open(gh_out, "a", encoding="utf-8") as f:
        f.write("%s<<__OXCTL_EOF__\n%s\n__OXCTL_EOF__\n" % (key, value))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--validate", action="store_true")
    args = ap.parse_args()

    try:
        items = load_all(args.dir)
    except Exception as e:  # noqa
        print("读取模板目录失败：%s" % e)
        return 1
    if not items:
        print("模板目录为空：%s" % args.dir)
        return 1

    errors = []
    ids = set()
    for fn, _path, tpl in items:
        errs = validate(tpl, fn)
        if tpl.get("id") in ids:
            errs.append("id 重复：%s" % tpl.get("id"))
        ids.add(tpl.get("id"))
        for e in errs:
            errors.append("%s: %s" % (fn, e))
    if errors:
        print("模板校验失败：")
        for e in errors:
            print("  - " + e)
        return 1
    if args.validate:
        print("模板校验通过：%d 个模板" % len(items))
        return 0

    summary, failures, updated = [], [], 0
    for fn, path, tpl in items:
        tid, cur = tpl["id"], tpl["version"]
        try:
            latest = fetch_latest(tpl)
        except Exception as e:  # noqa
            failures.append("- `%s`: 检查失败 - %s" % (tid, e))
            print("[warn] %s: %s" % (tid, e))
            continue
        if ver_tuple(latest) > ver_tuple(cur):
            tpl["version"] = latest
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                json.dump(tpl, f, ensure_ascii=False, indent=2)
                f.write("\n")
            summary.append("- `%s`: `%s` → `%s`" % (tid, cur, latest))
            updated += 1
            print("[bump] %s: %s -> %s" % (tid, cur, latest))
        else:
            summary.append("- `%s`: `%s`（已是最新，上游 %s）" % (tid, cur, latest))
            print("[ok]   %s: %s (latest %s)" % (tid, cur, latest))

    body = ""
    if updated:
        body += "### 模板版本更新\n\n" + "\n".join(summary) + "\n\n"
        body += "部署方式与数据目录保持不变，仅更新模板中的 `version` 字段（下载地址、镜像标签与校验文件均按版本自动拼接）。\n"
    if failures:
        body += "\n### 检查失败\n\n" + "\n".join(failures) + "\n"
    if not body:
        body = "所有模板均已是最新版本。\n"
    print("updated=%d failures=%d" % (updated, len(failures)))
    set_output("updated", "true" if updated else "false")
    set_output("summary", body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
