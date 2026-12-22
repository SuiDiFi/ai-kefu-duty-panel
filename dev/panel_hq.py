# -*- coding: utf-8 -*-
"""P0-A2: ????????? / ??-??-?? API / ???

???????????????????????
??? human_queue.json ???????????????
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


def _audit(event):
    try:
        os.makedirs(os.path.dirname(HQ_AUDIT), exist_ok=True)
        with open(HQ_AUDIT, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _norm(item, uid=""):
    it = dict(item or {})
    it["uid"] = str(it.get("uid") or uid or "")
    # ??????? status ?? unclaimed?????
    it.setdefault("status", "unclaimed")
    it.setdefault("reason", "")
    it.setdefault("source", "ai_transfer")
    it.setdefault("risk", "normal")
    it.setdefault("needs_owner_decision", False)
    it.setdefault("owner_summary", "")
    it.setdefault("assignee", "")
    it.setdefault("claimed_at", "")
    it.setdefault("lock_ver", 0)
    it.setdefault("created_at", it.get("at") or "")
    it.setdefault("updated_at", it.get("at") or it.get("created_at") or "")
    it.setdefault("last_actor", "")
    it.setdefault("escalate_level", 0)
    it.setdefault("escalate_at", "")
    it.setdefault("note", "")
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
    out = []
    st = str(status or "").strip().lower()
    asg = str(assignee or "").strip().lower()
    for uid, item in q.items():
        n = _norm(item, uid=uid)
        if st and str(n.get("status") or "").lower() != st:
            continue
        if asg and str(n.get("assignee") or "").lower() != asg:
            continue
        out.append(n)
    out.sort(key=lambda x: (str(x.get("updated_at") or ""), str(x.get("created_at") or "")), reverse=True)
    try:
        lim = max(1, min(int(limit or 200), 1000))
    except Exception:
        lim = 200
    return {"ok": True, "items": out[:lim], "total": len(out)}


def _require_uid(uid):
    uid = str(uid or "").strip()
    if not uid:
        return None, {"ok": False, "error": "uid required"}
    return uid, None


def _check_lock(cur, lock_ver):
    if lock_ver is None or str(lock_ver) == "":
        return True, None
    try:
        lv = int(lock_ver)
    except Exception:
        return False, {"ok": False, "error": "bad lock_ver", "conflict": True, "item": cur}
    if int(cur.get("lock_ver") or 0) != lv:
        return False, {"ok": False, "error": "lock conflict", "conflict": True, "item": cur}
    return True, None


def _mutate(uid, actor, action, lock_ver=None, patch=None, allow_missing=False):
    uid, err = _require_uid(uid)
    if err:
        return err
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None and not allow_missing:
            return {"ok": False, "error": "not found", "uid": uid}
        cur = _norm(raw or {"uid": uid, "at": _now(), "ts": time.time()}, uid=uid)
        ok, cerr = _check_lock(cur, lock_ver)
        if not ok:
            return cerr
        before = {"status": cur.get("status"), "assignee": cur.get("assignee"), "lock_ver": cur.get("lock_ver")}
        if patch:
            cur.update(patch)
        cur["uid"] = uid
        cur["updated_at"] = _now()
        cur["last_actor"] = str(actor or "")
        cur["lock_ver"] = int(before.get("lock_ver") or 0) + 1
        if cur.get("status") in ("resolved", "cancelled"):
            # resolved items leave active queue; history is handled by caller (panel hist_archive).
            q.pop(uid, None)
            action_status = cur.get("status")
        else:
            q[uid] = cur
            action_status = cur.get("status")
        _save_q(q)
        _audit({"at": cur["updated_at"], "uid": uid, "action": action, "actor": str(actor or ""),
                "before": before, "after": {"status": action_status, "assignee": cur.get("assignee"), "lock_ver": cur.get("lock_ver")},
                "note": str((patch or {}).get("note") or "")[:200]})
        return {"ok": True, "item": cur}


def claim(uid, assignee="", actor="", lock_ver=None):
    assignee = str(assignee or actor or "").strip()
    if not assignee:
        return {"ok": False, "error": "assignee required"}
    with _WLOCK:
        q = _load_q()
        raw = q.get(uid)
        if raw is None:
            return {"ok": False, "error": "not found", "uid": uid}
        cur = _norm(raw, uid=uid)
        # idempotent: same assignee claiming same claimed item
        if cur.get("status") == "claimed" and str(cur.get("assignee")) == assignee:
            return {"ok": True, "item": cur, "idempotent": True}
        ok, cerr = _check_lock(cur, lock_ver)
        if not ok:
            return cerr
    return _mutate(uid, actor or assignee, "claim", lock_ver=lock_ver,
                   patch={"status": "claimed", "assignee": assignee, "claimed_at": _now()})


def release(uid, actor="", reason="", lock_ver=None):
    return _mutate(uid, actor, "release", lock_ver=lock_ver,
                   patch={"status": "unclaimed", "assignee": "", "claimed_at": "", "note": str(reason or "")[:200]})


def resolve(uid, actor="", note="", outcome="resolved", lock_ver=None):
    status = "cancelled" if str(outcome or "").lower() == "cancelled" else "resolved"
    return _mutate(uid, actor, "resolve", lock_ver=lock_ver,
                   patch={"status": status, "note": str(note or "")[:200], "close_reason": str(note or "")[:200],
                          "closed_at": _now(), "closed_by": str(actor or "")})


def owner_summary(uid, actor="", summary="", needs_owner_decision=True, lock_ver=None):
    return _mutate(uid, actor, "owner_summary", lock_ver=lock_ver,
                   patch={"status": "waiting_owner", "needs_owner_decision": bool(needs_owner_decision),
                          "owner_summary": str(summary or "")[:500], "risk": "money"})


def mark_escalated(uid, actor="", level=0, reason="", lock_ver=None):
    try:
        level = int(level or 0)
    except Exception:
        level = 0
    return _mutate(uid, actor, "escalate", lock_ver=lock_ver,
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
