#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""aftersale.py — 售后分析卡（退款/售后诉求 → 转人工前的结构化分析）
====================================================================

场景：客户提退款/售后问题 → 命中硬闸门 → 转人工列队 → 人工不在、通知没看到 →
客户追问无人应答。本模块在 transfer 之前跑一遍，把「问题是什么、能不能不退款
解决、该谁决策」算成一张结构化分析卡：

  问题类型   无法下载/链接打不开/不会使用/支付未发货/封号/闪退/其他（6+1）
  订单定位   订单号/商品/下单时间/状态（按订单号查询，或取最近订单推断）
  时效判定   分区售后政策（运行时读 biz_rules.json，老板改规则即生效）
  成本利润   cost_value 为主、price1 兜底；售价按客户等级；利润=售价-成本
  替代品     同分类 + 成本≤3元且与原商品相差≤1元 + 原单利润≥替代品成本×2
  AI 建议    一句结论 + 依据（护栏全部代码硬判，不依赖 LLM 自觉）

路由（route）：
  self_service  自助类问题、客户未持续施压退款 → AI 直接解决；
                客户提过退款的也只解决问题本身，绝不主动提退款/承诺退款
  decision      其余（带投诉情绪/封号/超期/不可退/解决后仍要求退款）
                → 带卡转人工，待办里就是一份完整决策包

权限配合（由调用方 kefu_ai.py 执行，本模块不读权限）：
  保守档  decision 只把卡给人工看
  自动档  decision 且 swap.ready 时，AI 直接执行换货（push_goods）避免退款

安全兜底：任何一步异常 → ok=False + route=decision，退回原转人工流程，绝不卡单。

