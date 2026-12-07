# -*- coding: utf-8 -*-
"""AI 指挥台只读能力自测（本地跑：直连数据库，与线上同口径）。"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
# 服务器上脚本会被放到 /tmp，模块在 /root/kefu_ops，两个路径都要加
for p in ("/root/kefu_ops", HERE):
    if p and p not in sys.path:
        sys.path.insert(0, p)
import panel_ai_cmd as A

FAILS = []


def ok(c, n, extra=""):
    if c:
        print("  ok  %s" % n)
    else:
        FAILS.append(n)
        print("  FAIL %s | %s" % (n, str(extra)[:200]))


def main():
    print("=== 1) 帮助 ===")
    r = A.cmd_help()
    ok(r.get("ok"), "帮助返回 ok")
    ok("能问的" in str(r.get("数据")), "帮助含能力清单")

    print()
    print("=== 2) 查客户（真实 uid 10046 / 14564）===")
    for uid in ("10046", "14564"):
        r = A.cmd_customer(uid)
        ok(r.get("ok"), "查客户 %s" % uid, r.get("error"))
        if r.get("ok"):
            d = r["数据"]
            print("       %s 余额=%s 等级=%s 有效订单=%s 消费=%s"
                  % (d.get("昵称"), d.get("余额"), d.get("等级"),
                     d.get("有效订单"), d.get("累计消费")))

    print()
    print("=== 3) 查客户异常输入 ===")
    ok(not A.cmd_customer("").get("ok"), "空 uid 拒绝")
    ok(not A.cmd_customer("abc").get("ok"), "非数字拒绝")
    ok(not A.cmd_customer("999999999").get("ok"), "不存在会员拒绝")

    print()
    print("=== 4) 查商品（真实关键词）===")
    for kw in ("小黄鸭", "小薇薇"):
        r = A.cmd_goods(kw)
        ok(r.get("ok"), "查商品 %s" % kw, r.get("error"))
        if r.get("ok"):
            it = r["数据"][0]
            print("       %s 售价=%s 成本=%s 链接=%s"
                  % (it.get("名称"), it.get("售价"), it.get("成本"), it.get("链接")[:46]))
            ok(str(it.get("链接", "")).startswith("https://"), "链接是完整 https")

    print()
    print("=== 5) 查商品异常 ===")
    ok(not A.cmd_goods("").get("ok"), "空关键词拒绝")
    ok(not A.cmd_goods("x").get("ok"), "太短拒绝")

    print()
    print("=== 6) 查订单（真实订单号）===")
    sn = "D1019460678553290145792"
    r = A.cmd_order(sn)
    ok(r.get("ok"), "查订单", r.get("error"))
    if r.get("ok"):
        d = r["数据"]
        print("       %s 状态=%s 金额=%s 卡密=%s"
              % (d.get("商品"), d.get("状态"), d.get("金额"), d.get("卡密数")))

    print()
    print("=== 7) 自然语言解析 ===")
    cases = [
        ("查客户 10046", "客户"),
        ("帮我看看客户10046的余额", "客户"),
        ("查商品 小黄鸭", "商品"),
        ("安卓小黄鸭月卡多少钱", "商品"),
        ("查订单 D1019460678553290145792", "订单"),
        ("帮助", "帮助"),
    ]
    for t, want in cases:
        r = A.run(t)
        ty = str(r.get("类型") or "")
        ok(want in ty or r.get("ok"), "解析「%s」→ %s" % (t, ty), r.get("error"))
    r = A.run("查客户")
    ok(not r.get("ok") and r.get("类型") == "需要补充", "缺参数时提示补充", r)
    r = A.run("随便说点什么")
    ok(not r.get("ok"), "听不懂时明确说没听懂")

    print()
    print("FAILS=%d" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())