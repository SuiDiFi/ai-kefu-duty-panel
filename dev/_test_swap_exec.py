#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P3 换货双通道执行单测 —— kefu_action.swap_exec（桩化 kefu_watch + ai.datatools，
afguard 用真模块 + 假库）。

覆盖：
  A 会话通道 ship（推商品卡 + 回读校验 + 写台账）
  B 同通道重复被闸门拦下（绝不再发）
  C 换别的商品 → 转人工（同订单只换一次）
  D 投诉通道 ship（reply_fn 注入，发文字说明 + 写台账）
  E 会话已换 → 投诉通道 notice（只发说明，绝不推商品卡）
  F 时长卡 / 订单状态 / 缺订单号 / 无替代品 全部拦下且不发送
  G 回读校验失败 → failed 且不写台账（允许重试）
  H 台账写失败仍提示「去重可能失效」
  I 非法通道 / 缺 uid / 缺 cid / complain 无 reply_fn
不碰 MySQL、不碰网络。
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
_TMP = tempfile.mkdtemp(prefix="swapexec_")

# ---- 假库 ----
DB = {
    "order": (1001, "M20261017001", "微信封号助手（卡密版）", "3", "10000", "55"),
    "goods": {"55": ("55", "微信封号助手（卡密版）", "2.00"),
              "77": ("77", "微信多开助手（卡密版）", "2.20")},
    "log": [], "max_id": 0, "sqls": [],
}
CFG = {"dt_ok": True, "dt_err": False, "fail_send": False, "no_readback": False}
_SENT, _PUSHED, _REPLIED = [], [], []


def _kw_db_query(sql, db="monkm", timeout=30):
    s = " ".join((sql or "").split())
    DB["sqls"].append(s)
    if "ifnull(max(id),0) from xinmeng_kefu_log" in s:
        return str(DB["max_id"])
    if "from xinmeng_kefu_log" in s:
        if CFG["no_readback"]:
            return ""
        return "\n".join("%d\t%s" % (i, m) for i, m in DB["log"])
    if "from xinmeng_order" in s:
        r = DB["order"]
        if not r:
            return ""
        return "\t".join(str(x) for x in r[:5])
    if "from xinmeng_goods" in s:
        for k, v in (DB["goods"] or {}).items():
            if "id=%s " % k in s or s.rstrip().endswith("id=%s" % k):
                return "\t".join(str(x) for x in v)
        if "like" in s:
            for k, v in (DB["goods"] or {}).items():
                return "\t".join(str(x) for x in v)
        return ""
    return ""


def _kw_ws_send(cfg, uid, msn, mtype=1):
    _SENT.append({"uid": str(uid), "msn": str(msn), "type": int(mtype)})
    if CFG["fail_send"]:
        return False, "boom"
    DB["max_id"] += 1
    DB["log"].append((DB["max_id"], str(msn)))
    return True, "ok"


kw = types.ModuleType("kefu_watch")
kw.BASE = _TMP
kw.ST_DIR = os.path.join(_TMP, "state")
kw.db_query = _kw_db_query
kw.ws_send = _kw_ws_send
kw.now_str = lambda: "2026-10-17 09:00:00"
kw.load_json = lambda p, d=None: (json.load(open(p, encoding="utf-8"))
                                  if os.path.exists(p) else d)
kw.save_json = lambda p, d: None
kw.load_cfg = lambda: {}
sys.modules["kefu_watch"] = kw
os.makedirs(os.path.join(_TMP, "state"), exist_ok=True)
os.makedirs(os.path.join(_TMP, "ai", "audit"), exist_ok=True)

# ---- 真 afguard（假库） ----
_spec = importlib.util.spec_from_file_location(
    "ai.afguard", os.path.join(HERE, "_deploy", "ai", "afguard.py"))
ag = importlib.util.module_from_spec(_spec)
sys.modules["ai.afguard"] = ag
_spec.loader.exec_module(ag)
ag.ST_DIR = os.path.join(_TMP, "state")


def _ag_q(sql, timeout=25):
    s = " ".join((sql or "").split())
    if "from xinmeng_order where ordersn=" in s:
        r = DB["order"]
        if not r:
            return []
        return [line.split("\t") for line in "\t".join(str(x) for x in r).split("\n")]
    return []


ag._q = _ag_q

# ---- 假 datatools ----
_fdt = types.ModuleType("ai.datatools")


def _fake_push_goods(sess, goods_id="", keyword="", note=""):
    if CFG["dt_err"]:
        raise RuntimeError("dt boom")
    _PUSHED.append({"sess": dict(sess or {}), "gid": str(goods_id or ""),
                    "kw": str(keyword or ""), "note": str(note or "")})
    if not CFG["dt_ok"]:
        return {"ok": False, "note": "没找到这个商品"}
    ok, _ = kw.ws_send({}, (sess or {}).get("uid", ""), "G" + str(goods_id or keyword or "0"), 4)
    return {"ok": True, "商品": "微信多开助手（卡密版）", "文字已发": True}


