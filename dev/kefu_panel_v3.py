#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_panel.py — 怪兽商城 AI 值守台 (v3.0)
==========================================
v2 的基础上做三件事：能真正"办事"、能看清客户、手机能用。

v3 新增（服务端）
  * /api/customer  客户档案：等级、余额、最近订单、充值、卡密（只读，直接复用 AI 的取数工具）
  * /api/sandbox   AI 试答沙盒：输入一句话看 AI 会怎么答、用了哪些工具，**不发送给客户**
  * /api/send      以客服身份直接给客户发一句话（真人接管，不用回商城后台）
  * /api/speech    话术库管理：改、删已转正话术（v2 只能加不能改），改完自动同步进 AI
  * /api/stats     今日数据看板：处理量、转人工、静默、发送失败、平均响应耗时

v3 新增（手机端）
  * 移动优先：单列卡片、按钮一律 ≥44px、正文 15px、无横向滚动
  * 顶部横向 tab 切换（待办/会话/工单/话术/试答/数据），不用拖长页面
  * 客户档案用全屏抽屉，手机上能完整看订单和卡密
  * 状态栏固定在顶部：模式、急停、刷新一眼可见

安全
  * 只监听 127.0.0.1，由 nginx 反代（HTTPS）；面板自身再做一次 HTTP Basic 鉴权
  * 写接口白名单：工单确认/驳回、会话释放/撤回、话术增删改正、发消息、急停、模式切换
