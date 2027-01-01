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
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
import urllib.error
import urllib.request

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
    if not isinstance(d.get("wake"), dict):
        d["wake"] = {}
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


# ---------------------------------------------------------------- PR-C：客服售后 BOT 唤醒（签名 webhook）

WAKE_EVENT_TYPE = "complaint.wakeup"
WAKE_EVENTS = ("new", "first_overdue", "claim_overdue")


def _empty_wake(status="ok"):
    return {"status": status, "sent": [], "failed": [], "retry": [], "deferred": [], "skipped": []}


def wake_settings(root_cfg=None, wake_cfg=None):
    """读取线上 webhook.duty_wakeup 配置（只读，不打印/不落日志）。

    字段：enabled(bool)、url、secret、secret_file(可选，默认空)、timeout(秒)。
    URL 与密钥只写入线上 config.json（0600），仓库/聊天/日志不出现。
    """
    root = root_cfg if isinstance(root_cfg, dict) and root_cfg else _load_root_cfg()
    wh = (root or {}).get("webhook") or {}
    sec = wh.get("duty_wakeup") if isinstance(wh.get("duty_wakeup"), dict) else {}
    out = {"enabled": False, "url": "", "secret": "", "secret_file": "", "timeout": 8}
    src = {}
    if isinstance(sec, dict):
        src.update(sec)
    if isinstance(wake_cfg, dict):
        src.update(wake_cfg)
    for k in ("enabled", "url", "secret", "secret_file", "timeout"):
        if k in src and src[k] is not None:
            out[k] = src[k]
    out["enabled"] = bool(out.get("enabled"))
    out["url"] = str(out.get("url") or "").strip()
    out["secret"] = str(out.get("secret") or "").strip()
    out["secret_file"] = str(out.get("secret_file") or "").strip()
    if not out["secret"] and out["secret_file"]:
        try:
            with open(out["secret_file"], "r", encoding="utf-8") as f:
                out["secret"] = f.read().strip()
        except Exception:
            out["secret"] = ""
    try:
        out["timeout"] = max(2, min(30, int(out.get("timeout") or 8)))
    except Exception:
        out["timeout"] = 8
    return out


def sign_wake(secret, ts, delivery_id, body):
    """OpenBot signed webhook：HMAC-SHA256(secret, "<ts>.<delivery_id>.<body>") 小写 hex。"""
    msg = ("%s.%s.%s" % (ts, delivery_id, body)).encode("utf-8")
    return hmac.new(str(secret).encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _sanitize_wake_err(err, url="", secret=""):
    s = str(err or "wake_error")
    if url:
        s = s.replace(str(url), "<url>")
    if secret:
        s = s.replace(str(secret), "<secret>")
    return s[:120]


def post_wake(url, body_str, secret, timeout=8, ts=None, delivery_id=None,
              http_post=None, now=None):
    """POST 签名 webhook：返回 (ok, err, delivery_id)。http_post 仅单测注入。"""
    ts = str(int(now if now is not None else time.time())) if ts is None else str(ts)
    delivery_id = delivery_id or secrets.token_hex(16)
    sig = sign_wake(secret, ts, delivery_id, body_str)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "kefu-duty-wake/1.0",
        "X-OpenBot-Timestamp": ts,
        "X-OpenBot-Delivery-Id": delivery_id,
        "X-OpenBot-Signature": "sha256=" + sig,
    }
    data = body_str.encode("utf-8")
    if http_post is not None:
        try:
            r = http_post(url, data, headers, timeout)
            if isinstance(r, tuple):
                ok = bool(r[0])
                err = "" if ok else str(r[1] if len(r) > 1 else "http_post_false")
            elif isinstance(r, int):
                ok = 200 <= r < 300
                err = "" if ok else "http_%d" % r
            else:
                ok = bool(r)
                err = "" if ok else "http_post_false"
            return ok, ("" if ok else _sanitize_wake_err(err, url, secret)), delivery_id
        except Exception as e:
            return False, _sanitize_wake_err(type(e).__name__ + ":" + str(e), url, secret), delivery_id
    try:
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(_NoRedirect)
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode() or 0
        ok = 200 <= int(code) < 300
        return ok, ("" if ok else "http_%s" % code), delivery_id
    except urllib.error.HTTPError as e:
        return False, "http_%s" % getattr(e, "code", 0), delivery_id
    except Exception as e:
        return False, _sanitize_wake_err(type(e).__name__ + ":" + str(e), url, secret), delivery_id


def wake_due_events(it, now=None):
    """只对未认领、非存量的待办投诉唤醒 BOT：new / first_overdue / claim_overdue。"""
    if not isinstance(it, dict):
        return []
    if it.get("status") != "unclaimed" or it.get("backlog"):
        return []
    return [e for e in due_events(it, now) if e in WAKE_EVENTS]


