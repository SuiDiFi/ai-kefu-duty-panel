#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v5.9 上游售后清单自测（纯本地、临时目录、全注入；不连商城/数据库/网络）。"""
import io
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import panel_upstream as PU  # noqa: E402

TMP_ROOT = tempfile.mkdtemp(prefix="upstream_test_")
TMP = os.path.join(TMP_ROOT, "upstream")
fails = []
audit_events = []


def ck(name, cond):
    print(("  OK   " if cond else "  FAIL ") + name)
    if not cond:
        fails.append(name)


def loc_ts(y, m, d, hh=0, mm=0, ss=0):
    return time.mktime((y, m, d, hh, mm, ss, 0, 0, -1))


DAY = "2027-01-02"
BTS = PU.batch_ts(DAY)
NOW = BTS - 2 * 3600
HOUR = 3600.0


def reset():
    shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    PU.DATA_DIR = TMP
    PU._REVEAL = None
    PU._FETCH_ORDER = None
    audit_events.clear()
    PU._audit = lambda event, by="", **kw: audit_events.append((event, by, kw))


def read_file(name):
    try:
        with io.open(os.path.join(TMP, name), encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def make_orders(bts):
    def o(oid, goods, dock, total, pay, hb="0.00", st="3"):
        return {"id": oid, "ordersn": "SN2027010%05d" % oid, "uid": "u%d" % oid,
                "goods_name": goods, "total_price": total, "status": st,
                "pay_time": int(pay), "docking_id": dock, "has_back_money": hb}
    return {
        101: o(101, "产品A", "6", "10.00", bts - HOUR),
        102: o(102, "产品A", "6", "10.00", bts - 2 * HOUR),
        103: o(103, "产品B", "6", "20.00", bts - 3 * HOUR),
        104: o(104, "全能分身年卡", "14", "18.00", bts - 4 * HOUR),
        105: o(105, "产品N", "6", "15.00", bts - 5 * HOUR),
    }


CARDS = {101: [(11, "CODE-A1")], 102: [(12, "CODE-A2")],
         103: [(13, "CODE-B1")], 104: [(14, "CODE-M1")],
         105: [(15, "CODE-N1")]}


def reveal_fake(ids):
    out = {}
    for i in ids:
        oid = int(i)
        out[oid] = [{"card_id": cid, "plain": p} for cid, p in CARDS.get(oid, [])]
    return out


ORD = make_orders(BTS)


def match_fake(supplier, product, now, limit=120):
    return [dict(o) for o in ORD.values()
            if o["goods_name"] == product
            and PU.SUPPLIERS.get(str(o["docking_id"])) == supplier]


def install_import_fakes(bts=None):
    global ORD
    ORD = make_orders(bts or BTS)
    PU._match_orders_for = match_fake


DRAFT = ("翠花姐姐\n\n产品A\nCODE-A1\nCODE-A2\n\n产品B\nCODE-B1\n\n"
         "麦克\n\n全能分身年卡\nCODE-M1\n")
ALL_CODES = ["CODE-A1", "CODE-A2", "CODE-B1", "CODE-M1"]


# ------------------------------------------------------------------ 1. 解析
def test_parse():
    print("== 1. 草稿解析 ==")
    pr = PU.parse_draft(DRAFT)
    ck("合法草稿解析通过", pr["ok"] and len(pr["items"]) == 4 and not pr["errors"])
    ck("解析顺序/归属正确",
       [(x["supplier"], x["product"], x["code"]) for x in pr["items"]] ==
       [("翠花姐姐", "产品A", "CODE-A1"), ("翠花姐姐", "产品A", "CODE-A2"),
        ("翠花姐姐", "产品B", "CODE-B1"), ("麦克", "全能分身年卡", "CODE-M1")])
    ck("上游名可带 ID 说明", PU.parse_draft("翠花姐姐（ID 6）\n\n产品A\nCODE-X1\n")["ok"])

    pr2 = PU.parse_draft("翠花姐姐\n\n产品A\n")
    ck("产品没有任何激活码 → 拒绝", not pr2["ok"] and any("没有任何激活码" in e for e in pr2["errors"]))
    pr3 = PU.parse_draft("产品A\nCODE-1\n")
    ck("缺少上游名 → 拒绝", not pr3["ok"] and any("缺少上游名" in e for e in pr3["errors"]))
    pr4 = PU.parse_draft("翠花姐姐\n\n产品A\nCODE A1\n")
    ck("带空格/说明文字的码 → 拒绝且不回显码内容",
       not pr4["ok"] and any("格式不合法" in e for e in pr4["errors"])
       and "CODE A1" not in "\n".join(pr4["errors"]))
    pr5 = PU.parse_draft("麦克\n\n年卡\nDUP-1\nDUP-1\n")
    ck("同批重复码 → 拒绝且不回显码内容",
       not pr5["ok"] and any("重复" in e for e in pr5["errors"])
       and "DUP-1" not in "\n".join(pr5["errors"]))
    pr6 = PU.parse_draft("")
    ck("空草稿 → 拒绝", not pr6["ok"] and pr6["errors"])
    # 不同产品之间未空行：后续行都会被当成同一产品的激活码（导入时匹配不到订单 → 整批拒绝，不静默错归组）
    pr7 = PU.parse_draft("麦克\n\n年卡\nCODE-1\n产品B\nCODE-2\n")
    ck("产品之间未空行 → 按同一产品的激活码解析（后续导入匹配失败会整批拒绝）",
       pr7["ok"] and [(x["product"], x["code"]) for x in pr7["items"]] ==
       [("年卡", "CODE-1"), ("年卡", "产品B"), ("年卡", "CODE-2")])


# ------------------------------------------------------------------ 2. 导入 / 存档 / 视图 / 复制
def test_import_store_view_copy():
    print("== 2. 导入匹配 + 存档不落明文 + 明文视图 + 确认 + 复制 ==")
    reset()
    install_import_fakes()
    r = PU.import_draft(DRAFT, day=DAY, now=NOW, by="tester", fetch_codes_fn=reveal_fake)
    ck("导入匹配成功 4 条", r["ok"] and r["count"] == 4 and r.get("total") == 4)

    raw = read_file(DAY + ".json")
    ck("存档文件存在", len(raw) > 50)
    ck("存档不含任何激活码明文", all(c not in raw for c in ALL_CODES))
    ck("存档不含 plain 字段", '"plain"' not in raw)
    doc = PU.load_batch(DAY)
    ck("条目全部 has_code 且记录 card_id",
       len(doc["items"]) == 4 and all(it["has_code"] and it["card_id"] > 0 for it in doc["items"]))
    ck("条目不含客户 uid 之外的明文残留", all("plain" not in it for it in doc["items"]))
    if os.name != "nt":
        ck("存档目录权限 0700", (os.stat(TMP).st_mode & 0o777) == 0o700)
        ck("存档文件权限 0600", (os.stat(os.path.join(TMP, DAY + ".json")).st_mode & 0o777) == 0o600)
        ck("审计文件权限 0600", (os.stat(os.path.join(TMP, "audit.jsonl")).st_mode & 0o777) == 0o600)

    v = PU.batch_view(DAY, now=NOW)
    items = [it for g in v["groups"] for it in g["items"]]
    ck("只读视图分组：翠花姐姐 3 / 麦克 1",
       v["ok"] and v["exists"] and v["counts"]["total"] == 4
       and v["counts"]["by_supplier"] == {"翠花姐姐": 3, "麦克": 1})
    ck("锁定态视图（内部用）不含 plain 字段", all("plain" not in it for it in items))
    ck("视图不含客户 uid", all("uid" not in it for it in items))

    v2 = PU.batch_view(DAY, now=NOW, with_plain=True, fetch_codes_fn=reveal_fake, by="tester")
    items2 = [it for g in v2["groups"] for it in g["items"]]
    pm = {(it["order_id"], it["card_id"]): it.get("plain") for it in items2}
    ck("登录视图默认直接带明文（不再脱敏，无需点显示）",
       v2["unlocked"] is True and v2["locked"] is False
       and pm[(101, 11)] == "CODE-A1" and pm[(102, 12)] == "CODE-A2"
       and pm[(103, 13)] == "CODE-B1" and pm[(104, 14)] == "CODE-M1")
    ck("视图状态默认未核对/待处理", all(it["mall_status"] == "unknown" and it["upstream_status"] == "pending"
                                for it in items2))
    au = read_file("audit.jsonl")
    ck("审计记录 view_plain 且不含明文", "view_plain" in au and all(c not in au for c in ALL_CODES))

    # 同批重复导入：合并去重，不产生重复条目
    r_dup = PU.import_draft(DRAFT, day=DAY, now=NOW + 30, by="tester", fetch_codes_fn=reveal_fake)
    ck("同批重复导入合并去重", r_dup["ok"] and r_dup["count"] == 4 and r_dup.get("total") == 4
       and len(PU.load_batch(DAY)["items"]) == 4)

    # 未确认禁止复制
    rc0 = PU.build_copy_text(DAY, "翠花姐姐", by="tester", fetch_codes_fn=reveal_fake)
    ck("未确认 → 禁止复制", not rc0["ok"] and "尚未确认" in rc0["detail"])

    # 确认：发出前回读（全部仍是 status=3 hb=0 → 保留）
    def fetch_ok(oid):
        return True, dict(ORD[oid]), ""
    rf = PU.confirm_batch(DAY, by="tester", now=NOW + 60, fetch_order_fn=fetch_ok)
    ck("确认成功（可发上游 4 条 = 翠花姐姐 3 + 麦克 1）", rf["ok"] and rf["count"] == 4 and rf["moved"] == 0)
    ck("确认后状态 confirmed", PU.load_batch(DAY)["status"] == "confirmed")

    r1 = PU.build_copy_text(DAY, "翠花姐姐", by="tester", fetch_codes_fn=reveal_fake)
    exp1 = "翠花姐姐\n\n产品A\nCODE-A1\nCODE-A2\n\n产品B\nCODE-B1\n"
    ck("翠花姐姐复制文本格式完全一致", r1["ok"] and r1["count"] == 3 and r1["text"] == exp1)
    r2 = PU.build_copy_text(DAY, "麦克", by="tester", fetch_codes_fn=reveal_fake)
    ck("麦克复制文本格式完全一致", r2["ok"] and r2["count"] == 1
       and r2["text"] == "麦克\n\n全能分身年卡\nCODE-M1\n")
    txt = r1["text"] + r2["text"]
    ck("纯文本只含上游名/产品名/激活码（无工单号/金额/说明/标记）",
       not any(k in txt for k in ("订单", "尾号", "实付", "申请退款", "【", "#", "待处理")))
    r3 = PU.build_copy_text(DAY, "未知上游", by="tester", fetch_codes_fn=reveal_fake)
    ck("只能复制给两个上游之一", not r3["ok"])

    # 解密失败：视图该条 plain 为空，整段复制被阻止
    saved = CARDS.pop(103)
    try:
        vf = PU.batch_view(DAY, now=NOW, with_plain=True, fetch_codes_fn=reveal_fake, by="tester")
        itf = [it for g in vf["groups"] for it in g["items"] if it["order_id"] == 103][0]
        ck("解密失败：明文为空且 has_plain=False", itf.get("plain") == "" and itf.get("has_plain") is False)
        rb = PU.build_copy_text(DAY, "翠花姐姐", by="tester", fetch_codes_fn=reveal_fake)
        ck("解密失败：禁止整段复制（防漏码）", not rb["ok"] and "阻止复制" in rb["detail"])
    finally:
        CARDS[103] = saved
    rc = PU.build_copy_text(DAY, "翠花姐姐", by="tester", fetch_codes_fn=reveal_fake)
    ck("恢复后可复制", rc["ok"])

    au = read_file("audit.jsonl")
    ck("审计含 copy/confirm 且不含任何明文", "copy" in au and "confirm" in au
       and all(c not in au for c in ALL_CODES))


# ------------------------------------------------------------------ 3. 已发过批次拦截
def test_prior_seen():
    print("== 3. 已发过批次拦截 ==")
    reset()
    day0 = "2027-01-01"
    bts0 = PU.batch_ts(day0)
    install_import_fakes(bts0)
    r0 = PU.import_draft(DRAFT, day=day0, now=bts0 - 2 * 3600, by="tester", fetch_codes_fn=reveal_fake)
    ck("前一日批次导入成功", r0["ok"] and r0["count"] == 4)
    install_import_fakes(BTS)
    r1 = PU.import_draft("翠花姐姐\n\n产品A\nCODE-A1\n", day=DAY, now=NOW, by="tester",
                         fetch_codes_fn=reveal_fake)
    errs = "\n".join(r1.get("errors") or [])
    ck("跨批次已发过的码 → 整批拒绝", not r1["ok"] and "已发过" in errs and day0 in errs)
    ck("已发过错误提示不回显激活码", "CODE-A1" not in errs)
    ck("被拒批次不落盘", PU.load_batch(DAY) is None)
    r2 = PU.import_draft("翠花姐姐\n\n产品N\nCODE-N1\n", day=DAY, now=NOW, by="tester",
                         fetch_codes_fn=reveal_fake)
    ck("未发过的新订单（产品N）正常入当天批次", r2["ok"] and r2["count"] == 1)

    # 前一日只在「超 7 天老单」分区展示（未真正发过上游）的订单，不阻止次日再次进入老单分区
    reset()
    save_doc([mk_item(1, 103, 13, group="old")], day=day0)
    install_import_fakes(BTS)
    ORD[103]["pay_time"] = int(BTS - 8 * 86400)      # 让 103 支付超 7×24h → 落 old 分区
    r3 = PU.import_draft("翠花姐姐\n\n产品B\nCODE-B1\n", day=DAY, now=NOW, by="tester",
                         fetch_codes_fn=reveal_fake)
    ck("前一日仅在老单分区的订单不算已发过，次日可再次入批次（进老单分区）",
       r3["ok"] and r3["count"] == 1 and PU.load_batch(DAY)["items"][0]["group"] == "old")


# ------------------------------------------------------------------ 4. 只读生成建议草稿
def test_generate_draft():
    print("== 4. 只读生成建议草稿（排除/老单/待确认渠道/合并） ==")
    reset()

    def gorder(oid, goods, dock, total="10.00", pay=None, hb="0.00", st="3"):
        return {"id": oid, "ordersn": "GN2027010%05d" % oid, "uid": "g%d" % oid,
                "goods_name": goods, "total_price": total, "status": st,
                "pay_time": int(BTS - HOUR if pay is None else pay),
                "docking_id": dock, "has_back_money": hb}
    g_ord = {
        201: gorder(201, "产品A", "6"),
        202: gorder(202, "魔方定制【40天售后】", "0", "148.00"),
        203: gorder(203, "秒杀15天卡", "14", "5.00"),
        204: gorder(204, "全能分身年卡", "14", "18.00"),
        205: gorder(205, "产品B", None, "9.00"),
        206: gorder(206, "产品C", "6", "12.00", pay=BTS - 8 * 86400),
        207: gorder(207, "产品D", "6", "10.00", hb="10.00", st="5"),
        208: gorder(208, "产品E", "6", "7.00"),
        209: gorder(209, "产品Z", "6", "15.00"),
    }
    g_cards = {201: [(21, "GEN-A1")], 204: [(24, "GEN-M1")], 205: [(25, "GEN-B1")],
               206: [(26, "GEN-C1")], 208: [(28, "GEN-E1")], 209: [(29, "GEN-Z1")]}
    complaints = [
        [1, "g1", "产品A", 201, "SN201", "1", "0", 0, "申请退款"],
        [2, "g2", "魔方定制【40天售后】", 202, "SN202", "2", "0", 0, "不能用"],
        [3, "g3", "秒杀15天卡", 203, "SN203", "1", "0", 0, "退款"],
        [4, "g4", "全能分身年卡", 204, "SN204", "1", "0", 0, "卡密无效"],
        [5, "g5", "产品B", 205, "SN205", "1", "0", 0, "退款"],
        [6, "g6", "产品C", 206, "SN206", "1", "0", 0, "退款"],
        [7, "g7", "产品D", 207, "SN207", "1", "0", 0, "退款"],
        [8, "g8", "产品E", 208, "SN208", "1", "0", 0, "TF下载链接打不开"],
    ]

    def fake_q(sql, timeout=30):
        if "from xinmeng_complain" in sql:
            return [list(x) for x in complaints]
        return []

    def fake_reveal(ids):
        return {int(i): [{"card_id": cid, "plain": p} for cid, p in g_cards.get(int(i), [])]
                for i in ids}

    PU._q = fake_q
    PU._orders_by_ids = lambda ids: {int(i): dict(g_ord[int(i)]) for i in ids if int(i) in g_ord}
    PU._order_by_sn = lambda sn: None
    PU._cards = lambda oid: [{"card_id": cid, "plain": p} for cid, p in g_cards.get(int(oid), [])]
    PU.reveal_codes = fake_reveal

    r = PU.generate_draft(day=DAY, now=NOW, by="tester")
    ck("生成返回：建议 4 条、排除 4 条", r["ok"] and r["count"] == 4 and r["total"] == 4
       and r["excluded"] == 4)
    doc = PU.load_batch(DAY)
    by_oid = {it["order_id"]: it for it in doc["items"]}
    ck("正常单 201 归 翠花姐姐 normal", by_oid[201]["group"] == "normal"
       and by_oid[201]["supplier"] == "翠花姐姐" and by_oid[201]["source"] == "generated")
    ck("正常单 204 归 麦克 normal 且投诉含「卡密无效」→ 换码类",
       by_oid[204]["group"] == "normal" and by_oid[204]["supplier"] == "麦克"
       and by_oid[204]["aftersale_type"] == "swap")
    ck("渠道不明 205（docking 空）→ pending_channel 不猜渠道",
       by_oid[205]["group"] == "pending_channel")
    ck("支付超 7×24h 的 206 → old 老单分区", by_oid[206]["group"] == "old")
    ex_oids = {x["order_id"]: x["reason"] for x in doc["excluded"]}
    ck("自营定制 202 排除", "自营定制" in ex_oids.get(202, ""))
    ck("不退不换 203（秒杀/15天卡）排除", "不退不换" in ex_oids.get(203, ""))
    ck("已退款 207 排除", "已退款" in ex_oids.get(207, ""))
    ck("TF 下载链接类 208 排除（按投诉主题）", "TF" in ex_oids.get(208, ""))
    g_raw = read_file(DAY + ".json")
    ck("生成批次存档同样不含明文", all(c not in g_raw for c in ("GEN-A1", "GEN-M1", "GEN-B1", "GEN-C1")))

    v = PU.batch_view(DAY, now=NOW, with_plain=True, fetch_codes_fn=fake_reveal, by="tester")
    ck("视图计数：可发 2 / 老单 1 / 待确认渠道 1 / 排除 4",
       v["counts"]["total"] == 2 and v["counts"]["by_supplier"] == {"翠花姐姐": 1, "麦克": 1}
       and v["counts"]["old"] == 1 and v["counts"]["pending_channel"] == 1
       and v["counts"]["excluded"] == 4)
    gt = {g["key"]: g["title"] for g in v["groups"]}
    ck("分组标题：待店主确认渠道 / 超 7 天老单 / 排除项",
       "待店主确认渠道" in gt.get("pending_channel", "")
       and "仅留店主拍板" in gt.get("old", "")
       and gt.get("excluded", "").startswith("排除项"))

    r2 = PU.generate_draft(day=DAY, now=NOW + 120, by="tester")
    doc2 = PU.load_batch(DAY)
    ck("同一天重复生成：替换旧生成项、不重复堆积",
       r2["ok"] and len(doc2["items"]) == 4 and len(doc2["excluded"]) == 4)

    # 手工导入另一条（产品Z），再生成：手工导入条目必须保留
    g_ord[209] = dict(g_ord[209])
    PU._match_orders_for = lambda supplier, product, now, limit=120: (
        [dict(g_ord[209])] if product == "产品Z" else [])
    ri = PU.import_draft("翠花姐姐\n\n产品Z\nGEN-Z1\n", day=DAY, now=NOW + 180, by="tester",
                         fetch_codes_fn=fake_reveal)
    ck("生成批次上手工导入：合并后共 5 条", ri["ok"] and ri["count"] == 1 and ri.get("total") == 5)
    r3 = PU.generate_draft(day=DAY, now=NOW + 240, by="tester")
    doc3 = PU.load_batch(DAY)
    oids3 = {it["order_id"]: it["source"] for it in doc3["items"]}
    ck("重新生成：手工导入 209 保留、生成项替换为 4 条", r3["ok"] and len(doc3["items"]) == 5
       and oids3.get(209) == "draft" and oids3.get(201) == "generated")


# ------------------------------------------------------------------ 5. 只读核对 / 阈值 / 标记
def mk_item(seq, oid, cid=1, **kw):
    it = {
        "id": "u%d" % seq, "source": "draft", "supplier": "翠花姐姐", "supplier_id": "6",
        "group": "normal", "exclude_reason": "", "goods_name": "产品A", "order_id": oid,
        "ordersn_tail": "%04d" % (oid % 10000), "uid": "u%d" % oid, "total_price": "10.00",
        "pay_time": int(BTS - HOUR), "order_status": "3", "has_back_money": "0.00",
        "docking_id": "6", "is_old": False, "complaint_id": 0, "complaint_status": 0,
        "aftersale_type": "refund", "card_id": cid, "mask": "XX***XX", "has_code": True,
        "upstream_status": "pending", "upstream_note": "", "upstream_marked_at": 0,
        "mall_status": "unknown", "mall_reason": "", "mall_raw": {}, "last_checked_at": 0,
        "added_at": float(NOW),
    }
    it.update(kw)
    if "added" in it:          # 测试书写便捷：added= 映射到 added_at
        it["added_at"] = it.pop("added")
    return it


def save_doc(items, status="draft", excluded=None, checked_at=0, day=DAY):
    doc = {"date": day, "batch_at": PU.batch_ts(day), "source": "draft", "status": status,
           "created_at": NOW, "created_by": "tester", "confirmed_at": 0, "confirmed_by": "",
           "checked_at": checked_at, "items": items, "excluded": list(excluded or []),
           "updated_at": NOW}
    PU.save_batch(day, doc)
    return doc


def test_judge_mall():
    print("== 5. 商城同步判定（纯函数） ==")
    J = PU.judge_mall
    ck("status=3 hb=0 → not_refunded",
       J({"status": "3", "has_back_money": "0.00", "total_price": "10.00"})[0] == "not_refunded")
    ck("status=5 hb=实付 → refunded_to_balance",
       J({"status": "5", "has_back_money": "10.00", "total_price": "10.00"})[0] == "refunded_to_balance")
    st, why = J({"status": "5", "has_back_money": "0.00", "total_price": "10.00"})
    ck("status=5 但 0 元 → abnormal（金额为 0）", st == "abnormal" and "金额为 0" in why)
    st, why = J({"status": "5", "has_back_money": "5.00", "total_price": "10.00"})
    ck("退款金额≠实付 → abnormal（金额不一致）", st == "abnormal" and "不一致" in why)
    st, why = J({"status": "3", "has_back_money": "1.00", "total_price": "10.00"})
    ck("status=3 但有钱 → abnormal（交易成功但有退款金额）", st == "abnormal" and "但有退款金额" in why)
    st, why = J({"status": "4", "has_back_money": "0.00", "total_price": "10.00"})
    ck("status=4 取消交易 → abnormal", st == "abnormal" and "status=4" in why)
    st, why = J({"status": "5", "has_back_money": "abc", "total_price": "10.00"})
    ck("has_back_money 非法值 → abnormal", st == "abnormal" and "非法" in why)
    st, why = J({"status": "2", "has_back_money": "0.00", "total_price": "10.00"})
    ck("非预期状态 status=2 → abnormal", st == "abnormal" and "订单状态异常" in why)
    st, why = J({"status": "", "has_back_money": "0.00"})
    ck("状态为空 → abnormal", st == "abnormal" and "状态为空" in why)
    st, why = J(None)
    ck("order=None（查询失败/不存在）→ abnormal", st == "abnormal" and "查询失败" in why)
    ck("换码类 + status=3 → na（订单状态仅参考）",
       J({"status": "3", "has_back_money": "0.00", "total_price": "10.00"},
         {"aftersale_type": "swap"})[0] == "na")
    ck("换码类 + status=5 → na",
       J({"status": "5", "has_back_money": "10.00", "total_price": "10.00"},
         {"aftersale_type": "swap"})[0] == "na")
    ck("换码类 + 查询失败仍 abnormal",
       J(None, {"aftersale_type": "swap"})[0] == "abnormal")


def test_check_batch():
    print("== 6. 只读核对整批 + 冷却 ==")
    reset()
    save_doc([mk_item(1, 301, 1), mk_item(2, 302, 2)])
    calls = []

    def fetch_b(oid):
        calls.append(oid)
        if oid == 301:
            return True, {"id": 301, "status": "5", "has_back_money": "10.00", "total_price": "10.00",
                          "update_time": "2027-01-02 21:00:00", "recharge_hints": "auto",
                          "docking_id": "6"}, ""
        return False, None, "订单查询失败：timeout"

    r = PU.check_batch(DAY, now=NOW, fetch_order_fn=fetch_b)
    doc = PU.load_batch(DAY)
    i1, i2 = doc["items"]
    ck("核对 2 条：1 条已退款到余额 + 1 条异常",
       r["ok"] and r["checked"] == 2 and r["counts"] == {"refunded_to_balance": 1, "abnormal": 1})
    ck("301 记录 status/has_back_money/recharge_hints/update_time",
       i1["mall_status"] == "refunded_to_balance" and i1["mall_raw"].get("status") == "5"
       and i1["mall_raw"].get("has_back_money") == "10.00"
       and i1["mall_raw"].get("recharge_hints") == "auto"
       and i1["mall_raw"].get("update_time") == "2027-01-02 21:00:00")
    ck("302 查询失败 → abnormal 带子原因", i2["mall_status"] == "abnormal"
       and "查询失败" in i2["mall_reason"] and i2["mall_raw"].get("error"))
    r2 = PU.check_batch(DAY, now=NOW + 10, fetch_order_fn=fetch_b)
    ck("60 秒冷却内不重复请求", not r2["ok"] and r2.get("cooldown") is True and len(calls) == 2)
    r3 = PU.check_batch(DAY, now=NOW + 10, force=True, fetch_order_fn=fetch_b)
    ck("force 跳过冷却", r3["ok"] and len(calls) == 4)
    raw = read_file(DAY + ".json")
    ck("核对存档不含卡密明文", all(c not in raw for c in ALL_CODES))
    # 无批次
    reset()
    r4 = PU.check_batch(DAY, now=NOW, fetch_order_fn=fetch_b)
    ck("无批次 → 不核对不建空批次", not r4["ok"] and PU.load_batch(DAY) is None)


def test_confirm_presend():
    print("== 7. 确认前发出前回读 ==")
    reset()
    save_doc([mk_item(1, 401, 11), mk_item(2, 402, 12), mk_item(3, 403, 13), mk_item(4, 403, 13)])
    F = {401: (True, {"id": 401, "status": "5", "has_back_money": "10.00", "total_price": "10.00"}, ""),
         402: (True, {"id": 402, "status": "4", "has_back_money": "0.00", "total_price": "10.00"}, ""),
         403: (True, {"id": 403, "status": "3", "has_back_money": "0.00", "total_price": "10.00"}, "")}
    rc = PU.confirm_batch(DAY, by="tester", now=NOW, fetch_order_fn=lambda oid: F[oid])
    doc = PU.load_batch(DAY)
    grp = {(it["order_id"], it["card_id"]): it["group"] for it in doc["items"]}
    rs = {it["order_id"]: it.get("exclude_reason", "") for it in doc["items"]}
    ck("回读剔除已退款(401)、已结单(402)、重复项，保留 403",
       rc["ok"] and rc["count"] == 1 and rc["moved"] == 3
       and grp[(401, 11)] == "excluded" and "已退款" in rs[401]
       and grp[(402, 12)] == "excluded" and ("已取消" in rs[402] or "结单" in rs[402])
       and grp.get((403, 13)) == "normal" and len(doc["items"]) == 3)
    v = PU.batch_view(DAY, now=NOW)
    ck("确认后视图：可发 1 / 排除 2 / confirmed",
       v["status"] == "confirmed" and v["counts"]["total"] == 1 and v["counts"]["excluded"] == 2)

    reset()
    save_doc([mk_item(1, 401, 11)])
    rc2 = PU.confirm_batch(DAY, by="tester", now=NOW,
                           fetch_order_fn=lambda oid: (True, {"id": 401, "status": "5",
                                                              "has_back_money": "10.00",
                                                              "total_price": "10.00"}, ""))
    ck("回读后全部剔除 → 0 条并提示今晚无新增", rc2["ok"] and rc2["count"] == 0
       and "今晚无新增" in rc2["detail"])
    rcopy = PU.build_copy_text(DAY, "翠花姐姐", by="tester", fetch_codes_fn=reveal_fake)
    ck("空清单禁止复制给上游", not rcopy["ok"] and "今晚无新增" in rcopy["detail"])

    reset()
    save_doc([mk_item(1, 404, 14)])
    rc3 = PU.confirm_batch(DAY, by="tester", now=NOW,
                           fetch_order_fn=lambda oid: (False, None, "订单查询失败：timeout"))
    doc = PU.load_batch(DAY)
    ck("回读查询失败只标红不自动剔除", rc3["ok"] and rc3["count"] == 1
       and doc["items"][0]["group"] == "normal" and doc["items"][0]["mall_status"] == "abnormal")
    v3 = PU.batch_view(DAY, now=NOW)
    it3 = [it for g in v3["groups"] for it in g["items"] if it["order_id"] == 404][0]
    ck("异常条目即时红(level=dn)并带子原因",
       it3["state"]["level"] == "dn" and "查询失败" in it3["state"]["hint"])


def test_timeouts():
    print("== 8. 超时阈值（黄/红/绿） ==")
    reset()

    def st(it, now=NOW):
        return PU._item_view(dict(it), now, BTS)["state"]

    s = st(mk_item(1, 501, added=NOW - 25 * HOUR))
    ck("上游待处理 25h → 黄", s["level"] == "wn" and s["label"] == "待上游回复")
    s = st(mk_item(1, 501, added=NOW - 24 * HOUR))
    ck("上游待处理 24h 边界 → 黄", s["level"] == "wn")
    s = st(mk_item(1, 501, added=NOW - 49 * HOUR))
    ck("上游待处理 49h → 红", s["level"] == "dn" and "催上游" in s["hint"])
    s = st(mk_item(1, 501, added=NOW - 48 * HOUR))
    ck("上游待处理 48h 边界 → 红", s["level"] == "dn")
    s = st(mk_item(1, 501, added=NOW - 1 * HOUR))
    ck("上游待处理 1h → 正常", s["level"] == "" and s["label"] == "待处理")
    s = st(mk_item(1, 501, mall_status="refunded_to_balance", mall_reason="已退款到余额（10.00）"))
    ck("待处理但商城已自动同步退款 → 绿（不误报待处理）", s["level"] == "ok")

    s = st(mk_item(1, 502, upstream_status="refunded", upstream_marked_at=NOW - 3 * HOUR,
                   mall_status="not_refunded"))
    ck("已退款待同步 3h → 黄（不误判异常）", s["level"] == "wn" and s["label"] == "待同步")
    s = st(mk_item(1, 502, upstream_status="refunded", upstream_marked_at=NOW - 2 * HOUR,
                   mall_status="not_refunded"))
    ck("已退款待同步 2h 边界 → 黄", s["level"] == "wn")
    s = st(mk_item(1, 502, upstream_status="refunded", upstream_marked_at=NOW - 25 * HOUR,
                   mall_status="not_refunded"))
    ck("已退款待同步 25h → 红", s["level"] == "dn" and s["label"] == "同步超时")
    s = st(mk_item(1, 502, upstream_status="refunded", upstream_marked_at=NOW - 24 * HOUR,
                   mall_status="not_refunded"))
    ck("已退款待同步 24h 边界 → 红", s["level"] == "dn")
    s = st(mk_item(1, 502, upstream_status="refunded", upstream_marked_at=NOW - 1 * HOUR,
                   mall_status="not_refunded"))
    ck("已退款待同步 1h → 尚未超时", s["level"] == "" and s["label"] == "已退款·待同步")
    s = st(mk_item(1, 502, upstream_status="refunded", upstream_marked_at=NOW - 1 * HOUR,
                   mall_status="refunded_to_balance", mall_reason="已退款到余额（10.00）"))
    ck("已退款且同步 → 绿", s["level"] == "ok" and s["label"] == "已退款·已同步")
    s = st(mk_item(1, 502, upstream_status="refunded", upstream_marked_at=NOW - 1 * HOUR,
                   mall_status="abnormal", mall_reason="退款金额与实付不一致"))
    ck("已退款但商城 abnormal → 即时红", s["level"] == "dn" and s["label"] == "商城状态异常")

    s = st(mk_item(1, 503, upstream_status="code_returned", upstream_marked_at=NOW - 3 * HOUR))
    ck("已回码待交付 3h → 黄", s["level"] == "wn" and s["label"] == "待交付")
    s = st(mk_item(1, 503, upstream_status="code_returned", upstream_marked_at=NOW - 2 * HOUR))
    ck("已回码待交付 2h 边界 → 黄", s["level"] == "wn")
    s = st(mk_item(1, 503, upstream_status="code_returned", upstream_marked_at=NOW - 25 * HOUR))
    ck("已回码待交付 25h → 红", s["level"] == "dn" and s["label"] == "交付超时")
    s = st(mk_item(1, 503, upstream_status="code_returned", upstream_marked_at=NOW - 24 * HOUR))
    ck("已回码待交付 24h 边界 → 红", s["level"] == "dn")
    s = st(mk_item(1, 503, upstream_status="code_returned", upstream_marked_at=NOW - 1 * HOUR))
    ck("已回码待交付 1h → 尚未超时", s["level"] == "" and s["label"] == "已回码·待交付")
    s = st(mk_item(1, 503, upstream_status="replaced", upstream_marked_at=NOW - 1 * HOUR))
    ck("换码完成 → 绿", s["level"] == "ok" and s["label"] == "换码完成")
    s = st(mk_item(1, 503, upstream_status="rejected", upstream_note="上游不受理"))
    ck("已终止 → 灰（不再标红）", s["level"] == "mute" and s["label"] == "已终止")
    s = st(mk_item(1, 504, group="old"))
    ck("超 7 天老单 → 固定提示待店主拍板", s["level"] == "mute" and "待店主拍板" in s["hint"])
    s = st(mk_item(1, 505, group="pending_channel"))
    ck("渠道待确认 → 不猜渠道", s["level"] == "mute" and s["label"] == "渠道待确认")
    s = st(mk_item(1, 506, group="excluded", exclude_reason="已发过"))
    ck("已排除 → 灰", s["level"] == "mute" and s["label"] == "已排除")
    s = st(mk_item(1, 507, mall_status="abnormal", mall_reason="交易成功但有退款金额（1.00）"))
    ck("商城 abnormal → 即时红（不等待时长）", s["level"] == "dn" and "但有退款金额" in s["hint"])


def test_mark_exclude_audit():
    print("== 9. 标记 / 备注 / 移出 / 审计 ==")
    reset()
    save_doc([mk_item(1, 101, 11),
              mk_item(2, 102, 12, mall_status="not_refunded", mall_reason="交易成功，未退款到余额",
                      mall_raw={"status": "3", "has_back_money": "0.00", "total_price": "10.00"},
                      last_checked_at=NOW),
              mk_item(3, 103, 13, supplier="麦克", supplier_id="14", docking_id="14")])
    r = PU.mark_item(DAY, "u1", upstream_status="rejected", note="", by="tester", now=NOW)
    ck("rejected 无备注 → 拒绝", not r["ok"] and "备注" in r["detail"])
    r = PU.mark_item(DAY, "u1", upstream_status="bogus", by="tester", now=NOW)
    ck("非法上游状态 → 拒绝", not r["ok"] and "取值非法" in r["detail"])
    r = PU.mark_item(DAY, "u1", upstream_status="code_returned", note="上游已回新码", by="tester", now=NOW)
    it1 = PU.load_batch(DAY)["items"][0]
    ck("标记已回码 + 备注 + 时间", r["ok"] and it1["upstream_status"] == "code_returned"
       and it1["upstream_note"] == "上游已回新码" and it1["upstream_marked_at"] == NOW)
    r = PU.mark_item(DAY, "u1", upstream_status="rejected", note="上游不受理，店主裁定终止",
                     by="tester", now=NOW + 5)
    it1 = PU.load_batch(DAY)["items"][0]
    ck("rejected 带备注可保存", r["ok"] and it1["upstream_status"] == "rejected"
       and it1["upstream_marked_at"] == NOW + 5)
    ck("终止态不标红", PU._item_view(it1, NOW + 1000, BTS)["state"]["level"] == "mute")

    r = PU.mark_item(DAY, "u2", aftersale_type="swap", by="tester", now=NOW + 10)
    it2 = PU.load_batch(DAY)["items"][1]
    ck("改售后类型为换码类 → 按已存原始字段重算为 na", r["ok"] and it2["aftersale_type"] == "swap"
       and it2["mall_status"] == "na")
    r = PU.mark_item(DAY, "u2", aftersale_type="xx", by="tester", now=NOW + 11)
    ck("非法售后类型 → 拒绝", not r["ok"])
    r = PU.mark_item(DAY, "u999", upstream_status="refunded", by="tester")
    ck("不存在的条目 → 拒绝", not r["ok"])

    r = PU.exclude_item(DAY, "u3", "店主裁定不进清单", by="tester", now=NOW + 20)
    it3 = PU.load_batch(DAY)["items"][2]
    ck("移出清单 → group=excluded 并记录原因/操作者",
       r["ok"] and it3["group"] == "excluded" and it3["exclude_reason"] == "店主裁定不进清单"
       and it3["group_changed_by"] == "tester")
    r = PU.exclude_item(DAY, "u999", "x", by="tester")
    ck("移出不存在条目 → 拒绝", not r["ok"])

    au = read_file("audit.jsonl")
    ck("审计含 mark/exclude 事件", '"event": "mark"' in au and '"event": "exclude"' in au)
    ck("审计记录订单 ID 且不含卡密明文/备注正文",
       '"order_id": 101' in au and '"order_id": 103' in au
       and all(c not in au for c in ALL_CODES) and "上游已回新码" not in au)


# ------------------------------------------------------------------ 10. 22:00 短提醒
def test_reminder():
    print("== 10. 22:00 短提醒（不占主聊天窗、无新增也发短提醒） ==")
    reset()
    title, body, summary = PU.build_reminder(DAY, None)
    ck("无批次：今晚无新增文案，不生成空清单",
       "今晚无新增" in title and body.startswith("今晚无新增上游售后。") and summary["total"] == 0)
    ck("无批次不落任何批次文件", PU.load_batch(DAY) is None)

    items = [mk_item(1, 601, 11, goods_name="产品A"),
             mk_item(2, 602, 12, goods_name="产品B"),
             mk_item(3, 603, 13, supplier="麦克", supplier_id="14", docking_id="14", goods_name="全能分身年卡"),
             mk_item(4, 604, 14, group="old"),
             mk_item(5, 605, 15, group="pending_channel", supplier_id="", supplier="")]
    doc = {"date": DAY, "batch_at": BTS, "status": "draft", "items": items, "excluded": []}
    t1, b1, s1 = PU.build_reminder(DAY, doc)
    ck("有新增：标题=日期+今日 3 条", t1 == "[上游售后清单] 01-02 · 今日 3 条")
    ck("正文含上游条数/老单/待确认/未确认提示",
       "今日清单 3 条" in b1 and "翠花姐姐 2 条" in b1 and "麦克 1 条" in b1
       and "超 7 天老单 1 条" in b1 and "待确认渠道 1 条" in b1 and "尚未确认" in b1
       and "直达清单" in b1)
    ck("提醒正文不含卡密/产品名/订单信息",
       all(c not in b1 for c in ALL_CODES) and "产品A" not in b1
       and "全能分身年卡" not in b1 and "订单" not in b1)
    ck("summary 条数正确", s1 == {"exists": True, "total": 3,
                                   "by_supplier": {"翠花姐姐": 2, "麦克": 1}})
    _, b1c, _ = PU.build_reminder(DAY, dict(doc, status="confirmed"))
    ck("已确认批次不再提示未确认", "尚未确认" not in b1c and "今日清单 3 条" in b1c)
    t3, b3, s3 = PU.build_reminder(DAY, {"date": DAY, "status": "draft", "items": [
        mk_item(9, 609, 19, group="excluded"), mk_item(8, 608, 18, group="old")]})
    ck("只有排除/老单 → 仍按今晚无新增发短提醒",
       "今晚无新增" in t3 and b3.startswith("今晚无新增上游售后。") and s3["total"] == 0)

    day3 = "2027-01-03"
    pushes = []

    def push_ok(title, body):
        pushes.append((title, body))
        return True, ""

    r = PU.maybe_daily_reminder(now=loc_ts(2027, 1, 3, 21, 50), push_fn=push_ok,
                                link_fn=lambda d: "https://kf.test/s/abc")
    ck("21:50 不在 22 点窗口 → 跳过且不发", r.get("skipped") and not pushes)
    r = PU.maybe_daily_reminder(now=loc_ts(2027, 1, 3, 22, 0), push_fn=push_ok,
                                link_fn=lambda d: "https://kf.test/s/abc")
    ck("22:00 无新增也发 1 条短提醒（含直达链接）",
       r.get("ok") is True and r.get("sent") is True and len(pushes) == 1
       and "今晚无新增" in pushes[0][0] and pushes[0][1].startswith("今晚无新增上游售后。")
       and "https://kf.test/s/abc" in pushes[0][1])
    ck("无新增短提醒很短且不含卡密", len(pushes[0][1]) < 200
       and all(c not in pushes[0][1] for c in ALL_CODES))
    ck("无新增不生成空清单文件", PU.load_batch(day3) is None)
    r = PU.maybe_daily_reminder(now=loc_ts(2027, 1, 3, 22, 5), push_fn=push_ok,
                                link_fn=lambda d: "https://kf.test/s/abc")
    ck("当日已成功 → 去重不再发", r.get("skipped") and len(pushes) == 1 and r.get("reason") == "今日已发")
    r = PU.maybe_daily_reminder(now=loc_ts(2027, 1, 3, 23, 0), push_fn=push_ok,
                                link_fn=lambda d: "https://kf.test/s/abc")
    ck("23:00 已过窗口 → 不补发", r.get("skipped") and len(pushes) == 1)
    rem_raw = read_file("reminders.json")
    rem = json.loads(rem_raw)
    ck("reminders.json 记录成功且不含卡密明文",
       rem["sent"][day3]["ok"] is True and rem["sent"][day3]["count"] == 0
       and all(c not in rem_raw for c in ALL_CODES))

    # 推送失败 → 22:10 重试成功 → 之后去重
    day4 = "2027-01-04"
    save_doc([mk_item(1, 701, 21), mk_item(2, 702, 22, supplier="麦克", supplier_id="14",
                                           docking_id="14")], day=day4)
    p4 = []

    def push_fail(title, body):
        p4.append(("fail", title, body))
        return False, "net_down"

    def push_ok2(title, body):
        p4.append(("ok", title, body))
        return True, ""

    r = PU.maybe_daily_reminder(now=loc_ts(2027, 1, 4, 22, 0), push_fn=push_fail,
                                link_fn=lambda d: "https://kf.test/s/def")
    ck("推送失败 → 记录失败待重试", r.get("ok") is False and r.get("sent") is True
       and r.get("attempts") == 1 and r.get("err") == "net_down")
    r = PU.maybe_daily_reminder(now=loc_ts(2027, 1, 4, 22, 10), push_fn=push_ok2,
                                link_fn=lambda d: "https://kf.test/s/def")
    ck("22:10 重试成功：今日 2 条，翠花姐姐 1 条，麦克 1 条",
       r.get("ok") is True and r.get("attempts") == 2 and "今日 2 条" in p4[-1][1]
       and "翠花姐姐 1 条，麦克 1 条" in p4[-1][2])
    r = PU.maybe_daily_reminder(now=loc_ts(2027, 1, 4, 22, 20), push_fn=push_ok2,
                                link_fn=lambda d: "https://kf.test/s/def")
    ck("重试成功后 22:20 不再重复发", r.get("skipped") and len(p4) == 2)
    ck("提醒审计含 remind 且不含明文", "remind" in read_file("audit.jsonl")
       and all(c not in read_file("audit.jsonl") for c in ALL_CODES))


# ------------------------------------------------------------------ 11. tick 钩子
def test_tick():
    print("== 11. kefu-duty.timer 钩子 tick ==")
    reset()
    save_doc([mk_item(1, 801, 31)])
    fetches = []

    def fo(oid):
        fetches.append(oid)
        return True, {"id": oid, "status": "3", "has_back_money": "0.00", "total_price": "10.00"}, ""

    PU.fetch_order = fo
    t20 = loc_ts(2027, 1, 2, 20, 0)
    r = PU.tick(now=t20)
    ck("非 22 点：只做后台只读核对", r["checked"] and r["checked"].get("ok") and fetches == [801]
       and r["reminder"] is None)
    r2 = PU.tick(now=t20 + 60)
    ck("间隔不足 30 分钟 → 不重复核对", r2["checked"] is None and len(fetches) == 1)
    t22 = loc_ts(2027, 1, 2, 22, 0)
    r3 = PU.tick(now=t22, dry_run=True)
    ck("dry-run 22:00：生成提醒但不落状态不真推",
       r3["reminder"] and r3["reminder"].get("dry_run") is True and len(fetches) == 1
       and not os.path.exists(os.path.join(TMP, "reminders.json")))
    pushed = []

    def push_t(title, body):
        pushed.append((title, body))
        return True, ""

    r4 = PU.tick(now=t22, push_fn=push_t)
    ck("22:00 tick：发 1 条短提醒 + 到间隔后只读核对",
       r4["reminder"] and r4["reminder"].get("ok") is True and len(pushed) == 1
       and "今日 1 条" in pushed[0][0] and "翠花姐姐 1 条" in pushed[0][1]
       and len(fetches) == 2 and r4["checked"].get("ok") is True)
    ck("tick 推送不含卡密/产品名", all(c not in pushed[0][1] for c in ALL_CODES)
       and "产品A" not in pushed[0][1])
    r5 = PU.tick(now=t22 + 600, push_fn=push_t)
    ck("22:10 已发过不重复", len(pushed) == 1 and r5["reminder"] is None)


# ------------------------------------------------------------------ 12. 构建产物
def test_build_artifacts():
    print("== 12. 构建产物 / 接线静态校验 ==")
    dev = os.path.dirname(os.path.abspath(__file__))
    p1 = os.path.join(dev, "panel_page.html")
    p2 = os.path.join(dev, "_page_v5.html")
    if os.path.exists(p1) and os.path.exists(p2):
        a = io.open(p1, encoding="utf-8").read()
        b = io.open(p2, encoding="utf-8").read()
        ck("panel_page.html 与 _page_v5.html 同步", a == b)
        ck("页面含清单 section + 明文容器 + 视图接口",
           'id="t-upstream"' in a and "up_code_" in a and "/api/upstream/view" in a)
        ck("页面不再用逐码点击显示/脱敏切换", "upToggle" not in a and "__upShown" not in a)
        ck("页面含 /upstream-list 深链落地", "/upstream-list" in a and "go('upstream')" in a)
    v5 = os.path.join(dev, "kefu_panel_v5.py")
    if os.path.exists(v5):
        s = io.open(v5, encoding="utf-8").read()
        ck("v5 含 /upstream-list 页面路由且保留 /cplt/ 深链",
           '"/upstream-list"' in s and '"/cplt/"' in s)
        ck("v5 含 /api/upstream/view（登录会话）+ 明文视图",
           '"/api/upstream/view"' in s and "with_plain=True" in s)
        ck("v5 含 ops 闸门 /api/upstream/", 'p.startswith("/api/upstream/")' in s)
        ck("v5 magic 验签后按安全 next 落地", "push_fmt.safe_next" in s)
    du = os.path.join(dev, "kefu_duty.py")
    if os.path.exists(du):
        s = io.open(du, encoding="utf-8").read()
        ck("kefu_duty 挂载 panel_upstream.tick", "panel_upstream" in s
           and ".tick(dry_run=args.dry_run)" in s)


def main():
    test_parse()
    test_import_store_view_copy()
    test_prior_seen()
    test_generate_draft()
    test_judge_mall()
    test_check_batch()
    test_confirm_presend()
    test_timeouts()
    test_mark_exclude_audit()
    test_reminder()
    test_tick()
    test_build_artifacts()
    print("")
    if fails:
        print("FAILED %d:" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
    sys.exit(rc)




