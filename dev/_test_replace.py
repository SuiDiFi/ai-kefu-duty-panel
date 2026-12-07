#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""datatools._find_alternative 单测 —— 专用假库，不碰 MySQL。

覆盖 2026-10-16「统一到 3 元成本」后的四项护栏（与 ai/aftersale.py 口径一致）：
  ① 原商品成本 ≤3 元；② 替代品同分类；③ 替代品成本 ≤3 元且与原商品相差 ≤1 元；
  ④ 原单利润 ≥ 替代品成本 × 2（订单号带入用实付/数量，商品名带入用等级售价兜底，
  都拿不到就不给换——保守）。
外加时长卡（数字+天卡/周卡）一律不可换（用户同日决策：只安抚+汇报人工）。

假库按 datatools 真实发出的 SQL 形状返回行（列序与 select 列表一一对应），
与 dev/_test_aftersale.py 的 FakeDB 分开，互不影响。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "baseline", "kefu_ops"))

from ai import datatools as dt                      # noqa: E402

# 商品: (gid, name, cats, cost, sales)
GOODS = [
    (701, "斗战神59包不退换", "8,313", "1.2", 30),
    (702, "轻语活动码", "313", "0.5", 200),
    (703, "轻语活动码Pro", "313", "", 20),           # 成本空 -> 0，被区间挡掉
    (704, "安卓分身7天卡", "9", "2.0", 100),         # 时长卡
    (705, "安卓分身月卡", "9", "2.8", 10),           # 同分类只有时长卡候选 -> 不可换
    (706, "极品安卓多开", "9", "3.6", 5),            # 成本 >3 元
    (707, "云端喵喵周卡", "10", "0.8", 50),          # 时长卡（周卡）
    (708, "同分类低价品", "313", "0.2", 5),          # 与原品相差正好 1 元（边界内）
    (711, "孤品活动码", "8", "0.3", 1),              # 无等级售价 -> 利润垫算不出
    (714, "A类原品", "555", "0.5", 1),               # 独占分类，测相差区间
    (715, "A类远亲", "555", "2.9", 1),               # 同分类但成本差 2.4 元（区间外）
]
# ordersn -> (goods_name, goods_id, total_price, quantity)
ORDERS = {
    "D202610160001": ("斗战神59包不退换", 701, "5.0", "1"),    # 实付 5，利润 3.8
    "D202610160002": ("极品安卓多开", 706, "30.0", "1"),       # 成本 3.6 > 3
    "D202610160003": ("安卓分身7天卡", 704, "12.0", "1"),      # 时长卡
    "D202610160004": ("斗战神59包不退换", 701, "1.5", "1"),    # 实付 1.5，利润 0.3 < 任何候选门槛
    "D202610160005": ("斗战神59包不退换", 701, "10.0", "2"),   # 实付按单价 5 算
}
# 等级售价表：键必须是**字符串**商品ID（datatools 从 SQL 里解析出的 gids 是字符串）
PRICES = {2: {"701": "5.0", "702": "10.5", "706": "30.0"}}
SESS = {"uid": "1001", "mid": 1001, "level_id": 2, "is_tourist": 0}


def fake_q(sql, timeout=25):
    s = " ".join(sql.split())
    if "xinmeng_order where ordersn=" in s:
        m = re.search(r"ordersn='([^']+)'", s)
        r = ORDERS.get(m.group(1)) if m else None
        if r is None:
            return []
        if "total_price" in s:                    # 新查询形状（带实付/数量）
            return [[r[0], str(r[1]), r[2], r[3]]]
        return [[r[0], str(r[1])]]
    if "xinmeng_goods where id=" in s:
        m = re.search(r"id=(\d+)", s)
        g = next((x for x in GOODS if x[0] == int(m.group(1))), None)
        if not g:
            return []
        # _find_goods_row 的 12 列形状
        return [[g[0], g[1], "", "", g[2], g[3], "", "", "1", "0", g[4], "99"]]
    if "xinmeng_goods" in s and "regexp" in s:     # 替代品检索
        m = re.search(r"cost_value between ([\d.]+) and ([\d.]+)", s)
        lo, hi = float(m.group(1)), float(m.group(2))
        m2 = re.search(r"id<>(\d+)", s)
        excl = int(m2.group(1)) if m2 else -1
        m3 = re.search(r"regexp '\(\^\|,\)\(([^)]+)\)", s)
        catids = set((m3.group(1) if m3 else "").split("|"))
        out = []
        for g in GOODS:
            if g[0] == excl:
                continue
            try:
                c = float(g[3] or 0)
            except Exception:
                c = 0.0
            if not (lo <= c <= hi):
                continue
            if not (set(x.strip() for x in g[2].split(",")) & catids):
                continue
            # datatools 候选查询的 9 列形状
            out.append([g[0], g[1], "", "", g[2], g[3], "", g[4], 99])
        out.sort(key=lambda r: -int(r[7] or 0))
        return out
    if "xinmeng_goods" in s and " like " in s:     # _find_goods_row 前缀匹配
        m = re.search(r"like '([^']+)%'", s)
        pref = m.group(1) if m else ""
        for g in GOODS:
            if g[1].startswith(pref):
                return [[g[0], g[1], "", "", g[2], g[3], "", "", "1", "0", g[4], "99"]]
        return []
    if "xinmeng_member where id=" in s:
        return []                                  # 会话已带 level_id，不会走到
    if "xinmeng_goods_price" in s:
        m = re.search(r"goods_id in \(([^)]+)\)", s)
        gids = [x.strip() for x in m.group(1).split(",")] if m else []
        if "group by goods_id" in s:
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
    if "xinmeng_vip_goods_price" in s:
        return []
    raise AssertionError("unexpected sql: " + s[:180])


