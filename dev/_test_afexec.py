#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1 执行器扩容单测 —— resend_card / swap_goods（桩化 kefu_watch + ai.datatools）。

覆盖：白名单扩容 / 提交 / 订单状态拦截 / 无卡密拒绝 / 归属校验 / 卡密文本格式 /
发送失败 / 回读校验失败 / swap_goods 各分支 / confirm-reject 幂等 / 审计留痕。
不碰 MySQL、不碰网络；BASE/ST_DIR 指向临时目录。
"""
import json
import re
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "kefu_action.py")

_TMP = tempfile.mkdtemp(prefix="afexec_")
_STATE, _SENT, _AUDIT = {}, [], []

# ---- 可控假库 ----
DB = {
    "order": None,     # (id, ordersn, goods_name, status, uid)
    "cards": [],       # [(card_no, card_password)]
    "goods": None,     # (id, goods_name, face_value)
    "log": [],         # 回读用：[(id, msn)]
    "max_id": 0,
    "sqls": [],
}
CFG = {"fail_send": False, "dt_ok": True, "dt_ret": None, "dt_err": False}


def _kw_db_query(sql, db="monkm", timeout=30):
    """真实 kefu_watch.db_query 会对整个输出做 strip()——首行前导制表符会被吃掉。
    这里必须复现这个行为，否则测不出「卡号为空导致只剩一列」的坑。"""
    s = " ".join((sql or "").split())
    DB["sqls"].append(s)
    if "ifnull(max(id),0) from xinmeng_kefu_log" in s:
        return str(DB["max_id"])
    if "select id,ifnull(card_no,'')" in s:
        return "\n".join("%d\t%s\t%s" % (i + 1, a, b) for i, (a, b) in enumerate(DB["cards"])).strip()
    if "from xinmeng_order" in s:
        r = DB["order"]
        if not r:
            return ""
        m = re.search(r"uid=(\d+)", s)          # 归属条件
        if m and str(r[4]) != m.group(1):
            return ""
        return "\t".join(str(x) for x in r)
    if "from xinmeng_goods" in s:
        if not DB.get("goods"):
            return ""
        return "\t".join(str(x) for x in DB["goods"])
    if "from xinmeng_kefu_log" in s:
        return "\n".join("%d\t%s" % (i, m) for i, m in DB["log"])
    return ""


def _kw_ws_send(cfg, uid, msn, mtype=1):
    _SENT.append({"uid": str(uid), "msn": msn, "type": int(mtype)})
    if CFG["fail_send"]:
        return False, "boom"
    # 真实链路：发出后回读能查到
    DB["max_id"] += 1
    DB["log"].append((DB["max_id"], str(msn)))
    return True, "ok"


def _kw_now_str():
    return "2026-10-17 05:00:00"


def _kw_load_json(path, default=None):
    """真实行为：从文件读，读不到返回 default（kefu_action._save 直接写文件）。"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _kw_save_json(path, data):
    _STATE[path] = data


def _kw_load_cfg():
    return {"reply": {"ws": {}}}


# 注册假模块（必须在 import kefu_action 之前）
kw = types.ModuleType("kefu_watch")
kw.BASE = _TMP
kw.ST_DIR = os.path.join(_TMP, "state")
kw.db_query = _kw_db_query
kw.ws_send = _kw_ws_send
kw.now_str = _kw_now_str
kw.load_json = _kw_load_json
kw.save_json = _kw_save_json
kw.load_cfg = _kw_load_cfg
sys.modules["kefu_watch"] = kw

os.makedirs(kw.ST_DIR, exist_ok=True)
os.makedirs(os.path.join(_TMP, "ai", "audit"), exist_ok=True)

_fdt = types.ModuleType("ai.datatools")
_fdt._push_goods = None          # 下面赋值
_ai = types.ModuleType("ai")
_ai.datatools = _fdt
sys.modules["ai"] = _ai
sys.modules["ai.datatools"] = _fdt


