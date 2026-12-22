# -*- coding: utf-8 -*-
"""Shared masking helpers for human queue persistence / API / audit.

Keep structural fields intact (media paths, card route/type enums) while
removing phone numbers, order numbers, card codes and long digit runs.
"""
from __future__ import annotations

import re

_PHONE_DASH_RE = re.compile(r"(?<!\d)1\d{2}[-\s]\d{4}[-\s]\d{4}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)(1\d{10})(?!\d)")
_ORDER_RE = re.compile(r"(?<![A-Za-z0-9])(S[A-Z0-9]{6,}|[A-Z]{1,4}\d{8,}|20\d{10,})(?![A-Za-z0-9])")
# Card codes with separators: uppercase/digit segments only, so snake_case
# identifiers such as self_service are never touched.
_DASH_CODE_RE = re.compile(r"\b[A-Z0-9]{3,6}(?:[-_][A-Z0-9]{3,6})+\b")
_CODE_RE = re.compile(r"\b(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{10,}\b")
_UPPER_CODE_RE = re.compile(r"\b[A-Z]{10,}\b")
_DIGIT_RE = re.compile(r"\d{4,}")

_SENSITIVE_FIELDS = ("owner_summary", "reason", "last_msg", "first_msg",
                     "vision", "ordersn", "note", "close_reason")

_CARD_ENUM_KEYS = {"route", "type", "decision", "action", "kind", "status",
                   "ok", "self_service", "result", "code"}
_CARD_STRICT_KEYS = {"ordersn", "order_sn", "phone", "mobile", "card",
                     "card_no", "code", "reason", "summary", "note",
                     "user_text", "last_msg"}


def mask_pii(value):
    """Replace sensitive patterns in text without truncating or mangling words."""
    s = str(value or "")
    if not s:
        return ""
    s = _PHONE_DASH_RE.sub("[phone]", s)
    s = _PHONE_RE.sub("[phone]", s)
    s = _ORDER_RE.sub("[order]", s)
    s = _DASH_CODE_RE.sub("[token]", s)
    s = _UPPER_CODE_RE.sub("[token]", s)
    s = _CODE_RE.sub("[token]", s)
    s = _DIGIT_RE.sub(lambda m: "[n" + str(len(m.group(0))) + "]", s)
    return s


def mask_text(value, keep=0):
    """Mask free-text queue fields; keep output short for storage/audit."""
    s = mask_pii(value).strip()
    if len(s) > 48:
        s = s[:48] + "...<redacted>"
    return s if s else "[redacted]"


def sanitize_value(value, depth=0):
    if depth > 4:
        return "[redacted]"
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, dict):
        return {str(k): sanitize_value(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_value(x, depth + 1) for x in value]
    return value


def sanitize_card(value, depth=0):
    """Sanitize an after-sale decision card while preserving its UI structure."""
    if depth > 5:
        return "[redacted]"
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            ks = str(k)
            if ks in _CARD_ENUM_KEYS:
                out[ks] = v
            elif ks in _CARD_STRICT_KEYS and isinstance(v, str):
                out[ks] = mask_text(v)
            else:
                out[ks] = sanitize_card(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [sanitize_card(x, depth + 1) for x in value]
    if isinstance(value, str):
        return mask_pii(value)
    return value


def sanitize_item(item):
    it = dict(item or {})
    for k in _SENSITIVE_FIELDS:
        if it.get(k):
            it[k] = sanitize_value(it.get(k))
    if isinstance(it.get("card"), dict):
        it["card"] = sanitize_card(it["card"])
    # media is a server-side upload path; never mask it or the image breaks.
    return it


def sanitize_queue(d):
    if not isinstance(d, dict):
        return d
    return {str(k): (sanitize_item(v) if isinstance(v, dict) else v) for k, v in d.items()}
