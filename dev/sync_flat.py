#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把仓库 dev/ 下的运行文件同步到线上平铺目录 /root/kefu_ops。

背景：GitHub 仓库统一把源码放 dev/，但线上 systemd 按平铺路径启动
（/root/kefu_ops/kefu_panel.py）。本脚本由更新引擎在 verify 之后调用，
只按白名单映射，绝不碰 state/、密钥、config.json 等运行态文件。

映射（dev/ 相对路径 → 平铺文件名）：
  kefu_panel_v5.py        → kefu_panel.py
  _deploy/kefu_watch.py   → kefu_watch.py
  _deploy/kefu_clawbot_daemon.py → kefu_clawbot_daemon.py
  _deploy/ai/* 不同步（AI 模块由独立部署管理，仓库副本可能滞后）
  其余 *.py / *.html / *.md / static/*.css / mobile/index.html → 同名平铺
"""
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
# 本脚本位于仓库 dev/ 下：SRC 就是脚本所在目录；若被放到仓库根则兼容 dev/ 子目录。
SRC = BASE if os.path.basename(BASE) == "dev" else os.path.join(BASE, "dev")
DST = os.environ.get("KEFU_OPS_DIR", "/root/kefu_ops")

# 明确不覆盖的运行态 / 非运行文件（这些只存在于线上，不进同步）
SKIP_NAMES = {
    "config.json", "presence.json", "state", "logs", "events", "inbox.jsonl",
    "ai",  # ai/ 目录单独按白名单同步，不整体覆盖
}


def _should_sync(rel):
    """dev/ 下哪些文件要同步到平铺目录。"""
    rel = rel.replace("\\", "/")
    if rel.startswith("_deploy/ai/"):
        return False                     # AI 模块由独立部署管理，仓库副本可能滞后，绝不覆盖
    if rel.startswith("_deploy/"):
        # _deploy/ 下的一层运行脚本按白名单同步（如 kefu_watch.py / kefu_clawbot_daemon.py）
        return rel.count("/") == 1 and rel.endswith(".py")
    if rel.startswith("static/"):
        return rel.endswith(".css")
    if rel.startswith("mobile/"):
        return rel == "mobile/index.html"
    if "/" in rel:
        return False                     # 其它子目录（design/ baseline/ 等）不同步
    if rel.startswith("_"):
        return False                     # 开发/测试/部署脚本不进线上
    return rel.endswith((".py", ".html", ".md"))


def _target(rel):
    if rel == "kefu_panel_v5.py":
        return "kefu_panel.py"
    if rel.startswith("_deploy/ai/"):
        return "ai/" + rel[len("_deploy/ai/"):]
    if rel.startswith("_deploy/"):
        return rel[len("_deploy/"):]
    return rel


def sync(dry=False):
    if not os.path.isdir(SRC):
        return False, "仓库 dev/ 目录不存在：" + SRC
    if not os.path.isdir(DST):
        return False, "线上目录不存在：" + DST
    done, skipped = [], []
    for root, _dirs, files in os.walk(SRC):
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, SRC).replace("\\", "/")
            if not _should_sync(rel):
                continue
            tgt_name = _target(rel)
            if os.path.basename(tgt_name) in SKIP_NAMES:
                skipped.append(rel)
                continue
            dest = os.path.join(DST, tgt_name.replace("/", os.sep))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if not dry:
                with open(full, "rb") as f:
                    data = f.read()
                tmp = dest + ".sync_new"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, dest)
            done.append(rel + " -> " + tgt_name)
    return True, {"count": len(done), "items": done[:10], "skipped": skipped[:10]}


def main():
    dry = "--dry-run" in sys.argv
    ok, detail = sync(dry=dry)
    print(("DRY " if dry else "") + ("OK" if ok else "FAIL"), detail)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
