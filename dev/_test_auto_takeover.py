#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人工接管自动判断冒烟测试 —— 验证 kefu_ai 的 auto_resume 三件事：

  A) 纯函数：auto_enabled / auto_sec / auto_no_takeover_due / auto_idle_due
  B) 无人接手 -> AI 自动接管（静默分支 & 待办分支），待办保留、标记落盘、通知发出
  C) 人工接手后空闲太久 -> 自动释放（do_release by=auto-idle）+ 接管标记
  D) AI 接管态下再命中退款 -> 走决策包安抚（takeover），不再转人工静默
  E) 真人一回复 -> 标记清除、待办关闭、恢复让位
  F) 总开关关闭 -> 退回原行为（静默/督办安抚，不自动接管）

不碰 MySQL、不碰网络；kw.BASE/ST_DIR 指向临时目录。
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

_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    sys.path.insert(0, ROOT)
    import _test_aftersale as T          # noqa: E402
FAKE, GOODS = T.FAKE, T.GOODS

_TMP = tempfile.mkdtemp(prefix="kefu_ai_auto_")
_STATE, _SENT, _NOTIFIES = {}, [], []
_NOW = [1780000000.0]                    # 可推进的"现在"，用来测超时
_HUMAN = {"rows": []}                    # xinmeng_kefu_log 的假数据（真人回复）


def _kw_load_json(path, default):
    return _STATE.get(path, default)


def _kw_save_json(path, data):
    _STATE[path] = data


def _kw_db_query(sql, db="monkm"):
    s = " ".join((sql or "").split())
    if "xinmeng_kefu_log" in s:
        if "msn_type=1" in s and "order by id desc limit" in s:      # last_human_reply
            rows = sorted(_HUMAN["rows"], key=lambda r: -r[0])[:20]
            return "\n".join("%d\t%d\t%s" % r for r in rows)
        if "msn_type=1" in s and s.startswith("select id from"):     # our_own_reply_exists
            return "\n".join(str(r[0]) for r in _HUMAN["rows"])
        if "ifnull(max(id),0)" in s:
            return "0"
        return ""
    if "xinmeng_member where id=" in s:
        return "1001\t测试客户"
    if "ifnull(max(id),0)" in s:
        return "0"
    return ""


def _kw_ws_send(cfg, uid, msn, mtype=1):
    _SENT.append({"uid": str(uid), "msn": msn, "type": int(mtype)})
    return True, "ok-stub"


def _kw_push(title, body, opts=None):
    _NOTIFIES.append({"title": title, "body": body})
    return True


def _q_both(sql, timeout=25):
    s = " ".join((sql or "").split())
    if "xinmeng_kefu_log" in s:
        return []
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
time.sleep = lambda s: None

# 时间冻结：process_one 里所有 time.time() 都读这个可推进的"现在"
_T = [kw.ST_DIR]                          # 保留引用避免被回收
ka.time.time = lambda: _NOW[0]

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
    def __init__(self, reply="你在哪一步卡住了 说下机型 我帮你按这个思路排查"):
        self.reply = reply
        self.calls = 0
        self.hints = []
        self.tool_names = []

    def chat(self, msgs, tools=None, temperature=0.6, max_tokens=400):
        self.calls += 1
        self.tool_names = [((t or {}).get("function") or {}).get("name") for t in (tools or [])]
        try:
            # hint 挂在最后一条 user 消息尾部（engine.decide 的拼法），不是 system
            for m in msgs:
                c = str(m.get("content") or "")
                if "【系统提醒·售后分析卡】" in c:
                    i = c.index("【系统提醒·售后分析卡】")
                    self.hints.append(c[i:])
                    break
        except Exception:
            pass
        return {"content": self.reply, "tool_calls": []}


class FakeLLMTransfer(FakeLLM):
    """按 engine 契约返回 transfer_to_human 工具调用 -> decide 判为 transfer。"""
    def chat(self, msgs, tools=None, temperature=0.6, max_tokens=400):
        self.calls += 1
        self.tool_names = [((t or {}).get("function") or {}).get("name") for t in (tools or [])]
        return {"content": "", "tool_calls": [{
            "id": "t1", "type": "function",
            "function": {"name": "transfer_to_human",
                         "arguments": json.dumps({"reason": "退款诉求需人工",
                                                  "summary": "客户要退款"},
                                                 ensure_ascii=False)}}]}


def reset():
    _STATE.clear()
    _SENT.clear()
    _NOTIFIES.clear()
    _HUMAN["rows"] = []


