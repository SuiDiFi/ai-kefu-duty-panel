#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai/afguard.py 单测 —— 换货闸门（红线 + 幂等 + 台账）+ 双通道去重。

桩化 _q（假库），台账指向临时目录；不碰 MySQL、不碰网络、不发送任何消息。
覆盖：
  A 红线（时长卡 / 缺订单号 / 订单状态 / 无替代品）
  B 台账（record / find / recent / reset 留痕）
  C 双通道去重（同通道重复拦 / 异通道只发说明 / 换别的商品转人工）
  D 话术（会话档禁用词 / 投诉档必带电话与商品名）
  E order_of 订单事实
"""
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "_deploy", "ai"))
import afguard as ag                            # noqa: E402

_TMP = tempfile.mkdtemp(prefix="afguard_")
ag.ST_DIR = _TMP
ag.LEDGER = os.path.join(_TMP, "af_swap_ledger.json")

DB = {"order": None}


def _rows(raw):
    out = []
    for line in str(raw or "").split("\n"):
        if line.strip() == "":
            continue
        out.append(line.split("\t"))
    return out


def _fake_q(sql, timeout=25):
    s = " ".join((sql or "").split())
    if "from xinmeng_order where ordersn=" in s:
        r = DB["order"]
        return _rows("\t".join(str(x) for x in r)) if r else []
    return []


ag._q = _fake_q

PASS, FAIL = 0, []


def ck(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append("%s %s" % (name, extra))
        print("  FAIL %s %s" % (name, extra))


def set_order(oid=1001, sn="M20261017001", goods="微信封号助手（卡密版）", status="3",
              uid="10000", gid=55):
    DB["order"] = (oid, sn, goods, status, uid, gid)


def wipe():
    p = os.path.join(_TMP, "af_swap_ledger.json")
    if os.path.exists(p):
        os.remove(p)


ALT = {"goods_id": "77", "name": "微信多开助手（卡密版）", "cost": 2.0}
ALT2 = {"goods_id": "88", "name": "微信分身助手（卡密版）", "cost": 2.2}

# ================= A. 红线 =================
print("A. 红线")
wipe()
set_order()

g = ag.check(ordersn="", alt=ALT, channel="session", goods="x")
ck("A1 缺订单号拦下", g["block"] and "订单号" in g["reason"], g["reason"])

g = ag.check(ordersn="M20261017001", alt=ALT, channel="session", goods="7天卡")
ck("A2 源商品时长卡拦下", g["block"] and "时长卡" in g["reason"], g["reason"])

g = ag.check(ordersn="M20261017001", alt={"goods_id": "9", "name": "3天卡"},
             channel="session", goods="x")
ck("A3 替代品时长卡拦下", g["block"] and "时长卡" in g["reason"], g["reason"])

g = ag.check(ordersn="M20261017001", alt={"goods_id": "9", "name": "周卡"},
             channel="session", goods="x")
ck("A4 周卡拦下", g["block"] and "时长卡" in g["reason"], g["reason"])

g = ag.check(ordersn="M20261017001", alt={"goods_id": "9", "name": "月卡"},
             channel="session", goods="x")
ck("A5 月卡不算时长卡", not g["block"], g.get("reason"))

for st, cn in (("-1", "关闭"), ("0", "未付款"), ("4", "取消"), ("5", "已退款")):
    set_order(status=st)
    g = ag.check(ordersn="M20261017001", alt=ALT, channel="session", goods="x")
    ck("A6 订单状态 %s 拦下" % st, g["block"] and cn in g["reason"], g["reason"])
set_order(status="3")

g = ag.check(ordersn="M20261017001", alt={}, channel="session", goods="x")
ck("A7 无替代品拦下", g["block"] and "替代品" in g["reason"], g["reason"])

DB["order"] = None
g = ag.check(ordersn="M20261017001", alt=ALT, channel="session", goods="x")
ck("A8 订单查不到拦下", g["block"] and "查不到" in g["reason"], g["reason"])
set_order()

# ================= B. 台账 =================
print("B. 台账")
wipe()
ck("B1 空台账 find=None", ag.find("M20261017001") is None)
r1 = ag.record("M20261017001", alt=ALT, channel="session", by="panel", uid="k10000",
               goods="微信封号助手", order_id=1001, text="给你换个这个", mode="ship")
ck("B2 record 返回台账行", r1.get("id") == "S0001" and r1.get("channel_cn") == "在线会话")
ck("B3 find 命中", (ag.find("M20261017001") or {}).get("id") == "S0001")
ck("B4 recent 有 1 条", len(ag.recent(10)) == 1)
ck("B5 其它订单不串", ag.find("M20261017002") is None)
ok, msg = ag.reset("M20261017001", by="boss", note="客户还不行")
ck("B6 reset 成功", ok and "再换一次" in msg, msg)
ck("B7 reset 后 find=None（不再挡）", ag.find("M20261017001") is None)
ck("B8 reset 留痕不删历史", len(ag.recent(10)) == 1
   and (ag.recent(10)[0].get("reset_by") == "boss"))
ok, msg = ag.reset("M20261017001")
ck("B9 重复 reset 提示无需重置", (not ok) and "无需重置" in msg, msg)
ok, msg = ag.reset("")
ck("B10 reset 缺订单号拒绝", (not ok) and "订单号" in msg, msg)

# ================= C. 双通道去重 =================
print("C. 双通道去重")
wipe()
g1 = ag.check(ordersn="M20261017001", alt=ALT, channel="session", goods="x")
ck("C1 首次会话通道 ship", (not g1["block"]) and g1["mode"] == "ship", g1.get("reason"))
ag.record("M20261017001", alt=ALT, channel="session", by="panel", uid="k10000")

g2 = ag.check(ordersn="M20261017001", alt=ALT, channel="session", goods="x")
ck("C2 同通道重复拦下", g2["block"] and "已对订单" in g2["reason"], g2["reason"])

g3 = ag.check(ordersn="M20261017001", alt=ALT, channel="complain", goods="x")
ck("C3 异通道 notice 不拦", (not g3["block"]) and g3["mode"] == "notice", g3.get("reason"))
ck("C4 notice 理由说清不再发货", "绝不再发一次货" in (g3["reason"] or ""), g3["reason"])
ck("C5 notice 带回上次记录", (g3.get("prev") or {}).get("channel") == "session")

g4 = ag.check(ordersn="M20261017001", alt=ALT2, channel="complain", goods="x")
ck("C6 换别的商品转人工", g4["block"] and "只换一次" in g4["reason"], g4["reason"])

ag.record("M20261017001", alt=ALT, channel="complain", by="panel", cid=5010, mode="notice")
g5 = ag.check(ordersn="M20261017001", alt=ALT, channel="complain", goods="x")
ck("C7 投诉通道第二次也拦", g5["block"], g5["reason"])
ck("C8 两通道各一行台账", len(ag.recent(10)) == 2)

# ================= D. 话术 =================
print("D. 话术")
BAN = ("亲", "您好", "尊敬的", "感谢您的耐心等待", "非常抱歉", "经查询", "系统显示",
       "请问您", "祝您生活愉快")
for i in range(12):
    t = ag.swap_text("微信多开助手", "M20261017001", "session", "ship", "10.50", seed=i)
    ck("D1.%d 会话 ship 无禁用词" % i, not any(b in t for b in BAN), t)
    ck("D1.%d 会话 ship 带商品名" % i, "微信多开助手" in t, t)
for i in range(3):
    t = ag.swap_text("微信多开助手", "M20261017001", "session", "notice", "", seed=i)
    ck("D2.%d 会话 notice 说清已换过+别重复" % i,
       "换过" in t and ("订单" in t or "不用再" in t), t)
    ck("D2.%d 会话 notice 无禁用词" % i, not any(b in t for b in BAN), t)
t = ag.swap_text("微信多开助手", "M20261017001", "complain", "ship")
ck("D3 投诉 ship 带订单号", "M20261017001" in t, t)
ck("D4 投诉 ship 带商品名", "微信多开助手" in t, t)
ck("D5 投诉 ship 带客服电话", ag.PHONE in t, t)
ck("D6 投诉 ship 带领取方式", "订单售后" in t, t)
t2 = ag.swap_text("微信多开助手", "M20261017001", "complain", "notice")
ck("D7 投诉 notice 说明不重复提交", "无需重复提交" in t2, t2)
ck("D8 投诉 notice 也带电话", ag.PHONE in t2, t2)
ck("D9 空商品名有兜底", "同款商品" in ag.swap_text("", "M1", "session", "ship", "", seed=0))

# ================= E. 订单事实 =================
print("E. 订单事实")
set_order(oid=1001, sn="M20261017001", goods="微信封号助手", status="3", uid="10000", gid=55)
o = ag.order_of("M20261017001")
ck("E1 order_of 命中", o and o["order_id"] == 1001 and o["goods_id"] == 55)
ck("E2 状态中文", o["status_cn"] == "交易成功", o["status_cn"])
ck("E3 空订单号返回 None", ag.order_of("") is None)
DB["order"] = None
ck("E4 查不到返回 None", ag.order_of("M20261017001") is None)
set_order()
ck("E5 BLOCK_STATUS 覆盖齐全",
   set(ag.BLOCK_STATUS.keys()) == {"-1", "0", "4", "5"})
ck("E6 通道中文齐全",
   ag.CHANNEL_CN.get("session") == "在线会话" and ag.CHANNEL_CN.get("complain") == "商城投诉")

# ================= F. 四护栏未过：不拦但要说清 =================
print("F. 四护栏未过")
wipe()
gf = ag.check(ordersn="M20261017001", alt=ALT, channel="session", goods="x",
              guards_fail=["利润垫达标"])
ck("F1 护栏未过不拦（批准人是人）", (not gf["block"]) and gf["mode"] == "ship", gf)
ck("F2 护栏未过进 warns", any("利润垫达标" in w for w in gf["warns"]), gf["warns"])
ck("F3 护栏未过带回字段", gf.get("guards_fail") == ["利润垫达标"])
wipe()
gf0 = ag.check(ordersn="M20261017001", alt=ALT, channel="session", goods="x")
ck("F4 护栏全过无 warns", gf0["warns"] == [], gf0["warns"])

# ================= G. 纯函数不写库不发消息 =================
print("G. 只读红线")
src = open(os.path.join(HERE, "_deploy", "ai", "afguard.py"), encoding="utf-8").read()
ck("G1 不写商城表", "insert " not in src.lower() and "update " not in src.lower())
ck("G2 不发 HTTP", "requests" not in src and "urlopen" not in src)
ck("G3 不调 ws_send", "ws_send" not in src)
ck("G4 不碰码支付", "weilan" not in src and "OrderSupplement" not in src)

shutil.rmtree(_TMP, ignore_errors=True)
print("\n%d passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
