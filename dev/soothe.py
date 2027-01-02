#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
soothe.py — PR-D 人工待办让位期「自动安抚」引擎（固定模板，不调 LLM）

店主 2027-01-01 批准口径（运营店长转发）：
  * 开启；固定模板（如「已收到，正在优先处理」）；每客户消息最多 1 条、
    每 24h 最多 3 条；发送成功把 log id 写入 state/ai_sent_ids.json；
    不解除 AI 让位、不清人工待办队列。
  * 只做「已收到」确认，不承诺处理结果、时效、退款/换货，不调 LLM 现场生成。
  * 由 kefu_duty.py（systemd timer 每 10 分钟）扫描人工队列时调用
    soothe_if_due(cfg, uid, e, now)：即使客户不再发新消息，超时后也能安抚。

触发条件（全部满足才发，见方案 3.3）：
  1) 开关 auto_soothe_enabled 打开（代码默认 True=店主已批准开启；ai/config.json
     写 false/0/off 可热关闭）且未命中 state/pause 急停；
  2) 工单仍在人工队列且 status ∈ unclaimed / claimed / waiting_owner
     （resolved/cancelled 不发）；
  3) 距该工单最后一条客户消息 ≥ 首响 due（普通 10 分钟 / 资金（含待店主决策）
     5 分钟，可配）；
  4) 自该条客户消息之后，xinmeng_kefu_log 中没有任何客服侧出站（真人 or AI/其他
     坐席文本都算）——DB 查询失败一律保守跳过；
  5) 同一条客户消息最多 1 条；同一工单 24h 滑动窗最多 3 条；两次安抚间隔 ≥ 15 分钟；
  6) 时段沿用 sla_push 规则：工作时段 09:00–23:00 正常，夜间（23:00–09:00）只对
     资金类发，普通类顺延到次日 09:00（不记失败/不占频次）。

边界（红线）：
  * 发送复用现有对客 WS 通道 kw.ws_send(cfg, uid, SOOTHE_TEXT)（与 AI 同一出口）；
  * 成功后只追加工单字段 soothe_count/last_soothe_ts/last_soothe_msg_id/soothe_msg_id/
    soothe_hist，并写 ai_sent_ids.json 与 ai/audit/ai_YYYYMMDD.jsonl（action=soothe）；
  * 不清 AI 让位/静默（ai_transfer/ai_auto/ai_release）、不改工单 status/assignee/
    lock_ver/escalate_level/tier、不写 human_queue 以外文件、不写商城库；
  * 安抚不算真人接管：id 记入 ai_sent_ids.json 后 kefu_ai.our_own_reply_exists 与
    kefu_duty.human_takeover 均按「自己人」忽略；真人后续回复仍按原逻辑销账。
