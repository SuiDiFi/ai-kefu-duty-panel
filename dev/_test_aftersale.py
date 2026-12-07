#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""aftersale.py 单测 —— 假数据库全矩阵，不碰 MySQL。

覆盖：问题类型识别 / 退款投诉信号 / 时效政策解析与套用 / 成本字段回落 /
替代品四项护栏 / 路由（自助 vs 决策 vs 投诉硬决策）/ 降级兜底 /
「绝不主动提退款」话术纪律 / 解决状态助手。
"""
import datetime
import json
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "baseline", "kefu_ops"))

from ai import aftersale as af                      # noqa: E402
from ai import datatools as dt                      # noqa: E402

NOW = int(datetime.datetime(2026, 10, 16, 1, 0, 0).timestamp())
H36 = NOW - 36 * 3600          # 36 小时前（5 天窗口内）
H200 = NOW - 200 * 3600        # 200 小时前（超 5 天、超 72 小时）
H10 = NOW - 10 * 3600

# 商品: (gid, name, cats, cost, price1, sales)
GOODS = [
    (501, "安卓分身7天卡", "9", "2.0", "0", 100),
    (502, "安卓分身3天卡", "9", "2.5", "0", 80),
    (503, "安卓分身月卡", "9", "2.8", "0", 10),
    (504, "云端喵喵天卡", "10", "0.8", "0", 50),
    (505, "安卓分身年卡", "9", "3.6", "0", 5),
    (601, "斗战神59包不退换", "8,313", "1.2", "0", 30),
    (602, "轻语活动码", "313", "0.5", "0", 200),
    (603, "轻语活动码Pro", "313", "", "0.4", 20),      # cost_value 空 -> price1 兜底
    (604, "测试卡A", "9", "", "", 5),                    # 成本全空
]
CATS = {8: ("苹果分身", 0), 9: ("安卓份身", 0), 10: ("云端喵喵", 0),
        11: ("云端转发", 0), 313: ("苹果活动", 0)}
PRICES = {2: {501: "12.0", 502: "6.0", 503: "10.0", 504: "3.0", 505: "30.0",
              601: "5.0", 602: "10.5", 603: "8.0"}}
ORDERS = {
    "D202610120001": (1, "D202610120001", 1001, 501, "安卓分身7天卡", "12.0", "12.0", 1, "3", H36, H36, "0"),
    "D202610010002": (2, "D202610010002", 1001, 601, "斗战神59包不退换", "5.0", "5.0", 1, "3", H10, H10, "0"),
    "D202609010003": (3, "D202609010003", 1001, 502, "安卓分身3天卡", "6.0", "6.0", 1, "3", H200, H200, "0"),
    "D202610120005": (5, "D202610120005", 1001, 503, "安卓分身月卡", "10.0", "10.0", 1, "3", H36, H36, "0"),
    "D202610120009": (9, "D202610120009", 2002, 501, "安卓分身7天卡", "12.0", "12.0", 1, "3", H36, H36, "0"),
}


class FakeDB(object):
    def __init__(self):
        self.fail = False

    def q(self, sql, timeout=25):
        if self.fail:
            raise RuntimeError("db down")
        s = " ".join(sql.split())
        head = s.split(" from ")[0]
        if "xinmeng_goods_category" in s:
            return [[str(i), n, str(p)] for i, (n, p) in CATS.items()]
        if "xinmeng_member where id=" in s:
            m = re.search(r"id=(\d+)", s)
            mid = int(m.group(1))
            if mid != 1001:
                return []
            if "nickname" not in head:
                return [["2"]]                       # level_id 回填查询
            return [["1001", "测试客户", "0", "0", "2", "0"]]
        if "xinmeng_order where ordersn=" in s:
            m = re.search(r"ordersn='([^']+)'", s)
            r = ORDERS.get(m.group(1))
            return [list(r)] if r else []
        if "xinmeng_order where uid=" in s:
            m = re.search(r"uid=(\d+)", s)
            rows = [list(r) for r in ORDERS.values() if int(r[2]) == int(m.group(1))]
            rows.sort(key=lambda r: -int(r[0]))
            return rows[:1]
        if "xinmeng_goods where id=" in s:
            m = re.search(r"id=(\d+)", s)
            g = next((x for x in GOODS if int(x[0]) == int(m.group(1))), None)
            if not g:
                return []
            if "goods_name" in head:                # _goods_by_id
                return [[g[0], g[1], g[2], g[3], g[4]]]
            if "price1" in head:                    # cost_value + price1
                return [[g[3], g[4]]]
            return [[g[3]]]                         # 仅 cost_value
        if "xinmeng_goods" in s and "regexp" in s:  # 替代品检索
            m = re.search(r"cost_value between ([\d.]+) and ([\d.]+)", s)
            lo, hi = float(m.group(1)), float(m.group(2))
            m2 = re.search(r"id<>(\d+)", s)
            excl = int(m2.group(1)) if m2 else -1
            m3 = re.search(r"regexp '\(\^\|,\)\(([^)]+)\)", s)
            catids = set((m3.group(1) if m3 else "").split("|"))
            out = []
            for g in GOODS:
                if int(g[0]) == excl:
                    continue
                try:
                    c = float(g[3] or 0)
                except Exception:
                    c = 0.0
                if not (lo <= c <= hi):
                    continue
                if not (set(x.strip() for x in str(g[2] or "").split(",")) & catids):
                    continue
                out.append([g[0], g[1], g[2], g[3], g[5], 99])
            out.sort(key=lambda r: -int(r[4] or 0))
            return out
        if "xinmeng_goods" in s and " like " in s:  # _find_goods_row 前缀匹配
            m = re.search(r"like '([^']+)%'", s)
            pref = m.group(1) if m else ""
            for g in GOODS:
                if g[1].startswith(pref):
                    return [[g[0], g[1], "", "", g[2], g[3], "", "", "1", "0", g[5], "99"]]
            return []
        if "xinmeng_vip_goods_price" in s:
            return []
        if "xinmeng_goods_price" in s:
            m = re.search(r"goods_id in \(([^)]+)\)", s)
            gids = [x.strip() for x in m.group(1).split(",")] if m else []
            if "group by goods_id" in s:            # 无等级兜底：各等级最高价
                out = []
                for gid in gids:
                    vs = [float(p[gid]) for p in PRICES.values() if gid in p]
                    if vs:
                        out.append([gid, "%.2f" % max(vs)])
                return out
            ml = re.search(r"level_id=(\d+)", s)
            lvl = int(ml.group(1)) if ml else 0
            tbl = PRICES.get(lvl, {})
            return [[gid, tbl[gid]] for gid in gids if gid in tbl]
        raise AssertionError("unexpected sql: " + s[:180])


FAKE = FakeDB()
af._q = FAKE.q
dt._q = FAKE.q

SESS = {"uid": "1001", "mid": 1001, "is_tourist": 0, "nickname": "测试客户"}
SESS_GUEST = {"uid": "8888", "mid": None, "is_tourist": 1, "nickname": ""}

PASS = FAIL = 0
FAILS = []


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(name + (" | " + str(extra) if extra else ""))
        print("FAIL %s %s" % (name, extra))


# ---------- 组1：问题类型识别 ----------
check("类型-闪退", af.classify_problem("安卓分身用不了 一直闪退 给我退款")[0] == "闪退")
check("类型-链接", af.classify_problem("链接打不开 进不去")[0] == "链接打不开")
check("类型-下载", af.classify_problem("下载不了 装不上")[0] == "无法下载")
check("类型-不会用", af.classify_problem("这个怎么用 看不懂")[0] == "不会使用")
check("类型-未发货", af.classify_problem("我付款了 没发货")[0] == "支付未发货")
check("类型-封号", af.classify_problem("账号被封了 登录不了")[0] == "封号")
check("类型-其他", af.classify_problem("今天天气不错")[0] == "其他")
check("类型-软件打不开不算链接", af.classify_problem("软件打不开啊")[0] == "闪退")
check("链接优先于闪退", af.classify_problem("闪退 而且链接也打不开")[0] == "链接打不开")
check("信号-退款", af.refund_demand("给我退款"))
check("信号-无退款", not af.refund_demand("闪退了 帮我看下"))
check("信号-投诉", af.complaint_demand("我要投诉你们"))
check("信号-赔偿算投诉", af.complaint_demand("必须赔偿"))

# ---------- 组2：政策解析 ----------
pol = af.load_policy()
check("政策-苹果分身5天", pol.get(8, {}).get("window_hours") == 120)
check("政策-安卓5天", pol.get(9, {}).get("window_hours") == 120)
check("政策-苹果活动不退", pol.get(313, {}).get("refundable") is False)
check("政策-云端72小时", pol.get(10, {}).get("window_hours") == 72)
# 时长卡（数字+天卡/周卡）一律不予退还（用户 2026-10-16 决策）
p2 = af._policy_for((501, "安卓分身7天卡", "9", "2.0", "0"), H36, NOW)
check("政策-7天卡不予退还", p2["refundable"] is False and p2.get("duration_card") is True
      and "天卡" in p2["basis"], p2)
p3 = af._policy_for((502, "安卓分身3天卡", "9", "2.5", "0"), H200, NOW)
check("政策-3天卡不予退还", p3["refundable"] is False and p3.get("duration_card") is True, p3)
# 纯天卡（无数字前缀）不可退但不打时长卡标记，仍走常规不可退换流程（可走换货护栏）
p2c = af._policy_for((504, "云端喵喵天卡", "10", "0.8", "0"), H36, NOW)
check("政策-纯天卡不退无时长标记", p2c["refundable"] is False and not p2c.get("duration_card"), p2c)
# 普通安卓分身商品（月卡）仍走 5 天时效窗口
p2b = af._policy_for((503, "安卓分身月卡", "9", "2.8", "0"), H36, NOW)
check("政策-月卡窗口内", p2b["refundable"] is True and p2b.get("in_window") is True)
p3b = af._policy_for((503, "安卓分身月卡", "9", "2.8", "0"), H200, NOW)
check("政策-月卡超窗口", p3b["refundable"] is True and p3b.get("in_window") is False)
p4 = af._policy_for((601, "斗战神59包不退换", "8,313", "1.2", "0"), H10, NOW)
check("政策-名称硬识别", p4["refundable"] is False and "不退换" in p4["basis"])
p5 = af._policy_for((602, "轻语活动码", "313", "0.5", "0"), H10, NOW)
check("政策-活动码分类不退", p5["refundable"] is False)
p6 = af._policy_for(None, H36, NOW)
check("政策-无商品", p6["refundable"] is None)

# ---------- 组3：成本字段 ----------
c1 = af._goods_cost(501)
check("成本-cost_value", c1 == (2.0, "cost_value"), c1)
c2 = af._goods_cost(603)
check("成本-price1兜底", c2 == (0.4, "price1"), c2)
c3 = af._goods_cost(604)
check("成本-全空", c3[0] == 0.0 and c3[1] == "成本为空", c3)

# ---------- 组4：路由 ----------
card = af.analyze(SESS, "安卓分身用不了 一直闪退", now=NOW)
check("路由-自助类无退款", card["route"] == "self_service", card["route"])
check("路由-原因", "自助" in card["route_reason"])
card = af.analyze(SESS, "闪退了 给我退款", now=NOW)
check("路由-首提退款仍先解决", card["route"] == "self_service", card["route"])
card = af.analyze(SESS, "闪退了 到底退不退", pressured=True, now=NOW)
check("路由-解决后仍施压转决策", card["route"] == "decision", card["route"])
card = af.analyze(SESS, "账号被封了 给我退款", now=NOW)
check("路由-封号必决策", card["route"] == "decision" and card["problem"]["type"] == "封号")
card = af.analyze(SESS, "闪退了 我要投诉你们", now=NOW)
check("路由-投诉硬决策", card["route"] == "decision" and card["complaint"] is True)
card = af.analyze(SESS, "东西有问题 要退款", now=NOW)
check("路由-无法归类转决策", card["route"] == "decision" and card["problem"]["type"] == "其他")
card = af.analyze(SESS_GUEST, "闪退了 给我退款", now=NOW)
check("路由-游客可自助", card["route"] == "self_service" and card["order"]["found"] is False)

# ---------- 组5：订单归属与时效套用 ----------
card = af.analyze(SESS, "7天卡有问题 退款", ordersn="D202610120001", now=NOW)
check("订单-按单号命中", card["order"]["found"] and card["order"]["ordersn"] == "D202610120001")
check("订单-7天卡不予退还", card["policy"]["refundable"] is False
      and card["policy"].get("duration_card") is True, card["policy"])
check("订单-不归属忽略", af.analyze(SESS, "退款", ordersn="D202610120009", now=NOW)["order"]["found"] is False)
card = af.analyze(SESS, "3天卡要退款", ordersn="D202609010003", now=NOW)
check("订单-3天卡也退不了", card["policy"]["refundable"] is False
      and card["policy"].get("duration_card") is True and card["route"] == "decision", card["route"])
# 普通商品仍走时效窗口（月卡订单，36 小时内）
card = af.analyze(SESS, "月卡要退款", ordersn="D202610120005", now=NOW)
check("订单-月卡窗口内可退", card["policy"].get("in_window") is True
      and card["route"] == "decision", card["policy"])
card = af.analyze(SESS, "活动码要退款", ordersn="D202610010002", now=NOW)
check("订单-不可退换", card["policy"]["refundable"] is False and "不支持退换" in card["suggestion"])
card = af.analyze(SESS, "有问题", ordersn="D999999999999", now=NOW)
check("订单-单号错不回落", card["order"]["found"] is False and "可能单号有误" in card["order"]["note"])

# ---------- 组6：替代品护栏 ----------
# 换货就绪链路用斗战神（活动码不可退、非时长卡）驱动
card = af.analyze(SESS, "斗战神闪退 退款", ordersn="D202610010002", now=NOW)
sw = card["swap"]
check("替代品-已考虑", sw["considered"] is True)
check("替代品-就绪", sw["ready"] is True, sw)
check("替代品-同分类候选", sw["alt"] and sw["alt"]["name"] == "轻语活动码", sw.get("alt"))
check("替代品-护栏四项", all(sw["alt"]["guards"].values()), sw["alt"]["guards"] if sw.get("alt") else sw)
# 时长卡不走换货：只安抚+汇报人工（用户 2026-10-16 决策）
card = af.analyze(SESS, "7天卡闪退 退款", ordersn="D202610120001", now=NOW)
sw = card["swap"]
check("替代品-时长卡不走换货", sw["considered"] is False and sw["ready"] is False
      and "不走换货" in sw["note"], sw)
# 时长卡也不能当"替代品"推出去：月卡（2.8 元）同分类候选只有 501/502，全是时长卡
sw_dur = af._find_swap(503, "安卓分身月卡", 2.8, [9], SESS, 10.0)
check("替代品-时长卡不做替代品", sw_dur["ready"] is False and sw_dur["alt"] is None
      and "时长卡" in sw_dur["note"], sw_dur)
card = af.analyze(SESS, "斗战神要退款", ordersn="D202610010002", now=NOW)
sw2 = card["swap"]
check("替代品-活动码1.2元可考虑", sw2["considered"] is True)
check("替代品-活动码找到合规替代", sw2["ready"] is True and sw2["alt"]["name"] == "轻语活动码", sw2)
sw2b = af._find_swap(501, "安卓分身7天卡", 2.0, [777], SESS, 12.0)   # 空分类，无候选
check("替代品-无合规候选", sw2b["ready"] is False and "没找到" in sw2b["note"], sw2b)
card = af.analyze(SESS, "年卡要退款", ordersn="D202610120001", now=NOW)
# 505 年卡成本 3.6 不在 0-3 区间：直接构造原商品成本 >3 的场景
sw3 = af._find_swap(505, "安卓分身年卡", 3.6, [9], SESS, 30.0)
check("替代品-原品超3元不考虑", sw3["considered"] is False and "超过" in sw3["note"])
sw4 = af._find_swap(501, "安卓分身7天卡", 2.0, [9], SESS, 3.0)   # 利润 1 < 2.5*2
check("替代品-利润垫不达标", sw4["ready"] is False and "利润垫" in sw4["note"], sw4["note"])
sw5 = af._find_swap(604, "测试卡A", 0.0, [9], SESS, 12.0)
check("替代品-成本未知不硬算", sw5["considered"] is False and sw5["ready"] is False)

# ---------- 组7：建议话术纪律（用户明确修正） ----------
card = af.analyze(SESS, "闪退了 给我退款", now=NOW)
check("纪律-不主动提退款", "还想退" not in card["suggestion"] and "随时说" not in card["suggestion"],
      card["suggestion"])
card = af.analyze(SESS, "闪退了 到底退不退", pressured=True, now=NOW)
check("纪律-决策建议也不承诺退", "给你退" not in card["suggestion"] and "马上退" not in card["suggestion"])
card = af.analyze(SESS, "活动码要退款", ordersn="D202610010002", now=NOW)
check("纪律-不可退换先安抚口径", "先安抚" in card["suggestion"] and "不承诺退" in card["suggestion"],
      card["suggestion"])
card = af.analyze(SESS, "7天卡要退款", ordersn="D202610120001", now=NOW)
check("纪律-时长卡安抚后汇报", "话术安抚" in card["suggestion"] and "汇报人工" in card["suggestion"]
      and "不走换货" in card["suggestion"], card["suggestion"])

# ---------- 组8：降级兜底 ----------
FAKE.fail = True
card = af.analyze(SESS, "闪退了 给我退款", now=NOW)
check("兜底-库挂掉不卡单", card["ok"] is False and card["route"] == "decision", card)
FAKE.fail = False

# ---------- 组9：卡片结构与依据 ----------
card = af.analyze(SESS, "7天卡闪退 退款", ordersn="D202610120001", pressured=True, now=NOW)
for k in ("ok", "route", "problem", "order", "policy", "cost", "swap", "suggestion", "basis"):
    check("结构-%s" % k, k in card)
check("依据-非空", len(card["basis"]) >= 4, card["basis"])
check("依据-含时效", any("时效" in b for b in card["basis"]))
check("依据-含成本字段", any("cost_value" in b for b in card["basis"]))
check("成本-利润计算", card["cost"]["profit"] == 10.0, card["cost"])
check("标记-退款诉求", card["refund_demand"] is True and card["pressured"] is True)
check("标记-时长卡", card["policy"].get("duration_card") is True)

# ---------- 组10：解决状态助手 ----------
tmp = tempfile.mkdtemp()
af.mark_solved("1001", "闪退", "D202610120001", state_dir=tmp)
check("状态-标记后近期", af.solved_recent("1001", state_dir=tmp) is True)
check("状态-他人未标记", af.solved_recent("9999", state_dir=tmp) is False)
check("状态-超窗口", af.solved_recent("1001", within=0, state_dir=tmp) is False)
check("状态-目录不存在", af.solved_recent("1001", state_dir=os.path.join(tmp, "nope")) is False)

print("\n===== aftersale 单测: %d pass / %d fail =====" % (PASS, FAIL))
if FAILS:
    print("失败项:")
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
