# -*- coding: utf-8 -*-
"""本地自测：空头支票闸门的识别准确度（不联网、不碰线上）。"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
path = os.path.join(HERE, "_deploy", "ai", "engine.py")

# engine.py 依赖 datatools/kefu_watch，直接 import 会炸；只取两个正则函数所在片段来测
src = open(path, encoding="utf-8").read()
ns = {"re": __import__("re")}
start = src.index("_ACTION_PROMISE")
end = src.index("def _need_lookup")
exec(src[start:end], ns)          # 只执行正则与两个判定函数

should_hit = [
    "我这边也帮你重新发一次 稍等下",           # 本次事故原话
    "两单都核了 卡密在订单详情里 我这边也帮你重新发一次 稍等下",
    "我这就给你发 你等下",
    "马上给你发 稍等",
    "帮你补发一次 你别急",
    "重发一次给你 等下留意下",
]
should_not_hit = [
    "帮你查了 卡密早就发你了 订单详情往下滑看卡密那栏",   # 过去时陈述
    "查了 15:03 那单已经付成功也发了 卡密在订单详情里 复制完整别带空格",
    "这个我给你换个同类的能用 你那边发起售后我赶紧给你通过",  # 换货走售后，不是"发"
    "已经帮你提交了 客服确认后就发给你",                  # 如实说法（含'发给你'但是已提交语境）
    "你打商城客服电话051883026697 补款补发都能办",        # 指引客户自己办
]

bad = 0
for t in should_hit:
    ok = ns["_promises_action"](t)
    print("%-6s 应命中     %s" % ("OK" if ok else "FAIL", t[:44]))
    bad += 0 if ok else 1
for t in should_not_hit:
    ok = ns["_promises_action"](t)
    print("%-6s 不应命中   %s" % ("OK" if not ok else "FAIL", t[:44]))
    bad += 0 if not ok else 1
print("\nhit=%d miss=%d -> %s" % (len(should_hit), len(should_not_hit),
                                  "PROMISE_TEST_OK" if bad == 0 else "FAILED %d" % bad))
sys.exit(1 if bad else 0)
