#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修复 A 配套：面板新增的 _ops_rc() 机器可读回执。

用 AST 从 panel_ops.py 里**原样抠出**这个函数来跑（不复制一份、也不 import 整个
面板模块——它在 import 时会启动 SSE 线程），配一个假的 ops_state() 覆盖全部分支。
绝不碰真实 state/ops_pass.json。

注：S2 拆分后鉴权类代码统一落 panel_ops.py，_ops_rc 与 ops_state/ops_gate 同处一室；
HTTP 层（kefu_panel_v5.py）只负责把它塞进 /api/confirm 的拒绝回包。
"""
import ast
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "panel_ops.py")


def load_ops_rc():
    with open(SRC, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    fn = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_ops_rc":
            fn = node
            break
    if fn is None:
        raise SystemExit("panel_ops.py 里找不到 _ops_rc，函数名改了？")
    ns = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), SRC, "exec"), ns)
    return ns["_ops_rc"]


def main():
    ops_rc = load_ops_rc()
    fails = []

    def check(name, cond, extra=""):
        print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "  <- " + str(extra)))
        if not cond:
            fails.append(name)

    cases = [
        ("未设置口令", {"set": False, "locked": False, "lock_left_sec": 0}, "not_set", 0),
        ("已锁定 780s", {"set": True, "locked": True, "lock_left_sec": 780}, "locked", 13),
        ("已锁定 779s（向上取整）", {"set": True, "locked": True, "lock_left_sec": 779}, "locked", 13),
        ("已锁定 1s", {"set": True, "locked": True, "lock_left_sec": 1}, "locked", 1),
        ("已锁定但剩余 0", {"set": True, "locked": True, "lock_left_sec": 0}, "locked", 0),
        ("已设置未锁定（口令错）", {"set": True, "locked": False, "lock_left_sec": 0}, "wrong", 0),
        # 字段缺失时 set 为假 -> not_set。这是有意的：拿不到状态就走「不引导继续试口令」
        # 的那一支，比 wrong（会引导用户再试）更安全
        ("字段缺失（安全侧落到 not_set，不崩）", {}, "not_set", 0),
    ]
    for name, st, exp_state, exp_lock in cases:
        rc = ops_rc(st)
        check("%s -> state=%s lock_min=%s" % (name, exp_state, exp_lock),
              rc.get("state") == exp_state and rc.get("lock_min") == exp_lock, rc)

    # lock_left_sec 不是数字时不能抛异常（state 文件可能被手工改坏）
    rc = ops_rc({"set": True, "locked": True, "lock_left_sec": "abc"})
    check("lock_left_sec 非法值不崩且 lock_min=0",
          rc.get("state") == "locked" and rc.get("lock_min") == 0, rc)

    # st=None 时走 ops_state()：给一个会抛异常的 ops_state 验证降级
    def boom():
        raise RuntimeError("boom")

    ns_backup = ops_rc.__globals__.get("ops_state")
    ops_rc.__globals__["ops_state"] = boom
    try:
        rc = ops_rc(None)
        check("ops_state 抛异常 -> 降级为 wrong（不冒泡）", rc.get("state") == "wrong", rc)
    finally:
        if ns_backup is not None:
            ops_rc.__globals__["ops_state"] = ns_backup

    # HTTP 层必须真的把回执塞进 /api/confirm 的拒绝包里（否则手机端拿不到 state）
    # 这里查的是构建产物 kefu_panel_v5.py —— 改了源但忘了 _build_v5.py 会在这里被抓出来
    try:
        with open(os.path.join(HERE, "kefu_panel_v5.py"), encoding="utf-8") as f:
            prod = f.read()
    except Exception:
        prod = ""
    if prod:
        i = prod.find("/api/confirm")
        seg = prod[i:i + 900] if i >= 0 else ""
        check("产物 /api/confirm 调用了 _ops_rc()", "_ops_rc()" in seg, seg[:200])
        check("产物 /api/confirm 回包带 state", '"state"' in seg, seg[:300])
        check("产物 /api/confirm 回包带 lock_min", '"lock_min"' in seg, seg[:300])
    else:
        check("产物 kefu_panel_v5.py 可读", False, "没找到构建产物")

    print("\n%s" % ("ALL PASS" if not fails else "FAILED: %s" % fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
