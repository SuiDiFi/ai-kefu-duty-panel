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
from urllib.parse import quote, urlsplit, urlunsplit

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


def safe_next(nxt):
    """站内安全落地路径：仅允许 / 开头的字母数字/-/_ 路径（如 /cplt/123），
    拒绝 //evil、带协议、反斜杠、..、查询串/片段等。非法返回空串。"""
    s = str(nxt or "")
    if not s or len(s) > 120:
        return ""
    if not s.startswith("/") or s.startswith("//") or "\\" in s:
        return ""
    if ".." in s or "//" in s:
        return ""
    if not re.match(r"^/[A-Za-z0-9_\-/]*$", s):
        return ""
    return s


def magic_short(uid, evt="panel", next=""):
    """用现成 magic_link 签发一次性面板直链，再登记成短链。失败返回空串。

    next：可选站内安全落地路径（经 safe_next 校验），验签成功后 302 到该路径；
    不传时行为与旧版完全一致（302 到 /）。
    """
    if magic_link is None:
        return ""
    try:
        url = magic_link.link(str(uid), evt=evt)
        if not url:
            return ""
        if not str(url).startswith("http"):
            b = _base_url()
            url = b + ("/" + str(url).lstrip("/") if b else str(url))
        nxt = safe_next(next)
        if nxt:
            url = str(url) + ("&" if "?" in str(url) else "?") + "next=" + quote(nxt, safe="/")
        return make(url)
    except Exception:
        return ""


PANEL_URL = "https://kf.monshop.cn/"


def cplt_short(cid):
    """投诉详情免密短链（落地 /cplt/<id> 直接打开投诉页并选中该单）；失败返回空串。"""
    try:
        cid = int(cid or 0)
    except Exception:
        return ""
    if cid <= 0:
        return ""
    return magic_short("boss", evt="cplt:%d" % cid, next="/cplt/%d" % cid)


def cplt_link(cid):
    """投诉处理入口：优先短链，签发/登记失败回退纯面板入口（不带 next）。"""
    return cplt_short(cid) or PANEL_URL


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


CPLT_PREFIX = {
    "new": "[投诉新单]",
    "first_overdue": "[投诉首响逾期]",
    "claim_overdue": "[投诉认领超时→运营店长]",
    "waiting_owner": "[投诉待店主决策→运营店长]",
    "stale_due": "[投诉挂起跟进到期]",
    "l1": "[投诉L1→运营店长]",
    "l2": "[投诉L2·同步店主]",
    "l3": "[投诉L3·同步店主]",
}
CPLT_EVENT_TXT = {
    "new": "新投诉待处理：请客服售后认领并首响",
    "first_overdue": "首响已超时（普通 10 分 / 资金 5 分），请立即处理",
    "claim_overdue": "认领超时仍未认领，升级运营店长协调",
    "waiting_owner": "需店主拍板（待店主决策）",
    "stale_due": "处理中挂起跟进到期（普通 24 时 / 资金 4 时）",
    "l1": "升级 L1（30 分钟未解决），请运营店长跟进",
    "l2": "升级 L2（2 小时未解决），同步店主",
    "l3": "升级 L3（最高档），同步店主并明确接手/处理决定",
}


def _mask_push(value, n=80):
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    try:
        import hq_mask
        s = hq_mask.mask_text(s)
    except Exception:
        pass
    return clip(s, n)


def complain(event, it, now_ts=None, link=""):
    """投诉推送正文（PR-B）：编号/事件/主题/商品/风险/状态/已等分钟/处理入口。"""
    it = it or {}
    ev = str(event or "")
    cid = it.get("cplt_id") or ""
    money = (it.get("sla_class") == "money" or it.get("risk") == "money")
    risk_txt = "资金/争议" if money else "普通"
    subj = _mask_push(it.get("subject") or "-", 80)
    goods = _mask_push(it.get("goods_name") or "-", 60)
    title = "%s 投诉#%s %s" % (CPLT_PREFIX.get(ev, "[投诉]"), cid, risk_txt)
    lines = [CPLT_EVENT_TXT.get(ev, ev), "主题：%s" % subj, "商品：%s" % goods, "风险：%s" % risk_txt]
    st_txt = {"unclaimed": "未认领", "claimed": "已认领", "waiting_owner": "待店主决策"}.get(
        str(it.get("status") or ""), "")
    if st_txt:
        who = str(it.get("assignee") or "").strip()
        lines.append("状态：%s%s" % (st_txt, (" · " + who) if who else ""))
    try:
        base_ts = float(it.get("clock_ts") or it.get("create_ts") or 0)
        if base_ts > 0 and now_ts:
            wait_min = max(0, int((float(now_ts) - base_ts) // 60))
            lines.append("已等：%d 分钟" % wait_min)
    except Exception:
        pass
    lines.append("处理入口：值守台 → 投诉工单（给客户的回复仍走官方接口，由人工点发）")
    body = "\n".join(lines)
    if link:
        body += "\n\n" + link_block(link)
    return title, body


def complain_summary(total, text, link=""):
    """存量投诉汇总推送（只发 1 条）。"""
    title = "[投诉存量汇总] 上线时未结 %d 条已标 backlog" % int(total or 0)
    body = str(text or "").strip()
    if link:
        body += "\n\n" + link_block(link)
    return title, body


def duty(uid, waited, since, reason, user_msg, last_msg, entry):
    """转人工督办：等待时长单独一行，原因/原话/入口各占一段。"""
    parts = ["客户 %s 已等 %s" % (uid, waited), "自 %s 转人工" % clip(since, 24),
             "", "原因：%s" % clip(reason, 100),
             "客户原话：%s" % clip(user_msg, 100),
             "最后一句：%s" % clip(last_msg, 100),
             "", "处理入口", entry]
    return "\n".join(parts)
