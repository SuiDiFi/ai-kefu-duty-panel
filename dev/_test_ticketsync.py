#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai/ticketsync.py 单测（2026-10-17 重设计后）—— 假库 + 临时 state，不碰 MySQL / 线上文件。

重设计要点：
  * 关联粒度从 uid 改为 **同订单**（order_id 优先、订单号兜底），避免跨单误伤
    （线上实测：9 个 uid 各有 2~3 条未结投诉，按 uid 联动会连坐）；
  * 删掉「建跟进待办」（投诉客户大多没进过客服会话，建出来无从跟进）；
  * 联动只做提示：投诉结单默认**不自动销账**，只有 af_sync_auto_close=true 才销；
    反过来销账待办**永不自动回复投诉**。
"""
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "baseline", "kefu_ops"))

TMP = tempfile.mkdtemp(prefix="tsync2_")
CFG = os.path.join(TMP, "ai_config.json")

import ai.ticketsync as ts                                    # noqa: E402

ts.ST = TMP
ts.HUMAN_Q = os.path.join(TMP, "human_queue.json")
ts.HQ_HIST = os.path.join(TMP, "hq_history.json")
ts.ACTION_Q = os.path.join(TMP, "ai_action_queue.json")
ts.AI_CFG = CFG

PASS = [0]
FAIL = []


def check(name, cond, extra=""):
    if cond:
        PASS[0] += 1
        print("  ok   %s" % name)
    else:
        FAIL.append(name)
        print("  FAIL %s %s" % (name, extra))


# ---- 假投诉库：id, uid, ordersn, order_id, goods_name, subject, status, create_time ----
# 14325 有 3 条未结投诉（跨单连坐的典型）；12946 那条已结（不进视图）
CPLT = [
    ["5020", "14325", "M2000000000000000020", "33020", "甲商品", "退款申请", "1", "1792139000"],
    ["5019", "14325", "M2000000000000000019", "33019", "乙商品", "闪退", "2", "1792138000"],
    ["5018", "14325", "M2000000000000000018", "33018", "丙商品", "地址错误", "1", "1792137000"],
    ["5012", "11449", "M1016459748082066653184", "32086", "满天星年卡", "订单退款申请", "1", "1792137782"],
    ["5011", "11297", "M1015459360158175199232", "32073", "斗战神59包", "无法使用", "1", "1792137000"],
    ["5010", "10000", "D1011457898441880633344", "32016", "凡人修仙", "下载不了", "2", "1792136000"],
    ["5013", "12946", "M1016459746769161420800", "32085", "魔方定制", "闪退无法使用", "3", "1792138388"],
]


def fake_q(sql, timeout=25):
    s = " ".join(sql.split())
    rows = [list(c) for c in CPLT]
    if "status in (1" in s:
        rows = [r for r in rows if r[6] in ("1", "2")]
    if "delete_time=0 and (" in s:
        keep = []
        for r in rows:
            hit = False
            if "uid=%s" % r[1] in s:
                hit = True
            if "ordersn='%s'" % r[2] in s:
                hit = True
            if "order_id=%s" % r[3] in s:
                hit = True
            if hit:
                keep.append(r)
        rows = keep
    rows.sort(key=lambda r: -int(r[0]))
    lim = 20
    if "limit" in s:
        try:
            lim = int(s.rsplit("limit", 1)[1].strip().split()[0])
        except Exception:
            lim = 20
    return rows[:lim]


ts._q = fake_q

# 假 kefu_ai（让 close_need 可走本地兜底，避免碰到线上 state）
FAKE_AI = {"mode": "raise"}


def _fake_hq_close(uid, by="human"):
    if FAKE_AI["mode"] == "raise":
        raise RuntimeError("kefu_ai 不可用（测试桩）")
    return FAKE_AI["mode"] == "ok"


_mod = types.ModuleType("kefu_ai")
_mod.hq_close = _fake_hq_close
sys.modules["kefu_ai"] = _mod


def write_q(d):
    with open(ts.HUMAN_Q, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)


def read_q():
    try:
        with open(ts.HUMAN_Q, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def read_hist():
    try:
        with open(ts.HQ_HIST, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def write_cfg(d):
    with open(CFG, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)


print("=== A. 单开关（默认只提示，不自动销账）===")
if os.path.exists(CFG):
    os.remove(CFG)
check("A1 无配置默认关", ts.auto_close() is False)
write_cfg({"aftersale_tier": "conservative", "mode": "live"})
check("A2 默认关", ts.auto_close() is False)
ok, d = ts.set_auto_close(True)
check("A3 打开", ok and ts.auto_close() is True, d)
cfg = json.load(open(CFG, encoding="utf-8"))
check("A4 保留其它键", cfg.get("aftersale_tier") == "conservative" and cfg.get("mode") == "live", cfg)
check("A5 留备份", len([f for f in os.listdir(TMP) if f.startswith("ai_config.json.bak.")]) >= 1)
ok, d = ts.set_auto_close(False)
check("A6 关闭", ok and ts.auto_close() is False)
g = ts.sync_get()
check("A7 sync_get 含开关与说明", g["auto_close"] is False and "只提示" in g["desc"], g)
check("A8 说明永不自动回复投诉", "不会替你回复" in g["note"])
ts.set_auto_close(True)
check("A9 写盘是布尔", json.load(open(CFG, encoding="utf-8")).get("af_sync_auto_close") is True)
ts.set_auto_close(False)

print("=== B. 同订单判定 ===")
check("B1 order_id 相同", ts.same_order("A", 100, "B", 100) is True)
check("B2 order_id 不同", ts.same_order("A", 100, "B", 200) is False)
check("B3 无 id 用订单号", ts.same_order("SN1", 0, "SN1", 0) is True)
check("B4 订单号不同", ts.same_order("SN1", 0, "SN2", 0) is False)
check("B5 都没有不算同订单", ts.same_order("", 0, "", 0) is False)
check("B6 一边有一边无", ts.same_order("SN1", 0, "", 0) is False)

print("=== C. 待办取订单号 ===")
check("C1 直接字段", ts.order_of_need({"ordersn": "SN9", "order_id": 9}) == ("SN9", 9))
check("C2 从决策包取", ts.order_of_need({"card": {"order": {"ordersn": "SN8"}}}) == ("SN8", 0))
check("C3 什么都没有", ts.order_of_need({}) == ("", 0))
check("C4 非 dict", ts.order_of_need(None) == ("", 0))

print("=== D. 待办找投诉：同订单优先 ===")
cs = ts.complains_for_need("14325", "M2000000000000000019", 33019)
check("D1 返回同 uid 未结投诉", len(cs) == 3, len(cs))
check("D2 同订单排最前", cs[0]["id"] == 5019 and cs[0]["same_order"] is True, cs[0])
check("D3 其它订单标 False", all(c["same_order"] is False for c in cs[1:]))
cs2 = ts.complains_for_need("14325", "NOPE", 0)
check("D4 没有同订单时不标 True", all(c["same_order"] is False for c in cs2))
check("D5 已结投诉不出现", all(c["id"] != 5013 for c in ts.complains_for_need("12946")))

print("=== E. 投诉找同订单待办（关键：不再按 uid 连坐）===")
write_q({"14325": {"uid": "14325", "kind": "transfer", "reason": "退款",
                   "ts": 1, "ordersn": "M2000000000000000018", "order_id": 33018}})
nd = ts.linked_need({"id": 5018, "uid": "14325", "ordersn": "M2000000000000000018", "order_id": 33018})
check("E1 同订单命中", nd is not None and nd["uid"] == "14325")
nd2 = ts.linked_need({"id": 5020, "uid": "14325", "ordersn": "M2000000000000000020", "order_id": 33020})
check("E2 同 uid 不同订单不命中", nd2 is None)
nd3 = ts.linked_need({"id": 5018, "uid": "14325", "ordersn": "", "order_id": 0})
check("E3 投诉没订单号不联动", nd3 is None)
check("E4 无待办返回 None", ts.linked_need({"id": 5011, "uid": "11297",
                                            "ordersn": "M1015459360158175199232",
                                            "order_id": 32073}) is None)
write_q({"11449": {"uid": "11449", "kind": "complain", "ts": 1,
                   "card": {"order": {"ordersn": "M1016459748082066653184"}}}})
nd5 = ts.linked_need({"id": 5012, "uid": "11449", "ordersn": "M1016459748082066653184", "order_id": 32086})
check("E5 待办订单号藏在决策包里也能命中", nd5 is not None)

print("=== F. 视图：未结投诉 + 同订单两边都有 ===")
write_q({"14325": {"uid": "14325", "kind": "transfer", "reason": "退款",
                   "ts": 1, "ordersn": "M2000000000000000018", "order_id": 33018},
         "11449": {"uid": "11449", "kind": "complain", "ts": 1,
                   "card": {"order": {"ordersn": "M1016459748082066653184"}}}})
v = ts.view()
check("F1 counts", v["counts"] == {"open": 4, "both": 2}, v["counts"])
check("F2 open 四条（同 uid 不同订单的也算待处理）",
      sorted([x["complain_id"] for x in v["open"]]) == [5010, 5011, 5019, 5020],
      [x["complain_id"] for x in v["open"]])
check("F3 both 两条（同订单有待办）", sorted([x["complain_id"] for x in v["both"]]) == [5012, 5018],
      [x["complain_id"] for x in v["both"]])
check("F4 both 带待办等待分钟", isinstance(v["both"][0].get("need_wait_min"), int))
check("F5 open 不带 need", "need_wait_min" not in v["open"][0])
check("F6 已结投诉不在视图", all(x["complain_id"] != 5013 for x in v["open"] + v["both"]))

print("=== G. 投诉结单联动：默认只提示 ===")
write_cfg({"af_sync_auto_close": False})
write_q({"14325": {"uid": "14325", "kind": "transfer", "reason": "退款", "ts": 1,
                   "ordersn": "M2000000000000000018", "order_id": 33018}})
r = ts.on_complain_closed({"id": 5018, "uid": "14325", "ordersn": "M2000000000000000018",
                           "order_id": 33018})
check("G1 默认只提示不销账", r["linked"] and r["closed"] is False, r)
check("G2 提示里说清要人工确认", "需你确认" in r["detail"], r["detail"])
check("G3 待办还在", "14325" in read_q())
write_cfg({"af_sync_auto_close": True})
FAKE_AI["mode"] = "raise"
r = ts.on_complain_closed({"id": 5018, "uid": "14325", "ordersn": "M2000000000000000018",
                           "order_id": 33018})
check("G4 开关开才真销账", r["closed"] is True and "14325" not in read_q(), r)
h = read_hist()
check("G5 留档 closed_by", bool(h) and h[0]["closed_by"] == "cplt-sync", h[:1])
r = ts.on_complain_closed({"id": 5020, "uid": "14325", "ordersn": "M2000000000000000020",
                           "order_id": 33020})
check("G6 不同订单不联动", r["linked"] is False and r["closed"] is False)
check("G7 重复调用不报错", ts.on_complain_closed({"id": 5018, "uid": "14325",
                                                  "ordersn": "M2000000000000000018",
                                                  "order_id": 33018})["closed"] is False)
write_cfg({"af_sync_auto_close": False})

print("=== H. 未结投诉列表 ===")
cs = ts.open_complains()
check("H1 只返回未结", all(c["status"] in (1, 2) for c in cs))
check("H2 按 id 倒序", [c["id"] for c in cs] == sorted([c["id"] for c in cs], reverse=True))
check("H3 带等待分钟", isinstance(cs[0].get("waited_min"), int))
check("H4 带状态中文", cs[0]["st_cn"] in ("等待处理", "正在处理"))

print("=== I. 销账通道 ===")
write_q({"11297": {"uid": "11297", "kind": "transfer", "reason": "t", "ts": 1}})
if os.path.exists(ts.HQ_HIST):
    os.remove(ts.HQ_HIST)
ok, d = ts.close_need("11297", by="panel")
check("I1 兜底销账", ok and "11297" not in read_q(), d)
check("I2 留档", bool(read_hist()) and read_hist()[0]["uid"] == "11297")
FAKE_AI["mode"] = "ok"
write_q({"11297": {"uid": "11297", "kind": "transfer", "ts": 1}})
ok, d = ts.close_need("11297")
check("I3 走 kefu_ai 时不改文件", ok and "11297" in read_q())
check("I4 空 uid 被拒", ts.close_need("")[0] is False)
FAKE_AI["mode"] = "raise"

print("=== J. 异常兜底与旧接口已移除 ===")
ts._q = lambda sql, timeout=25: (_ for _ in ()).throw(RuntimeError("db down"))
check("J1 库挂了投诉查询空", ts.complains_of(uid=14325) == [])
check("J2 库挂了未结列表空", ts.open_complains() == [])
check("J3 库挂了视图不崩", isinstance(ts.view(), dict))
check("J4 库挂了待办找投诉空", ts.complains_for_need("14325") == [])
ts._q = fake_q
check("J5 旧三档与建待办已移除",
      not hasattr(ts, "set_mode") and not hasattr(ts, "mk_need")
      and not hasattr(ts, "close_need_for_complain") and not hasattr(ts, "unaligned"))

shutil.rmtree(TMP, ignore_errors=True)
print("\n通过 %d 项，失败 %d 项" % (PASS[0], len(FAIL)))
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  - " + f)
    sys.exit(1)