def process_wakes(now=None, dry_run=False, root_cfg=None, push_cfg=None,
                  http_post=None, wake_cfg=None):
    """对新投诉 / 首响逾期 / 认领超时发签名 webhook 唤醒客服售后 BOT。

    去重键 cplt:<id>:<event> 记在 state/sla_engine.json → wake；同轮取最高档、
    低档记 covered；成功/covered 不再发；失败重试 retry_max 次后 failed 终态。
    工作时段规则与微信推送一致（夜间仅资金类）；未配置/关闭时静默 disabled。
    事件体不含主题/消息/客户信息，BOT 收到后带令牌拉 /api/hq/agent/tasks。
    """
    now = _now(now)
    pcfg = push_settings(push_cfg)
    retry_max = pcfg["retry_max"]
    ws = wake_settings(root_cfg=root_cfg, wake_cfg=wake_cfg)
    out = _empty_wake()
    if not ws["enabled"]:
        out["status"] = "disabled"
        return out
    if not ws["url"] or not ws["secret"]:
        out["status"] = "misconfigured"
        out["error"] = "url_or_secret_missing"
        return out
    if complain_queue is None:
        out["status"] = "skip"
        out["error"] = "no_complain_queue"
        return out
    try:
        items = complain_queue.list_items(now=now)
    except Exception as e:
        out["status"] = "error"
        out["error"] = str(e)[:120]
        return out
    for it in items or []:
        if not isinstance(it, dict):
            continue
        try:
            cid = int(it.get("cplt_id") or 0)
        except Exception:
            cid = 0
        if cid <= 0:
            continue
        due = wake_due_events(it, now)
        if not due:
            continue
        ticket_id = str(it.get("ticket_id") or ("cplt:%d" % cid))
        with _WLOCK:
            state = _load_state()
        wst = state.get("wake") if isinstance(state.get("wake"), dict) else {}
        pending = []
        for e in due:
            rec = wst.get("%s:%s" % (ticket_id, e))
            rec = rec if isinstance(rec, dict) else {}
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
        base = {"ticket_id": ticket_id, "cplt_id": cid, "event": picked, "risk": risk}
        if not allow_push(now=now, risk=risk, push_cfg=pcfg):
            rec = dict(base)
            rec["reason"] = "night"
            out["deferred"].append(rec)
            continue
        try:
            wait_min = max(0, int((now - float(it.get("clock_ts") or it.get("create_ts") or now)) // 60))
        except Exception:
            wait_min = 0
        try:
            lvl = int(it.get("level_now") or it.get("escalate_level") or 0)
        except Exception:
            lvl = 0
        data = {
            "ticket_id": ticket_id, "cplt_id": cid, "event": picked, "risk": risk,
            "status": "unclaimed", "backlog": False, "escalate_level": lvl,
            "wait_min": wait_min,
            "first_due_at": str(it.get("first_due_at") or ""),
            "claim_due_at": str(it.get("claim_due_at") or ""),
            "dedup_key": "%s:%s" % (ticket_id, picked),
        }
        body = json.dumps({"type": WAKE_EVENT_TYPE, "data": data},
                          ensure_ascii=False, separators=(",", ":"))
        if dry_run:
            rec = dict(base)
            rec["dry_run"] = True
            rec["body"] = body
            out["sent"].append(rec)
            continue
        ok, err, did = post_wake(ws["url"], body, ws["secret"], timeout=ws["timeout"],
                                 http_post=http_post, now=now)
        with _WLOCK:
            state = _load_state()
            wst = state.get("wake")
            for e in covered:
                k = "%s:%s" % (ticket_id, e)
                old = wst.get(k) if isinstance(wst.get(k), dict) else {}
                wst[k] = {"st": "covered", "a": int(old.get("a") or 0), "at": int(now), "err": ""}
            k = "%s:%s" % (ticket_id, picked)
            old = wst.get(k) if isinstance(wst.get(k), dict) else {}
            n = int(old.get("a") or 0) + 1
            st2 = "sent" if ok else ("failed" if n >= retry_max else "retry")
            wst[k] = {"st": st2, "a": n, "at": int(now), "id": did,
                      "err": "" if ok else _sanitize_wake_err(err, ws["url"], ws["secret"])}
            state["updated"] = int(now)
            _save_state(state)
        rec = dict(base)
        rec.update({"ok": bool(ok), "status": st2, "attempts": n,
                    "delivery_id": did, "error": err, "covered": covered})
        if ok:
            out["sent"].append(rec)
        elif st2 == "failed":
            out["failed"].append(rec)
        else:
            out["retry"].append(rec)
    return out


def process_all(now=None, dry_run=False, cfg=None, push_fn=None, push_cfg=None,
                link_fn=None, check_pause=True, http_post=None, wake_cfg=None):
    """kefu_duty 每轮调用：存量摘要 + 投诉逐单推送/升级 + BOT 唤醒 webhook。"""
    now = _now(now)
    if check_pause and not dry_run:
        try:
            if os.path.exists(os.path.join(getattr(kw, "ST_DIR", "/root/kefu_ops/state"), "pause")):
                return {"paused": True, "summary": {"status": "paused"},
                        "complains": {"pushed": [], "failed": [], "retry": [], "deferred": []},
                        "wake": _empty_wake("paused"),
                        "counts": {"pushed": 0, "failed": 0, "retry": 0, "deferred": 0,
                                   "summary": "paused", "wake_sent": 0, "wake_failed": 0,
                                   "wake_status": "paused"}}
        except Exception:
            pass
    root = cfg if isinstance(cfg, dict) and cfg else _load_root_cfg()
    pcfg = push_settings(push_cfg)
    s = process_summary(now=now, dry_run=dry_run, push_fn=push_fn, push_cfg=pcfg,
                        root_cfg=root, link_fn=link_fn)
    c = process_complaints(now=now, dry_run=dry_run, push_fn=push_fn, push_cfg=pcfg,
                           root_cfg=root, link_fn=link_fn)
    w = process_wakes(now=now, dry_run=dry_run, root_cfg=root, push_cfg=pcfg,
                      http_post=http_post, wake_cfg=wake_cfg)
    counts = {"pushed": len(c.get("pushed") or []), "failed": len(c.get("failed") or []),
              "retry": len(c.get("retry") or []), "deferred": len(c.get("deferred") or []),
              "summary": s.get("status"),
              "wake_sent": len(w.get("sent") or []), "wake_failed": len(w.get("failed") or []),
              "wake_status": w.get("status")}
    return {"paused": False, "summary": s, "complains": c, "wake": w, "counts": counts}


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