def _fake_push_goods(sess, goods_id="", keyword="", note=""):
    if CFG["dt_err"]:
        raise RuntimeError("dt boom")
    _PUSHED.append({"sess": dict(sess or {}), "gid": str(goods_id or ""),
                    "kw": str(keyword or ""), "note": str(note or "")})
    if not CFG["dt_ok"]:
        return {"ok": False, "note": "没找到这个商品"}
    gid = str(goods_id or "").strip()
    ok, _ = kw.ws_send({}, (sess or {}).get("uid", ""), gid or "12345", 4)
    return {"ok": True, "商品": "替代品X", "文字已发": True}


_PUSHED = []
_fdt._push_goods = _fake_push_goods

sys.path.insert(0, HERE)
import kefu_action as ka            # noqa: E402

ka.time.sleep = lambda *a, **k: None   # 回读轮询不等真实时间

PASS, FAIL = 0, []


def ck(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append("%s %s" % (name, extra))
        print("  FAIL %s %s" % (name, extra))


def reset(order=None, cards=None, log=None, max_id=0, goods=None):
    DB.update({"order": order, "cards": cards or [], "goods": goods, "log": log or [],
               "max_id": max_id, "sqls": []})
    CFG.update({"fail_send": False, "dt_ok": True, "dt_err": False})
    _SENT.clear()
    _PUSHED.clear()


def mk(atype, uid="u1", payload=None):
    return ka.submit(uid, atype, "测试工单", payload=payload or {}, reason="测试")


# ================= A. 白名单与提交 =================
print("A. 白名单与提交")
ck("A1 白名单4个动作", set(ka.WHITELIST) == {"send_msg", "manual", "resend_card", "swap_goods"},
   str(sorted(ka.WHITELIST)))
ck("A2 非白名单 submit 返回 None", ka.submit("u1", "refund", "x") is None)
ck("A3 submit resend_card", (mk("resend_card", payload={"ordersn": "M1"}) or {}).get("status") == "pending")
ck("A4 submit swap_goods", (mk("swap_goods", payload={"goods_id": "9"}) or {}).get("status") == "pending")
ck("A5 pending 可见", len([x for x in ka.pending() if x["type"] in ("resend_card", "swap_goods")]) == 2)
ck("A6 审计文件已写", any(f.startswith("action_") for f in os.listdir(os.path.join(_TMP, "ai", "audit"))))

# ================= B. resend_card 拒绝路径 =================
print("B. resend_card 拒绝路径")
reset()
it = {"id": "X", "uid": "", "type": "resend_card", "payload": {"ordersn": "M1"}}
ok, d = ka._exec_resend_card(it)
ck("B1 缺 uid", (not ok) and "会话标识" in d, d)

it = {"id": "X", "uid": "u1", "type": "resend_card", "payload": {}}
ok, d = ka._exec_resend_card(it)
ck("B2 缺订单号", (not ok) and "订单号" in d, d)

reset(order=None)
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M404"}})
ck("B3 订单查不到", (not ok) and "查不到" in d, d)

reset(order=(1, "M1", "商品A", "3", "1001"))
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1", "mid": "9999"}})
ck("B4 归属不符被拦", (not ok) and "归属" in d, d)

for st, word in (("-1", "已取消"), ("0", "未付款"), ("4", "已取消"), ("5", "已退款")):
    reset(order=(1, "M1", "商品A", st, "1001"), cards=[("no1", "pw1")])
    ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
    ck("B5 status=%s 拒绝" % st, (not ok) and word in d, d)

reset(order=(1, "M1", "商品A", "3", "1001"), cards=[])
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
ck("B9 无卡密拒绝", (not ok) and "未发货" in d, d)
ck("B10 无卡密不发消息", not _SENT)

reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("", "")])
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
ck("B11 两栏全空视为无卡密", (not ok) and "查不到" in d, d)

# ================= C. resend_card 成功路径 =================
print("C. resend_card 成功路径")
reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("NO123", "PW456")])
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
ck("C1 有卡密成功", ok, d)
ck("C2 文本含卡号", "NO123" in str(_SENT[0]["msn"] if _SENT else ""), str(_SENT))
ck("C3 文本含卡密", "PW456" in str(_SENT[0]["msn"] if _SENT else ""), str(_SENT))
ck("C4 文本是 type=1 文本", _SENT and _SENT[0]["type"] == 1, str(_SENT))

reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("", "PWONLY")])
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
ck("C5 只有卡密也发", ok and "PWONLY" in str(_SENT[0]["msn"]), str(_SENT))
ck("C6 只有卡密不含空卡号", "卡号" not in str(_SENT[0]["msn"]), str(_SENT))

reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("A1", "B1"), ("A2", "B2")])
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
blob = str(_SENT[0]["msn"]) if _SENT else ""
ck("C7 多条都发", ok and "B1" in blob and "B2" in blob, blob)

reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("A1", "B1")])
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
blob = str(_SENT[0]["msn"]) if _SENT else ""
ck("C8 无标点（日常档）", ("。" not in blob) and ("，" not in blob), blob)
ck("C9 长度≤400", len(blob) <= 400, str(len(blob)))
ck("C10 回执含订单号", "M1" in d, d)

reset(order=(1, "M1", "商品A", "1", "1001"), cards=[("A1", "B1")])
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1", "mid": "1001"}})
ck("C11 status=1 已付可补发", ok, d)

# 发送失败
reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("A1", "B1")])
CFG["fail_send"] = True
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
ck("C12 ws_send 失败→失败", (not ok) and "发送失败" in d, d)

# 回读不到
reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("A1", "B1")])
_orig_ws = kw.ws_send


def _ws_no_log(cfg, uid, msn, mtype=1):
    _SENT.append({"uid": str(uid), "msn": msn, "type": int(mtype)})
    return True, "ok"          # 返回成功但没落库


kw.ws_send = _ws_no_log
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
kw.ws_send = _orig_ws
ck("C13 回读不到→判失败", (not ok) and "回读" in d, d)

# ================= D. swap_goods =================
print("D. swap_goods")
reset()
ok, d = ka._exec_swap_goods({"uid": "", "payload": {"goods_id": "9"}})
ck("D1 缺 uid", (not ok) and "会话标识" in d, d)

ok, d = ka._exec_swap_goods({"uid": "u1", "payload": {}})
ck("D2 缺商品", (not ok) and "替代商品" in d, d)

reset()
CFG["dt_err"] = True
ok, d = ka._exec_swap_goods({"uid": "u1", "payload": {"goods_id": "9"}})
ck("D3 推送异常被吞", (not ok) and "异常" in d, d)

reset()
CFG["dt_ok"] = False
ok, d = ka._exec_swap_goods({"uid": "u1", "payload": {"goods_id": "9"}})
ck("D4 推送失败", (not ok) and "推送失败" in d, d)

reset()
ok, d = ka._exec_swap_goods({"uid": "u1", "payload": {"goods_id": "777", "note": "给你换个这个"}})
ck("D5 成功", ok, d)
ck("D6 note 已透传", _PUSHED and _PUSHED[0]["note"] == "给你换个这个", str(_PUSHED))
ck("D7 goods_id 已透传", _PUSHED and _PUSHED[0]["gid"] == "777", str(_PUSHED))
ck("D8 sess 带 uid", _PUSHED and _PUSHED[0]["sess"].get("uid") == "u1", str(_PUSHED))

reset()
ok, d = ka._exec_swap_goods({"uid": "u1", "payload": {"keyword": "替代品X"}})
ck("D9 只用 keyword 也行", ok, d)

reset()
_orig_ws2 = kw.ws_send
kw.ws_send = _ws_no_log
ok, d = ka._exec_swap_goods({"uid": "u1", "payload": {"goods_id": "777"}})
kw.ws_send = _orig_ws2
ck("D10 回读不到→判失败", (not ok) and "回读" in d, d)

# ================= E. confirm / reject / 幂等 =================
print("E. confirm / reject / 幂等")
reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("A1", "B1")])
it = mk("resend_card", uid="u9", payload={"ordersn": "M1"})
ok, d = ka.confirm(it["id"])
ck("E1 confirm 全流程成功", ok, str(d))
ck("E2 状态 executed", ka.get(it["id"])["status"] == "executed")
ck("E3 executed_at 有值", bool(ka.get(it["id"])["executed_at"]))
ck("E4 不可重复确认", ka.confirm(it["id"])[0] is False)

