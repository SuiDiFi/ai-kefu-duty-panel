# -*- coding: utf-8 -*-
"""码支付登录态红点单测（面板侧只读 state/weilan_status.json，绝不自己探活）。"""
import os
import sys
import json
import time
import shutil
import tempfile

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel_ops.py")
_TMP = tempfile.mkdtemp(prefix="wl_status_")
FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s %s" % (name, extra))


def build():
    src = open(SRC, "r", encoding="utf-8").read()
    a = src.index("WL_STATUS = os.path.join")
    b = len(src)      # panel_ops.py 里「码支付登录态」之后就是文件尾
    ns = {"os": os, "time": time, "ST": _TMP}

    class _KW(object):
        @staticmethod
        def load_json(p, d=None):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return d
    ns["kw"] = _KW
    exec(compile(src[a:b], "<wl_status>", "exec"), ns)
    return ns


def put(**kw):
    d = {"ok": False, "detail": "", "at": "2026-10-17 21:00:00",
         "ts": time.time(), "quiet": False, "quiet_left_min": 0}
    d.update(kw)
    with open(os.path.join(_TMP, "weilan_status.json"), "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)


def wipe():
    p = os.path.join(_TMP, "weilan_status.json")
    if os.path.exists(p):
        os.remove(p)


def main():
    ns = build()

    print("A. 从没探过（文件不存在）")
    wipe()
    s = ns["wl_status"]()
    ok(s["stale"] is True, "A1 stale", s)
    ok(s["age_min"] == -1, "A2 age=-1", s)
    ok(s["usable"] is False, "A3 不可用", s)
    ok(s["level"] == "bad", "A4 红点", s)
    ok(s["detail"] == "", "A5 无详情", s)

    print("B. 刚探过且有效")
    put(ok=True, detail="ok")
    s = ns["wl_status"]()
    ok(s["ok"] is True and s["stale"] is False, "B1 ok 且不陈旧", s)
    ok(s["usable"] is True, "B2 可用", s)
    ok(s["level"] == "ok", "B3 绿", s)
    ok(s["age_min"] <= 1, "B4 刚刚", s)

    print("C. 探过但已过期（kefu-ai 可能没在跑）")
    put(ok=True, ts=time.time() - 3600)
    s = ns["wl_status"]()
    ok(s["stale"] is True, "C1 陈旧", s)
    ok(s["usable"] is False, "C2 仍判不可用", s)
    ok(s["level"] == "bad", "C3 红点", s)
    ok(s["age_min"] == 60, "C4 年龄按分钟算", s)

    print("D. 登录态真的失效")
    put(ok=False, detail="码支付登录态已失效，需要重新授权")
    s = ns["wl_status"]()
    ok(s["usable"] is False and s["level"] == "bad", "D1 红点", s)
    ok("失效" in s["detail"], "D2 详情透出", s["detail"])

    print("E. 人工正在用码支付后台（静默期）")
    put(ok=False, quiet=True, quiet_left_min=110,
        detail="码支付提示「同一帐号同一时刻只能一人在线」")
    s = ns["wl_status"]()
    ok(s["level"] == "wn", "E1 黄点而非红点（不是故障）", s)
    ok(s["quiet"] is True, "E2 quiet 透出", s)
    ok(s["quiet_left_min"] == 110, "E3 剩余分钟透出", s)
    put(ok=True, quiet=True, quiet_left_min=30)
    ok(ns["wl_status"]()["level"] == "wn", "E4 静默期即便上次 ok 也只给黄点")

    print("F. 字段固定，且不带任何凭据")
    put(ok=True)
    s = ns["wl_status"]()
    want = set(["ok", "detail", "at", "age_min", "quiet", "quiet_left_min",
                "stale", "usable", "level"])
    ok(want == set(s.keys()), "F1 字段九个", sorted(s.keys()))
    ok("cookie" not in json.dumps(s, ensure_ascii=False).lower(), "F2 不含 cookie")
    ok(s["at"] == "2026-10-17 21:00:00", "F3 时间透出", s)

    print("")
    print("FAILS=%d" % len(FAILS))
    shutil.rmtree(_TMP, ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
