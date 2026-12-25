#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_mobile.py — 手机端值守台服务（:8890，nginx /m/ 反代）
====================================================================
定位（与主线 kefu_panel.py 文件级隔离，零冲突）：
  老板手机 -> https://kf.monshop.cn/m/ -> nginx location /m/ -> 本服务
  前端 SPA：mobile/index.html（三主题：指挥台/浅色/深色）
  本服务只做：静态托管 + JSON API + 会话/鉴权

数据与写操作全部复用主线同链路（与微信命令通道、PC 面板语义一致）：
  * 读：state/*.json（human_queue/ai_transfer/duty_todo/customer_needs/
       hq_history）+ ai/audit 今日流水 + MySQL xinmeng_kefu_log（对话）
  * 发消息：kw.ws_send（= 面板 /api/send，坐席 k1 经站点 WS 发给客户）
  * 写操作：daemon.execute_write（= 微信命令通道的接管/销账/急停/恢复）
  * 工单：ka.confirm / ka.reject（= 面板 /api/confirm /api/reject）
  * 留档删除/需求操作：回环面板 /api/hist_del /api/need_op（面板进程是共享状态唯一写入者）
  * 鉴权：panel_auth.json 账密（与面板同一文件，改密码双向同步）
          + magic_link.verify（免密直链，与面板/微信推送同密钥）

API：
  POST /api/login {user,pass}          -> {ok,user} + Set-Cookie kf_msid
  POST /api/logout
  GET  /?magic=<token>                 -> 验签通过 302 / + Set-Cookie（失败回落 /login）
  GET  /m/s/<code>                     -> 短链解析 302 到原 ?magic= 直链（无效/过期 404）
  GET  /api/bootstrap                  -> 一次拉全（needs/sessions/acts/demands/hist/
                                          services/hb/paused/stats/me）
  GET  /api/conv?uid=                  -> 完整对话流（MySQL，from=user/kefu）
  POST /api/send {uid,text}            -> 发消息给客户（500 字上限）
  POST /api/op {op,uid}                -> takeover/close/pause/resume
  POST /api/act {id,ok,text}           -> 工单执行(ok=1)/驳回
  POST /api/demand {uid,topic,op}      -> 需求 solved / delete
  POST /api/link                       -> 生成免密直链（转发备用）
  GET  /api/kb                         -> 知识库话术（插入回复框用）

安全：
  * 会话 Cookie kf_msid：HttpOnly + SameSite=Lax，12 小时，state/mobile_sessions.json
  * magic 令牌一次性 + 30 分钟（magic_link 保证）；失败静默回落登录页
  * 全部写操作记 logs/kefu_mobile.log（daemon 侧另有 clawbot_cmd.log 审计）
  * 只监听 127.0.0.1（外网只经 nginx /m/ 进入，与面板同模型）

用法：
  python3 kefu_mobile.py            # 前台（调试）
  systemctl start kefu-mobile       # 服务化（部署脚本安装）
"""
import base64
import datetime
import io
import json
import os
import posixpath
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, urlsplit, urlunsplit, parse_qs

BASE = os.environ.get("KEFU_BASE", "/root/kefu_ops")
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "clawbot"))

import kefu_watch as kw          # noqa: E402  ws_send / db_query / load_json / now_str
import kefu_action as ka         # noqa: E402  工单 confirm/reject
from panel_shared import (       # noqa: E402  纯读数据采集（与面板共用，绝不 import panel_ops）
    today_audit, hist_load, hist_closed_uids, needs_load, demands,
    svc_active_map, cached, cache_clear,
)

# 手机端专用只读查询用的 mysql 配置（与 ai/hanging.py 同源同路径）。
# ⚠️ 不要用 kw.db_query —— 它返回整个字符串而非 list，详见 _mdb 的踩坑说明。
MYCNF = os.path.join(BASE, ".my.cnf")

try:
    import magic_link            # noqa: E402  免密直链验签/签发
except Exception:
    magic_link = None

try:
    import push_fmt              # noqa: E402  微信免密直链短链解析
except Exception:
    push_fmt = None

# 手机指挥台功能对齐（2026-10-20）：与面板同源的**只读**采集。
# 面板能看未结投诉 / 悬空款，手机以前完全看不到——老板在外面就漏了这两类事。
# ⚠️ 只 import 只读函数；资金/发货类动作（补单、换货、投诉回复）**不进手机端**，
#    手机定位是"看和简单回复"，不是"执行资金动作"，避免误触。
try:
    from ai import ticketsync as tsy
except Exception:
    tsy = None
try:
    from ai import hanging as hgm
except Exception:
    hgm = None


def _mdb(sql, timeout=25):
    """手机端专用只读查询。

    ⚠️ 2026-10-20 踩的坑（**别再改用 kw.db_query**）：
      `kefu_watch.db_query()` 返回的是**一整个字符串**（p.stdout.decode().strip()），
      不是 list of tuples。按 `for r in rows: r[5]` 那样用会变成**逐字符迭代**，
      产出几千条垃圾数据、把 bootstrap 响应撑到异常，手机端直接打不开
      （curl 52 Empty reply）。已回滚过一次。
      这里照 `ai/hanging.py:_q()` 的正确模式写：返回按 tab 拆分的 list，
      用 /usr/bin/mysql 绝对路径 + 显式 timeout。
    """
    cmd = ["/usr/bin/mysql", "--defaults-file=" + MYCNF, "monkm",
           "--batch", "--raw", "-N", "-e", sql]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout)
    except Exception:
        return []
    if p.returncode != 0:
        return []
    rows = []
    for line in (p.stdout or b"").decode("utf-8", "ignore").split("\n"):
        if not line.strip():
            continue
        rows.append(line.split("\t"))
    return rows


def load_open_complains(limit=20):
    """未结投诉（只读）。与面板「投诉工单」页同口径：delete_time=0 且 status in (1,2)。"""
    try:
        rows = _mdb(
            "select id,uid,ordersn,goods_name,status,create_time "
            "from xinmeng_complain where delete_time=0 and status in (1,2) "
            "order by create_time asc limit %d" % int(limit))
    except Exception:
        return []
    out = []
    for r in (rows or []):
        if len(r) < 6:
            continue
        try:
            ct = int(r[5] or 0)
            waited = int((time.time() - ct) // 60) if ct else 0
        except Exception:
            waited = 0
        try:
            st = int(r[4] or 0)
        except Exception:
            st = 0
        out.append({
            "id": r[0],
            "uid": str(r[1] or ""),
            "ordersn": r[2] or "",
            "goods": r[3] or "",
            "status": st,
            "waited_min": waited,
        })
    return out


def load_hanging(limit=50):
    """疑似悬空款（只读）。

    注意坑：`hanging.scan(days=7)` 默认 days=7 —— 与面板「疑似悬空款」同一口径，
    实测返回 8 条，与面板一致。别只传 limit（那样 days 也走默认，但 limit 过小会截断）。
    """
    if hgm is None:
        return []
    try:
        rows = hgm.scan(days=7, limit=limit) or []
    except Exception:
        return []
    out = []
    for r in (rows or []):
        out.append({
            "ordersn": r.get("ordersn") or "",
            "uid": str(r.get("uid") or ""),
            "money": r.get("money") or "",
            "goods": r.get("goods") or "",
            "age_min": int(r.get("age_min") or 0),
        })
    return out


# ---------------- 出门在外快速处理：客户档案 / 订单事实 / 客户搜索（只读）----------------
# 设计原则（2026-10-20 老板：出门时要能方便快速处理）：
#   手机上做到「打开对话 → 一眼看清这人是谁、买过什么 → 直接回复」，
#   全程不离开对话页。所以这三个接口都是**只读**，且尽量一次拉全。
# ⚠️ 手机端**不做**资金与发货动作（补单/换货/投诉回复/退款）—— 那些只在面板做。

def mob_customer(uid):
    """客户一页档案（只读）：身份 + 消费统计 + 最近订单 + 充值。

    关键语义（2026-10-20 查证，别再猜错）：
      * **uid 就是会员 id**（`xinmeng_member.id = uid`），与 kefu_ai.resolve_session
        的做法一致——它也是拿 uid 直接当 mid 查 member 表；
      * 昵称在 `xinmeng_kefu_user.nickname`（该表**没有** mid 字段）；
      * 订单表 `xinmeng_order.uid` 存的也是这个会员 id（10046 的订单 uid=10046 已验证）。
    """
    u = str(uid or "").strip()
    out = {"uid": u, "ok": False, "error": "", "mid": "", "nickname": "",
           "level_id": 0, "reg_days": 0, "orders": 0, "paid_sum": "0.00",
           "recharge_sum": "0.00", "recent": []}
    if not u.isdigit():
        out["error"] = "uid 不是数字"
        return out
    # 昵称：真实昵称在 **xinmeng_member.nickname**（2026-10-20 查证）。
    # ⚠️ `xinmeng_kefu_user.nickname` 里存的只是 uid 字符串（且同一 uid 有多行），
    #    拿它当昵称会显示成 "10046" 这种数字，别用。
    try:
        rows = _mdb("select nickname from xinmeng_member where id=%s limit 1" % int(u))
        if rows and rows[0]:
            out["nickname"] = str(rows[0][0] or "")[:30]
    except Exception:
        pass
    # 会员信息：等级 / 注册时长 / 累计充值（member 表，id 即 uid）
    try:
        rows = _mdb("select level_id,create_time,ifnull(total_recharge_money,0) "
                    "from xinmeng_member where id=%s limit 1" % int(u))
        if rows and len(rows[0]) >= 3:
            r = rows[0]
            out["mid"] = str(u)
            out["ok"] = True
            try:
                out["level_id"] = int(r[0] or 0)
            except Exception:
                out["level_id"] = 0
            try:
                ct = int(r[1] or 0)
                out["reg_days"] = int((time.time() - ct) // 86400) if ct else 0
            except Exception:
                out["reg_days"] = 0
            try:
                out["recharge_sum"] = "%.2f" % float(r[2] or 0)
            except Exception:
                out["recharge_sum"] = "0.00"
    except Exception:
        pass
    if not out["ok"]:
        out["error"] = "游客会话（未绑定会员账号）"
        return out
    # 消费统计：与面板同口径（有效订单 = 已付款且未退款未取消）
    try:
        rows = _mdb(
            "select count(*),ifnull(sum(total_price),0) from xinmeng_order "
            "where uid=%s and pay_time>0 and status not in (4,5)" % int(u))
        if rows and len(rows[0]) >= 2:
            out["orders"] = int(rows[0][0] or 0)
            out["paid_sum"] = "%.2f" % float(rows[0][1] or 0)
    except Exception:
        pass
    # 最近 5 单（含状态/金额/商品）
    try:
        rows = _mdb(
            "select ordersn,goods_name,total_price,status,pay_time,create_time "
            "from xinmeng_order where uid=%s order by id desc limit 5" % int(u))
        for r in (rows or []):
            if len(r) < 6:
                continue
            try:
                pt = int(r[4] or 0)
                ct = int(r[5] or 0)
            except Exception:
                pt = ct = 0
            out["recent"].append({
                "ordersn": str(r[0] or ""),
                "goods": str(r[1] or ""),
                "money": "%.2f" % float(r[2] or 0),
                "status": int(r[3] or 0),
                "pay_at": time.strftime("%m-%d %H:%M", time.localtime(pt)) if pt else "",
                "created_at": time.strftime("%m-%d %H:%M", time.localtime(ct)) if ct else "",
            })
    except Exception:
        pass
    return out


def mob_order_fact(ordersn):
    """订单事实（只读）。复用 ai/hanging.fact() —— 与面板「看事实」同一份数据。"""
    sn = str(ordersn or "").strip()
    if not sn or hgm is None:
        return {"ok": False, "error": "订单号为空或模块不可用"}
    try:
        f = hgm.fact(sn) or {}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}
    if not f.get("ok"):
        return {"ok": False, "error": f.get("error") or "查不到"}
    try:
        cards_n = int(f.get("cards") or 0)
    except Exception:
        cards_n = 0
    return {
        "ok": True, "ordersn": f.get("ordersn") or sn,
        "status": f.get("status") or "", "verdict": f.get("verdict") or "",
        "goods": f.get("goods") or "", "uid": str(f.get("uid") or ""),
        "money": f.get("money") or "",
        "pay_time": f.get("pay_time") or "未支付",
        "created_at": f.get("created_at") or "",
        "cards": cards_n,
        "cards_full": f.get("cards_full") or f.get("cards_masked") or [],
        "need_human": bool(f.get("need_human")),
        "hint": f.get("hint") or "",
    }


def mob_search(q, limit=15):
    """客户搜索（只读）：按 uid 精确 / 前缀 + 昵称模糊。

    出门时客户来消息，第一反应是"这人是谁"—— 先搜出来再打开对话，不用翻列表。
    ⚠️ 2026-10-20：`xinmeng_kefu_user.uid` 是 **int 列**，`cast(uid as char) like`
      在这套 MySQL 上查不动（返回 0 条）。改成：纯数字走 uid 等值/范围，其余走昵称 LIKE。
    """
    t = str(q or "").strip().replace("\\", "\\\\").replace("'", "\\'")[:40]
    if not t:
        return []
    if t.isdigit():
        n = int(t)
        where = "u.uid=%d or u.uid between %d and %d" % (n, n * 100000, n * 100000 + 99999)
    else:
        # 昵称在 member 表，必须带 m. 前缀（u.nickname 里只是 uid 字符串）
        where = "m.nickname like '%%%s%%'" % t
    rows = []
    try:
        # 真实昵称在 member 表；kefu_user 只用来确认"这人来过客服会话"。
        # ⚠️ kefu_user 同一 uid 有多行，必须 group by 去重，否则搜索结果会出现重复客户。
        rows = _mdb(
            "select u.uid,ifnull(m.nickname,'') from xinmeng_kefu_user u "
            "left join xinmeng_member m on m.id=u.uid where %s "
            "group by u.uid order by max(u.id) desc limit %d" % (where, int(limit)))
    except Exception:
        rows = []
    out = []
    seen = set()
    for r in (rows or []):
        if len(r) < 2:
            continue
        uid = str(r[0] or "")
        if not uid or uid in seen:
            continue
        seen.add(uid)
        out.append({"uid": uid, "nickname": str(r[1] or "")})
    return out
try:
    import kefu_clawbot_daemon as daemon   # noqa: E402  写操作同链路（接管/销账/急停/恢复）
except Exception:
    daemon = None

ST = kw.ST_DIR
MOBILE_DIR = os.path.join(BASE, "mobile")
INDEX = os.path.join(MOBILE_DIR, "index.html")
AUTH_FILE = os.path.join(ST, "panel_auth.json")
SESS_FILE = os.path.join(ST, "mobile_sessions.json")
LOG = os.path.join(BASE, "logs", "kefu_mobile.log")

AUDIT_DIR = os.path.join(BASE, "ai", "audit")
HUMAN_Q = os.path.join(ST, "human_queue.json")
HQ_HIST = os.path.join(ST, "hq_history.json")
AI_SILENCE = os.path.join(ST, "ai_transfer.json")
AI_RELEASE = os.path.join(ST, "ai_release.json")
NEEDS_FILE = os.path.join(ST, "customer_needs.json")
TODO_FILE = os.path.join(ST, "duty_todo.json")
HEARTBEAT_FILE = os.path.join(ST, "clawbot_heartbeat.json")
SPEECH_JSON = os.path.join(BASE, "ai", "speechcraft.json")
KB_BOSS = os.path.join(BASE, "ai", "boss_style.json")

# 客户图片：与面板 _media 同源同规则（站点 webroot 下的 /uploads/kefu/）
MEDIA_ROOT = "/www/wwwroot/gl.monkm.cn/public"
MEDIA_ALLOWED = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp"}

# 静态资源（token CSS）：与面板共享 BASE/static/，两进程同目录。
# 规则同 _media：单层扁平目录 + 扩展名白名单 + realpath 前缀判等。
STATIC_ROOT = os.path.join(BASE, "static")
STATIC_ALLOWED = {".css": "text/css; charset=utf-8",
                  ".js": "application/javascript; charset=utf-8"}

PORT = int(os.environ.get("KEFU_MOBILE_PORT", "8890"))
SESS_TTL = 12 * 3600            # 与面板 SESS_TTL 对齐
COOKIE = "kf_msid"
SERVICES = ("kefu-clawbot", "kefu-panel", "kefu-watch", "kefu-ai")

_LOCK = threading.Lock()


def log(msg):
    line = "[%s] %s" % (kw.now_str(), msg)
    try:
        with io.open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def _load_json(path, default):
    try:
        with io.open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, obj):
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


# ------------------------- 会话 -------------------------

def _sess_load():
    d = _load_json(SESS_FILE, {})
    return d if isinstance(d, dict) else {}


def _sess_save(d):
    with _LOCK:
        _save_json(SESS_FILE, d)


def sess_new(user, via):
    tok = secrets.token_hex(20)
    d = _sess_load()
    d[tok] = {"user": user, "via": via, "exp": int(time.time()) + SESS_TTL}
    _sess_save(d)
    return tok


def sess_del(tok):
    if not tok:
        return
    d = _sess_load()
    if tok in d:
        d.pop(tok, None)
        _sess_save(d)


def sess_user(tok):
    if not tok:
        return None
    e = _sess_load().get(tok)
    if not e:
        return None
    if int(e.get("exp", 0)) < time.time():
        sess_del(tok)
        return None
    return e


def sess_left(tok):
    e = _sess_load().get(tok) or {}
    return max(0, int(e.get("exp", 0)) - int(time.time()))


# ------------------------- 数据采集（语义与面板对齐） -------------------------
# hist_closed_uids / load_hist / load_demands / load_sessions / stats_today 的读文件段
# 已收敛到 panel_shared（纯读，绝不 import panel_ops），本文件只保留展示/聚合层。

def load_needs():
    """待办三来源：human_queue（转人工）/ ai_transfer（AI 静默）/ duty_todo（督办）。
    字段与面板 overview() 对齐；已销账且未重新开单的不占待办。"""
    closed = hist_closed_uids()
    out, seen = [], set()
    now = time.time()
    hq = _load_json(HUMAN_Q, {}) or {}
    if isinstance(hq, dict):
        for uid, e in hq.items():
            if uid in closed:
                continue
            mins = int((now - float(e.get("ts", now))) // 60)
            out.append({"kind": "queue", "uid": str(uid), "wait_min": mins,
                        "reason": "%s｜%s" % (e.get("kind", ""), e.get("reason", "")),
                        "last": e.get("last_msg", ""), "at": e.get("at", ""),
                        "tier": int(e.get("tier", 0)), "replies": int(e.get("replies", 0)),
                        "closable": True, "media": e.get("media", ""),
                        "vision": e.get("vision", ""),
                        "owner_role": e.get("owner_role") or "客服售后",
                        "status": e.get("status") or "unclaimed",
                        "assignee": e.get("assignee") or "",
                        "first_due_at": e.get("first_due_at") or "",
                        "escalate_at": e.get("escalate_at") or "",
                        "escalate_level": int(e.get("escalate_level") or 0)})
            seen.add(str(uid))
    sil = _load_json(AI_SILENCE, {}) or {}
    if isinstance(sil, dict):
        for uid, ent in sil.items():
            if str(uid) in seen or str(uid) in closed:
                continue
            mins = int((now - float(ent.get("ts", now))) // 60)
            out.append({"kind": "silence", "uid": str(uid), "wait_min": mins,
                        "reason": ent.get("reason", ""), "last": "", "at": ent.get("at", ""),
                        "tier": 0, "replies": 0, "closable": True,
                        "media": "", "vision": ""})
            seen.add(str(uid))
    todo = _load_json(TODO_FILE, {}) or {}
    for it in (todo.get("items", []) if isinstance(todo, dict) else []):
        u = str(it.get("uid", ""))
        if u in seen or u in closed:
            continue
        # duty_todo 条目字段名是 waited_min（kefu_duty.py:200），兼容旧键 wait_min
        wm = it.get("waited_min", it.get("wait_min", 0)) or 0
        out.append({"kind": "duty", "uid": u, "wait_min": int(wm),
                    "reason": it.get("reason", ""), "last": it.get("user_msg", ""),
                    "at": it.get("at", ""), "tier": 0, "replies": 0, "closable": True,
                    "media": "", "vision": ""})
        seen.add(u)
    out.sort(key=lambda x: -x["wait_min"])
    return out


def load_sessions():
    """今日会话聚合（语义同面板 sessions()）：uid/最后消息/最后回复/轮数。"""
    m = {}
    for r in today_audit(limit=None):
        uid = str(r.get("uid") or "")
        if not uid:
            continue
        at = r.get("at") or ""
        s = m.get(uid)
        if s is None:
            s = m[uid] = {"uid": uid, "last_at": at, "last_user": "",
                          "last_reply": "", "last_action": "",
                          "turns": 0, "send_fail": 0}
        if at >= s["last_at"]:
            s["last_at"] = at
            s["last_user"] = (r.get("user_msg") or "")[:80]
            s["last_reply"] = (r.get("reply") or "")[:100]
            s["last_action"] = r.get("action") or ""
        s["turns"] += 1
        if r.get("sent") is False and r.get("action") == "reply":
            s["send_fail"] += 1
    out = []
    rel = _load_json(AI_RELEASE, {}) or {}
    # A 方案（2026-10-18）：与面板 overview() 同口径——会话附「已销账 / 正在待办」，
    # 手机端标签不再把销账的人显示成待处理状态。
    closed = hist_closed_uids()
    need_uids = set(str(n.get("uid")) for n in load_needs())
    for s in m.values():
        s["wait_min"] = _minutes_since(s["last_at"])
        s["released"] = bool(rel.get(s["uid"]))
        s["closed"] = 1 if str(s.get("uid")) in closed else 0
        s["in_need"] = 1 if str(s.get("uid")) in need_uids else 0
        out.append(s)
    out.sort(key=lambda x: x["last_at"], reverse=True)
    return out


def _minutes_since(at):
    try:
        t = datetime.datetime.strptime(at, "%Y-%m-%d %H:%M:%S")
        return max(0, int((time.time() - time.mktime(t.timetuple())) // 60))
    except Exception:
        return 0


def load_acts():
    """待确认工单（kefu_action 队列，status=pending）。"""
    try:
        d = ka._load()
    except Exception as e:
        log("ka._load fail: %r" % (e,))
        return []
    out = []
    for it in (d.get("items") or []):
        if it.get("status") != "pending":
            continue
        _ty = str(it.get("type") or "")
        out.append({"id": it.get("id"), "uid": str(it.get("uid") or ""),
                    "at": it.get("at") or "", "kind": it.get("kind") or "",
                    "type": _ty, "funded": _ty in FUNDED_TYPES,
                    "text": ((it.get("payload") or {}).get("text") or "")[:200],
                    "title": (it.get("title") or it.get("kind") or "待确认工单")})
    out.sort(key=lambda x: str(x.get("at") or ""), reverse=True)
    return out


def load_demands():
    """客户需求（AI 挖出并记录的需求细节），按更新倒序、未解决在前。"""
    return demands()


def load_hist():
    """已销账待办留档（hq_history.json）。"""
    items = hist_load()
    items = sorted(items, key=lambda x: str(x.get("closed_ts") or ""), reverse=True)
    return items[:100]


def load_kb():
    """知识库：后台官方话术 + 老板标准话术（语义同面板 kb_items）。"""
    out = []
    sp = _load_json(SPEECH_JSON, {}) or {}
    for it in (sp.get("items") or []):
        out.append({"src": "official", "grp": "后台官方话术", "i": it.get("id"),
                    "title": it.get("title") or "", "content": it.get("content") or "",
                    "cate": it.get("cate") or ""})
    b = _load_json(KB_BOSS, {}) or {}
    for k, it in enumerate(b.get("标准话术") or []):
        if not isinstance(it, dict):
            continue
        out.append({"src": "boss", "grp": "老板标准话术", "i": k,
                    "title": it.get("场景", ""), "content": it.get("答", "")})
    return out


def conv_rows(uid):
    """完整对话流（MySQL xinmeng_kefu_log，与面板 conv() 同 SQL）。
    from: user=客户(左) / kefu=坐席或AI(右)。msn_type: 1文本 3图片 4商品卡。"""
    u = kw.esc(str(uid))
    q = ("select id,uid,to_uid,create_time,msn_type,"
         "replace(replace(msn,char(10),' '),char(13),' ') "
         "from xinmeng_kefu_log "
         "where (uid='%s' or to_uid='%s') and msn_type<>10000 order by id desc limit 80"
         % (u, u))
    out = kw.db_query(q)
    rows = []
    if out:
        try:
            kids = set(kw.load_kefu_ids())
        except Exception:
            kids = {"k1"}
        for line in out.split("\n"):
            p = line.split("\t")
            if len(p) < 6:
                continue
            try:
                mt = int(p[4] or 1)
            except Exception:
                mt = 1
            rows.append({"id": int(p[0]),
                         "from": "kefu" if p[1] in kids else "user",
                         "time": kw.ts2str(int(p[3] or 0)),
                         "msn_type": mt, "msn": p[5]})
    rows.reverse()
    return rows


def load_alerts(days=2):
    """近两日 L2/L3 告警（events/kefu_*.jsonl，语义同 daemon build_alerts）。"""
    out = []
    now = datetime.datetime.now()
    for back in range(days):
        day = (now - datetime.timedelta(days=back)).strftime("%Y%m%d")
        fp = os.path.join(BASE, "events", "kefu_%s.jsonl" % day)
        try:
            with io.open(fp, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    lv = str(r.get("level") or "")
                    if lv not in ("L2", "L3"):
                        continue
                    out.append({"lv": lv, "at": r.get("at") or "",
                                "uid": str(r.get("uid") or ""),
                                "title": (r.get("title") or r.get("reason") or lv)[:60],
                                "desc": (r.get("desc") or r.get("user_msg") or "")[:120]})
        except Exception:
            continue
    out.sort(key=lambda x: str(x.get("at") or ""), reverse=True)
    return out[:80]


def svc_state():
    """四服务 active 与否 + daemon 心跳 age + 急停标志。

    服务状态的核心实现已收到 panel_shared.svc_active_map（P2-1：原来面板和手机
    各写一份 systemctl 循环，会漂移）。这里只负责转成手机端要的 list 形状，
    再补心跳与急停两个手机特有的字段。
    """
    m = svc_active_map()
    svcs = [{"n": k, "s": v} for k, v in m.items()]
    hb = _load_json(HEARTBEAT_FILE, {}) or {}
    ts = float(hb.get("ts") or 0)
    hb_age = int(time.time() - ts) if ts else -1
    paused = os.path.exists(os.path.join(ST, "pause"))
    return svcs, hb_age, paused


# 码支付登录态（U7）：逻辑与 panel_ops.wl_status() 同口径，但**不 import panel_ops**
# （它的模块级全局是面板进程的，import 过来只会读到空状态）。只读 state/weilan_status.json
# ——绝不能自己发请求探活：码支付同一帐号同一时刻只能一人在线，探活会把后台人工踢下线。
WL_STALE_MIN = 45          # 与 panel_ops 一致：超过 45 分钟没探过 → 状态未知，按不可用亮红点


def wl_state():
    """码支付登录态三态：ok 可用 / wn 人工占用中（quiet） / bad 不可用或超时未探。"""
    d = _load_json(os.path.join(ST, "weilan_status.json"), None)
    d = d if isinstance(d, dict) else {}
    try:
        ts = float(d.get("ts") or 0)
    except Exception:
        ts = 0
    age = int((time.time() - ts) // 60) if ts else -1
    ok_ = bool(d.get("ok"))
    quiet = bool(d.get("quiet"))
    stale = (age < 0) or (age > WL_STALE_MIN)
    if quiet:
        level = "wn"          # 人工正在用码支付后台：不是故障，但此刻补单会踢人
    elif not (ok_ and not stale):
        level = "bad"
    else:
        level = "ok"
    try:
        ql = int(d.get("quiet_left_min") or 0)
    except Exception:
        ql = 0
    return {"level": level, "ok": ok_, "stale": stale, "age_min": age,
            "quiet": quiet, "quiet_left_min": ql,
            "at": str(d.get("at") or ""), "detail": str(d.get("detail") or "")}


def stats_today():
    turns = alerts = transfers = 0
    for r in today_audit(limit=None):
        turns += 1
        if (r.get("action") or "") == "transfer":
            transfers += 1
        lv = (r.get("level") or "")
        if lv in ("L2", "L3"):
            alerts += 1
    return {"turns": turns, "alerts": alerts, "transfers": transfers}


# ------------------------- 写操作 -------------------------

def op_exec(op, uid):
    """接管/销账/急停/恢复 —— 与微信命令通道同一 execute_write 链路。"""
    if daemon is None:
        return False, "daemon 模块未加载"
    try:
        out = daemon.execute_write(op, uid or "")
        return True, str(out)
    except Exception as e:
        log("op_exec %s %s fail: %r" % (op, uid, e))
        return False, "执行出错：%r" % (e,)


def release_exec(op, uid):
    """释放给 AI / 撤回释放（手机端出门时的核心控制）。

    与面板 panel_ops.release_uid / unrelease_uid **同一份状态文件**（ai_release.json）：
      · release   把该 uid 写进 ai_release.json，floor_id = 该客户当前最后一条真人回复 id，
                   水位之前的真人发言不再让 AI 永久让位 → AI 恢复参与；
      · unrelease 从表里删掉该 uid，并清掉自动接管标记 → 交回人工。
    这不是资金动作（不发货不改单），但仍是写操作，所以前端会弹确认。
    """
    u = str(uid or "").strip()
    if not u:
        return False, "uid 为空"
    try:
        d = kw.load_json(AI_RELEASE, {})
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    if op == "release":
        floor = 0
        try:
            kefu_ids = kw.load_kefu_ids()
            kefu_in = ",".join(["'%s'" % kw.esc(x) for x in kefu_ids]) or "''"
            out = kw.db_query("select ifnull(max(id),0) from xinmeng_kefu_log "
                              "where uid in (%s) and to_uid='%s' and msn_type=1"
                              % (kefu_in, kw.esc(u)))
            if out:
                floor = int((out.strip().split("\n")[0] or "0").strip() or 0)
        except Exception:
            floor = 0
        d[str(u)] = {"floor_id": floor, "at": kw.now_str(), "by": "mobile"}
        kw.save_json(AI_RELEASE, d)
        log("release uid=%s floor=%s" % (u, floor))
        return True, "已释放给 AI：AI 会在你之后接话（uid=%s）" % u
    if op == "unrelease":
        if str(u) in d:
            d.pop(str(u), None)
            kw.save_json(AI_RELEASE, d)
            try:
                if daemon is not None:
                    daemon.auto_clear(u)      # 交回人工：撤掉自动接管标记
            except Exception:
                pass
            log("unrelease uid=%s" % u)
            return True, "已撤回释放：AI 让位，等你亲自回复（uid=%s）" % u
        return False, "该会话不在已释放列表"
    return False, "未知 op"


def send_customer(uid, text):
    """发消息给客户 —— 与面板 /api/send 同一 kw.ws_send 链路。"""
    text = (text or "").strip()
    if not text:
        return False, "内容为空"
    if len(text) > 500:
        return False, "太长（上限 500 字）"
    cfg = kw.load_cfg()
    ok, detail = kw.ws_send(cfg, str(uid), text)
    log("send uid=%s ok=%s len=%d" % (uid, ok, len(text)))
    return bool(ok), ("已发给 uid=%s" % uid) if ok else ("发送失败：%s" % str(detail)[:150])


# ---------------- 资金类工单：走面板同一道闸门 ----------------
# 「会真的吐卡密 / 真的发货」的工单类型，与面板 kefu_panel.py 的 /api/confirm 同款判定。
# 这类工单**不在手机进程本地执行**：操作口令的失败计数与锁定（_OPS_FAILS / _OPS_LOCK_UNTIL）
# 是 panel_ops 的模块级全局变量，活在面板进程内存里；手机进程自己 import 一份就等于
# 另起一套计数，「错 5 次锁 15 分钟」会退化成「每进程各 5 次」，第二道锁被削一半。
# 所以这里只做转发：口令校验 + 执行都由面板进程完成，计数天然唯一。
FUNDED_TYPES = ("resend_card", "swap_goods")
PANEL_API = os.environ.get("KEFU_PANEL_API", "http://127.0.0.1:8899")
PANEL_TIMEOUT = 8


def _panel_auth_header():
    """面板的鉴权头（Basic）。账密与面板同一份 state/panel_auth.json，不新增凭据。"""
    auth = _load_json(AUTH_FILE, {}) or {}
    raw = ("%s:%s" % (auth.get("user") or "", auth.get("pass") or "")).encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _panel_get(path, timeout=PANEL_TIMEOUT):
    """回环读面板的一个 GET 接口（带 Basic）。返回 (ok, dict|None)。"""
    req = urllib.request.Request(PANEL_API + path, method="GET",
                                 headers={"Authorization": _panel_auth_header()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.getcode() != 200:
                return False, None
            j = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        log("panel get %s fail err=%r" % (path, e))
        return False, None
    return True, (j if isinstance(j, dict) else None)


def _panel_post(path, body, timeout=PANEL_TIMEOUT):
    """回环 POST 面板接口（带 Basic）。返回 (ok, dict|None)，ok 只表示
    「面板可达、返回 200、JSON 可解析成 dict」；业务成败由调用方看 dict 里的 ok 字段。

    与 _panel_get 对称：网络错误 / HTTP 非 200 / 解析失败都返回 (False, None)，
    调用方一律 fail-closed，绝不回退本地执行。
    """
    data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        PANEL_API + path, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Content-Length": str(len(data)),
                 "Authorization": _panel_auth_header()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code = r.getcode()
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        log("panel post %s http=%s" % (path, e.code))
        return False, None
    except Exception as e:
        log("panel post %s fail err=%r" % (path, e))
        return False, None
    if code != 200:
        log("panel post %s http=%s" % (path, code))
        return False, None
    try:
        j = json.loads(raw)
    except Exception:
        return False, None
    return True, (j if isinstance(j, dict) else None)


def _panel_confirm(aid, text, ops_pass):
    """转发面板 /api/confirm：由面板进程校验操作口令 + 执行工单。

    失败一律 fail-closed —— 面板不可达 / 非 200 / ok=false 都返回明确错误，
    **绝不回退到本地 ka.confirm**（那等于绕过操作口令）。

    返回 (ok, detail, extra)：extra 是面板给的机器可读回执（state / lock_min），
    原样透传给前端，手机端不自己判定口令状态。
    """
    body = {"id": str(aid or ""), "text": str(text or ""),
            "ops_pass": str(ops_pass or "")}
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        PANEL_API + "/api/confirm", data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Content-Length": str(len(data)),
                 "Authorization": _panel_auth_header()})
    try:
        with urllib.request.urlopen(req, timeout=PANEL_TIMEOUT) as r:
            code = r.getcode()
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        # 面板活着但没放行（多半是 panel_auth.json 的账密与面板不一致）:
        # 这是鉴权问题不是网络问题，文案要分开说，否则排查方向会被带偏
        log("panel confirm http=%s id=%s" % (e.code, aid))
        return False, "面板未放行（HTTP %s），资金类操作请在 PC 面板执行" % e.code, {}
    except Exception as e:
        log("panel confirm fail id=%s err=%r" % (aid, e))
        return False, "面板服务不可达，资金类操作请在 PC 面板执行（%s）" % str(e)[:80], {}
    if code != 200:
        log("panel confirm http=%s id=%s" % (code, aid))
        return False, "面板返回 HTTP %s，资金类操作请在 PC 面板执行" % code, {}
    try:
        j = json.loads(raw)
    except Exception:
        return False, "面板返回无法解析，资金类操作请在 PC 面板执行", {}
    if not isinstance(j, dict):
        return False, "面板返回格式异常，资金类操作请在 PC 面板执行", {}
    if not j.get("ok"):
        # 面板的拒绝原因（含「操作口令不正确（还可试 N 次）」「已锁定」）原样回传，
        # 不在手机端另写一套文案，避免两端口径不一致
        extra = {}
        if "state" in j:
            extra["state"] = j.get("state")
        if "lock_min" in j:
            extra["lock_min"] = j.get("lock_min")
        return False, str(j.get("detail") or "面板拒绝执行")[:200], extra
    return True, str(j.get("detail") or "已执行"), {}


def act_exec(aid, ok, text, ops_pass=""):
    """工单执行/驳回。返回 (ok, detail, extra)，extra 是机器可读回执（可为空 dict）。

    * 驳回（ok=false）：只改状态，不碰钱 —— 本地 ka.reject，与面板同链路。
    * 资金类（resend_card / swap_goods）：转发面板 /api/confirm，由面板过操作口令。
    * 其余类型（manual / send_msg 等）：本地 ka.confirm，行为与改动前完全一致。
    """
    if ok:
        try:
            it0 = ka.get(aid) or {}
        except Exception as e:
            log("act type probe fail id=%s err=%r" % (aid, e))
            return False, "读不到工单类型，已中止（资金类操作请在 PC 面板执行）", {}
        # 读不到类型就无法判断要不要口令 —— 按最严的处理：拒绝，不猜
        if not it0:
            return False, "工单不存在或读不到，已中止（请在 PC 面板执行）", {}
        if str(it0.get("type") or "") in FUNDED_TYPES:
            r, d, extra = _panel_confirm(aid, text, ops_pass)
            log("act(funded) id=%s type=%s -> %s %s"
                % (aid, it0.get("type"), r, str(d)[:80]))
            return r, d, extra
    try:
        if ok:
            r, d = ka.confirm(aid, override_text=(text or None), by="mobile")
        else:
            r, d = ka.reject(aid, by="mobile")
        log("act id=%s ok=%s -> %s %s" % (aid, ok, r, str(d)[:80]))
        return bool(r), str(d), {}
    except Exception as e:
        log("act_exec fail: %r" % (e,))
        return False, "执行出错：%r" % (e,), {}


def hist_del(keys):
    """历史留档删除 —— 回环面板 /api/hist_del（面板进程是 hq_history.json 的唯一写入者）。

    手机端不再本地 _save_json(HQ_HIST, ...)，退出写入者行列；本地读仍在
    （load_hist / hist_closed_uids 只读）。面板返回 {ok, done, detail}，
    归一成 {ok, detail} 供现有前端用。
    """
    ks = [str(k) for k in keys if str(k)]
    if not ks:
        return False, "key 必填"
    ok, j = _panel_post("/api/hist_del", {"keys": ks})
    if not ok or j is None:
        return False, "面板服务不可达，删除历史留档请在 PC 面板执行"
    done = j.get("done")
    log("hist_del(panel) keys=%s done=%s" % (sorted(ks)[:3], done))
    return bool(j.get("ok")), str(j.get("detail") or "没有匹配的历史留档")


def demand_op(uid, topic, op):
    """客户需求：标记解决 / 删除 —— 回环面板 /api/need_op（面板进程是
    customer_needs.json 的唯一写入者）。手机端不再本地 _save_json(NEEDS_FILE, ...)，
    退出写入者行列；本地读仍在（load_demands 只读）。
    """
    if not uid or not topic:
        return False, "uid 与 topic 必填"
    ok, j = _panel_post("/api/need_op", {"uid": str(uid), "topic": str(topic),
                                         "op": str(op or "solve")})
    if not ok or j is None:
        return False, "面板服务不可达，需求操作请在 PC 面板执行"
    log("demand(panel) uid=%s op=%s topic=%s" % (uid, op, str(topic)[:24]))
    return bool(j.get("ok")), str(j.get("detail") or "操作失败")


# ------------------------- HTTP -------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "KefuMobile/1.0"

    def log_message(self, *a):
        pass

    # ---- 工具 ----
    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            part = part.strip()
            if part.startswith(name + "="):
                return part[len(name) + 1:]
        return ""

    def _send(self, code, obj, cookie=None, ctype="application/json; charset=utf-8"):
        if isinstance(obj, (dict, list)):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        else:
            body = obj if isinstance(obj, bytes) else str(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def _sess(self):
        return sess_user(self._cookie(COOKIE))

    def _media(self, q):
        """客户图片流式返回（规则同面板 _media：仅 /uploads/kefu/，禁 ..）。"""
        rel = (q.get("p") or [""])[0].strip()
        if not rel.startswith("/uploads/kefu/"):
            return self._send(400, {"error": "bad path"})
        clean = posixpath.normpath(rel)
        if ".." in clean or not clean.startswith("/uploads/kefu/"):
            return self._send(400, {"error": "bad path"})
        full = os.path.realpath(MEDIA_ROOT + clean)
        base = os.path.realpath(MEDIA_ROOT)
        if not (full == base or full.startswith(base + os.sep)):
            return self._send(400, {"error": "bad path"})
        ctype = MEDIA_ALLOWED.get(os.path.splitext(full)[1].lower())
        if not ctype:
            return self._send(400, {"error": "unsupported"})
        try:
            with open(full, "rb") as f:
                data = f.read()
        except Exception:
            return self._send(404, {"error": "not found"})
        return self._send(200, data, ctype=ctype)

    def _static(self, p):
        """GET /static/<file>。p 已 _unmount 剥掉 /m/ 前缀。
        单层扁平目录 + normpath 防 .. + realpath 前缀判等 + 扩展名白名单。
        免登录（静态 CSS 无敏感信息）；_send 已默认带 Cache-Control: no-store。"""
        rel = p[len("/static/"):]
        if not rel or "/" in rel or "\\" in rel:
            return self._send(404, {"error": "not found"})
        clean = posixpath.normpath("/" + rel)
        if ".." in clean:
            return self._send(400, {"error": "bad path"})
        full = os.path.realpath(STATIC_ROOT + clean)
        base = os.path.realpath(STATIC_ROOT)
        if not (full == base or full.startswith(base + os.sep)):
            return self._send(400, {"error": "bad path"})
        ctype = STATIC_ALLOWED.get(os.path.splitext(full)[1].lower())
        if not ctype:
            return self._send(400, {"error": "unsupported"})
        try:
            with open(full, "rb") as f:
                data = f.read()
        except Exception:
            return self._send(404, {"error": "not found"})
        return self._send(200, data, ctype=ctype)

    def _auth(self):
        """返回会话 dict；未登录返回 None（已回 401）。"""
        s = self._sess()
        if s:
            return s
        self._send(401, {"ok": False, "detail": "未登录"})
        return None

    # ---- 挂载前缀 ----
    # nginx location /m/ 是原样透传（proxy_pass 不带尾斜杠），所以这里收到的路径
    # 形如 /m/、/m/api/login。由服务端自己剥前缀，好处：重定向 Location、前端 API
    # 前缀都只有一处事实源，不依赖 nginx 怎么配。
    MOUNT = "/m/"

    def _unmount(self, p):
        if p.startswith(self.MOUNT):
            return "/" + p[len(self.MOUNT):] if len(p) > len(self.MOUNT) else "/"
        if p == "/m":
            return "/"
        return p

    # ---- GET ----
    def do_GET(self):
        pr = urlparse(self.path)
        p, q = pr.path, parse_qs(pr.query or "")
        self._mount = self.MOUNT if pr.path.startswith(self.MOUNT) else "/"
        p = self._unmount(p)

        # 免密直链：验签通过即建会话（与面板 magic 分支同语义；token 路径无关）
        mg = (q.get("magic") or [""])[0]
        if mg and magic_link is not None and not p.startswith("/api/"):
            try:
                ok, who = magic_link.verify(mg)
                if ok:
                    auth = _load_json(AUTH_FILE, {}) or {}
                    tok = sess_new(str(auth.get("user") or "boss"), "magic")
                    log("magic login ok via=%s" % who)
                    self.send_response(302)
                    self.send_header("Location", getattr(self, "_mount", "/"))
                    self.send_header("Set-Cookie",
                                     "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                                     % (COOKIE, tok, SESS_TTL))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            except Exception:
                pass  # 失败静默走登录页，不泄露原因

        # 短链：微信推送里的 /m/s/<code> 入口，解析后 302 到原 ?magic= 直链
        if p.startswith("/s/"):
            _dest = push_fmt.resolve(p[3:].strip("/")) if push_fmt is not None else ""
            if _dest:
                self.send_response(302)
                self.send_header("Location", _dest)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._send(404, "链接已失效，请重新获取免密直链",
                              ctype="text/plain; charset=utf-8")

        if p.startswith("/static/"):
            return self._static(p)

        if p in ("/", "/index.html", "/login"):
            try:
                with io.open(INDEX, encoding="utf-8") as f:
                    html = f.read()
                return self._send(200, html.encode("utf-8"),
                                  ctype="text/html; charset=utf-8")
            except Exception as e:
                return self._send(500, ("index.html 读取失败: %s" % e).encode("utf-8"),
                                  ctype="text/plain; charset=utf-8")

        s = self._auth()
        if not s:
            return

        if p == "/api/bootstrap":
            # P2-1：svc_state 要起 4 个 systemctl 子进程、stats_today 要解析当天审计，
            # 这两类是轮询里最贵的，按 TTL 缓存（各进程一份缓存，互不影响）。
            # needs/sessions/acts/demands/hist 只是读文件，本来就快，不缓存——
            # 尤其是 acts（待确认工单），手机上确认完要尽快消失。
            svcs, hb_age, paused = cached("m_svc", 30, svc_state)
            return self._send(200, {
                "me": {"user": s.get("user"), "via": s.get("via"),
                       "left_sec": sess_left(self._cookie(COOKIE))},
                "needs": load_needs(),
                "sessions": load_sessions(),
                "acts": load_acts(),
                "demands": load_demands(),
                "hist": load_hist(),
                "alerts": load_alerts(),
                "services": svcs, "hb_age": hb_age, "paused": paused,
                "weilan": wl_state(),
                "stats": cached("m_stats", 30, stats_today),
                # 功能对齐（2026-10-20）：手机端此前看不到这两类，老板在外面会漏事。
                # 只读；这两个都要查商城库，比读文件慢，按 60s 缓存（与面板 hanging 同档）。
                "open_cplts": cached("m_cplt", 60, lambda: load_open_complains(20)),
                "hanging": cached("m_hang", 60, lambda: load_hanging(50)),
            })
        if p == "/api/conv":
            return self._send(200, {"uid": (q.get("uid") or [""])[0],
                                    "rows": conv_rows((q.get("uid") or [""])[0])})
        # ---- 出门在外快速处理（2026-10-20 深度优化）：只读三件套 ----
        if p == "/api/customer":
            # 客户一页档案：身份/消费/最近订单/充值。与面板「客户档案」同口径。
            return self._send(200, mob_customer((q.get("uid") or [""])[0]))
        if p == "/api/order_fact":
            # 订单事实：复用 ai/hanging.fact()，与面板「看事实」同源。
            return self._send(200, mob_order_fact((q.get("ordersn") or [""])[0]))
        if p == "/api/search":
            # 客户搜索：uid / 昵称 模糊匹配（出门时先搜到人再开对话）。
            return self._send(200, {"items": mob_search((q.get("q") or [""])[0])})
        if p == "/api/media":
            return self._media(q)
        if p == "/api/kb":
            return self._send(200, {"items": load_kb()})
        if p == "/api/ops_pass":
            # 操作口令的三态（是否设置 / 是否被锁 / 还能试几次）。
            # 必须回环去面板进程读：锁定与失败计数是 panel_ops 的模块级全局变量，
            # 手机进程自己 import 一份只会读到「未锁定、0 次失败」的空状态，反而骗人。
            ok, j = _panel_get("/api/ops_pass")
            if not ok or j is None:
                # 拿不到就不给 state —— 前端按「面板不可达」处理（state 缺失即传输层失败）
                return self._send(200, {"ok": False, "set": False, "locked": False,
                                        "fails": 0, "max_fails": 0, "lock_left_sec": 0,
                                        "detail": "面板服务不可达，读不到操作口令状态"})
            j["ok"] = True
            return self._send(200, j)
        if p == "/api/alerts":
            return self._send(200, {"items": load_alerts()})
        return self._send(404, {"error": "not found"})

    # ---- POST ----
    def do_POST(self):
        pr = urlparse(self.path)
        self._mount = self.MOUNT if pr.path.startswith(self.MOUNT) else "/"
        p = self._unmount(pr.path)
        b = self._body()

        if p == "/api/login":
            u = str(b.get("user") or "").strip()
            pw = str(b.get("pass") or "")
            auth = _load_json(AUTH_FILE, {}) or {}
            if u and u == str(auth.get("user") or "") and pw == str(auth.get("pass") or ""):
                tok = sess_new(u, "pass")
                log("login ok user=%s" % u)
                return self._send(200, {"ok": True, "user": u},
                                  cookie="%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                                         % (COOKIE, tok, SESS_TTL))
            log("login fail user=%s" % u)
            return self._send(200, {"ok": False, "detail": "账号或密码错误"})

        if p == "/api/logout":
            sess_del(self._cookie(COOKIE))
            return self._send(200, {"ok": True})

        s = self._auth()
        if not s:
            return

        if p == "/api/send":
            ok, detail = send_customer(str(b.get("uid") or ""), str(b.get("text") or ""))
            return self._send(200, {"ok": ok, "detail": detail})
        if p == "/api/op":
            op = str(b.get("op") or "")
            if op not in ("takeover", "close", "pause", "resume"):
                return self._send(400, {"ok": False, "detail": "op 必须是 takeover/close/pause/resume"})
            ok, detail = op_exec(op, str(b.get("uid") or ""))
            return self._send(200, {"ok": ok, "detail": detail})
        if p == "/api/rel":
            # 释放给 AI / 撤回释放（出门时的核心控制，非资金动作，前端弹确认）。
            # 与面板 release_uid/unrelease_uid 共用同一份 ai_release.json。
            op = str(b.get("op") or "")
            if op not in ("release", "unrelease"):
                return self._send(400, {"ok": False, "detail": "op 必须是 release/unrelease"})
            ok, detail = release_exec(op, str(b.get("uid") or ""))
            return self._send(200, {"ok": ok, "detail": detail})
        if p == "/api/act":
            ok, detail, extra = act_exec(str(b.get("id") or ""),
                                         str(b.get("ok") or "") in ("1", "true", "True"),
                                         str(b.get("text") or ""),
                                         str(b.get("ops_pass") or ""))
            out = {"ok": ok, "detail": detail}
            out.update(extra or {})     # state / lock_min：面板给的机器可读回执，原样透传
            return self._send(200, out)
        if p == "/api/demand":
            ok, detail = demand_op(str(b.get("uid") or ""),
                                   str(b.get("topic") or ""), str(b.get("op") or "solve"))
            return self._send(200, {"ok": ok, "detail": detail})
        if p == "/api/hist_del":
            raw = b.get("keys")
            keys = [str(x) for x in raw if str(x)] if isinstance(raw, list) else []
            one = str(b.get("key") or b.get("uid") or "")
            if one:
                keys.append(one)
            ok, detail = hist_del(keys)
            return self._send(200, {"ok": ok, "detail": detail})
        if p == "/api/link":
            if magic_link is None:
                return self._send(200, {"ok": False, "detail": "magic_link 未加载"})
            try:
                auth = _load_json(AUTH_FILE, {}) or {}
                # target=panel 时保留站根（= PC 面板），用于「去面板补单」这类跳转；
                # 参数缺失或取任何其它值都保持原行为（改写到 /m/），老直链不受影响。
                to_panel = (str(b.get("target") or "").strip().lower() == "panel")
                url = magic_link.link(str(auth.get("user") or "boss"),
                                      evt=("panel" if to_panel else "mobile"))
                # magic_link 用 config 的 magic_base_url（站点根），手机端下必须落到 /m/，
                # 否则老板点了链接会进 PC 面板而不是手机指挥台。
                m = "/" if to_panel else getattr(self, "_mount", "/")
                if m != "/" and url:
                    pr2 = urlsplit(url)
                    tail = pr2.path.lstrip("/") if pr2.path and pr2.path != "/" else ""
                    url = urlunsplit((pr2.scheme, pr2.netloc, m + tail, pr2.query, pr2.fragment))
                return self._send(200, {"ok": True, "url": url})
            except Exception as e:
                return self._send(200, {"ok": False, "detail": "生成失败：%r" % (e,)})
        return self._send(404, {"error": "not found"})


def main():
    for d in (BASE, os.path.join(BASE, "logs"), MOBILE_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
    auth = _load_json(AUTH_FILE, {}) or {}
    log("kefu_mobile start (port=%d, base=%s, auth_user=%s)"
        % (PORT, BASE, auth.get("user") or "?"))
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
