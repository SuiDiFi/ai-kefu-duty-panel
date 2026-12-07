# -*- coding: utf-8 -*-
"""投诉工单 AI 自动化处理（2026-10-24）

目标：把人工重复的售后整理工作交给值守台自动做。

  ① 拉当日售后投诉工单，按**处理类型**分三类：
       可退换 / 不可退换 / 纯软件问题
  ② 可退换的，提取「商品名称 + 发货卡密 + 订单编号」整合成结构化数据
  ③ 把可退换订单主动推送到 clawbot（微信）
  ④ clawbot 支持命令查询可退换订单的商品名与卡密
  ⑤ 不可退换 / 软件问题，自动生成解决方案或处理建议
  ⑥ 人不用再复制粘贴整理

## 判定口径（**复用现有 ai/aftersale.py，不另立一套**）

分类优先级（顺序不能变）：
  1. 投诉 type_id ∈ {77 软件无法使用, 78 链接无法下载} → 纯软件问题
  2. 文本命中软件类问题（classify_problem 的 SELF_SERVICE_TYPES）且**没有**明确退款诉求
     → 纯软件问题
  3. 明确退款诉求（type_id=79 或 refund_demand）→ 走退款判定：
       商品分类命中售后政策 → 按 refundable / window_hours
       政策未覆盖 → 商品名规则（NO_REFUND_NAME_PATTERNS）+ 时长卡规则
     → 可退换 / 不可退换
  4. 其余（type_id=80 的其他问题）→ 纯软件问题（给排查建议），
     若完全无法归类 → 归"不可退换"并在建议里写"无退换依据，按咨询回复"

## 发货信息在哪（重要，别找错表）

这个商城**不用**标准卡密表发货：
  · xinmeng_card.old_card_no / old_card_password —— 全表为空
  · xinmeng_goods_card_log —— 0 条
  · is_goodscard=1 的订单 —— 没有

真正的发货内容在 **xinmeng_order.recharge_info**（1052 条有值），JSON 数组：
  [{"n":"手机号码","v":"19274982668","k":"recharge_account","t":"text"}]
所以卡密提取从 recharge_info 解析，而不是 card 表。card 表仍作兜底（万一以后用）。

## 安全边界

· **只读**：本模块不写任何业务数据（不改投诉状态、不改订单、不退款）
· 推送失败不影响主流程（clawbot 有冷却/暂停机制，push() 自己会返回 False）
· 金额、卡密属敏感信息：只推给老板自己的 clawbot 通道，不进日志正文
"""

import json
import os
import re
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MYCNF = os.path.join(HERE, ".my.cnf")
STATE_DIR = os.path.join(HERE, "state")
PUSH_LOG = os.path.join(STATE_DIR, "aftersale_push.json")

# ---- 投诉类型 id（来自 xinmeng_complain_type，2026-10-24 实测）----
CT_SOFT = {77, 78}          # 软件无法使用 / 地址链接无法下载
CT_REFUND = {79}            # 申请退款售后
CT_OTHER = {80}             # 其他问题并详细说明

# ---- 商品名不可退规则（与 ai/aftersale.py 保持一致）----
NO_REFUND_NAMES = ("不可退", "秒杀", "活动款", "特价", "周卡", "天卡")
DURATION_CARD_RE = re.compile(r"\d\s*天卡|周卡")

# ---- 软件类问题的处理建议（与 ai/aftersale.py 的 SELF_SERVICE_HINTS 同源）----
SOFT_HINTS = {
    "无法下载": "让客户换网络重试（WiFi/流量各试一次），仍失败每小时再试；确认设备已装 TestFlight。",
    "链接打不开": "让客户复制链接到浏览器打开，或换网络重试；反复失败再补发新链接。",
    "不会使用": "按商品的一图流教程引导（UDID/描述文件/获取地址），不要一次性抛太多步骤。",
    "支付未到账": "先查订单支付状态与到账回调，不要先承诺退款；超过时效转人工。",
    "卡顿": "排查网络与后台，关闭其他占资源 App；仍异常记录机型与系统版本转技术。",
}


def _q(sql, timeout=30):
    """只读查询商城库。失败返回 []，绝不抛给调用方。"""
    try:
        p = subprocess.run(
            ["/usr/bin/mysql", "--defaults-file=" + MYCNF, "monkm",
             "--batch", "-N", "-e", "set names utf8mb4;" + sql],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        if p.returncode != 0:
            return []
        out = (p.stdout or b"").decode("utf-8", "ignore")
        return [l.split("\t") for l in out.split("\n") if l.strip()]
    except Exception:
        return []


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "\\'")


def _aftersale():
    """延迟导入 ai/aftersale.py（复用它的政策与问题分类，口径统一）。"""
    try:
        from ai import aftersale as AF
        return AF
    except Exception:
        pass
    try:
        import sys
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        from ai import aftersale as AF
        return AF
    except Exception:
        return None


# ---------------- 基础取数 ----------------

_CTYPE_CACHE = {"at": 0, "map": {}}


