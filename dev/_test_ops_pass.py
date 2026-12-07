# -*- coding: utf-8 -*-
"""操作口令（资金类动作第二因子）单测。

从 panel_ops.py 里把「操作口令」整段抠出来 exec —— 不 import 整个面板（那要连 MySQL）。
覆盖：未设置即拒绝 / 首次设置 / 校验 / 爆破锁定 / 改口令 / 明文不落盘 / 与登录口令隔离。
"""
import os
import sys
import json
import time
import stat
import shutil
import tempfile

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel_ops.py")

_TMP = tempfile.mkdtemp(prefix="ops_pass_")
FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s %s" % (name, extra))


def build():
    src = open(SRC, "r", encoding="utf-8").read()
    a = src.index("OPS_FILE = os.path.join")
    b = len(src)      # panel_ops.py 里「码支付登录态」之后就是文件尾
    code = src[a:b]
    ns = {"os": os, "time": time, "ST": _TMP, "AUTH": {"user": "kefu", "pass": "login-pwd-123"},
          "secrets": __import__("secrets"), "datetime": __import__("datetime")}

    class _KW(object):
        @staticmethod
        def load_json(p, d=None):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return d

        @staticmethod
        def save_json(p, d):
            with open(p, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)

    ns["kw"] = _KW
    exec(compile(code, "<ops_pass>", "exec"), ns)
    return ns


def wipe():
    p = os.path.join(_TMP, "ops_pass.json")
    if os.path.exists(p):
        os.remove(p)


def cur():
    p = os.path.join(_TMP, "ops_pass.json")
    if not os.path.exists(p):
        return None
    return json.load(open(p, "r", encoding="utf-8"))