def run(acfg, text, llm, uid="1001", trigger_id=100, mt=1, raw=""):
    cfg = {"db": "monkm", "webhook": {"type": "serverchan"}}
    trig = {"id": trigger_id, "uid": uid, "is_tourist": 0, "msn_type": mt,
            "text": text, "raw": raw}
    stats = {"replied": 0, "transfer": 0, "send_fail": 0, "takeover": 0}
    rec = ka.process_one(cfg, acfg, llm, uid, trig, [], {"k1"}, stats)
    return rec, stats


BASE = {"mode": "live", "reply_cooldown_sec": 0, "transfer_silence_sec": 1800,
        "escalation_reply_gap_sec": 1800,
        "transfer_reply": "帅哥 这个我帮你找专人处理下 稍等一下",
        "aftersale_tier": "conservative",
        "auto_resume_enabled": True,
        "auto_resume_no_takeover_sec": 300,
        "auto_resume_idle_sec": 300,
        "auto_resume_quiet_sec": 300}
SESS = {"uid": "1001", "mid": 1001, "is_tourist": 0, "nickname": "测试客户"}
REFUND = "我买的凡人修仙外侧活动码不能用我要退款。换个别的"

# ---------- 组A：纯函数 ----------
check("A1 默认开", ka.auto_enabled({}) is True)
check("A2 显式关(false)", ka.auto_enabled({"auto_resume_enabled": False}) is False)
check("A3 字符串关", ka.auto_enabled({"auto_resume_enabled": "off"}) is False)
check("A4 默认秒数", ka.auto_sec({}, "auto_resume_no_takeover_sec") == 300)
check("A5 自定义秒数", ka.auto_sec({"auto_resume_idle_sec": 120}, "auto_resume_idle_sec") == 120)
check("A6 非法秒数回落", ka.auto_sec({"auto_resume_idle_sec": "abc"}, "auto_resume_idle_sec") == 300)
check("A7 零/负秒数回落", ka.auto_sec({"auto_resume_idle_sec": 0}, "auto_resume_idle_sec") == 300)
check("A8 无起点不到点", ka.auto_no_takeover_due(BASE, 0, now=_NOW[0]) is False)
check("A9 差1秒不到点", ka.auto_no_takeover_due(BASE, _NOW[0] - 299, now=_NOW[0]) is False)
check("A10 到点", ka.auto_no_takeover_due(BASE, _NOW[0] - 300, now=_NOW[0]) is True)
check("A11 空闲到点", ka.auto_idle_due(BASE, _NOW[0] - 400, now=_NOW[0]) is True)
check("A12 空闲未到", ka.auto_idle_due(BASE, _NOW[0] - 100, now=_NOW[0]) is False)


def _seed(p, d):
    _STATE[p] = d


# ---------- 组B：转人工后无人接手 -> 静默分支自动接管 ----------
reset()
_seed(ka.AI_TRANSFER, {"1001": {"ts": _NOW[0] - 600, "until": _NOW[0] + 1200,
                                "reason": "退款"}})
_seed(ka.HUMAN_Q, {"1001": {"uid": "1001", "kind": "transfer", "reason": "退款",
                            "last_msg": "在吗", "ts": _NOW[0] - 600, "tier": 0,
                            "replies": 0, "state": "open"}})
llm = FakeLLM()
rec, stats = run(BASE, "怎么还没人理我", llm)
check("B1 已自动接管标记", "1001" in (_STATE.get(ka.AI_AUTO) or {}))
check("B2 标记类型", ((_STATE.get(ka.AI_AUTO) or {}).get("1001") or {}).get("kind") == "no-takeover")
check("B3 静默已清", "1001" not in (_STATE.get(ka.AI_TRANSFER) or {}))
check("B4 走了 LLM 并回复", llm.calls == 1 and rec and rec.get("sent") is True, _SENT)
check("B5 待办仍在", "1001" in (_STATE.get(ka.HUMAN_Q) or {}))
check("B6 发了接管通知",
      any("AI-自动接管" in n["title"] and "无人接手" in n["body"] for n in _NOTIFIES), _NOTIFIES)
check("B7 不是转人工话术", not _SENT or _SENT[-1]["msn"] != BASE["transfer_reply"])
check("B8 in_charge 字段", rec and rec.get("ai_in_charge") is True)

