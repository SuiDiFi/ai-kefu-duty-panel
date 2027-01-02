#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布门禁（v5.6 起）：每个合入 main 的 PR 必须把 dev/RELEASE_NOTES.md 顶部版本号严格递增。

用法（CI 在 pull_request 上执行）：
  python dev/_check_version_bump.py --base origin/main

规则：
  * 当前工作区 dev/RELEASE_NOTES.md 顶部第一个 `## ` 标题必须是合法版本号（vX.Y[.Z]，
    标题只写版本号，日期写在首条要点里）；
  * 相对基准分支同一文件的顶部版本号必须严格大于（按数字段比较，v5.10 > v5.9）；
  * 基准分支未标注版本（历史遗留）时放行；未提供 base（本地直接跑）时只校验当前版本合法。
"""
import argparse
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CANDIDATES = ("dev/RELEASE_NOTES.md", "RELEASE_NOTES.md")
VER_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$", re.I)


def parse_top_version(text):
    """取第一个 `## ` 标题；严格匹配合法版本号，不合法返回空串。"""
    for line in str(text or "").splitlines():
        s = line.strip()
        if s.startswith("## "):
            raw = s[3:].strip()
            return raw if VER_RE.match(raw) else ""
    return ""


def ver_tuple(v):
    m = VER_RE.match(str(v or "").strip())
    if not m:
        return None
    try:
        return tuple(int(x) for x in m.group(1).split("."))
    except Exception:
        return None


def cmp_ver(a, b):
    """数字段比较；任一方不合法返回 None；返回 -1/0/1。"""
    ta, tb = ver_tuple(a), ver_tuple(b)
    if ta is None or tb is None:
        return None
    n = max(len(ta), len(tb))
    ta = ta + (0,) * (n - len(ta))
    tb = tb + (0,) * (n - len(tb))
    return (ta > tb) - (ta < tb)


def _read_worktree():
    for rel in CANDIDATES:
        p = os.path.join(ROOT, rel.replace("/", os.sep))
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
    return ""


def _read_at_ref(ref):
    for rel in CANDIDATES:
        r = subprocess.run(["git", "show", "%s:%s" % (ref, rel)], cwd=ROOT,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if r.returncode == 0:
            out = r.stdout.decode("utf-8", "replace")
            if out.strip():
                return out
    return ""


def _resolve_ref(base):
    base = str(base or "").strip()
    if not base:
        return ""
    for ref in (base, "origin/" + base):
        r = subprocess.run(["git", "rev-parse", "--verify", ref + "^{commit}"], cwd=ROOT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r.returncode == 0:
            return ref
    return ""


def check(base_ref):
    cur = parse_top_version(_read_worktree())
    if not cur:
        return False, "当前 dev/RELEASE_NOTES.md 顶部没有合法版本号（需单独一行 ## vX.Y）"
    if not base_ref:
        return True, "未提供基准分支，跳过递增比较（当前版本 %s）" % cur
    ref = _resolve_ref(base_ref)
    if not ref:
        return False, "找不到基准分支 %s（请确认已 fetch）" % base_ref
    base = parse_top_version(_read_at_ref(ref))
    if not base:
        return True, "基准 %s 未标注版本号（历史遗留），放行（当前 %s）" % (ref, cur)
    c = cmp_ver(cur, base)
    if c is None:
        return False, "版本号无法比较：%s → %s" % (base, cur)
    if c <= 0:
        return False, ("版本号未递增：基准 %s → 当前 %s。每个 PR 合入 main 必须发布新的递增版本号"
                       "（修改 dev/RELEASE_NOTES.md 顶部 ## vX.Y 并写清日期与要点；禁止同版本号多次让店主点更新）"
                       % (base, cur))
    return True, "版本号递增检查通过：%s → %s" % (base, cur)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("GITHUB_BASE_REF", "") or "")
    args = ap.parse_args(argv)
    ok, msg = check(args.base)
    print(("[OK] " if ok else "[FAIL] ") + msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
