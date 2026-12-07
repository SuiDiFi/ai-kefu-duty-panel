#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kefu_ai 售后分析卡接线冒烟测试 —— 桩化 kefu_watch + 复用 aftersale 假库。

驱动 process_one 全链路，覆盖：
  纯助手函数 / 自助类旁路闸门 / 决策类保守档带卡转人工 / 自动档换货执行 /
  投诉情绪不自动换 / 护栏未过不自动换 / 链路关闭退回原行为 /
  LLM 转人工补跑分析卡 / 换货推送失败落回原流程 / af_refresh 限流。
不碰 MySQL、不碰网络；kw.BASE/ST_DIR 指向临时目录，不写项目外数据。
"""
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "baseline", "kefu_ops"))

# 1) 先静默跑一遍 aftersale 单测：把假库 patch 到 af._q / dt._q
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    sys.path.insert(0, ROOT)
    import _test_aftersale as T          # noqa: E402
FAKE, GOODS = T.FAKE, T.GOODS

# 2) 桩化 kefu_watch（必须在 import kefu_ai 之前注册进 sys.modules）
_TMP = tempfile.mkdtemp(prefix="kefu_ai_wiring_")
_STATE, _SENT, _NOTIFIES = {}, [], []


def _kw_load_json(path, default):
    return _STATE.get(path, default)


def _kw_save_json(path, data):
    _STATE[path] = data


def _kw_db_query(sql, db="monkm"):
    s = " ".join((sql or "").split())
    if "xinmeng_kefu_log" in s:
        return ""                        # 没有真人回复 / 没有 log 记录
    if "xinmeng_member where id=" in s:
        return "1001\t测试客户"           # resolve_session 期望制表符分隔字符串
    if "ifnull(max(id),0)" in s:
        return "0"
    return ""


def _kw_ws_send(cfg, uid, msn, mtype=1):
    _SENT.append({"uid": str(uid), "msn": msn, "type": int(mtype)})
    return True, "ok-stub"


def _kw_push(title, body, opts=None):
    _NOTIFIES.append({"title": title, "body": body})
    return True


# 最近一笔订单：固定成"低利润斗战神"（实付 1.5 - 成本 1.2 = 利润 0.3），
# 让组6 真正命中利润垫护栏失败，而不是靠候选缺失/时长卡排除退化成别的分支。
# 与 aftersale 单测共享的 ORDERS 解耦——那边增删订单不会把这个场景改掉。
_LATEST_ORDER = (7, "D202610160006", 1001, 601, "斗战神59包不退换",
                 "1.5", "1.5", 1, "3", T.H36, T.H36, "0")


def _q_both(sql, timeout=25):
    """af._q / dt._q：假库 + 补 kefu_ai 侧查询形态（kefu_log / push_goods 宽行）。"""
    s = " ".join((sql or "").split())
    if "xinmeng_kefu_log" in s:
        return []
    if "xinmeng_order where uid=" in s:            # 最近订单推断（无订单号的场景）
        return [list(_LATEST_ORDER)]
    if "face_value" in s and "xinmeng_goods where id=" in s:
        m = re.search(r"id=(\d+)", s)
        g = next((x for x in GOODS if int(x[0]) == int(m.group(1))), None)
        return [[g[0], g[1], "", "", g[2], g[3], g[5]]] if g else []
    return FAKE.q(sql, timeout)


kw = types.ModuleType("kefu_watch")
kw.BASE = _TMP
kw.ST_DIR = os.path.join(_TMP, "state")
kw.PAUSE_FILE = os.path.join(kw.ST_DIR, "pause")
kw.EVT_DIR = os.path.join(_TMP, "events")
kw.now_str = lambda: "2026-10-16 12:00:00"
kw.load_json = _kw_load_json
kw.save_json = _kw_save_json
kw.db_query = _kw_db_query
kw.ws_send = _kw_ws_send
kw.push_via_serverchan_skill = _kw_push
kw.load_cfg = lambda: {"db": "monkm", "webhook": {"type": "serverchan"}}
kw.load_kefu_ids = lambda db="monkm": {"k1"}
kw.esc = lambda s: str(s).replace("\\", "\\\\").replace("'", "\\'")
kw.describe = lambda msn, t=1: str(msn)
kw.ts2str = lambda ts: "2026-10-16 12:00:00"
os.makedirs(kw.ST_DIR, exist_ok=True)
sys.modules["kefu_watch"] = kw

sys.path.insert(0, ROOT)
import kefu_ai as ka                      # noqa: E402
from ai import aftersale as af            # noqa: E402
from ai import datatools as dt            # noqa: E402

af._q = _q_both
dt._q = _q_both
# P3：换货闸门也用同一个假库，否则 kefu_ai 自动档会被「闸门不可用」拦掉
from ai import afguard as ag             # noqa: E402
ag._q = _q_both
ag.ST_DIR = _TMP
ag.LEDGER = os.path.join(_TMP, "af_swap_ledger.json")
time.sleep = lambda s: None               # 测试进程内跳过 1.2s 发送间隔

PASS = FAIL = 0
FAILS = []


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append("%s | %s" % (name, extra))
        print("FAIL %s %s" % (name, extra))


class FakeLLM(object):
    def __init__(self, reply="", tool=""):
        self.reply = reply
        self.tool = tool
        self.calls = 0

    def chat(self, msgs, tools=None, temperature=0.6, max_tokens=400):
        self.calls += 1
        if self.tool:
            return {"content": "", "tool_calls": [{
                "id": "t1", "type": "function",
                "function": {"name": self.tool,
                             "arguments": json.dumps(
                                 {"reason": "需要人工核实", "summary": "测试交接"},
                                 ensure_ascii=False)}}]}
        return {"content": self.reply, "tool_calls": []}


def reset():
    _STATE.clear()
    _SENT.clear()
    _NOTIFIES.clear()
    p = os.path.join(os.environ.get("KEFU_ST_DIR", kw.ST_DIR), "aftersale_solved.json")
    if os.path.exists(p):
        os.remove(p)
    # P3：换货台账也要清——否则上一例的换货记录会让下一例被「同订单只换一次」拦掉
    _lp = ag._path()
    if os.path.exists(_lp):
        os.remove(_lp)


def run(acfg, text, llm, uid="1001", trigger_id=100, mt=1, raw=""):
    reset()
    cfg = {"db": "monkm", "webhook": {"type": "serverchan"}}
    trig = {"id": trigger_id, "uid": uid, "is_tourist": 0, "msn_type": mt,
            "text": text, "raw": raw}
    stats = {"replied": 0, "transfer": 0, "send_fail": 0}
    rec = ka.process_one(cfg, acfg, llm, uid, trig, [], {"k1"}, stats)
    return rec, stats


BASE_ACFG = {"mode": "live", "reply_cooldown_sec": 0, "transfer_silence_sec": 1800,
             "transfer_reply": "帅哥 这个我帮你找专人处理下 稍等一下",
             "escalation_reply_gap_sec": 1800}
SESS = {"uid": "1001", "mid": 1001, "is_tourist": 0, "nickname": "测试客户"}

# ---------- 组1：纯助手函数 ----------
check("sn-订单号", ka.af_order_sn("订单D202610010002 给我退款") == "D202610010002")
check("sn-M单号", ka.af_order_sn("M0930453991710809128960") == "M0930453991710809128960")
check("sn-手机号不误抠", ka.af_order_sn("手机号13800138000 退款") == "")
check("sn-空", ka.af_order_sn("") == "" and ka.af_order_sn(None) == "")
check("tier-默认保守", ka.af_tier({}) == "conservative")
check("enabled-默认开", ka.af_enabled({}) is True)
check("enabled-自动", ka.af_enabled({"aftersale_tier": "auto"}) is True)
check("enabled-off", ka.af_enabled({"aftersale_tier": "off"}) is False)
check("lines-无卡空", ka.af_lines(None) == [] and ka.af_lines({}) == [])
_c = {"problem": {"type": "闪退", "self_service": True},
      "order": {"found": False, "note": "没查到订单"},
      "policy": {"basis": "安卓份身 5 天内"}, "route": "self_service",
      "route_reason": "自助类", "suggestion": "飞行模式法",
      "cost": {"cost": 2.0, "cost_field": "cost_value", "paid": 12.0,
               "paid_src": "等级售价", "profit": 10.0},
      "swap": {"ready": True, "alt": {"name": "安卓分身月卡", "cost": 2.8}}}
_l = ka.af_lines(_c)
check("lines-字段", "【问题类型】闪退（自助类）" in _l and "【时效】安卓份身 5 天内" in _l
      and any("换货" in x for x in _l), _l)
_h = ka.af_hint(_c)
check("hint-纪律句", "绝不主动提退款" in _h and "不承诺退款" in _h)
check("hint-无主动退款话术", "还想退" not in _h and "随时说" not in _h)
check("hint-不下发成本", "成本" not in _h and "12" not in _h)
check("hint-无卡空", ka.af_hint(None) == "" and ka.af_hint({}) == "")

# ---------- 组2：自助类旁路闸门（保守档也旁路，只解决问题不提退款） ----------
acfg = dict(BASE_ACFG, aftersale_tier="conservative")
llm = FakeLLM(reply="开飞行模式关WiFi 再打开微信 逐个关功能排查 好了告诉我")
rec, stats = run(acfg, "安卓分身用不了 一直闪退 给我退款", llm)
check("bypass-路由自助", rec["af_route"] == "self_service" and rec["af_bypass"] is True,
      rec.get("af_route"))
check("bypass-命中词记录", rec["hard_kw"] == "退款", rec.get("hard_kw"))
check("bypass-走了LLM", llm.calls >= 1)
check("bypass-发的是解决方案", bool(_SENT) and _SENT[-1]["msn"] == llm.reply, _SENT)
check("bypass-未建待办", "1001" not in (_STATE.get(ka.HUMAN_Q) or {}))
check("bypass-未静默", "1001" not in (_STATE.get(ka.AI_TRANSFER) or {}))
check("bypass-已登记解决", af.solved_recent("1001", state_dir=kw.ST_DIR))
check("bypass-统计", stats["replied"] == 1 and stats["transfer"] == 0, stats)
check("bypass-审计", rec["action"] == "reply" and rec["sent"] is True)

# ---------- 组3：决策类保守档 → 带卡转人工，不自动换 ----------
acfg = dict(BASE_ACFG, aftersale_tier="conservative")
rec, stats = run(acfg, "斗战神59包不退换 订单D202610010002 给我退款", FakeLLM())
check("cons-路由决策", rec["af_route"] == "decision", rec.get("af_route"))
check("cons-未旁路", rec["af_bypass"] is False)
_e = (_STATE.get(ka.HUMAN_Q) or {}).get("1001") or {}
check("cons-待办带卡", _e.get("card", {}).get("route") == "decision")
check("cons-卡含替代品就绪", _e.get("card", {}).get("swap", {}).get("ready") is True)
check("cons-卡含不可退依据", "不退换" in json.dumps(_e.get("card", {}), ensure_ascii=False))
check("cons-已静默", "1001" in (_STATE.get(ka.AI_TRANSFER) or {}))
check("cons-发的是安抚话术", bool(_SENT) and _SENT[-1]["msn"] == acfg["transfer_reply"])
check("cons-通知带分析卡",
      any("AI-转人工" in n["title"] and "【问题类型】" in n["body"] for n in _NOTIFIES))
check("cons-统计", stats["transfer"] == 1 and stats["replied"] == 1, stats)

# ---------- 组4：自动档 → 换货执行，不建待办不静默 ----------
acfg = dict(BASE_ACFG, aftersale_tier="auto")
rec, stats = run(acfg, "斗战神59包不退换 订单D202610010002 给我退款", FakeLLM())
check("auto-动作是换货", rec["action"] == "af-swap", rec["action"])
check("auto-发了卡片+说明", len(_SENT) == 2 and _SENT[0]["type"] == 4
      and _SENT[0]["msn"] == "602" and "给你换个这个" in _SENT[1]["msn"], _SENT)
check("auto-未建待办", "1001" not in (_STATE.get(ka.HUMAN_Q) or {}))
check("auto-未静默", "1001" not in (_STATE.get(ka.AI_TRANSFER) or {}))
check("auto-通知换货", any("AI-自动换货" in n["title"] for n in _NOTIFIES))
check("auto-已登记解决", af.solved_recent("1001", state_dir=kw.ST_DIR))
check("auto-冷却已写", float((_STATE.get(ka.AI_CD) or {}).get("1001", 0)) > 0)
check("auto-统计", stats["replied"] == 1 and stats["transfer"] == 0, stats)

# ---------- 组5：投诉情绪 → 决策类也不自动换 ----------
acfg = dict(BASE_ACFG, aftersale_tier="auto")
rec, stats = run(acfg, "我要投诉你们 顺便退款", FakeLLM())
check("投诉-未换货", rec["action"] == "transfer" and not any(s["type"] == 4 for s in _SENT))
_e = (_STATE.get(ka.HUMAN_Q) or {}).get("1001") or {}
check("投诉-卡标记投诉", _e.get("card", {}).get("complaint") is True)
check("投诉-建了待办", bool(_e))

# ---------- 组6：护栏未过（利润垫不够）→ 自动档也不换；LLM 转人工补跑卡 ----------
acfg = dict(BASE_ACFG, aftersale_tier="auto")
llm6 = FakeLLM(tool="transfer_to_human")
rec, stats = run(acfg, "能退吗 这个", llm6)
check("护栏-未换货", rec["action"] == "transfer" and not any(s["type"] == 4 for s in _SENT))
check("护栏-LLM被调用", llm6.calls >= 1)
_e = (_STATE.get(ka.HUMAN_Q) or {}).get("1001") or {}
check("护栏-补跑了卡", _e.get("card", {}).get("route") == "decision", _e.get("card"))
check("护栏-替代品未就绪", _e.get("card", {}).get("swap", {}).get("ready") is False)
check("护栏-卡里有失败原因", "利润垫" in json.dumps(_e.get("card", {}).get("swap", {}),
                                            ensure_ascii=False))

# ---------- 组7：链路关闭（off）→ 退回纯闸门行为 ----------
acfg = dict(BASE_ACFG, aftersale_tier="off")
llm7 = FakeLLM(reply="不该被调用")
rec, stats = run(acfg, "安卓分身用不了 一直闪退 给我退款", llm7)
check("off-未旁路", rec["af_bypass"] is False and rec["af_route"] == "")
check("off-LLM未调用", llm7.calls == 0)
check("off-直接转人工", rec["action"] == "transfer")
check("off-待办无卡", ((_STATE.get(ka.HUMAN_Q) or {}).get("1001") or {}).get("card") is None)

# ---------- 组8：换货推送失败 → 落回转人工原流程 ----------
acfg = dict(BASE_ACFG, aftersale_tier="auto")
_real_dt = ka.datatools


class _DTFail(object):
    @staticmethod
    def call(name, args, sess):
        return json.dumps({"ok": False, "note": "测试：商品推送失败"}, ensure_ascii=False)


ka.datatools = _DTFail
try:
    rec, stats = run(acfg, "斗战神59包不退换 订单D202610010002 给我退款", FakeLLM())
finally:
    ka.datatools = _real_dt
check("失败-落回transfer", rec["action"] == "transfer", rec["action"])
check("失败-未发卡片", not any(s["type"] == 4 for s in _SENT))
check("失败-安抚话术照发", bool(_SENT) and _SENT[-1]["msn"] == acfg["transfer_reply"])
_e = (_STATE.get(ka.HUMAN_Q) or {}).get("1001") or {}
check("失败-建了待办带卡", _e.get("card", {}).get("route") == "decision")
check("失败-已静默", "1001" in (_STATE.get(ka.AI_TRANSFER) or {}))
check("失败-通知说明", any("自动换货推送失败" in n["body"] for n in _NOTIFIES))
check("失败-统计", stats["transfer"] == 1, stats)

# ---------- 组9：af_refresh 限流刷新 ----------
# 注：桩的 load_json 返回同一可变对象（真实实现每次从盘反序列化，身份必不同），
# 所以这里用"卡片内容是否跟着最新一句重算"来断言，不用身份。
reset()
ka.hq_put("1001", "transfer", "测试", "闪退 退款", 100)
cfg_r = {"aftersale_tier": "conservative", "aftersale_refresh_sec": 600}
ent = ka.hq_all()["1001"]
e1 = ka.af_refresh(cfg_r, "1001", SESS, "还是闪退 到底退不退", ent)
check("refresh-首刷入库", isinstance(e1, dict) and e1.get("card", {}).get("route") == "self_service",
      (e1 or {}).get("card"))
check("refresh-时间戳", float(e1.get("card_ts", 0)) > 0)
_ts1 = e1.get("card_ts")
e2 = ka.af_refresh(cfg_r, "1001", SESS, "链接打不开 退款", e1)
check("refresh-限流内不刷", e2.get("card", {}).get("problem", {}).get("type") == "闪退"
      and e2.get("card_ts") == _ts1, e2.get("card"))
e3 = ka.af_refresh(dict(cfg_r, aftersale_refresh_sec=0), "1001", SESS, "链接打不开 退款", e1)
check("refresh-限流外刷新", e3.get("card", {}).get("problem", {}).get("type") == "链接打不开",
      e3.get("card"))
check("refresh-关闭时不刷",
      ka.af_refresh({"aftersale_tier": "off"}, "1001", SESS, "x", e1) is e1)
check("refresh-无待办不炸", ka.af_refresh(cfg_r, "9999", SESS, "x", {"uid": "9999"}) is not None)

print("\n===== kefu_ai 售后接线冒烟: %d pass / %d fail =====" % (PASS, FAIL))
if FAILS:
    print("失败项：")
    for f in FAILS:
        print(" -", f)
shutil.rmtree(_TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
