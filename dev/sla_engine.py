#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sla_engine.py — PR-B 统一升级引擎与微信推送（投诉 + 转人工会话）

职责（店主 2027-01-01 批准口径）：
  * 唯一升级/推送写入者：kefu_duty.py 每轮扫描调用 process_all()；
    kefu_ai.hq_escalate 只委托不推送，避免双推与热路径打扰。
  * 推送通道：复用 kefu_watch.clawbot_push（个人微信，主）；serverchan skill
    仅作并联兜底（线上 state/serverchan_disabled 已停用，停用时不算送达）。
  * 时间规则：工作时段 09:00–23:00 正常提醒；夜间（23:00–09:00）仅资金类
    （risk/sla_class=money）紧急提醒，其余顺延到次日 09:00。
  * 投诉事件：new（新投诉→客服售后）/ first_overdue（首响逾期→客服售后）/
    claim_overdue（认领超时→运营店长）/ waiting_owner（待店主决策→运营店长）/
    l1（→运营店长）/ l2、l3（→运营店长+店主）/ stale_due（挂起跟进到期）。
    同一条投诉同一轮只推 1 条（取最高档，其余已到期低档记 covered）；
    每档只推一次；成功才记 notified_levels；失败重试 max 次后 st=failed（面板标红）。
  * 存量：backlog 投诉不逐条推送/升级，只发 1 条汇总摘要（summary 状态在
    state/sla_engine.json，成功一次即止；夜间顺延）。
  * 会话待办（human_queue）：push_session() 同规则限时/重试/记账，状态在
    state/sla_engine.json → session[uid][key]。
  * 急停：state/pause 存在时整轮跳过推送。
  * 边界：只写 state/complain_queue.json（经 complain_queue.note_push_result）与
    state/sla_engine.json；不写商城库、不写 human_queue、不代发客户消息。