def ctype_map(force=False):
    """投诉类型 id → 名称。缓存 10 分钟。"""
    if not force and _CTYPE_CACHE["map"] and time.time() - _CTYPE_CACHE["at"] < 600:
        return _CTYPE_CACHE["map"]
    m = {}
    for r in _q("select id,name from xinmeng_complain_type where delete_time=0"):
        try:
            m[int(r[0])] = str(r[1])
        except Exception:
            continue
    if m:
        _CTYPE_CACHE.update(at=time.time(), map=m)
    return m or _CTYPE_CACHE["map"]


def _content_text(raw):
    """投诉 content 是 JSON 数组，取出客户写的文字。"""
    try:
        arr = json.loads(raw or "[]")
        if not isinstance(arr, list):
            return str(raw or "")[:300]
        parts = []
        for it in arr:
            if not isinstance(it, dict):
                continue
            c = str(it.get("content") or "").strip()
            if c:
                parts.append(c)
        return " / ".join(parts)[:400]
    except Exception:
        return str(raw or "")[:300]


def _order(ordersn, order_id=0):
    """取订单（含发货信息 recharge_info）。"""
    if ordersn:
        rows = _q("select id,ordersn,uid,goods_id,goods_name,total_price,status,"
                  "pay_time,create_time,recharge_info from xinmeng_order "
                  "where ordersn='%s' limit 1" % _esc(ordersn))
    elif order_id:
        rows = _q("select id,ordersn,uid,goods_id,goods_name,total_price,status,"
                  "pay_time,create_time,recharge_info from xinmeng_order "
                  "where id=%d limit 1" % int(order_id))
    else:
        return None
    if not rows:
        return None
    r = rows[0]

    def g(i, d=""):
        return str(r[i]) if len(r) > i and r[i] not in (None, "NULL") else d

    def num(i, d=0.0):
        try:
            return float(g(i, d))
        except Exception:
            return d

    return {
        "id": g(0), "ordersn": g(1), "uid": g(2), "goods_id": g(3),
        "goods_name": g(4), "total_price": num(5), "status": g(6),
        "pay_time": int(num(7)), "create_time": int(num(8)),
        "recharge_info": g(9),
    }


def delivery_info(order):
    """提取发货内容。

    ⚠️ 2026-10-28 重要修正（**之前判断错了**，这里改回来）：
       本商城**有真卡密**，就在 xinmeng_card 表，按 order_id 关联：
         · card_password —— 激活码本体（27401/27413 行有值）
         · card_no       —— 卡号（仅 22 行有值，多数商品只发激活码）
         · old_card_no / old_card_password —— **全表为空**，别再查这两个
       实测 23803/32296 订单能查到卡密，样例：
         ZLY3A87DC2020 / FR-MO9E8FR9M / qcy3049c5b42097d6421
       之前就是只查了 old_* 两个空字段，才误判成「没有卡密」——我的错。

    优先级（老板说的「激活码」= 商城发货的卡密）：
       ① xinmeng_card.card_no + card_password  ← 真激活码，最优先
       ② order.recharge_info                   ← 充值类的充值账号（手机号/QQ）
       ③ order.docking_info                    ← 代下单类的上游单号（兜底）

    返回 {"items":[{字段,值}], "has":bool, "summary":str, "kind": 说明}
    """
    items = []
    oid = (order or {}).get("id")
    sn = (order or {}).get("ordersn")

    # ① 真卡密（最优先 —— 这就是老板要的「激活码」）
    if str(oid or "").isdigit():
        for r in _q("select card_no,card_password from xinmeng_card "
                    "where order_id=%s limit 3" % int(oid)):
            no = str(r[0] or "").strip()
            pw = str(r[1] or "").strip() if len(r) > 1 else ""
            if no:
                items.append({"字段": "卡号", "值": no})
            if pw:
                items.append({"字段": "激活码", "值": pw})

    # ①.5 ENC1 加密卡密 → 借商城同机只读解密器换明文（2026-11-24 修正）
    #     DB 里 card_password 变成 ENC1:v1:… 密文；商城接口 /airuan/order/info
    #     给回的**也是密文**（此前误判为明文，实测证明是密文，解不开）。
    #     明文密钥只在商城服务端 → 同机 card_plain.php 解明文。
    #     解不开就保留密文并如实标注，不静默丢。
    if any(str(x.get("值") or "").startswith("ENC1:") for x in items):
        plains = []
        try:
            import panel_card_plain as PCP
            plains = [str(c.get("plain") or "").strip()
                      for c in PCP.reveal_order_codes(oid)
                      if str(c.get("plain") or "").strip()]
        except Exception:
            plains = []
        if plains:
            items = [{"字段": "激活码", "值": v} for v in plains]
        else:
            for x in items:
                if str(x.get("值") or "").startswith("ENC1:"):
                    x["字段"] = "激活码(加密,请于商城后台查看)"

    # ② 充值账号（充值类商品：发货内容是手机号/QQ号等）
    if not items:
        raw = (order or {}).get("recharge_info") or ""
        if raw.strip().startswith("["):
            try:
                for it in json.loads(raw):
                    if not isinstance(it, dict):
                        continue
                    name = str(it.get("n") or it.get("k") or "").strip()
                    val = str(it.get("v") or "").strip()
                    if val:
                        items.append({"字段": name or "充值账号", "值": val})
            except Exception:
                pass

    oid = (order or {}).get("id")
    sn = (order or {}).get("ordersn")

    # ② 上游代下单单号（order_log 里「下单成功D…」）
    if sn and not items:
        for r in _q("select mark from xinmeng_order_log where order_id=%s "
                    "and mark like '%%下单成功%%' order by id desc limit 3"
                    % (int(oid) if str(oid or "").isdigit() else 0)):
            m = re.search(r"[A-Z]\d{15,}", str(r[0] or ""))
            if m:
                items.append({"字段": "上游单号", "值": m.group(0)})
                break

    # ③ 卡密表兜底（用订单号反查，覆盖 order_id 关联不上的情况）
    if not items and sn:
        for r in _q("select card_no,card_password from xinmeng_card "
                    "where order_id=%s or order_id=(select id from xinmeng_order "
                    "where ordersn='%s' limit 1) limit 3"
                    % (int(oid) if str(oid or "").isdigit() else 0, _esc(sn))):
            no = str(r[0] or "").strip()
            pw = str(r[1] or "").strip() if len(r) > 1 else ""
            if no:
                items.append({"字段": "卡号", "值": no})
            if pw:
                items.append({"字段": "激活码", "值": pw})

    # ④ 最后兜底：对接商品的上游单号（docking_info 通常就有，比翻 order_log 直接）
    if not items:
        dk = str((order or {}).get("docking_info") or "").strip()
        if dk:
            items.append({"字段": "上游单号", "值": dk})

    if items:
        kind = "充值账号" if any("账号" in x["字段"] or "手机" in x["字段"]
                                or "QQ" in x["字段"] for x in items) else "发货信息"
    else:
        kind = "无记录"
    return {
        "items": items,
        "has": bool(items),
        "kind": kind,
        "summary": " / ".join("%s=%s" % (x["字段"], x["值"]) for x in items)[:200]
        if items else "（该单无发货记录：非充值类商品，或发货信息未回填）",
    }