"""
import datetime
import json
import os
import time

try:
    import kefu_watch as kw  # noqa: E402
except Exception:  # pragma: no cover - 线上必有 kefu_watch；单测会注入 stub
    kw = None
try:
    import sla_engine as _se  # noqa: E402  PR-B：复用 ai/config.json 读取与时段规则
except Exception:  # pragma: no cover
    _se = None
try:
    import queue_sla as _qs  # noqa: E402
except Exception:  # pragma: no cover
    _qs = None

# 店主批准/定稿的固定安抚话术（PR-D 报告「话术定稿」一节与本常量一致）；
# 只确认已收到并提示可补充订单号/截图，不承诺处理结果、时效、退款或换货。
SOOTHE_TEXT = "您好，您的消息已收到，正在优先处理，请稍候；如有订单号或截图可先补充，方便专员尽快核对。"

# ai/config.json 可热配项（缺省值即批准口径）
DEFAULTS = {
    "auto_soothe_enabled": True,             # 店主已批准开启；写 false 可热关闭
    "auto_soothe_first_due_normal_sec": 600,  # 普通：距最后一条客户消息 10 分钟
    "auto_soothe_first_due_money_sec": 300,   # 资金/待店主决策：5 分钟
    "auto_soothe_min_interval_sec": 900,      # 两次安抚间隔 ≥ 15 分钟
    "auto_soothe_daily_max": 3,               # 同一工单 24h 滑动窗最多 3 条
    "auto_soothe_record_wait_sec": 1.2,       # 发送后等站点落库再回捞 log id（同 AI）
}
WINDOW_SEC = 24 * 3600
PER_MSG_MAX = 1
SENT_MAX = 3000
HIST_MAX = 20
OK_STATUSES = ("unclaimed", "claimed", "waiting_owner")


def _now(now=None):
    try:
        return float(now) if now is not None else time.time()
    except Exception:
        return time.time()


def _now_str():
    fn = getattr(kw, "now_str", None)
    if callable(fn):
        try:
            return fn()
        except Exception:
            pass
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _base():
    return getattr(kw, "BASE", "/root/kefu_ops") if kw is not None else "/root/kefu_ops"


def _st():
    return getattr(kw, "ST_DIR", os.path.join(_base(), "state")) if kw is not None else "/root/kefu_ops/state"


def _sent_file():
    return os.path.join(_st(), "ai_sent_ids.json")


def _hq_file():
    return os.path.join(_st(), "human_queue.json")


def _audit_file():
    return os.path.join(_base(), "ai", "audit", "ai_%s.jsonl" % datetime.datetime.now().strftime("%Y%m%d"))


def _bool(v, default=True):
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("false", "0", "off", "no", "关闭", "disable", "disabled")


def _pos_int(v, default, lo=0):
    try:
        n = int(v)
    except Exception:
        n = int(default)
    return n if n >= lo else int(default)


def load_acfg(acfg=None):
    """读 ai/config.json（热读）；显式传入 dict 优先。失败返回 {} 走默认值。"""
    if isinstance(acfg, dict):
        return acfg
    try:
        if _se is not None and hasattr(_se, "load_ai_cfg"):
            d = _se.load_ai_cfg()
            return d if isinstance(d, dict) else {}
    except Exception:
        pass
    return {}


def settings(acfg=None):
    """合并默认值 ← ai/config.json，返回规范化的安抚参数。"""
    a = load_acfg(acfg)
    out = {
        "enabled": _bool(a.get("auto_soothe_enabled", DEFAULTS["auto_soothe_enabled"]), True),
        "due_normal": _pos_int(a.get("auto_soothe_first_due_normal_sec"),
                               DEFAULTS["auto_soothe_first_due_normal_sec"], 0),
        "due_money": _pos_int(a.get("auto_soothe_first_due_money_sec"),
                              DEFAULTS["auto_soothe_first_due_money_sec"], 0),
        "min_interval": _pos_int(a.get("auto_soothe_min_interval_sec"),
                                 DEFAULTS["auto_soothe_min_interval_sec"], 0),
        "daily_max": _pos_int(a.get("auto_soothe_daily_max"),
                              DEFAULTS["auto_soothe_daily_max"], 1),
    }
    try:
        out["record_wait"] = max(0.0, float(a.get("auto_soothe_record_wait_sec",
                                                    DEFAULTS["auto_soothe_record_wait_sec"])))
    except Exception:
        out["record_wait"] = float(DEFAULTS["auto_soothe_record_wait_sec"])
    return out


def soothe_enabled(acfg=None):
    return bool(settings(acfg).get("enabled"))


def risk_class(e):
    """与 queue_sla.sla_class 同口径：risk=money 或 needs_owner_decision → money。"""
    it = e or {}
    try:
        if _qs is not None:
            return _qs.sla_class(it)
    except Exception:
        pass
    if str(it.get("risk") or "normal").strip().lower() == "money":
        return "money"
    return "money" if bool(it.get("needs_owner_decision")) else "normal"


def pause_present():
    try:
        p = getattr(kw, "PAUSE_FILE", None) or os.path.join(_st(), "pause")
        return os.path.exists(p)
    except Exception:
        return False


def _time_ok(now, risk):
    """工作时段 09:00–23:00 正常；夜间仅资金类（复用 sla_engine.allow_push）。"""
    try:
        if _se is not None and hasattr(_se, "allow_push"):
            return bool(_se.allow_push(now=now, risk=risk))
    except Exception:
        pass
    h = time.localtime(now).tm_hour
    if 9 <= h < 23:
        return True
    return str(risk or "").lower() == "money"


# ---------------------------------------------------------------- 数据库（只读）

def _esc(s):
    fn = getattr(kw, "esc", None)
    if callable(fn):
        return fn(str(s))
    return str(s).replace("\\", "\\\\").replace("'", "\\'")


def _query(sql, db_query=None):
    fn = db_query if db_query is not None else getattr(kw, "db_query", None)
    if not callable(fn):
        return None
    try:
        return fn(sql)
    except Exception:
        return None


def _kefu_in(kefu_ids):
    kids = [str(x) for x in (kefu_ids or []) if str(x or "").strip()]
    if not kids:
        return ""
    return ",".join("'%s'" % _esc(x) for x in kids)


def _first_int(out):
    try:
        if out is None:
            return 0
        s = str(out).strip()
        if not s:
            return 0
        return int(float(s.split("\n")[0].strip() or 0))
    except Exception:
        return 0


def last_customer_msg_id(uid, kefu_ids, db_query=None):
    """最后一条客户→坐席文本的消息 log id（只读）；查不到/失败返回 0。"""
    kin = _kefu_in(kefu_ids)
    if not kin:
        return 0
    sql = ("select ifnull(max(id),0) from xinmeng_kefu_log where uid='%s' and to_uid in (%s) "
           "and msn_type=1" % (_esc(uid), kin))
    return _first_int(_query(sql, db_query))


def outbound_after(uid, since_id, kefu_ids, db_query=None):
    """since_id 之后是否有任意客服侧出站文本（真人/AI/坐席都算）。
    返回 True/False；数据库查询失败返回 None（调用方保守跳过）。"""
    kin = _kefu_in(kefu_ids)
    try:
        since_id = int(since_id or 0)
    except Exception:
        since_id = 0
    if not kin or since_id <= 0:
        return None
    sql = ("select id from xinmeng_kefu_log where uid in (%s) and to_uid='%s' "
           "and msn_type=1 and id > %d order by id asc limit 1" % (kin, _esc(uid), since_id))
    out = _query(sql, db_query)
    if out is None:
        return None
    return bool(str(out).strip())


def lookup_sent_log_id(uid, since_id, kefu_ids, db_query=None):
    """发送成功后回捞本条安抚的 log id：优先按相同文本精确匹配；查不到回退 max(id)。"""
    kin = _kefu_in(kefu_ids)
    if not kin:
        return 0
    try:
        since_id = int(since_id or 0)
    except Exception:
        since_id = 0
    sql = ("select id from xinmeng_kefu_log where uid in (%s) and to_uid='%s' and msn_type=1 "
           "and id > %d and msn='%s' order by id desc limit 1"
           % (kin, _esc(uid), since_id, _esc(SOOTHE_TEXT)))
    mid = _first_int(_query(sql, db_query))
    if mid > 0:
        return mid
    sql2 = ("select ifnull(max(id),0) from xinmeng_kefu_log where uid in (%s) and to_uid='%s' "
            "and msn_type=1 and id > %d" % (kin, _esc(uid), since_id))
    return _first_int(_query(sql2, db_query))


# ---------------------------------------------------------------- ai_sent_ids / 审计

def _load_sent_ids():
    fn = getattr(kw, "load_json", None)
    d = {"ids": []}
    if callable(fn):
        try:
            d = fn(_sent_file(), {"ids": []})
        except Exception:
            d = {"ids": []}
    if isinstance(d, list):
        ids = list(d)
    elif isinstance(d, dict):
        ids = list(d.get("ids") or [])
    else:
        ids = []
    return [str(x) for x in ids]


def add_sent_id(log_id):
    """把安抚消息 log id 追加到 state/ai_sent_ids.json（与 AI/BOT 同一文件，去重，保留最近 3000）。"""
    try:
        log_id = int(log_id)
    except Exception:
        return False
    if log_id <= 0:
        return False
    ids = _load_sent_ids()
    if str(log_id) in ids:
        return True
    ids.append(str(log_id))
    ids = ids[-SENT_MAX:]
    fn = getattr(kw, "save_json", None)
    if callable(fn):
        fn(_sent_file(), {"ids": ids})
    else:
        tmp = _sent_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ids": ids}, f, ensure_ascii=False)
        os.replace(tmp, _sent_file())
    return True


def _audit(rec):
    try:
        p = _audit_file()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        r = dict(rec or {})
        r["at"] = _now_str()
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 客户消息时间 / 频次

def customer_ts(e):
    """该工单最后一条客户消息的时间（unix 秒）：优先 seen_ts（hq_put/hq_touch 写入），
    其次 last_customer_msg_at/updated_at，最后退回工单创建 ts。"""
    it = e or {}
    try:
        v = float(it.get("seen_ts") or 0)
    except Exception:
        v = 0.0
    if v > 0:
        return v
    for key in ("last_customer_msg_at", "updated_at", "at"):
        s = it.get(key)
        if s:
            if _qs is not None:
                t = _qs.parse_ts(s)
            else:
                try:
                    t = time.mktime(time.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    t = 0.0
            if t > 0:
                return t
    try:
        return float(it.get("ts") or 0)
    except Exception:
        return 0.0


def _hist(e, now):
    """返回 24h 滑动窗内的成功安抚时间戳列表（int 秒，升序去重截断）。"""
    raw = e.get("soothe_hist") if isinstance(e, dict) else None
    out = []
    if isinstance(raw, (list, tuple)):
        for x in raw:
            try:
                t = int(x)
            except Exception:
                continue
            if t > 0 and 0 <= now - t < WINDOW_SEC:
                out.append(t)
    if not out and isinstance(e, dict):
        try:
            last = int(e.get("last_soothe_ts") or 0)
        except Exception:
            last = 0
        if last > 0 and 0 <= now - last < WINDOW_SEC:
            out.append(last)
    return sorted(set(out))[-HIST_MAX:]


def _result(status, **kw2):
    d = {"ok": False, "status": status}
    d.update(kw2)
    return d


# ---------------------------------------------------------------- 主入口

def soothe_if_due(cfg, uid, e, now=None, kefu_ids=None, acfg=None, dry_run=False,
                  ws_send=None, db_query=None, sleep_fn=None):
    """PR-D 自动安抚：满足全部条件则发 1 条固定模板并记账（成功才写状态）。

    返回 {"ok":bool, "status": sent|disabled|paused|dry_run|not_due|night|skip|failed, ...}；
    成功时就地更新 e（soothe_count/last_soothe_ts/last_soothe_msg_id/soothe_msg_id/soothe_hist），
    不改 e 的任何状态/归属/锁字段；不抛异常。
    """
    try:
        now = _now(now)
        uid = str(uid or "").strip()
        if not uid or not isinstance(e, dict):
            return _result("skip", reason="bad_arg")
        if pause_present() and not dry_run:
            return _result("paused")
        s = settings(acfg)
        if not s["enabled"]:
            return _result("disabled")
        st = str(e.get("status") or "unclaimed").strip().lower()
        if st not in OK_STATUSES:
            return _result("skip", reason="bad_status", ticket_status=st)
        if cfg is None:
            cfg = {}
        if kefu_ids is None:
            fn = getattr(kw, "load_kefu_ids", None)
            try:
                kefu_ids = fn() if callable(fn) else []
            except Exception:
                kefu_ids = []
        if not _kefu_in(kefu_ids):
            return _result("skip", reason="no_kefu_ids")
        risk = risk_class(e)

        # 该工单最后一条客户消息（优先队列记录 msg_id；缺失时只读回查 DB，查不到跳过）
        try:
            msg_id = int(e.get("msg_id") or 0)
        except Exception:
            msg_id = 0
        if msg_id <= 0:
            msg_id = last_customer_msg_id(uid, kefu_ids, db_query=db_query)
        if msg_id <= 0:
            return _result("skip", reason="no_msg_id")
        cts = customer_ts(e)
        if cts <= 0:
            return _result("skip", reason="no_customer_ts")
        due_sec = s["due_money"] if risk == "money" else s["due_normal"]
        waited = now - cts
        if waited < due_sec:
            return _result("not_due", risk=risk, due_in=int(due_sec - waited), msg_id=msg_id)
        # 工作时段 09:00–23:00 正常；夜间仅资金类（普通类顺延，不记失败/不占频次）
        if not _time_ok(now, risk):
            return _result("night", risk=risk, msg_id=msg_id)
        # 同一条客户消息最多 1 条（防御：即使 DB 尚未看到我们的上一条）
        try:
            last_msg_soothed = int(e.get("soothe_msg_id") or 0)
        except Exception:
            last_msg_soothed = 0
        if last_msg_soothed > 0 and msg_id <= last_msg_soothed:
            return _result("skip", reason="same_msg", risk=risk, msg_id=msg_id)
        # 自该条客户消息后没有任何客服侧出站（真人/AI/坐席都算；DB 失败保守跳过）
        out = outbound_after(uid, msg_id, kefu_ids, db_query=db_query)
        if out is None:
            return _result("skip", reason="db_unavailable", risk=risk, msg_id=msg_id)
        if out:
            return _result("skip", reason="agent_replied", risk=risk, msg_id=msg_id)
        # 频次：24h 滑动窗 ≤ daily_max；两次间隔 ≥ min_interval
        hist = _hist(e, now)
        if len(hist) >= s["daily_max"]:
            return _result("skip", reason="daily_max", risk=risk, msg_id=msg_id, count_24h=len(hist))
        last_ts = hist[-1] if hist else 0
        if last_ts > 0 and (now - last_ts) < s["min_interval"]:
            return _result("skip", reason="interval", risk=risk, msg_id=msg_id,
                           retry_in=int(s["min_interval"] - (now - last_ts)))
        if dry_run:
            return _result("dry_run", risk=risk, msg_id=msg_id,
                           count_24h=len(hist), waited_sec=int(waited))

        send_fn = ws_send if ws_send is not None else getattr(kw, "ws_send", None)
        if not callable(send_fn):
            return _result("skip", reason="no_ws_send")
        try:
            ok, detail = send_fn(cfg, uid, SOOTHE_TEXT)
        except Exception as ex:
            ok, detail = False, "%s: %s" % (type(ex).__name__, ex)
        if not ok:
            return _result("failed", risk=risk, msg_id=msg_id, error=str(detail or "")[:120])

        # 发送成功：回捞 log id（优先文本匹配；最多尝试 3 次）并写 ai_sent_ids
        slp = sleep_fn if sleep_fn is not None else time.sleep
        wait = s.get("record_wait", 1.2)
        log_id = 0
        for attempt in range(3):
            try:
                if wait and wait > 0:
                    slp(wait)
            except Exception:
                pass
            log_id = lookup_sent_log_id(uid, msg_id, kefu_ids, db_query=db_query)
            if log_id > 0:
                break
        recorded = add_sent_id(log_id) if log_id > 0 else False

        # 记账：只增安抚统计字段；status/assignee/lock_ver/tier/escalate_level 等一概不动
        new_hist = (hist + [int(now)])[-HIST_MAX:]
        e["soothe_count"] = int(e.get("soothe_count") or 0) + 1
        e["last_soothe_ts"] = int(now)
        e["last_soothe_msg_id"] = int(log_id)
        e["soothe_msg_id"] = int(msg_id)
        e["soothe_hist"] = new_hist
        _audit({"uid": uid, "action": "soothe", "template": "auto_soothe",
                "msg_id": int(msg_id), "log_id": int(log_id), "risk": risk,
                "soothe_count": e["soothe_count"], "recorded": bool(recorded)})
        return {"ok": True, "status": "sent", "risk": risk, "msg_id": int(msg_id),
                "log_id": int(log_id), "recorded": bool(recorded),
                "count": e["soothe_count"], "count_24h": len(new_hist), "entry": e}
    except Exception as ex:  # 兜底：自动安抚任何异常都不得影响督办主流程
        return _result("error", error="%s: %s" % (type(ex).__name__, str(ex)[:120]))
