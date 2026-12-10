#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信 BOT 推送：免密直链短链 + 统一正文排版。

设计边界：
  * 只登记 magic_link 已经签好的一次性 URL，不重新签发 token，不绕过验签；
  * 短码 6 字节随机（约 48bit），30 分钟过期，映射落 state/short_links.json；
  * 面板进程提供 /s/<code> 302 跳转；短链本身可转发，但 token 仍是一次性的；
  * 任何异常都返回空串，调用点保留原长链行为，绝不因为短链失败丢消息。
"""
import json
import os
import re
import secrets
import tempfile
import time
from urllib.parse import urlsplit, urlunsplit

BASE = os.environ.get("KF_OPS_BASE", "/root/kefu_ops")
STATE_DIR = os.environ.get("KF_SHORT_STATE", os.path.join(BASE, "state"))
MAP_FILE = os.path.join(STATE_DIR, "short_links.json")
LOCK_FILE = MAP_FILE + ".lock"
TTL_SEC = 1800
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")

try:
    import magic_link
except Exception:
    magic_link = None

try:
    import fcntl
except Exception:
    fcntl = None


def _lock(fh, exclusive):
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)


def _unlock(fh):
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_codes():
    try:
        with open(MAP_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d.get("codes") if isinstance(d, dict) and isinstance(d.get("codes"), dict) else {}
    except Exception:
        return {}


def _base_url(url=""):
    if magic_link is not None:
        try:
            b = str(magic_link.base_url() or "").rstrip("/")
            if b:
                return b
        except Exception:
            pass
    if url:
        p = urlsplit(url)
        if p.scheme and p.netloc:
            return urlunsplit((p.scheme, p.netloc, "", "", ""))
    return ""


def make(url, ttl=TTL_SEC):
    """登记一条 URL，返回站点短链；失败返回空串（调用方回退原链）。"""
    if not url:
        return ""
    base = _base_url(url)
    if not base:
        return ""
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOCK_FILE, "a+") as lk:
            _lock(lk, True)
            try:
                codes = _read_codes()
                now = time.time()
                for k in list(codes):
                    try:
                        if float((codes[k] or {}).get("exp", 0)) <= now:
                            codes.pop(k, None)
                    except Exception:
                        codes.pop(k, None)
                code = secrets.token_urlsafe(6)
                while code in codes:
                    code = secrets.token_urlsafe(6)
                codes[code] = {"url": url, "exp": now + max(1, int(ttl))}
                fd, tmp = tempfile.mkstemp(prefix=".short_", dir=STATE_DIR)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        os.chmod(tmp, 0o600)
                        json.dump({"codes": codes}, f, ensure_ascii=False)
                    os.replace(tmp, MAP_FILE)
                except Exception:
                    try:
                        os.unlink(tmp)
                    except Exception:
                        pass
                    raise
            finally:
                _unlock(lk)
        return base + "/s/" + code
    except Exception:
        return ""


def resolve(code):
    """面板 /s/<code> 用：命中且未过期返回原 URL，否则空串。"""
    if not CODE_RE.match(str(code or "")):
        return ""
    try:
        with open(LOCK_FILE, "a+") as lk:
            _lock(lk, False)
            try:
                item = _read_codes().get(str(code)) or {}
            finally:
                _unlock(lk)
        if float(item.get("exp", 0)) <= time.time():
            return ""
        return str(item.get("url") or "")
    except Exception:
        return ""


def magic_short(uid, evt="panel"):
    """用现成 magic_link 签发一次性面板直链，再登记成短链。失败返回空串。"""
    if magic_link is None:
        return ""
    try:
        url = magic_link.link(str(uid), evt=evt)
        if not url:
            return ""
        if not str(url).startswith("http"):
            b = _base_url()
            url = b + ("/" + str(url).lstrip("/") if b else str(url))
        return make(url)
    except Exception:
        return ""


def clip(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[:n - 1] + "…"


def short_time(s):
    """微信里只显示月-日 时:分，秒和年份是噪音。"""
    m = re.search(r"(\d{2})-(\d{2})[ T](\d{2}):(\d{2})", str(s or ""))
    return "%s-%s %s:%s" % m.groups() if m else clip(s, 24)


def alert_title(level, uid):
    return "[客服%s] 客户 %s" % (level, uid)


def link_block(url, note="30 分钟内有效 · 仅限一次 · 请勿转发"):
    return "进值守台\n%s\n%s" % (note, url)


def watch(ev, link=""):
    """客服 L2/L3 告警：三段式（最新消息 / 最近对话 / 处理入口）。"""
    uid = ev.get("uid")
    parts = ["客户 %s 刚发来：" % uid, clip(ev.get("last_msg"), 140),
             "时间 %s" % short_time(ev.get("last_time"))]
    ctx = ev.get("history") or []
    if ctx:
        lines = ["%s %s：%s" % (clip((h.get("time") or "")[11:16], 5),
                               h.get("from") or "?", clip(h.get("msn"), 60))
                 for h in ctx[-3:]]
        parts += ["", "最近对话"] + lines
    if link:
        parts += ["", link_block(link)]
    return "\n".join(parts)


def ai(level, uid, user_msg, lines, when="", link=""):
    """AI 值守提醒：处理结果单独成段，不跟客户原话挤在一起。"""
    parts = ["客户 %s · %s" % (uid, level), clip(user_msg, 140)]
    if when:
        parts.append("时间 %s" % short_time(when))
    extra = [clip(x, 120) for x in (lines or []) if x]
    if extra:
        parts += ["", "处理摘要"] + ["· " + x for x in extra[:6]]
    if link:
        parts += ["", link_block(link)]
    return "\n".join(parts)


def duty(uid, waited, since, reason, user_msg, last_msg, entry):
    """转人工督办：等待时长单独一行，原因/原话/入口各占一段。"""
    parts = ["客户 %s 已等 %s" % (uid, waited), "自 %s 转人工" % clip(since, 24),
             "", "原因：%s" % clip(reason, 100),
             "客户原话：%s" % clip(user_msg, 100),
             "最后一句：%s" % clip(last_msg, 100),
             "", "处理入口", entry]
    return "\n".join(parts)
