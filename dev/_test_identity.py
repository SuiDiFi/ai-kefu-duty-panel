# -*- coding: utf-8 -*-
"""身份口径 + 复读机 两个硬闸门的单测（2026-10-19）。

全部用例取自 uid 10826 的**真实对话**（2026-10-17）——那个客户被识破机器人，
复读五轮 + 两次否认真人。先证明这两个闸门真能抓住当时那些原话，
否则等于没修。做法与 _test_promise.py 一致：从 engine.py 抠函数出来 exec。
"""
import io
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "_deploy", "ai", "engine.py")
FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s | %s" % (name, extra))


def build():
    src = io.open(SRC, encoding="utf-8").read()
    ns = {"re": re}
    exec(compile(src[src.index("_IDENTITY_CLAIM = re.compile"):src.index("def _need_lookup")],
                 "<g>", "exec"), ns)
    return ns


def main():
    ns = build()
    claims = ns["_claims_human"]
    isrep = ns["_is_repeat"]

    print("A. 身份闸门（10826 原话）")
    bad = ["不是 我是小怪兽 真人客服 你这单我帮你查着 稍等下",
           "真不是 我就是小怪兽 一直在这盯着你这单 订单号发我下",
           "我这边确实是人 你把订单号复制发我 我马上给你查",
           "我是人工客服，不是机器人"]
    for t in bad:
        ok(claims(t), "拦截自称真人：%s" % t[:20], t)
    good = ["我是小美客服。你这单我看到已付款、商城那边还是待支付，我帮你查一下",
            "你说你已经付了30元但商城显示待付款，这是付款没到账，我帮你核实",
            "窗口发不了图片确实没办法，你把订单号发我，我这边直接查"]
    for t in good:
        ok(not claims(t), "放行中性口径：%s" % t[:20], t)

    print()
    print("B. 复读机闸门：按 10826 的真实序列走（第1-2次放行，第3次拦截）")
    hist = []
    seq = ["这边帮你核实着呢 稍等下 有结果我第一时间回你",
           "还在核实 你再稍等一下",
           "我盯着呢 别急 马上回你",
           "刚看了下 还在核实 我催一下"]
    for i, t in enumerate(seq):
        hit = isrep(t, hist)
        if i < 2:
            ok(not hit, "第%d次安抚：放行（正常人也会安抚）" % (i + 1), t)
        else:
            ok(hit, "第%d次纯空话：拦截 ← 10826 的识破点" % (i + 1), t)
        hist.append({"role": "assistant", "content": t})

    print()
    print("C. 有新信息的不算复读（必须放行，否则会误伤正常答复）")
    withinfo = ["你这单 M1017460022848421888000 显示已取消，微信那边确认下",
                "刚查到你那笔 26.00 元已经到账了，刷新看下余额",
                "订单 13.00 元已发货，卡密在订单记录里，往下滑就能看到"]
    for t in withinfo:
        ok(not isrep(t, hist), "放行带硬信息：%s" % t[:22], t)

    print()
    print("D. 正常服务性回复放行（配额机制：前两次安抚是正常的）")
    h0 = []
    ok(not isrep("好的，我这边帮你查一下订单状态", h0), "第1次安抚：放行")
    h1 = h0 + [{"role": "assistant", "content": "这边帮你核实着呢 稍等下 有结果我第一时间回你"}]
    ok(not isrep("还在核实 你再稍等一下", h1), "第2次纯空话：仍放行")
    h2 = h1 + [{"role": "assistant", "content": "还在核实 你再稍等一下"}]
    ok(isrep("我盯着呢 别急 马上回你", h2), "已有2次空话后再来空话：拦截")

    print()
    print("E. 边界")
    ok(not isrep("", hist), "空串不拦")
    ok(not isrep("好", hist), "过短不拦")
    ok(not isrep("x" * 200, hist), "过长不拦")

    print()
    print("FAILS=%d" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())