def main():
    ns = build()
    f = os.path.join(_TMP, "ops_pass.json")

    # ---------- A 未设置：一律拒绝 ----------
    print("A. 未设置操作口令时资金动作必须被拒")
    wipe()
    ns["_OPS_FAILS"][:] = []
    ns["_OPS_LOCK_UNTIL"] = 0.0
    st = ns["ops_state"]()
    ok(st["set"] is False, "A1 state.set=False", st)
    ok(st["set_at"] == "", "A2 没设过就没有设置时间", st)
    ok(st["locked"] is False, "A3 未设置不算锁定", st)
    o1, m1 = ns["ops_check"]("whatever")
    ok(o1 is False and "还没设置" in m1, "A4 任意口令都拒（提示去设置）", m1)
    o2, m2 = ns["ops_check"]("")
    ok(o2 is False and "还没设置" in m2, "A5 空口令同样拒", m2)
    og, gm = ns["ops_gate"]({"ops_pass": "x"})
    ok(og is False and gm == m1, "A6 ops_gate 与 ops_check 一致", gm)

    # ---------- B 首次设置 ----------
    print("B. 首次设置")
    wipe()
    ok(ns["ops_set"]("", "123")[0] is False, "B1 少于 6 位拒")
    ok(ns["ops_set"]("", "12345")[0] is False, "B2 5 位仍拒")
    o, m = ns["ops_set"]("", "login-pwd-123")
    ok(o is False and "不能和登录密码相同" in m, "B3 与登录口令相同拒", m)
    ok(not os.path.exists(f), "B4 被拒时不写文件")
    o, m = ns["ops_set"]("", "Ops#2026ok")
    ok(o is True and "设置" in m, "B5 首次设置成功", m)
    ok(os.path.exists(f), "B6 写盘")
    d = cur()
    ok(bool(d.get("hash")) and bool(d.get("salt")), "B7 存了 hash+salt", d)
    ok("Ops#2026ok" not in json.dumps(d, ensure_ascii=False), "B8 明文不落盘")
    ok(bool(d.get("set_at")), "B9 记了设置时间", d)
    md = os.stat(f).st_mode
    # Windows 的 os.chmod 只能切只读位，权限位断言只在类 unix 上有意义
    if os.name == "posix":
        ok((md & stat.S_IRWXG) == 0 and (md & stat.S_IRWXO) == 0, "B10 文件权限 600", oct(md))
    else:
        ok(True, "B10 文件权限 600（Windows 跳过权限位断言）")

    # ---------- C 校验 ----------
    print("C. 校验")
    o, m = ns["ops_check"]("Ops#2026ok")
    ok(o is True and m == "", "C1 正确口令通过", m)
    ok(ns["ops_state"]()["fails"] == 0, "C2 通过后失败计数清零")
    o, m = ns["ops_check"]("Ops#2026ok ")
    ok(o is False, "C3 尾部空格不算（不做 trim 放宽）", m)
    ns["_OPS_FAILS"][:] = []          # C3 已经记了一次失败，这里清零再测计数文案
    o, m = ns["ops_check"]("bad")
    ok(o is False and "还可试 4 次" in m, "C4 错 1 次→剩 4 次", m)
    ok(ns["ops_state"]()["fails"] == 1, "C5 state 反映失败计数")
    o, m = ns["ops_check"]("Ops#2026ok")
    ok(o is True, "C6 中间对了就清零")
    ok(ns["ops_state"]()["fails"] == 0, "C7 清零生效")

    # ---------- D 爆破锁定 ----------
    print("D. 连续错 5 次锁定")
    ns["_OPS_FAILS"][:] = []
    for i in range(4):
        o, m = ns["ops_check"]("bad%d" % i)
        ok(o is False and "还可试" in m, "D1.%d 第%d次错仍可试" % (i + 1, i + 1), m)
    o, m = ns["ops_check"]("bad5")
    ok(o is False and "已锁定" in m, "D2 第 5 次触发锁定", m)
    ok(ns["ops_state"]()["locked"] is True, "D3 state.locked=True")
    ok(ns["ops_state"]()["lock_left_sec"] > 800, "D4 锁定 900 秒", ns["ops_state"]())
    o, m = ns["ops_check"]("Ops#2026ok")
    ok(o is False and "已锁定" in m, "D5 锁定期内正确口令也拒", m)
    ns["_OPS_LOCK_UNTIL"] = time.time() - 1      # 模拟过期
    o, m = ns["ops_check"]("Ops#2026ok")
    ok(o is True, "D6 锁定过期后恢复", m)
    ok(ns["ops_state"]()["locked"] is False, "D7 过期后 locked=False")

    # ---------- E 改口令 ----------
    print("E. 改口令必须带旧口令")
    o, m = ns["ops_set"]("wrong-old", "NewOps#999")
    ok(o is False, "E1 旧口令错→拒", m)
    ok(cur().get("hash") == d.get("hash"), "E2 被拒时盘上没变")
    o, m = ns["ops_set"]("Ops#2026ok", "NewOps#999")
    ok(o is True and "更新" in m, "E3 旧口令对→更新成功", m)
    o, m = ns["ops_check"]("Ops#2026ok")
    ok(o is False, "E4 旧口令失效")
    o, m = ns["ops_check"]("NewOps#999")
    ok(o is True, "E5 新口令生效", m)
    o, m = ns["ops_set"]("NewOps#999", "login-pwd-123")
    ok(o is False and "不能和登录密码相同" in m, "E6 改成登录口令也被拒", m)

    # ---------- F 状态不外泄 ----------
    print("F. 状态接口绝不回传口令")
    st = ns["ops_state"]()
    ok(set(["set", "set_at", "locked", "lock_left_sec", "fails", "max_fails"]) == set(st.keys()),
       "F1 字段固定六个", st)
    ok("NewOps#999" not in json.dumps(st, ensure_ascii=False), "F2 不含明文")
    ok("hash" not in st and "salt" not in st, "F3 不含摘要/盐", st)

    # ---------- G 文件被删 → 回到未设置 ----------
    print("G. 删文件即回到未设置（运维找回路径）")
    wipe()
    o, m = ns["ops_check"]("NewOps#999")
    ok(o is False and "还没设置" in m, "G1 删后拒绝", m)
    ok(ns["ops_state"]()["set"] is False, "G2 state 同步")

    print("")
    print("FAILS=%d" % len(FAILS))
    shutil.rmtree(_TMP, ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
