# -*- coding: utf-8 -*-
"""售后单据对齐 —— 把「会话待办 / 商城投诉 / 待确认工单」三套单据按 order_id + uid 串起来。

三套单据现状（原本互不通信）：
  1. 会话待办    state/human_queue.json      键=uid（AI 转人工 / 工单产生的待办）
  2. 商城投诉    xinmeng_complain            uid + ordersn + **order_id**（status 1/2 未结）
  3. 待确认工单  state/ai_action_queue.json  uid（AI 提交的写操作，等人工确认）

关联键：order_id 为主（投诉表 / 订单表 / 卡密表三方都有，线上实测 433/433 全有值且与
join 结果一致），uid + ordersn 为辅。

三种不对齐场景（2026-10-16 用户提出）：
  ① 投诉有 / 会话无 —— 客户直接去商城投诉，没进客服会话：标记 + 一键建跟进待办
  ② 会话有 / 无投诉 —— 会话里提了售后但客户没走商城流程：按需引导发起投诉
  ③ 两边都有      —— 人工处理完要双向消账，避免一边销了另一边还挂着

消账三档（面板可切，默认 semi）：
  manual 只标记，不做任何联动
  semi   投诉回复成「处理完成(3)/终止售后(4)」→ 自动销账同 uid 会话待办；反向只提示
  full   在 semi 基础上，销账待办时自动把同 uid 未结投诉置为「处理完成」（用可配话术）

本模块只写会话待办，**不直接写商城投诉**（投诉回复必须走面板 complain_reply，
因为它要走商城后台官方接口 /airuan/complain/dual）。
"""
import json
import os
import subprocess
import time
import datetime

MYCNF = "/root/kefu_ops/.my.cnf"
DB = "monkm"
ST = "/root/kefu_ops/state"
HUMAN_Q = os.path.join(ST, "human_queue.json")
HQ_HIST = os.path.join(ST, "hq_history.json")
ACTION_Q = os.path.join(ST, "ai_action_queue.json")
AI_CFG = "/root/kefu_ops/ai/config.json"

HQ_HIST_MAX = 300
CPLT_OPEN = (1, 2)                      # 1=等待处理 2=正在处理
CPLT_ST = {1: "等待处理", 2: "正在处理", 3: "处理完成", 4: "终止售后"}
SYNC_MODES = ("manual", "semi", "full")
SYNC_DEFAULT = "semi"
SYNC_AUTO_REPLY_DEFAULT = "您好，您反馈的问题已处理完成，如还有疑问欢迎随时联系我们。"
MODE_CN = {"manual": "只标记不联动", "semi": "半自动（投诉结单→销账待办）",
           "full": "全自动（双向联动）"}


def _now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _q(sql, timeout=25):
    cmd = ["/usr/bin/mysql", "--defaults-file=" + MYCNF, DB, "--batch", "--raw", "-N", "-e", sql]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("db error: " + p.stderr.decode("utf-8", "ignore").strip()[:200])
    rows = []
    for line in p.stdout.decode("utf-8", "ignore").split("\n"):
        if line.strip() == "":
            continue
        rows.append(line.split("\t"))
    return rows


def _esc(s):
    return str(s).replace("\\", "\\\\").replace("'", "\\'")


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except Exception:
        return default


def _save_json(path, d):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------- 模式（写 ai/config.json，kefu_ai 与主循环同源） ----------------

def _cfg():
    return _load_json(AI_CFG, {})


def mode():
    m = str(_cfg().get("af_sync_mode") or "").strip().lower()
    return m if m in SYNC_MODES else SYNC_DEFAULT


def auto_reply():
    t = str(_cfg().get("af_sync_auto_reply") or "").strip()
    return t or SYNC_AUTO_REPLY_DEFAULT