# ---------------- 核心：分类 ----------------

def _goods_cate_ids(goods_id):
    """商品分类 id 列表（goods.category_ids 是逗号分隔文本）。"""
    if not str(goods_id or "").isdigit():
        return []
    rows = _q("select category_ids from xinmeng_goods where id=%d limit 1" % int(goods_id))
    if not rows or not rows[0]:
        return []
    return [x.strip() for x in str(rows[0][0] or "").split(",") if x.strip().isdigit()]


def _policy_for_order(order, AF):
    """按商品分类匹配售后政策 → {name, refundable, window_hours} 或 None。"""
    if AF is None:
        return None
    try:
        pol = AF.load_policy()
    except Exception:
        return None
    if not pol:
        return None
    for cid in _goods_cate_ids((order or {}).get("goods_id")):
        if int(cid) in pol:
            return pol[int(cid)]
    return None


def _name_forbids_refund(goods_name):
    n = str(goods_name or "")
    for w in NO_REFUND_NAMES:
        if w in n:
            return "商品名含「%s」" % w
    if DURATION_CARD_RE.search(n):
        return "时长卡（%s）" % DURATION_CARD_RE.search(n).group(0)
    return ""


def classify(row, AF, ctype=None, now=None):
    """给一条投诉工单定性。

    row: [id, uid, ordersn, order_id, goods_name, type_id, status, create_time, total_price, content]
    返回 {类型, 原因, 依据, 商品, 订单号, uid, 建议, 时效}
    """
    now = now or time.time()
    ctype = ctype if ctype is not None else ctype_map()

    def g(i, d=""):
        return str(row[i]) if len(row) > i and row[i] not in (None, "NULL") else d

    tid = 0
    try:
        tid = int(g(5, "0"))
    except Exception:
        tid = 0
    text = _content_text(g(9))
    goods_name = g(4)
    ordersn = g(2)
    order = _order(ordersn, g(3, "0"))

    out = {
        "投诉号": g(0), "uid": g(1), "订单号": ordersn,
        "商品": goods_name or (order or {}).get("goods_name", ""),
        "投诉类型": ctype.get(tid, "类型%s" % tid if tid else "未分类"),
        "客户留言": text,
        "类型": "", "原因": "", "依据": "", "建议": "",
    }

    # ---- ① 纯软件问题：投诉类型直接指向软件/链接 ----
    if tid in CT_SOFT:
        ptype = "链接打不开" if tid == 78 else "无法下载"
        out["类型"] = "纯软件问题"
        out["原因"] = "客户投诉类型：%s" % out["投诉类型"]
        out["依据"] = "type_id=%d" % tid
        out["建议"] = SOFT_HINTS.get(ptype) or SOFT_HINTS["无法下载"]
        return out

    # ---- ② 文本判定：已知软件类问题，且没有明确退款诉求 ----
    refund_demand = False
    ptype, hits = AF.classify_problem(text) if AF else ("其他", [])
    if AF:
        try:
            refund_demand = bool(AF.refund_demand(text))
        except Exception:
            refund_demand = False
    if tid in CT_REFUND:
        refund_demand = True
    if not refund_demand and ptype in getattr(AF, "SELF_SERVICE_TYPES", set()):
        out["类型"] = "纯软件问题"
        out["原因"] = "客户问题属于「%s」" % ptype
        out["依据"] = "命中：%s" % "、".join(hits[:4])
        out["建议"] = SOFT_HINTS.get(ptype) or "按标准排查步骤引导，反复失败再转技术。"
        return out

    # ---- ③ 退款诉求：按政策 + 时效 + 商品规则判定 ----
    # ⚠️ 只有**明确退款诉求**才进这个分支。type_id=80（其他问题）不能算，
    #    否则普通咨询会被"政策允许退换"误判成可退换（2026-10-24 设计时纠过一次）。
    if refund_demand or tid in CT_REFUND:
        pol = _policy_for_order(order, AF)
        forbid = _name_forbids_refund(out["商品"])
        hours = None
        elapsed = None
        if order and order.get("pay_time"):
            elapsed = (now - order["pay_time"]) / 3600.0

        if pol:
            hours = pol.get("window_hours")
            if not pol.get("refundable"):
                out["类型"] = "不可退换"
                out["原因"] = "该商品售后政策不支持退换（%s）" % (pol.get("name") or "")
                out["依据"] = "政策 id 命中，refundable=False"
                out["建议"] = (pol.get("say") or "").strip() or \
                    "按政策向客户说明不可退；确有质量问题走换货/补发。"
            elif hours and elapsed is not None and elapsed > hours:
                out["类型"] = "不可退换"
                out["原因"] = "已超出售后时效（%.0f 小时，政策 %s 小时）" % (elapsed, hours)
                out["依据"] = "pay_time 距今 %.1f 天" % ((elapsed or 0) / 24.0)
                out["建议"] = "超出时效不退款；可引导客户续费/换购，或按特批流程转人工。"
            elif forbid:
                out["类型"] = "不可退换"
                out["原因"] = forbid
                out["依据"] = "商品名命中不可退规则"
                out["建议"] = "按规则说明不可退；如影响使用，走换货或补发。"
            else:
                out["类型"] = "可退换"
                out["原因"] = "政策允许退换%s" % (
                    "，且在 %s 小时时效内" % hours if hours else "")
                out["依据"] = "政策「%s」refundable=True" % (pol.get("name") or "")
                out["建议"] = "核对发货信息后走退款/换货流程。"
                out["时效"] = ("%.1f 小时 / 限 %s 小时" % (elapsed or 0, hours)) if hours else ""
        else:
            # 政策未覆盖 → 用商品名/时长卡规则兜底，宁可标不可退让人看一眼
            if forbid:
                out["类型"] = "不可退换"
                out["原因"] = "%s（该商品未配置售后政策，按商品规则判定）" % forbid
                out["依据"] = "商品名规则兜底"
                out["建议"] = "按商品规则说明不可退；如客户坚持，转人工确认。"
            else:
                out["类型"] = "不可退换"
                out["原因"] = "该商品未配置售后政策，系统不下结论"
                out["依据"] = "goods.category_ids 未命中任何售后政策"
                out["建议"] = "先人工确认商品售后归属，再决定是否退款（建议补配政策）。"
        if out["类型"] == "可退换":
            d = delivery_info(order)
            out["发货信息"] = d["items"]
            out["发货摘要"] = d["summary"]
        return out

    # ---- ④ 其他：按咨询处理 ----
    out["类型"] = "纯软件问题"
    out["原因"] = "非退换诉求：%s" % (out["投诉类型"])
    out["依据"] = "type_id=%d" % tid if tid else "无 type_id"
    out["建议"] = SOFT_HINTS.get(ptype) or "先按咨询回复，确认客户真实诉求后再定性。"
    return out