dt._q = fake_q

PASS = FAIL = 0
FAILS = []


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append("%s %s" % (name, extra))


# 1) 订单号带入：原品 1.2 元 ≤3；候选 702(0.5)/708(0.2，相差正好 1 元边界内)/711(0.3，
#    共享父分类 8，合法入选)；实付 5 - 成本 1.2 = 利润 3.8 ≥ 替代品成本×2 → 可换，
#    702 叶子分类命中排最前
r = dt._find_alternative(SESS, "D202610160001")
check("订单-可换", r.get("ok") is True and r.get("可换") is True, r)
alts = r.get("替代品") or []
check("订单-替代品三个且702优先", len(alts) == 3 and alts[0]["商品"] == "轻语活动码",
      [a.get("商品") for a in alts])
check("订单-新口径文案", "成本均在 3 元以内且相差不超过 1 元" in r.get("note", ""), r.get("note"))

# 2) 原品 3.6 > 3 → 不可换
r = dt._find_alternative(SESS, "D202610160002")
check("原品超3元不可换", r.get("ok") is False and r.get("可换") is False
      and "超过 3 元" in r.get("note", ""), r)

# 3) 时长卡（7天卡）→ 不可换 + 只安抚汇报话术
r = dt._find_alternative(SESS, "D202610160003")
check("时长卡7天卡不可换", r.get("ok") is False and r.get("可换") is False
      and "时长卡" in r.get("note", "") and "不走换货" in r.get("note", ""), r)

# 4) 利润垫不达标：实付 1.5 - 成本 1.2 = 0.3，低于所有候选门槛
#    （702 需 1.0 / 708 需 0.4 / 711 需 0.6）→ 不可换
r = dt._find_alternative(SESS, "D202610160004")
check("利润垫不达标不可换", r.get("ok") is False and "利润垫" in r.get("note", ""), r)

# 5) 数量词订单：实付按单价 5 算（10/2），利润 3.8 → 可换
r = dt._find_alternative(SESS, "D202610160005")
check("数量词按单价算利润", r.get("ok") is True, r)

# 6) 按商品名查（无订单）：等级售价兜底算利润垫（701 售价 5.0）→ 可换
r = dt._find_alternative(SESS, "斗战神59包不退换")
check("名称引用售价兜底可换", r.get("ok") is True
      and (r.get("替代品") or [{}])[0].get("商品") == "轻语活动码", r)

# 7) 名称引用但无等级售价：利润垫算不出 → 保守不可换
r = dt._find_alternative(SESS, "孤品活动码")
check("无售价保守不可换", r.get("ok") is False and "利润垫" in r.get("note", ""), r)

# 8) 相差区间挡候选：715(2.9) 与 714(0.5) 差 2.4 元，超出 ±1 → 无候选
r = dt._find_alternative(SESS, "A类原品")
check("相差区间挡候选", r.get("ok") is False and "没找到" in r.get("note", "")
      and "0.01~1.50" in r.get("note", ""), r)

# 9) 周卡也是时长卡
r = dt._find_alternative(SESS, "云端喵喵周卡")
check("周卡不可换", r.get("ok") is False and "时长卡" in r.get("note", ""), r)

# 9b) 时长卡也不能当替代品推出去：705 月卡同分类候选只有 704(7天卡)，全被挡
r = dt._find_alternative(SESS, "安卓分身月卡")
check("时长卡不做替代品", r.get("ok") is False and "时长卡" in r.get("note", ""), r)

# 10) 订单号不存在 → 友好不可换
r = dt._find_alternative(SESS, "D999999999999")
check("订单不存在", r.get("ok") is False and "没查到这个订单号" in r.get("note", ""), r)

# 11) 成本空的商品（703）被 cost_value>0 与区间双重挡掉，不出现在候选里
r = dt._find_alternative(SESS, "D202610160001")
ids = [str(a.get("商品ID")) for a in (r.get("替代品") or [])]
check("成本空商品被挡", "703" not in ids, ids)

print("\n===== find_alternative 单测: %d pass / %d fail =====" % (PASS, FAIL))
if FAILS:
    print("失败项:")
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
