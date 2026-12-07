#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai/hanging.py — 「付了钱没发货」全链路事实 + 疑似悬空巡检
=====================================================================
**只读商城库，不登录码支付、不做任何补单动作。**

背景（2026-10-17 用户决策）：
  用户原话「如果我来确认资金是否到位的话，码支付那边你不登录的话如果没有什么实际影响，
  可以不做登录码支付的相关动作」。
  两条硬约束支撑这个决策：
   1) 码支付「同一帐号同一时刻只能一人在线」——服务端常驻登录态会把人踢下线；
   2) 纯商城侧**无法区分**「客户真没付」与「客户付了但监控手机掉线」：
      未付款单会被商城很快关成 status=-1，全表 `pay_time=0 and status=0` = 0 条，
      悬空款最终都混进「未付已关」大池子（近30天 85 条 / 全表 4948 条）。
      → 这个区分只能靠人看微信账单，正是用户愿意做的那件事。

所以本模块只做两件事：
  1) `fact(ordersn)`：把一单的完整事实摆在一起（订单/支付/卡密/日志时间线/卡了多久），
     让人 30 秒判断该不该补单；
  2) `scan(days)`：扫最近 N 天「已关闭且从未收到任何支付成功日志」的订单，
     给出「疑似悬空」巡检清单（**必须人工核对微信到账**）。

红线：
  * 本模块**绝不写** xinmeng_order / xinmeng_card / 码支付任何接口；
  * `mark_done` 只写本地台账（state/af_hanging_ledger.json），用于「已人工核对过」去重；
  * 卡密给 AI 的口径是掩码（前4后4）：AI 工具（datatools.check_delivery）只摘取
    verdict / log / 对客户说法 / hint 几个字段，永不读 cards_*，掩码与全文两侧互不影响；
  * 2026-10-18 老板要求：**面板**（登录态人工）事实卡显示卡密全文、去掉 * 掩码
    → fact() 增补 cards_full 字段（与 cards_masked 并存，AI 侧口径不变）。
