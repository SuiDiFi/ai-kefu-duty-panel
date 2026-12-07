# -*- coding: utf-8 -*-
"""B2-3 冒烟：panel_shared 纯读模块的 import 边界（绝不连带 panel_ops/mall/aftersale/cfg）。

核心安全性质：手机进程 import panel_shared 时，不能触发 panel_ops 模块体的
ensure_auth() 落盘副作用，也不能在手机进程里另起一套 _OPS_FAILS/_OPS_LOCK_UNTIL。
证明方式：import panel_shared 之后，sys.modules 里绝不能出现 panel_ops / panel_mall /
panel_aftersale / panel_cfg。

依赖 kefu_watch/kefu_action/kefu_learn 从 baseline/kefu_ops 取（与手机端测试同源），
panel_shared / panel_common 从 dev/ 取。全程只读，不写任何 state 文件。
用法：C:/Python314/python.exe dev/_test_import_shared.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BASELINE = os.path.join(ROOT, "baseline", "kefu_ops")

FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s %s" % (name, extra))


def main():
    # 顺序要紧：后插的在前。BASELINE 先插（提供 kefu_watch/kefu_action/kefu_learn），
    # HERE 后插保证 import panel_shared / panel_common 命中的是 dev/ 下改过的那份。
    sys.path.insert(0, BASELINE)
    sys.path.insert(0, HERE)

    import panel_shared

    print("A. import 边界（无 panel_ops/mall/aftersale/cfg 连带）")
    for bad in ("panel_ops", "panel_mall", "panel_aftersale", "panel_cfg"):
        ok(bad not in sys.modules, "%s 不在 sys.modules" % bad)

    print("B. 5 个纯读函数可用")
    for fn in ("today_audit", "hist_load", "hist_closed_uids", "needs_load", "demands"):
        ok(callable(getattr(panel_shared, fn, None)), "panel_shared.%s 可调用" % fn)

    print("C. today_audit 的 limit 语义锁（默认 600，None/<=0 全量）")
    ok(panel_shared.today_audit.__defaults__ == (600,),
       "默认 limit=600 不变（面板 stats()/overview() 依赖）",
       panel_shared.today_audit.__defaults__)
    ok(isinstance(panel_shared.today_audit(limit=None), list), "limit=None 返回 list（全量）")
    ok(isinstance(panel_shared.hist_load(), list), "hist_load 返回 list")
    ok(isinstance(panel_shared.hist_closed_uids(), set), "hist_closed_uids 返回 set")
    ok(isinstance(panel_shared.needs_load(), dict), "needs_load 返回 dict")
    ok(isinstance(panel_shared.demands(), list), "demands 返回 list")

    print("D. 源码级 import 白名单（防后续手误把 panel_ops 加回来）")
    import re
    src = open(os.path.join(HERE, "panel_shared.py"), "r", encoding="utf-8").read()
    # 只匹配行首的真实 import 语句，注释/docstring 里出现字面量不算
    for bad in ("panel_ops", "panel_mall", "panel_aftersale", "panel_cfg"):
        pat = re.compile(r"^\s*(?:import\s+%s\b|from\s+%s\s+import)" % (bad, bad), re.M)
        ok(not pat.search(src), "panel_shared.py 源码不含真实 import %s" % bad)

    print("")
    print("FAILS=%d" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
