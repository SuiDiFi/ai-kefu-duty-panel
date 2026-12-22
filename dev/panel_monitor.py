# -*- coding: utf-8 -*-
"""panel_monitor.py - ??????/?????P0-A1??

??????????????????????????????
- ?? stats ???JSON + ?? JSONL???? >= 90 ?
- /api/stream ?? from/to/cursor/limit???? rows?
- /api/hq_history ?? from/to/status/cursor/limit???? items?
"""
from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import threading
import time
import uuid

from panel_common import AUDIT_DIR, ST, kw

SNAP_DIR = os.path.join(ST, "monitor_snapshots")
SNAP_INDEX = os.path.join(SNAP_DIR, "stats_snapshots.jsonl")
_SNAP_LOCK = threading.RLock()


def _mkdir():
    try:
        os.makedirs(SNAP_DIR, exist_ok=True)
    except Exception:
        pass


def _parse_ts(s):
    s = str(s or "").strip()
    if not s:
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return int(_dt.datetime.strptime(s[:19], fmt).timestamp())
        except Exception:
            pass
    return 0


def _in_range(ts, from_s, to_s):
    f = _parse_ts(from_s)
    t = _parse_ts(to_s)
    has_range = bool(f or t)
    if has_range and not ts:
        return False
    if f and ts < f:
        return False
    # to ?????????
    if t:
        to_raw = str(to_s or "").strip()
        if len(to_raw) <= 10:
            t = t + 24 * 3600 - 1
        if ts > t:
            return False
    return True


def _iso_day(ts=None):
    return _dt.datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d")