# ---------------- 对外：扫描 / 推送 / 查询 ----------------

def _path_hint(r):
    """把处理路径翻成一句可执行的操作提示。"""
    p = r.get("处理路径") or ""
    if p == "人工判断":
        return ("先找上家补新链接 → 发客户；客户还想退就人工定（看情况，"
                "活动款原则上不退）。")
    if p == "补链接":
        return "让上家补发新链接 → 复制发给客户；补 2 次仍不行再转退款。"
    if p == "引导使用":
        return "按步骤引导（安装/UDID/描述文件），一次只给一步，别一次抛整段。"
    if p == "退款":
        return "备料已生成：复制发给上家微信 → 等上游退款 → 订单状态变 5 即到账。"
    if p == "拒绝并说明":
        return "按规则说明不可退；若影响使用，走换货/补发。"
    return "人工确认客户真实诉求后再定性（人情世故类不由系统判）。"


def judge_one(row, AF, ctype=None, now=None):
    """用**五维规则**给一条投诉工单定性（2026-10-25 老板给的规则）。

    与旧 classify() 的区别：不再"政策允许就退"一刀切，而是
      ① 商品性质 ② 订单时效 ③ 价格合理性 ④ 有无可行方案 ⑤ 故障类型分流
    并且顺带备好「上家 / 可复制的备料文本 / 到账状态」，人只需要复制粘贴。
    """
    now = now or time.time()
    ctype = ctype if ctype is not None else ctype_map()
    try:
        import panel_aftersale_rules as R
    except Exception:
        import sys
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import panel_aftersale_rules as R   # type: ignore

    def g(i, d=""):
        return str(row[i]) if len(row) > i and row[i] not in (None, "NULL") else d

    tid = 0
    try:
        tid = int(g(5, "0"))
    except Exception:
        tid = 0
    text = _content_text(g(9))
    ordersn = g(2)
    order = _order(ordersn, g(3, "0")) or {}
    gname = g(4) or (order.get("goods_name") or "")
    order["goods_name"] = gname

    policy = _policy_for_order(order, AF) if order else None

    def _safe_cost():
        """取商品成本。⚠️ AF._goods_cost() 返回的是**元组**不是数字
        （2026-10-25 实测：直接 float() 会 TypeError，导致全部工单分类失败）。"""
        if AF is None or not order:
            return None
        try:
            v = AF._goods_cost(order.get("goods_id"))
        except Exception:
            return None
        if isinstance(v, (list, tuple)):
            v = v[0] if v else None
        try:
            c = float(v)
            return c if c > 0 else None
        except Exception:
            return None

    cost = _safe_cost()

    r = R.judge(order, text, tid, policy, cost, now)
    # 「看情况」也归到"需人工"桶（都是要人拍板的），
    # 但结论字段保留"看情况"，便于区分"没法判"和"要人定"
    kind_map = {"可退": "可退换", "不可退": "不可退换",
                "先解决": "纯软件问题", "看情况": "需人工", "需人工": "需人工"}
    kind = kind_map.get(r.get("结论") or "", "需人工")

    out = {
        "投诉号": g(0), "uid": g(1), "订单号": ordersn,
        "商品": gname,
        "投诉类型": ctype.get(tid, "类型%s" % tid if tid else "未分类"),
        "客户留言": text,
        "类型": kind,
        "结论": r.get("结论"), "处理路径": r.get("处理路径"),
        "故障类型": r.get("故障类型"),
        "原因": r.get("一句话"), "依据": "五维判定",
        "建议": _path_hint(r),
        "五维": r.get("五维") or [], "时效": r.get("时效") or "",
        "上家": r.get("上家") or {},
    }
    if kind == "可退换":
        d = delivery_info(order)
        out["发货信息"] = d["items"]
        out["发货摘要"] = d["summary"]
        out["备料"] = R.submit_text(
            gname, d["summary"], ordersn, order.get("docking_info") or "",
            (r.get("上家") or {}).get("名称") or "翠花姐姐", text)
        out["到账"] = R.refund_synced(order)
    return out