"""
import datetime
import json
import os
import tempfile
import threading
import time

import kefu_watch as kw  # noqa: E402

try:
    import complain_queue  # noqa: E402
except Exception:
    complain_queue = None

try:
    import push_fmt  # noqa: E402
except Exception:
    push_fmt = None

ST = getattr(kw, "ST_DIR", "/root/kefu_ops/state")
ENGINE_FILE = os.environ.get("KF_SLA_ENGINE_FILE") or os.path.join(ST, "sla_engine.json")
_WLOCK = threading.RLock()

DEFAULT_WORK_START = 9
DEFAULT_WORK_END = 23
DEFAULT_RETRY_MAX = 3

# 事件 → (优先级, 对象)；同一投诉同一轮取优先级最高者推送
CPLT_EVENTS = [
    ("new", 1, "客服售后"),
    ("first_overdue", 2, "客服售后"),
    ("claim_overdue", 3, "运营店长"),
    ("waiting_owner", 4, "运营店长"),
    ("stale_due", 4, "客服售后"),
    ("l1", 5, "运营店长"),
    ("l2", 6, "运营店长+店主"),
    ("l3", 7, "运营店长+店主"),
]
RANK = {name: rank for name, rank, _ in CPLT_EVENTS}
AUDIENCE = {name: aud for name, _, aud in CPLT_EVENTS}
EVENT_ORDER = [name for name, _, _ in CPLT_EVENTS]


def _now(now=None):
    try:
        return float(now) if now is not None else time.time()
    except Exception:
        return time.time()


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        p = os.path.join(getattr(kw, "BASE", "/root/kefu_ops"), "logs", "kefu_duty.log")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


# ---------------------------------------------------------------- 配置与时段

def load_ai_cfg():
    """只读 ai/config.json；失败返回 {}（全部走默认值）。"""
    p = os.environ.get("KF_AI_CONFIG") or os.path.join(
        getattr(kw, "BASE", "/root/kefu_ops"), "ai", "config.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _load_root_cfg():
    try:
        fn = getattr(kw, "load_cfg", None)
        if callable(fn):
            d = fn()
            return d if isinstance(d, dict) else {}
    except Exception:
        pass
    return {}


def push_settings(push_cfg=None):
    """合并推送参数（默认值 ← ai/config.json → sla_push → 显式传入）。"""
    out = {"work_start": DEFAULT_WORK_START, "work_end": DEFAULT_WORK_END,
           "night_money_only": True, "retry_max": DEFAULT_RETRY_MAX}
    try:
        sec = (load_ai_cfg().get("sla_push") or {})
        if isinstance(sec, dict):
            out.update({k: v for k, v in sec.items() if v is not None})
    except Exception:
        pass
    if isinstance(push_cfg, dict):
        out.update({k: v for k, v in push_cfg.items() if v is not None})
    try:
        out["work_start"] = int(out.get("work_start", 9)) % 24
        out["work_end"] = int(out.get("work_end", 23)) % 24
    except Exception:
        out["work_start"], out["work_end"] = DEFAULT_WORK_START, DEFAULT_WORK_END
    try:
        out["retry_max"] = max(1, int(out.get("retry_max", DEFAULT_RETRY_MAX)))
    except Exception:
        out["retry_max"] = DEFAULT_RETRY_MAX
    out["night_money_only"] = bool(out.get("night_money_only", True))
    return out


def in_work_hours(now=None, push_cfg=None):
    """本地时间 09:00（含）–23:00（不含）为工作时段；跨零点配置也能算。"""
    cfg = push_settings(push_cfg)
    ws, we = cfg["work_start"], cfg["work_end"]
    hour = time.localtime(_now(now)).tm_hour
    if ws == we:
        return True
    if ws < we:
        return ws <= hour < we
    return hour >= ws or hour < we


def allow_push(now=None, risk="normal", push_cfg=None):
    """工作时段全放行；夜间仅资金类紧急提醒（night_money_only=False 可放开）。"""
    cfg = push_settings(push_cfg)
    if in_work_hours(now, cfg):
        return True
    if not cfg.get("night_money_only", True):
        return True
    return str(risk or "").strip().lower() == "money"


# ---------------------------------------------------------------- 引擎状态文件

def _load_state():
    try:
        with open(ENGINE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    if not isinstance(d.get("session"), dict):
        d["session"] = {}
    if not isinstance(d.get("summary"), dict):
        d["summary"] = {}
    return d


def _save_state(state):
    try:
        os.makedirs(os.path.dirname(ENGINE_FILE), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".sla_engine_", dir=os.path.dirname(ENGINE_FILE))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, ENGINE_FILE)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    except Exception as e:
        log("sla_engine save fail: %r" % (e,))


# ---------------------------------------------------------------- 推送通道

def push_wechat(title, body, root_cfg=None, tag="duty"):
    """经现有微信通道发一条提醒：返回 (ok, err)。

    成功口径：clawbot 已启用 → 以 clawbot 结果为准（serverchan 只是并联，不掩盖失败）；
    clawbot 未启用 → 以 serverchan 真实结果为准（state/serverchan_disabled 停用不算送达）。
    """
    root = root_cfg if isinstance(root_cfg, dict) and "webhook" in root_cfg else _load_root_cfg()
    wh = (root or {}).get("webhook") or {}
    cb = wh.get("clawbot") or {}
    claw = getattr(kw, "clawbot_push", None)
    ok_c = None
    errs = []
    if cb.get("enabled") and claw is not None:
        try:
            ok_c = bool(claw.push(title, body, cfg=root, tag=tag))
        except Exception as e:
            ok_c = False
            errs.append("clawbot_exc:%s" % str(e)[:50])
        if not ok_c and not errs:
            errs.append("clawbot_false")
    typ = str(wh.get("type") or "").lower()
    ok_s = None
    if typ in ("serverchan", "serverchan-skill"):
        disabled = False
        try:
            disabled = os.path.isfile(os.path.join(getattr(kw, "ST_DIR", ST), "serverchan_disabled"))
        except Exception:
            disabled = False
        if not disabled and callable(getattr(kw, "push_via_serverchan_skill", None)):
            try:
                opts = json.dumps({"tags": wh.get("tags", "客服|告警")}, ensure_ascii=False)
                ok_s = bool(kw.push_via_serverchan_skill(title, body, opts))
            except Exception:
                ok_s = False
            if not ok_s:
                errs.append("serverchan_false")
    if ok_c is not None:
        ok = ok_c
    elif ok_s is not None:
        ok = ok_s
    else:
        ok = False
        errs.append("no_channel")
    return ok, ("" if ok else (";".join(errs)[:120] or "push_false"))


def _call_push(push_fn, title, body, root_cfg, tag="duty"):
    """测试可注入 push_fn(title, body) -> bool | (ok, err)。"""
    if push_fn is not None:
        r = push_fn(title, body)
        if isinstance(r, tuple):
            return bool(r[0]), ("" if r[0] else str(r[1] if len(r) > 1 else "push_false"))[:120]
        return bool(r), ("" if r else "push_false")
    return push_wechat(title, body, root_cfg=root_cfg, tag=tag)


def _default_link(cid=None):
    if push_fmt is None:
        return "https://kf.monshop.cn/"
    try:
        if cid:
            return push_fmt.cplt_link(cid)
        return push_fmt.magic_short("boss", evt="cplt_backlog") or push_fmt.PANEL_URL
    except Exception:
        return getattr(push_fmt, "PANEL_URL", "https://m.taojing.xyz/kefukss/kefu/pc")


def _build_msg(event, it, now, link):
    if push_fmt is not None and hasattr(push_fmt, "complain"):
        return push_fmt.complain(event, it, now_ts=now, link=link)
    cid = (it or {}).get("cplt_id")
    title = "[投诉%s] #%s" % (event, cid)
    body = "投诉 #%s 触发 %s\n%s" % (cid, event, ("进值守台\n" + link) if link else "")
    return title, body


# ---------------------------------------------------------------- 投诉事件

def due_events(it, now=None):
    """当前已到期、应推送/升级的事件列表（按定义顺序；未去重）。"""
    if not isinstance(it, dict):
        return []
    if it.get("status") == "closed" or it.get("backlog"):
        return []
    ev = []
    if it.get("needs_owner_decision"):
        ev.append("waiting_owner")
    mode = str(it.get("sla_mode") or "")
    if mode in ("first_reply", "customer_followup"):
        if it.get("overdue_first"):
            ev.append("first_overdue")
        if it.get("overdue_claim"):
            ev.append("claim_overdue")
        try:
            lvl = int(it.get("level_now") or it.get("escalate_level") or 0)
        except Exception:
            lvl = 0
        for n in (1, 2, 3):
            if lvl >= n:
                ev.append("l%d" % n)
    elif mode == "suspended":
        if it.get("stale_overdue"):
            ev.append("stale_due")
    ev.append("new")
    return ev


def process_summary(now=None, dry_run=False, push_fn=None, push_cfg=None,
                    root_cfg=None, link_fn=None):
    """存量投诉只发 1 条汇总摘要；成功一次即止，失败重试到上限标 failed。"""
    now = _now(now)
    pcfg = push_settings(push_cfg)
    retry_max = pcfg["retry_max"]
    if complain_queue is None:
        return {"status": "skip", "reason": "no_complain_queue"}
    try:
        stats = complain_queue.backlog_stats(now=now)
    except Exception as e:
        return {"status": "skip", "reason": str(e)[:80]}
    total = int((stats or {}).get("total") or 0)
    if total <= 0:
        return {"status": "skip", "reason": "no_backlog"}
    state = _load_state()
    rec = state.get("summary") if isinstance(state.get("summary"), dict) else {}
    st = str(rec.get("st") or "")
    a = int(rec.get("a") or 0)
    if st == "sent":
        return {"status": "sent", "skip": True, "attempts": a}
    if st == "failed" and a >= retry_max:
        return {"status": "failed", "skip": True, "attempts": a}
    if not allow_push(now=now, risk="normal", push_cfg=pcfg):
        return {"status": "deferred", "reason": "night"}
    try:
        text = complain_queue.backlog_summary(now=now)
    except Exception:
        text = "【投诉存量汇总】上线时未结 %d 条已标 backlog。" % total
    link = ""
    try:
        link = (link_fn(None) if link_fn else _default_link(None)) or ""
    except Exception:
        link = ""
    if push_fmt is not None and hasattr(push_fmt, "complain_summary"):
        title, body = push_fmt.complain_summary(total, text, link=link)
    else:
        title = "[投诉存量汇总] 上线时未结 %d 条已标 backlog" % total
        body = text + (("\n\n进值守台\n" + link) if link else "")
    if dry_run:
        return {"status": "dry_run", "title": title, "body": body, "total": total}
    ok, err = _call_push(push_fn, title, body, root_cfg if root_cfg is not None else _load_root_cfg())
    n = a + 1
    st2 = "sent" if ok else ("failed" if n >= retry_max else "retry")
    with _WLOCK:
        state = _load_state()
        state["summary"] = {"st": st2, "a": n, "at": int(now), "err": "" if ok else str(err or "")[:120]}
        state["updated"] = int(now)
        _save_state(state)
    return {"status": st2, "ok": ok, "attempts": n, "title": title, "error": err, "total": total}


def process_complaints(now=None, dry_run=False, push_fn=None, push_cfg=None,
                       root_cfg=None, link_fn=None):
    """投诉逐单推送/升级：每单每轮至多 1 条，取最高档；低档已到期项记 covered。"""
    now = _now(now)
    pcfg = push_settings(push_cfg)
    retry_max = pcfg["retry_max"]
    out = {"pushed": [], "failed": [], "retry": [], "deferred": [], "skipped": []}
    if complain_queue is None:
        out["error"] = "no_complain_queue"
        return out
    try:
        items = complain_queue.list_items(now=now)
    except Exception as e:
        out["error"] = str(e)[:120]
        return out
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("status") == "closed" or it.get("backlog"):
            continue
        try:
            cid = int(it.get("cplt_id") or 0)
        except Exception:
            cid = 0
        if cid <= 0:
            continue
        due = due_events(it, now)
        ps = it.get("push_state") if isinstance(it.get("push_state"), dict) else {}
        pending = []
        for e in due:
            if e not in RANK:
                continue
            rec = ps.get(e) if isinstance(ps.get(e), dict) else {}
            st = str(rec.get("st") or "")
            a = int(rec.get("a") or 0)
            if st in ("sent", "covered"):
                continue
            if st == "failed" and a >= retry_max:
                continue
            pending.append(e)
        if not pending:
            continue
        picked = max(pending, key=lambda e: RANK.get(e, 0))
        covered = [e for e in pending if e != picked]
        risk = "money" if (it.get("sla_class") == "money" or it.get("risk") == "money") else "normal"
        base = {"ticket_id": it.get("ticket_id") or ("cplt:%d" % cid), "cplt_id": cid,
                "event": picked, "audience": AUDIENCE.get(picked, ""), "risk": risk}
        if not allow_push(now=now, risk=risk, push_cfg=pcfg):
            rec = dict(base)
            rec.update({"reason": "night", "covered": covered})
            out["deferred"].append(rec)
            continue
        link = ""
        try:
            link = (link_fn(cid) if link_fn else _default_link(cid)) or ""
        except Exception:
            link = ""
        title, body = _build_msg(picked, it, now, link)
        if dry_run:
            rec = dict(base)
            rec.update({"dry_run": True, "title": title, "body": body, "covered": covered})
            out["pushed"].append(rec)
            continue
        ok, err = _call_push(push_fn, title, body, root_cfg if root_cfg is not None else _load_root_cfg())
        res = {}
        try:
            res = complain_queue.note_push_result(cid, picked, ok, error=err,
                                                  max_attempts=retry_max, now=now)
        except Exception as e:
            err = (err + ";" if err else "") + "note_fail:%s" % str(e)[:50]
        for e in covered:
            try:
                complain_queue.note_push_result(cid, e, True, covered=True, now=now)
            except Exception:
                pass
        rec = dict(base)
        rec.update({"title": title, "ok": bool(ok), "status": res.get("state"),
                    "attempts": res.get("attempts"), "error": err, "covered": covered})
        if ok:
            out["pushed"].append(rec)
        elif res.get("state") == "failed" or (not res and str(err).count("note_fail")):
            out["failed"].append(rec)
        else:
            out["retry"].append(rec)
    return out


def process_all(now=None, dry_run=False, cfg=None, push_fn=None, push_cfg=None,
                link_fn=None, check_pause=True):
    """kefu_duty 每轮调用：存量摘要 + 投诉逐单推送/升级。"""
    now = _now(now)
    if check_pause and not dry_run:
        try:
            if os.path.exists(os.path.join(getattr(kw, "ST_DIR", "/root/kefu_ops/state"), "pause")):
                return {"paused": True, "summary": {"status": "paused"},
                        "complains": {"pushed": [], "failed": [], "retry": [], "deferred": []},
                        "counts": {"pushed": 0, "failed": 0, "retry": 0, "deferred": 0,
                                   "summary": "paused"}}
        except Exception:
            pass
    root = cfg if isinstance(cfg, dict) and cfg else _load_root_cfg()
    pcfg = push_settings(push_cfg)
    s = process_summary(now=now, dry_run=dry_run, push_fn=push_fn, push_cfg=pcfg,
                        root_cfg=root, link_fn=link_fn)
    c = process_complaints(now=now, dry_run=dry_run, push_fn=push_fn, push_cfg=pcfg,
                           root_cfg=root, link_fn=link_fn)
    counts = {"pushed": len(c.get("pushed") or []), "failed": len(c.get("failed") or []),
              "retry": len(c.get("retry") or []), "deferred": len(c.get("deferred") or []),
              "summary": s.get("status")}
    return {"paused": False, "summary": s, "complains": c, "counts": counts}


# ---------------------------------------------------------------- 会话待办（human_queue）

def push_session(uid, stage, title, body, risk="normal", now=None, dry_run=False,
                 push_fn=None, push_cfg=None, root_cfg=None):
    """转人工会话待办升级推送（kefu_duty 唯一调用）：返回状态字典。

    ok=True 才由调用方写 duty_notified；失败自动重试，上限后 failed 不再重试。
    夜间非资金类 → deferred（不记失败，次日工作时段再推）。
    """
    now = _now(now)
    uid = str(uid or "")
    key = "l%d" % int(stage or 0)
    if not uid:
        return {"ok": False, "skip": True, "status": "bad_uid", "attempts": 0}
    pcfg = push_settings(push_cfg)
    retry_max = pcfg["retry_max"]
    with _WLOCK:
        state = _load_state()
        ent = state["session"].get(uid)
        if not isinstance(ent, dict):
            ent = {}
        rec = ent.get(key) if isinstance(ent.get(key), dict) else {}
        st = str(rec.get("st") or "")
        a = int(rec.get("a") or 0)
        if st in ("sent", "failed") or a >= retry_max:
            return {"ok": st == "sent", "skip": True, "status": st or "maxed", "attempts": a}
        if not allow_push(now=now, risk=risk, push_cfg=pcfg):
            return {"ok": False, "deferred": True, "status": "deferred", "attempts": a}
        if dry_run:
            return {"ok": False, "dry_run": True, "status": "dry_run", "attempts": a}
    ok, err = _call_push(push_fn, title, body, root_cfg if root_cfg is not None else _load_root_cfg())
    with _WLOCK:
        state = _load_state()
        ent = state["session"].get(uid)
        if not isinstance(ent, dict):
            ent = {}
        rec = ent.get(key) if isinstance(ent.get(key), dict) else {}
        n = int(rec.get("a") or 0) + 1
        st2 = "sent" if ok else ("failed" if n >= retry_max else "retry")
        ent[key] = {"st": st2, "a": n, "at": int(now), "err": "" if ok else str(err or "")[:120]}
        state["session"][uid] = ent
        state["updated"] = int(now)
        _save_state(state)
    return {"ok": ok, "status": st2, "attempts": n, "error": err}


def forget_session(uid):
    """会话已销账（真人接管/归档）时清掉该 uid 的推送记账，避免残留。"""
    uid = str(uid or "")
    if not uid:
        return False
    with _WLOCK:
        state = _load_state()
        if uid in state["session"]:
            state["session"].pop(uid, None)
            state["updated"] = int(time.time())
            _save_state(state)
            return True
    return False
