#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_panel.py — 怪兽商城 AI 值守台 (v2.0)
==========================================
在 v1.0 基础上重构值守台的信息架构与可用性：

v2 新增
  * 「需要你处理」置顶区：转人工未接管 / 待确认工单 / 静默超时，按等待时长排序并分级着色
  * 「今日会话」：按客户归并，一眼看到谁在等、最后一句说了啥、AI 做了什么
  * 健康自检：各 systemd 服务状态、AI 游标、最后活动距今
  * 一键急停 / 恢复、影子 ⇄ 正式 模式切换（写操作，二次确认，改前自动备份）
  * 20 秒自动刷新 + 移动端适配 + 空状态说明

数据来源（全部本地文件，不写业务库）：
  state/duty_todo.json / ai_transfer.json / ai_release.json / ai_action_queue.json
  ai/audit/ai_YYYYMMDD.jsonl  当日 AI 会话流
  logs/kefu_ai.log

安全：
  * 只监听 127.0.0.1，由 nginx 反代（HTTPS + Basic 鉴权）；面板自身再鉴权一次
  * 写接口仅限：工单确认/驳回、会话释放/撤回、话术转正/忽略、急停、模式切换
  * 模式切换前自动备份 ai/config.json
"""
import base64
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

sys.path.insert(0, "/root/kefu_ops")
import kefu_watch as kw   # noqa: E402
import kefu_action as ka  # noqa: E402
import kefu_learn as kl   # noqa: E402
try:
    import kefu_rewrite as kr   # 真人改写样本池（C：真人接管即学习）
except Exception:               # 没部署也不影响面板其它功能
    kr = None

BASE = kw.BASE
ST = kw.ST_DIR
AUDIT_DIR = os.path.join(BASE, "ai", "audit")
AI_LOG = os.path.join(BASE, "logs", "kefu_ai.log")
AI_CFG = os.path.join(BASE, "ai", "config.json")
AUTH_FILE = os.path.join(ST, "panel_auth.json")
BIND = os.environ.get("KEFU_PANEL_BIND", "127.0.0.1")
PORT = int(os.environ.get("KEFU_PANEL_PORT", "8899"))
AI_RELEASE = os.path.join(ST, "ai_release.json")
AI_SILENCE = os.path.join(ST, "ai_transfer.json")
HUMAN_Q = os.path.join(ST, "human_queue.json")
PAUSE_FILE = kw.PAUSE_FILE
SERVICES = ["kefu-ai.service", "kefu-watch.service", "kefu-panel.service",
            "kefu-presence.service", "kefu-duty.timer", "kefu-speech-sync.timer"]


# ---------------- 会话释放 / 撤回（沿用 v1 逻辑） ----------------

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
    return True, "已释放 uid=%s，真人消息水位 id=%d（其后的消息 AI 恢复参与）" % (uid, floor)


def unrelease_uid(uid):
    d = kw.load_json(AI_RELEASE, {})
    if isinstance(d, dict) and str(uid) in d:
        d.pop(str(uid), None)
        kw.save_json(AI_RELEASE, d)
        return True, "已撤回释放 uid=%s（AI 恢复让位）" % uid
    return False, "该会话不在已释放列表"


# ---------------- 急停 / 模式切换 ----------------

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
    return True, "已切换为 %s（备份 %s）。重启 kefu-ai 后生效：systemctl restart kefu-ai" % (mode, os.path.basename(bak))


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
    """at 形如 '2026-10-04 03:20:11'"""
    try:
        t = datetime.datetime.strptime(at, "%Y-%m-%d %H:%M:%S")
        return int((datetime.datetime.now() - t).total_seconds() // 60)
    except Exception:
        return -1


def _norm_txt(s):
    """比较两段话是否实质相同（忽略空白）。"""
    return "".join(str(s or "").split())


def sessions(rows):
    """按客户归并今日会话：谁在等、最后说了啥、AI 干了什么。"""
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


def overview():
    rows = today_audit()
    stat = {"reply": 0, "transfer": 0, "silence": 0, "ignore": 0, "send_fail": 0, "total": len(rows)}
    for r in rows:
        a = r.get("action")
        if a in ("reply", "transfer", "silence", "ignore"):
            stat[a] += 1
        if a == "reply" and r.get("sent") is False:
            stat["send_fail"] += 1
    todo = kw.load_json(os.path.join(ST, "duty_todo.json"), {"items": []})
    sil = kw.load_json(AI_SILENCE, {})
    rel = kw.load_json(AI_RELEASE, {})
    try:
        cands = kl.list_pending(60)
    except Exception:
        cands = []
    sess = sessions(rows)
    # 需要你处理：持久化人工接管队列（不会过期消失）+ 督办待接管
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
        "stat": stat,
        "sessions": sess,
        "needs": needs,
        "duty": todo.get("items", []) if isinstance(todo, dict) else [],
        "silence": sil if isinstance(sil, dict) else {},
        "released": rel if isinstance(rel, dict) else {},
        "candidates": cands,
        "pending_actions": ka.pending(),
        "health": health(),
    }


def stream(n=80):
    out = []
    for r in today_audit(limit=600)[-n:][::-1]:
        out.append({
            "at": r.get("at", ""), "uid": r.get("uid", ""), "action": r.get("action", ""),
            "skip": r.get("skip", ""), "sent": r.get("sent", False),
            "user_msg": (r.get("user_msg") or "")[:90],
            "reply": (r.get("reply") or "")[:160],
            "tools": r.get("tools") or [],
            "transfer": (r.get("transfer") or {}).get("reason", "") if r.get("transfer") else "",
        })
    return out


PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>怪兽商城 · AI 值守台</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--line:#242a35;--fg:#e6e9ef;--dim:#8b95a7;--ok:#38d39f;--warn:#ffb020;--err:#ff5c5c;--acc:#4c8dff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
header{display:flex;align-items:center;gap:10px;padding:12px 16px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg);z-index:9;flex-wrap:wrap}
h1{font-size:16px;margin:0;font-weight:600}
.tag{padding:2px 9px;border-radius:99px;font-size:12px;border:1px solid var(--line);color:var(--dim)}
.tag.on{color:var(--ok);border-color:#1e5c46}.tag.off{color:var(--err);border-color:#5c2020}
.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 16px;border-bottom:1px solid var(--line)}
.btn{cursor:pointer;border:1px solid var(--line);background:#1b2029;color:var(--fg);border-radius:8px;padding:6px 12px;font-size:13px}
.btn.danger{background:#3a1616;border-color:#5c2020;color:#ffb3b3}
.btn.ok{background:#12321f;border-color:#1e5c46;color:var(--ok)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:9px;padding:12px 16px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:9px 11px}
.kpi b{display:block;font-size:20px;font-weight:600}
.kpi span{color:var(--dim);font-size:12px}
main{display:grid;grid-template-columns:1fr;gap:12px;padding:0 16px 40px}
@media(min-width:980px){main{grid-template-columns:1fr 1fr}}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
section>h2{font-size:13px;margin:0;padding:9px 13px;border-bottom:1px solid var(--line);color:var(--dim);font-weight:600;display:flex;justify-content:space-between;align-items:center}
.body{max-height:420px;overflow:auto;padding:6px 13px}
.row{padding:8px 0;border-bottom:1px dashed #20252f}
.row:last-child{border-bottom:none}
.m{color:var(--dim);font-size:12px}
.pill{display:inline-block;padding:1px 7px;border-radius:6px;font-size:11px;margin-right:6px}
.p-reply{background:#12321f;color:var(--ok)}.p-transfer{background:#3a2a10;color:var(--warn)}
.p-silence{background:#1b2233;color:var(--acc)}.p-ignore{background:#242a35;color:var(--dim)}
.p-fail{background:#3a1616;color:var(--err)}
.need{border-left:3px solid var(--warn);padding-left:9px;margin:8px 0}
.need.hot{border-left-color:var(--err)}
.need.cold{border-left-color:var(--acc)}
.empty{color:var(--dim);padding:12px 0;font-size:13px}
.act{background:#12233a;border:1px solid #21406b;border-radius:10px;padding:9px;margin:8px 0}
.act textarea{width:100%;min-height:54px;background:#0d1017;color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:6px;font:13px/1.5 inherit}
.svc{display:inline-block;margin-right:10px;font-size:12px}
.dot{display:inline-block;width:8px;height:8px;border-radius:99px;margin-right:5px}
.d-on{background:var(--ok)}.d-off{background:var(--err)}.d-un{background:var(--dim)}
table{width:100%;border-collapse:collapse;font-size:13px}
td{padding:5px 4px;border-bottom:1px dashed #20252f;vertical-align:top}
</style></head><body>
<header><h1>怪兽商城 · AI 值守台</h1>
<span id="mode" class="tag"></span><span id="pause" class="tag"></span>
<span id="clock" class="tag"></span><span id="idle" class="tag"></span></header>

<div class="bar">
  <button class="btn danger" id="btnPause" onclick="togglePause()">急停</button>
  <button class="btn" id="btnMode" onclick="toggleMode()">切换模式</button>
  <button class="btn" onclick="refresh()">刷新</button>
  <span class="m" id="svc"></span>
</div>

<div class="kpis" id="kpis"></div>
<main>
<section><h2>需要你处理 <span id="c-need" class="tag"></span></h2><div class="body" id="need"></div></section>
<section><h2>今日会话（按客户） <span id="c-sess" class="tag"></span></h2><div class="body" id="sess"></div></section>
<section><h2>待确认工单（写操作） <span id="c-act" class="tag"></span></h2><div class="body" id="acts"></div></section>
<section><h2>话术候选（转正后生效） <span id="c-cand" class="tag"></span></h2><div class="body" id="cand"></div></section>
<section><h2>已释放会话 <span id="c-rel" class="tag"></span></h2><div class="body" id="rel"></div></section>
<section><h2>今日 AI 流水 <span id="c-stream" class="tag"></span></h2><div class="body" id="stream"></div></section>
</main>
<script>
const S=v=>String(v==null?"":v).replace(/[<>&]/g,c=>({"<":"&lt;",">":"&gt;","&":"&amp;"}[c]));
async function api(p,body){const o=body?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}:{};const r=await fetch(p,o);return r.json();}
async function togglePause(){const on=window.__paused;
 if(!confirm(on?"恢复 AI 自动发送？":"急停：AI 将停止发送（仍在监听与审计）？"))return;
 const r=await api("/api/pause",{on:!on});alert(r.detail||"");refresh();}
async function toggleMode(){const m=window.__mode;const to=m==="live"?"shadow":"live";
 if(!confirm("把 AI 模式从 "+m+" 切换为 "+to+" ？\nshadow=只出草稿不发送；live=正式发送"))return;
 const r=await api("/api/mode",{mode:to});alert(r.detail||"");refresh();}
async function cf(id){const el=document.getElementById("t_"+id);const text=el?el.value:null;
 const r=await api("/api/confirm",{id:id,text:text});alert(r.detail||(r.ok?"已执行":"失败"));refresh();}
async function rj(id){if(!confirm("确认驳回工单 "+id+" ?"))return;await api("/api/reject",{id:id});refresh();}
async function rel(uid){if(!confirm("释放会话 uid "+uid+" ？释放后 AI 在该客户后续消息恢复参与"))return;
 const r=await api("/api/release",{uid:uid});alert(r.detail||"");refresh();}
async function unrel(uid){if(!confirm("撤回释放 uid "+uid+" ?"))return;
 const r=await api("/api/unrelease",{uid:uid});alert(r.detail||"");refresh();}
async function adopt(cid){const el=document.getElementById("x_"+cid);const text=el?el.value:null;
 const ce=document.getElementById("y_"+cid),te=document.getElementById("z_"+cid);
 const cate=ce?(ce.value||""):"";const title=te?(te.value||""):"";
 const r=await api("/api/adopt",{id:cid,text:text,cate:cate,title:title});alert(r.detail||"");refresh();}
async function rww(i){const r=(window.__stream||[])[i]||{};const ai=r.reply||"";
 const t=prompt("AI 原话：\n"+ai+"\n\n你改写为（留空或与原话相同则取消）：",ai);
 if(t===null)return;const v=t.trim();if(!v||v===ai.trim())return;
 const q=await api("/api/rewrite",{uid:r.uid||"",ai:ai,text:v});alert(q.detail||"");refresh();}
async function hqclose(uid){if(!confirm("把 uid "+uid+" 标记为已处理并从人工接管队列销账？"))return;
 const r=await api("/api/hq_close",{uid:uid});alert(r.detail||"");refresh();}
async function dropc(cid){if(!confirm("忽略候选 "+cid+" ?"))return;await api("/api/drop",{id:cid});refresh();}

function esc(u){return encodeURIComponent(u);}
function render(d){
 window.__paused=d.paused;window.__mode=d.mode;
 document.getElementById("mode").textContent="mode "+d.mode;
 const p=document.getElementById("pause");p.textContent=d.paused?"已急停":"运行中";p.className="tag "+(d.paused?"off":"on");
 document.getElementById("clock").textContent=d.now;
 const h=d.health||{};
 document.getElementById("idle").textContent=h.last_activity?("最后活动 "+h.last_activity):"今日暂无活动";
 document.getElementById("btnPause").textContent=d.paused?"恢复运行":"急停";
 document.getElementById("btnMode").textContent="切到 "+(d.mode==="live"?"shadow":"live");
 let svc="";for(const k in (h.services||{})){const v=h.services[k];const c=v==="active"?"d-on":(v==="unknown"?"d-un":"d-off");
  svc+='<span class="svc"><i class="dot '+c+'"></i>'+S(k.replace("kefu-","").replace(".service","").replace(".timer","(定)"))+'</span>';}
 document.getElementById("svc").innerHTML=svc+'<span class="svc">游标 '+h.ai_cursor+'</span>';
 const s=d.stat;
 document.getElementById("kpis").innerHTML=
  [["今日AI回复",s.reply],["转人工",s.transfer],["让位静默",s.silence],["发送失败",s.send_fail],
   ["待你处理",d.needs.length],["待确认工单",d.pending_actions.length],["话术候选",(d.candidates||[]).length]]
  .map(x=>'<div class="kpi"><b>'+x[1]+'</b><span>'+x[0]+'</span></div>').join("");

 // 需要你处理
 const n=d.needs||[];document.getElementById("c-need").textContent=n.length;
 document.getElementById("need").innerHTML = n.length? n.map(x=>{
  const cls=x.wait_min>=60?"hot":(x.wait_min>=20?"":"cold");
  const src=x.kind==="queue"?"人工接管队列":(x.kind==="duty"?"督办待接管":"AI 已让位");
  return '<div class="need '+cls+'"><div><b>uid '+S(x.uid)+'</b> · 已等 '+x.wait_min+' 分钟 · '+src+
   (x.tier?' · 已催 '+x.tier+' 档':'')+(x.replies?' · AI 已回 '+x.replies+' 次':'')+'</div>'+
   '<div class="m">'+S(x.reason||"")+'</div>'+
   (x.last?'<div class="m">客户最后一句：'+S(x.last)+'</div>':'')+
   '<div style="margin-top:4px"><button class="btn" onclick="rel(\''+esc(x.uid)+'\')">释放给AI</button>'+
   '<button class="btn ok" onclick="hqclose(\''+esc(x.uid)+'\')">已处理·销账</button>'+
   '<button class="btn" onclick="alert(\'去客服工作台处理：https://m.taojing.xyz/kefukss/kefu/pc\')">去处理</button></div></div>';
 }).join("") : '<div class="empty">没有等待中的会话 👍 AI 自己扛住了，或者今天还没客人来。</div>';

 // 今日会话
 const ss=d.sessions||[];document.getElementById("c-sess").textContent=ss.length;
 document.getElementById("sess").innerHTML = ss.length? ss.map(x=>{
  const pill='<span class="pill p-'+(x.last_action||"ignore")+'">'+S(x.last_action||"-")+'</span>';
  return '<div class="row"><div><b>uid '+S(x.uid)+'</b> '+pill+
   (x.tourist?'<span class="pill p-ignore">游客</span>':'')+
   '<span class="m"> · '+x.turns+' 轮 · '+x.wait_min+' 分钟前</span></div>'+
   '<div>客：'+S(x.last_user||"-")+'</div>'+
   (x.last_reply?'<div class="m">AI：'+S(x.last_reply)+'</div>':'')+
   '<div style="margin-top:3px"><button class="btn" onclick="rel(\''+esc(x.uid)+'\')">释放给AI</button></div></div>';
 }).join("") : '<div class="empty">今天还没有会话记录。</div>';

 // 工单
 const acts=d.pending_actions||[];document.getElementById("c-act").textContent=acts.length;
 document.getElementById("acts").innerHTML = acts.length? acts.map(a=>
  '<div class="act"><div><b>'+S(a.id)+'</b> · uid '+S(a.uid)+' · '+S(a.type)+' · '+S(a.at)+'</div>'+
  '<div class="m">'+S(a.summary)+(a.reason?'｜原因：'+S(a.reason):'')+'</div>'+
  (a.type==="send_msg"?'<textarea id="t_'+S(a.id)+'">'+S((a.payload||{}).text||"")+'</textarea>':'')+
  '<button class="btn ok" onclick="cf(\''+esc(a.id)+'\')">确认执行</button>'+
  '<button class="btn" onclick="rj(\''+esc(a.id)+'\')">驳回</button></div>').join("")
  : '<div class="empty">没有待确认的写操作工单。</div>';

 // 话术候选
 const cd=d.candidates||[];document.getElementById("c-cand").textContent=cd.length;
 document.getElementById("cand").innerHTML = cd.length? cd.map(c=>{
  const cid=S(c.cid||c.id||"");
  const isrw = !!(c.ai_text);
  const head='<div class="m">'+S(c.at||"")+' · uid '+S(c.uid||"")+
   (isrw?'<span class="pill p-reply">真人改写</span>':'')+'</div>';
  const orig=isrw?'<div class="m">AI原稿：'+S(c.ai_text)+'</div>':'';
  return '<div class="row">'+head+orig+
   '<textarea id="x_'+esc(cid)+'">'+S(c.text||"")+'</textarea>'+
   '<div><input id="y_'+esc(cid)+'" placeholder="分类（留空=真人话术）" style="width:47%">'+
   ' <input id="z_'+esc(cid)+'" placeholder="标题（可选）" style="width:47%"></div>'+
   '<div style="margin-top:4px"><button class="btn ok" onclick="adopt(\''+esc(cid)+'\')">按我改的转正</button>'+
   '<button class="btn" onclick="dropc(\''+esc(cid)+'\')">忽略</button></div></div>';
 }).join("")
  : '<div class="empty">暂无候选。kefu_learn 每 15 分钟扫一次真人回复；你在工单里改过的 AI 话术、或在流水里点的「改写这句」，也会自动进这里。</div>';

 // 已释放
 const rl=d.released||{};const rk=Object.keys(rl);document.getElementById("c-rel").textContent=rk.length;
 document.getElementById("rel").innerHTML = rk.length? rk.map(u=>
  '<div class="row"><b>uid '+S(u)+'</b><span class="m"> · 水位 '+S(rl[u].floor_id)+' · '+S(rl[u].at)+'</span>'+
  '<div><button class="btn" onclick="unrel(\''+esc(u)+'\')">撤回释放</button></div></div>').join("")
  : '<div class="empty">没有已释放的会话。</div>';

 // 流水
 const st=window.__stream||[];document.getElementById("c-stream").textContent=st.length;
 document.getElementById("stream").innerHTML = st.length? st.map((r,i)=>
  '<div class="row"><div><span class="pill p-'+(r.action||"ignore")+'">'+S(r.action||"-")+'</span>'+
  (r.sent?'<span class="pill p-reply">已发送</span>':'<span class="pill p-fail">未发送</span>')+
  '<span class="m">'+S(r.at)+' · uid '+S(r.uid)+(r.transfer?' · '+S(r.transfer):'')+'</span></div>'+
  '<div>客：'+S(r.user_msg||"-")+'</div>'+
  (r.reply?'<div class="m">AI：'+S(r.reply)+'</div>':'')+
  (r.skip?'<div class="m">跳过原因：'+S(r.skip)+'</div>':'')+
  (r.reply?'<div style="margin-top:4px"><button class="btn" onclick="rww('+i+')">改写这句</button></div>':'')+
  '</div>').join("")
  : '<div class="empty">今日暂无流水。</div>';
}
async function refresh(){
 try{
  const d=await api("/api/overview");
  const s=await api("/api/stream");
  window.__stream=s.rows||[];
  render(d);
 }catch(e){document.getElementById("idle").textContent="刷新失败："+e;}
}
refresh();setInterval(refresh,20000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _auth_ok(self):
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(h[6:]).decode("utf-8")
        except Exception:
            return False
        u, _, p = raw.partition(":")
        return u == AUTH.get("user") and p == AUTH.get("pass")

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _guard(self):
        if not self._auth_ok():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="kefu"')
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
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if p == "/api/overview":
            return self._send(200, overview())
        if p == "/api/stream":
            return self._send(200, {"rows": stream(80)})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._guard():
            return
        p = self.path.split("?")[0]
        b = self._body()
        aid = str(b.get("id") or "")
        if p == "/api/confirm":
            # 先取 AI 草稿原文，确认后若老板改了 → 存成「真人改写」学习样本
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
            # 老板在面板里改过的，先回写候选正文（这样不依赖 kefu_learn 版本）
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
            # 老板对 AI 已发的某句不满意 → 自己写一句 → 进候选池待转正
            if kr is None:
                return self._send(200, {"ok": False, "detail": "kefu_rewrite 未加载"})
            ok, detail = kr.add(uid=str(b.get("uid") or ""), ai_text=str(b.get("ai") or ""),
                                human_text=str(b.get("text") or ""), src="rewrite")
            return self._send(200, {"ok": ok, "detail": str(detail)})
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
                return self._send(200, {"ok": False, "detail": "队列中没有该会话（可能已被销账）"})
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
    print("kefu_panel v2 on http://%s:%d (user=%s)" % (BIND, PORT, AUTH.get("user")), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
