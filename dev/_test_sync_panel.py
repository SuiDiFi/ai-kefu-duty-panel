#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""售后联动 · 面板后端单测（2026-10-17 重设计后）

覆盖：
  ① 未结投诉列表（工作台「投诉」tab）：open_cplts 带同订单待办标记
  ② 投诉条目按**订单**标「有没有会话待办」（不再按 uid 连坐）
  ③ 工单条目动作说明 + 关联投诉
  ④ 单开关 af_sync_auto_close（默认关 = 只提示）
  ⑤ 投诉结单联动：默认只提示，开关开才销账（面板层接线）
  ⑥ overview 透出 open_cplts / needs.ordersn / sync

不碰 MySQL / 网络；kw 桩化到临时目录，db_rows 与商城接口用假数据。
"""
import io
import contextlib
import json
import os
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
AI_SRC = os.path.join(ROOT, "baseline", "kefu_ops", "ai")

TMP = tempfile.mkdtemp(prefix="kefu_panel_sync2_")
os.makedirs(os.path.join(TMP, "ai"), exist_ok=True)
os.makedirs(os.path.join(TMP, "state"), exist_ok=True)
CFG = os.path.join(TMP, "ai", "config.json")

PASS = [0]
FAIL = []


def check(name, cond, extra=""):
    if cond:
        PASS[0] += 1
        print("  ok   %s" % name)
    else:
        FAIL.append(name)
        print("  FAIL %s %s" % (name, extra))


def write_cfg(d):
    with open(CFG, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


kw = types.ModuleType("kefu_watch")
kw.BASE = TMP
kw.ST_DIR = os.path.join(TMP, "state")
kw.PAUSE_FILE = os.path.join(kw.ST_DIR, "pause")
kw.EVT_DIR = os.path.join(TMP, "events")
kw.now_str = lambda: "2026-10-17 00:00:00"
kw.load_json = lambda p, d: d
kw.save_json = lambda p, d: None
kw.db_query = lambda sql, db="monkm": ""
kw.load_cfg = lambda: {"db": "monkm"}
sys.modules["kefu_watch"] = kw
for _m in ("kefu_action", "kefu_learn"):
    _stub = types.ModuleType(_m)
    setattr(_stub, "__getattr__", lambda n: (lambda *a, **k: None))
    sys.modules[_m] = _stub

sys.path.insert(0, HERE)
sys.path.insert(0, AI_SRC)
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    import kefu_panel_v4 as P       # noqa: E402

# S2 之后业务函数搬去了 panel_*.py，各模块有自己的一份全局。
# 只 `P.xxx = ...` 已经影响不到它们 —— 必须给所有持有这个名字的模块一起打桩。
def patch(name, val):
    setattr(P, name, val)
    for _n in ("panel_common", "panel_ops", "panel_mall", "panel_aftersale",
               "panel_cfg", "panel_data"):
        _m = sys.modules.get(_n)
        if _m is not None and hasattr(_m, name):
            setattr(_m, name, val)


patch("AI_CFG", CFG)
tsy = getattr(P, "tsy", None)
if tsy is not None:
    tsy.ST = kw.ST_DIR
    tsy.HUMAN_Q = os.path.join(kw.ST_DIR, "human_queue.json")
    tsy.HQ_HIST = os.path.join(kw.ST_DIR, "hq_history.json")
    tsy.ACTION_Q = os.path.join(kw.ST_DIR, "ai_action_queue.json")
    tsy.AI_CFG = CFG

# --- 假投诉库 ---
CPLT_ROWS = [
    {"id": "5020", "uid": "14325", "ordersn": "M020", "order_id": "33020",
     "goods_name": "甲商品", "subject": "退款申请", "status": "1", "create_time": "1"},
    {"id": "5018", "uid": "14325", "ordersn": "M018", "order_id": "33018",
     "goods_name": "丙商品", "subject": "地址错误", "status": "1", "create_time": "1"},
    {"id": "5012", "uid": "11449", "ordersn": "M012", "order_id": "32086",
     "goods_name": "满天星年卡", "subject": "订单退款申请", "status": "1", "create_time": "1"},
    {"id": "5013", "uid": "12946", "ordersn": "M013", "order_id": "32085",
     "goods_name": "魔方定制", "subject": "闪退", "status": "3", "create_time": "1"},
]


def _rows_for(sql):
    s = " ".join(sql.split())
    rows = [dict(r) for r in CPLT_ROWS]
    if "status in (1,2)" in s:
        rows = [r for r in rows if r["status"] in ("1", "2")]
    if "where id=" in s:
        cid = s.rsplit("id=", 1)[1].strip().rstrip(";")
        rows = [r for r in rows if str(r["id"]) == str(cid)]
    return rows


LAST_SEND = {}


def _db_rows(sql):
    s = " ".join(sql.split())
    if "select content from xinmeng_complain" in s:
        # 回读校验：假装商城已把这条回复写进线程
        return [{"content": json.dumps([{"from": "kefu", "msn": LAST_SEND.get("content", ""),
                                         "ts": 1}], ensure_ascii=False)}]
    if "xinmeng_complain" in s:
        return _rows_for(sql)
    return []


patch("db_rows", _db_rows)

if tsy is not None:
    def _tsy_q(sql, timeout=25):
        return [[r["id"], r["uid"], r["ordersn"], r["order_id"],
                 r["goods_name"], r["subject"], r["status"], r["create_time"]]
                for r in _rows_for(sql)]
    tsy._q = _tsy_q

HQ = {"14325": {"uid": "14325", "kind": "transfer", "reason": "退款",
                "ts": time.time() - 600, "ordersn": "M018", "order_id": 33018}}


def write_q(d):
    with open(tsy.HUMAN_Q, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)


def read_q():
    try:
        with open(tsy.HUMAN_Q, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


# ⚠️ ticketsync 读的是真实文件（不经 kw.load_json），E/F/G 组依赖它先落盘
if tsy is not None:
    write_q(HQ)

P.kw.load_json = lambda p, d: (HQ if "human_queue" in str(p) else ({} if isinstance(d, dict) else d))

print("=== A. 工作台「投诉」列表 ===")
lst = P.open_cplts()
check("A1 只返回未结", [x["id"] for x in lst] == [5020, 5018, 5012], [x["id"] for x in lst])
check("A2 已结不在列表", all(x["id"] != 5013 for x in lst))
hit = [x for x in lst if x["id"] == 5018][0]
check("A3 同订单有待办会标出", "need_wait_min" in hit and hit.get("need_kind") == "transfer", hit)
check("A4 同 uid 不同订单不标", "need_wait_min" not in [x for x in lst if x["id"] == 5020][0])
check("A5 带等待分钟与状态", isinstance(lst[0].get("waited_min"), int) and lst[0]["st_cn"] == "等待处理")

print("=== B. 投诉条目按订单标待办 ===")
items = [{"id": 5018, "uid": "14325", "ordersn": "M018", "order_id": 33018},
         {"id": 5020, "uid": "14325", "ordersn": "M020", "order_id": 33020}]
P._cplt_need_flag(items)
check("B1 同订单有待办", items[0]["has_need"] is True)
check("B2 同 uid 不同订单不标", items[1]["has_need"] is False)
check("B3 空列表不报错", P._cplt_need_flag([]) == [])

print("=== C. 工单条目 ===")
acts = P._acts_with_link([{"id": "A0008", "uid": "14325", "type": "manual", "summary": "补发卡密"},
                          {"id": "A0009", "uid": "11449", "type": "send_msg", "summary": "发消息"}])
check("C1 manual 文案", acts[0]["act_cn"] == "只标记已确认，不写任何业务数据", acts[0]["act_cn"])
check("C2 send_msg 文案", acts[1]["act_cn"] == "会给客户发一条消息")
check("C3 同订单投诉排前", bool(acts[0]["cplt"]) and acts[0]["cplt"][0]["id"] == 5018
      and acts[0]["cplt"][0]["same_order"] is True, acts[0]["cplt"])
check("C4 同客户其它订单标 False", any(c["same_order"] is False for c in acts[0]["cplt"]))
check("C5 has_need", acts[0]["has_need"] is True and acts[1]["has_need"] is False)

print("=== D. 单开关 ===")
write_cfg({"aftersale_tier": "conservative", "mode": "live"})
check("D1 默认关", P.sync_get()["auto_close"] is False)
ok, d = P.sync_set(True)
check("D2 可打开", ok and P.sync_get()["auto_close"] is True, d)
ok, d = P.sync_set(None)
check("D3 空值被拒", not ok)
cfg = json.load(open(CFG, encoding="utf-8"))
check("D4 保留其它键", cfg.get("aftersale_tier") == "conservative" and cfg.get("mode") == "live", cfg)
check("D5 counts 透出", isinstance(P.sync_get()["counts"], dict))
P.sync_set(False)

print("=== E. 视图（未结投诉 / 同订单两边都有）===")
v = P.sync_view()
check("E1 open 含两条", sorted([x["complain_id"] for x in v["open"]]) == [5012, 5020],
      [x["complain_id"] for x in v["open"]])
check("E2 both 含 5018", [x["complain_id"] for x in v["both"]] == [5018])
check("E3 counts", v["counts"] == {"open": 2, "both": 1}, v["counts"])

print("=== F. 投诉结单联动（面板层接线）===")
patch("mall_token", lambda force=False: "tok")


def _mall_req(method, path, body=None, tok=None, timeout=25):
    LAST_SEND.update(body or {})
    return {"code": 200}


patch("_mall_req", _mall_req)
write_q(HQ)
write_cfg({"af_sync_auto_close": False})
ok, detail = P.complain_reply(5018, "已为您处理完成", 3)
check("F1 回复成功", ok is True, detail)
check("F2 默认只提示不销账", "该订单还有会话待办" in detail and "已同步销账" not in detail, detail)
check("F3 待办还在", "14325" in read_q())
write_cfg({"af_sync_auto_close": True})
ok, detail = P.complain_reply(5018, "已为您处理完成", 3)
check("F4 开关开才销账", ok and "已同步销账" in detail, detail)
check("F5 待办已销", "14325" not in read_q())
ok, detail = P.complain_reply(5020, "处理中", 2)
check("F6 非结单状态不联动", ok and "销账" not in detail, detail)
P.sync_set(False)

print("=== G. overview 透出 ===")
patch("today_audit", lambda *a, **k: [])
patch("sessions", lambda *a, **k: [])
patch("health", lambda *a, **k: {})
patch("stats", lambda *a, **k: {})
patch("demands", lambda *a, **k: [])
patch("complain_wait", lambda *a, **k: 0)
patch("hist_closed_uids", lambda *a, **k: set())
patch("af_tier_get", lambda *a, **k: {"tier": "conservative"})
patch("ai_auto_get", lambda *a, **k: {"enabled": True})
P.kl.list_pending = lambda *a, **k: []
P.ka.pending = lambda *a, **k: [{"id": "A0008", "uid": "14325", "type": "manual", "summary": "补发卡密"}]
write_q(HQ)
ov = P.overview()
check("G1 open_cplts 存在", len(ov["open_cplts"]) == 3, len(ov.get("open_cplts", [])))
check("G2 待办带订单号", bool(ov["needs"]) and ov["needs"][0].get("ordersn") == "M018",
      ov["needs"][:1])
check("G3 待办带同订单投诉", bool(ov["needs"][0]["cplt"]) and ov["needs"][0]["cplt"][0]["same_order"] is True)
check("G4 工单动作说明", ov["pending_actions"][0]["act_cn"].startswith("只标记"))
check("G5 sync 字段", ov["sync"]["auto_close"] is False, ov["sync"])

print("=== H. 模块不可用兜底 ===")
_old = P.tsy
patch("tsy", None)
check("H1 sync_get 兜底", P.sync_get()["auto_close"] is False and "error" in P.sync_get())
check("H2 sync_set 被拒", P.sync_set(True)[0] is False)
check("H3 视图空", P.sync_view()["counts"] == {})
check("H4 列表仍可用（直查库兜底）", len(P.open_cplts()) == 3)
check("H5 工单仍带动作说明",
      P._acts_with_link([{"id": "A1", "uid": "1", "type": "manual"}])[0]["act_cn"].startswith("只标记"))
patch("tsy", _old)

shutil.rmtree(TMP, ignore_errors=True)
print("\n通过 %d 项，失败 %d 项" % (PASS[0], len(FAIL)))
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  - " + f)
    sys.exit(1)