_fdt._push_goods = _fake_push_goods
_ai = types.ModuleType("ai")
_ai.datatools = _fdt
_ai.afguard = ag
sys.modules["ai"] = _ai
sys.modules["ai.datatools"] = _fdt

sys.path.insert(0, HERE)
import kefu_action as ka                          # noqa: E402
ka.time.sleep = lambda *a, **k: None

PASS, FAIL = 0, []


def ck(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append("%s %s" % (name, extra))
        print("  FAIL %s %s" % (name, extra))


SN = "M20261017001"
ALT = {"goods_id": "77", "name": "微信多开助手（卡密版）", "cost": 2.2}
ALT2 = {"goods_id": "88", "name": "微信分身助手（卡密版）", "cost": 2.4}
DEF_ORDER = (1001, SN, "微信封号助手（卡密版）", "3", "10000", "55")


def reset(order=None, goods=None, no_order=False):
    if no_order:
        DB["order"] = None
    elif order is None:
        DB["order"] = DEF_ORDER
    else:
        DB["order"] = order
    if goods is not None:
        DB["goods"] = goods
    DB.update({"log": [], "max_id": 0, "sqls": []})
    CFG.update({"dt_ok": True, "dt_err": False, "fail_send": False, "no_readback": False})
    _SENT.clear()
    _PUSHED.clear()
    _REPLIED.clear()
    p = os.path.join(_TMP, "state", "af_swap_ledger.json")
    if os.path.exists(p):
        os.remove(p)


def reply_fn_factory(ok=True):
    def _f(text):
        _REPLIED.append(str(text))
        return (True, "已回复投诉 5010") if ok else (False, "提交失败")
    return _f


# ================= A. 会话通道真发货 =================
print("A. 会话通道 ship")
reset()
ok, d = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手（卡密版）",
                     channel="session", uid="k10000", by="panel",
                     goods="微信封号助手（卡密版）", price="10.50")
ck("A1 执行成功", ok and isinstance(d, dict), d)
ck("A2 mode=ship", (d or {}).get("mode") == "ship", d)
ck("A3 推了商品卡", len(_PUSHED) == 1 and _PUSHED[0]["gid"] == "77", _PUSHED)
ck("A4 会话通道只推卡不另发文本", len(_SENT) == 1 and _SENT[0]["type"] == 4, _SENT)
ck("A5 写台账", ag.find(SN) is not None and (ag.find(SN) or {}).get("channel") == "session")
ck("A6 台账记批准人", (ag.find(SN) or {}).get("by") == "panel")
ck("A7 台账记替代品", (ag.find(SN) or {}).get("alt_name") == "微信多开助手（卡密版）")

# ================= B. 同通道重复 =================
print("B. 同通道重复")
ok2, d2 = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手（卡密版）",
                       channel="session", uid="k10000", goods="微信封号助手（卡密版）")
ck("B1 被拦下", ok2 is False and "已对订单" in str(d2), d2)
ck("B2 没再推商品卡", len(_PUSHED) == 1, _PUSHED)
ck("B3 台账仍只有一行", len(ag.recent(20)) == 1)

# ================= C. 换别的商品 =================
print("C. 换别的商品转人工")
ok3, d3 = ka.swap_exec(ordersn=SN, goods_id="88", alt_name="微信分身助手（卡密版）",
                       channel="complain", cid=5010, reply_fn=reply_fn_factory(),
                       goods="微信封号助手（卡密版）")
ck("C1 被拦下", ok3 is False and "只换一次" in str(d3), d3)
ck("C2 没回复投诉", len(_REPLIED) == 0, _REPLIED)
ck("C3 台账仍一行", len(ag.recent(20)) == 1)

# ================= D. 投诉通道真发货 =================
print("D. 投诉通道 ship")
reset()
ok4, d4 = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手（卡密版）",
                       channel="complain", cid=5010, by="panel",
                       goods="微信封号助手（卡密版）", reply_fn=reply_fn_factory())
ck("D1 执行成功", ok4 and (d4 or {}).get("mode") == "ship", d4)
ck("D2 走投诉回复", len(_REPLIED) == 1, _REPLIED)
ck("D3 回复带订单号", SN in (_REPLIED[0] if _REPLIED else ""), _REPLIED)
ck("D4 回复带商品名", "微信多开助手（卡密版）" in (_REPLIED[0] if _REPLIED else ""))
ck("D5 回复带客服电话", ag.PHONE in (_REPLIED[0] if _REPLIED else ""))
ck("D6 投诉通道不推商品卡", len(_PUSHED) == 0, _PUSHED)
ck("D7 台账 channel=complain", (ag.find(SN) or {}).get("channel") == "complain")

