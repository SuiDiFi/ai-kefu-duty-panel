# -*- coding: utf-8 -*-
"""P0-A2: human queue backend APIs / state machine / audit.

Read-only friendly: no frontend, no external notifications.
State is stored in human_queue.json; audit is appended to hq_audit.jsonl.
"""
from __future__ import annotations

import json
import os
import time
import datetime as _dt

from panel_common import HUMAN_Q, ST, kw, _WLOCK

HQ_AUDIT = os.path.join(ST, "hq_audit.jsonl")


def _now():
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_q():
    d = kw.load_json(HUMAN_Q, {})
    return d if isinstance(d, dict) else {}


def _save_q(d):
    kw.save_json(HUMAN_Q, d)


def _mask_text(v, keep=24):
    s = str(v or "")
    if not s:
        return ""
    # de-identify: never emit raw text that may contain phone/order numbers.
    # Keep a tiny non-sensitive hint and length only.
    head = s[:4]
    return head + "***<redacted:" + str(len(s)) + ">"


def _audit(event):
    os.makedirs(os.path.dirname(HQ_AUDIT), exist_ok=True)
    with open(HQ_AUDIT, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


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


def list_queue(status="", assignee="", limit=200):
    q = _load_q()
    items = []
    for uid, v in q.items():
        it = _norm(v, uid=uid)
        if status and str(it.get("status")) != str(status):
            continue
        if assignee and str(it.get("assignee")) != str(assignee):
            continue
        items.append(it)
    items.sort(key=lambda x: (str(x.get("claimed_at") or ""), float(x.get("ts") or 0), str(x.get("uid") or "")), reverse=True)
    try:
        lim = max(1, min(int(limit or 200), 1000))
    except Exception:
        lim = 200
    return {"ok": True, "items": items[:lim], "total": len(items)}


def _require_uid(uid):
    uid = str(uid or "").strip()
    if not uid:
        return None, {"ok": False, "error": "uid required"}
    return uid, None


def _check_lock(cur, lock_ver, *, required=True):
    if lock_ver is None or str(lock_ver) == "":
        if required:
            return False, {"ok": False, "error": "lock_ver required", "conflict": True, "item": cur}
        return True, None
    try:
        lv = int(lock_ver)
    except Exception:
        return False, {"ok": False, "error": "bad lock_ver", "conflict": True, "item": cur}
    if int(cur.get("lock_ver") or 0) != lv:
        return False, {"ok": False, "error": "lock conflict", "conflict": True, "item": cur}
    return True, None


def _snapshot(item):
    return {
        "status": item.get("status"),
        "assignee": item.get("assignee"),
        "lock_ver": item.get("lock_ver"),
        "needs_owner_decision": bool(item.get("needs_owner_decision")),
        "risk": item.get("risk"),
        "escalate_level": item.get("escalate_level"),
        "close_reason": item.get("close_reason"),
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
        "close_reason": str(after_item.get("close_reason") or "")[:120],
        "note_masked": _mask_text(note, 40),
        "owner_summary_masked": _mask_text(after_item.get("owner_summary"), 40),
    }


def _mutate(uid, actor, action, lock_ver=None, patch=None, allow_missing=False, *, require_lock=True):
    uid, err = _require_uid(uid)
    if err:
        return err
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None and not allow_missing:
            return {"ok": False, "error": "not found", "uid": uid}
        cur = _norm(raw or {"uid": uid, "at": _now(), "ts": time.time()}, uid=uid)
        ok, cerr = _check_lock(cur, lock_ver, required=require_lock)
        if not ok:
            return cerr
        before = _norm(dict(cur), uid=uid)
        if patch:
            cur.update(patch)
        cur["uid"] = uid
        cur["updated_at"] = _now()
        cur["last_actor"] = str(actor or "")
        cur["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        if cur.get("status") in ("resolved", "cancelled"):
            q.pop(uid, None)
        else:
            q[uid] = cur
        event = _audit_event(action, actor, before, cur, note=(patch or {}).get("note") or (patch or {}).get("close_reason") or "")
        _audit(event)
        _save_q(q)
        return {"ok": True, "item": cur}


def claim(uid, assignee="", actor="", lock_ver=None):
    assignee = str(assignee or actor or "").strip()
    if not assignee:
        return {"ok": False, "error": "assignee required"}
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
        # idempotent: same assignee claiming same claimed item at same version
        if cur.get("status") == "claimed" and str(cur.get("assignee")) == assignee:
            return {"ok": True, "item": cur, "idempotent": True}
        before = _norm(dict(cur), uid=uid)
        cur["status"] = "claimed"
        cur["assignee"] = assignee
        cur["claimed_at"] = _now()
        cur["updated_at"] = _now()
        cur["last_actor"] = str(actor or assignee)
        cur["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        q[uid] = cur
        event = _audit_event("claim", actor or assignee, before, cur)
        _audit(event)
        _save_q(q)
        return {"ok": True, "item": cur}


def release(uid, actor="", reason="", lock_ver=None):
    return _mutate(uid, actor, "release", lock_ver=lock_ver, require_lock=True,
                   patch={"status": "unclaimed", "assignee": "", "claimed_at": "", "note": str(reason or "")[:200]})


def resolve(uid, actor="", note="", outcome="resolved", lock_ver=None, archive_fn=None, cleanup_fn=None):
    uid, err = _require_uid(uid)
    if err:
        return err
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
        item = _norm(dict(before), uid=uid)
        item["status"] = status
        item["note"] = str(note or "")[:200]
        item["close_reason"] = str(note or "")[:200]
        item["closed_at"] = _now()
        item["closed_by"] = str(actor or "")
        item["updated_at"] = _now()
        item["last_actor"] = str(actor or "")
        item["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        # preserve original fields for archive; only add close metadata.
        archive_item = _norm(dict(before), uid=uid)
        archive_item["note"] = str(note or "")[:200]
        archive_item["close_reason"] = str(note or "")[:200]
        archive_item["closed_at"] = item["closed_at"]
        archive_item["closed_by"] = item["closed_by"]
        archive_item["status"] = status
        archive_item["lock_ver"] = item["lock_ver"]
        archive_item["updated_at"] = item["updated_at"]
        archive_item["last_actor"] = item["last_actor"]

        event = _audit_event("resolve", actor, before, item, note=note)
        # Audit must not be swallowed; audit failure must block state changes.
        _audit(event)
        # archive + cleanup + queue state update in same locked transaction; no swallowed exceptions.
        if archive_fn:
            archive_fn(archive_item)
        if cleanup_fn:
            cleanup_fn(uid)
        q.pop(uid, None)
        _save_q(q)
        return {"ok": True, "item": item}


def owner_summary(uid, actor="", summary="", needs_owner_decision=True, lock_ver=None):
    return _mutate(uid, actor, "owner_summary", lock_ver=lock_ver, require_lock=True,
                   patch={"status": "waiting_owner", "needs_owner_decision": bool(needs_owner_decision),
                          "owner_summary": str(summary or "")[:500], "risk": "money"})


def mark_escalated(uid, actor="", level=0, reason="", lock_ver=None):
    try:
        level = int(level or 0)
    except Exception:
        level = 0
    return _mutate(uid, actor, "escalate", lock_ver=lock_ver, require_lock=True,
                   patch={"escalate_level": level, "escalate_at": _now(), "note": str(reason or "")[:200]})


def upsert_queue_item(uid, **fields):
    """Create/update a queue item while preserving unknown fields (compat)."""
    uid, err = _require_uid(uid)
    if err:
        return err
    with _WLOCK:
        q = _load_q()
        cur = _norm(q.get(uid) or {"uid": uid, "at": _now(), "ts": time.time()}, uid=uid)
        for k, v in (fields or {}).items():
            if v is not None:
                cur[k] = v
        cur["uid"] = uid
        cur["updated_at"] = _now()
        q[uid] = cur
        _save_q(q)
        return {"ok": True, "item": cur}