def _atomic_write_json(path, obj):
    _mkdir()
    tmp = path + ".%s.%s.tmp" % (os.getpid(), uuid.uuid4().hex)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _prune_old(days=90):
    _mkdir()
    cutoff = time.time() - max(1, int(days or 90)) * 86400
    for fp in glob.glob(os.path.join(SNAP_DIR, "stats_*.json")):
        try:
            if os.path.getmtime(fp) < cutoff:
                os.remove(fp)
        except Exception:
            pass
    # prune jsonl index
    if os.path.exists(SNAP_INDEX):
        try:
            keep = []
            with open(SNAP_INDEX, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    ts = _parse_ts(obj.get("generated_at") or obj.get("day"))
                    if ts >= int(cutoff):
                        keep.append(obj)
            tmp = SNAP_INDEX + ".%s.%s.tmp" % (os.getpid(), uuid.uuid4().hex)
            with open(tmp, "w", encoding="utf-8") as f:
                for obj in keep[-5000:]:
                    f.write(json.dumps(obj, ensure_ascii=False) + "\n")
            os.replace(tmp, SNAP_INDEX)
        except Exception:
            pass


def build_stats_snapshot(overview_obj=None, days_keep=90):
    """???????????????????"""
    with _SNAP_LOCK:
        ov = overview_obj or {}
        needs = ov.get("needs") if isinstance(ov.get("needs"), list) else []
        needs_by_kind = {}
        for n in needs:
            k = str((n or {}).get("kind") or "unknown")
            needs_by_kind[k] = needs_by_kind.get(k, 0) + 1
        pending = ov.get("pending_actions") if isinstance(ov.get("pending_actions"), list) else []
        pend_by_status = {}
        pend_by_action = {}
        for p in pending:
            it = p if isinstance(p, dict) else {}
            st = str(it.get("status") or "unknown")
            ac = str(it.get("action") or it.get("type") or "unknown")
            pend_by_status[st] = pend_by_status.get(st, 0) + 1
            pend_by_action[ac] = pend_by_action.get(ac, 0) + 1
        hist = kw.load_json(os.path.join(ST, "hq_history.json"), []) or []
        if not isinstance(hist, list):
            hist = []
        today = _iso_day()
        hist_today = 0
        for r in hist:
            if not isinstance(r, dict):
                continue
            at = str(r.get("at") or r.get("time") or "")
            if at.startswith(today):
                hist_today += 1
        stats = ov.get("stats") if isinstance(ov.get("stats"), dict) else {}
        ai = {
            "total": int(stats.get("total") or 0),
            "reply": int(stats.get("reply") or 0),
            "transfer": int(stats.get("transfer") or 0),
            "silence": int(stats.get("silence") or 0),
            "takeover": int(stats.get("takeover") or 0),
        }
        oc = ov.get("open_cplts")
        if isinstance(oc, list):
            open_total = len(oc)
        elif isinstance(oc, dict):
            open_total = int(oc.get("total") or 0)
        else:
            try:
                open_total = int(oc or 0)
            except Exception:
                open_total = 0
        snap = {
            "day": today,
            "generated_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "open_cplts": {"total": open_total},
            "needs": {"total": len(needs), "by_kind": needs_by_kind},
            "pending_actions": {"total": len(pending), "by_status": pend_by_status, "by_action": pend_by_action},
            "ai": ai,
            "hq_history": {"total": len(hist), "today_new": hist_today},
            "mode": ov.get("mode"),
            "paused": bool(ov.get("paused")),
        }
        # keep only de-identified aggregate fields
        _mkdir()
        day_fp = os.path.join(SNAP_DIR, "stats_%s.json" % today)
        _atomic_write_json(day_fp, snap)
        # append index line (one per generation; cheap and auditable)
        with open(SNAP_INDEX, "a", encoding="utf-8") as f:
            f.write(json.dumps({"day": snap["day"], "generated_at": snap["generated_at"],
                                "open_total": (snap["open_cplts"] or {}).get("total", 0),
                                "needs_total": snap["needs"]["total"],
                                "pending_total": snap["pending_actions"]["total"],
                                "ai_total": ai["total"], "ai_transfer": ai["transfer"]},
                               ensure_ascii=False) + "\n")
        _prune_old(days_keep)
        return snap


def maybe_daily_snapshot(overview_fn, hour=8, minute=30, days_keep=90):
    """? 08:30 ?????????????????????????"""
    _mkdir()
    with _SNAP_LOCK:
        now = _dt.datetime.now()
        if (now.hour, now.minute) < (int(hour), int(minute)):
            return {"ok": False, "skipped": "before_window", "day": now.strftime("%Y-%m-%d")}
        day = now.strftime("%Y-%m-%d")
        day_fp = os.path.join(SNAP_DIR, "stats_%s.json" % day)
        if os.path.exists(day_fp):
            return {"ok": True, "skipped": "exists", "day": day, "path": day_fp}
        try:
            ov = overview_fn() if callable(overview_fn) else overview_fn
        except Exception as e:
            return {"ok": False, "error": str(e)[:160], "day": day}
        snap = build_stats_snapshot(ov, days_keep=days_keep)
        return {"ok": True, "created": True, "day": day, "path": day_fp, "snapshot": snap}


def list_snapshots(days=90, limit=120):
    _mkdir()
    out = []
    for fp in sorted(glob.glob(os.path.join(SNAP_DIR, "stats_*.json")), reverse=True):
        try:
            with open(fp, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            continue
        if len(out) >= max(1, int(limit or 120)):
            break
    cutoff = time.time() - max(1, int(days or 90)) * 86400
    out = [x for x in out if _parse_ts(x.get("generated_at") or x.get("day")) >= int(cutoff)]
    return out


def _iter_audit_rows(days=30, from_s="", to_s=""):
    files = sorted(glob.glob(os.path.join(AUDIT_DIR, "ai_*.jsonl")))
    if not files:
        return
    # When an explicit time range is provided, pick files by date name when possible.
    if str(from_s or "").strip() or str(to_s or "").strip():
        f_day = str(from_s or "")[:10].replace("-", "")
        t_day = str(to_s or "")[:10].replace("-", "")
        selected = []
        for fp in files:
            base = os.path.basename(fp)
            # expected: ai_YYYYMMDD.jsonl
            day = ""
            if base.startswith("ai_") and base.endswith(".jsonl"):
                day = base[3:11]
            if day.isdigit():
                if f_day and day < f_day:
                    continue
                if t_day and day > t_day:
                    continue
                selected.append(fp)
            else:
                # unknown naming: keep it safe
                selected.append(fp)
        files = selected
    else:
        files = files[-max(1, int(days or 30)):]

    for fp in files:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(r, dict):
                        r["_ts"] = _parse_ts(r.get("at") or r.get("time"))
                        yield r
        except Exception:
            continue


def query_stream(days=30, from_s="", to_s="", limit=100, cursor=0):
    rows = []
    for r in _iter_audit_rows(days=days, from_s=from_s, to_s=to_s):
        ts = int(r.get("_ts") or 0)
        if not _in_range(ts, from_s, to_s):
            continue
        rows.append({
            "at": r.get("at", ""), "uid": str(r.get("uid") or ""),
            "user_msg": (r.get("user_msg") or "")[:200],
            "reply": (r.get("reply") or "")[:300],
            "action": r.get("action", ""), "sent": r.get("sent"),
            "tools": r.get("tools") or [], "latency_ms": r.get("latency_ms", 0),
            "skip": r.get("skip", ""), "transfer": (r.get("transfer") or {}).get("reason", ""),
        })
    rows.sort(key=lambda x: (x.get("at") or ""), reverse=True)
    total = len(rows)
    try:
        c = max(0, int(cursor or 0))
    except Exception:
        c = 0
    try:
        n = max(1, min(int(limit or 100), 500))
    except Exception:
        n = 100
    page = rows[c:c + n]
    next_cursor = c + n if (c + n) < total else None
    return {"rows": page, "total": total, "limit": n, "cursor": c, "next_cursor": next_cursor,
            "days": max(1, int(days or 30)), "from": from_s or "", "to": to_s or ""}


def query_hq_history(items, from_s="", to_s="", status="", limit=100, cursor=0):
    src = items if isinstance(items, list) else []
    rows = []
    st = str(status or "").strip().lower()
    for r in src:
        if not isinstance(r, dict):
            continue
        # Prefer creation/open time (at) over archive time (closed_at) to avoid cross-day misplacement.
        ts = _parse_ts(r.get("at") or r.get("time") or r.get("created_at") or r.get("closed_at"))
        if not _in_range(ts, from_s, to_s):
            continue
        if st:
            r_status = str(r.get("status") or ("superseded" if r.get("superseded") else "closed")).lower()
            if r_status != st:
                continue
        rows.append(r)

    def _k(x):
        return (str(x.get("at") or x.get("time") or x.get("created_at") or x.get("closed_at") or ""), str(x.get("uid") or ""))
    rows.sort(key=_k, reverse=True)
    total = len(rows)
    try:
        c = max(0, int(cursor or 0))
    except Exception:
        c = 0
    try:
        n = max(1, min(int(limit or 100), 500))
    except Exception:
        n = 100
    page = rows[c:c + n]
    next_cursor = c + n if (c + n) < total else None
    return {"items": page, "total": total, "limit": n, "cursor": c, "next_cursor": next_cursor,
            "from": from_s or "", "to": to_s or "", "status": st}