"""
import json
import os
import sys
import glob
import shutil
import datetime
import secrets
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, "/root/kefu_ops")
sys.path.insert(0, "/root/kefu_ops/ai")

import kefu_watch as kw   # noqa: E402
import kefu_action as ka  # noqa: E402
import kefu_learn as kl   # noqa: E402
try:
    import kefu_rewrite as kr
except Exception:
    kr = None

BASE = kw.BASE
ST = kw.ST_DIR
AUDIT_DIR = os.path.join(BASE, "ai", "audit")
AI_LOG = os.path.join(BASE, "logs", "kefu_ai.log")
AI_CFG = os.path.join(BASE, "ai", "config.json")
AUTH_FILE = os.path.join(ST, "panel_auth.json")
MYCNF = os.path.join(BASE, ".my.cnf")
SPEECH_JSON = os.path.join(BASE, "ai", "speechcraft.json")
SPEECH_SYNC = os.path.join(BASE, "ai", "speech_sync.py")
DEEPSEEK_KEY = os.path.join(BASE, "ai", "deepseek.key")
BIND = os.environ.get("KEFU_PANEL_BIND", "127.0.0.1")
PORT = int(os.environ.get("KEFU_PANEL_PORT", "8899"))
AI_RELEASE = os.path.join(ST, "ai_release.json")
AI_SILENCE = os.path.join(ST, "ai_transfer.json")
HUMAN_Q = os.path.join(ST, "human_queue.json")
PAUSE_FILE = kw.PAUSE_FILE
SERVICES = ["kefu-ai.service", "kefu-watch.service", "kefu-panel.service",
            "kefu-presence.service", "kefu-duty.timer", "kefu-speech-sync.timer"]


# ---------------- 会话释放 / 撤回 ----------------

def _kefu_ids():
    try:
        cfg = kw.load_cfg()
        return sorted(kw.load_kefu_ids(cfg.get("db", "monkm")))
    except Exception:
        return []


def release_uid(uid):
    try:
        kefu_ids = _kefu_ids()
    except Exception:
        kefu_ids = []
    kefu_in = ",".join(["'%s'" % kw.esc(x) for x in kefu_ids]) or "''"
    out = kw.db_query("select ifnull(max(id),0) from xinmeng_kefu_log where uid in (%s) "
                      "and to_uid='%s' and msn_type=1" % (kefu_in, kw.esc(uid)))
    floor = 0
    try:
        if out:
            floor = int((out.strip().split("\n")[0] or "0").strip() or 0)
    except Exception:
        floor = 0
    d = kw.load_json(AI_RELEASE, {})
    if not isinstance(d, dict):
        d = {}
    d[str(uid)] = {"floor_id": floor, "at": kw.now_str(), "by": "panel"}
    kw.save_json(AI_RELEASE, d)
    s = kw.load_json(AI_SILENCE, {})
    if isinstance(s, dict) and str(uid) in s:
        s.pop(str(uid), None)
        kw.save_json(AI_SILENCE, s)
    return True, "已释放 uid=%s，AI 恢复参与（水位 id=%d）" % (uid, floor)


def unrelease_uid(uid):
    d = kw.load_json(AI_RELEASE, {})
    if isinstance(d, dict) and str(uid) in d:
        d.pop(str(uid), None)
        kw.save_json(AI_RELEASE, d)
        return True, "已撤回释放 uid=%s（AI 恢复让位）" % uid
    return False, "该会话不在已释放列表"


# ---------------- 急停 / 模式 ----------------

def set_pause(on):
    try:
        if on:
            open(PAUSE_FILE, "a").close()
            return True, "已急停：AI 停止发送（仍在监听与审计）"
        if os.path.exists(PAUSE_FILE):
            os.remove(PAUSE_FILE)
        return True, "已恢复运行"
    except Exception as e:
        return False, "操作失败：%s" % e


def set_mode(mode):
    if mode not in ("shadow", "live"):
        return False, "模式只能是 shadow 或 live"
    try:
        with open(AI_CFG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        return False, "读取 ai/config.json 失败：%s" % e
    bak = AI_CFG + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        shutil.copy2(AI_CFG, bak)
        cfg["mode"] = mode
        with open(AI_CFG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写入失败：%s" % e
    return True, "已切换为 %s（备份 %s）。重启 kefu-ai 后生效" % (mode, os.path.basename(bak))


# ---------------- 鉴权 ----------------

def ensure_auth():
    d = kw.load_json(AUTH_FILE, None)
    if isinstance(d, dict) and d.get("user") and d.get("pass"):
        return d
    d = {"user": "kefu", "pass": secrets.token_urlsafe(9)}
    kw.save_json(AUTH_FILE, d)
    try:
        os.chmod(AUTH_FILE, 0o600)
    except Exception:
        pass
    return d


AUTH = ensure_auth()


# ---------------- 数据采集 ----------------

def today_audit(limit=600):
    day = datetime.datetime.now().strftime("%Y%m%d")
    fp = os.path.join(AUDIT_DIR, "ai_%s.jsonl" % day)
    rows = []
    try:
        with open(fp, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return []
    return rows[-limit:]


def _minutes_since(at):
    try:
        t = datetime.datetime.strptime(at, "%Y-%m-%d %H:%M:%S")
        return int((datetime.datetime.now() - t).total_seconds() // 60)
    except Exception:
        return -1


def _norm_txt(s):
    return "".join(str(s or "").split())


def sessions(rows):
    m = {}
    for r in rows:
        uid = str(r.get("uid") or "")
        if not uid:
            continue
        at = r.get("at") or ""
        s = m.get(uid)
        if s is None:
            s = m[uid] = {"uid": uid, "mid": r.get("mid"), "tourist": r.get("tourist", 0),
                          "last_at": at, "last_user": "", "last_reply": "", "last_action": "",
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
    for s in m.values():
        s["wait_min"] = _minutes_since(s["last_at"])
        s["need_human"] = s["last_action"] in ("transfer", "silence")
        out.append(s)
    out.sort(key=lambda x: (not x["need_human"], -x["wait_min"]))
    return out


def svc_state():
    out = {}
    for s in SERVICES:
        try:
            p = subprocess.run(["systemctl", "is-active", s], capture_output=True,
                               text=True, timeout=5)
            out[s] = (p.stdout or "").strip() or "unknown"
        except Exception:
            out[s] = "unknown"
    return out


def health():
    try:
        with open(os.path.join(ST, "ai_last_id"), "r", encoding="utf-8") as f:
            cursor = int((f.read() or "0").strip() or 0)
    except Exception:
        cursor = -1
    rows = today_audit(limit=1)
    last = rows[-1].get("at", "") if rows else ""
    return {
        "services": svc_state(),
        "ai_cursor": cursor,
        "last_activity": last,
        "idle_min": _minutes_since(last) if last else -1,
        "paused": os.path.exists(PAUSE_FILE),
        "log_size": (os.path.getsize(AI_LOG) if os.path.exists(AI_LOG) else 0),
        "audit_files": len(glob.glob(os.path.join(AUDIT_DIR, "ai_*.jsonl"))),
    }


def stats():
    rows = today_audit()
    st = {"total": len(rows), "reply": 0, "transfer": 0, "silence": 0, "ignore": 0,
          "send_fail": 0, "tool_calls": 0, "uids": 0, "avg_ms": 0, "tickets": 0}
    ids = set()
    lat = []
    for r in rows:
        a = r.get("action")
        if a in ("reply", "transfer", "silence", "ignore"):
            st[a] += 1
        if a == "reply" and r.get("sent") is False:
            st["send_fail"] += 1
        if r.get("ticket"):
            st["tickets"] += 1
        st["tool_calls"] += len(r.get("tools") or [])
        if r.get("uid"):
            ids.add(str(r.get("uid")))
        try:
            lat.append(int(r.get("latency_ms") or 0))
        except Exception:
            pass
    st["uids"] = len(ids)
    st["avg_ms"] = int(sum(lat) / len(lat)) if lat else 0
    st["pending_actions"] = len(ka.pending())
    try:
        st["pending_candidates"] = len(kl.list_pending(200))
    except Exception:
        st["pending_candidates"] = 0
    st["released"] = len(kw.load_json(AI_RELEASE, {}) or {})
    hq = kw.load_json(HUMAN_Q, {}) or {}
    st["human_queue"] = len(hq) if isinstance(hq, dict) else 0
    return st


def overview():
    rows = today_audit()
    todo = kw.load_json(os.path.join(ST, "duty_todo.json"), {"items": []})
    sil = kw.load_json(AI_SILENCE, {})
    rel = kw.load_json(AI_RELEASE, {})
    try:
        cands = kl.list_pending(60)
    except Exception:
        cands = []
    sess = sessions(rows)
    needs = []
    now = time.time()
    seen = set()
    hq = kw.load_json(HUMAN_Q, {}) or {}
    for uid, e in (hq if isinstance(hq, dict) else {}).items():
        mins = int((now - float(e.get("ts", now))) // 60)
        needs.append({"kind": "queue", "uid": uid, "wait_min": mins,
                      "reason": "%s｜%s" % (e.get("kind", ""), e.get("reason", "")),
                      "last": e.get("last_msg", ""), "at": e.get("at", ""),
                      "tier": int(e.get("tier", 0)), "replies": int(e.get("replies", 0)),
                      "closable": True})
        seen.add(uid)
    for uid, ent in (sil if isinstance(sil, dict) else {}).items():
        if uid in seen:
            continue
        mins = int((now - float(ent.get("ts", now))) // 60)
        needs.append({"kind": "silence", "uid": uid, "wait_min": mins,
                      "reason": ent.get("reason", ""), "last": "", "at": ent.get("at", ""),
                      "tier": 0, "replies": 0, "closable": True})
        seen.add(uid)
    for it in (todo.get("items", []) if isinstance(todo, dict) else []):
        u = str(it.get("uid", ""))
        if u in seen:
            continue
        needs.append({"kind": "duty", "uid": u, "wait_min": int(it.get("wait_min", 0) or 0),
                      "reason": it.get("reason", ""), "last": it.get("user_msg", ""),
                      "at": it.get("at", ""), "tier": 0, "replies": 0, "closable": True})
    needs.sort(key=lambda x: -x["wait_min"])
    return {
        "now": kw.now_str(),
        "mode": (kw.load_json(AI_CFG, {}) or {}).get("mode", "?"),
        "paused": os.path.exists(PAUSE_FILE),
        "sessions": sess,
        "needs": needs,
        "released": rel if isinstance(rel, dict) else {},
        "candidates": cands,
        "pending_actions": ka.pending(),
        "health": health(),
        "stats": stats(),
    }


def stream(n=80):
    out = []
    for r in today_audit(limit=600)[-n:][::-1]:
        out.append({
            "at": r.get("at", ""), "uid": str(r.get("uid") or ""),
            "user_msg": (r.get("user_msg") or "")[:200],
            "reply": (r.get("reply") or "")[:300],
            "action": r.get("action", ""), "sent": r.get("sent"),
            "tools": r.get("tools") or [], "latency_ms": r.get("latency_ms", 0),
            "skip": r.get("skip", ""), "transfer": (r.get("transfer") or {}).get("reason", ""),
        })
    return out


# ---------------- v3：客户档案 / 试答沙盒 / 发消息 / 话术库管理 ----------------

def _esc_sql(s):
    return str(s if s is not None else "").replace("\\", "\\\\").replace("'", "\\'")


def db_write(sql):
    p = subprocess.run(["mysql", "--defaults-file=" + MYCNF, "monkm", "-e", sql],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    ok = p.returncode == 0
    msg = (p.stderr or p.stdout or b"").decode("utf-8", "ignore").strip()
    return ok, msg


def sync_speech():
    p = subprocess.run([sys.executable, SPEECH_SYNC], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=60)
    return p.returncode == 0, (p.stdout or p.stderr or b"").decode("utf-8", "ignore").strip()


def speech_list():
    try:
        with open(SPEECH_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"items": [], "autoreply": []}


def speech_edit(sid, title, content):
    if not str(sid).isdigit():
        return False, "id 不合法"
    sets = []
    if title is not None:
        sets.append("name='%s'" % _esc_sql(title))
    if content is not None:
        sets.append("content='%s'" % _esc_sql(content))
    if not sets:
        return False, "没有要改的内容"
    ok, msg = db_write("update xinmeng_kefu_speechcraft set %s where id=%d"
                       % (",".join(sets), int(sid)))
    if not ok:
        return False, "写库失败：" + msg[:200]
    sync_speech()
    return True, "已更新话术 %s，AI 下次对话即生效" % sid


def speech_del(sid):
    if not str(sid).isdigit():
        return False, "id 不合法"
    ok, msg = db_write("delete from xinmeng_kefu_speechcraft where id=%d" % int(sid))
    if not ok:
        return False, "删除失败：" + msg[:200]
    sync_speech()
    return True, "已删除话术 %s" % sid


def _sess_of(uid):
    import kefu_ai
    sess = kefu_ai.resolve_session(str(uid), 0, 1)
    sess["uid"] = str(uid)
    return sess


def customer_info(uid):
    """客户档案：复用 AI 自己的取数工具，保证和 AI 看到的完全一致。"""
    from ai import datatools
    sess = _sess_of(uid)
    out = {"uid": str(uid), "ok": True, "err": ""}
    lv = {1: "黄金会员", 2: "白银会员", 3: "青铜会员"}
    try:
        out["level"] = lv.get(sess.get("level_id"), "未登录/游客")
        out["level_id"] = sess.get("level_id")
        out["nickname"] = sess.get("nickname") or ""
    except Exception:
        pass
    for key, name, args in (("profile", "get_my_profile", {}),
                            ("balance", "get_my_balance", {}),
                            ("orders", "get_my_orders", {"limit": 8}),
                            ("recharges", "get_my_recharges", {"limit": 8}),
                            ("cards", "get_my_cards", {})):
        try:
            raw = datatools.call(name, args, sess)
            try:
                out[key] = json.loads(raw)
            except Exception:
                out[key] = raw
        except Exception as e:
            out[key] = None
            out["err"] = str(e)[:120]
    return out


def sandbox(uid, text):
    """AI 试答：走完整的 decide 流程，但绝不发送。"""
    import kefu_ai
    from ai import engine
    import deepseek
    try:
        with open(AI_CFG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        llm = deepseek.DeepSeek(DEEPSEEK_KEY)
        sess = _sess_of(uid)
        hist = kefu_ai.session_history(str(uid), 10 ** 12, kefu_ids=_kefu_ids()) or []
        hist = [{"from": h.get("from"), "msn": h.get("msn")} for h in hist]
        r = engine.decide(llm, sess, hist, text, cfg)
        return {"ok": True, "action": r.get("action", ""), "text": r.get("text", ""),
                "used": r.get("used") or [], "transfer": (r.get("transfer") or {}).get("reason", ""),
                "error": r.get("error", ""), "ticket": r.get("ticket", "")}
    except Exception as e:
        return {"ok": False, "text": "", "used": [], "error": str(e)[:200]}


def send_msg(uid, text):
    text = (text or "").strip()
    if not text:
        return False, "内容为空"
    if len(text) > 500:
        return False, "太长（上限 500 字）"
    cfg = kw.load_cfg()
    ok, detail = kw.ws_send(cfg, str(uid), text)
    return bool(ok), ("已发给 uid=%s" % uid) if ok else ("发送失败：%s" % str(detail)[:150])


# ---------------- 页面 ----------------

PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#1f2937">
<title>怪兽商城 · AI 值守台</title>
<style>
*{box-sizing:border-box;-webkit-text-size-adjust:100%}
body{margin:0;background:#f4f5f7;color:#1f2328;font:15px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;padding-bottom:40px}
.wrap{max-width:1180px;margin:0 auto;padding:0 12px}
header{background:#1f2937;color:#fff;padding:10px 0 0;position:sticky;top:0;z-index:30}
.hrow{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:0 12px 10px}
h1{font-size:16px;margin:0;font-weight:600;flex:1 1 auto;min-width:120px}
.tag{font-size:12px;padding:4px 10px;border-radius:999px;background:#374151;color:#e5e7eb;white-space:nowrap}
.tag.on{background:#16a34a}.tag.off{background:#dc2626}
button{font:inherit;font-size:14px;min-height:44px;padding:0 14px;border-radius:10px;border:1px solid #d1d5db;background:#fff;color:#1f2328;cursor:pointer}
.hbtn{min-height:36px;padding:0 12px;font-size:13px;background:#374151;color:#fff;border-color:#4b5563}
.hbtn.act{background:#dc2626;border-color:#dc2626}
nav{display:flex;gap:6px;overflow-x:auto;padding:0 12px 8px;-webkit-overflow-scrolling:touch}
nav::-webkit-scrollbar{display:none}
.tab{flex:0 0 auto;min-height:38px;padding:0 14px;border-radius:999px;border:1px solid #4b5563;background:transparent;color:#d1d5db;font-size:14px}
.tab.on{background:#fff;color:#1f2937;border-color:#fff;font-weight:600}
.card{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:12px;margin:12px 0}
.card h2{font-size:15px;margin:0 0 10px;font-weight:600;display:flex;align-items:center;gap:8px}
.badge{background:#eef2ff;color:#4338ca;font-size:12px;padding:2px 8px;border-radius:999px;font-weight:600}
.row{border-top:1px solid #f0f1f3;padding:10px 0}
.row:first-child{border-top:0}
.m{color:#6b7280;font-size:13px}
.pill{display:inline-block;font-size:12px;padding:2px 8px;border-radius:6px;margin-right:4px;background:#f3f4f6;color:#4b5563}
.p-reply{background:#dcfce7;color:#166534}.p-transfer{background:#fee2e2;color:#991b1b}
.p-silence{background:#fef3c7;color:#92400e}.p-ignore{background:#f3f4f6;color:#6b7280}
.p-fail{background:#fee2e2;color:#991b1b}
.btns{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
.btns button{flex:1 1 auto;min-width:92px}
textarea,input[type=text],input:not([type]){width:100%;font:inherit;font-size:15px;min-height:44px;padding:8px 10px;border:1px solid #d1d5db;border-radius:10px;background:#fff}
textarea{min-height:76px;resize:vertical}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}
.kpi{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:10px;text-align:center}
.kpi b{display:block;font-size:22px;line-height:1.2}.kpi span{font-size:12px;color:#6b7280}
.empty{color:#9ca3af;font-size:14px;padding:14px 0;text-align:center}
.svc{display:flex;justify-content:space-between;font-size:13px;padding:5px 0;border-top:1px dashed #eef0f2}
.ok{color:#16a34a}.bad{color:#dc2626}
#drawer{position:fixed;inset:0;background:#f4f5f7;z-index:60;display:none;overflow-y:auto;-webkit-overflow-scrolling:touch}
#drawer.on{display:block}
.dhead{position:sticky;top:0;background:#1f2937;color:#fff;padding:12px;display:flex;align-items:center;gap:10px}
.dhead h2{margin:0;font-size:16px;flex:1}
pre{white-space:pre-wrap;word-break:break-all;margin:6px 0 0;font:13px/1.5 ui-monospace,Menlo,Consolas,monospace;background:#f9fafb;border:1px solid #eef0f2;border-radius:8px;padding:8px}
.hidden{display:none}
@media(min-width:820px){.grid4{grid-template-columns:repeat(4,1fr)}.two{display:grid;grid-template-columns:1fr 1fr;gap:12px;align-items:start}}
</style></head><body>
<header>
 <div class="wrap"><div class="hrow">
  <h1>AI 值守台</h1>
  <span class="tag" id="mode">-</span>
  <button class="hbtn" id="pause" onclick="togglePause()">-</button>
  <button class="hbtn" onclick="refresh()">刷新</button>
 </div></div>
 <nav>
  <button class="tab on" data-t="needs" onclick="tab('needs')">待办</button>
  <button class="tab" data-t="sess" onclick="tab('sess')">会话</button>
  <button class="tab" data-t="acts" onclick="tab('acts')">工单</button>
  <button class="tab" data-t="speech" onclick="tab('speech')">话术</button>
  <button class="tab" data-t="lab" onclick="tab('lab')">试答</button>
  <button class="tab" data-t="data" onclick="tab('data')">数据</button>
  <button class="tab" data-t="stream" onclick="tab('stream')">流水</button>
 </nav>
</header>
<div class="wrap">
 <section id="t-needs"></section>
 <section id="t-sess" class="hidden"></section>
 <section id="t-acts" class="hidden"></section>
 <section id="t-speech" class="hidden"></section>
 <section id="t-lab" class="hidden"></section>
 <section id="t-data" class="hidden"></section>
 <section id="t-stream" class="hidden"></section>
</div>
<div id="drawer"><div class="dhead"><h2>客户档案</h2><button class="hbtn" onclick="closeDrawer()">关闭</button></div><div class="wrap" id="dbody"></div></div>
<script>
var __d={}, __stream=[], __tab='needs';
function S(s){return String(s==null?'':s).replace(/[&<>]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;'}[c];});}
function esc(u){return encodeURIComponent(u==null?'':u);}
async function api(p,body){var o={headers:{}};if(body){o.method='POST';o.headers['Content-Type']='application/json';o.body=JSON.stringify(body);}
 var r=await fetch(p,o);return await r.json();}
function tab(t){__tab=t;var ns=document.querySelectorAll('.tab');for(var i=0;i<ns.length;i++){ns[i].className='tab'+(ns[i].getAttribute('data-t')===t?' on':'');}
 ['needs','sess','acts','speech','lab','data','stream'].forEach(function(k){document.getElementById('t-'+k).className=(k===t?'':'hidden');});}
function toast(m){alert(m);}

async function togglePause(){var on=!__d.paused;if(!confirm(on?'确认急停？AI 将停止发送':'确认恢复运行？'))return;
 var r=await api('/api/pause',{on:on});toast(r.detail||'');refresh();}

function needCard(x){
 var b='<div class="row"><div><b>uid '+S(x.uid)+'</b> <span class="pill p-transfer">'+S(x.kind)+'</span>'+
  '<span class="m"> · 等 '+S(x.wait_min)+' 分钟 · '+S(x.at)+'</span></div>'+
  (x.last?'<div>客：'+S(x.last)+'</div>':'')+
  (x.reason?'<div class="m">'+S(x.reason)+'</div>':'')+
  '<div class="btns"><button onclick="openCust(\''+esc(x.uid)+'\')">查客户</button>'+
  '<button onclick="quickSend(\''+esc(x.uid)+'\')">发消息</button>'+
  (x.closable?'<button onclick="hqclose(\''+esc(x.uid)+'\')">销账</button>':'')+'</div></div>';
 return b;}

function sessCard(x){
 return '<div class="row"><div><b>uid '+S(x.uid)+'</b> <span class="pill p-'+S(x.last_action||'ignore')+'">'+S(x.last_action||'-')+'</span>'+
  (x.tourist?'<span class="pill">游客</span>':'')+'<span class="m"> · '+S(x.turns)+' 轮 · '+S(x.wait_min)+' 分钟前</span></div>'+
  '<div>客：'+S(x.last_user||'-')+'</div>'+
  (x.last_reply?'<div class="m">AI：'+S(x.last_reply)+'</div>':'')+
  '<div class="btns"><button onclick="rel(\''+esc(x.uid)+'\')">释放给AI</button>'+
  '<button onclick="unrel(\''+esc(x.uid)+'\')">撤回释放</button>'+
  '<button onclick="openCust(\''+esc(x.uid)+'\')">查客户</button>'+
  '<button onclick="quickSend(\''+esc(x.uid)+'\')">发消息</button></div></div>';}

function actCard(a){
 return '<div class="row"><div><b>'+S(a.id)+'</b> · uid '+S(a.uid)+' · '+S(a.type)+' · '+S(a.at)+'</div>'+
  '<div class="m">'+S(a.summary)+(a.reason?'｜原因：'+S(a.reason):'')+'</div>'+
  (a.type==='send_msg'?'<textarea id="t_'+S(a.id)+'">'+S((a.payload||{}).text||'')+'</textarea>':'')+
  '<div class="btns"><button onclick="cf(\''+esc(a.id)+'\')">确认执行</button>'+
  '<button onclick="rj(\''+esc(a.id)+'\')">驳回</button>'+
  '<button onclick="openCust(\''+esc(a.uid)+'\')">查客户</button></div></div>';}

function candCard(c){
 var cid=S(c.cid||c.id||''),isrw=!!c.ai_text;
 return '<div class="row">'+
  '<div class="m">'+S(c.at||'')+' · uid '+S(c.uid||'')+(isrw?'<span class="pill p-reply">真人改写</span>':'')+'</div>'+
  (isrw?'<div class="m">AI原稿：'+S(c.ai_text)+'</div>':'')+
  '<textarea id="x_'+esc(cid)+'">'+S(c.text||'')+'</textarea>'+
  '<div style="margin-top:6px"><input id="y_'+esc(cid)+'" placeholder="分类（留空=真人话术）"></div>'+
  '<div style="margin-top:6px"><input id="z_'+esc(cid)+'" placeholder="标题（可选）"></div>'+
  '<div class="btns"><button onclick="adopt(\''+esc(cid)+'\')">按我改的转正</button>'+
  '<button onclick="dropc(\''+esc(cid)+'\')">忽略</button></div></div>';}

function spCard(s){
 return '<div class="row"><div><b>'+S(s.title||'-')+'</b> <span class="pill">'+S(s.cate||'')+'</span> <span class="m">id '+S(s.id)+'</span></div>'+
  '<textarea id="s_'+esc(s.id)+'">'+S(s.content||'')+'</textarea>'+
  '<div class="btns"><button onclick="spEdit(\''+esc(s.id)+'\')">保存修改</button>'+
  '<button onclick="spDel(\''+esc(s.id)+'\')">删除</button></div></div>';}

function streamCard(r,i){
 return '<div class="row"><div><span class="pill p-'+S(r.action||'ignore')+'">'+S(r.action||'-')+'</span>'+
  (r.sent?'<span class="pill p-reply">已发送</span>':(r.sent===false?'<span class="pill p-fail">未发送</span>':''))+
  '<span class="m">'+S(r.at)+' · uid '+S(r.uid)+' · '+S(r.latency_ms)+'ms</span></div>'+
  '<div>客：'+S(r.user_msg||'-')+'</div>'+
  (r.reply?'<div class="m">AI：'+S(r.reply)+'</div>':'')+
  (r.tools&&r.tools.length?'<div class="m">工具：'+S(r.tools.join(', '))+'</div>':'')+
  (r.skip?'<div class="m">跳过：'+S(r.skip)+'</div>':'')+
  '<div class="btns">'+(r.reply?'<button onclick="rww('+i+')">改写这句</button>':'')+
  '<button onclick="openCust(\''+esc(r.uid)+'\')">查客户</button></div></div>';}

function render(){
 var d=__d;window.___d=d;
 document.getElementById('mode').textContent='mode '+S(d.mode);
 var p=document.getElementById('pause');p.textContent=d.paused?'已急停':'运行中';p.className='hbtn'+(d.paused?' act':'');
 var nd=d.needs||[];
 document.getElementById('t-needs').innerHTML='<div class="card"><h2>需要你处理 <span class="badge">'+nd.length+'</span></h2>'+
  (nd.length?nd.map(needCard).join(''):'<div class="empty">没有待处理的会话。</div>')+'</div>';
 var ss=d.sessions||[];
 document.getElementById('t-sess').innerHTML='<div class="card"><h2>今日会话 <span class="badge">'+ss.length+'</span></h2>'+
  (ss.length?ss.map(sessCard).join(''):'<div class="empty">今天还没有会话。</div>')+'</div>'+
  '<div class="card"><h2>已释放给AI <span class="badge">'+Object.keys(d.released||{}).length+'</span></h2>'+
  (Object.keys(d.released||{}).length?Object.keys(d.released).map(function(u){
    return '<div class="row"><b>uid '+S(u)+'</b><span class="m"> · 水位 '+S(d.released[u].floor_id)+' · '+S(d.released[u].at)+'</span>'+
     '<div class="btns"><button onclick="unrel(\''+esc(u)+'\')">撤回释放</button></div></div>';}).join(''):'<div class="empty">无</div>')+'</div>';
 var ac=d.pending_actions||[];
 document.getElementById('t-acts').innerHTML='<div class="card"><h2>待确认工单 <span class="badge">'+ac.length+'</span></h2>'+
  (ac.length?ac.map(actCard).join(''):'<div class="empty">没有待确认的写操作工单。</div>')+'</div>';
 var cd=d.candidates||[];
 document.getElementById('t-speech').innerHTML='<div class="card"><h2>话术候选 <span class="badge">'+cd.length+'</span></h2>'+
  (cd.length?cd.map(candCard).join(''):'<div class="empty">暂无候选。改过的 AI 话术会自动进这里。</div>')+'</div>'+
  '<div class="card"><h2>已生效话术库</h2><div id="splist" class="m">加载中…</div></div>';
 document.getElementById('t-lab').innerHTML='<div class="card"><h2>AI 试答沙盒</h2>'+
  '<div class="m">输入客户 uid 和一句话，看 AI 会怎么答、用了哪些工具。<b>不会真的发给客户</b>；若 AI 决定提工单，会生成待确认工单，去「工单」页处理。</div>'+
  '<div style="margin-top:8px"><input id="lab_uid" placeholder="客户 uid，如 10000"></div>'+
  '<div style="margin-top:8px"><input id="lab_txt" placeholder="客户问的话，如 轻语活动码多少钱"></div>'+
  '<div class="btns"><button onclick="lab()">试答</button></div>'+
  '<div id="lab_out"></div></div>';
 var st=d.stats||{},h=d.health||{};
 document.getElementById('t-data').innerHTML='<div class="grid grid4">'+
  kpi(st.total,'今日处理')+kpi(st.reply,'AI 回复')+kpi(st.transfer,'转人工')+kpi(st.send_fail,'发送失败')+
  kpi(st.uids,'客户数')+kpi(st.pending_actions,'待办工单')+kpi(st.human_queue,'待接管')+kpi(st.avg_ms+'ms','平均耗时')+
  '</div><div class="card"><h2>服务状态</h2>'+svc(h)+'</div>'+
  '<div class="card"><h2>运行信息</h2><div class="svc"><span>AI 游标</span><span>'+S(h.ai_cursor)+'</span></div>'+
  '<div class="svc"><span>最后活动</span><span>'+S(h.last_activity)+'（'+S(h.idle_min)+' 分钟前）</span></div>'+
  '<div class="svc"><span>审计文件</span><span>'+S(h.audit_files)+' 个</span></div>'+
  '<div class="svc"><span>话术候选</span><span>'+S(st.pending_candidates)+' 条</span></div>'+
  '<div class="svc"><span>已释放会话</span><span>'+S(st.released)+' 个</span></div></div>';
 document.getElementById('t-stream').innerHTML='<div class="card"><h2>今日流水 <span class="badge">'+__stream.length+'</span></h2>'+
  (__stream.length?__stream.map(streamCard).join(''):'<div class="empty">今日暂无流水。</div>')+'</div>';
 loadSpeech();}
function kpi(v,l){return '<div class="kpi"><b>'+S(v)+'</b><span>'+S(l)+'</span></div>';}
function svc(h){var s=h.services||{},o='';for(var k in s){o+='<div class="svc"><span>'+S(k)+'</span><span class="'+(s[k]==='active'?'ok':'bad')+'">'+S(s[k])+'</span></div>';}return o||'<div class="m">无</div>';}

async function loadSpeech(){var d=await api('/api/speech');var it=(d.items||[]);
 document.getElementById('splist').innerHTML=it.length?it.map(spCard).join(''):'<div class="empty">话术库为空</div>';}

async function refresh(){try{
 __d=await api('/api/overview');var s=await api('/api/stream');__stream=s.rows||[];render();
}catch(e){console.log(e);}}
async function openCust(uid){var d=await api('/api/customer?uid='+esc(uid));
 var h='<div class="card"><h2>uid '+S(uid)+' <span class="badge">'+S(d.level||'')+'</span></h2>'+
  (d.nickname?'<div class="m">昵称：'+S(d.nickname)+'</div>':'')+
  '<div class="btns"><button onclick="quickSend(\''+esc(uid)+'\')">给TA发消息</button>'+
  '<button onclick="rel(\''+esc(uid)+'\')">释放给AI</button></div></div>';
 if(d.err){h+='<div class="card"><div class="m">部分数据读取失败：'+S(d.err)+'</div></div>';}
 ['profile','balance','orders','recharges','cards'].forEach(function(k){
  if(d[k]==null)return;
  var v=typeof d[k]==='string'?d[k]:JSON.stringify(d[k],null,1);
  h+='<div class="card"><h2>'+({profile:'会员信息',balance:'余额',orders:'最近订单',recharges:'充值记录',cards:'卡密'}[k])+'</h2><pre>'+S(v)+'</pre></div>';});
 document.getElementById('dbody').innerHTML=h;document.getElementById('drawer').className='on';}
function closeDrawer(){document.getElementById('drawer').className='';}
async function quickSend(uid){var t=prompt('以客服身份发给 uid '+uid+'：');if(t==null||!t.trim())return;
 if(!confirm('确认发送？\n\n'+t))return;var r=await api('/api/send',{uid:uid,text:t.trim()});toast(r.detail||'');refresh();}
async function rel(uid){if(!confirm('释放会话 uid '+uid+' ？释放后 AI 在该客户后续消息恢复参与'))return;
 var r=await api('/api/release',{uid:uid});toast(r.detail||'');refresh();}
async function unrel(uid){var r=await api('/api/unrelease',{uid:uid});toast(r.detail||'');refresh();}
async function cf(id){var el=document.getElementById('t_'+id);var r=await api('/api/confirm',{id:id,text:el?el.value:null});toast(r.detail||(r.ok?'已执行':'失败'));refresh();}
async function rj(id){if(!confirm('驳回工单 '+id+' ?'))return;await api('/api/reject',{id:id});refresh();}
async function hqclose(uid){if(!confirm('把 uid '+uid+' 标记为已处理并销账？'))return;
 var r=await api('/api/hq_close',{uid:uid});toast(r.detail||'');refresh();}
async function adopt(cid){var el=document.getElementById('x_'+cid);var ce=document.getElementById('y_'+cid),te=document.getElementById('z_'+cid);
 var r=await api('/api/adopt',{id:cid,text:el?el.value:null,cate:ce?ce.value:'',title:te?te.value:''});toast(r.detail||'');refresh();}
async function dropc(cid){if(!confirm('忽略候选 '+cid+' ?'))return;await api('/api/drop',{id:cid});refresh();}
async function rww(i){var r=__stream[i]||{};var ai=r.reply||'';
 var t=prompt('AI 原话：\n'+ai+'\n\n你改写为（留空取消）：',ai);if(t==null)return;var v=t.trim();if(!v||v===ai.trim())return;
 var q=await api('/api/rewrite',{uid:r.uid||'',ai:ai,text:v});toast(q.detail||'');refresh();}
async function spEdit(id){var el=document.getElementById('s_'+id);if(!el)return;
 var r=await api('/api/speech',{op:'edit',id:id,content:el.value});toast(r.detail||'');loadSpeech();}
async function spDel(id){if(!confirm('删除话术 '+id+' ？删除后 AI 不再沿用'))return;
 var r=await api('/api/speech',{op:'del',id:id});toast(r.detail||'');loadSpeech();}
async function lab(){var uid=document.getElementById('lab_uid').value.trim(),txt=document.getElementById('lab_txt').value.trim();
 if(!uid||!txt){toast('uid 和客户问的话都要填');return;}
 document.getElementById('lab_out').innerHTML='<div class="m">AI 思考中…</div>';
 var r=await api('/api/sandbox',{uid:uid,text:txt});
 document.getElementById('lab_out').innerHTML='<div class="card"><h2>AI 会这样答</h2>'+
  '<div><b>动作：</b>'+S(r.action||'-')+'</div>'+
  '<div><b>工具：</b>'+S((r.used||[]).join(', ')||'-')+'</div>'+
  (r.transfer?'<div><b>转人工：</b>'+S(r.transfer)+'</div>':'')+
  (r.ticket?'<div><b>工单：</b>'+S(r.ticket)+'</div>':'')+
  (r.error?'<div class="m">异常：'+S(r.error)+'</div>':'')+
  '<pre>'+S(r.text||'（无回复）')+'</pre>'+
  '<div class="btns"><button onclick="quickSend(\''+esc(uid)+'\')">发给客户</button></div></div>';}
refresh();setInterval(refresh,15000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):

    def log_message(self, *a):
        pass

    def _auth_ok(self):
        h = self.headers.get("Authorization") or ""
        if not h.startswith("Basic "):
            return False
        try:
            import base64
            u, p = base64.b64decode(h[6:]).decode("utf-8", "ignore").split(":", 1)
        except Exception:
            return False
        return u == AUTH["user"] and p == AUTH["pass"]

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        # 注意：str 一律当原文发送（页面是 HTML，不能过 json.dumps，否则整页变成
        # 带转义引号的字符串）；只有 dict/list 才序列化成 JSON。
        if isinstance(body, bytes):
            raw = body
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except Exception:
            pass

    def _guard(self):
        if not self._auth_ok():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="kefu-panel"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        return True

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def do_GET(self):
        if not self._guard():
            return
        p = urlparse(self.path).path
        q = parse_qs(urlparse(self.path).query or "")
        if p in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if p == "/api/overview":
            return self._send(200, overview())
        if p == "/api/stream":
            return self._send(200, {"rows": stream(80)})
        if p == "/api/stats":
            return self._send(200, stats())
        if p == "/api/speech":
            return self._send(200, speech_list())
        if p == "/api/customer":
            return self._send(200, customer_info((q.get("uid") or [""])[0]))
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._guard():
            return
        p = urlparse(self.path).path
        b = self._body()
        aid = str(b.get("id") or "")
        if p == "/api/confirm":
            ai_text, item_uid = "", ""
            try:
                it0 = ka.get(aid) or {}
                ai_text = str((it0.get("payload") or {}).get("text") or "")
                item_uid = str(it0.get("uid") or "")
            except Exception:
                pass
            ok, detail = ka.confirm(aid, override_text=b.get("text"), by="panel")
            hv = str(b.get("text") or "").strip()
            if ok and hv and kr is not None and _norm_txt(hv) != _norm_txt(ai_text):
                try:
                    kr.add(uid=item_uid, ai_text=ai_text, human_text=hv,
                           src="override", note="工单%s" % aid)
                except Exception:
                    pass
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/reject":
            ok, detail = ka.reject(aid, by="panel")
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/release":
            uid = str(b.get("uid") or "")
            if not uid:
                return self._send(400, {"ok": False, "detail": "uid 必填"})
            ok, detail = release_uid(uid)
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/unrelease":
            ok, detail = unrelease_uid(str(b.get("uid") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/adopt":
            cid = str(b.get("id") or "")
            txt = str(b.get("text") or "").strip()
            if txt and kr is not None:
                try:
                    r0, m0 = kr.set_text(cid, txt)
                    if not r0 and "不存在" in str(m0):
                        kr.add(uid=str(b.get("uid") or ""), ai_text=str(b.get("ai") or ""),
                               human_text=txt, src="rewrite")
                except Exception:
                    pass
            ok, detail = kl.adopt(cid, cate=str(b.get("cate") or ""),
                                  title=str(b.get("title") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/drop":
            ok, detail = kl.drop(str(b.get("id") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/rewrite":
            if kr is None:
                return self._send(200, {"ok": False, "detail": "kefu_rewrite 未加载"})
            ok, detail = kr.add(uid=str(b.get("uid") or ""), ai_text=str(b.get("ai") or ""),
                                human_text=str(b.get("text") or ""), src="rewrite")
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/speech":
            op = str(b.get("op") or "")
            if op == "edit":
                ok, detail = speech_edit(b.get("id"), b.get("title"), b.get("content"))
            elif op == "del":
                ok, detail = speech_del(b.get("id"))
            else:
                ok, detail = False, "op 必须是 edit 或 del"
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/send":
            ok, detail = send_msg(str(b.get("uid") or ""), str(b.get("text") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/sandbox":
            return self._send(200, sandbox(str(b.get("uid") or ""), str(b.get("text") or "")))
        if p == "/api/hq_close":
            uid = str(b.get("uid") or "")
            if not uid:
                return self._send(400, {"ok": False, "detail": "uid 必填"})
            try:
                d = kw.load_json(HUMAN_Q, {}) or {}
                s = kw.load_json(AI_SILENCE, {})
                if isinstance(s, dict) and uid in s:
                    s.pop(uid, None)
                    kw.save_json(AI_SILENCE, s)
                if uid in d:
                    d.pop(uid, None)
                    kw.save_json(HUMAN_Q, d)
                    return self._send(200, {"ok": True, "detail": "已销账 uid=%s" % uid})
                return self._send(200, {"ok": False, "detail": "队列中没有该会话"})
            except Exception as e:
                return self._send(200, {"ok": False, "detail": "销账失败：%s" % e})
        if p == "/api/pause":
            ok, detail = set_pause(bool(b.get("on")))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/mode":
            ok, detail = set_mode(str(b.get("mode") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        return self._send(404, {"error": "not found"})


def main():
    srv = ThreadingHTTPServer((BIND, PORT), H)
    print("kefu_panel v3 on http://%s:%d (user=%s)" % (BIND, PORT, AUTH.get("user")), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