reset(order=(1, "M1", "商品A", "5", "1001"), cards=[("A1", "B1")])
it = mk("resend_card", uid="u8", payload={"ordersn": "M1"})
ok, d = ka.confirm(it["id"])
ck("E5 执行失败→failed", (not ok) and ka.get(it["id"])["status"] == "failed", str(d))
ck("E6 failed 不填 executed_at", not ka.get(it["id"])["executed_at"])

it = mk("manual", uid="u7")
ok, d = ka.confirm(it["id"])
ck("E7 manual 仍可用", ok and "人工" in d, d)

it = mk("send_msg", uid="u6", payload={"text": ""})
ok, d = ka.confirm(it["id"])
ck("E8 send_msg 空文本中止", (not ok) and "为空" in d, d)

it = mk("manual", uid="u5")
ok, d = ka.reject(it["id"], note="已人工处理")
ck("E9 reject 成功", ok and ka.get(it["id"])["status"] == "rejected")
ck("E10 reject 留 note", ka.get(it["id"]).get("note") == "已人工处理")
ck("E11 reject 后不可再确认", ka.confirm(it["id"])[0] is False)
ck("E12 未知工单", ka.confirm("NOPE")[0] is False)

ok, d = ka.execute({"type": "refund", "payload": {}})
ck("E13 未知动作拒绝", (not ok) and "白名单" in d, d)

it = mk("resend_card", uid="u4", payload={"ordersn": "M1"})
reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("A1", "B1")])
ok, d = ka.confirm(it["id"], by="panel")
ck("E14 by=panel 留痕", ok and ka.get(it["id"])["decided_by"] == "panel")

# ================= F. 回归：strip 吃前导 tab / precheck / 异常兜底 =================
print("F. 回归：首列空 / precheck / 异常兜底")
# F1 卡号为空（线上真实补过单的订单就是这种）——曾因此 IndexError 崩掉面板 API
reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("", "PWONLY2")])
ok, d = ka._exec_resend_card({"uid": "u1", "payload": {"ordersn": "M1"}})
ck("F1 卡号为空不再崩", ok and "PWONLY2" in str(_SENT[0]["msn"] if _SENT else ""), str(d))

reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("NO", "PW")])
p = ka.precheck({"type": "resend_card", "payload": {"ordersn": "M1"}})
ck("F2 precheck 可重发", p.get("结论", "").startswith("可重发"), str(p))
ck("F3 precheck 带卡密条数", p.get("卡密条数") == 1, str(p))

reset(order=(1, "M1", "商品A", "3", "1001"), cards=[])
p = ka.precheck({"type": "resend_card", "payload": {"ordersn": "M1"}})
ck("F4 precheck 无卡密判未发货", "未发货" in p.get("结论", ""), str(p))

reset(order=None)
p = ka.precheck({"type": "resend_card", "payload": {"ordersn": "M404"}})
ck("F5 precheck 查不到", "拒绝" in p.get("结论", ""), str(p))

reset(goods=(1, "替代品X", "12.00"))
p = ka.precheck({"type": "swap_goods", "payload": {"goods_id": "777"}})
ck("F6 precheck swap 有商品名", p.get("替代品") == "替代品X" and p.get("售价") == "12.00", str(p))

reset(goods=None)
p = ka.precheck({"type": "swap_goods", "payload": {"goods_id": "777"}})
ck("F7 precheck swap 下架", "拒绝" in p.get("结论", ""), str(p))

reset()
p = ka.precheck({"type": "swap_goods", "payload": {"keyword": "某个商品"}})
ck("F8 precheck swap keyword", p.get("替代品") == "某个商品", str(p))

reset(order=(1, "M1", "商品A", "3", "1001"), cards=[("NO", "PW")])
it = mk("resend_card", uid="u3", payload={"ordersn": "M1"})
_orig_exec = ka.execute


def _boom(item, ov=None):
    raise RuntimeError("boom")


ka.execute = _boom
ok, d = ka.confirm(it["id"])
ka.execute = _orig_exec
ck("F9 执行器异常不冒泡", (not ok) and "异常" in d, str(d))
ck("F10 异常标 failed", ka.get(it["id"])["status"] == "failed")
ck("F11 异常不留 executed_at", not ka.get(it["id"])["executed_at"])

print()
print("通过 %d 项，失败 %d 项" % (PASS, len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  - " + f)
shutil.rmtree(_TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
