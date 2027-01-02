# -*- coding: utf-8 -*-
"""panel_upstream.py — 值守台「上游售后清单」专页（v5.9）

职责
  · 按日期保存每日上游售后清单批次（只落线上受保护目录 state/upstream/，0700/0600）
  · 接收客服售后纯文本草稿（严格按 AGENTS 格式解析）或只读生成建议草稿
  · 每条激活码关联订单/卡密：存档只存 order_id / card_id（及导入时的短指纹），**不落明文**
  · 页面默认直接明文显示 / 一键复制（店主 2027-01-02 10:55 口径：软件类激活码不再脱敏）：
    服务端按 order_id 调只读解密器现取明文，随登录态只读视图返回（一次请求），不落盘
  · 一键复制给上游：需登录 + 操作口令，按固定纯文本格式拼装返回，由浏览器写入剪贴板
  · 只读核对商城订单 /airuan/order/info 的 status / has_back_money / recharge_hints / update_time
  · 人工标记上游处理结果（按码逐条）+ 超时标红计算（Asia/Shanghai）
  · 每天 22:00 经现有 clawbot 通道给店主发 1 条短提醒（含今日条数/上游 + 直达清单短链）

安全边界
  · 不写商城任何表/接口；只读 SQL（--defaults-file 只读账号）与只读 GET order/info
  · 卡密明文只存在于单次请求内存与响应体（no-store），不进日志/审计/URL/存储/推送
  · 查看复用值守台登录会话（GET /api/upstream/view，服务端现取明文，no-store）；
    复制 / 标记 / 导入 / 生成 / 确认 / 移出等动作由路由层再做「操作口令 ops_gate」校验
  · 明文绝不写入 state/upstream 存档、审计、提醒推送、URL 或服务端日志
"""
import json
import os
import re
import subprocess
import tempfile
import time

BASE = os.environ.get("KF_OPS_BASE", "/root/kefu_ops")
MYCNF = os.path.join(os.environ.get("KF_UPSTREAM_MYCNF", BASE), ".my.cnf")
DATA_DIR = os.environ.get("KF_UPSTREAM_DIR", os.path.join(BASE, "state", "upstream"))

# 上游渠道：与商城 docking_id 对应（6=翠花姐姐，14=麦克）
SUPPLIERS = {"6": "翠花姐姐", "14": "麦克"}
SUPPLIER_IDS = {"翠花姐姐": "6", "麦克": "14"}
SUPPLIER_ORDER = ["翠花姐姐", "麦克"]

UPSTREAM_STATES = ("pending", "refunded", "code_returned", "replaced", "rejected")
UPSTREAM_CN = {
    "pending": "待处理",
    "refunded": "已退款",
    "code_returned": "已回码",
    "replaced": "换码完成",
    "rejected": "上游不受理/已终止",
}
AF_TYPES = ("refund", "swap")
AF_TYPE_CN = {"refund": "退款类", "swap": "换码类"}
MALL_CN = {
    "unknown": "未核对",
    "not_refunded": "交易成功·未退款",
    "refunded_to_balance": "已退款到余额",
    "abnormal": "状态异常",
    "na": "无需退款（换码类）",
}

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HOUR = 3600.0
OLD_AGE = 7 * 24 * HOUR            # 超 7×24 小时老单
SYNC_WARN = 2 * HOUR               # 已退款待同步 / 已回码待交付：>=2h 黄
SYNC_RED = 24 * HOUR               # >=24h 红
PENDING_WARN = 24 * HOUR           # 上游待处理 >=24h 黄
PENDING_RED = 48 * HOUR            # >=48h 红
CHECK_COOLDOWN = 60                # 同批次手动/自动核对冷却（秒）
NIGHTLY_CHECK_GAP = 1800           # 后台定时核对间隔（秒）
REMIND_HOUR = 22                   # 每日提醒所在小时（本地时间 Asia/Shanghai）

# 商品名命中即「不退不换」（与 panel_aftersale_rules 同口径）
NO_REFUND_WORDS = ("不可退", "秒杀", "活动", "特价", "周卡", "天卡")
DURATION_CARD_RE = re.compile(r"\d\s*天卡|周卡|日卡")
NON_UPSTREAM_RE = re.compile(r"(?i)(?:^|[^a-z])tf(?:[^a-z]|$)|TF下载|TF链接|弹窗")
SWAP_HINTS = ("换码", "卡密不存在", "卡密无效", "激活失败", "兑换失败")

# 供测试替换：读取商城订单详情 / 解密卡密
_REVEAL = None
_FETCH_ORDER = None


# ------------------------------------------------------------------ 基础工具

def _now(now=None):
    return float(now) if now is not None else time.time()


def _local_ts(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return ""


def day_str(now=None):
    return time.strftime("%Y-%m-%d", time.localtime(_now(now)))


def batch_ts(day):
    """批次基准时间：该日 22:00（本地时间 Asia/Shanghai）。"""
    try:
        y, m, d = [int(x) for x in str(day).split("-")]
        return time.mktime((y, m, d, 22, 0, 0, 0, 0, -1))
    except Exception:
        return _now()


def _day_file(day):
    d = str(day or "").strip()
    if not DAY_RE.match(d):
        raise ValueError("日期格式应为 YYYY-MM-DD")
    return os.path.join(DATA_DIR, d + ".json")


def _ensure_dir():
    if not os.path.isdir(DATA_DIR):
        os.makedirs(DATA_DIR, exist_ok=True)
    try:
        os.chmod(DATA_DIR, 0o700)
    except Exception:
        pass


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, obj):
    _ensure_dir()
    fd, tmp = tempfile.mkstemp(prefix=".up_", dir=os.path.dirname(path) or DATA_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def load_batch(day):
    try:
        return _read_json(_day_file(day), None)
    except Exception:
        return None


def save_batch(day, doc):
    doc = doc if isinstance(doc, dict) else {}
    doc["date"] = str(day)
    doc["updated_at"] = _now()
    _write_json(_day_file(day), doc)
    return doc


def list_days():
    try:
        names = os.listdir(DATA_DIR)
    except Exception:
        return []
    out = []
    for n in names:
        if n.endswith(".json") and DAY_RE.match(n[:-5]):
            out.append(n[:-5])
    return sorted(out, reverse=True)


# ------------------------------------------------------------------ 数据库只读

def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "\\'")


def _q(sql, timeout=30):
    """只读查询商城库。失败返回 []；测试可替换。"""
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


_ORDER_COLS = ("id,ordersn,uid,goods_name,total_price,status,pay_time,"
               "docking_id,has_back_money")


def _row_order(r):
    r = list(r or []) + [""] * 9
    try:
        oid = int(str(r[0]).strip() or 0)
    except Exception:
        oid = 0
    try:
        pay = int(float(str(r[6]).strip() or 0))
    except Exception:
        pay = 0
    try:
        dock = str(int(float(str(r[7]).strip() or 0)))
    except Exception:
        dock = ""
    return {
        "id": oid,
        "ordersn": str(r[1] or "").strip(),
        "uid": str(r[2] or "").strip(),
        "goods_name": str(r[3] or "").strip(),
        "total_price": str(r[4] or "").strip(),
        "status": str(r[5] or "").strip(),
        "pay_time": pay,
        "docking_id": dock,
        "has_back_money": str(r[8] or "").strip(),
    }


def _orders_by_ids(ids):
    out = {}
    for i in ids:
        try:
            oid = int(i)
        except Exception:
            continue
        if oid <= 0:
            continue
        rows = _q("select %s from xinmeng_order where id=%d and delete_time=0 limit 1"
                  % (_ORDER_COLS, oid))
        if rows:
            o = _row_order(rows[0])
            if o["id"] > 0:
                out[oid] = o
    return out


def _order_by_sn(sn):
    sn = _esc(str(sn or "").strip())
    if not sn:
        return None
    rows = _q("select %s from xinmeng_order where ordersn='%s' and delete_time=0 limit 1"
              % (_ORDER_COLS, sn))
    if not rows:
        return None
    o = _row_order(rows[0])
    return o if o["id"] > 0 else None


