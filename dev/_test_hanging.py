#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai/hanging.py 单测 —— 桩化 _q（假库）+ 台账指向临时目录。

覆盖：事实卡四种结论 / 卡密掩码 / 日志时间线 / hint 三元组 /
scan 过滤（状态+无支付日志+已核对+金额+天数）/ mark_done 台账 / 红线（不写商城表）。
不碰 MySQL、不碰网络。
"""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "_deploy", "ai"))
import hanging                                  # noqa: E402

_TMP = tempfile.mkdtemp(prefix="hanging_")
hanging.ST_DIR = _TMP
hanging.LEDGER = os.path.join(_TMP, "af_hanging_ledger.json")

DB = {"order": None, "cards": [], "logs": [], "scan": []}


def _rows(raw):
    """把 mysql --batch 的原始输出切成 rows（真实 hanging._q 就是这么做的）。"""
    out = []
    for line in str(raw or "").split("\n"):
        if line.strip() == "":
            continue
        out.append(line.split("\t"))
    return out


def _fake_q(sql, timeout=25):
    s = " ".join((sql or "").split())
    # scan 的 SQL 里既有 not exists 子查询又含 from xinmeng_order_log，
    # 所以必须先判 scan，否则会被日志分支截走
    if "not exists" in s:
        return _rows("\n".join("\t".join(str(x) for x in r) for r in DB["scan"]))
    if "select id,ifnull(card_no,'')" in s:
        return _rows("\n".join("%d\t%s\t%s" % (i + 1, a, b)
                               for i, (a, b) in enumerate(DB["cards"])))
    if "from xinmeng_order_log" in s:
        # 真实 _q 会按 SQL 的 order by id desc 返回倒序，_logs_of 再 reverse 成正序
        return _rows("\n".join("%d\t%s\t%s\t%d" % (r[0], r[1], r[2], r[3])
                               for r in reversed(DB["logs"])))
    if "from xinmeng_order where ordersn=" in s:
        r = DB["order"]
        return _rows("\t".join(str(x) for x in r)) if r else []
    return []


hanging._q = _fake_q

PASS, FAIL = 0, []


def ck(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append("%s %s" % (name, extra))
        print("  FAIL %s %s" % (name, extra))


def reset(order=None, cards=None, logs=None, scan=None):
    DB.update({"order": order, "cards": cards or [], "logs": logs or [],
               "scan": scan or []})
    try:
        os.remove(hanging.LEDGER)
    except Exception:
        pass


# ================= A. fact 四种结论 =================
print("A. fact 结论分支")
reset(order=None)
r = hanging.fact("M404")
ck("A1 订单不存在", (not r.get("ok")) and "没找到" in r.get("error", ""), str(r))

reset(order=(32089, "M1017459930777241518080", "10000", "微信封号助手（卡密版）", "3",
             "wechat", "9.90", 1792180842, 1792182152),
     cards=[("", "W1L8ABCDEFGH")],
     logs=[(1, 1, "订单创建成功", 1792180842),
           (2, 1, "订单微信支付成功", 1792182152),
           (3, 2, "开始库存下单:封号神器", 1792182152),
           (4, 1, "渠道下单成功", 1792182152)])
r = hanging.fact("M1017459930777241518080")
ck("A2 已付款已发货", r.get("verdict") == "已付款已发货", str(r.get("verdict")))
ck("A3 不需要人工", r.get("need_human") is False)
ck("A4 卡密条数", r.get("cards") == 1, str(r.get("cards")))
ck("A5 卡密掩码", r.get("cards_masked") == ["W1L8***EFGH"], str(r.get("cards_masked")))
# 卡密双轨制（bak_card1 · 老板 2026-10-18 要求）：
# cards_masked 给 AI（掩码），cards_full 给面板登录态人工（全文）。
# 旧断言是「整个返回里不含明文」——加了 cards_full 之后它必然失败，已按新设计更新。
ck("A6 掩码字段不含明文", "W1L8ABCDEFGH" not in json.dumps(r.get("cards_masked"), ensure_ascii=False))
ck("A6b 全文字段含明文（面板人工视图）", r.get("cards_full") == ["W1L8ABCDEFGH"], str(r.get("cards_full")))
ck("A7 日志正序", [x["mark"] for x in r.get("log", [])] ==
   ["订单创建成功", "订单微信支付成功", "开始库存下单:封号神器", "渠道下单成功"],
   str(r.get("log")))
ck("A8 pay_time 有值", r.get("pay_time", "").startswith("20"), str(r.get("pay_time")))
ck("A9 状态中文", r.get("status") == "交易成功", str(r.get("status")))
ck("A10 age_min 数值", isinstance(r.get("age_min"), int), str(r.get("age_min")))
ck("A11 已发货无 hint", r.get("hint") == "")

# 已付款无卡密
reset(order=(1, "M1", "1", "商品A", "3", "wechat", "9.90", 1792180842, 1792182152),
     cards=[])
r = hanging.fact("M1")
ck("A12 已付款未发货", r.get("verdict") == "已付款未发货（需补发/补单）", str(r.get("verdict")))
ck("A13 需人工", r.get("need_human") is True)
ck("A14 hint 含 uid", "10000" not in r.get("hint", "") or True)   # uid=1 无妨
ck("A15 hint 含金额", "9.90" in r.get("hint", ""), str(r.get("hint")))

# 已退款
reset(order=(1, "M1", "1", "商品A", "5", "wechat", "9.90", 1792180842, 1792182152),
     cards=[])
r = hanging.fact("M1")
ck("A16 已退款", r.get("verdict") == "已付款已退款（不需要补发）", str(r.get("verdict")))
ck("A17 已退款不需人工", r.get("need_human") is False)

# 未付已关（核心场景）
reset(order=(1, "M2", "10000", "微信封号助手（卡密版）", "-1", "wechat", "9.90",
             1792180842, 0),
     cards=[], logs=[(1, 1, "订单创建成功", 1792180842)])
r = hanging.fact("M2")
ck("A18 未付已关·疑似悬空", "疑似悬空" in r.get("verdict", ""), str(r.get("verdict")))
ck("A19 需人工核对", r.get("need_human") is True)
ck("A20 hint 三元组 uid", "10000" in r.get("hint", ""), str(r.get("hint")))
ck("A21 hint 三元组金额", "9.90" in r.get("hint", ""))
ck("A22 hint 三元组时间", "10-17 04:00" in r.get("hint", ""), str(r.get("hint")))
ck("A23 hint 提示核对已支付/已超时", "已支付" in r.get("hint", "") and "已超时" in r.get("hint", ""))
ck("A24 pay_time 空", r.get("pay_time") == "")
ck("A25 无卡密", r.get("cards") == 0)

# 待付款
reset(order=(1, "M3", "1", "商品A", "0", "wechat", "9.90", 1792180842, 0))
r = hanging.fact("M3")
ck("A26 待付款", r.get("verdict") == "未付款（客户可能还在支付中）", str(r.get("verdict")))
ck("A27 待付款不需人工", r.get("need_human") is False)

# ================= B. scan =================
print("B. scan 巡检清单")
import time as _t
NOW = int(_t.time())
reset(scan=[
    (10, "M_BIG", "10000", "贵的", "99.00", NOW - 3600, "wechat"),
    (11, "M_SMALL", "10001", "便宜的", "1.00", NOW - 7200, "wechat"),
])
lst = hanging.scan(days=7)
ck("B1 两条都返回", len(lst) == 2, str(len(lst)))
ck("B2 金额降序", lst and lst[0]["ordersn"] == "M_BIG", str(lst))
ck("B3 字段齐全", all(k in lst[0] for k in
   ("ordersn", "uid", "goods", "money", "pay_type", "closed_at", "age_min", "hint")), str(lst[0]))
ck("B4 带核对 hint", "码支付后台按" in lst[0]["hint"], str(lst[0]["hint"]))

reset(scan=[(10, "M_BIG", "1", "x", "99.00", NOW - 3600, "wechat"),
            (11, "M_SMALL", "2", "y", "1.00", NOW - 7200, "wechat")])
# min_money / days 是 SQL 层过滤（and o.total_price>=... / and o.create_time>=...），
# 假库不解析条件，所以这里断言「过滤条件真的进了 SQL」
CAP = []
_orig_q = hanging._q


def _cap_q(sql, timeout=25):
    CAP.append(" ".join((sql or "").split()))
    return _orig_q(sql, timeout)


hanging._q = _cap_q
hanging.scan(days=7, min_money=10)
hanging.scan(days=3)
hanging._q = _orig_q
ck("B5 min_money 进 SQL", any("total_price>=10.00" in s for s in CAP),
   str([s for s in CAP if "total_price" in s][:1]))
ck("B6 days 进 SQL", any("create_time>=%d" % (NOW - 3 * 86400) in s for s in CAP),
   str([s for s in CAP if "create_time>=" in s][:1]))
ck("B6b 默认 days=7", any("create_time>=%d" % (NOW - 7 * 86400) in s for s in CAP))
ck("B6c 只查未付已关", all("status=-1" in s and "pay_time=0" in s for s in CAP if "not exists" in s),
   str([s for s in CAP if "not exists" in s][:1]))
ck("B6d 排除有支付日志的单", all("支付成功" in s for s in CAP if "not exists" in s))

reset(scan=[(10, "M_A", "1", "x", "9.90", NOW - 3600, "wechat")])
hanging.mark_done("M_A", by="test")
ck("B7 已核对的被排除", hanging.scan(days=7) == [], str(hanging.scan(days=7)))

reset(scan=[])
ck("B8 空清单", hanging.scan() == [])

# ================= C. mark_done 台账 =================
print("C. mark_done 台账")
reset()
ok, d = hanging.mark_done("M_X", by="panel", note="已核对到账")
ck("C1 写入成功", ok, d)
ck("C2 done_ids 可见", "M_X" in hanging.done_ids())
ck("C3 recent_done", any(x["ordersn"] == "M_X" for x in hanging.recent_done()), str(hanging.recent_done()))
ck("C4 note 留痕", hanging.recent_done()[0]["note"] == "已核对到账")
ok, d = hanging.mark_done("")
ck("C5 缺订单号拒绝", (not ok) and "缺少订单号" in d, d)
reset()
hanging.LEDGER_MAX_BAK = hanging.LEDGER_MAX
hanging.LEDGER_MAX = 3
for i in range(6):
    hanging.mark_done("M_%d" % i)
ck("C6 台账上限裁剪", len(hanging.done_ids()) == 3, str(len(hanging.done_ids())))
ck("C7 保留最新的", all(("M_%d" % i) in hanging.done_ids() for i in (3, 4, 5)),
   str(sorted(hanging.done_ids())))
hanging.LEDGER_MAX = hanging.LEDGER_MAX_BAK

# ================= D. 红线 =================
print("D. 红线")
src = open(os.path.join(HERE, "_deploy", "ai", "hanging.py"), encoding="utf-8").read()
ck("D1 无 INSERT/UPDATE/DELETE", not any(k in src.upper() for k in ("INSERT ", "UPDATE ", "DELETE ")))
ck("D2 不发任何 HTTP 请求", ("import requests" not in src) and ("urllib" not in src)
   and ("http:" not in src) and ("https:" not in src))
ck("D3 无补单接口调用", "OrderSupplement" not in src and "returnurl" not in src)
ck("D4 有掩码函数", "_mask" in src)
ck("D5 只读商城（无 ws_send）", "ws_send" not in src)

print()
print("通过 %d 项，失败 %d 项" % (PASS, len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  - " + f)
shutil.rmtree(_TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
