#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sync_flat 自测：_deploy 一层运行脚本必须同步到线上平铺目录。"""
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sync_flat  # noqa: E402

fails = []


def ck(name, cond):
    print(("  OK   " if cond else "  FAIL ") + name)
    if not cond:
        fails.append(name)


def main():
    print("== _should_sync / _target ==")
    ck("_deploy/kefu_watch.py 需同步", sync_flat._should_sync("_deploy/kefu_watch.py") is True)
    ck("_deploy/kefu_clawbot_daemon.py 需同步",
       sync_flat._should_sync("_deploy/kefu_clawbot_daemon.py") is True)
    ck("_deploy/ai/* 仍不同步", sync_flat._should_sync("_deploy/ai/aftersale.py") is False)
    ck("_deploy 深层文件不同步", sync_flat._should_sync("_deploy/sub/x.py") is False)
    ck("design 目录不同步", sync_flat._should_sync("design/x.md") is False)
    ck("测试脚本不同步", sync_flat._should_sync("_test_x.py") is False)
    ck("kefu_watch 目标映射", sync_flat._target("_deploy/kefu_watch.py") == "kefu_watch.py")
    ck("clawbot daemon 目标映射",
       sync_flat._target("_deploy/kefu_clawbot_daemon.py") == "kefu_clawbot_daemon.py")
    ck("kefu_panel_v5 目标映射", sync_flat._target("kefu_panel_v5.py") == "kefu_panel.py")
    ck("仓库实际含 _deploy/kefu_watch.py",
       os.path.isfile(os.path.join(HERE, "_deploy", "kefu_watch.py")))
    ck("仓库实际含 _deploy/kefu_clawbot_daemon.py",
       os.path.isfile(os.path.join(HERE, "_deploy", "kefu_clawbot_daemon.py")))

    print("== 临时目录同步演练 ==")
    tmp = tempfile.mkdtemp(prefix="sync_flat_test_")
    src = os.path.join(tmp, "src")
    dst = os.path.join(tmp, "dst")
    os.makedirs(os.path.join(src, "_deploy", "ai"))
    os.makedirs(dst)
    for rel, body in [
        ("_deploy/kefu_watch.py", "WATCH"),
        ("_deploy/kefu_clawbot_daemon.py", "DAEMON"),
        ("_deploy/ai/ignored.py", "IGNORED"),
        ("kefu_panel_v5.py", "PANEL"),
        ("_test_ignored.py", "TEST"),
    ]:
        with open(os.path.join(src, rel), "w", encoding="utf-8") as f:
            f.write(body)
    old_src, old_dst = sync_flat.SRC, sync_flat.DST
    try:
        sync_flat.SRC, sync_flat.DST = src, dst
        ok, detail = sync_flat.sync(dry=False)
        ck("sync 返回成功", ok is True and isinstance(detail, dict))
        ck("同步计数=3", (detail or {}).get("count") == 3)
        def read(rel):
            with open(os.path.join(dst, rel), encoding="utf-8") as f:
                return f.read()
        ck("kefu_watch.py 已平铺更新", read("kefu_watch.py") == "WATCH")
        ck("kefu_clawbot_daemon.py 已平铺更新", read("kefu_clawbot_daemon.py") == "DAEMON")
        ck("kefu_panel.py 映射更新", read("kefu_panel.py") == "PANEL")
        ck("_deploy/ai/* 未同步", not os.path.exists(os.path.join(dst, "ai", "ignored.py")))
        ck("_test_ignored.py 未同步", not os.path.exists(os.path.join(dst, "_test_ignored.py")))
    finally:
        sync_flat.SRC, sync_flat.DST = old_src, old_dst
        shutil.rmtree(tmp, ignore_errors=True)
    if fails:
        raise SystemExit("FAILED: " + ", ".join(fails))
    print("ALL PASS")


if __name__ == "__main__":
    main()
