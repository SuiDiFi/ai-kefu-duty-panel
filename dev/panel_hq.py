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

from panel_common import HUMAN_Q, ST, kw, _WLOCK, AI_SILENCE, AI_AUTO, HQ_HIST
from hq_mask import mask_text as _mask_text, sanitize_item as _sanitize_item

HQ_AUDIT = os.path.join(ST, "hq_audit.jsonl")
AGENT_TOKEN_FILE = os.path.join(ST, "queue_agent_token")
ADMIN_ACTORS = {"panel", "admin", "owner", "店主", "管理员"}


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


def list_agent_tasks(status="", assignee="", limit=100):
    """Read-only sanitized queue feed for the after-sales agent (PR-1)."""
    q = _load_q()
    now = time.time()
    rows = []
    for uid, v in q.items():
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
        rows.append((ts, _agent_item(it, now)))
    rows.sort(key=lambda x: (x[0], x[1].get("uid") or ""))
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
        "lock_ver": item.get("lock_ver"),
        "needs_owner_decision": bool(item.get("needs_owner_decision")),
        "risk": item.get("risk"),
        "escalate_level": item.get("escalate_level"),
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