# ---------- 组C：待办分支（无静默）无人接手 -> 自动接管 ----------
reset()
_seed(ka.HUMAN_Q, {"1001": {"uid": "1001", "kind": "ticket", "reason": "待确认工单",
                            "last_msg": "帮我提交一下", "ts": _NOW[0] - 700, "tier": 0,
                            "replies": 0, "state": "open"}})
llm = FakeLLM()
rec, stats = run(BASE, "提交了吗", llm)
check("C1 自动接管标记", ((_STATE.get(ka.AI_AUTO) or {}).get("1001") or {}).get("kind") == "no-takeover")
check("C2 走了 LLM", llm.calls == 1 and rec and rec.get("action") != "escalate")
check("C3 待办仍留", "1001" in (_STATE.get(ka.HUMAN_Q) or {}))
check("C4 未静默", "1001" not in (_STATE.get(ka.AI_TRANSFER) or {}))

# ---------- 组D：未到点 -> 仍走原督办安抚（不接管） ----------
reset()
_seed(ka.HUMAN_Q, {"1001": {"uid": "1001", "kind": "transfer", "reason": "退款",
                            "last_msg": "在吗", "ts": _NOW[0] - 60, "tier": 0,
                            "replies": 0, "state": "open", "last_reply_ts": 0}})
llm = FakeLLM()
rec, stats = run(BASE, "在吗", llm)
check("D1 未接管", "1001" not in (_STATE.get(ka.AI_AUTO) or {}))
check("D2 走督办安抚", rec is not None and rec.get("action") == "escalate", rec and rec.get("action"))
check("D3 没有走 LLM", llm.calls == 0)

# ---------- 组E：总开关关闭 -> 到点也不接管 ----------
reset()
OFF = dict(BASE, auto_resume_enabled=False)
_seed(ka.HUMAN_Q, {"1001": {"uid": "1001", "kind": "transfer", "reason": "退款",
                            "last_msg": "在吗", "ts": _NOW[0] - 900, "tier": 0,
                            "replies": 0, "state": "open", "last_reply_ts": 0}})
llm = FakeLLM()
rec, stats = run(OFF, "在吗", llm)
check("E1 关闭时不接管", "1001" not in (_STATE.get(ka.AI_AUTO) or {}))
check("E2 走督办安抚", rec is not None and rec.get("action") == "escalate")
check("E3 未走 LLM", llm.calls == 0)

# ---------- 组F：人工接手后空闲太久 -> 自动释放 ----------
reset()
_SEED_SENT = ka.load_sent_ids()
_seed(ka.AI_SENT, {"ids": [str(500)]})            # AI 自己发过的 id 不算真人
_HUMAN["rows"] = [(900, int(_NOW[0] - 600), "来了 我帮你申请下")]   # 真人 10 分钟前说过话
_seed(ka.HUMAN_Q, {"1001": {"uid": "1001", "kind": "transfer", "reason": "退款",
                            "last_msg": "怎么样了", "ts": _NOW[0] - 900, "tier": 0,
                            "replies": 0, "state": "open"}})
llm = FakeLLM()
rec, stats = run(BASE, "怎么样了", llm)
check("F1 自动释放水位", (ka.release_map().get("1001") or {}).get("by") == "auto-idle",
      ka.release_map())
check("F2 接管标记 idle", ((_STATE.get(ka.AI_AUTO) or {}).get("1001") or {}).get("kind") == "idle")
# engine 风格硬闸门可能在答案含价格声称时代查一次商品，故 LLM 调用数允许 >= 1
check("F3 走了 LLM 继续回", llm.calls >= 1 and rec and rec.get("sent") is True, (_SENT, rec and rec.get("sent")))
check("F4 待办已关（真人已处理过）", "1001" not in (_STATE.get(ka.HUMAN_Q) or {}))
check("F5 通知真人空闲", any("AI-自动接管" in n["title"] and "没再说话" in n["body"]
                            for n in _NOTIFIES), _NOTIFIES)

# ---------- 组G：人工刚回复过（未空闲）-> 仍然让位 ----------
reset()
_seed(ka.AI_SENT, {"ids": [str(500)]})
_HUMAN["rows"] = [(900, int(_NOW[0] - 30), "来了 我帮你申请下")]    # 30 秒前刚说过
_seed(ka.HUMAN_Q, {"1001": {"uid": "1001", "kind": "transfer", "reason": "退款",
                            "last_msg": "怎么样了", "ts": _NOW[0] - 900, "tier": 0,
                            "replies": 0, "state": "open"}})