def _cards(order_id):
    """订单的卡密行（只读）。返回 [{card_id, plain}] —— plain 仅在内存中。"""
    rows = _q("select id,card_no,card_password from xinmeng_card "
              "where order_id=%d and delete_time=0 order by id" % int(order_id))
    out = []
    plains = {}
    try:
        got = reveal_codes([order_id]) or {}
        for x in (got.get(order_id) or got.get(str(order_id)) or []):
            try:
                plains[int(x.get("card_id"))] = str(x.get("plain") or "").strip()
            except Exception:
                continue
    except Exception:
        plains = {}
    for r in rows:
        r = list(r) + [""] * 3
        try:
            cid = int(str(r[0]).strip() or 0)
        except Exception:
            cid = 0
        if cid <= 0:
            continue
        pw = str(r[2] or "").strip()
        plain = plains.get(cid) or ("" if pw.startswith("ENC1:") else pw)
        out.append({"card_id": cid, "plain": plain})
    return out


def reveal_codes(order_ids):
    """只读解密（默认走 panel_card_plain；测试可替换 _REVEAL 或本函数）。"""
    if callable(_REVEAL):
        return _REVEAL(order_ids)
    try:
        import panel_card_plain as PCP
        return PCP.reveal_batch(order_ids)
    except Exception:
        return {}


def fetch_order(order_id):
    """只读查询商城订单详情 /airuan/order/info。返回 (ok, order_dict, err)。"""
    if callable(_FETCH_ORDER):
        r = _FETCH_ORDER(order_id)
        if isinstance(r, tuple):
            return r
        if isinstance(r, dict) and "order" in r:
            return True, r.get("order") or {}, ""
        return True, r or {}, ""
    try:
        import panel_mall as PM
        tok = PM.mall_token()
        r = PM._mall_req("GET", "/airuan/order/info?id=%d" % int(order_id), tok=tok, timeout=12)
        if not isinstance(r, dict):
            return False, None, "商城返回格式异常"
        data = r.get("data") if isinstance(r.get("data"), dict) else {}
        o = data.get("order")
        if not isinstance(o, dict) or not o:
            return False, None, "订单不存在或接口无数据（code=%s）" % str(r.get("code"))
        return True, o, ""
    except Exception as e:
        return False, None, "订单查询失败：%s" % str(e)[:80]


def _audit(event, by="", **kw):
    """操作审计（只记操作者/动作/订单 ID/状态，绝不记卡密明文/草稿原文）。"""
    try:
        import kefu_action as ka
        rec = {"op": "upstream", "by": str(by or "panel")[:40], "via": "值守台",
               "ok": True, "event": event}
        for k, v in kw.items():
            if k in ("plain", "text", "code", "draft"):
                continue
            rec[k] = (str(v)[:120] if not isinstance(v, (int, float, bool)) else v)
        ka.audit(rec)
    except Exception:
        pass