成本纪律：cost_value / price1 是内部成本，只进分析卡和待办，绝不对客户报价。
"""

import datetime
import json
import os
import re
import time

try:
    from ai import datatools as _dt
except Exception:                                        # 兼容在 ai/ 目录内直接运行
    try:
        import datatools as _dt                          # type: ignore
    except Exception:
        _dt = None                                        # type: ignore

HERE = os.path.dirname(os.path.abspath(__file__))
BIZ_FILE = os.path.join(HERE, "biz_rules.json")

# ---------------- 可调参数（与知识库「人工不在期间」规则保持一致） ----------------

ALT_COST_MAX = 3.0          # 替代品成本上限（用户规则：0-3 元区间）
ALT_COST_DIFF_MAX = 1.0     # 替代品与原商品成本相差上限（"成本类似"）
ORIG_COST_MAX = 3.0         # 原商品成本上限：超过则不考虑换货
PROFIT_PAD_TIMES = 2.0      # 利润安全垫：原单利润 ≥ 替代品成本 × 2
SOLVED_WITHIN = 86400       # 自助解决后多长时间内客户仍施压退款 → 转人工

# ---------------- 问题类型识别 ----------------
# 顺序即优先级：越具体的越靠前。「链接打不开」单独处理（需链接词+打不开词同时出现），
# 避免把「软件打不开」误判成链接问题。

_LINK_WORDS = ("链接", "网址", "网页", "地址", "二维码")
_OPEN_FAIL_WORDS = ("打不开", "打开失败", "进不去", "看不了", "失效", "过期", "404")

PROBLEM_RULES = [
    ("支付未发货", ["没发货", "未发货", "没到货", "未到货", "付款了", "支付了", "付了款",
                  "付过款", "没到账", "未到账", "不到账", "没收到货", "还未发", "没发"]),
    ("封号", ["封号", "被封", "封了", "封停", "限制登录", "冻结", "登不上", "无法登录",
             "登录不了", "登陆不了", "账号异常", "被盗", "找不回"]),
    ("无法下载", ["下载不了", "下载不上", "下载失败", "下不了", "装不上", "安装不了",
                "无法下载", "不能下载", "下载不到"]),
    ("不会使用", ["不会用", "不会操作", "怎么用", "如何使用", "看不懂", "教我用", "教程",
                "怎么弄", "不会装"]),
    ("闪退", ["闪退", "崩溃", "卡死", "打不开软件", "软件打不开", "app打不开", "用不了",
             "无法使用", "不能用", "一开就"]),
]

# 自助类：AI 有现成打法（知识库「售后实战知识」有对应场景），可直接解决
SELF_SERVICE_TYPES = {"无法下载", "链接打不开", "不会使用", "支付未发货", "闪退"}

# 客户话里的退款/投诉信号（HARD_TRANSFER 的子集，用于路由判断）
# 后五个是追问施压句式：「到底退不退」「能退吗」「给我退」——首轮解决后客户
# 再拿这些句式追问，就必须转人工，不能再自助打发了。
REFUND_WORDS = ("退款", "退钱", "退我", "退一下", "退单", "退掉", "退还",
                "退不退", "退吗", "能退", "可以退", "给退")
COMPLAINT_WORDS = ("投诉", "举报", "赔偿", "索赔", "12315", "工商", "消协", "法院",
                   "起诉", "报警", "曝光", "黑店", "骗子", "骗钱", "被骗", "差评",
                   "维权", "欺诈", "诈骗", "律师")

# 不可退换商品名识别（与 biz_rules.json「售后通用规则」第 2 条一致）。
# 2026-10-16 用户决策：天卡/周卡类（含 3天卡/7天卡/30天卡 等「数字+天卡」时长卡）
# 一律归纳为不予退还——话术安抚+说明政策后汇报人工，不走换货、不引导发起订单售后。
NO_REFUND_NAME_PATTERNS = (
    ("不退换", "不退换"), ("外侧", "外侧"), ("活动码", "活动码"), ("活动", "活动"),
    ("测试", "测试"), ("周卡", "周卡"), ("天卡", "天卡"),
)

# 时长卡：数字+天卡（3天卡/7天卡/30天卡）或周卡——命中即"不予退还+安抚+汇报"，
# 不走换货护栏（用户 2026-10-16 决策；纯「天卡」如云端喵喵天卡仍走常规不可退换流程）
DURATION_CARD_RE = re.compile(r"\d\s*天卡|周卡")

# 自助类问题的打法提示（与知识库「售后实战知识」对应场景一致）
SELF_SERVICE_HINTS = {
    "无法下载": "引导客户每半小时重试下载并告知在盯；TF 系列是开发商在更新下载链接，严禁说成证书问题",
    "链接打不开": "让客户换网络/浏览器重试；持续失败则每半小时重试，主动安抚别让客户干等",
    "不会使用": "按商品用法一步步教；UDID 定制类先发获取地址，讲清禁忌（别刷机别卸载）",
    "支付未发货": "走未发货排查四步：查订单→核发货状态→查对接站余额→判断回调；能补的提交工单，不承诺时间",
    "闪退": "飞行模式法：开飞行模式关 WiFi→打开微信→关飞行→逐个关功能排查；部分产品可用日期法",
}

_POLICY_CACHE = {"ts": 0.0, "rules": None}


def _now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _q(sql, timeout=25):
    """统一查询出口：默认委托 ai/datatools._q（继承 MYCNF/DB 配置）。
    单测时整体替换本函数即可，不碰数据库。"""
    if _dt is None:
        raise RuntimeError("datatools 不可用，无法查库")
    return _dt._q(sql, timeout)


def _esc(s):
    return _dt._esc(s) if _dt else str(s).replace("\\", "\\\\").replace("'", "\\'")


def _money(v):
    try:
        return ("%.2f" % float(v)).rstrip("0").rstrip(".")
    except Exception:
        return str(v)


# ---------------- 知识库政策 ----------------

def load_policy(ttl=300):
    """读 biz_rules.json「售后政策」，解析成 {分类id: {...}}；带 5 分钟缓存。
    解析失败返回 {}（调用方按"政策未知 → 转人工"处理）。"""
    now = time.time()
    if _POLICY_CACHE["rules"] is not None and now - _POLICY_CACHE["ts"] < ttl:
        return _POLICY_CACHE["rules"]
    rules = {}
    try:
        with open(BIZ_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        for r in d.get("售后政策") or []:
            try:
                cid = int(r.get("分类id"))
            except Exception:
                continue
            txt = str(r.get("退换") or "")
            refundable, hours = True, None
            if "不支持" in txt or "不退" in txt:
                refundable = False
            else:
                m = re.search(r"(\d+)\s*天", txt)
                if m:
                    hours = int(m.group(1)) * 24
                else:
                    m = re.search(r"(\d+)\s*小时", txt)
                    if m:
                        hours = int(m.group(1))
            rules[cid] = {"name": str(r.get("分类") or ""), "refundable": refundable,
                          "window_hours": hours, "raw": txt,
                          "say": str(r.get("对客户说法") or "")}
    except Exception:
        rules = {}
    _POLICY_CACHE.update({"ts": now, "rules": rules})
    return rules


# ---------------- 问题识别 ----------------

def classify_problem(text):
    """返回 (问题类型, 命中词列表)。"""
    t = (text or "").strip()
    if not t:
        return "其他", []
    low = t.lower()
    if any(w in low for w in _LINK_WORDS) and any(w in low for w in _OPEN_FAIL_WORDS):
        return "链接打不开", ["链接词+打不开词"]
    for ptype, words in PROBLEM_RULES:
        hit = [w for w in words if w in low]
        if hit:
            return ptype, hit
    return "其他", []


def refund_demand(text):
    return any(w in (text or "") for w in REFUND_WORDS)


def complaint_demand(text):
    return any(w in (text or "") for w in COMPLAINT_WORDS)


# ---------------- 订单 / 商品 / 成本 ----------------

_ORDER_COLS = ("id,ordersn,uid,goods_id,goods_name,price,total_price,quantity,"
               "status,pay_time,create_time,has_back_money")


def _order_by_sn(ordersn):
    sn = _esc(str(ordersn or "").strip())[:40]
    if len(sn) < 8:
        return None
    rows = _q("select %s from xinmeng_order where ordersn='%s' limit 1" % (_ORDER_COLS, sn))
    return rows[0] if rows else None


def _latest_order(mid):
    if not mid:
        return None
    rows = _q("select %s from xinmeng_order where uid=%d order by id desc limit 1"
              % (_ORDER_COLS, int(mid)))
    return rows[0] if rows else None


def _goods_by_id(gid):
    if not gid:
        return None
    try:
        rows = _q("select id,goods_name,category_ids,cost_value,price1 from xinmeng_goods "
                  "where id=%d limit 1" % int(gid))
    except Exception:
        rows = None
    if not rows:                       # price1 列不存在时降级
        try:
            rows = _q("select id,goods_name,category_ids,cost_value from xinmeng_goods "
                      "where id=%d limit 1" % int(gid))
        except Exception:
            return None
    return rows[0] if rows else None


def _goods_cost(gid):
    """取商品成本：cost_value 为主、price1 兜底。返回 (成本, 取数字段名)。"""
    if not gid:
        return 0.0, "无商品"
    try:
        gid = int(gid)
    except Exception:
        return 0.0, "商品ID异常"
    for cols in (("cost_value", "price1"), ("cost_value",)):
        try:
            rows = _q("select %s from xinmeng_goods where id=%d limit 1" % (",".join(cols), gid))
        except Exception:
            continue
        if not rows:
            return 0.0, "无商品记录"
        r = rows[0]
        for i, c in enumerate(cols):
            try:
                v = float(r[i] or 0)
            except Exception:
                v = 0.0
            if v > 0:
                return v, c
        return 0.0, "成本为空"
    return 0.0, "查不到成本"


def _sale_price(sess, gid):
    """按客户等级的售价（_price_map 已保证绝不用成本价报价）。"""
    if _dt is None or not gid:
        return None
    try:
        pmap = _dt._price_map(sess, [str(gid)])
        v = pmap.get(str(gid))
        return float(v) if (v is not None and v > 0) else None
    except Exception:
        return None


# ---------------- 时效政策 ----------------

def _window_desc(hours):
    if hours is None:
        return "无时限"
    if hours % 24 == 0:
        return "%d 天" % (hours // 24)
    return "%d 小时" % hours


def _elapsed_desc(hours):
    if hours < 48:
        return "%.1f 小时" % hours
    return "%.1f 天" % (hours / 24.0)


def _policy_for(goods, order_ts, now):
    """对单个商品套用售后政策。goods: (id, name, category_ids, ...)。"""
    if not goods:
        return {"refundable": None, "window_hours": None, "verdict": "无商品信息",
                "basis": "商品表里定位不到该商品", "category": "", "say": ""}
    name = str(goods[1] or "")
    cid_str = str(goods[2] or "")
    if _dt is not None:
        cats = _dt._cat_ids(cid_str)
    else:
        cats = [int(x) for x in cid_str.split(",") if x.strip().isdigit()]
    # 1) 商品名硬识别优先（与知识库「售后通用规则」一致：命中任意一条即不可退换）
    hit = [lab for pat, lab in NO_REFUND_NAME_PATTERNS if re.search(pat, name)]
    if hit:
        dur = bool(DURATION_CARD_RE.search(name))
        return {"refundable": False, "window_hours": None, "verdict": "不支持退换",
                "basis": "商品名含「%s」字样%s" % (hit[0],
                                                "（时长卡，按用户决策不予退还）" if dur else ""),
                "duration_card": dur, "category": "", "say": ""}
    # 2) 分类策略：任一命中分类不可退 → 不可退（保守，与知识库口径一致）
    rules = load_policy()
    matched = [rules[c] for c in cats if c in rules]
    if not matched:
        return {"refundable": None, "window_hours": None, "verdict": "政策未配置",
                "basis": "分类（%s）没有售后政策配置" % (cid_str or "-"),
                "category": _dt._names_of(cats)[0] if (_dt and cats) else "", "say": ""}
    bad = next((m for m in matched if not m["refundable"]), None)
    if bad:
        return {"refundable": False, "window_hours": None, "verdict": "不支持退换",
                "basis": bad["raw"] or bad["name"], "category": bad["name"], "say": bad["say"]}
    wins = [m["window_hours"] for m in matched if m["window_hours"] is not None]
    win = min(wins) if wins else None
    cat_name = matched[0]["name"]
    say = matched[0]["say"]
    if win is None:
        return {"refundable": True, "window_hours": None, "verdict": "可退换（未配置时限）",
                "basis": "%s 未配置退换时限" % cat_name, "category": cat_name, "say": say}
    if not order_ts:
        return {"refundable": True, "window_hours": win, "verdict": "时效无法判定",
                "basis": "%s %s内可退换，但取不到下单时间" % (cat_name, _window_desc(win)),
                "category": cat_name, "say": say}
    elapsed_h = max(0.0, (float(now) - float(order_ts)) / 3600.0)
    in_window = elapsed_h <= win
    verdict = ("售后期内" if in_window else "已超过售后期")
    basis = "%s %s内可退换，已过 %s" % (cat_name, _window_desc(win), _elapsed_desc(elapsed_h))
    return {"refundable": True, "window_hours": win, "in_window": in_window,
            "elapsed_hours": round(elapsed_h, 1), "verdict": verdict,
            "basis": basis, "category": cat_name, "say": say}


# ---------------- 替代品（换货护栏） ----------------

def _find_swap(src_id, src_name, src_cost, cats, sess, paid):
    """按四条护栏找替代品。返回 swap dict（considered/ready/guards/alt/note）。"""
    swap = {"considered": False, "ready": False, "guards": {}, "alt": None, "note": ""}
    if not src_id or not cats:
        swap["note"] = "原商品无分类信息，无法找替代品"
        return swap
    try:
        src_cost = float(src_cost or 0)
    except Exception:
        src_cost = 0.0
    if src_cost <= 0:
        swap["note"] = "原商品成本未知，换货利润垫无法计算"
        return swap
    if src_cost > ORIG_COST_MAX:
        swap["note"] = "原商品成本 %.1f 元超过 %.0f 元，不考虑换货" % (src_cost, ORIG_COST_MAX)
        return swap
    swap["considered"] = True
    lo = max(0.01, src_cost - ALT_COST_DIFF_MAX)
    hi = min(ALT_COST_MAX, src_cost + ALT_COST_DIFF_MAX)
    cat_re = "|".join(str(int(c)) for c in cats[:4])
    sql = ("select id,goods_name,category_ids,cost_value,sales_num,stock_num "
           "from xinmeng_goods where is_del=0 and status=1 and cost_value>0 "
           f"and cost_value<={ALT_COST_MAX:.2f} and id<>{int(src_id)} "
           f"and cost_value between {lo:.2f} and {hi:.2f} "
           f"and category_ids regexp '(^|,)({cat_re})(,|$)' "
           "order by sales_num desc, id desc limit 30")
    rows = _q(sql)
    if not rows:
        swap["note"] = "同分类里没找到成本 %.1f~%.1f 元、相差 %.1f 元以内的在售商品" % (
            lo, hi, ALT_COST_DIFF_MAX)
        return swap
    pmap = {}
    if _dt is not None:
        try:
            pmap = _dt._price_map(sess, [str(r[0]) for r in rows]) or {}
        except Exception:
            pmap = {}
    leaf = cats[-1] if cats else None
    base = re.sub(r"[（(].*?[）)]", "", str(src_name or ""))
    kws = [t for t in re.split(r"[^0-9A-Za-z\u4e00-\u9fff]+", base) if len(t) >= 2]

    cands = []
    for r in rows:
        gid, gname, gcats, gcost = r[0], r[1], r[2], r[3]
        # 时长卡（数字+天卡/周卡）不做替代品：用户 2026-10-16 决策"一律不予退还、
        # 不走换货"，把时长卡当换货方案推出去等于又塞给客户一个退不了的商品
        if DURATION_CARD_RE.search(str(gname or "")):
            continue
        try:
            alt_cost = float(gcost or 0)
        except Exception:
            alt_cost = 0.0
        sale = pmap.get(str(gid))
        try:
            sale = float(sale) if (sale is not None and float(sale) > 0) else None
        except Exception:
            sale = None
        guards = {
            "同分类": True,                                    # SQL 已保证
            "成本不超%.0f元" % ALT_COST_MAX: alt_cost <= ALT_COST_MAX,
            "成本相差不超%.0f元" % ALT_COST_DIFF_MAX: abs(alt_cost - src_cost) <= ALT_COST_DIFF_MAX,
            "利润垫达标": bool(paid is not None and (paid - src_cost) >= alt_cost * PROFIT_PAD_TIMES),
        }
        score = 0.0
        if leaf and _dt is not None and leaf in _dt._cat_ids(str(gcats or "")):
            score += 1000.0
        gname_s = str(gname or "")
        score += 100.0 * sum(1 for k in kws if k in gname_s)
        try:
            score += min(int(r[4] or 0), 9999) / 100000.0
        except Exception:
            pass
        cands.append({
            "goods_id": str(gid), "name": gname_s[:70], "cost": alt_cost,
            "sale": sale, "guards": guards, "_score": score,
        })
    if not cands:
        # rows 非空但候选全是时长卡（被上面 continue 掉）：不算"没找到"，说明白原因
        swap["note"] = ("同分类候选全是时长卡类（数字+天卡/周卡），按用户决策不做换货"
                        if rows else
                        "同分类里没找到成本 %.1f~%.1f 元、相差 %.1f 元以内的在售商品"
                        % (lo, hi, ALT_COST_DIFF_MAX))
        return swap
    ok = [c for c in cands if all(c["guards"].values())]
    if ok:
        best = max(ok, key=lambda c: c["_score"])
        swap.update({"ready": True, "guards": best["guards"], "alt": _clean_alt(best),
                     "note": "替代品四项护栏全过，可换货避免退款"})
        return swap
    best = max(cands, key=lambda c: c["_score"])
    failed = [k for k, v in best["guards"].items() if not v]
    swap.update({"guards": best["guards"], "alt": _clean_alt(best),
                 "note": "有候选但护栏未过：%s" % "、".join(failed)})
    return swap


def _clean_alt(c):
    d = {k: v for k, v in c.items() if not k.startswith("_")}
    d["cost"] = round(float(d.get("cost") or 0), 2)
    if d.get("sale") is not None:
        d["sale"] = round(float(d["sale"]), 2)
    return d


# ---------------- 主入口 ----------------

def analyze(sess, user_text, ordersn="", pressured=False, now=None):
    """生成售后分析卡。任何异常都降级为 ok=False + route=decision（安全兜底）。"""
    try:
        now = float(now if now is not None else time.time())
    except Exception:
        now = time.time()
    card = {"ok": True, "route": "decision", "problem": {}, "order": {},
            "policy": {}, "cost": {}, "swap": {}, "suggestion": "", "basis": [],
            "refund_demand": False, "complaint": False, "pressured": bool(pressured)}
    try:
        card.update(_analyze_inner(sess or {}, user_text or "", ordersn or "",
                                   bool(pressured), now))
    except Exception as e:
        card.update({"ok": False, "route": "decision",
                     "suggestion": "分析卡生成失败（%s），按原流程转人工" % str(e)[:80],
                     "error": str(e)[:200]})
        if not card.get("basis"):
            card["basis"] = ["分析卡异常：%s" % str(e)[:120]]
    return card


def _analyze_inner(sess, user_text, ordersn, pressured, now):
    out = {}
    # 1) 问题类型与诉求信号
    ptype, hits = classify_problem(user_text)
    rdemand = refund_demand(user_text)
    cdemand = complaint_demand(user_text)
    out["problem"] = {"type": ptype, "self_service": ptype in SELF_SERVICE_TYPES,
                      "hits": hits[:6], "self_service_hint": SELF_SERVICE_HINTS.get(ptype, "")}
    out["refund_demand"] = rdemand
    out["complaint"] = cdemand
    out["pressured"] = pressured

    # 2) 订单定位（订单号优先；否则取最近订单推断；游客定位不到）
    mid = sess.get("mid")
    order, onote = None, ""
    if ordersn:
        order = _order_by_sn(ordersn)
        if not order:
            onote = "按订单号没查到，可能单号有误"      # 不回落最近订单，避免张冠李戴
    elif mid:
        order = _latest_order(mid)
        if order:
            onote = "未提供订单号，按最近一笔订单推断"
    if order is not None and mid and str(order[2]).strip() != str(int(mid)):
        order, onote = None, "该订单不属于当前账号，已忽略"
    if order is not None:
        o_ts = 0
        for idx in (9, 10):                     # pay_time 优先，create_time 兜底
            try:
                v = int(order[idx] or 0)
            except Exception:
                v = 0
            if v > 0:
                o_ts = v
                break
        out["order"] = {"found": True, "ordersn": str(order[1] or ""),
                        "goods": str(order[4] or "")[:60], "status": str(order[8] or ""),
                        "at": _dt._ts(o_ts) if _dt else "", "ts": o_ts,
                        "note": onote}
    else:
        o_ts = 0
        out["order"] = {"found": False, "note": onote or
                        ("游客会话，无法定位订单，可请客户提供订单号" if not mid else "没有查到订单")}

    # 3) 商品行 + 时效政策
    goods = None
    if order is not None:
        goods = _goods_by_id(order[3])
        if not goods and order[4] and _dt is not None:
            try:
                gr = _dt._find_goods_row(order[4])
                if gr:
                    goods = (gr[0], gr[1], gr[4], gr[5])
            except Exception:
                goods = None
    if goods is None and ordersn and _dt is not None:
        try:
            gr = _dt._find_goods_row(ordersn)
            if gr:
                goods = (gr[0], gr[1], gr[4], gr[5])
        except Exception:
            goods = None
    out["policy"] = _policy_for(goods, o_ts, now)

    # 4) 成本与利润
    gid = goods[0] if goods else (order[3] if order is not None else None)
    cost, cost_field = _goods_cost(gid)
    paid, paid_src = None, ""
    if order is not None:
        try:
            qty = max(1, int(order[7] or 1))
            tot = float(order[6] or 0)
            if tot > 0:
                paid, paid_src = tot / qty, "订单实付"
        except Exception:
            paid = None
    if paid is None:
        sale = _sale_price(sess, gid)
        if sale is not None:
            paid, paid_src = sale, "等级售价"
    profit = (paid - cost) if (paid is not None and cost > 0) else None
    out["cost"] = {"cost": round(cost, 2), "cost_field": cost_field,
                   "paid": round(paid, 2) if paid is not None else None,
                   "paid_src": paid_src,
                   "profit": round(profit, 2) if profit is not None else None}

    # 5) 替代品（换货护栏）；时长卡不走换货（用户 2026-10-16 决策：只安抚+汇报人工）
    if out["policy"].get("duration_card"):
        out["swap"] = {"considered": False, "ready": False, "guards": {}, "alt": None,
                       "note": "时长卡类商品不予退还，话术安抚+说明政策后汇报人工，不走换货"}
    else:
        cats = _dt._cat_ids(str(goods[2] or "")) if (goods and _dt is not None) else []
        out["swap"] = _find_swap(goods[0] if goods else None,
                                 goods[1] if goods else "", cost, cats, sess, paid)

    # 6) 路由
    if cdemand:
        route, why = "decision", "客户带投诉/索赔情绪，必须人工接待"
    elif ptype not in SELF_SERVICE_TYPES:
        route, why = "decision", "问题类型「%s」不属于自助类" % ptype
    elif rdemand and pressured:
        route, why = "decision", "自助解决后客户仍要求退款，需人工拍板"
    else:
        route, why = "self_service", "自助类问题，AI 直接解决"
    out["route"] = route
    out["route_reason"] = why

    # 7) 建议 + 依据
    basis = ["问题类型：%s（%s）" % (ptype, "自助类" if ptype in SELF_SERVICE_TYPES else "决策类")]
    if out["order"]["found"]:
        basis.append("订单：%s %s（%s）" % (out["order"]["ordersn"], out["order"]["goods"],
                                          out["order"]["at"] or "时间未知"))
    else:
        basis.append("订单：%s" % out["order"]["note"])
    basis.append("时效：%s" % (out["policy"].get("basis") or out["policy"].get("verdict") or "-"))
    if cost > 0:
        basis.append("成本利润：成本 %s 元（%s），%s %s 元，利润 %s" % (
            _money(cost), cost_field, paid_src or "售价",
            _money(paid) if paid is not None else "未知",
            _money(profit) if profit is not None else "未知"))
    else:
        basis.append("成本利润：%s" % cost_field)
    if rdemand:
        basis.append("客户诉求：明确要求退款")
    if cdemand:
        basis.append("客户诉求：带投诉/索赔情绪")

    if route == "self_service":
        sug = SELF_SERVICE_HINTS.get(ptype) or "按知识库对应场景处理，先解决问题"
        if rdemand:
            sug += "。客户提过退款：只按方案解决问题，绝不主动提退款、不承诺退款"
        out["suggestion"] = sug
    else:
        parts = []
        pol = out["policy"]
        if pol.get("duration_card"):
            parts.append("时长卡类商品不予退还（%s）：话术安抚+说明政策后汇报人工，"
                         "不走换货、不引导发起订单售后" % pol.get("basis"))
        elif pol.get("refundable") is False:
            parts.append("商品不支持退换（%s），先安抚+说明政策，不承诺退" % pol.get("basis"))
        elif pol.get("in_window"):
            parts.append("在售后期内（%s），客户退款诉求可支持" % pol.get("basis"))
        elif pol.get("refundable") is True:
            parts.append("已超过售后期（%s），不支持退换，先安抚+说明政策" % pol.get("basis"))
        else:
            parts.append("时效政策未知（%s），需人工判断" % pol.get("basis"))
        sw = out["swap"]
        if sw.get("ready"):
            parts.append("有合规替代品：「%s」成本 %s 元，四项护栏全过，可换货避免退款"
                         % (sw["alt"]["name"], _money(sw["alt"]["cost"])))
        elif sw.get("considered"):
            parts.append("替代品方案不可用（%s）" % sw.get("note"))
        if cdemand:
            parts.append("客户带投诉/索赔情绪，必须人工接待")
        if pol.get("duration_card"):
            parts.append("转人工拍板")
        else:
            parts.append("转人工拍板（自动权限下替代品就绪可直接执行换货）")
        out["suggestion"] = "；".join(parts)
    out["basis"] = basis
    return out


# ---------------- 自助解决状态（供调用方判断"客户是否在解决后仍施压"） ----------------

def _state_path(state_dir=None):
    d = state_dir or os.environ.get("KEFU_ST_DIR") or "/root/kefu_ops/state"
    return os.path.join(d, "aftersale_solved.json")


def mark_solved(uid, ptype="", ordersn="", state_dir=None):
    """记录某客户已被自助解决（调用方在 AI 发出解决方案后调用）。"""
    p = _state_path(state_dir)
    try:
        d = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    d[str(uid)] = {"ts": time.time(), "type": ptype, "ordersn": ordersn, "at": _now_str()}
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception:
        pass
    return d[str(uid)]


def solved_recent(uid, within=SOLVED_WITHIN, state_dir=None):
    """该客户是否在 within 秒内被自助解决过（用于 pressured 判定）。"""
    p = _state_path(state_dir)
    try:
        d = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
        e = d.get(str(uid)) if isinstance(d, dict) else None
        return bool(e) and (time.time() - float(e.get("ts", 0) or 0)) < float(within)
    except Exception:
        return False