llm = FakeLLMTransfer()                   # 让 LLM 也表态要转人工，验证在真让位时不会走到转人工
rec, stats = run(BASE, "怎么样了", llm)
check("G1 让位时 AI 沉默", rec is not None and rec.get("skip") == "human-replied",
      rec and rec.get("skip"))
check("G2 未发出任何消息（LLM 不得自由发挥）",
      not _SENT and (rec or {}).get("sent") is False,
      (_SENT, rec and rec.get("sent")))
check("G3 未自动释放", "1001" not in ka.release_map())
check("G4 未生成接管标记", "1001" not in (_STATE.get(ka.AI_AUTO) or {}))
# 让位时待办被 hq_close 销账（key 直接移除），不得残留/重建
check("G5 待办已销账（未重新建）", "1001" not in (_STATE.get(ka.HUMAN_Q) or {}),
      _STATE.get(ka.HUMAN_Q))

# ---------- 组H：接管态下再命中退款 -> 决策包安抚，不转人工静默 ----------
reset()
_seed(ka.AI_AUTO, {"1001": {"ts": _NOW[0] - 500, "at": kw.now_str(),
                            "kind": "no-takeover", "note": "AI 已接管"}})
_seed(ka.HUMAN_Q, {"1001": {"uid": "1001", "kind": "transfer", "reason": "退款",
                            "last_msg": "退款", "ts": _NOW[0] - 700, "tier": 0,
                            "replies": 0, "state": "open"}})
llm = FakeLLM(reply="这个我一直在帮你盯着的 已经在走流程了 你放心")
# 用决策类的确定性退款诉求（命中 hard gate 且 route=decision），把接管 hint 分支跑实
rec, stats = run(BASE, "斗战神59包不退换 订单D202610010002 我要退款", llm)
check("H1 走了 LLM（不是沉默）", llm.calls == 1 and rec and rec.get("reply"), rec and rec.get("skip"))
check("H2 无静默", "1001" not in (_STATE.get(ka.AI_TRANSFER) or {}))
# 接管态走 af_takeover_hint：含「人工不在」「不许承诺」「不许把客户推走」
check("H3 提示是接管版",
      bool(llm.hints) and "人工不在" in llm.hints[0]
      and "不许承诺" in llm.hints[0], (llm.hints or [""])[0][:300])
def _has_money_num(t):
    """提示词里不得出现"成本/利润/售价 + 数字 + 元"这类内部金额（纪律句里的"成本"字样允许）。"""
    for seg in re.split(r"[；;]", t):
        if re.search(r"(成本|利润|毛利|进价|售价|实付)\s*[^；。;]{0,4}?\d", seg):
            return True
        if re.search(r"\d+(?:\.\d+)?\s*元", seg):
            return True
    return False


check("H3b 未下发成本数字",
      bool(llm.hints) and not _has_money_num(llm.hints[0]), (llm.hints or [""])[0][:200])
# hint 里可以有"禁止转人工"的纪律句，但不得出现"（建议/走）转人工"这种诱导表述
check("H3c 提示不诱导转人工",
      bool(llm.hints) and "转人工拍板" not in llm.hints[0]
      and "不许再调用转人工" in llm.hints[0],
      (llm.hints or [""])[0][-160:])
# 接管态下 transfer 工具应从工具表里摘掉（否则 LLM 一转人工客户又没人理）
check("H3d 接管态摘掉转人工工具",
      bool(llm.tool_names) and "transfer_to_human" not in llm.tool_names,
      llm.tool_names)
check("H4 待办刷新为 takeover", ((_STATE.get(ka.HUMAN_Q) or {}).get("1001") or {}).get("kind")
      in ("takeover", "transfer"))
check("H5 已发送", rec and rec.get("sent") is True, _SENT)
check("H6 标记保留", "1001" in (_STATE.get(ka.AI_AUTO) or {}))

# ---------- 组I：接管态 + 手动释放（无 auto 标记）再命中退款 -> 也走安抚 ----------
reset()
_seed(ka.AI_RELEASE, {"1001": {"floor_id": 800, "at": kw.now_str(), "by": "panel"}})
llm = FakeLLM(reply="这个我这边继续帮你盯的 有进展立刻同步你")
rec, stats = run(BASE, REFUND, llm)
check("I1 已释放也走安抚", llm.calls == 1 and rec and rec.get("sent") is True, rec and rec.get("skip"))
# 接管态回复必须是 AI 自己写的那句（不是「交给专人跟进」模板，也不是转人工话术）
check("I1b 用 LLM 文本而非模板",
      rec and "帮你盯" in (rec.get("reply") or "") and "专人" not in (rec.get("reply") or ""),
      rec and rec.get("reply"))
