#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P3 换货批准（面板侧）单测：只跑 _swap_index / swap_pre / swap_approve 三块，
不 import 整个面板（它要连 MySQL）。

S2 之后这三块分家了：_swap_index 在 panel_mall.py（被 complains() 共用，放到
aftersale 会成循环 import），swap_pre / swap_approve 在 panel_aftersale.py。
所以这里从两个文件各切一段拼起来 exec —— 和原来从单文件切是同一段代码。

覆盖：
  A _swap_index（订单号索引 / 重置过的跳过）
  B swap_pre（订单查不到 / 自动找替代品 / 人工指定 / 无可用替代品 / 闸门 notice / 时长卡拦下）
  C swap_approve（未确认拒绝 / 通道校验 / 缺 uid / 缺 cid / 会话成功 / 投诉注入 reply_fn）
不碰 MySQL、不碰网络、不发送任何消息。
"""
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
MALL_SRC = os.path.join(HERE, "panel_mall.py")       # _swap_index 搬到这里
AF_SRC = os.path.join(HERE, "panel_aftersale.py")    # swap_pre / swap_approve 在这里

_mall = io.open(MALL_SRC, encoding="utf-8").read()
_af = io.open(AF_SRC, encoding="utf-8").read()
code = (_mall[_mall.index("def _swap_index(limit=300):"):] + "\n\n\n" +
        _af[_af.index("def swap_pre("):_af.index("def _hanging_scan(days=7):")])
assert "def swap_pre(" in code and "def swap_approve(" in code, "抽取区间不对"
assert code.count("def _swap_index(") == 1 and code.count("def swap_pre(") == 1

_TMP = tempfile.mkdtemp(prefix="swappanel_")
ST = os.path.join(_TMP, "state")
os.makedirs(ST, exist_ok=True)

# ---- 真 afguard（假库） ----
_spec = importlib.util.spec_from_file_location(
    "ai.afguard", os.path.join(HERE, "_deploy", "ai", "afguard.py"))
ag = importlib.util.module_from_spec(_spec)
sys.modules["ai.afguard"] = ag
_spec.loader.exec_module(ag)
ag.ST_DIR = ST

DB = {"order": {"id": 1001, "ordersn": "M20261017001", "goods_name": "微信封号助手（卡密版）",
                "status": "3", "uid": "10000", "goods_id": 55},
      "price": {"total_price": 10.5, "quantity": 1},
      "goods": {"55": {"id": 55, "goods_name": "微信封号助手（卡密版）", "cost_value": 2.0},
                "77": {"id": 77, "goods_name": "微信多开助手（卡密版）", "cost_value": 2.2}}}
SWAP = {"ready": True, "guards": {"同分类": True, "成本不超3元": True,
                                  "成本相差不超1元": True, "利润垫达标": True},
        "alt": {"goods_id": "77", "name": "微信多开助手（卡密版）", "cost": 2.2, "sale": 10.5},
        "note": "四项护栏全过"}
CFG = {"no_order": False, "no_swap": False, "partial": False}


def _ag_q(sql, timeout=25):
    s = " ".join((sql or "").split())
    if "from xinmeng_order where ordersn=" in s:
        if CFG["no_order"]:
            return []
        o = DB["order"]
        return [[str(o["id"]), o["ordersn"], o["goods_name"], o["status"],
                 o["uid"], str(o["goods_id"])]]
    return []


ag._q = _ag_q

# ---- 假 aftersale / datatools ----
_faf = types.ModuleType("ai.aftersale")


def _goods_by_id(gid):
    g = (DB["goods"] or {}).get(str(gid))
    return (g["id"], g["goods_name"], "3,7", g["cost_value"], 2.0) if g else None


def _find_swap(src_id, src_name, src_cost, cats, sess, paid):
    if CFG["partial"]:
        return {"ready": False, "considered": True, "alt": SWAP["alt"],
                "guards": {"同分类": True, "成本不超3元": True,
                           "成本相差不超1元": True, "利润垫达标": False},
                "note": "有候选但护栏未过：利润垫达标"}
    if CFG["no_swap"]:
        return {"ready": False, "considered": True, "alt": None,
                "guards": {}, "note": "同分类里没找到可用商品"}
    return dict(SWAP)


_faf._goods_by_id = _goods_by_id
_faf._find_swap = _find_swap
_fdt = types.ModuleType("ai.datatools")
_fdt._cat_ids = lambda s: [3, 7]
_ai = types.ModuleType("ai")
_ai.afguard, _ai.aftersale, _ai.datatools = ag, _faf, _fdt
sys.modules["ai"] = _ai
sys.modules["ai.aftersale"] = _faf
sys.modules["ai.datatools"] = _fdt

# ---- 假 db_rows / ka / complain_reply ----
_ROWS = {"sqls": []}
CALLS = {"swap_exec": [], "reply": []}


def db_rows(sql):
    _ROWS["sqls"].append(" ".join((sql or "").split()))
    s = _ROWS["sqls"][-1]
    if "from xinmeng_order where id=" in s:
        return [{"total_price": DB["price"]["total_price"],
                 "quantity": DB["price"]["quantity"]}]
    if "from xinmeng_goods" in s:
        for k in ("77", "55"):
            if "id=%s " % k in s or s.rstrip().endswith("id=%s" % k):
                return [DB["goods"][k]]
        if "like" in s:
            return [DB["goods"]["77"]]
        return []
    return []


def _esc_sql(s):
    return str(s).replace("\\", "\\\\").replace("'", "\\'")


def _ka_swap_exec(**kw):
    CALLS["swap_exec"].append(kw)
    return True, {"mode": "ship", "alt": (kw.get("alt_name") or ""),
                  "detail": "已通过会话消息真发货"}


_ka = types.ModuleType("kefu_action")
_ka.swap_exec = _ka_swap_exec


def complain_reply(cid, content, status=2):
    CALLS["reply"].append({"cid": cid, "text": content, "status": status})
    return True, "已回复投诉 %s" % cid


ns = {"json": json, "os": os, "db_rows": db_rows, "_esc_sql": _esc_sql,
      "ka": _ka, "complain_reply": complain_reply}
exec(compile(code, "swap_block", "exec"), ns)
swap_pre = ns["swap_pre"]
swap_approve = ns["swap_approve"]
_swap_index = ns["_swap_index"]

PASS, FAIL = 0, []


def ck(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append("%s %s" % (name, extra))
        print("  FAIL %s %s" % (name, extra))


SN = "M20261017001"


def wipe():
    p = os.path.join(ST, "af_swap_ledger.json")
    if os.path.exists(p):
        os.remove(p)
    CALLS["swap_exec"].clear()
    CALLS["reply"].clear()
    CFG.update({"no_order": False, "no_swap": False})


# ================= A. _swap_index =================
print("A. _swap_index")
wipe()
ck("A1 空台账", _swap_index() == {})
ag.record(SN, alt={"goods_id": "77", "name": "微信多开助手"}, channel="session",
          by="panel", uid="k10000")
ix = _swap_index()
ck("A2 命中订单号", SN in ix and ix[SN]["channel_cn"] == "在线会话", ix)
ck("A3 带替代品名", ix[SN]["alt"] == "微信多开助手")
ag.reset(SN, by="boss", note="客户还不行")
ck("A4 重置过的跳过", SN not in _swap_index(), _swap_index())

# ================= B. swap_pre =================
print("B. swap_pre")
wipe()
p = swap_pre(ordersn=SN, channel="session", uid="k10000")
ck("B1 ok", p.get("ok") is True, p)
ck("B2 原商品", p.get("goods") == "微信封号助手（卡密版）", p)
ck("B3 订单状态中文", p.get("status_cn") == "交易成功", p)
ck("B4 自动找到替代品", (p.get("alt") or {}).get("goods_id") == "77", p)
ck("B5 护栏结论", p.get("guard_note") == "四护栏全过", p)
ck("B6 闸门 ship", (p.get("gate") or {}).get("mode") == "ship", p)
ck("B7 结论说真发货", "真发货" in str(p.get("结论")), p)

p2 = swap_pre(ordersn=SN, goods_id="77", channel="session", uid="k10000")
ck("B8 人工指定走指定分支", p2.get("guard_note") == "人工指定，未走四护栏", p2)
ck("B9 人工指定也能取到名", (p2.get("alt") or {}).get("name") ==
   "微信多开助手（卡密版）", p2)

CFG["no_swap"] = True
CFG["no_order"] = False
p3 = swap_pre(ordersn=SN, channel="session", uid="k10000")
ck("B10 无替代品结论说换不了", "换不了" in str(p3.get("结论")) and not p3.get("alt"), p3)
CFG["no_swap"] = False

CFG["no_order"] = True
p4 = swap_pre(ordersn=SN, channel="session", uid="k10000")
ck("B11 订单查不到", p4.get("ok") is False and "查不到" in str(p4.get("error")), p4)
CFG["no_order"] = False

p5 = swap_pre(ordersn="", channel="session")
ck("B12 缺订单号", p5.get("ok") is False and "订单号" in str(p5.get("error")), p5)

DB["order"]["goods_name"] = "7天卡"
p7 = swap_pre(ordersn=SN, goods_id="77", channel="session", uid="k10000")
ck("B13 时长卡被闸门拦下", (p7.get("gate") or {}).get("block") is True
   and "拒绝执行" in str(p7.get("结论")), p7)
DB["order"]["goods_name"] = "微信封号助手（卡密版）"

wipe()
ag.record(SN, alt={"goods_id": "77", "name": "微信多开助手"}, channel="session",
          by="panel", uid="k10000")
p8 = swap_pre(ordersn=SN, goods_id="77", channel="complain", cid=5010)
ck("B14 异通道 notice", (p8.get("gate") or {}).get("mode") == "notice", p8)
ck("B15 notice 结论说只发说明", "只发说明" in str(p8.get("结论")), p8)
ck("B16 带回上次记录", (p8.get("prev") or {}).get("channel") == "session", p8)

p9 = swap_pre(ordersn=SN, goods_id="77", channel="complain", cid=5010, uid="")
ck("B17 投诉通道无需 uid", p9.get("ok") is True, p9)

wipe()
CFG["partial"] = True
pp = swap_pre(ordersn=SN, channel="session", uid="k10000")
ck("B18 护栏未过给出字段", pp.get("guards_fail") == ["利润垫达标"], pp)
ck("B19 结论带⚠警告", str(pp.get("结论")).find("⚠") == 0
   and "利润垫达标" in str(pp.get("结论")), pp)
ck("B20 闸门带回警告", any("利润垫达标" in w
                      for w in ((pp.get("gate") or {}).get("warns") or [])), pp)
ck("B21 护栏未过仍给替代品（批准人是人）", (pp.get("alt") or {}).get("goods_id") == "77", pp)
CFG["partial"] = False
wipe()
ck("B22 护栏全过无未过项", swap_pre(ordersn=SN, channel="session",
                              uid="k10000").get("guards_fail") == [])

# ================= C. swap_approve =================
print("C. swap_approve")
wipe()
ok, d = swap_approve(ordersn=SN, channel="session", uid="k10000")
ck("C1 未确认拒绝", ok is False and "未确认" in str(d), d)
ok, d = swap_approve(ordersn=SN, channel="wechat", uid="k1", confirm=True)
ck("C2 非法通道拒绝", ok is False and "通道不合法" in str(d), d)
ok, d = swap_approve(ordersn=SN, channel="session", uid="", confirm=True)
ck("C3 会话缺 uid 拒绝", ok is False and "会话标识" in str(d), d)
ok, d = swap_approve(ordersn=SN, channel="complain", cid=0, confirm=True)
ck("C4 投诉缺 cid 拒绝", ok is False and "投诉号" in str(d), d)

ok, d = swap_approve(ordersn=SN, channel="session", uid="k10000", confirm=True)
ck("C5 会话批准成功", ok is True and (d or {}).get("mode") == "ship", d)
ck("C6 调了 ka.swap_exec", len(CALLS["swap_exec"]) == 1, CALLS)
ck("C7 传了 uid 与 channel",
   CALLS["swap_exec"][0].get("uid") == "k10000"
   and CALLS["swap_exec"][0].get("channel") == "session", CALLS)
ck("C8 会话通道不注入 reply_fn", CALLS["swap_exec"][0].get("reply_fn") is None, CALLS)
ck("C9 传了价格", CALLS["swap_exec"][0].get("price") == "10.50",
   CALLS["swap_exec"][0].get("price"))

wipe()
ok, d = swap_approve(ordersn=SN, channel="complain", cid=5010, confirm=True)
ck("C10 投诉批准成功", ok is True, d)
ck("C11 注入了 reply_fn", callable(CALLS["swap_exec"][0].get("reply_fn")), CALLS)
rf = CALLS["swap_exec"][0]["reply_fn"]
ok2, d2 = rf("测试换货回复")
ck("C12 reply_fn 走 complain_reply", ok2 is True and len(CALLS["reply"]) == 1, CALLS)
ck("C13 投诉回复内容透传", CALLS["reply"][0]["text"] == "测试换货回复", CALLS)
ck("C14 投诉回复状态=2（提交处理）", CALLS["reply"][0]["status"] == 2, CALLS)

CFG["no_swap"] = True
ok, d = swap_approve(ordersn=SN, channel="session", uid="k10000", confirm=True)
ck("C15 无替代品拒绝", ok is False and "换不了" in str(d), d)
CFG["no_swap"] = False
CFG["no_order"] = True
ok, d = swap_approve(ordersn=SN, channel="session", uid="k10000", confirm=True)
ck("C16 订单查不到拒绝", ok is False and "查不到" in str(d), d)
CFG["no_order"] = False

shutil.rmtree(_TMP, ignore_errors=True)
print("\n%d passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
