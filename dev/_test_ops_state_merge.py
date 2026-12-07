# -*- coding: utf-8 -*-
"""A-5 单测：GET /api/ops_pass 的响应组装 ops_pass_state()（kefu_panel_v4.py HTTP 层）。

不 import 整个 v4（要连 MySQL），从源码抠出 ops_pass_state 函数体 exec，
桩掉 ops_state / _ops_rc。覆盖：
  A 三态映射（not_set / ok / locked）
  B _ops_rc 的「拒绝回执」wrong 在查询语境翻成 ok（关键：不误显未设置）
  C lock_min 透传与兜底
  D 旧字段保留兼容（set/locked/lock_left_sec 原样）
"""
import os
import sys

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kefu_panel_v4.py")
FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s %s" % (name, extra))


def build(ops_state_ret, ops_rc_ret=None, rc_raises=False):
    src = open(SRC, "r", encoding="utf-8").read()
    a = src.index("def ops_pass_state():")
    b = src.index("\ndef page_html():", a)
    code = src[a:b]
    ns = {"ops_state": lambda: dict(ops_state_ret),
          "_ops_rc": (lambda st: (_ for _ in ()).throw(RuntimeError("boom"))) if rc_raises
                     else (lambda st: dict(ops_rc_ret or {}))}
    exec(compile(code, "<ops_pass_state>", "exec"), ns)
    return ns["ops_pass_state"]


def main():
    base = {"set": True, "set_at": "2026-10-01", "locked": False,
            "lock_left_sec": 0, "fails": 0, "max_fails": 5}

    print("A. 三态映射")
    r = build(dict(base, set=False), {"state": "not_set", "lock_min": 0})()
    ok(r["state"] == "not_set", "A1 未设置 → not_set", r)
    r = build(base, {"state": "wrong", "lock_min": 0})()
    ok(r["state"] == "ok", "A2 已设未锁 → ok（_ops_rc 的 wrong 是拒绝语境，查询要翻 ok）", r)
    r = build(dict(base, locked=True, lock_left_sec=720),
              {"state": "locked", "lock_min": 12})()
    ok(r["state"] == "locked" and r["lock_min"] == 12, "A3 锁定 → locked + lock_min 透传", r)

    print("B. 兜底")
    r = build(base, None, rc_raises=True)()
    ok(r["state"] == "ok" and r["lock_min"] == 0, "B1 _ops_rc 抛异常 → 按 ops_state 本地推导", r)
    r = build(dict(base, locked=True, lock_left_sec=60), None, rc_raises=True)()
    ok(r["state"] == "locked" and r["lock_min"] == 0, "B2 异常时 locked 仍正确、lock_min 退化 0", r)

    print("C. 旧字段兼容（手机端旧逻辑读 set/locked 布尔）")
    r = build(base, {"state": "wrong", "lock_min": 0})()
    ok(r["set"] is True and r["locked"] is False and r["lock_left_sec"] == 0
       and r["max_fails"] == 5, "C1 旧字段一个不少且原样", r)

    print("")
    print("FAILS=%d" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
