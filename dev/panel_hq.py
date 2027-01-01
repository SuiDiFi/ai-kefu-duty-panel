# -*- coding: utf-8 -*-
"""P0-A2: human queue backend APIs / state machine / audit.

Read-only friendly: no frontend, no external notifications.
State is stored in human_queue.json; audit is appended to hq_audit.jsonl.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import time
import datetime as _dt

from panel_common import HUMAN_Q, ST, kw, _WLOCK, AI_SILENCE, AI_AUTO, AI_RELEASE, HQ_HIST
from hq_mask import mask_text as _mask_text, sanitize_item as _sanitize_item

HQ_AUDIT = os.path.join(ST, "hq_audit.jsonl")
AGENT_TOKEN_FILE = os.path.join(ST, "queue_agent_token")
AI_SENT_FILE = os.path.join(ST, "ai_sent_ids.json")
ADMIN_ACTORS = {"panel", "admin", "owner", "店主", "管理员"}
AGENT_ACTOR = "客服售后"
AGENT_RISKS = ("normal", "money", "privacy", "abuse", "unknown")


def _now():
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_q():
    d = kw.load_json(HUMAN_Q, {})
    return d if isinstance(d, dict) else {}


def _save_q(d):
    kw.save_json(HUMAN_Q, d)


def _load_agent_token():
    try:
        with open(AGENT_TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def agent_token_ok(provided):
    tok = _load_agent_token()
    if not tok or not provided:
        return False
    try:
        return hmac.compare_digest(str(provided).strip(), tok)
    except Exception:
        return False


def generate_agent_token():
    """Create/rotate state/queue_agent_token (0600). Returns only the file path."""
    import secrets
    path = AGENT_TOKEN_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tok = secrets.token_urlsafe(32)
    tmp = path + ".tmp." + str(os.getpid()) + "." + str(time.time_ns())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(tok + "\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return path





def _audit_path():
    return HQ_AUDIT


def _append_audit(event):
    path = _audit_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    before_size = os.path.getsize(path) if os.path.exists(path) else 0
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        # best-effort truncate any partial line so a failed append leaves no ghost audit.
        try:
            if os.path.exists(path) and os.path.getsize(path) > before_size:
                with open(path, "r+b") as f:
                    f.truncate(before_size)
        except Exception:
            pass
        raise


def _norm(item, uid=""):
    it = dict(item or {})
    it["uid"] = str(it.get("uid") or uid or "")
    it.setdefault("status", "unclaimed")
    it.setdefault("reason", "")
    it.setdefault("source", "ai_transfer")
    it.setdefault("risk", "normal")
    it.setdefault("needs_owner_decision", False)
    it.setdefault("owner_summary", "")
    it.setdefault("assignee", "")
    it.setdefault("owner_role", "客服售后")
    it.setdefault("first_due_at", "")
    it.setdefault("escalate_at", "")
    it.setdefault("last_customer_msg_at", "")
    it.setdefault("last_agent_reply_at", "")
    # preserve legacy timestamps if present
    if "created_at" not in it:
        it["created_at"] = str(it.get("at") or "")
    if "updated_at" not in it:
        it["updated_at"] = str(it.get("at") or "")
    it.setdefault("claimed_at", "")
    it.setdefault("lock_ver", 0)
    it.setdefault("escalate_level", 0)
    it.setdefault("last_actor", "")
    it.setdefault("close_reason", "")
    it.setdefault("closed_at", "")
    it.setdefault("closed_by", "")
    try:
        it["lock_ver"] = int(it.get("lock_ver") or 0)
    except Exception:
        it["lock_ver"] = 0
    try:
        it["escalate_level"] = int(it.get("escalate_level") or 0)
    except Exception:
        it["escalate_level"] = 0
    return it


def _public_item(item):
    """Return queue item safe for API listing (no raw sensitive fields)."""
    return _sanitize_item(_norm(item, uid=item.get("uid")))


def list_queue(status="", assignee="", limit=200):
    q = _load_q()
    items = []
    for uid, v in q.items():
        it = _norm(v, uid=uid)
        if status and str(it.get("status")) != str(status):
            continue
        if assignee and str(it.get("assignee")) != str(assignee):
            continue
        items.append(_public_item(it))
    items.sort(key=lambda x: (str(x.get("claimed_at") or ""), float(x.get("ts") or 0), str(x.get("uid") or "")), reverse=True)
    try:
        lim = max(1, min(int(limit or 200), 1000))
    except Exception:
        lim = 200
    return {"ok": True, "items": items[:lim], "total": len(items)}


def _m(value):
    s = str(value or "").strip()
    return _mask_text(s) if s else ""


def _agent_item(item, now=None):
    """Strict whitelist view for the read-only agent feed.

    Intentionally excludes media, vision, raw card/cost/suggestion, raw audit,
    first_msg, replies and other fields not needed by the after-sales agent.
    """
    it = _norm(item, uid=item.get("uid"))
    card = it.get("card") if isinstance(it.get("card"), dict) else {}
    problem = card.get("problem") if isinstance(card.get("problem"), dict) else {}
    route = str(card.get("route") or "") if isinstance(card.get("route"), str) else ""
    if route not in ("self_service", "decision"):
        route = ""
    now = time.time() if now is None else float(now)
    try:
        ts = float(it.get("ts") or 0)
    except Exception:
        ts = 0.0
    wait_min = max(0, int((now - ts) // 60)) if ts > 0 else 0
    return {
        "uid": str(it.get("uid") or ""),
        "owner_role": str(it.get("owner_role") or "客服售后"),
        "status": str(it.get("status") or "unclaimed"),
        "assignee": str(it.get("assignee") or ""),
        "kind": str(it.get("kind") or ""),
        "source": str(it.get("source") or "ai_transfer"),
        "reason_masked": _m(it.get("reason")),
        "last_msg_masked": _m(it.get("last_msg")),
        "owner_summary_masked": _m(it.get("owner_summary")),
        "problem_type_masked": _m(problem.get("type")) if isinstance(problem.get("type"), str) else "",
        "route": route,
        "risk": str(it.get("risk") or "normal"),
        "needs_owner_decision": bool(it.get("needs_owner_decision")),
        "wait_min": wait_min,
        "created_at": str(it.get("created_at") or it.get("at") or ""),
        "updated_at": str(it.get("updated_at") or it.get("at") or ""),
        "claimed_at": str(it.get("claimed_at") or ""),
        "first_due_at": str(it.get("first_due_at") or ""),
        "escalate_at": str(it.get("escalate_at") or ""),
        "escalate_level": int(it.get("escalate_level") or 0),
        "lock_ver": int(it.get("lock_ver") or 0),
    }


def _agent_complain_item(it, now=None):
    """PR-C：投诉待办转 BOT 白名单脱敏视图（复用 complain_queue.agent_item）。"""
    try:
        import complain_queue as _cq
        return _cq.agent_item(it, now=now)
    except Exception:
        return None


def _cplt_ticket_id(value):
    """返回 cplt:<id> 或空串（只认 cplt: 前缀，避免误伤普通会话 uid）。"""
    s = str(value or "").strip()
    if s.startswith("cplt:") and s[5:].strip().isdigit():
        return "cplt:" + str(int(s[5:].strip()))
    return ""


def _audit_cplt(action, cid, res, note=""):
    """投诉 BOT 认领/进度同步记一份到 hq_audit.jsonl（脱敏，不写原文）。"""
    try:
        item = res.get("item") if isinstance(res, dict) and isinstance(res.get("item"), dict) else {}
        _append_audit({
            "at": _now(), "uid": "", "ticket_id": "cplt:%s" % cid,
            "action": action, "actor": AGENT_ACTOR,
            "ok": bool(res.get("ok") if isinstance(res, dict) else False),
            "before": None,
            "after": {
                "status": item.get("status"), "assignee": item.get("assignee"),
                "lock_ver": item.get("lock_ver"), "risk": item.get("risk"),
                "needs_owner_decision": bool(item.get("needs_owner_decision")),
                "escalate_level": int(item.get("escalate_level") or 0),
            },
            "needs_owner_decision": bool(item.get("needs_owner_decision")),
            "risk": item.get("risk"),
            "escalate_level": int(item.get("escalate_level") or 0),
            "close_reason_masked": "",
            "note_masked": _mask_text(note, 40) if note else "",
            "owner_summary_masked": _mask_text(item.get("owner_summary_masked") or "", 40),
        })
    except Exception:
        pass


def _cplt_result(res, cid, now=None):
    """把 complain_queue 的返回整理成 BOT 安全视图：item 一律换成脱敏 agent_item。"""
    out = dict(res) if isinstance(res, dict) else {"ok": False, "error": "bad result"}
    out["ticket_type"] = "complain"
    out["ticket_id"] = "cplt:%d" % cid
    if isinstance(out.get("item"), dict):
        safe = _agent_complain_item(out["item"], now=now)
        if safe is not None:
            out["item"] = safe
        else:
            out.pop("item", None)
    return out


def _list_agent_complains(status="", assignee="", limit=200, now=None, ticket_type="",
                          include_backlog=False):
    """PR-C：投诉投影（state/complain_queue.json）的 BOT 只读 feed 行。

    存量（backlog=true）默认不返回，避免 BOT 被上线前存量淹没；传 include_backlog=1 才带出。
    """
    if ticket_type and ticket_type != "complain":
        return [], 0
    try:
        import complain_queue as _cq
        items = _cq.list_items(now=now)
    except Exception:
        return [], 0
    rows = []
    for it in items or []:
        if not isinstance(it, dict) or it.get("status") == "closed":
            continue
        if it.get("backlog") and not include_backlog:
            continue
        st = str(it.get("status") or "")
        if status and st != str(status):
            continue
        if assignee and str(it.get("assignee") or "") != str(assignee):
            continue
        row = _agent_complain_item(it, now=now)
        if row:
            rows.append(row)
    return rows, len(rows)


def list_agent_tasks(status="", assignee="", limit=100, ticket_type="", include_backlog=False):
    """Read-only sanitized feed for the after-sales agent (session + complain, PR-C)."""
    q = _load_q()
    now = time.time()
    rows = []
    tt = str(ticket_type or "").strip().lower()
    ib = bool(include_backlog) and str(include_backlog).strip().lower() not in ("0", "false", "no")
    for uid, v in q.items():
        if tt and tt not in ("session", "all"):
            continue
        it = _norm(v, uid=uid)
        st = str(it.get("status") or "unclaimed")
        if status and st != str(status):
            continue
        if not status and st in ("resolved", "cancelled"):
            continue
        if assignee and str(it.get("assignee") or "") != str(assignee):
            continue
        try:
            ts = float(it.get("ts") or 0)
        except Exception:
            ts = 0.0
        row = _agent_item(it, now)
        row["ticket_type"] = "session"
        row["ticket_id"] = "uid:" + str(row.get("uid") or uid)
        rows.append((ts, row))
    crows, _cn = _list_agent_complains(status=status, assignee=assignee, now=now,
                                       ticket_type=tt, include_backlog=ib)
    for row in crows:
        try:
            ts = now - float(row.get("wait_min") or 0) * 60.0
        except Exception:
            ts = now
        rows.append((ts, row))
    rows.sort(key=lambda x: (x[0], x[1].get("ticket_id") or x[1].get("uid") or ""))
    try:
        lim = max(1, min(int(limit or 100), 200))
    except Exception:
        lim = 100
    total = len(rows)
    return {"ok": True, "items": [x[1] for x in rows[:lim]], "total": total, "limit": lim}


def _require_uid(uid):
    uid = str(uid or "").strip()
    if not uid:
        return None, {"ok": False, "error": "uid required"}
    return uid, None


def _check_lock(cur, lock_ver, *, required=True):
    if lock_ver is None or str(lock_ver) == "":
        if required:
            return False, {"ok": False, "error": "lock_ver required", "conflict": True, "item": _public_item(cur)}
        return True, None
    try:
        lv = int(lock_ver)
    except Exception:
        return False, {"ok": False, "error": "bad lock_ver", "conflict": True, "item": _public_item(cur)}
    if int(cur.get("lock_ver") or 0) != lv:
        return False, {"ok": False, "error": "lock conflict", "conflict": True, "item": _public_item(cur)}
    return True, None


def _is_admin(actor):
    a = str(actor or "").strip()
    return a in ADMIN_ACTORS


def _can_mutate_claimed(cur, actor, allow_admin=False):
    owner = str(cur.get("assignee") or "").strip()
    if not owner:
        return True, None
    if str(actor or "").strip() == owner:
        return True, None
    if allow_admin and _is_admin(actor):
        return True, None
    return False, {"ok": False, "error": "assignee mismatch", "conflict": True, "item": _public_item(cur)}


def _snapshot(item):
    return {
        "status": item.get("status"),
        "assignee": item.get("assignee"),
        "owner_role": item.get("owner_role"),
        "lock_ver": item.get("lock_ver"),
        "needs_owner_decision": bool(item.get("needs_owner_decision")),
        "risk": item.get("risk"),
        "escalate_level": item.get("escalate_level"),
        "first_due_at": item.get("first_due_at"),
        "escalate_at": item.get("escalate_at"),
        "close_reason_masked": _mask_text(item.get("close_reason")),
    }


def _audit_event(action, actor, before_item, after_item, note=""):
    return {
        "at": after_item.get("updated_at") or _now(),
        "uid": after_item.get("uid"),
        "action": action,
        "actor": str(actor or ""),
        "before": _snapshot(before_item),
        "after": _snapshot(after_item),
        "needs_owner_decision": bool(after_item.get("needs_owner_decision")),
        "risk": after_item.get("risk"),
        "escalate_level": int(after_item.get("escalate_level") or 0),
        "close_reason_masked": _mask_text(after_item.get("close_reason")),
        "note_masked": _mask_text(note, 40),
        "owner_summary_masked": _mask_text(after_item.get("owner_summary"), 40),
    }


def _read_json_file(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp." + str(os.getpid()) + "." + str(time.time_ns())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _restore_json_file(path, existed, content):
    if existed:
        _atomic_write_json(path, content)
    elif os.path.exists(path):
        os.remove(path)


def _commit_queue(old_q, new_q, event):
    """Persist queue then audit; roll queue back if audit write fails."""
    _atomic_write_json(HUMAN_Q, new_q)
    try:
        _append_audit(event)
    except Exception:
        try:
            _atomic_write_json(HUMAN_Q, old_q)
        finally:
            raise


def _commit_queue_side_files(old_q, new_q, event, side_files):
    """Persist queue + side JSON files then audit; rollback all on any failure."""
    try:
        _atomic_write_json(HUMAN_Q, new_q)
        for path, existed, old, new in side_files:
            if new is not None:
                _atomic_write_json(path, new)
        _append_audit(event)
    except Exception:
        try:
            _atomic_write_json(HUMAN_Q, old_q)
        except Exception:
            pass
        for path, existed, old, new in side_files:
            try:
                _restore_json_file(path, existed, old)
            except Exception:
                pass
        raise


def agent_claim(uid, lock_ver=None, ticket_id=""):
    """Agent-only claim: fixed actor/assignee, lock_ver required, clears stale AI ownership.

    PR-C：ticket_id（或 uid）为 cplt:<id> 时转投诉待办（complain_queue.agent_claim）。
    """
    tid = _cplt_ticket_id(ticket_id) or _cplt_ticket_id(uid)
    if tid:
        cid = int(tid[5:])
        try:
            import complain_queue as _cq
            res = _cq.agent_claim(cid, lock_ver=lock_ver)
        except Exception as e:
            res = {"ok": False, "error": str(e)[:120]}
        out = _cplt_result(res, cid)
        if out.get("ok") and not out.get("idempotent"):
            _audit_cplt("complain_claim", cid, out, note="agent claim")
        elif out.get("ok") and out.get("idempotent"):
            pass
        return out
    uid, err = _require_uid(uid)
    if err:
        return err
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None:
            return {"ok": False, "error": "not found", "uid": uid}
        cur = _norm(raw, uid=uid)
        if str(cur.get("status") or "unclaimed") in ("resolved", "cancelled"):
            return {"ok": False, "error": "invalid status", "conflict": True, "item": _public_item(cur)}
        ok, cerr = _check_lock(cur, lock_ver, required=True)
        if not ok:
            return cerr
        owner0 = str(cur.get("assignee") or "").strip()
        if owner0 and owner0 == AGENT_ACTOR and cur.get("status") in ("claimed", "waiting_owner"):
            return {"ok": True, "item": _public_item(cur), "idempotent": True}
        if owner0 and owner0 != AGENT_ACTOR:
            return {"ok": False, "error": "already claimed", "conflict": True, "item": _public_item(cur)}
        before = _norm(dict(cur), uid=uid)
        cur["status"] = "claimed"
        cur["assignee"] = AGENT_ACTOR
        cur["claimed_at"] = _now()
        cur["updated_at"] = _now()
        cur["last_actor"] = AGENT_ACTOR
        cur["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        cur = _sanitize_item(cur)
        old_q = dict(q)
        new_q = dict(q)
        new_q[uid] = cur
        event = _audit_event("claim", AGENT_ACTOR, before, cur, note="agent claim")

        side_files = []
        for path in (AI_AUTO, AI_RELEASE):
            existed = os.path.exists(path)
            old = _read_json_file(path, {})
            if not isinstance(old, dict):
                old = {}
            new = None
            if uid in old:
                new = dict(old)
                new.pop(uid, None)
            side_files.append((os.path.abspath(path), existed, old, new))
        _commit_queue_side_files(old_q, new_q, event, side_files)
        return {"ok": True, "item": _public_item(cur)}


def agent_progress(uid, lock_ver=None, status=None, note="", owner_summary="",
                   needs_owner_decision=None, risk=None, ticket_id=""):
    """Agent progress: owner summary/progress only; no resolve/cancel/send/funds.

    PR-C：ticket_id（或 uid）为 cplt:<id> 时转投诉待办（complain_queue.agent_progress）。
    """
    tid = _cplt_ticket_id(ticket_id) or _cplt_ticket_id(uid)
    if tid:
        cid = int(tid[5:])
        try:
            import complain_queue as _cq
            res = _cq.agent_progress(cid, lock_ver=lock_ver, status=status, note=note,
                                     owner_summary=owner_summary,
                                     needs_owner_decision=needs_owner_decision, risk=risk)
        except Exception as e:
            res = {"ok": False, "error": str(e)[:120]}
        out = _cplt_result(res, cid)
        if out.get("ok"):
            _audit_cplt("complain_progress", cid, out, note=(note or owner_summary or ""))
        return out
    uid, err = _require_uid(uid)
    if err:
        return err
    requested_status = str(status or "").strip()
    if requested_status and requested_status not in ("claimed", "waiting_owner"):
        return {"ok": False, "error": "invalid status"}
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None:
            return {"ok": False, "error": "not found", "uid": uid}
        before = _norm(raw, uid=uid)
        ok, cerr = _check_lock(before, lock_ver, required=True)
        if not ok:
            return cerr
        if str(before.get("assignee") or "").strip() != AGENT_ACTOR:
            return {"ok": False, "error": "assignee mismatch", "conflict": True, "item": _public_item(before)}
        cur_status = str(before.get("status") or "unclaimed")
        if cur_status not in ("claimed", "waiting_owner"):
            return {"ok": False, "error": "task not claimed", "conflict": True, "item": _public_item(before)}
        status = requested_status or cur_status
        if cur_status == "waiting_owner" and status != "waiting_owner":
            return {"ok": False, "error": "invalid transition", "conflict": True, "item": _public_item(before)}
        if risk is not None:
            risk = str(risk or "").strip().lower()
            if risk not in AGENT_RISKS:
                return {"ok": False, "error": "invalid risk", "item": _public_item(before)}
        else:
            risk = str(before.get("risk") or "normal")
        if isinstance(needs_owner_decision, bool):
            needs = needs_owner_decision
        elif needs_owner_decision is None:
            needs = bool(before.get("needs_owner_decision"))
        else:
            needs = str(needs_owner_decision).strip().lower() in ("1", "true", "yes", "是")
        if status == "waiting_owner":
            needs = True
        cur = _norm(dict(before), uid=uid)
        cur["status"] = status
        cur["risk"] = risk
        cur["needs_owner_decision"] = bool(needs)
        if note:
            cur["note"] = _mask_text(note)
        if owner_summary:
            cur["owner_summary"] = _mask_text(owner_summary)
        cur["updated_at"] = _now()
        cur["last_actor"] = AGENT_ACTOR
        cur["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        cur = _sanitize_item(cur)
        event = _audit_event("progress", AGENT_ACTOR, before, cur, note=(note or owner_summary or ""))
        old_q = dict(q)
        new_q = dict(q)
        new_q[uid] = cur
        _commit_queue(old_q, new_q, event)
        return {"ok": True, "item": _public_item(cur)}


def record_agent_reply(uid, kefu_ids=None, log_id=None):
    """Append a BOT-sent customer reply log id to ai_sent_ids (used by PR-3 send path).

    kefu_ai.our_own_reply_exists and kefu_duty.human_takeover already ignore ids in
    this file, so BOT replies are not mistaken for human takeover.
    """
    uid = str(uid or "").strip()
    if not uid:
        return False
    if log_id is None:
        try:
            cfg = kw.load_cfg()
            ids = kefu_ids or kw.load_kefu_ids(cfg.get("db", "monkm"))
            kin = ",".join("'%s'" % kw.esc(x) for x in ids)
            out = kw.db_query(
                "select ifnull(max(id),0) from xinmeng_kefu_log where uid in (%s) "
                "and to_uid='%s' and msn_type=1" % (kin, kw.esc(uid)))
            if not out:
                return False
            log_id = int(out.strip().split("\n")[0] or 0)
        except Exception:
            return False
    try:
        log_id = int(log_id)
    except Exception:
        return False
    if log_id <= 0:
        return False
    with _WLOCK:
        d = kw.load_json(AI_SENT_FILE, {"ids": []})
        if isinstance(d, list):
            ids = list(d)
        elif isinstance(d, dict):
            ids = list(d.get("ids") or [])
        else:
            ids = []
        norm = [str(x) for x in ids]
        if str(log_id) in norm:
            return True
        norm.append(str(log_id))
        kw.save_json(AI_SENT_FILE, {"ids": norm[-3000:]})
    return True


def claim(uid, assignee="", actor="", lock_ver=None, admin_reassign=False):
    # assignee from request body is not trusted; always use trusted actor.
    actor = str(actor or "").strip()
    if not actor:
        return {"ok": False, "error": "actor required"}
    assignee = actor
    uid, err = _require_uid(uid)
    if err:
        return err
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None:
            return {"ok": False, "error": "not found", "uid": uid}
        cur = _norm(raw, uid=uid)
        ok, cerr = _check_lock(cur, lock_ver, required=True)
        if not ok:
            return cerr
        owner0 = str(cur.get("assignee") or "").strip()
        if owner0 and owner0 == assignee and cur.get("status") in ("claimed", "waiting_owner"):
            return {"ok": True, "item": _public_item(cur), "idempotent": True}
        if owner0 and owner0 != assignee:
            # fresh lock_ver cannot steal claimed/waiting_owner item; admin must explicitly reassign.
            if not (admin_reassign and _is_admin(actor)):
                return {"ok": False, "error": "already claimed", "conflict": True, "item": _public_item(cur)}
        before = _norm(dict(cur), uid=uid)
        cur["status"] = "claimed"
        cur["assignee"] = assignee
        cur["claimed_at"] = _now()
        cur["updated_at"] = _now()
        cur["last_actor"] = actor
        cur["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        cur = _sanitize_item(cur)
        old_q = dict(q)
        new_q = dict(q)
        new_q[uid] = cur
        event = _audit_event("claim", actor, before, cur)
        _commit_queue(old_q, new_q, event)
        return {"ok": True, "item": _public_item(cur)}


def release(uid, actor="", reason="", lock_ver=None, admin_release=False):
    uid, err = _require_uid(uid)
    if err:
        return err
    actor = str(actor or "").strip()
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None:
            return {"ok": False, "error": "not found", "uid": uid}
        before = _norm(raw, uid=uid)
        ok, cerr = _check_lock(before, lock_ver, required=True)
        if not ok:
            return cerr
        allowed, aerr = _can_mutate_claimed(before, actor, allow_admin=admin_release)
        if not allowed:
            return aerr
        cur = _norm(dict(before), uid=uid)
        cur.update({"status": "unclaimed", "assignee": "", "claimed_at": "", "note": _mask_text(reason)})
        cur["updated_at"] = _now()
        cur["last_actor"] = actor
        cur["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        cur = _sanitize_item(cur)
        event = _audit_event("release", actor, before, cur, note=reason)
        old_q = dict(q)
        new_q = dict(q)
        new_q[uid] = cur
        _commit_queue(old_q, new_q, event)
        return {"ok": True, "item": _public_item(cur)}


def resolve(uid, actor="", note="", outcome="resolved", lock_ver=None, archive_fn=None, cleanup_fn=None, admin_force=False):
    uid, err = _require_uid(uid)
    if err:
        return err
    actor = str(actor or "").strip()
    status = "cancelled" if str(outcome or "").lower() == "cancelled" else "resolved"
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None:
            return {"ok": False, "error": "not found", "uid": uid}
        before = _norm(raw, uid=uid)
        ok, cerr = _check_lock(before, lock_ver, required=True)
        if not ok:
            return cerr
        allowed, aerr = _can_mutate_claimed(before, actor, allow_admin=admin_force)
        if not allowed:
            return aerr
        item = _norm(dict(before), uid=uid)
        item["status"] = status
        # store masked close_reason/note to avoid sensitive raw persistence
        item["note"] = _mask_text(note)
        item["close_reason"] = _mask_text(note)
        item["closed_at"] = _now()
        item["closed_by"] = str(actor or "")
        item["updated_at"] = _now()
        item["last_actor"] = str(actor or "")
        item["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        # preserve original fields for archive; only add close metadata.
        archive_item = _norm(dict(before), uid=uid)
        archive_item["note"] = _mask_text(note)
        archive_item["close_reason"] = _mask_text(note)
        archive_item["closed_at"] = item["closed_at"]
        archive_item["closed_by"] = item["closed_by"]
        archive_item["status"] = status
        archive_item["lock_ver"] = item["lock_ver"]
        archive_item["updated_at"] = item["updated_at"]
        archive_item["last_actor"] = item["last_actor"]
        # de-identify sensitive fields before persistence/archive
        item = _sanitize_item(item)
        archive_item = _sanitize_item(archive_item)

        event = _audit_event("resolve", actor, before, item, note=note)

        # Transaction strategy: preflight writeability, mutate state files, append audit last.
        # If audit append fails, rollback mutated files. No ghost audit, no partial state.
        audit_path = _audit_path()
        os.makedirs(os.path.dirname(audit_path), exist_ok=True)
        # preflight: ensure we can open audit file for append before mutating state
        with open(audit_path, "a", encoding="utf-8") as _pf:
            pass

        # snapshot files for rollback
        old_q = dict(q)
        hist_path = os.path.abspath(HQ_HIST)
        sil_path = os.path.abspath(AI_SILENCE)
        auto_path = os.path.abspath(AI_AUTO)
        hist_existed = os.path.exists(hist_path)
        sil_existed = os.path.exists(sil_path)
        auto_existed = os.path.exists(auto_path)
        old_hist = _read_json_file(hist_path, [])
        old_sil = _read_json_file(sil_path, {})
        old_auto = _read_json_file(auto_path, {})

        try:
            if archive_fn:
                archive_fn(archive_item)
            if cleanup_fn:
                cleanup_fn(uid)
            new_q = dict(q)
            new_q.pop(uid, None)
            _atomic_write_json(HUMAN_Q, new_q)
        except Exception:
            # rollback any partial side effects
            _restore_json_file(hist_path, hist_existed, old_hist)
            _restore_json_file(sil_path, sil_existed, old_sil)
            _restore_json_file(auto_path, auto_existed, old_auto)
            _atomic_write_json(HUMAN_Q, old_q)
            raise

        try:
            _append_audit(event)
        except Exception:
            # rollback state changes (no ghost audit)
            _restore_json_file(hist_path, hist_existed, old_hist)
            _restore_json_file(sil_path, sil_existed, old_sil)
            _restore_json_file(auto_path, auto_existed, old_auto)
            _atomic_write_json(HUMAN_Q, old_q)
            raise
        return {"ok": True, "item": _public_item(item)}


def owner_summary(uid, actor="", summary="", needs_owner_decision=True, lock_ver=None, admin_override=False):
    uid, err = _require_uid(uid)
    if err:
        return err
    actor = str(actor or "").strip()
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None:
            return {"ok": False, "error": "not found", "uid": uid}
        before = _norm(raw, uid=uid)
        ok, cerr = _check_lock(before, lock_ver, required=True)
        if not ok:
            return cerr
        allowed, aerr = _can_mutate_claimed(before, actor, allow_admin=bool(admin_override))
        if not allowed:
            return aerr
        cur = _norm(dict(before), uid=uid)
        cur.update({"status": "waiting_owner", "needs_owner_decision": bool(needs_owner_decision),
                    "owner_summary": _mask_text(summary), "risk": "money"})
        cur["updated_at"] = _now()
        cur["last_actor"] = actor
        cur["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        cur = _sanitize_item(cur)
        event = _audit_event("owner_summary", actor, before, cur, note=summary)
        old_q = dict(q)
        new_q = dict(q)
        new_q[uid] = cur
        _commit_queue(old_q, new_q, event)
        return {"ok": True, "item": _public_item(cur)}


def mark_escalated(uid, actor="", level=0, reason="", lock_ver=None, admin_override=False):
    uid, err = _require_uid(uid)
    if err:
        return err
    actor = str(actor or "").strip()
    try:
        level = int(level or 0)
    except Exception:
        level = 0
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None:
            return {"ok": False, "error": "not found", "uid": uid}
        before = _norm(raw, uid=uid)
        ok, cerr = _check_lock(before, lock_ver, required=True)
        if not ok:
            return cerr
        allowed, aerr = _can_mutate_claimed(before, actor, allow_admin=bool(admin_override))
        if not allowed:
            return aerr
        cur = _norm(dict(before), uid=uid)
        cur.update({"escalate_level": level, "escalate_at": _now(), "note": _mask_text(reason)})
        cur["updated_at"] = _now()
        cur["last_actor"] = actor
        cur["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        cur = _sanitize_item(cur)
        event = _audit_event("escalate", actor, before, cur, note=reason)
        old_q = dict(q)
        new_q = dict(q)
        new_q[uid] = cur
        _commit_queue(old_q, new_q, event)
        return {"ok": True, "item": _public_item(cur)}


def upsert_queue_item(uid, **fields):
    """Create/update a queue item while preserving unknown fields (compat)."""
    uid, err = _require_uid(uid)
    if err:
        return err
    with _WLOCK:
        q = _load_q()
        cur = _norm(q.get(uid) or {"uid": uid, "at": _now(), "ts": time.time(), "created_at": _now()}, uid=uid)
        for k, v in (fields or {}).items():
            if v is not None:
                cur[k] = v
        cur["uid"] = uid
        cur["updated_at"] = _now()
        if not cur.get("created_at"):
            cur["created_at"] = str(cur.get("at") or _now())
        cur = _sanitize_item(cur)
        q[uid] = cur
        _save_q(q)
        return {"ok": True, "item": _public_item(cur)}