"""
import datetime
import json
import os
import subprocess
import time

try:
    import kefu_watch as kw
    BASE = kw.BASE
    ST_DIR = kw.ST_DIR
except Exception:                                   # 单测/离线环境兜底
    BASE = "/root/kefu_ops"
    ST_DIR = os.path.join(BASE, "state")

MYCNF = os.path.join(BASE, ".my.cnf")
DB = "monkm"
LEDGER = os.path.join(ST_DIR, "af_hanging_ledger.json")
LEDGER_MAX = 500

# 订单状态 -> 中文（实测口径：1/2/3 均已付，4/5 已退款，-1 未付关闭，0 刚建单未付）
STATUS_CN = {
    "-1": "已关闭（未付）", "0": "待付款", "1": "已付款", "2": "处理中",
    "3": "交易成功", "4": "已取消", "5": "已退款",
}

# 上家（对接渠道）名称映射：与 panel_aftersale_rules.DOCKING_NAMES 保持一致；
# docking_id=0/未带 → 按老板规则默认主上家翠花姐姐
DOCKING_NAMES = {"3": "商战", "4": "将军封面", "6": "翠花姐姐",
                 "7": "企店", "8": "蜜蜂汇云"}

# ---------------- 对客户的说法（老板语气，换着花样说，意思不变） ----------------
# 风格口径来自 ai/boss_style.json「风格守则」：
#   用「你」不用「您」；几乎不用标点、用空格隔开；15~40 字为主；先给结论再要信息；
#   查证说「帮你查了/我核一下」，禁「经查询/系统显示」；可带一个「哈/就行/就好」；禁 emoji。
# 场景 = 订单未发货 / 疑似悬空，需要人工核对到账后补单。
# 固定要带上的信息：商城客服电话 051883026697（补款 / 补发卡密都能办）。
SOFT_LINES = [
    "稍等一下 我不在电脑边 尽快帮你查一下帮你补单 实在着急你可以打商城客服电话051883026697补款补发卡密都行",
    "订单号发我 我先核一下到账 核好就给你补 你要是急就打商城客服电话051883026697",
    "别急 这个我给你补 手上没电脑 回去就弄 着急的话商城客服051883026697随时能补",
    "帮我留着订单号 我在外边 晚点回电脑上给你补 等不了就打商城客服电话051883026697",
    "看到了 我这边先记下 晚点补发给你 实在着急商城客服051883026697补卡密补款都能办",
    "先稍等 我核一下到账 核好告诉你 着急可以打商城客服051883026697补一下",
    "我在外边 回去就给你处理 稍等哈 实在等不了就打商城客服电话051883026697",
    "这个我给你盯 晚点补给你 你要急就联系商城客服电话051883026697补款补发",
    "不在电脑边 晚点给你弄 你着急就打商城客服电话051883026697 补款补发卡密都行",
    "别慌 我给你补 现在手上没电脑 一会就好 着急就打商城客服电话051883026697",
    "订单号发我 我查查 查到就补 补单你打商城客服051883026697也行",
    "看到了 稍等我给你查 查好回你 实在着急商城客服051883026697随时能补",
]
# 已发货场景：让客户自己去订单里拿卡密
SOFT_SHIPPED = [
    "卡密已经发了 订单详情里往下滑能看到 复制完整别带空格",
    "查了下 卡密早就发你了 订单里能看 复制的时候别带空格",
    "卡密在订单详情里 你翻一下 复制完整别带空格哈",
]
# 已退款场景
SOFT_REFUNDED = [
    "这笔已经退你了 你刷新看下余额 到账了跟我说",
    "退款已经走了 你刷新看下余额 没到账再找我",
]
# 未付款场景
SOFT_UNPAID = [
    "帮你查了 这笔还没付款 你付一下 付好了跟我说",
    "单子还没付 你付完刷新看下 我这边盯着",
]


def _pick(lines):
    """换着花样说：同一场景每次给不同的一条，别让客户觉得在看复读机。"""
    import random
    if not lines:
        return ""
    return lines[random.randrange(len(lines))]


def soft_line(kind="hanging"):
    """给客户看的一句话。kind: hanging / shipped / refunded / unpaid"""
    return _pick({
        "hanging": SOFT_LINES, "shipped": SOFT_SHIPPED,
        "refunded": SOFT_REFUNDED, "unpaid": SOFT_UNPAID,
    }.get(kind, SOFT_LINES))


def _q(sql, timeout=25):
    cmd = ["/usr/bin/mysql", "--defaults-file=" + MYCNF, DB, "--batch", "--raw", "-N", "-e", sql]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("db error: " + p.stderr.decode("utf-8", "ignore").strip()[:200])
    out = p.stdout.decode("utf-8", "ignore")
    rows = []
    for line in out.split("\n"):
        if line.strip() == "":
            continue
        rows.append(line.split("\t"))
    return rows


def _esc(s):
    return str(s).replace("\\", "\\\\").replace("'", "\\'")


def _ts(v):
    try:
        v = int(v)
    except Exception:
        return ""
    if v <= 0:
        return ""
    return datetime.datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M:%S")


def _hm(v):
    try:
        v = int(v)
    except Exception:
        return ""
    if v <= 0:
        return ""
    return datetime.datetime.fromtimestamp(v).strftime("%m-%d %H:%M")


def _mask(s):
    """卡密掩码：前4后4——这是给 AI 的口径。面板人工视图用 cards_full（老板 2026-10-18 要求全文）。"""
    s = (s or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "***" + s[-2:]
    return s[:4] + "***" + s[-4:]


def _cards_of(order_id, limit=3):
    """⚠️ 第一列必须是**非空**的 id：kw.db_query / mysql --batch 的首行前导制表符
    在 strip 后会被吃掉，两列且首列为空时 split 只剩一列 -> IndexError。"""
    try:
        oid = int(order_id)
    except Exception:
        return []
    if oid <= 0:
        return []
    rows = _q("select id,ifnull(card_no,''),ifnull(card_password,'') from xinmeng_card "
              "where order_id=%d and delete_time=0 order by id desc limit %d" % (oid, limit))
    out = []
    for r in rows:
        if len(r) < 3:
            continue
        no = (r[1] or "").strip()
        pw = (r[2] or "").strip()
        if no or pw:
            out.append((no, pw))
    # ⚠️ 2026-11-23 商城启用卡密加密（card_crypto.enc_ver=v1）：DB 里
    #    card_password 变成 ENC1:v1:… 密文。明文密钥只在商城服务端，
    #    商城接口给的也是密文 → 借同机只读解密器 card_plain.php 换明文（2026-11-24）。
    try:
        import panel_card_plain as PCP
        plains = {int(c.get("card_id")): str(c.get("plain") or "")
                  for c in PCP.reveal_order_codes(oid)}
    except Exception:
        plains = {}
    if plains:
        fixed = []
        for r in rows:
            if len(r) < 3:
                continue
            cid = int(r[0] or 0)
            no = (r[1] or "").strip()
            pw = (r[2] or "").strip()
            if pw.startswith("ENC1:") and plains.get(cid):
                pw = plains[cid]
            if no or pw:
                fixed.append((no, pw))
        out = fixed
    return out


def _logs_of(order_id, limit=20):
    try:
        oid = int(order_id)
    except Exception:
        return []
    if oid <= 0:
        return []
    rows = _q("select id,type,mark,create_time from xinmeng_order_log "
              "where order_id=%d order by id desc limit %d" % (oid, limit))
    out = []
    for r in rows:
        if len(r) < 4:
            continue
        out.append({"at": _ts(r[3]), "type": str(r[1]).strip(),
                    "mark": (r[2] or "").strip()[:80]})
    out.reverse()          # 按时间正序
    return out


def _order_row(ordersn):
    sn = _esc(str(ordersn or "").strip()[:40])
    if not sn:
        return None
    rows = _q("select id,ordersn,uid,goods_name,status,pay_type,total_price,"
              "create_time,pay_time,goods_id,docking_id,docking_info,docking_status "
              "from xinmeng_order where ordersn='%s' and delete_time=0 limit 1" % sn)
    return rows[0] if rows else None


def _verdict(pay_time, status, cards):
    st = str(status).strip()
    if int(pay_time or 0) > 0:
        if cards:
            return "已付款已发货", False
        if st in ("4", "5"):
            return "已付款已退款（不需要补发）", False
        return "已付款未发货（需补发/补单）", True
    if st == "-1":
        return "未付已关·疑似悬空（需人工核对微信是否到账）", True
    if st == "0":
        return "未付款（客户可能还在支付中）", False
    return "订单状态异常（%s）" % STATUS_CN.get(st, st), True


def fact(ordersn):
    """一单的全链路事实卡。只读，不写任何数据。

    2026-11-18 老板要求信息更完整，新增：
      · cost / profit        商品成本（xinmeng_goods.cost_value）与毛利
      · supplier / upstream  上家名称（docking_id 映射，0=翠花姐姐）与上游单号
      · uid_stats            客户历史消费力（该 uid 全部已支付订单：单数/累计/最近）
    """
    row = _order_row(ordersn)
    if not row:
        return {"ok": False, "error": "没找到这个订单号：%s" % str(ordersn)[:20]}
    oid, sn, uid, goods, status, pay_type, money, ct, pt = (
        row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8])
    goods_id = row[9] if len(row) > 9 else 0
    d_id = row[10] if len(row) > 10 else 0
    d_info = row[11] if len(row) > 11 else ""
    cards = _cards_of(oid)
    logs = _logs_of(oid)
    verdict, need_human = _verdict(pt, status, cards)

    # 卡了多久：未支付/未发货的单从建单算起
    try:
        age_min = int((time.time() - int(ct)) // 60)
    except Exception:
        age_min = 0

    # 给人工的去码支付核对指引（三元组：uid + 金额 + 时间）
    try:
        m = float(money)
        money_s = ("%.2f" % m)
    except Exception:
        money_s = str(money or "")

    # ---- 成本 / 毛利（读不到成本就不算毛利，前端显示「—」）----
    cost = None
    try:
        if int(goods_id or 0) > 0:
            r = _q("select cost_value from xinmeng_goods where id=%d limit 1"
                   % int(goods_id))
            if r and r[0] and r[0][0] not in (None, ""):
                cost = float(r[0][0])
    except Exception:
        cost = None
    try:
        profit = (float(money) - cost) if cost is not None else None
    except Exception:
        profit = None

    # ---- 上游对接：渠道名 + 上游单号 ----
    # 名称映射与 panel_aftersale_rules.DOCKING_NAMES 保持一致；
    # docking_id=0/未带 → 按老板规则默认主上家翠花姐姐。
    d_id_s = str(d_id or "0").strip()
    supplier = DOCKING_NAMES.get(d_id_s) or ("翠花姐姐" if d_id_s == "0"
                                             else "对接渠道%s" % d_id_s)
    upstream = str(d_info or "").strip()

    # ---- 客户历史消费力（该 uid 全部已支付订单，含本单）----
    uid_stats = None
    try:
        r = _q("select count(*),round(sum(total_price),2),max(pay_time) "
               "from xinmeng_order where uid=%d and pay_time>0"
               % int(str(uid)))
        if r and r[0]:
            uid_stats = {"orders": int(r[0][0] or 0),
                         "total": "%.2f" % float(r[0][1] or 0),
                         "last": _ts(r[0][2] or 0)}
    except Exception:
        uid_stats = None
    hint = ""
    soft_kind = "hanging"
    if int(pt or 0) > 0:
        soft_kind = "shipped" if cards else ("refunded" if str(status).strip() in ("4", "5")
                                             else "hanging")
    elif str(status).strip() == "0":
        soft_kind = "unpaid"
    if need_human:
        hint = ("去码支付后台（cp.weilan.zone）按：用户 %s / 金额 %s / 时间 %s 前后，"
                "核对该笔是「已支付」还是「已超时」；确认到账后再决定补单。"
                % (uid, money_s, _hm(ct)))

    return {
        "ok": True,
        "ordersn": str(sn),
        "uid": str(uid),
        "goods": (goods or "")[:60],
        "goods_id": str(goods_id or ""),
        "money": money_s,
        "pay_type": str(pay_type or ""),
        "status": STATUS_CN.get(str(status).strip(), str(status)),
        "status_raw": str(status).strip(),
        "pay_time": _ts(pt),
        "created_at": _ts(ct),
        "age_min": age_min,
        "cost": ("%.2f" % cost) if cost is not None else "",
        "profit": ("%.2f" % profit) if profit is not None else "",
        "supplier": supplier,
        "upstream": upstream,
        "uid_stats": uid_stats,
        "cards": len(cards),
        "cards_masked": [_mask(pw or no) for no, pw in cards],
        # 面板人工视图的卡密全文（老板 2026-10-18 要求去掉 * 掩码）；
        # AI 消费端只摘 verdict/log/对客户说法/hint，永不读这个字段。
        "cards_full": [(pw or no) for no, pw in cards],
        "verdict": verdict,
        "need_human": need_human,
        "log": logs,
        "hint": hint,
        # ↓ 这个字段才是能直接念给客户听的（老板语气，每次换着说）
        "对客户说法": soft_line(soft_kind),
        # ↓ 下面这些是内部字段，绝不能让客户看见
        "内部字段提示": ("「verdict / log / hint / 需人工核对微信到账」只给你自己判断用，"
                       "绝不能把这些说给客户；对客户只念「对客户说法」，或按它的意思用自己的话说。"),
    }


def scan(days=7, min_money=0.0, limit=200):
    """扫最近 N 天「已关闭且从未收到任何支付成功日志」的订单 → 疑似悬空巡检清单。

    ⚠️ 这是「疑似」：里面既有客户真没付的，也有客户付了但监控掉线的，
       必须人工核对微信到账才能定性。已标记核对过的（mark_done）会被排除。
    """
    try:
        d = max(1, min(int(days), 90))
    except Exception:
        d = 7
    try:
        mm = float(min_money or 0)
    except Exception:
        mm = 0.0
    since = int(time.time()) - d * 86400
    w_money = "" if mm <= 0 else " and o.total_price>=%s" % ("%.2f" % mm)
    rows = _q("select o.id,o.ordersn,o.uid,o.goods_name,o.total_price,o.create_time,o.pay_type "
              "from xinmeng_order o where o.status=-1 and o.pay_time=0 "
              "and o.create_time>=%d%s "
              "and not exists (select 1 from xinmeng_order_log l "
              "                where l.order_id=o.id and l.mark like '%%支付成功%%') "
              "order by o.total_price desc, o.id desc limit %d" % (since, w_money, int(limit)))
    done = done_ids()
    out = []
    for r in rows:
        if len(r) < 7:
            continue
        sn = str(r[1] or "")
        if sn in done:
            continue
        try:
            money_s = "%.2f" % float(r[4])
        except Exception:
            money_s = str(r[4] or "")
        try:
            age_min = int((time.time() - int(r[5])) // 60)
        except Exception:
            age_min = 0
        out.append({
            "ordersn": sn, "uid": str(r[2] or ""), "goods": (r[3] or "")[:40],
            "money": money_s, "pay_type": str(r[6] or ""),
            "closed_at": _ts(r[5]), "age_min": age_min,
            "hint": "码支付后台按 用户 %s / 金额 %s / 时间 %s 前后核对"
                    % (r[2], money_s, _hm(r[5])),
        })
    return out


# ---------------- 本地台账（只写这里，绝不写商城库） ----------------

def _ledger_load():
    try:
        with open(LEDGER, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    if not isinstance(d.get("items"), dict):
        d["items"] = {}
    return d


def done_ids():
    return set(_ledger_load().get("items", {}).keys())


def mark_done(ordersn, by="panel", note=""):
    """标记「已人工核对过」。只写本地台账，供 scan 去重；不写商城任何表。"""
    sn = str(ordersn or "").strip()[:40]
    if not sn:
        return False, "缺少订单号"
    d = _ledger_load()
    d["items"][sn] = {"at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                      "by": str(by or "")[:40], "note": str(note or "")[:200]}
    if len(d["items"]) > LEDGER_MAX:                 # 只留最近 N 条
        ks = sorted(d["items"].keys(), key=lambda k: d["items"][k].get("at", ""))
        for k in ks[:len(ks) - LEDGER_MAX]:
            d["items"].pop(k, None)
    tmp = LEDGER + ".tmp"
    try:
        os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, LEDGER)
    except Exception as e:
        return False, "台账写入失败：" + str(e)[:80]
    return True, "已记录「%s」为人工核对过" % sn[:20]


def recent_done(n=30):
    d = _ledger_load().get("items", {})
    ks = sorted(d.keys(), key=lambda k: d[k].get("at", ""), reverse=True)[:n]
    return [dict({"ordersn": k}, **d[k]) for k in ks]