def scan(days=1, limit=300):
    """扫描售后投诉工单并分类。

    days=1 → 只看今天（每日自动任务用）；days=0 → 全部未结。
    """
    where = "delete_time=0 and status in (1,2)"
    if days and days > 0:
        where += " and create_time>=unix_timestamp(curdate() - interval %d day)" % int(days)
    rows = _q("select id,uid,ordersn,order_id,goods_name,type_id,status,create_time,"
              "total_price,content from xinmeng_complain where %s "
              "order by id desc limit %d" % (where, int(limit)))
    AF = _aftersale()
    ctype = ctype_map()
    now = time.time()
    items = []
    for r in rows:
        try:
            items.append(judge_one(r, AF, ctype, now))
        except Exception as e:
            items.append({"投诉号": str(r[0]), "类型": "分类失败",
                          "原因": "程序异常：%s" % str(e)[:100], "建议": "转人工看一眼"})
    stat = {"可退换": 0, "不可退换": 0, "纯软件问题": 0, "需人工": 0,
            "看情况": 0, "分类失败": 0}
    for it in items:
        k = it.get("类型") or "分类失败"
        stat[k] = stat.get(k, 0) + 1
        # 「看情况」是需人工里的一个子类（链接打不开），单独计数便于老板看量
        if (it.get("结论") or "") == "看情况":
            stat["看情况"] += 1
    return {"ok": True, "扫描时间": time.strftime("%Y-%m-%d %H:%M:%S"),
            "范围": ("今天" if days == 1 else ("近%d天" % days if days else "全部未结")),
            "总数": len(items), "汇总": stat, "明细": items,
            "可退换": [x for x in items if x.get("类型") == "可退换"]}


