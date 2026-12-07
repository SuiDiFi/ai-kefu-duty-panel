# -*- coding: utf-8 -*-
"""U7 单测：kefu_mobile.py 的 wl_state()（码支付登录态三态，只读文件，绝不探活）。

从源码抠出 wl_state + WL_STALE_MIN exec，桩掉 _load_json / os / time / ST。
口径必须与 panel_ops.wl_status() 一致：quiet→wn；!(ok 且未超时)→bad；否则 ok。
"""
import os
import sys
import time

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kefu_mobile.py")
FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s %s" % (name, extra))


NOW = time.time()


def build(payload):
    """payload=None 模拟文件读不到。"""
    src = open(SRC, "r", encoding="utf-8").read()
    a = src.index("WL_STALE_MIN = 45")
    b = src.index("\ndef stats_today():", a)
    code = src[a:b]
    ns = {"os": os, "time": time, "ST": "/tmp",
          "_load_json": lambda p, d=None: (payload if payload is not None else d)}
    exec(compile(code, "<wl_state>", "exec"), ns)
    return ns["wl_state"], ns["WL_STALE_MIN"]


def main():
    print("A. 三态")
    wl, stale_min = build({"ts": NOW - 300, "ok": True})
    r = wl()
    ok(r["level"] == "ok" and r["ok"] is True and r["stale"] is False and r["age_min"] == 5,
       "A1 刚探过且在线 → ok", r)
    wl, _ = build({"ts": NOW - 300, "ok": True, "quiet": True, "quiet_left_min": 20})
    r = wl()
    ok(r["level"] == "wn" and r["quiet"] is True and r["quiet_left_min"] == 20,
       "A2 人工占用 → wn（不是故障，但补单会踢人）", r)
    wl, _ = build({"ts": NOW - 300, "ok": False, "detail": "掉线"})
    r = wl()
    ok(r["level"] == "bad" and r["detail"] == "掉线", "A3 不在线 → bad", r)

    print("B. 超时与缺失（stale 按不可用）")
    wl, _ = build({"ts": NOW - (stale_min + 1) * 60, "ok": True})
    r = wl()
    ok(r["level"] == "bad" and r["stale"] is True, "B1 超过 45 分钟没探 → bad", r)
    wl, _ = build(None)
    r = wl()
    ok(r["level"] == "bad" and r["age_min"] == -1, "B2 文件读不到 → bad / age -1", r)
    wl, _ = build({"ts": "garbage", "ok": True})
    r = wl()
    ok(r["level"] == "bad", "B3 ts 脏数据 → bad（不抛异常）", r)

    print("C. 口径锁")
    ok(stale_min == 45, "C1 WL_STALE_MIN=45 与 panel_ops 一致", stale_min)
    src = open(SRC, "r", encoding="utf-8").read()
    ok('"weilan": wl_state(),' in src, "C2 bootstrap 透出 weilan 键")
    # 只匹配真正的 import 语句行，注释里出现字面量不算
    import re
    ok(not re.search(r"^\s*(import|from)\s+panel_ops\b", src, re.M),
       "C3 kefu_mobile 绝不 import panel_ops（真实 import 语句）")

    print("")
    print("FAILS=%d" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
