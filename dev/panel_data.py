# -*- coding: utf-8 -*-
"""panel_data.py — 数据采集 / 统计 / hq 归档 / 客户需求档案 / overview

S2 拆分（2026-10-17）：从 kefu_panel.py 整段搬出，**逻辑一字未改**。
以后要改这块直接改本文件，别再把代码堆回 kefu_panel.py（那边只留 HTTP 层）。
"""
import json
import os
import glob
import datetime
import subprocess
import time
from panel_common import (  # noqa: F401
    AI_AUTO, AI_CFG, AI_LOG, AI_RELEASE,
    AI_SILENCE, AUDIT_DIR, HQ_HIST, HQ_HIST_MAX,
    HUMAN_Q, NEEDS_FILE, PAUSE_FILE, SERVICES,
    ST, ka, kl, kw,
    tsy, _WLOCK,
)
from panel_ops import (wl_status)  # noqa: F401
from panel_mall import (_swap_index, complain_wait)  # noqa: F401
from panel_aftersale import (_acts_with_link, _hanging_scan, open_cplts, sync_get)  # noqa: F401
from panel_cfg import (af_tier_get, ai_auto_get)  # noqa: F401
from panel_shared import (  # noqa: F401
    today_audit, hist_load, hist_closed_uids, needs_load, demands,
    svc_active_map, cached, cache_clear,
)


# ---------------- 数据采集 ----------------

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
    """服务状态字典 {服务名: active/inactive/unknown}。

    实现已收到 panel_shared.svc_active_map（P2-1 去重：原来面板与手机各写一份
    systemctl 循环）。health() 在用本函数——不是死代码。
    """
    return svc_active_map()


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
    lat.sort()
    st["p95_ms"] = lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else 0
    # 按小时分布（0-23 桶），供数据看板画 24 小时趋势
    hourly = [{"h": h, "reply": 0, "transfer": 0, "other": 0} for h in range(24)]
    for r in rows:
        at = str(r.get("at") or "")
        try:
            b = hourly[int(at[11:13])]
        except Exception:
            continue
        a = r.get("action")
        if a == "reply":
            b["reply"] += 1
        elif a == "transfer":
            b["transfer"] += 1
        else:
            b["other"] += 1
    st["hourly"] = hourly
    # 转人工原因分布（取冒号前的主因，避免同因不同表述刷屏）
    rs = {}
    for r in rows:
        if r.get("action") != "transfer":
            continue
        t = r.get("transfer") or {}
        reason = str(t.get("reason") or "") if isinstance(t, dict) else str(t or "")
        for sep in ("：", ":", "｜", "|", "，", ","):
            reason = reason.split(sep)[0]
        reason = (reason.strip() or "未说明")[:20]
        rs[reason] = rs.get(reason, 0) + 1
    st["reasons"] = sorted([{"reason": k, "n": v} for k, v in rs.items()],
                           key=lambda x: -x["n"])[:6]
    st["pending_actions"] = len(ka.pending())
    try:
        st["pending_candidates"] = len(kl.list_pending(200))
    except Exception:
        st["pending_candidates"] = 0
    st["released"] = len(kw.load_json(AI_RELEASE, {}) or {})
    hq = kw.load_json(HUMAN_Q, {}) or {}
    st["human_queue"] = len(hq) if isinstance(hq, dict) else 0
    return st


def hist_save(items):
    kw.save_json(HQ_HIST, items[:HQ_HIST_MAX])