def set_mode(m=None, reply=None):
    """只改 af_sync_mode / af_sync_auto_reply 两个键，其余原样保留。"""
    cfg = _cfg()
    if not cfg:
        return False, "读配置失败：ai/config.json 读不到或不是合法 JSON"
    ch = []
    if m is not None:
        mm = str(m or "").strip().lower()
        if mm not in SYNC_MODES:
            return False, "未知档位：%s" % mm[:20]
        cfg["af_sync_mode"] = mm
        ch.append("对齐方式 → %s" % MODE_CN[mm])
    if reply is not None:
        t = str(reply or "").strip()
        if len(t) > 500:
            return False, "自动回复话术太长（上限 500 字）"
        cfg["af_sync_auto_reply"] = t
        ch.append("自动结单话术已更新" if t else "自动结单话术已恢复默认")
    if not ch:
        return False, "没有要改的内容"
    bak = AI_CFG + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        import shutil
        shutil.copy2(AI_CFG, bak)
    except Exception:
        pass
    try:
        with open(AI_CFG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写配置失败：%s" % str(e)[:120]
    return True, "；".join(ch)


def sync_get():
    return {"mode": mode(), "modes": [{"id": m, "name": MODE_CN[m]} for m in SYNC_MODES],
            "auto_reply": auto_reply(), "default_reply": SYNC_AUTO_REPLY_DEFAULT}


# ---------------- 查询：投诉 / 待办 / 工单 ----------------

def _cplt_row(r):
    try:
        cid = int(r[0])
    except Exception:
        cid = 0
    try:
        uid = int(r[1])
    except Exception:
        uid = 0
    try:
        oid = int(r[3])
    except Exception:
        oid = 0
    try:
        st = int(r[6])
    except Exception:
        st = 0
    try:
        ct = int(r[7])
    except Exception:
        ct = 0
    return {"id": cid, "uid": uid, "ordersn": (r[2] or ""), "order_id": oid,
            "goods_name": (r[4] or "")[:60], "subject": (r[5] or "")[:60],
            "status": st, "st_cn": CPLT_ST.get(st, "状态%s" % st),
            "create_time": ct,
            "at": datetime.datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M") if ct > 0 else ""}


def complains_of(uid=None, ordersn="", order_id=0, open_only=True, limit=10):
    """按 uid / ordersn / order_id 任一命中查投诉。open_only=True 只返回未结（1/2）。"""
    cond = []
    try:
        u = int(uid or 0)
    except Exception:
        u = 0
    if u > 0:
        cond.append("uid=%d" % u)
    sn = str(ordersn or "").strip()
    if len(sn) >= 8:
        cond.append("ordersn='%s'" % _esc(sn))
    try:
        oid = int(order_id or 0)
    except Exception:
        oid = 0
    if oid > 0:
        cond.append("order_id=%d" % oid)
    if not cond:
        return []
    w = ["delete_time=0", "(" + " or ".join(cond) + ")"]
    if open_only:
        w.append("status in (1,2)")
    try:
        rows = _q("select id,uid,ordersn,order_id,goods_name,subject,status,create_time "
                  "from xinmeng_complain where %s order by id desc limit %d"
                  % (" and ".join(w), max(1, min(int(limit or 10), 50))))
    except Exception:
        return []
    return [_cplt_row(r) for r in rows]


def need_of(uid):
    d = _load_json(HUMAN_Q, {})
    if not isinstance(d, dict):
        return None
    e = d.get(str(uid))
    return e if isinstance(e, dict) else None


def actions_of(uid, pending_only=True):
    d = _load_json(ACTION_Q, {})
    items = d.get("items", []) if isinstance(d, dict) else []
    out = []
    for it in items:
        if str(it.get("uid", "")) != str(uid):
            continue
        if pending_only and str(it.get("status", "")) != "pending":
            continue
        out.append({"id": it.get("id"), "type": it.get("type"),
                    "summary": (it.get("summary") or "")[:160], "status": it.get("status")})
    return out[-10:]


def pair(uid, ordersn="", order_id=0):
    """三套单据的对齐视图。state: both / only_cplt / only_need / none。"""
    cs = complains_of(uid=uid, ordersn=ordersn, order_id=order_id)
    nd = need_of(uid)
    ac = actions_of(uid)
    if cs and nd:
        stt = "both"
    elif cs:
        stt = "only_cplt"
    elif nd or ac:
        stt = "only_need"
    else:
        stt = "none"
    return {"uid": str(uid or ""), "ordersn": str(ordersn or ""), "order_id": int(order_id or 0),
            "complains": cs, "need": nd, "actions": ac, "state": stt}


def unaligned(limit=60):
    """未对齐统计：only_cplt（有投诉无待办）/ only_need（有待办无投诉）/ both。"""
    out = {"only_cplt": [], "only_need": [], "both": [], "counts": {}}
    try:
        rows = _q("select id,uid,ordersn,order_id,goods_name,subject,status,create_time "
                  "from xinmeng_complain where delete_time=0 and status in (1,2) "
                  "order by id desc limit %d" % max(1, min(int(limit or 60), 200)))
    except Exception:
        rows = []
    cs = [_cplt_row(r) for r in rows]
    hq = _load_json(HUMAN_Q, {})
    hq = hq if isinstance(hq, dict) else {}
    cplt_uids = set()
    for c in cs:
        cplt_uids.add(str(c.get("uid") or ""))
    for c in cs:
        u = str(c.get("uid") or "")
        if not u or u == "0":
            continue                      # 没有 uid 的投诉没法跟会话对齐，直接跳过
        e = hq.get(u)
        rec = {"uid": u, "ordersn": c.get("ordersn", ""), "order_id": c.get("order_id", 0),
               "complain_id": c.get("id"), "subject": c.get("subject", ""),
               "goods_name": c.get("goods_name", ""), "status": c.get("status"),
               "st_cn": c.get("st_cn", ""), "at": c.get("at", "")}
        if isinstance(e, dict):
            try:
                rec["wait_min"] = int((time.time() - float(e.get("ts", time.time()))) // 60)
            except Exception:
                rec["wait_min"] = 0
            rec["need_reason"] = (e.get("reason") or "")[:80]
            out["both"].append(rec)
        else:
            out["only_cplt"].append(rec)
    for u, e in hq.items():
        if str(u) in cplt_uids:
            continue
        try:
            wm = int((time.time() - float(e.get("ts", time.time()))) // 60)
        except Exception:
            wm = 0
        out["only_need"].append({"uid": str(u), "wait_min": wm,
                                 "kind": e.get("kind", ""),
                                 "reason": (e.get("reason") or "")[:80],
                                 "last": (e.get("last_msg") or "")[:80]})
    out["only_need"].sort(key=lambda x: -int(x.get("wait_min") or 0))
    out["counts"] = {"only_cplt": len(out["only_cplt"]), "only_need": len(out["only_need"]),
                     "both": len(out["both"])}
    return out


# ---------------- 写：建待办 / 销账 ----------------

def mk_need(uid, complain_id=0, subject="", ordersn="", order_id=0):
    """场景①：投诉有、会话无 → 一键把这条投诉拉进值守台待办（人工决定是否跟进）。"""
    u = str(uid or "").strip()
    if not u or u == "0":
        return False, "uid 不合法"
    d = _load_json(HUMAN_Q, {})
    if not isinstance(d, dict):
        d = {}
    now = time.time()
    e = d.get(u)
    reason = ("投诉 #%s %s" % (complain_id, (subject or "")[:40])).strip()
    if isinstance(e, dict):
        e["cplt_id"] = int(complain_id or 0)
        if ordersn:
            e["ordersn"] = str(ordersn)
        if order_id:
            e["order_id"] = int(order_id)
        e["seen_ts"] = now
        e["state"] = "open"
        _save_json(HUMAN_Q, d)
        return True, "uid %s 已有待办，已补上投诉 #%s 关联" % (u, complain_id)
    d[u] = {"uid": u, "kind": "complain", "reason": reason[:80],
            "first_msg": (subject or "")[:120], "last_msg": (subject or "")[:120],
            "msg_id": 0, "ts": now, "seen_ts": now, "at": _now_str(), "tier": 0,
            "last_push_ts": 0, "last_reply_ts": 0, "replies": 0, "state": "open",
            "media": "", "vision": "", "cplt_id": int(complain_id or 0),
            "ordersn": str(ordersn or ""), "order_id": int(order_id or 0)}
    _save_json(HUMAN_Q, d)
    return True, "已为 uid %s 建立跟进待办（投诉 #%s）" % (u, complain_id)


def _archive(entry, by):
    """待办销账留档（与 kefu_ai.hist_archive 同结构，superseded 机制一致）。"""
    items = _load_json(HQ_HIST, [])
    if not isinstance(items, list):
        items = []
    rec = dict(entry or {})
    rec["uid"] = str((entry or {}).get("uid", "") or "")
    rec["closed_at"] = _now_str()
    rec["closed_ts"] = time.time()
    rec["closed_by"] = by
    try:
        rec["waited_min"] = int((time.time() - float((entry or {}).get("ts", time.time()))) // 60)
    except Exception:
        rec["waited_min"] = 0
    rec["superseded"] = False
    items.insert(0, rec)
    _save_json(HQ_HIST, items[:HQ_HIST_MAX])


def close_need(uid, by="cplt-sync"):
    """销账一条会话待办。优先复用 kefu_ai.hq_close（单一实现），失败才本地兜底。"""
    u = str(uid or "")
    if not u:
        return False, "uid 为空"
    try:
        import kefu_ai
        gone = kefu_ai.hq_close(u, by=by)
        if gone:
            return True, "已销账 uid %s" % u
    except Exception:
        pass
    d = _load_json(HUMAN_Q, {})
    if not isinstance(d, dict) or u not in d:
        return False, "uid %s 当前没有待办" % u
    e = d.pop(u)
    _save_json(HUMAN_Q, d)
    _archive(e, by)
    return True, "已销账 uid %s" % u


def close_need_for_complain(cid, uid=0, status=0, by="cplt-sync"):
    """semi/full 档：投诉结单（处理完成 3 / 终止售后 4）→ 销账同 uid 会话待办。"""
    if mode() == "manual":
        return {"done": False, "detail": "当前为「只标记」档，不做联动销账", "skipped": True}
    try:
        st = int(status or 0)
    except Exception:
        st = 0
    if st not in (3, 4):
        return {"done": False, "detail": "投诉状态 %s 不是结单态，不联动" % st, "skipped": True}
    u = str(uid or "").strip()
    if not u or u == "0":
        try:
            rows = _q("select uid from xinmeng_complain where id=%d" % int(cid))
            u = str((rows[0][0] if rows else "") or "").strip()
        except Exception:
            u = ""
    if not u or u == "0":
        return {"done": False, "detail": "投诉 #%s 取不到 uid，跳过联动" % cid, "skipped": True}
    if not need_of(u):
        return {"done": False, "detail": "uid %s 没有待办，无需联动" % u, "skipped": True}
    ok, detail = close_need(u, by=by)
    return {"done": bool(ok), "detail": detail, "uid": u, "skipped": False}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", action="store_true", help="查看当前对齐档位")
    ap.add_argument("--set", dest="set_mode", default=None, help="设置档位 manual/semi/full")
    ap.add_argument("--reply", default=None, help="设置 full 档自动结单话术")
    ap.add_argument("--pair", default=None, help="查看某 uid 的三单对齐视图")
    ap.add_argument("--unaligned", action="store_true", help="列出未对齐单据")
    a = ap.parse_args()
    if a.set_mode or a.reply is not None:
        ok, d = set_mode(a.set_mode, a.reply)
        print(("OK " if ok else "FAIL ") + d)
    if a.mode:
        print(json.dumps(sync_get(), ensure_ascii=False, indent=2))
    if a.pair:
        print(json.dumps(pair(a.pair), ensure_ascii=False, indent=2))
    if a.unaligned:
        print(json.dumps(unaligned(), ensure_ascii=False, indent=2))
