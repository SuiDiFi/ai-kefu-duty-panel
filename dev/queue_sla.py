# -*- coding: utf-8 -*-
"""Shared SLA calculations for human_queue (PR-2).

Fields are derived from the task creation timestamp (`ts`, or legacy `created_at`/`at`)
and the current risk class. Thresholds follow the 2026-12-25 approved draft:
  normal: first due 10m, L1 30m, L2 2h, L3 6h
  money/dispute: first due 5m, L1 30m, L2 2h, L3 24h
"""
from __future__ import annotations

import datetime as _dt
import time

FIRST_DUE_NORMAL = 10 * 60
FIRST_DUE_MONEY = 5 * 60
CLAIM_DUE_NORMAL = 15 * 60
CLAIM_DUE_MONEY = 10 * 60
_THRESHOLDS_NORMAL = (30 * 60, 2 * 3600, 6 * 3600)
_THRESHOLDS_MONEY = (30 * 60, 2 * 3600, 24 * 3600)
STAGE_LABELS_NORMAL = ("", "30分钟", "2小时", "6小时")
STAGE_LABELS_MONEY = ("", "30分钟", "2小时", "24小时")


def parse_ts(s):
    try:
        return time.mktime(_dt.datetime.strptime(str(s or ""), "%Y-%m-%d %H:%M:%S").timetuple())
    except Exception:
        return 0.0


def created_ts(item, fallback=None):
    it = item or {}
    try:
        ts = float(it.get("ts") or 0)
    except Exception:
        ts = 0.0
    if ts > 0:
        return ts
    for key in ("created_at", "at"):
        got = parse_ts(it.get(key))
        if got > 0:
            return got
    if fallback is not None:
        return float(fallback)
    return time.time()


def sla_class(item):
    it = item or {}
    risk = str(it.get("risk") or "normal").strip().lower()
    needs = bool(it.get("needs_owner_decision"))
    return "money" if (risk == "money" or needs) else "normal"


def thresholds(item):
    return _THRESHOLDS_MONEY if sla_class(item) == "money" else _THRESHOLDS_NORMAL


def first_due_ts(item):
    sec = FIRST_DUE_MONEY if sla_class(item) == "money" else FIRST_DUE_NORMAL
    return created_ts(item) + sec


def claim_due_ts(item):
    sec = CLAIM_DUE_MONEY if sla_class(item) == "money" else CLAIM_DUE_NORMAL
    return created_ts(item) + sec


def escalation_level(item, now=None):
    now = float(now if now is not None else time.time())
    created = created_ts(item, now)
    lvl = 0
    for i, sec in enumerate(thresholds(item)):
        if now - created >= sec:
            lvl = i + 1
    return lvl


def next_escalate_ts(item, now=None):
    now = float(now if now is not None else time.time())
    created = created_ts(item, now)
    for sec in thresholds(item):
        due = created + sec
        if now < due:
            return due
    return 0.0


def fmt_ts(ts):
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return ""


def stage_label(item, level=None):
    lvl = escalation_level(item) if level is None else int(level or 0)
    labels = STAGE_LABELS_MONEY if sla_class(item) == "money" else STAGE_LABELS_NORMAL
    if 0 <= lvl < len(labels):
        return labels[lvl]
    return ""


def apply_sla(item, now=None):
    """Return the persisted SLA projection for one queue item."""
    now = float(now if now is not None else time.time())
    item = item or {}
    cls = sla_class(item)
    created = created_ts(item, now)
    first_sec = FIRST_DUE_MONEY if cls == "money" else FIRST_DUE_NORMAL
    level = escalation_level(item, now)
    nxt = next_escalate_ts(item, now)
    return {
        "first_due_at": fmt_ts(created + first_sec),
        "escalate_at": fmt_ts(nxt) if nxt else "",
        "escalate_level": level,
        "sla_class": cls,
    }