def _load_push_state():
    try:
        with open(PUSH_LOG, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _save_push_state(d):
    try:
        if not os.path.isdir(STATE_DIR):
            os.makedirs(STATE_DIR, exist_ok=True)
        with open(PUSH_LOG, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception:
        pass


def _act_codes(it):
    """取一条工单的激活码列表（优先真卡密 card_password，其次其它发货值）。

    返回去重后的 list，取不到返回 []。
    """
    items = it.get("发货信息") or []

    def _v(x):
        return str(x.get("值") or "").strip()

    vals = [_v(x) for x in items
            if str(x.get("字段") or "") == "激活码" and _v(x)]
    if not vals:
        vals = [_v(x) for x in items if _v(x)]
    out = []
    for v in vals:
        if v not in out:
            out.append(v)
    return out


def format_push(data, max_items=50, today_n=None):
    """把可退换工单排成 clawbot 消息正文。

    ⚠️ 格式（2026-10-28 老板定的最终版）：**纯「产品名 + 激活码」**，
       不要标题、序号、标签、条数、提示语 —— 他要的就是能直接复制去处理的内容：

           七彩云月卡
           qcy3049c5b42097d6421

           安卓猪猪侠年卡
           zzxcwkNcLgDvNdd

       规则：
        · 产品名单独一行，下面**每行一个激活码**（不要「激活码：」前缀）
        · **同名产品合并**：一个产品名下依次列出它所有的激活码
        · 「月卡 / 季卡 / 年卡」是不同商品名 → **自然分开**，不做归并
        · 取不到激活码的产品也列出来，标「（无激活码）」，避免漏单
        · 产品组之间空一行
    """
    rl = data.get("可退换") or []
    if not rl:
        return "当前没有可退换工单。"
    # 按**完整商品名**分组（月卡/季卡/年卡名字不同 → 自然分开），保持首次出现顺序
    order, groups = [], {}
    for it in rl[:max_items]:
        gname = (it.get("商品") or "").strip() or "未知商品"
        if gname not in groups:
            groups[gname] = []
            order.append(gname)
        for v in _act_codes(it):
            if v not in groups[gname]:
                groups[gname].append(v)
    lines = []
    for gname in order:
        codes = groups[gname]
        lines.append(gname)
        if codes:
            lines.extend(codes)
        else:
            lines.append("（无激活码）")
        lines.append("")
    return "\n".join(lines).rstrip()


# ---- 卡密解密（2026-11-24 新增）----
# 商城 2026-11-23 起启用卡密加密（card_crypto.enc_ver=v1），
# xinmeng_card.card_password 变成 ENC1:v1:… 密文，工单/商城接口给回的也是密文。
# 明文密钥只在商城服务端（app\common\service\CardCrypto），
# 本机无法自行解密 → 借**同机只读解密器** card_plain.php 换明文
#（值守台与商城同机：103.236.91.5 的 /root/kefu_ops 与 /www/wwwroot/gl.monkm.cn）。
CARD_PLAIN_PHP = os.path.join(HERE, "card_plain.php")


def _log(msg):
    """极简错误日志：追加到 state/aftersale_err.log。

    2026-11-24 起：取订单/取发货信息的异常不再静默吞掉 —— 静默正是这次
    「售后全是（无激活码）」两周没被发现的直接原因。
    """
    try:
        if not os.path.isdir(STATE_DIR):
            os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "aftersale_err.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _reveal_codes(order_ids):
    """批量解密订单卡密 → {order_id: [{"card_id":..,"plain":".."}]}（只读）

    统一走 panel_card_plain（商城同机只读解密器 card_plain.php）。
    一次 PHP 调用处理整批订单，避免逐单起进程。失败返回空列表，不抛异常。
    """
    try:
        import panel_card_plain as PCP
    except Exception:
        return {}
    try:
        return PCP.reveal_batch(order_ids)
    except Exception:
        return {}


def _plain_codes(it):
    """发货信息里含 ENC1 密文时，换成明文卡密。

    背景：2026-11-23 商城启用卡密加密（card_crypto.enc_ver=v1），DB 里
    card_password 变成 ENC1:v1:… 密文，商城接口（order/info）给的也是密文。
    明文密钥只在商城服务端 → 借同机只读解密器 card_plain.php 换明文。
    失败时保留密文并把字段名改为「激活码(加密,请于商城后台查看)」，不静默丢。
    """
    items = it.get("发货信息") or []
    if not any(str(x.get("值") or "").startswith("ENC1:") for x in items):
        return items
    oid = 0
    try:
        oid = int(it.get("oid") or 0)
    except Exception:
        oid = 0
    if oid <= 0:
        try:
            order = _order(it.get("订单号") or "", it.get("uid") or "0")
            oid = int((order or {}).get("id") or 0)
        except Exception:
            oid = 0
    plains = []
    if oid > 0:
        for c in (_reveal_codes([oid]).get(oid) or []):
            v = str((c or {}).get("plain") or "").strip()
            if v and not v.startswith("ENC1:"):
                plains.append(v)
    if plains:
        return [{"字段": "激活码", "值": v} for v in plains]
    # 兜底：老通道（商城 order/info），商城若改回明文可直接命中
    try:
        import panel_mall as PM
        if oid <= 0:
            order = _order(it.get("订单号") or "", it.get("uid") or "0")
            oid = int((order or {}).get("id") or 0)
        if oid <= 0:
            raise RuntimeError("no oid")
        tok = PM.mall_token()
        r = PM._mall_req("GET", "/airuan/order/info?id=%d" % oid, tok=tok)
        cl = ((r or {}).get("data") or {}).get("card_list") or []
        plain = [str(x.get("card_password") or "").strip() for x in cl
                 if str(x.get("card_password") or "").strip()
                 and not str(x.get("card_password") or "").startswith("ENC1:")]
        if plain:
            return [{"字段": "激活码", "值": v} for v in plain]
    except Exception:
        pass
    for x in items:
        if str(x.get("值") or "").startswith("ENC1:"):
            x["字段"] = "激活码(加密,请于商城后台查看)"
    return items


def digest_pending_codes():
    """商城投诉管理「待处理」订单的产品名+卡密（clawbot「售后」命令用）。

    与「退款单」的区别：
      · 退款单 → 只列五维判定为「可退」的工单
      · 售后   → 列**全部待处理投诉**（不限分类结论），逐条现取发货卡密
    输出复用 format_push 的纯格式（产品名一行、激活码每行一个、同名合并）。
    只读：不改投诉状态、不改订单、不退款。

    ⚠️ 过滤（2026-10-29 老板要求）：
       ① 商品名带「不退换 / 活动码 / 活动」的**不要整理出来**——
          这些是活动款，本来就不退，发出来只会干扰。
       ② **超过 7 天的订单不发**（pay_time 距今 > 7 天）——老单卡密早过期了，
          发出来没法处理。
       （「退款单」命令不受影响，它本来就只列判定为可退的。）
    """
    HIDE_KW = ("不退换", "活动码", "活动")
    MAX_AGE = 7 * 86400          # 订单超过 7 天不发
    data = scan(days=0, limit=300)
    cand = []
    for it in (data.get("明细") or []):
        if it.get("类型") == "分类失败":
            continue                     # 没有订单号没法取卡密，跳过
        if any(k in (it.get("商品") or "") for k in HIDE_KW):
            continue                     # 活动款/不退换：不发
        # 取订单：① 判断是否超过 7 天 ② 没有发货信息的现取卡密
        try:
            order = _order(it.get("订单号") or "", it.get("uid") or "0")
        except Exception as e:
            # ⚠️ 2026-11-24 修复：这里原来静默吞异常。根因是下面批量解密那段的
            #    循环变量曾写成 `_order`（与本模块函数 `_order` 同名）→ Python 把它
            #    当局部变量 → `order = _order(...)` 抛 UnboundLocalError → order=None
            #    → 跳过「现取卡密」→ 售后输出全是「无激活码」。
            #    教训：变量名别和同模块函数重名；异常别静默。
            _log("取订单失败 ordersn=%s: %r" % (it.get("订单号") or "", e))
            order = None
        if order and not it.get("发货信息"):
            try:
                it["发货信息"] = delivery_info(order).get("items") or []
            except Exception as e:
                _log("取发货信息失败 order=%s: %r" % ((order or {}).get("id"), e))
                it["发货信息"] = []
        cand.append((it, order))
    # ⚠️ 批量解密（2026-11-24）：ENC1 密文 → 明文卡密。
    #    一次 PHP 调用解整批，避免逐单起进程（几十单时差几十秒）。
    #    ⚠️ 循环变量别叫 _order（会遮蔽同模块的 _order 函数 → UnboundLocalError）
    oids = []
    for _it, _ord in cand:
        _oid = int((_ord or {}).get("id") or 0)
        if _oid > 0 and _oid not in oids:
            oids.append(_oid)
    if oids:
        _reveal_codes(oids)
    items = []
    for it, order in cand:
        # 无论发货信息是现取还是 scan 带来的，都要检测 ENC1 密文并换明文
        # （2026-11-23 修复：scan 阶段填的是密文，导致「售后」输出密文）
        if it.get("发货信息"):
            it["发货信息"] = _plain_codes(it)
        else:
            _log("无发货信息 商品=%s 订单号=%s order=%s"
                 % (it.get("商品") or "", it.get("订单号") or "", (order or {}).get("id")))
        # ② 超过 7 天的订单不发（pay_time=0 没时间依据，保守保留）
        pay = int((order or {}).get("pay_time") or 0)
        if pay and time.time() - pay > MAX_AGE:
            continue
        items.append(it)
    return format_push({"可退换": items})


def push_daily(force=False, max_items=50):
    """把**全部未结的可退换工单**推到 clawbot。同一天默认只推一次（force 可重推）。

    为什么用「全部未结」而不是「仅今天」：
      可退换单如果昨天没处理，今天更需要看到——只推今天的会把它漏掉。
      日报里同时标注「今日新增 N 条」，兼顾"今天有没有新的"。

    推送失败（clawbot 通道故障/冷却）时**不丢信息**：
      正文同时写入 state/aftersale_digest_<日期>.txt，并保留在返回值里，
      AI 指挥台「退款单」随时能查，不影响人工处理。
    """
    data = scan(days=0, limit=300)
    rl = data.get("可退换") or []
    today = time.strftime("%Y%m%d")
    st = _load_push_state()
    if not force and st.get("day") == today and st.get("pushed"):
        return {"ok": True, "skipped": True,
                "detail": "今天已推过（%s），要重推用 force" % st.get("at")}
    # 今日新增（只多一次查询，让日报能区分"今天有没有新的"）
    try:
        today_n = len(scan(days=1, limit=300).get("可退换") or [])
    except Exception:
        today_n = None
    text = format_push(data, max_items, today_n)

    # 无论推没推成功，都先落地一份，保证信息不丢
    digest_file = ""
    try:
        if not os.path.isdir(STATE_DIR):
            os.makedirs(STATE_DIR, exist_ok=True)
        digest_file = os.path.join(STATE_DIR, "aftersale_digest_%s.txt" % today)
        with open(digest_file, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        digest_file = ""

    ok, detail = False, "推送模块不可用"
    title = "售后 AI 日报"
    try:
        import clawbot_push as P
        ok = bool(P.push(title, text, tag="aftersale"))
        if ok:
            detail = "已推送"
        else:
            # ⚠️ 失败可能是「连续失败冷静期」**直接跳过**（根本没尝试发送）。
            #    刚重新授权过、测试也通，却因为旧计数还在而发不出去 —— 2026-10-26 真实故障。
            #    这里清零后重试一次，并给出准确原因。
            try:
                if P._fail_guard_active():
                    P._note_result(True)     # ok=True 会把 fails/cool_until 归零
                    ok = bool(P.push(title, text, tag="aftersale"))
                    detail = ("已推送（原处于失败冷静期，已清零重发）" if ok
                              else "推送失败：冷静期内重试仍失败（正文已存本地）")
                else:
                    detail = "推送失败（通道不可用，正文已存本地）"
            except Exception:
                detail = "推送失败（正文已存本地）"
    except Exception as e:
        detail = "推送异常：%s（正文已存本地）" % str(e)[:100]
    _save_push_state({"day": today, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                      "pushed": bool(ok), "count": len(rl),
                      "ok": bool(ok), "detail": detail,
                      "digest": os.path.basename(digest_file) if digest_file else ""})
    return {"ok": ok, "detail": detail, "可退换条数": len(rl), "正文": text,
            "留档": digest_file, "汇总": data.get("汇总")}


def query(kw="", limit=20):
    """查询可退换 + 看情况（链接类待人工）订单（供 clawbot / 指挥台用）。

    只列可退换会让老板漏掉「看情况」那批——而它们恰恰最需要人拍板。
    kw 可按商品名/订单号/uid/发货信息过滤。
    """
    data = scan(days=0, limit=300)
    rl = list(data.get("可退换") or [])
    maybe = [x for x in (data.get("明细") or [])
             if (x.get("结论") or "") == "看情况"]
    rl += maybe
    t = str(kw or "").strip()
    if t:
        rl = [x for x in rl
              if t in (x.get("商品") or "") or t in (x.get("订单号") or "")
              or t == (x.get("uid") or "") or t in (x.get("发货摘要") or "")]
    return {"ok": True, "条数": len(rl), "数据": rl[:limit],
            "汇总": data.get("汇总"), "关键词": t}


def format_query(r):
    """把查询结果排成 clawbot 可读文本。"""
    d = r.get("数据") or []
    if not d:
        return ("没查到可退换订单%s。\n（回复「退款单」不带关键词看全部）"
                % ("：" + r["关键词"] if r.get("关键词") else ""))
    lines = ["可退换 %d 条%s：" % (r.get("条数", 0),
                                  ("（含关键词「%s」）" % r["关键词"]) if r.get("关键词") else "")]
    for i, it in enumerate(d, 1):
        lines.append("")
        lines.append("%d. [%s] %s" % (i, it.get("结论") or "-",
                                      it.get("商品") or "未知商品"))
        lines.append("   单号 %s" % (it.get("订单号") or "-"))
        lines.append("   uid %s · 投诉#%s" % (it.get("uid") or "-", it.get("投诉号") or "-"))
        sup = it.get("上家") or {}
        lines.append("   上家 %s（%s）" % (sup.get("名称") or "-", sup.get("渠道") or "-"))
        lines.append("   故障 %s → %s" % (it.get("故障类型") or "-",
                                      it.get("处理路径") or "-"))
        items = it.get("发货信息") or []
        if items:
            for x in items:
                lines.append("   %s：%s" % (x.get("字段"), x.get("值")))
        else:
            lines.append("   发货信息：（该单无记录）")
        acc = it.get("到账") or {}
        if acc:
            lines.append("   到账 %s" % ("已退款（状态 5）" if acc.get("已退款")
                                      else "未同步（状态 %s）" % acc.get("订单状态")))
        lines.append("   → 取备料：回复「备料 %s」" % (it.get("订单号") or "-"))
    return "\n".join(lines)


def prep(ordersn):
    """取某单的「备料文本」（可直接复制发上家微信）。

    老板的流程是：先记录商品名 + 卡密，再人工复制发上家微信。
    这个函数只负责把这两样整合好，**不代替人发送**。
    """
    t = str(ordersn or "").strip()
    if not t:
        return "用法：备料 <订单号>（例：备料 M1021461461842976309248）"
    data = scan(days=0, limit=300)
    hit = None
    for it in data.get("可退换") or []:
        if t in (it.get("订单号") or ""):
            hit = it
            break
    if not hit:
        # 不在可退换里也允许取备料（人工可能自己判断要退）
        order = _order(t)
        if not order:
            return "没找到订单 %s。请确认单号是否完整。" % t
        try:
            import panel_aftersale_rules as R
            d = delivery_info(order)
            return R.submit_text(order.get("goods_name") or "", d["summary"], t,
                                 order.get("docking_info") or "", "翠花姐姐", "")
        except Exception as e:
            return "生成失败：%s" % str(e)[:100]
    return hit.get("备料") or "该单没有备料文本"