check("I2 无静默", "1001" not in (_STATE.get(ka.AI_TRANSFER) or {}))
check("I3 回复成功后登记 in-charge",
      ((_STATE.get(ka.AI_AUTO) or {}).get("1001") or {}).get("kind") == "in-charge",
      _STATE.get(ka.AI_AUTO))

# ---------- 组J：非接管态命中退款 -> 仍按原逻辑静默转人工 ----------
reset()
llm = FakeLLM()
rec, stats = run(BASE, REFUND, llm)
check("J1 建了转人工待办", ((_STATE.get(ka.HUMAN_Q) or {}).get("1001") or {}).get("kind") == "transfer")
check("J2 已静默", "1001" in (_STATE.get(ka.AI_TRANSFER) or {}))
check("J3 发的是安抚话术", _SENT and _SENT[-1]["msn"] == BASE["transfer_reply"], _SENT)
check("J4 未走 LLM 自由发挥", llm.calls == 0 or rec.get("action") == "transfer")

# ---------- 组K：真人一回复即清标记（接管态下） ----------
reset()
_seed(ka.AI_AUTO, {"1001": {"ts": _NOW[0] - 900, "at": kw.now_str(),
                            "kind": "idle", "note": "AI 已接管"}})
_seed(ka.AI_RELEASE, {"1001": {"floor_id": 800, "at": kw.now_str(), "by": "auto-idle"}})
_seed(ka.AI_SENT, {"ids": [str(500)]})
_HUMAN["rows"] = [(1200, int(_NOW[0] - 20), "我来了 这个给你退")]     # 真人刚开口（id>floor）
llm = FakeLLMTransfer()                    # 即便 LLM 想转人工也不该发声
rec, stats = run(BASE, "谢谢", llm)
check("K1 让位给真人", rec is not None and rec.get("skip") == "human-replied", rec and rec.get("skip"))
check("K2 标记已清", "1001" not in (_STATE.get(ka.AI_AUTO) or {}))
check("K3 未生成回复", not _SENT and (rec or {}).get("skip") == "human-replied",
      (_SENT, rec and rec.get("skip"), rec and rec.get("reply")))

# ---------- 组L：last_human_reply 只认真人（排除 AI 自己发的） ----------
reset()
_seed(ka.AI_SENT, {"ids": ["700", "701"]})
_HUMAN["rows"] = [(701, int(_NOW[0] - 10), "ai1"), (700, int(_NOW[0] - 20), "ai2"),
                  (650, int(_NOW[0] - 900), "human-real")]
hr = ka.last_human_reply("1001", {"k1"})
check("L1 跳过 AI 自己发的", hr and hr["id"] == 650, hr)
check("L2 id/ts/text", hr and hr["ts"] == _NOW[0] - 900 and hr["text"] == "human-real", hr)
_HUMAN["rows"] = [(900, int(_NOW[0] - 10), "ai-sent")]
_seed(ka.AI_SENT, {"ids": ["700", "701", "900"]})       # 900 也是 AI 自己发的
check("L3 全是 AI 发的则 None", ka.last_human_reply("1001", {"k1"}) is None)

# ---------- 组M：auto_map/auto_set/auto_clear/ai_in_charge ----------
reset()
ka.auto_set("1001", "no-takeover", "测试")
check("M1 auto_set 落盘", ka.auto_active("1001") and ka.auto_get("1001")["kind"] == "no-takeover")
check("M2 ai_in_charge", ka.ai_in_charge("1001") is True)
ka.auto_clear("1001")
check("M3 clear 后不在接管", ka.auto_active("1001") is False)
check("M4 无标记无释放 -> 非接管", ka.ai_in_charge("1001") is False)
_seed(ka.AI_RELEASE, {"1001": {"floor_id": 10}})
check("M5 仅释放也算接管", ka.ai_in_charge("1001") is True)
check("M6 auto_map 容错(非 dict)", (lambda: (kw.save_json(ka.AI_AUTO, []),
                                            ka.auto_map() == {}))()[1])

print("\n===== kefu_ai 接管自动判断冒烟: %d pass / %d fail =====" % (PASS, FAIL))
if FAILS:
    print("失败项：")
    for f in FAILS:
        print(" -", f)
shutil.rmtree(_TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