# ================= E. 会话已换 → 投诉 notice =================
print("E. 异通道 notice")
reset()
ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手（卡密版）",
             channel="session", uid="k10000", goods="微信封号助手（卡密版）")
before_push = len(_PUSHED)
ok5, d5 = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手（卡密版）",
                       channel="complain", cid=5010, goods="微信封号助手（卡密版）",
                       reply_fn=reply_fn_factory())
ck("E1 notice 执行成功", ok5 and (d5 or {}).get("mode") == "notice", d5)
ck("E2 绝不推商品卡", len(_PUSHED) == before_push, _PUSHED)
ck("E3 只发说明文字", len(_REPLIED) == 1 and "无需重复提交" in _REPLIED[0], _REPLIED)
ck("E4 台账两行", len(ag.recent(20)) == 2)

# ================= F. 红线全部拦下且不发送 =================
print("F. 红线")
reset()
ok6, d6 = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="7天卡", channel="session",
                       uid="k10000", goods="微信封号助手（卡密版）")
ck("F1 替代品时长卡拦下", ok6 is False and "时长卡" in str(d6), d6)
ok6b, d6b = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手",
                         channel="session", uid="k10000", goods="3天卡")
ck("F2 源商品时长卡拦下", ok6b is False and "时长卡" in str(d6b), d6b)
ck("F3 拦下就不发送", len(_PUSHED) == 0 and len(_SENT) == 0)

for st in ("-1", "0", "4", "5"):
    reset(order=(1001, SN, "微信封号助手", st, "10000", "55"))
    o, dd = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手",
                         channel="session", uid="k10000", goods="微信封号助手")
    ck("F4 订单状态 %s 拦下" % st, o is False and "拒绝执行" in str(dd), dd)
reset()

o, dd = ka.swap_exec(ordersn="", goods_id="77", alt_name="X", channel="session", uid="k1")
ck("F5 缺订单号拦下", o is False and "订单号" in str(dd), dd)
o, dd = ka.swap_exec(ordersn=SN, goods_id="", keyword="", alt_name="",
                     channel="session", uid="k1", goods="微信封号助手")
ck("F6 无替代品拦下", o is False and "替代品" in str(dd), dd)
reset(order=None, no_order=True)
o, dd = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="X", channel="session", uid="k1")
ck("F7 订单查不到拦下", o is False and "查不到" in str(dd), dd)
reset()

# ================= G. 回读失败 =================
print("G. 回读校验失败")
reset()
CFG["no_readback"] = True
o, dd = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手",
                     channel="session", uid="k10000", goods="微信封号助手")
ck("G1 判失败", o is False and "回读" in str(dd), dd)
ck("G2 失败不写台账", ag.find(SN) is None)
reset()

# ================= H. 台账写失败 =================
print("H. 台账写失败")
reset()
_real_save = ag._save
ag._save = lambda d, state_dir=None: (_ for _ in ()).throw(RuntimeError("disk full"))
o, dd = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手",
                     channel="session", uid="k10000", goods="微信封号助手")
ag._save = _real_save
ck("H1 仍返回成功", o is True, dd)
ck("H2 明确提示去重可能失效", "去重可能失效" in str(dd), dd)

# ================= I. 参数校验 =================
print("I. 参数校验")
reset()
o, dd = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="X", channel="wechat", uid="k1")
ck("I1 非法通道拒绝", o is False and "通道不合法" in str(dd), dd)
o, dd = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="X", channel="session", uid="")
ck("I2 会话缺 uid 拒绝", o is False and "会话标识" in str(dd), dd)
o, dd = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="X", channel="complain")
ck("I3 投诉缺 reply_fn 拒绝", o is False and "回复函数" in str(dd), dd)
o, dd = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="X", channel="complain",
                     cid=5010, reply_fn=reply_fn_factory(ok=False))
ck("I4 投诉回复失败判失败", o is False and "投诉回复失败" in str(dd), dd)
ck("I5 失败不写台账", ag.find(SN) is None)

# ================= J. 话术与审计 =================
print("J. 话术与审计")
reset()
ok7, d7 = ka.swap_exec(ordersn=SN, goods_id="77", alt_name="微信多开助手",
                       channel="session", uid="k10000", goods="微信封号助手", price="10.50")
ck("J1 文案带商品名", "微信多开助手" in str((d7 or {}).get("text")), d7)
ck("J2 文案带价格", "10.50" in str((d7 or {}).get("text")), d7)
ck("J3 回执 detail 说得清", "真发货" in str((d7 or {}).get("detail")), d7)
audit_p = os.path.join(_TMP, "ai", "audit", "action_%s.jsonl" %
                       __import__("datetime").datetime.now().strftime("%Y%m%d"))
ck("J4 审计留痕", os.path.exists(audit_p) and "swap_exec" in open(audit_p, encoding="utf-8").read())

shutil.rmtree(_TMP, ignore_errors=True)
print("\n%d passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