def hist_archive(entry, by="panel"):
    """把一条待办转入历史待办留档。"""
    if not entry:
        return None
    rec = dict(entry)
    rec["uid"] = str(entry.get("uid", "") or "")
    rec["closed_at"] = kw.now_str()
    rec["closed_ts"] = time.time()
    rec["closed_by"] = by
    try:
        rec["waited_min"] = int((time.time() - float(entry.get("ts", time.time()))) // 60)
    except Exception:
        rec["waited_min"] = 0
    rec["superseded"] = False
    # P1-1：load→insert→save 是 read-modify-write，多线程下必须整段锁住
    with _WLOCK:
        items = hist_load()
        items.insert(0, rec)
        hist_save(items)
    return rec


def hist_reopen(uid):
    """该 uid 又被重新开单：历史留档标记为已被取代，待办页重新显示它。"""
    with _WLOCK:
        items = hist_load()
        ch = False
        for r in items:
            if str(r.get("uid", "")) == str(uid) and not r.get("superseded"):
                r["superseded"] = True
                ch = True
        if ch:
            hist_save(items)


# ---------------- 客户需求档案 ----------------

def needs_save(d):
    try:
        tmp = NEEDS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, NEEDS_FILE)
        return True
    except Exception:
        return False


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
    autos = kw.load_json(AI_AUTO, {}) or {}
    if not isinstance(autos, dict):
        autos = {}
    closed = hist_closed_uids()          # 已销账且未重新开单：不占待办页
    _swp = _swap_index()                 # 订单号 -> 已换货记录（防会话/投诉两边重复换）
    for uid, e in (hq if isinstance(hq, dict) else {}).items():
        if uid in closed:
            continue
        mins = int((now - float(e.get("ts", now))) // 60)
        # 售后联动：按**订单**找相关投诉（同订单排前，同客户其它订单标 same_order=False）
        _sn, _oid = (tsy.order_of_need(e) if tsy is not None else ("", 0))
        _cl = (tsy.complains_for_need(uid, _sn, _oid) if tsy is not None else [])
        _au = autos.get(uid) if isinstance(autos.get(uid), dict) else None
        needs.append({"kind": "queue", "uid": uid, "wait_min": mins,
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
                      "escalate_level": int(e.get("escalate_level") or 0),
                      # AI 自动接管标记：转人工无人接手 / 人工空闲太久 -> AI 已接回会话。
                      # 条目不消失（待办仍要人工看），只是标出"这会儿是 AI 在回"。
                      "auto": ({"kind": _au.get("kind", ""), "at": _au.get("at", ""),
                                "note": _au.get("note", ""),
                                "min": int((now - float(_au.get("ts", now))) // 60)}
                               if _au else None),
                      # 售后分析卡（ai/aftersale.py 产出）：待办页直接渲染成决策包，
                      # 人工先看结论再看客户原话；没有 card 的老条目照旧
                      "card": e.get("card") if isinstance(e.get("card"), dict) else None,
                      # 售后联动：同订单的商城投诉（同客户其它订单的投诉标 same_order=False）
                      "ordersn": _sn, "cplt": _cl, "swap_done": _swp.get(_sn)})
        seen.add(uid)
    for uid, ent in (sil if isinstance(sil, dict) else {}).items():
        if uid in seen or uid in closed:
            continue
        mins = int((now - float(ent.get("ts", now))) // 60)
        needs.append({"kind": "silence", "uid": uid, "wait_min": mins,
                      "reason": ent.get("reason", ""), "last": "", "at": ent.get("at", ""),
                      "tier": 0, "replies": 0, "closable": True, "ordersn": "",
                      "cplt": (tsy.complains_for_need(uid, "", 0) if tsy is not None else [])})
        seen.add(uid)
    for it in (todo.get("items", []) if isinstance(todo, dict) else []):
        u = str(it.get("uid", ""))
        if u in seen or u in closed:
            continue
        # duty_todo 条目字段名是 waited_min（生产者 kefu_duty.py:243 写入），旧数据可能是
        # wait_min。两个键都要认，写法与手机端 kefu_mobile.py:222-223 保持一致 ——
        # 只改一端会让面板与手机对同一条督办显示不同的等待时长。
        wm = it.get("waited_min", it.get("wait_min", 0)) or 0
        needs.append({"kind": "duty", "uid": u, "wait_min": int(wm),
                      "reason": it.get("reason", ""), "last": it.get("user_msg", ""),
                      "at": it.get("at", ""), "tier": 0, "replies": 0, "closable": True,
                      "ordersn": "",
                      "cplt": (tsy.complains_for_need(u, "", 0) if tsy is not None else [])})
    needs.sort(key=lambda x: -x["wait_min"])
    # ---- A 方案（2026-10-18）：给今日会话附「已销账 / 正在待办」标记 ----
    # 前端标签按真实状态走，不再靠猜：
    #  · 已销账的人不再亮红色「转人工」（看着像漏单，实际是按设计不占待办）；
    #  · 同时在待办里的人加 pill，一键跳待办页签（消除两处来回找）。
    _need_uids = set(str(n.get("uid")) for n in needs)
    _need_wait = dict((str(n.get("uid")), int(n.get("wait_min") or 0)) for n in needs)
    for _s in sess:
        _u = str(_s.get("uid"))
        _s["closed"] = 1 if _u in closed else 0
        _s["in_need"] = 1 if _u in _need_uids else 0
        _s["need_wait"] = _need_wait.get(_u, 0)
    # P2-1（2026-10-18）：低频数据按 TTL 缓存。面板 15 秒一轮全量重算，
    # 其中 systemctl×6 / 商城库 7 天扫描 / 投诉计数 / 换货台账 / 工单与统计
    # 根本不用那么勤——缓存后单面板一天少跑约 3 万次子进程。
    # ⚠️ sessions / needs / released / demands 是核心工作数据，**不缓存**（它们只是读文件，本来就快）。
    # ⚠️ 资金动作（补单/换货确认）不走 overview，所以这里的缓存不影响任何写路径的实时性。
    return {
        "now": kw.now_str(),
        "mode": (kw.load_json(AI_CFG, {}) or {}).get("mode", "?"),
        "paused": os.path.exists(PAUSE_FILE),
        "sessions": sess,
        "needs": needs,
        "demands": demands(),
        "released": rel if isinstance(rel, dict) else {},
        "candidates": cands,
        "pending_actions": cached("pending_actions", 20,
                                  lambda: _acts_with_link(ka.pending())),
        # 疑似悬空款巡检 —— 2026-10-26 老板决定**停用**：
        # 实测扫描口径是「status=-1 且 pay_time=0」= 下单后没付款就关单的普通流失单，
        # 14 条命中里扣款流水全是 0，没有一条是真的"付了钱没发货"；
        # 而最终能不能补单仍要人工核对微信到账，清单反而增加核对负担。
        # 需要核对某笔时改为**客户来问就当场查**（AI 用 get_order_detail + 支付流水比对），
        # 不再全量预扫。这里固定返回空，页面与接口保留（以后要恢复改回 cached(...) 即可）。
        "hanging": [],
        "weilan": cached("weilan", 60, wl_status),
        "health": cached("health", 30, health),
        "stats": cached("stats", 30, stats),
        "complain_wait": cached("complain_wait", 30, complain_wait),
        # 工作台「投诉」tab：未结投诉直接在工作台一屏处理，不用再跳独立投诉页
        "open_cplts": cached("open_cplts", 20, open_cplts),
        "af_tier": cached("af_tier", 30, af_tier_get),
        "ai_auto": cached("ai_auto", 30, ai_auto_get),
        "sync": cached("sync", 30, sync_get),
    }


def stream(n=80, days=3, from_s="", to_s="", cursor=0):
    """Query AI audit stream. Returns dict (paged/compatible)."""
    try:
        from panel_monitor import query_stream
        paged = query_stream(days=days, from_s=from_s, to_s=to_s, limit=n, cursor=cursor)
    except Exception:
        import glob
        rows = []
        try:
            files = sorted(glob.glob(os.path.join(AUDIT_DIR, "ai_*.jsonl")))
            for fp in files[-max(1, int(days or 1)):]:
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
                    continue
        except Exception:
            rows = []
        rows = rows[-600:]
        paged = {"rows": [{
            "at": r.get("at", ""), "uid": str(r.get("uid") or ""),
            "user_msg": (r.get("user_msg") or "")[:200],
            "reply": (r.get("reply") or "")[:300],
            "action": r.get("action", ""), "sent": r.get("sent"),
            "tools": r.get("tools") or [], "latency_ms": r.get("latency_ms", 0),
            "skip": r.get("skip", ""), "transfer": (r.get("transfer") or {}).get("reason", ""),
        } for r in rows[::-1][:max(1, int(n or 80))]], "total": len(rows), "limit": n, "cursor": 0, "next_cursor": None,
            "days": max(1, int(days or 3)), "from": from_s or "", "to": to_s or ""}
    return paged