def _audit_file(event, by="", **kw):
    """兜底审计（kefu_action 不可用时的轻量 jsonl，不含明文）。"""
    try:
        _ensure_dir()
        rec = {"at": _local_ts(_now()), "event": event, "by": str(by or "")[:40]}
        for k, v in kw.items():
            if k in ("plain", "text", "code", "draft"):
                continue
            rec[k] = v if isinstance(v, (int, float, bool)) else str(v)[:120]
        with open(os.path.join(DATA_DIR, "audit.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        try:
            os.chmod(os.path.join(DATA_DIR, "audit.jsonl"), 0o600)
        except Exception:
            pass
    except Exception:
        pass


def _audit2(event, by="", **kw):
    _audit(event, by=by, **kw)
    _audit_file(event, by=by, **kw)


# ------------------------------------------------------------------ 脱敏 / 规则

def mask_code(plain):
    s = str(plain or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "*" * len(s)
    if len(s) <= 6:
        return s[:1] + "***" + s[-1:]
    return s[:2] + "***" + s[-2:]


def canon_supplier(line):
    """识别上游名行：翠花姐姐 / 麦克（允许附带 ID 说明，如「翠花姐姐（ID 6）」）。"""
    s = str(line or "").strip()
    if not s or len(s) > 30:
        return ""
    for name in SUPPLIER_IDS:
        if s == name:
            return name
        if s.startswith(name):
            rest = s[len(name):].strip()
            sid = SUPPLIER_IDS[name]
            if re.match(r"^[（(]?\s*(?:ID|id)?\s*%s\s*[）)]?$" % sid, rest):
                return name
    return ""


def _no_refund_goods(name):
    g = str(name or "")
    if DURATION_CARD_RE.search(g):
        return True
    return any(w in g for w in NO_REFUND_WORDS)


def _non_upstream(goods, subject=""):
    t = (str(goods or "") + " " + str(subject or ""))
    return bool(NON_UPSTREAM_RE.search(t))


def parse_draft(text):
    """解析 AGENTS 纯文本清单草稿。

    返回 {"ok","items":[{supplier,product,code}],"errors":[...]}
    错误信息只含行号/产品名/序号，绝不回显激活码内容。
    """
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if raw.startswith("\ufeff"):
        raw = raw[1:]
    lines = raw.split("\n")
    items, errors = [], []
    supplier, product = None, None
    need_product = True
    seen_pairs = {}
    pair_order = []
    seen_codes = set()
    cur_count = 0
    for idx, ln in enumerate(lines, 1):
        s = ln.strip()
        if not s:
            need_product = True
            continue
        cs = canon_supplier(s)
        if cs:
            supplier, product, need_product = cs, None, True
            continue
        if supplier is None:
            errors.append("第 %d 行：缺少上游名（第一行应为 翠花姐姐 或 麦克）" % idx)
            continue
        if need_product:
            product = s
            if len(product) > 80:
                errors.append("第 %d 行：产品名过长（最多 80 字）" % idx)
                product = product[:80]
            need_product = False
            cur_count = 0
            key = (supplier, product)
            if key not in seen_pairs:
                seen_pairs[key] = 0
                pair_order.append(key)
            continue
        # 激活码行
        cur_count += 1
        if len(s) < 2 or len(s) > 120 or re.search(r"[\s:：，,。;；]", s):
            errors.append("第 %d 行：产品「%s」第 %d 个激活码格式不合法（只能一行一个码，不能带空格或说明文字）"
                          % (idx, product, cur_count))
            continue
        if s in seen_codes:
            errors.append("第 %d 行：产品「%s」第 %d 个激活码与前面重复" % (idx, product, cur_count))
            continue
        seen_codes.add(s)
        items.append({"supplier": supplier, "product": product, "code": s})
        seen_pairs[(supplier, product)] += 1
    if supplier is None and not errors:
        errors.append("草稿为空：第一行应为上游名（翠花姐姐 或 麦克）")
    for (sup, prod) in pair_order:
        if seen_pairs.get((sup, prod), 0) <= 0:
            errors.append("产品「%s」（%s）没有任何激活码，每个产品至少需要一行一个激活码" % (prod, sup))
    if not errors and not items:
        errors.append("草稿里没有可用的激活码（格式：上游名 / 空行 / 产品名 / 每行一个激活码）")
    return {"ok": not errors and bool(items), "items": items, "errors": errors}


def _complaint_hint_swap(text):
    t = str(text or "")
    return any(k in t for k in SWAP_HINTS)


def _new_item_id(seq):
    return "u%d" % int(seq)


def _build_item(order, card_id, mask, now, day, seq, complaint=None, source="draft"):
    """由订单行 + 卡密行构造清单条目（无明文）。"""
    ts = _now(now)
    oid = int(order.get("id") or 0)
    raw_dock = order.get("docking_id")
    sid = str(raw_dock if raw_dock is not None else "").strip()
    sup = SUPPLIERS.get(sid, "")
    pay = int(order.get("pay_time") or 0)
    bts = batch_ts(day)
    goods = str(order.get("goods_name") or "").strip()
    subj = str((complaint or {}).get("subject") or "")
    group, reason = "normal", ""
    if not sup and sid not in ("0",):
        group, reason = "pending_channel", "渠道待确认（docking_id=%s）" % (sid or "空")
    if _no_refund_goods(goods):
        group, reason = "excluded", "不退不换商品（天卡/活动码/周卡等）"
    elif sid == "0":
        group, reason = "excluded", "自营定制（docking_id=0）"
    elif _non_upstream(goods, subj):
        group, reason = "excluded", "TF 下载链接/弹窗验证类不属于上游清单事项"
    is_old = bool(pay > 0 and bts - pay > OLD_AGE)
    if group == "normal" and is_old:
        group, reason = "old", "超 7 天老单，不进常规清单，待店主拍板"
    cid = 0
    try:
        cid = int(complaint.get("id") or 0) if complaint else 0
    except Exception:
        cid = 0
    cst = 0
    try:
        cst = int(complaint.get("status") or 0) if complaint else 0
    except Exception:
        cst = 0
    subj = str((complaint or {}).get("subject") or "")
    af = "swap" if _complaint_hint_swap(subj) else "refund"
    return {
        "id": _new_item_id(seq),
        "source": str(source or "draft"),
        "supplier": sup or "",
        "supplier_id": sid,
        "group": group,
        "exclude_reason": reason,
        "goods_name": goods,
        "order_id": oid,
        "ordersn_tail": str(order.get("ordersn") or "")[-4:],
        "uid": str(order.get("uid") or ""),
        "total_price": str(order.get("total_price") or ""),
        "pay_time": pay,
        "order_status": str(order.get("status") or ""),
        "has_back_money": str(order.get("has_back_money") or ""),
        "docking_id": sid,
        "is_old": is_old,
        "complaint_id": cid,
        "complaint_status": cst,
        "aftersale_type": af,
        "card_id": int(card_id or 0),
        "mask": mask or "",
        "has_code": bool(card_id and mask and mask != "（解密失败）"),
        "upstream_status": "pending",
        "upstream_note": "",
        "upstream_marked_at": 0,
        "mall_status": "unknown",
        "mall_reason": "",
        "mall_raw": {},
        "last_checked_at": 0,
        "added_at": ts,
    }


def _preserve_marks(new_items, old_doc):
    """同批次重导入/重生成时保留已有条目的 id、标记、备注、核对结果。"""
    if not isinstance(old_doc, dict):
        return new_items
    old = {}
    for it in (old_doc.get("items") or []):
        try:
            old[(int(it.get("order_id") or 0), int(it.get("card_id") or 0))] = it
        except Exception:
            continue
    keep = ("upstream_status", "upstream_note", "upstream_marked_at",
            "mall_status", "mall_reason", "mall_raw", "last_checked_at",
            "aftersale_type", "added_at")
    for it in new_items:
        k = (int(it.get("order_id") or 0), int(it.get("card_id") or 0))
        prev = old.get(k)
        if not prev:
            continue
        for f in keep:
            if f in prev and prev.get(f) not in (None, ""):
                if f in ("mall_status", "mall_raw", "mall_reason", "last_checked_at") and not prev.get("last_checked_at"):
                    continue
                it[f] = prev[f]
        pid = str(prev.get("id") or "")
        if pid.startswith("u"):
            it["id"] = pid
    return new_items


def _merge_old_items(old_items, new_items, drop_generated=False):
    """合并旧条目：默认全部保留（导入另一上游时不能覆盖前一批）；
    drop_generated=True 时丢掉旧的自动生成条目（重新生成建议草稿）。"""
    seen = set()
    out = []
    for it in new_items:
        k = (int(it.get("order_id") or 0), int(it.get("card_id") or 0))
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    for it in (old_items or []):
        if not isinstance(it, dict):
            continue
        if drop_generated and str(it.get("source") or "") == "generated":
            continue
        k = (int(it.get("order_id") or 0), int(it.get("card_id") or 0))
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def _dedupe_ids(items):
    seen, out = set(), []
    for it in items:
        k = (int(it.get("order_id") or 0), int(it.get("card_id") or 0))
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def _next_seq(old_doc):
    m = 0
    for it in ((old_doc or {}).get("items") or []):
        mt = re.match(r"^u(\d+)$", str(it.get("id") or ""))
        if mt:
            m = max(m, int(mt.group(1)))
    return m + 1


# ------------------------------------------------------------------ 草稿接收

def _match_orders_for(supplier, product, now, limit=120):
    """候选订单：同上游 + 同产品名 + 近 30 天（含 pay_time=0）。只读。"""
    sid = SUPPLIER_IDS.get(supplier, "")
    goods = _esc(product)
    since = int(_now(now) - 30 * 86400)
    sql = ("select %s from xinmeng_order where delete_time=0 and goods_name='%s' "
           % (_ORDER_COLS, goods))
    if sid:
        sql += "and (docking_id=%d or docking_id is null) " % int(sid)
    sql += "and (pay_time>=%d or pay_time=0) order by id desc limit %d" % (since, limit)
    out = [_row_order(r) for r in _q(sql)]
    if not out and sid:
        sql2 = ("select %s from xinmeng_order where delete_time=0 and goods_name='%s' "
                "and (pay_time>=%d or pay_time=0) order by id desc limit %d"
                % (_ORDER_COLS, goods, since, limit))
        out = [_row_order(r) for r in _q(sql2)]
    return [o for o in out if o.get("id", 0) > 0]


def import_draft(text, day=None, now=None, by="", fetch_codes_fn=None):
    """接收纯文本草稿：解析 → 服务端只读匹配订单/卡密 → 存档（不落明文）。"""
    ts = _now(now)
    day = str(day if day is not None else day_str(ts))
    if not DAY_RE.match(day):
        return {"ok": False, "detail": "日期格式应为 YYYY-MM-DD", "errors": ["日期格式应为 YYYY-MM-DD"]}
    pr = parse_draft(text)
    if not pr.get("ok"):
        return {"ok": False, "detail": "草稿格式未通过校验", "errors": pr.get("errors") or []}
    parsed = pr["items"]
    prior = _prior_seen(day)
    old = load_batch(day)
    old = old if isinstance(old, dict) else {}
    # 按 (supplier, product) 分组匹配
    groups = {}
    for it in parsed:
        groups.setdefault((it["supplier"], it["product"]), []).append(it)
    matched = []
    errors = []
    for (sup, product), rows in groups.items():
        cands = _match_orders_for(sup, product, ts)
        cand_ids = [o["id"] for o in cands]
        plains = {}
        try:
            got = (fetch_codes_fn(cand_ids) if callable(fetch_codes_fn) else reveal_codes(cand_ids)) or {}
        except Exception:
            got = {}
        for oid in cand_ids:
            for c in (got.get(oid) or got.get(str(oid)) or []):
                try:
                    cid = int(c.get("card_id") or 0)
                    plain = str(c.get("plain") or "").strip()
                except Exception:
                    continue
                if cid > 0 and plain:
                    plains.setdefault(plain, []).append((oid, cid))
        used = set()
        for idx, it in enumerate(rows, 1):
            code = it["code"]
            hits = [(oid, cid) for (oid, cid) in plains.get(code, [])]
            pick = None
            for (oid, cid) in hits:
                if (oid, cid) not in used:
                    pick = (oid, cid)
                    break
            if not pick:
                errors.append("产品「%s」第 %d 个激活码找不到对应订单/发货记录（请确认商品名、上游或该码是否已发过）"
                              % (product, idx))
                continue
            if pick[0] in prior:
                errors.append("产品「%s」第 %d 个激活码已发过（%s 批次），已阻止重复入清单"
                              % (product, idx, prior[pick[0]]))
                continue
            o = next((x for x in cands if x["id"] == pick[0]), None)
            if not o:
                errors.append("产品「%s」第 %d 个激活码匹配订单失败" % (product, idx))
                continue
            used.add(pick)
            matched.append((o, pick[1], mask_code(code)))
        if not cands and rows:
            # 候选为空时上面已逐条报找不到，这里不重复
            pass
    if errors:
        return {"ok": False, "detail": "有激活码未能匹配到订单，整批未保存（不静默丢码）",
                "errors": errors}
    seq = _next_seq(old)
    new_items = []
    for (o, cid, mask) in matched:
        new_items.append(_build_item(o, cid, mask, ts, day, seq, source="draft"))
        seq += 1
    new_items = _dedupe_ids(_preserve_marks(new_items, old))
    old_items = list(old.get("items") or []) if isinstance(old, dict) else []
    merged = _merge_old_items(old_items, new_items)
    doc = _doc_shell(day, ts, "draft", by, old)
    doc["items"] = merged
    doc["excluded"] = list(old.get("excluded") or [])
    save_batch(day, doc)
    _audit2("import", by=by, day=day, count=len(new_items))
    return {"ok": True, "day": day, "count": len(new_items), "total": len(merged),
            "detail": "已导入并匹配 %d 条（本批共 %d 条，草稿原文未保存）" % (len(new_items), len(merged))}


def _doc_shell(day, ts, source, by, old=None):
    old = old if isinstance(old, dict) else {}
    return {
        "date": day,
        "batch_at": batch_ts(day),
        "source": source,
        "status": "draft",   # 任何导入/重新生成都会回到草稿态，必须重新确认才允许复制
        "created_at": old.get("created_at") or ts,
        "created_by": old.get("created_by") or str(by or ""),
        "confirmed_at": 0,
        "confirmed_by": "",
        "checked_at": old.get("checked_at") or 0,
        "items": [],
        "excluded": [],
        "updated_at": ts,
    }


def _prior_seen(day):
    """之前批次已发过的订单（日期 < day 且曾进入常规上游清单 group=normal 的条目）。

    老单（old）与渠道待确认（pending_channel）并未真正发过上游，不阻止后续批次再次
    出现在对应分区等店主拍板；已终止（rejected）仍算已处理，避免反复冒出来。
    """
    seen = {}
    for d in list_days():
        if d >= day:
            continue
        doc = load_batch(d) or {}
        for it in (doc.get("items") or []):
            if it.get("group") != "normal":
                continue
            try:
                seen[int(it.get("order_id") or 0)] = d
            except Exception:
                continue
    return seen


def generate_draft(day=None, now=None, by=""):
    """只读生成建议草稿：未结投诉（status 1/2）→ 订单 → 排除/老单/渠道分组 → 卡密脱敏。"""
    ts = _now(now)
    day = str(day or day_str(ts))
    old = load_batch(day)
    seq = _next_seq(old)
    prior = _prior_seen(day)
    rows = _q("select id,uid,goods_name,order_id,ordersn,status,type_id,create_time,subject "
              "from xinmeng_complain where delete_time=0 and status in (1,2) "
              "order by id asc limit 200")
    items, excluded = [], []
    seen_orders = set()
    for r in rows:
        r = list(r) + [""] * 9
        try:
            cpl_id = int(str(r[0]).strip() or 0)
        except Exception:
            cpl_id = 0
        try:
            oid = int(str(r[3]).strip() or 0)
        except Exception:
            oid = 0
        sn = str(r[4] or "").strip()
        o = None
        if oid > 0:
            o = _orders_by_ids([oid]).get(oid)
        if o is None and sn:
            o = _order_by_sn(sn)
        cpl = {"id": cpl_id, "status": str(r[5] or "").strip() or "0",
               "subject": str(r[8] or "").strip()}
        if o is None:
            excluded.append({"complaint_id": cpl_id, "order_id": oid, "goods_name": str(r[2] or ""),
                             "reason": "投诉未关联到商城订单"})
            continue
        oid = o["id"]
        if oid in seen_orders:
            continue
        seen_orders.add(oid)
        goods = str(o.get("goods_name") or "").strip()
        sid = str(o.get("docking_id") or "").strip()
        # 已退款/已取消/未支付 → 排除
        try:
            hb = float(str(o.get("has_back_money") or "0").replace(",", "") or 0)
        except Exception:
            hb = 0.0
        st = str(o.get("status") or "").strip()
        if st == "5" or hb > 0:
            excluded.append({"complaint_id": cpl_id, "order_id": oid, "goods_name": goods,
                             "reason": "商城已退款（status=%s, has_back_money=%.2f）" % (st, hb)})
            continue
        if st == "4":
            excluded.append({"complaint_id": cpl_id, "order_id": oid, "goods_name": goods,
                             "reason": "订单已取消交易（status=4）"})
            continue
        if st not in ("1", "3"):
            excluded.append({"complaint_id": cpl_id, "order_id": oid, "goods_name": goods,
                             "reason": "订单状态非交易成功（status=%s）" % st})
            continue
        if _no_refund_goods(goods):
            excluded.append({"complaint_id": cpl_id, "order_id": oid, "goods_name": goods,
                             "reason": "不退不换商品（天卡/活动码/周卡等）"})
            continue
        if sid == "0":
            excluded.append({"complaint_id": cpl_id, "order_id": oid, "goods_name": goods,
                             "reason": "自营定制（docking_id=0）"})
            continue
        if _non_upstream(goods, str(r[8] or "")):
            excluded.append({"complaint_id": cpl_id, "order_id": oid, "goods_name": goods,
                             "reason": "TF 下载链接/弹窗验证类不属于上游清单事项"})
            continue
        if oid in prior:
            excluded.append({"complaint_id": cpl_id, "order_id": oid, "goods_name": goods,
                             "reason": "已发过（%s 批次）" % prior[oid]})
            continue
        # 渠道不明：保留在 items 的 pending_channel 组（页面单列待确认）
        cards = _cards(oid)
        if not cards:
            excluded.append({"complaint_id": cpl_id, "order_id": oid, "goods_name": goods,
                             "reason": "无发货卡密记录"})
            continue
        for c in cards:
            plain = str(c.get("plain") or "").strip()
            mask = mask_code(plain) if plain else "（解密失败）"
            it = _build_item(o, c["card_id"], mask, ts, day, seq, complaint=cpl, source="generated")
            if not plain:
                it["has_code"] = False
            seq += 1
            items.append(it)
    items = _dedupe_ids(_preserve_marks(items, old))
    old_items = list((old or {}).get("items") or []) if isinstance(old, dict) else []
    # 旧的自动生成条目被替换时，之前被移入排除区的生成条目仍留档到排除列表，便于回看
    for it in old_items:
        if isinstance(it, dict) and str(it.get("source") or "") == "generated" \
                and it.get("group") == "excluded":
            excluded.append({"complaint_id": it.get("complaint_id") or 0,
                             "order_id": it.get("order_id") or 0,
                             "goods_name": it.get("goods_name") or "",
                             "reason": it.get("exclude_reason") or "已排除"})
    merged = _merge_old_items(old_items, items, drop_generated=True)
    doc = _doc_shell(day, ts, "generated", by, old)
    doc["items"] = merged
    old_ex = list((old or {}).get("excluded") or []) if isinstance(old, dict) else []
    seen_ex, all_ex = set(), []
    for ex in old_ex + excluded:
        if not isinstance(ex, dict):
            continue
        k = (ex.get("complaint_id"), ex.get("order_id"), ex.get("reason"))
        if k in seen_ex:
            continue
        seen_ex.add(k)
        all_ex.append(ex)
    doc["excluded"] = all_ex
    save_batch(day, doc)
    _audit2("generate", by=by, day=day, count=len(items), excluded=len(all_ex))
    return {"ok": True, "day": day, "count": len(items), "total": len(merged),
            "excluded": len(all_ex),
            "detail": "已只读生成建议 %d 条（本批共 %d 条，排除 %d 条，需人工核对后确认）"
                      % (len(items), len(merged), len(all_ex))}


def _pre_send_filter(doc, ts, fetch_order_fn=None):
    """发出前回读：剔除已退款/已结单的待处理项、同批重复项。绝不写商城。"""
    items = list(doc.get("items") or [])
    seen, kept, moved = set(), [], 0
    for it in items:
        if not isinstance(it, dict):
            continue
        k = (int(it.get("order_id") or 0), int(it.get("card_id") or 0))
        if k in seen:
            moved += 1
            continue
        seen.add(k)
        group = str(it.get("group") or "normal")
        us = str(it.get("upstream_status") or "pending")
        if group in ("normal", "old", "pending_channel") and us == "pending":
            new_it = check_item(it, now=ts, fetch_order_fn=fetch_order_fn)
            raw_st = str((new_it.get("mall_raw") or {}).get("status") or "").strip()
            if new_it.get("mall_status") == "refunded_to_balance":
                new_it["group"] = "excluded"
                new_it["exclude_reason"] = "发出前回读：商城已退款到余额，无需再报上游"
                moved += 1
            elif raw_st == "4":
                new_it["group"] = "excluded"
                new_it["exclude_reason"] = "发出前回读：订单已取消/结单（status=4）"
                moved += 1
            it = new_it
        kept.append(it)
    doc["items"] = kept
    return doc, moved


def confirm_batch(day, by="", now=None, fetch_order_fn=None):
    ts = _now(now)
    doc = load_batch(day)
    if not doc:
        return {"ok": False, "detail": "当日还没有批次，请先导入或生成草稿"}
    items = doc.get("items") or []
    if not items:
        return {"ok": False, "detail": "没有可确认的条目（今晚无新增上游售后）"}
    doc, moved = _pre_send_filter(doc, ts, fetch_order_fn=fetch_order_fn)
    doc["status"] = "confirmed"
    doc["confirmed_at"] = ts
    doc["confirmed_by"] = str(by or "")[:40]
    doc["checked_at"] = doc.get("checked_at") or ts
    save_batch(day, doc)
    normal = sum(1 for it in (doc.get("items") or [])
                 if it.get("group") == "normal" and str(it.get("upstream_status") or "pending") != "rejected")
    _audit2("confirm", by=by, day=day, count=normal, moved=moved)
    detail = "已确认本批清单（可发上游 %d 条）" % normal
    if normal == 0:
        detail = "发出前回读后没有可发上游的条目（今晚无新增上游售后）"
    if moved:
        detail += "，发出前回读剔除/去重 %d 条" % moved
    return {"ok": True, "day": day, "count": normal, "moved": moved, "detail": detail}


# ------------------------------------------------------------------ 只读核对

def _dec(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    if not s:
        return 0.0
    try:
        return float(s)
    except Exception:
        return None


def judge_mall(order, item=None):
    """判定商城同步结果（纯函数）。返回 (state, reason)。"""
    item = item or {}
    if not order or not isinstance(order, dict):
        return "abnormal", "订单查询失败/订单不存在"
    st = str(order.get("status") if order.get("status") is not None else "").strip()
    hb = _dec(order.get("has_back_money"))
    total = _dec(order.get("total_price"))
    if total is None:
        total = _dec(item.get("total_price"))
    if hb is None:
        return "abnormal", "退款金额字段非法（has_back_money=%s）" % str(order.get("has_back_money"))[:20]
    af = str(item.get("aftersale_type") or "refund")
    if st == "5":
        if hb <= 0:
            base, why = "abnormal", "已退款状态但退款金额为 0"
        elif total is not None and total > 0 and abs(hb - total) > 0.005:
            base, why = "abnormal", "退款金额与实付不一致（%.2f≠%.2f）" % (hb, total)
        else:
            base, why = "refunded_to_balance", "已退款到余额（%.2f）" % hb
    elif st == "3":
        if hb > 0:
            base, why = "abnormal", "交易成功但有退款金额（%.2f）" % hb
        else:
            base, why = "not_refunded", "交易成功，未退款到余额"
    elif st == "4":
        base, why = "abnormal", "订单已取消交易（status=4）"
    elif st == "":
        base, why = "abnormal", "订单状态为空"
    else:
        base, why = "abnormal", "订单状态异常（status=%s）" % st[:10]
    if af == "swap" and base in ("not_refunded", "refunded_to_balance"):
        return "na", "换码类无需退款（订单参考：%s）" % ("已退款" if base == "refunded_to_balance" else "交易成功未退款")
    return base, why


def check_item(item, now=None, fetch_order_fn=None):
    """核对单条（只读）。返回更新后的 item 副本。"""
    ts = _now(now)
    fn = fetch_order_fn or fetch_order
    it = dict(item)
    oid = int(it.get("order_id") or 0)
    order, err = None, ""
    try:
        if oid > 0:
            if fn is fetch_order:
                ok, order, err = fn(oid)
            else:
                ok, order, err = fn(oid)
            if not ok:
                order = None
        else:
            err = "缺少订单 ID"
    except Exception as e:
        order, err = None, "查询异常：%s" % str(e)[:60]
    base_state, reason = judge_mall(order, it)
    if order is None and err:
        reason = err
    af = str(it.get("aftersale_type") or "refund")
    mall_state = base_state
    if af == "swap" and base_state in ("not_refunded", "refunded_to_balance"):
        mall_state = "na"
    it["mall_status"] = mall_state
    it["mall_reason"] = reason[:160]
    if order:
        it["mall_raw"] = {
            "status": str(order.get("status") if order.get("status") is not None else "")[:10],
            "status_text": str(order.get("status_text") or "")[:30],
            "has_back_money": str(order.get("has_back_money") if order.get("has_back_money") is not None else "")[:20],
            "total_price": str(order.get("total_price") or it.get("total_price") or "")[:20],
            "recharge_hints": str(order.get("recharge_hints") or "")[:200],
            "update_time": str(order.get("update_time") or "")[:30],
            "pay_time": order.get("pay_time") or it.get("pay_time") or 0,
            "finish_time": order.get("finish_time") or 0,
            "docking_id": str(order.get("docking_id") if order.get("docking_id") is not None else it.get("docking_id") or "")[:10],
            "ordersn_tail": str(order.get("ordersn") or it.get("ordersn_tail") or "")[-4:],
            "order_goods_name": str(order.get("goods_name") or "")[:80],
        }
    else:
        it["mall_raw"] = {"status": "", "has_back_money": "", "recharge_hints": "",
                          "update_time": "", "error": reason[:120]}
    it["last_checked_at"] = ts
    return it


def check_batch(day=None, now=None, force=False, fetch_order_fn=None, by=""):
    """只读核对整批（同批次 60 秒冷却，force 跳过冷却）。"""
    ts = _now(now)
    day = str(day or day_str(ts))
    doc = load_batch(day)
    if not doc:
        return {"ok": False, "detail": "当日还没有批次", "day": day}
    last = float(doc.get("check_started_at") or 0)
    if not force and last and ts - last < CHECK_COOLDOWN:
        return {"ok": False, "cooldown": True, "day": day,
                "detail": "刚核对过，%d 秒后可再刷新" % int(CHECK_COOLDOWN - (ts - last))}
    doc["check_started_at"] = ts
    items = doc.get("items") or []
    counts = {}
    for i, it in enumerate(items):
        new_it = check_item(it, now=ts, fetch_order_fn=fetch_order_fn)
        items[i] = new_it
        st = new_it.get("mall_status") or "unknown"
        counts[st] = counts.get(st, 0) + 1
    doc["items"] = items
    doc["checked_at"] = ts
    save_batch(day, doc)
    return {"ok": True, "day": day, "checked": len(items), "at": _local_ts(ts),
            "counts": counts, "detail": "已只读核对 %d 条（%s）" % (len(items), _local_ts(ts))}


# ------------------------------------------------------------------ 人工标记

def mark_item(day, item_id, upstream_status=None, note=None, aftersale_type=None, by="", now=None):
    ts = _now(now)
    doc = load_batch(day)
    if not doc:
        return {"ok": False, "detail": "当日还没有批次"}
    item_id = str(item_id or "")
    hit = None
    for it in (doc.get("items") or []):
        if str(it.get("id")) == item_id:
            hit = it
            break
    if hit is None:
        return {"ok": False, "detail": "找不到该条激活码记录"}
    changed = []
    if upstream_status is not None and str(upstream_status) != "":
        us = str(upstream_status).strip()
        if us not in UPSTREAM_STATES:
            return {"ok": False, "detail": "上游处理结果取值非法"}
        new_note = (str(note).strip() if note is not None else str(hit.get("upstream_note") or "").strip())
        if us == "rejected" and not new_note:
            return {"ok": False, "detail": "标记「上游不受理/已终止」需要填写原因/备注"}
        if us != str(hit.get("upstream_status") or "pending"):
            hit["upstream_status"] = us
            if us == "pending":
                hit["upstream_marked_at"] = 0
            else:
                hit["upstream_marked_at"] = ts
            changed.append("status=" + us)
    if note is not None:
        n = str(note).strip()[:300]
        if n != str(hit.get("upstream_note") or ""):
            hit["upstream_note"] = n
            changed.append("note")
    if aftersale_type is not None and str(aftersale_type) != "":
        af = str(aftersale_type).strip()
        if af not in AF_TYPES:
            return {"ok": False, "detail": "售后类型取值非法"}
        if af != str(hit.get("aftersale_type") or "refund"):
            hit["aftersale_type"] = af
            changed.append("type=" + af)
            # 类型变化后商城判定口径变化：按已存原始数据重算（没有数据则清空重核）
            raw = hit.get("mall_raw") or {}
            if raw.get("status") is not None and raw.get("status") != "":
                base, why = judge_mall({
                    "status": raw.get("status"), "has_back_money": raw.get("has_back_money"),
                    "total_price": raw.get("total_price") or hit.get("total_price")}, hit)
                hit["mall_status"] = base
                hit["mall_reason"] = why
    if not changed:
        return {"ok": True, "detail": "没有变化", "item": _item_view(hit, ts, batch_ts(day))}
    doc["updated_at"] = ts
    save_batch(day, doc)
    _audit2("mark", by=by, day=day, item=item_id, order_id=hit.get("order_id"),
            changes=",".join(changed)[:80])
    return {"ok": True, "detail": "已保存", "item": _item_view(hit, ts, batch_ts(day))}


def exclude_item(day, item_id, reason="", by="", now=None):
    ts = _now(now)
    doc = load_batch(day)
    if not doc:
        return {"ok": False, "detail": "当日还没有批次"}
    item_id = str(item_id or "")
    hit = None
    for it in (doc.get("items") or []):
        if str(it.get("id")) == item_id:
            hit = it
            break
    if hit is None:
        return {"ok": False, "detail": "找不到该条激活码记录"}
    hit["group"] = "excluded"
    hit["exclude_reason"] = str(reason or "手动排除（不进清单）").strip()[:120]
    hit["group_changed_by"] = str(by or "")[:40]
    hit["group_changed_at"] = ts
    save_batch(day, doc)
    _audit2("exclude", by=by, day=day, item=item_id, order_id=hit.get("order_id"))
    return {"ok": True, "detail": "已移入排除项（不会出现在复制内容里）",
            "item": _item_view(hit, ts, batch_ts(day))}


# ------------------------------------------------------------------ 视图 / 超时判定

def _item_view(it, now, bts):
    ts = _now(now)
    us = str(it.get("upstream_status") or "pending")
    ms = str(it.get("mall_status") or "unknown")
    af = str(it.get("aftersale_type") or "refund")
    group = str(it.get("group") or "normal")
    pay = int(it.get("pay_time") or 0)
    baseline = float(bts or ts)
    age_h = round(max(0.0, (baseline - pay) / HOUR), 1) if pay > 0 else None
    level, label, hint, waited_h = "mute", "", "", None

    def _since(ts0):
        try:
            ts0 = float(ts0 or 0)
            if ts0 <= 0:
                return 0.0
            return max(0.0, (ts - ts0) / HOUR)
        except Exception:
            return 0.0

    if group == "old":
        level, label, hint = "mute", "超 7 天老单", "超 7 天老单，不进常规清单，待店主拍板"
    elif group == "pending_channel":
        level, label, hint = "mute", "渠道待确认", str(it.get("exclude_reason") or "渠道待确认，不猜渠道")
    elif group == "excluded":
        level, label, hint = "mute", "已排除", str(it.get("exclude_reason") or "不进清单")
    elif ms == "abnormal":
        level, label, hint = "dn", "商城状态异常", str(it.get("mall_reason") or "状态异常")
    elif us == "replaced":
        level, label, hint = "ok", "换码完成", "新码已交付客户"
    elif us == "rejected":
        level, label, hint = "mute", "已终止", str(it.get("upstream_note") or "上游不受理/已终止")
    elif us == "refunded":
        if ms == "refunded_to_balance":
            level, label, hint = "ok", "已退款·已同步", str(it.get("mall_reason") or "商城已退款到余额")
        else:
            w = _since(it.get("upstream_marked_at"))
            waited_h = round(w, 1)
            if w >= 24:
                level, label, hint = "dn", "同步超时", "上游已退款超 24 小时，商城仍未同步，建议报店长核对（不自行退款）"
            elif w >= 2:
                level, label, hint = "wn", "待同步", "上游已退款，商城待同步（已 %.1f 小时）" % w
            else:
                level, label, hint = "", "已退款·待同步", "上游已退款，等待商城自动同步"
    elif us == "code_returned":
        w = _since(it.get("upstream_marked_at"))
        waited_h = round(w, 1)
        if w >= 24:
            level, label, hint = "dn", "交付超时", "上游已回码超 24 小时仍未交付客户"
        elif w >= 2:
            level, label, hint = "wn", "待交付", "上游已回码，待交付客户（已 %.1f 小时）" % w
        else:
            level, label, hint = "", "已回码·待交付", "新码待交付客户"
    else:  # pending
        if ms == "refunded_to_balance":
            level, label, hint = "ok", "商城已退款到余额", "商城已自动同步退款（%s）" % (it.get("mall_reason") or "")
        else:
            w = _since(it.get("upstream_marked_at") or it.get("added_at") or bts)
            waited_h = round(w, 1)
            if w >= 48:
                level, label, hint = "dn", "上游超时未回", "已等待 %.0f 小时（≥48h），建议报店长催上游" % w
            elif w >= 24:
                level, label, hint = "wn", "待上游回复", "已等待 %.0f 小时（≥24h）" % w
            else:
                level, label, hint = "", "待处理", "等待上游处理结果"
    v = dict(it)
    v.pop("uid", None)       # 页面不展示客户 uid，避免外泄
    v.pop("user_id", None)
    v.update({
        "upstream_cn": UPSTREAM_CN.get(us, us),
        "aftersale_cn": AF_TYPE_CN.get(af, af),
        "mall_cn": MALL_CN.get(ms, ms),
        "supplier_cn": SUPPLIERS.get(str(it.get("supplier_id") or ""), it.get("supplier") or "待确认渠道"),
        "pay_at": _local_ts(pay) if pay > 0 else "",
        "age_h": age_h,
        "checked_at": _local_ts(it.get("last_checked_at")) if it.get("last_checked_at") else "",
        "marked_at": _local_ts(it.get("upstream_marked_at")) if it.get("upstream_marked_at") else "",
        "state": {"level": level, "label": label, "hint": hint, "waited_h": waited_h},
        "has_code": bool(it.get("has_code")),
    })
    v.pop("mall_raw", None)  # 原始字段走 batch_view 的 raw 子集（不含任何明文）
    rr = it.get("mall_raw") or {}
    v["mall_raw_view"] = {k: rr.get(k) for k in
                          ("status", "status_text", "has_back_money", "total_price",
                           "recharge_hints", "update_time", "error") if k in rr}
    return v


def _clean_item(it):
    """对外视图前剔除可能残留的敏感键（双保险）。"""
    if not isinstance(it, dict):
        return {}
    out = dict(it)
    for k in ("plain", "code", "card_password", "password"):
        out.pop(k, None)
    return out


def batch_view(day=None, now=None, with_plain=False, fetch_codes_fn=None, by=""):
    """批次视图。

    with_plain=True（路由 GET /api/upstream/view 使用，已过登录校验）：
    服务端按 order_id 现取明文放进 plain 字段（响应 no-store），不写任何存储；
    审计只记条数不记明文。with_plain=False 时条目里没有 plain 字段（供测试/内部用）。
    """
    ts = _now(now)
    day = str(day or "").strip() or day_str(ts)
    if not DAY_RE.match(day):
        return {"ok": False, "detail": "日期格式应为 YYYY-MM-DD"}
    doc = load_batch(day)
    days = list_days()
    if day not in days:
        days = sorted(set(days + [day]), reverse=True)
    out = {
        "ok": True, "day": day, "days": days[:60], "exists": bool(doc),
        "notice": "今晚无新增上游售后",
        "states": [{"v": k, "t": UPSTREAM_CN[k]} for k in UPSTREAM_STATES],
        "af_types": [{"v": k, "t": AF_TYPE_CN[k]} for k in AF_TYPES],
        "groups": [], "counts": {}, "status": "", "source": "", "batch_at": "", "checked_at": "",
        "confirmed_at": "", "confirmed_by": "", "reminder": None, "stale": True,
        "unlocked": bool(with_plain), "locked": not bool(with_plain),
        "thresholds": {"pending_warn_h": 24, "pending_red_h": 48, "sync_warn_h": 2,
                       "sync_red_h": 24, "old_days": 7},
    }
    if not doc:
        return out
    bts = float(doc.get("batch_at") or batch_ts(day))
    items = [_item_view(_clean_item(it), ts, bts) for it in (doc.get("items") or [])]
    if with_plain and items:
        oids = []
        for it in items:
            oid = int(it.get("order_id") or 0)
            if oid > 0 and oid not in oids:
                oids.append(oid)
        pm = _plain_map(oids, fetch_codes_fn=fetch_codes_fn)
        got_n = 0
        for it in items:
            oid = int(it.get("order_id") or 0)
            cid = int(it.get("card_id") or 0)
            pl = ((pm.get(oid) or {}).get(cid) or "") if oid > 0 and cid > 0 else ""
            it["plain"] = pl
            it["has_plain"] = bool(pl)
            if pl:
                got_n += 1
        try:
            _audit2("view_plain", by=by, day=day, count=got_n)
        except Exception:
            pass
    ex_items = []
    for ex in (doc.get("excluded") or []):
        if not isinstance(ex, dict):
            continue
        ex_items.append({
            "id": "x%d" % int(ex.get("order_id") or 0),
            "goods_name": str(ex.get("goods_name") or ""),
            "order_id": ex.get("order_id") or 0,
            "complaint_id": ex.get("complaint_id") or 0,
            "exclude_reason": str(ex.get("reason") or ""),
            "is_excluded_row": True,
        })
    # 分组：正常按上游；其余按类别
    by_sup = {name: [] for name in SUPPLIER_ORDER}
    other_normal = []
    pending_ch, old, excluded = [], [], []
    for it in items:
        g = it.get("group")
        if g == "normal":
            sup = SUPPLIERS.get(str(it.get("supplier_id") or ""))
            if sup in by_sup:
                by_sup[sup].append(it)
            else:
                pending_ch.append(it)
        elif g == "old":
            old.append(it)
        elif g == "pending_channel":
            pending_ch.append(it)
        else:
            excluded.append(it)
        _ = other_normal
    groups = []
    normal_total = 0
    sup_counts = {}
    for name in SUPPLIER_ORDER:
        lst = by_sup[name]
        sup_counts[name] = len(lst)
        normal_total += len(lst)
        if lst:
            groups.append({"key": name, "kind": "supplier", "title": name,
                           "sid": SUPPLIER_IDS[name], "items": lst, "count": len(lst),
                           "copyable": True})
    if pending_ch:
        groups.append({"key": "pending_channel", "kind": "pending_channel",
                       "title": "待店主确认渠道（不归入上游清单）", "items": pending_ch,
                       "count": len(pending_ch), "copyable": False})
    if old:
        groups.append({"key": "old", "kind": "old",
                       "title": "超 7 天老单（仅留店主拍板，不进常规清单）", "items": old,
                       "count": len(old), "copyable": False})
    if excluded or ex_items:
        groups.append({"key": "excluded", "kind": "excluded",
                       "title": "排除项（不进清单）", "items": excluded, "excluded_rows": ex_items,
                       "count": len(excluded) + len(ex_items), "copyable": False})
    out.update({
        "exists": True,
        "status": str(doc.get("status") or "draft"),
        "source": str(doc.get("source") or ""),
        "batch_at": _local_ts(bts),
        "created_at": _local_ts(doc.get("created_at")),
        "updated_at": _local_ts(doc.get("updated_at")),
        "confirmed_at": _local_ts(doc.get("confirmed_at")) if doc.get("confirmed_at") else "",
        "confirmed_by": str(doc.get("confirmed_by") or ""),
        "checked_at": _local_ts(doc.get("checked_at")) if doc.get("checked_at") else "",
        "groups": groups,
        "counts": {"total": normal_total, "by_supplier": sup_counts,
                   "old": len(old), "pending_channel": len(pending_ch),
                   "excluded": len(excluded) + len(ex_items),
                   "all_items": len(items)},
        "notice": "今晚无新增上游售后" if normal_total == 0 else "",
        "stale": (not doc.get("checked_at")) or (ts - float(doc.get("checked_at") or 0) > CHECK_COOLDOWN),
        "reminder": (_read_json(os.path.join(DATA_DIR, "reminders.json"), {}) or {}).get("sent", {}).get(day),
    })
    return out


# ------------------------------------------------------------------ 明文读取 / 复制

def _plain_map(order_ids, fetch_codes_fn=None):
    try:
        got = (fetch_codes_fn(order_ids) if callable(fetch_codes_fn) else reveal_codes(order_ids)) or {}
    except Exception:
        got = {}
    out = {}
    for oid in order_ids:
        lst = got.get(oid) or got.get(str(oid)) or []
        m = {}
        for c in lst:
            try:
                cid = int(c.get("card_id") or 0)
                p = str(c.get("plain") or "").strip()
            except Exception:
                continue
            if cid > 0 and p:
                m[cid] = p
        out[oid] = m
    return out


def reveal_item(day, item_id, by="", fetch_codes_fn=None):
    doc = load_batch(day)
    if not doc:
        return {"ok": False, "detail": "当日还没有批次"}
    hit = None
    for it in (doc.get("items") or []):
        if str(it.get("id")) == str(item_id):
            hit = it
            break
    if hit is None:
        return {"ok": False, "detail": "找不到该条激活码记录"}
    oid = int(hit.get("order_id") or 0)
    cid = int(hit.get("card_id") or 0)
    if oid <= 0 or cid <= 0:
        return {"ok": False, "detail": "该条没有可显示的激活码（缺发货记录）"}
    m = _plain_map([oid], fetch_codes_fn=fetch_codes_fn).get(oid) or {}
    plain = m.get(cid) or ""
    if not plain:
        return {"ok": False, "detail": "激活码解密失败，无法显示（请到商城后台核对）"}
    _audit2("reveal", by=by, day=day, item=str(item_id), order_id=oid)
    return {"ok": True, "plain": plain, "mask": mask_code(plain)}


def build_copy_text(day, supplier, by="", fetch_codes_fn=None):
    """按 AGENTS 纯文本格式生成「给该上游」的完整清单（现取明文）。"""
    doc = load_batch(day)
    if not doc:
        return {"ok": False, "detail": "当日还没有批次"}
    if str(doc.get("status") or "") != "confirmed":
        return {"ok": False, "detail": "本批清单尚未确认，请先点「确认本批清单」再复制"}
    sid = SUPPLIER_IDS.get(supplier)
    if not sid:
        return {"ok": False, "detail": "只能复制给 翠花姐姐 或 麦克"}
    rows = [it for it in (doc.get("items") or [])
            if it.get("group") == "normal" and str(it.get("supplier_id")) == sid
            and str(it.get("upstream_status") or "pending") != "rejected"]
    if not rows:
        return {"ok": False, "detail": "今晚无新增上游售后（该上游没有可复制条目）"}
    # 校验每条都有可用卡密
    bad = [it for it in rows if not it.get("has_code") or int(it.get("card_id") or 0) <= 0]
    if bad:
        return {"ok": False, "detail": "有 %d 条激活码缺失或解密失败，已阻止复制（防止漏码）" % len(bad)}
    oids = []
    for it in rows:
        oid = int(it.get("order_id") or 0)
        if oid > 0 and oid not in oids:
            oids.append(oid)
    pm = _plain_map(oids, fetch_codes_fn=fetch_codes_fn)
    # 按产品分组（保持首次出现顺序）
    order_products = []
    by_prod = {}
    for it in rows:
        prod = str(it.get("goods_name") or "商品").strip() or "商品"
        oid = int(it.get("order_id") or 0)
        cid = int(it.get("card_id") or 0)
        plain = (pm.get(oid) or {}).get(cid) or ""
        if not plain:
            return {"ok": False, "detail": "有激活码解密失败，已阻止复制（防止漏码）"}
        if prod not in by_prod:
            by_prod[prod] = []
            order_products.append(prod)
        if plain not in by_prod[prod]:
            by_prod[prod].append(plain)
    blocks = []
    for prod in order_products:
        codes = by_prod[prod]
        blocks.append(prod + "\n" + "\n".join(codes))
    text = supplier + "\n\n" + "\n\n".join(blocks) + "\n"
    _audit2("copy", by=by, day=day, supplier=supplier, count=len(rows))
    return {"ok": True, "supplier": supplier, "count": len(rows), "text": text}


# ------------------------------------------------------------------ 22:00 短提醒

def _reminder_state():
    p = os.path.join(DATA_DIR, "reminders.json")
    d = _read_json(p, {})
    return d if isinstance(d, dict) and isinstance(d.get("sent"), dict) else {"sent": {}}


def _reminder_save(st):
    _write_json(os.path.join(DATA_DIR, "reminders.json"), st)


def _default_link(day):
    try:
        import push_fmt
        u = push_fmt.magic_short("boss", evt="upstream:%s" % day, next="/upstream-list")
        if u:
            return u
        return push_fmt.PANEL_URL
    except Exception:
        return "https://kf.monshop.cn/"


def _default_push(title, body):
    try:
        import sla_engine
        ok, err = sla_engine.push_wechat(title, body, tag="upstream")
        return bool(ok), str(err or "")
    except Exception:
        pass
    try:
        import clawbot_push
        ok = bool(clawbot_push.push(title, body, tag="upstream"))
        return ok, ("" if ok else "clawbot_false")
    except Exception as e:
        return False, str(e)[:80]


def build_reminder(day, doc):
    """生成短提醒 (title, body, summary)。绝不含卡密/工单/客户信息。"""
    link = _default_link(day)
    tip = "直达清单（30 分钟内有效 · 仅限一次 · 请勿转发）：\n%s" % link
    if not doc:
        title = "[上游售后清单] %s · 今晚无新增" % day[5:]
        body = "今晚无新增上游售后。\n%s" % tip
        return title, body, {"exists": False, "total": 0, "by_supplier": {}}
    items = doc.get("items") or []
    by_sup = {}
    for it in items:
        if it.get("group") != "normal":
            continue
        sup = SUPPLIERS.get(str(it.get("supplier_id") or ""), "")
        if sup:
            by_sup[sup] = by_sup.get(sup, 0) + 1
    total = sum(by_sup.values())
    old_n = sum(1 for it in items if it.get("group") == "old")
    pend_n = sum(1 for it in items if it.get("group") == "pending_channel")
    if total == 0:
        title = "[上游售后清单] %s · 今晚无新增" % day[5:]
        body = "今晚无新增上游售后。\n%s" % tip
    else:
        title = "[上游售后清单] %s · 今日 %d 条" % (day[5:], total)
        parts = ["%s %d 条" % (n, by_sup.get(n, 0)) for n in SUPPLIER_ORDER if by_sup.get(n)]
        body = "今日清单 %d 条：%s" % (total, "，".join(parts))
        extra = []
        if old_n:
            extra.append("超 7 天老单 %d 条（待店主拍板）" % old_n)
        if pend_n:
            extra.append("待确认渠道 %d 条" % pend_n)
        if extra:
            body += "\n" + "；".join(extra)
        if str(doc.get("status") or "") != "confirmed":
            body += "\n（本批清单尚未确认，请在页面核对确认后复制给上游）"
        body += "\n" + tip
    return title, body, {"exists": True, "total": total, "by_supplier": by_sup}


def maybe_daily_reminder(now=None, dry_run=False, force=False, push_fn=None, link_fn=None):
    """22:00（本地时间）经 clawbot 给店主发 1 条短提醒；当日成功一次即去重，失败下轮重试。"""
    ts = _now(now)
    day = day_str(ts)
    lt = time.localtime(ts)
    st = _reminder_state()
    cur = st["sent"].get(day) if isinstance(st["sent"].get(day), dict) else {}
    if cur.get("ok") and not force:
        return {"ok": True, "skipped": True, "reason": "今日已发", "at": cur.get("at"), "day": day}
    if not force and lt.tm_hour != REMIND_HOUR:
        # 只在本地 22:00–22:59 窗口发送；成功一次即去重，失败由 10 分钟一轮的 timer 重试
        return {"ok": False, "skipped": True, "reason": "不在 22 点窗口", "day": day}
    doc = load_batch(day)
    # 链接生成允许测试替换
    global _default_link
    old_link = _default_link
    if callable(link_fn):
        _default_link = lambda d: link_fn(d)
    try:
        title, body, summary = build_reminder(day, doc)
    finally:
        if callable(link_fn):
            _default_link = old_link
    if dry_run:
        return {"ok": True, "dry_run": True, "day": day, "title": title, "body": body,
                "summary": summary}
    if callable(push_fn):
        r = push_fn(title, body)
        ok, err = (bool(r[0]), str(r[1] if len(r) > 1 else "")) if isinstance(r, tuple) else (bool(r), "")
    else:
        ok, err = _default_push(title, body)
    rec = {
        "day": day, "at": _local_ts(ts), "ts": ts, "ok": bool(ok),
        "err": "" if ok else str(err or "push_false")[:100],
        "attempts": int(cur.get("attempts") or 0) + 1,
        "count": summary.get("total", 0),
        "by_supplier": summary.get("by_supplier") or {},
        "exists": bool(summary.get("exists")),
        "title": title,
    }
    st["sent"][day] = rec
    # 只保留近 60 天记录
    for d in sorted(st["sent"].keys())[:-60]:
        st["sent"].pop(d, None)
    try:
        _reminder_save(st)
    except Exception:
        pass
    _audit2("remind", by="duty", day=day, ok=bool(ok), count=rec["count"])
    return dict(rec, ok=bool(ok), sent=True)


# ------------------------------------------------------------------ 定时钩子

def tick(now=None, dry_run=False, push_fn=None):
    """由 kefu_duty.py（每 10 分钟 systemd timer）调用：只读核对当日批次 + 22:00 短提醒。"""
    ts = _now(now)
    res = {"checked": None, "reminder": None}
    day = day_str(ts)
    lt = time.localtime(ts)
    doc = load_batch(day)
    # 1) 后台只读核对：当日批次存在、距上次核对 >= 30 分钟（21–23 点外也低频核对）
    try:
        if doc and (ts - float(doc.get("checked_at") or 0) >= NIGHTLY_CHECK_GAP):
            if dry_run:
                res["checked"] = {"ok": True, "dry_run": True, "day": day}
            else:
                res["checked"] = check_batch(day, now=ts, force=True, by="duty-timer")
    except Exception as e:
        res["checked"] = {"ok": False, "error": str(e)[:120]}
    # 2) 22:00 短提醒（只在 22 点窗口触发；当前 10 分钟一轮，最多 6 次重试）
    try:
        if lt.tm_hour == REMIND_HOUR:
            if dry_run:
                r = maybe_daily_reminder(now=ts, dry_run=True)
                if not r.get("skipped"):
                    res["reminder"] = r
            else:
                r = maybe_daily_reminder(now=ts, dry_run=False, push_fn=push_fn)
                if not r.get("skipped"):
                    res["reminder"] = r
    except Exception as e:
        res["reminder"] = {"ok": False, "error": str(e)[:120]}
    return res
