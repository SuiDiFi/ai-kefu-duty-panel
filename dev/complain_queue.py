# -*- coding: utf-8 -*-
"""complain_queue.py — 投诉待办投影（PR-A / T-20270109 P0-1）

背景：
  * 商城投诉表 xinmeng_complain 仍是投诉状态唯一真相；本模块只读查库，
    把执行元数据（认领/进度/风险/SLA/兜底计数）落到本机
    state/complain_queue.json，不写商城库、不写 human_queue.json。
  * 每个投诉一个工作项，ticket_id = "cplt:<id>"。
  * 存量防轰炸：首次同步时所有未结投诉标 backlog=true，只留 1 条汇总摘要
    （backlog_summary()，由 PR-B 推送）；之后新建的投诉才进实时提醒/升级。
  * SLA 阈值复用 queue_sla.py（普通 10m/15m/30m/2h/6h，资金 5m/10m/30m/2h/24h）：
      - status=1 等待处理        → 首响/认领 SLA，从 create_time 起算
      - status=2 末条为客户追问  → 首响/认领 SLA，从该条客户消息时间起算
      - status=2 末条为客服回复  → 挂起跟进：普通 24h / 资金 4h 提醒一次
  * 不自动结单、不自动回复、不解除 AI 让位。

并发：本模块会被面板进程与 kefu_duty.py 同时调用，使用模块 RLock + 文件锁
（fcntl，若有）保护读改写；JSON 原子替换。
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import tempfile
import threading
import time

import kefu_watch as kw  # noqa: E402
try:
    import queue_sla
except Exception:  # pragma: no cover - queue_sla 随仓库同步，缺失时退化为无 SLA
    queue_sla = None
try:
    import hq_mask
except Exception:  # pragma: no cover
    hq_mask = None
try:
    import fcntl
except Exception:  # Windows / 本地单测
    fcntl = None

ST = os.environ.get("KF_CPLT_STATE_DIR") or getattr(kw, "ST_DIR", "/root/kefu_ops/state")
CPLT_Q = os.path.join(ST, "complain_queue.json")
CPLT_AUDIT = os.path.join(ST, "complain_audit.jsonl")
LOCK_FILE = CPLT_Q + ".lock"

_WLOCK = threading.RLock()
ADMIN_ACTORS = {"panel", "admin", "owner", "店主", "管理员"}
VALID_RISKS = ("normal", "money", "privacy", "abuse", "unknown")
AGENT_ACTOR = "客服售后"

# 资金/争议关键词初判（只匹配主题 + 客户消息；不匹配客服模板“不支持退换”）
MONEY_SUBJECT_RE = re.compile(r"退款|退货|退费|未到账|重复扣|扣款|差价|补差|赔偿")
MONEY_CUSTOMER_RE = re.compile(r"退款|退货|退费|未到账|重复扣|扣款|差价|补差|赔偿|少发|漏发|发错")

SYNC_DEFAULT_INTERVAL = 30  # 面板懒同步最小间隔（秒）
CPLT_COLS = ("id,uid,goods_name,goods_id,subject,ordersn,order_id,status,"
             "create_time,update_time,reply_time,delete_time,content")


# ---------------------------------------------------------------- 基础工具

def _now_ts(now=None):
    return float(now if now is not None else time.time())


def _now_str(now=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_now_ts(now)))


def _fmt_ts(ts):
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return ""


def _parse_ts(value):
    if value is None or value == "":
        return 0.0
    try:
        v = float(value)
        if v > 1e12:  # 毫秒
            v = v / 1000.0
        return v if v > 0 else 0.0
    except Exception:
        pass
    if queue_sla is not None:
        return float(queue_sla.parse_ts(value) or 0.0)
    return 0.0


def _item_key(cplt_id):
    return "cplt:%d" % int(cplt_id)


def _cid_of(value):
    """接受 5237 / '5237' / 'cplt:5237'。失败返回 0。"""
    s = str(value or "").strip()
    if s.startswith("cplt:"):
        s = s[5:]
    try:
        n = int(s)
        return n if n > 0 else 0
    except Exception:
        return 0


def _mask(value, keep=0):
    s = str(value or "")
    if not s:
        return ""
    if hq_mask is not None:
        try:
            return hq_mask.mask_text(s, keep)
        except Exception:
            pass
    return s


def _int(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def _clip_masked(value, n=120):
    """PR-C：脱敏后截断（只存/只回脱敏文本，不留原文）。"""
    s = _mask(value)
    return s[:n] if len(s) > n else s


@contextlib.contextmanager
def _locked():
    """模块 RLock + 跨进程文件锁（best effort）。"""
    with _WLOCK:
        os.makedirs(ST, exist_ok=True)
        fh = None
        try:
            fh = open(LOCK_FILE, "a+")
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except Exception:
            fh = None
        try:
            yield
        finally:
            if fh is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass


def _atomic_save(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cpltq_", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def _append_audit(events):
    if not events:
        return
    if not isinstance(events, list):
        events = [events]
    try:
        os.makedirs(os.path.dirname(CPLT_AUDIT) or ".", exist_ok=True)
        with open(CPLT_AUDIT, "a", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        pass


# ---------------------------------------------------------------- 投影结构

def _empty_item(now=None):
    return {
        "ticket_id": "", "cplt_id": 0, "uid": "", "ordersn": "", "order_id": 0,
        "goods_name": "", "subject": "",
        "mall_status": 0, "create_ts": 0, "update_ts": 0, "reply_ts": 0,
        "status": "unclaimed", "assignee": "", "claimed_at": "",
        "owner_role": AGENT_ACTOR,
        "risk": "normal", "risk_manual": False, "needs_owner_decision": False,
        "owner_summary": "", "note": "", "lock_ver": 0, "last_actor": "",
        "backlog": False,
        "sla_mode": "first_reply", "sla_class": "normal", "clock_ts": 0,
        "first_due_at": "", "claim_due_at": "", "escalate_at": "",
        "escalate_level": 0, "stale_due_at": "",
        "first_reply_ts": 0, "last_customer_ts": 0, "last_kefu_ts": 0,
        "last_msg_from": "", "other_replied": False,
        "notified_levels": [], "push_fail": 0, "push_state": {},
        "soothe_count": 0, "last_soothe_ts": 0, "last_soothe_msg_id": 0,
        "group_key": "", "linked_session_uid": "",
        "closed_at": "", "closed_by": "", "close_reason": "",
        "created_at": "", "updated_at": "",
    }


def _norm_item(raw, now=None):
    it = _empty_item(now)
    if isinstance(raw, dict):
        for k, v in raw.items():
            it[k] = v
    it["cplt_id"] = _int(it.get("cplt_id") or _cid_of(it.get("ticket_id")))
    it["ticket_id"] = _item_key(it["cplt_id"]) if it["cplt_id"] else str(it.get("ticket_id") or "")
    it["uid"] = str(it.get("uid") or "")
    it["ordersn"] = str(it.get("ordersn") or "")
    it["order_id"] = _int(it.get("order_id") or 0)
    it["goods_name"] = str(it.get("goods_name") or "")
    it["subject"] = str(it.get("subject") or "")
    for k in ("mall_status", "create_ts", "update_ts", "reply_ts", "clock_ts",
              "escalate_level", "first_reply_ts", "last_customer_ts", "last_kefu_ts",
              "push_fail", "soothe_count", "last_soothe_ts", "last_soothe_msg_id"):
        it[k] = _int(it.get(k) or 0)
    it["lock_ver"] = max(0, _int(it.get("lock_ver") or 0))
    it["status"] = str(it.get("status") or "unclaimed")
    if it["status"] not in ("unclaimed", "claimed", "waiting_owner", "closed"):
        it["status"] = "unclaimed"
    it["risk"] = str(it.get("risk") or "normal").strip().lower()
    if it["risk"] not in VALID_RISKS:
        it["risk"] = "normal"
    it["risk_manual"] = bool(it.get("risk_manual"))
    it["needs_owner_decision"] = bool(it.get("needs_owner_decision"))
    it["backlog"] = bool(it.get("backlog"))
    it["other_replied"] = bool(it.get("other_replied"))
    if it["sla_mode"] not in ("first_reply", "customer_followup", "suspended"):
        it["sla_mode"] = "first_reply"
    if it["sla_class"] not in ("normal", "money"):
        it["sla_class"] = "normal"
    nl = it.get("notified_levels")
    it["notified_levels"] = list(nl) if isinstance(nl, (list, tuple)) else []
    pst = it.get("push_state")
    it["push_state"] = dict(pst) if isinstance(pst, dict) else {}
    for k in ("owner_summary", "note", "close_reason", "assignee", "claimed_at",
              "closed_at", "closed_by", "created_at", "updated_at", "last_actor",
              "owner_role", "group_key", "linked_session_uid",
              "first_due_at", "claim_due_at", "escalate_at", "stale_due_at",
              "last_msg_from"):
        it[k] = str(it.get(k) or "")
    if not it["owner_role"]:
        it["owner_role"] = AGENT_ACTOR
    return it


def _load_raw():
    try:
        with open(CPLT_Q, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {"_meta": {}, "items": {}}
    if isinstance(d, dict) and isinstance(d.get("items"), dict):
        meta = d.get("_meta") if isinstance(d.get("_meta"), dict) else {}
        items = {}
        for k, v in d["items"].items():
            if not isinstance(v, dict):
                continue
            it = _norm_item(v)
            if it["cplt_id"]:
                items[_item_key(it["cplt_id"])] = it
        return {"_meta": meta, "items": items}
    if isinstance(d, dict):
        # 兼容早期扁平结构（key = cplt:<id>）
        items = {}
        for k, v in d.items():
            if not isinstance(v, dict):
                continue
            it = _norm_item(v)
            if not it["cplt_id"]:
                cid = _cid_of(v.get("ticket_id") or k)
                if cid:
                    it["cplt_id"] = cid
                    it["ticket_id"] = _item_key(cid)
            if it["cplt_id"]:
                items[_item_key(it["cplt_id"])] = it
        return {"_meta": {}, "items": items}
    return {"_meta": {}, "items": {}}


def _public_item(it, now=None):
    """面板/接口返回单条：含计算出的逾期标记。"""
    it = _norm_item(it, now)
    now = _now_ts(now)
    out = dict(it)
    first_ts = _parse_ts(it.get("first_due_at"))
    claim_ts = _parse_ts(it.get("claim_due_at"))
    stale_ts = _parse_ts(it.get("stale_due_at"))
    is_open = it["status"] != "closed"
    reply_owed = it["sla_mode"] in ("first_reply", "customer_followup")
    out["unclaimed"] = bool(is_open and it["status"] == "unclaimed")
    out["overdue_first"] = bool(is_open and reply_owed and first_ts > 0 and now > first_ts)
    out["overdue_first_min"] = max(0, int((now - first_ts) // 60)) if out["overdue_first"] else 0
    out["overdue_claim"] = bool(is_open and it["status"] == "unclaimed" and reply_owed
                                and claim_ts > 0 and now > claim_ts)
    out["overdue_claim_min"] = max(0, int((now - claim_ts) // 60)) if out["overdue_claim"] else 0
    out["stale_overdue"] = bool(is_open and it["sla_mode"] == "suspended"
                                and stale_ts > 0 and now > stale_ts)
    out["stale_overdue_min"] = max(0, int((now - stale_ts) // 60)) if out["stale_overdue"] else 0
    out["first_due_ts"] = int(first_ts) if first_ts else 0
    out["claim_due_ts"] = int(claim_ts) if claim_ts else 0
    out["stale_due_ts"] = int(stale_ts) if stale_ts else 0
    out["first_reply_at"] = _fmt_ts(it.get("first_reply_ts"))
    out["last_customer_at"] = _fmt_ts(it.get("last_customer_ts"))
    out["last_kefu_at"] = _fmt_ts(it.get("last_kefu_ts"))
    out["overdue"] = bool(out["overdue_first"] or out["overdue_claim"] or out["stale_overdue"])
    # 实时档位（同步间隔内也不滞后）
    lvl = 0
    if is_open and reply_owed and it.get("clock_ts") and queue_sla is not None:
        try:
            lvl = int(queue_sla.escalation_level(
                {"ts": float(it["clock_ts"]),
                 "risk": "money" if it["sla_class"] == "money" else "normal"}, now) or 0)
        except Exception:
            lvl = int(it.get("escalate_level") or 0)
    elif is_open:
        lvl = int(it.get("escalate_level") or 0)
    out["level_now"] = lvl
    # PR-B：推送回执——失败重试用尽标红（push_failed），重试中标黄（push_retrying）
    pst = out.get("push_state") if isinstance(out.get("push_state"), dict) else {}
    pf, pr = [], []
    for k in sorted(pst):
        v = pst.get(k)
        if not isinstance(v, dict):
            continue
        if v.get("st") == "failed":
            pf.append(k)
        elif v.get("st") == "retry":
            pr.append(k)
    out["push_failed"] = pf
    out["push_retrying"] = pr
    out["push_fail"] = len(pf)
    return out


def agent_item(it, now=None):
    """PR-C：给客服售后 BOT 的投诉待办脱敏白名单视图（不含原文/订单号/客户 uid 原值）。"""
    pub = _public_item(it, now)
    now = _now_ts(now)
    cid = _int(pub.get("cplt_id") or 0)
    try:
        wait_min = max(0, int((now - float(pub.get("create_ts") or now)) // 60))
    except Exception:
        wait_min = 0
    try:
        lvl = int(pub.get("level_now") or 0)
    except Exception:
        lvl = 0
    return {
        "ticket_type": "complain",
        "ticket_id": str(pub.get("ticket_id") or _item_key(cid)),
        "cplt_id": cid,
        "uid": "",
        "owner_role": "客服售后",
        "status": str(pub.get("status") or ""),
        "assignee": str(pub.get("assignee") or ""),
        "sla_class": str(pub.get("sla_class") or ""),
        "risk": str(pub.get("risk") or "normal"),
        "needs_owner_decision": bool(pub.get("needs_owner_decision")),
        "backlog": bool(pub.get("backlog")),
        "subject_masked": _clip_masked(pub.get("subject") or "", 80),
        "goods_name_masked": _clip_masked(pub.get("goods_name") or "", 60),
        "last_msg_masked": _clip_masked(pub.get("last_msg_masked") or "", 120),
        "owner_summary_masked": _clip_masked(pub.get("owner_summary") or "", 120),
        "note_masked": _clip_masked(pub.get("note") or "", 120),
        "wait_min": wait_min,
        "created_at": str(pub.get("created_at") or ""),
        "updated_at": str(pub.get("updated_at") or ""),
        "claimed_at": str(pub.get("claimed_at") or ""),
        "first_due_at": str(pub.get("first_due_at") or ""),
        "claim_due_at": str(pub.get("claim_due_at") or ""),
        "escalate_at": str(pub.get("escalate_at") or ""),
        "stale_due_at": str(pub.get("stale_due_at") or ""),
        "first_due_ts": _int(pub.get("first_due_ts") or 0),
        "claim_due_ts": _int(pub.get("claim_due_ts") or 0),
        "escalate_level": lvl,
        "overdue": bool(pub.get("overdue")),
        "overdue_first": bool(pub.get("overdue_first")),
        "overdue_claim": bool(pub.get("overdue_claim")),
        "stale_overdue": bool(pub.get("stale_overdue")),
        "linked_session_uid": str(pub.get("linked_session_uid") or ""),
        "lock_ver": _int(pub.get("lock_ver") or 0),
    }


# ---------------------------------------------------------------- 风险与 SLA

def classify_risk(subject, customer_texts):
    """资金/争议初判：只看主题与客户消息（不看客服模板话术）。"""
    s = str(subject or "")
    if MONEY_SUBJECT_RE.search(s):
        return "money"
    for t in (customer_texts or []):
        if MONEY_CUSTOMER_RE.search(str(t or "")):
            return "money"
    return "normal"


def _parse_thread(raw):
    try:
        arr = json.loads(raw or "[]") if isinstance(raw, (str, bytes, bytearray)) else (raw or [])
    except Exception:
        arr = []
    if isinstance(arr, dict):
        arr = arr.get("list") or arr.get("data") or [arr]
    out = []
    if not isinstance(arr, list):
        return out
    for m in arr:
        if not isinstance(m, dict):
            continue
        out.append({
            "from": "kefu" if _int(m.get("type") or 0) == 1 else "user",
            "ts": _int(_parse_ts(m.get("time") or m.get("create_time") or 0)),
            "msn": str(m.get("content") or ""),
        })
    return out


def _recompute_sla(it, now=None):
    now = _now_ts(now)
    cls = "money" if (str(it.get("risk") or "").lower() == "money"
                      or bool(it.get("needs_owner_decision"))) else "normal"
    it["sla_class"] = cls
    mode = it.get("sla_mode") or "first_reply"
    clock = float(it.get("clock_ts") or 0) or float(it.get("create_ts") or 0)
    if queue_sla is None:
        return it
    if mode == "suspended":
        sec = 4 * 3600 if cls == "money" else 24 * 3600
        due = _fmt_ts(clock + sec) if clock else ""
        it["first_due_at"] = ""
        it["claim_due_at"] = ""
        it["escalate_at"] = due
        it["stale_due_at"] = due
        it["escalate_level"] = 0
        return it
    try:
        sla = queue_sla.apply_sla({"ts": clock, "risk": cls}, now)
    except Exception:
        sla = {}
    it["first_due_at"] = str(sla.get("first_due_at") or "")
    it["escalate_at"] = str(sla.get("escalate_at") or "")
    it["escalate_level"] = _int(sla.get("escalate_level") or 0)
    sec = queue_sla.CLAIM_DUE_MONEY if cls == "money" else queue_sla.CLAIM_DUE_NORMAL
    it["claim_due_at"] = _fmt_ts(clock + sec) if clock else ""
    it["stale_due_at"] = ""
    return it


def _linked_session_uid(uid, ordersn, order_id, hq):
    """同订单/同 uid 的未结会话待办 uid（best effort，仅用于提示）。"""
    if not isinstance(hq, dict):
        return ""
    oid = _int(order_id or 0)
    sn = str(ordersn or "").strip()
    for hu, hv in hq.items():
        if not isinstance(hv, dict):
            continue
        st = str(hv.get("status") or "unclaimed")
        if st in ("resolved", "cancelled"):
            continue
        ho = _int(hv.get("order_id") or 0)
        hs = str(hv.get("ordersn") or hv.get("order_sn") or "").strip()
        if oid > 0 and ho == oid:
            return str(hu)
        if sn and hs and hs == sn:
            return str(hu)
        if oid <= 0 and not sn:
            try:
                card_sn = str(((hv.get("card") or {}).get("order") or {}).get("ordersn") or "").strip()
            except Exception:
                card_sn = ""
            if card_sn and card_sn == sn:
                return str(hu)
            if str(hu) == str(uid) and not hs and not ho:
                return str(hu)
    return ""


def _load_hq():
    try:
        with open(os.path.join(ST, "human_queue.json"), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _build_item(row, existing=None, first=False, now=None, hq=None):
    now = _now_ts(now)
    cid = _int((row or {}).get("id") or 0)
    th = _parse_thread((row or {}).get("content"))
    cust_texts = [m["msn"] for m in th if m["from"] == "user"]
    cust_ts = [m["ts"] for m in th if m["from"] == "user" and m["ts"] > 0]
    kefu_ts = [m["ts"] for m in th if m["from"] == "kefu" and m["ts"] > 0]
    create_ts = _int(_parse_ts((row or {}).get("create_time")))
    update_ts = _int(_parse_ts((row or {}).get("update_time")))
    reply_ts = _int(_parse_ts((row or {}).get("reply_time")))
    mall_status = _int((row or {}).get("status") or 0)
    last_from = th[-1]["from"] if th else ""
    last_customer_ts = max(cust_ts) if cust_ts else 0
    last_kefu_ts = max(kefu_ts) if kefu_ts else 0
    first_reply_ts = min(kefu_ts) if kefu_ts else 0

    if mall_status == 1:
        mode = "first_reply"
        clock = create_ts
    elif th and last_from == "user":
        mode = "customer_followup"
        clock = last_customer_ts or _int(th[-1].get("ts") or 0) or create_ts
    else:
        mode = "suspended"
        clock = (last_kefu_ts or (_int(th[-1].get("ts") or 0) if th else 0)
                 or reply_ts or update_ts or create_ts)

    had = isinstance(existing, dict)
    if had:
        it = _norm_item(existing, now)
        # closed -> reopen
        if it["status"] == "closed":
            it["status"] = "unclaimed"
            it["assignee"] = ""
            it["claimed_at"] = ""
            it["closed_at"] = ""
            it["closed_by"] = ""
            it["close_reason"] = ""
            it["lock_ver"] = it["lock_ver"] + 1
            it["updated_at"] = _now_str(now)
            it["_reopened"] = True
    else:
        it = _empty_item(now)
        it["cplt_id"] = cid
        it["ticket_id"] = _item_key(cid)
        it["status"] = "unclaimed"
        it["backlog"] = bool(first)
        it["created_at"] = _fmt_ts(create_ts or now)
        it["updated_at"] = _now_str(now)

    it["cplt_id"] = cid
    it["ticket_id"] = _item_key(cid)
    it["uid"] = str((row or {}).get("uid") or "")
    it["ordersn"] = str((row or {}).get("ordersn") or "")
    it["order_id"] = _int((row or {}).get("order_id") or 0)
    it["goods_name"] = str((row or {}).get("goods_name") or "")
    it["subject"] = str((row or {}).get("subject") or "")
    it["mall_status"] = mall_status
    it["create_ts"] = create_ts
    it["update_ts"] = update_ts
    it["reply_ts"] = reply_ts
    it["sla_mode"] = mode
    it["clock_ts"] = _int(clock)
    it["first_reply_ts"] = first_reply_ts
    it["last_customer_ts"] = last_customer_ts
    it["last_kefu_ts"] = last_kefu_ts
    it["last_msg_from"] = last_from
    # PR-C：只保存脱敏后的客户最后一句（供 BOT 只读 feed 使用；原文不落投影）
    _last_txt = cust_texts[-1] if cust_texts else (th[-1]["msn"] if th else "")
    it["last_msg_masked"] = _clip_masked(_last_txt, 120)

    auto_risk = classify_risk(it["subject"], cust_texts)
    if not (had and it.get("risk_manual")):
        it["risk"] = auto_risk

    if it["status"] == "unclaimed":
        it["other_replied"] = bool(first_reply_ts or kefu_ts)
    else:
        it["other_replied"] = False

    oid = it["order_id"]
    sn = it["ordersn"].strip()
    it["group_key"] = ("oid:%d" % oid) if oid > 0 else (("sn:" + sn) if sn else ("uid:" + it["uid"]))
    it["linked_session_uid"] = _linked_session_uid(it["uid"], sn, oid, hq)

    _recompute_sla(it, now)
    return it


# ---------------------------------------------------------------- 同步

def _backlog_stats(items, now):
    bl = [it for it in (items or {}).values() if it.get("backlog")]
    by_status = {"1": 0, "2": 0}
    money = 0
    oldest = 0
    for it in bl:
        st = str(_int(it.get("mall_status") or 0))
        if st in by_status:
            by_status[st] += 1
        if it.get("sla_class") == "money":
            money += 1
        ct = _int(it.get("create_ts") or 0)
        if ct > 0 and (oldest <= 0 or ct < oldest):
            oldest = ct
    return {
        "total": len(bl), "by_status": by_status, "money": money,
        "oldest_create_ts": oldest, "counted_at": _now_ts(now),
    }


def sync_from_rows(open_rows, tracked_rows=None, now=None, dry_run=False):
    """把只读查询结果同步进投影（纯函数式入口，便于单测）。

    open_rows:     delete_time=0 且 status in (1,2) 的商城行（含 content）
    tracked_rows:  已不在 open_rows 里的本地未结投诉在库中的 [id,status,delete_time]
                   （查不到视为记录被删 -> closed）
    """
    now = _now_ts(now)
    with _locked():
        proj = _load_raw()
        meta = proj["_meta"]
        items = proj["items"]
        hq = _load_hq()
        first = not bool(meta.get("bootstrapped_at"))
        if first:
            meta["bootstrapped_at"] = _now_str(now)
            meta["bootstrapped_ts"] = _now_ts(now)
            meta["version"] = 1
        events = []
        open_ids = set()
        new_ids = []
        updated_ids = []
        for row in (open_rows or []):
            cid = _int((row or {}).get("id") or 0)
            if cid <= 0:
                continue
            open_ids.add(cid)
            key = _item_key(cid)
            existed = items.get(key)
            if existed is not None and existed.get("status") == "closed":
                existed = dict(existed)
            it = _build_item(row, existed, first=first, now=now, hq=hq)
            reopened = bool(it.pop("_reopened", False))
            if existed is None:
                new_ids.append(cid)
                if not it.get("backlog"):
                    events.append({"at": _now_str(now), "ticket_id": key, "cplt_id": cid,
                                   "uid": it["uid"], "action": "new", "actor": "sync",
                                   "risk": it["risk"], "sla_mode": it["sla_mode"]})
            elif reopened:
                events.append({"at": _now_str(now), "ticket_id": key, "cplt_id": cid,
                               "uid": it["uid"], "action": "reopen", "actor": "sync"})
            else:
                # 是否发生变化（除 SLA 倒计时字段外）
                if (str(existed.get("mall_status")) != str(it.get("mall_status"))
                        or existed.get("sla_mode") != it.get("sla_mode")
                        or _int(existed.get("last_customer_ts") or 0) != it["last_customer_ts"]
                        or _int(existed.get("last_kefu_ts") or 0) != it["last_kefu_ts"]):
                    updated_ids.append(cid)
            items[key] = it

        closed_ids = []
        tracked_map = {}
        for tr in (tracked_rows or []):
            tid = _int((tr or {}).get("id") or 0)
            if tid > 0:
                tracked_map[tid] = tr
        for key, it in list(items.items()):
            if it.get("status") == "closed":
                continue
            cid = _int(it.get("cplt_id") or 0)
            if cid in open_ids:
                continue
            tr = tracked_map.get(cid)
            deleted = tr is not None and _int(tr.get("delete_time") or 0) not in (0,)
            mall_st = _int((tr or {}).get("status") or 0) if tr is not None else 0
            if tr is None:
                reason = "deleted"
            elif deleted:
                reason = "deleted"
            elif mall_st in (3, 4):
                reason = "mall_status_%d" % mall_st
            else:
                # 既不在未结行里，库中又不是 3/4/删除：保守跳过，等下一轮核实
                continue
            before_st = it.get("mall_status")
            it["status"] = "closed"
            it["mall_status"] = mall_st
            it["closed_at"] = _now_str(now)
            it["closed_by"] = "sync"
            it["close_reason"] = reason
            it["updated_at"] = _now_str(now)
            it["lock_ver"] = _int(it.get("lock_ver") or 0) + 1
            it["other_replied"] = False
            items[key] = it
            closed_ids.append(cid)
            events.append({"at": _now_str(now), "ticket_id": key, "cplt_id": cid,
                           "uid": it.get("uid") or "", "action": "close", "actor": "sync",
                           "reason": reason,
                           "before": {"status": "open", "mall_status": before_st},
                           "after": {"status": "closed", "close_reason": reason}})

        if first:
            meta["backlog_count"] = sum(1 for it in items.values() if it.get("backlog"))
            meta["backlog_stats"] = _backlog_stats(items, now)
            meta["summary_sent"] = False
            events.append({"at": _now_str(now), "action": "bootstrap", "actor": "sync",
                           "open": len(open_ids), "backlog": meta["backlog_count"],
                           "stats": meta["backlog_stats"]})
        meta["last_sync_ts"] = _now_ts(now)
        meta["last_sync_at"] = _now_str(now)
        meta["open_count"] = len(open_ids)
        if not dry_run:
            _atomic_save(CPLT_Q, {"_meta": meta, "items": items})
            _append_audit(events)
        return {
            "ok": True, "first_sync": first, "open": len(open_ids),
            "backlog": sum(1 for it in items.values() if it.get("backlog")),
            "backlog_open": sum(1 for it in items.values()
                                if it.get("backlog") and it.get("status") != "closed"),
            "new": new_ids, "closed": closed_ids, "updated": updated_ids,
            "summary": backlog_summary({"_meta": meta, "items": items}, now=now),
            "meta": meta,
        }


def _db_rows_default(sql):
    from panel_mall import db_rows
    return db_rows(sql)


def sync_from_db(now=None, dry_run=False, db_rows=None):
    """只读查商城库并同步投影。只 SELECT，不写商城。"""
    fetch = db_rows or _db_rows_default
    now = _now_ts(now)
    open_rows = fetch("select %s from xinmeng_complain where delete_time=0 "
                      "and status in (1,2) order by id desc limit 2000" % CPLT_COLS)
    proj = _load_raw()
    open_ids = {_int((r or {}).get("id") or 0) for r in (open_rows or [])}
    missing = [it["cplt_id"] for it in proj["items"].values()
               if it.get("status") != "closed" and it.get("cplt_id") not in open_ids]
    tracked = []
    for i in range(0, len(missing), 200):
        chunk = missing[i:i + 200]
        if not chunk:
            continue
        ids = ",".join(str(int(x)) for x in chunk)
        try:
            tracked.extend(fetch("select id,status,delete_time from xinmeng_complain "
                                 "where id in (%s)" % ids) or [])
        except Exception:
            # 查核失败时不要误关单：把本轮缺失项当作未知，下轮再核实
            tracked.extend({"id": int(x), "status": 0, "delete_time": 0} for x in chunk)
    return sync_from_rows(open_rows, tracked_rows=tracked, now=now, dry_run=dry_run)


def sync_if_due(interval=SYNC_DEFAULT_INTERVAL, now=None, db_rows=None):
    """面板懒同步：距上次同步 >= interval 秒才查库。失败不影响读旧投影。"""
    now = _now_ts(now)
    try:
        meta = _load_raw()["_meta"]
        last = float(meta.get("last_sync_ts") or 0)
        if last > 0 and now - last < float(interval):
            return {"ok": True, "skipped": True, "reason": "fresh"}
    except Exception:
        pass
    try:
        return sync_from_db(now=now, db_rows=db_rows)
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}


# ---------------------------------------------------------------- 读接口

def get_map(now=None):
    """{cplt_id(int): decorated item} — 供投诉列表/详情合并。"""
    now = _now_ts(now)
    proj = _load_raw()
    out = {}
    for it in proj["items"].values():
        if not it.get("cplt_id"):
            continue
        try:
            out[int(it["cplt_id"])] = _public_item(it, now)
        except Exception:
            continue
    return out


def get_item(cid, now=None):
    cid = _cid_of(cid)
    if not cid:
        return None
    raw = _load_raw()["items"].get(_item_key(cid))
    return _public_item(raw, now) if raw else None


def list_items(now=None):
    now = _now_ts(now)
    proj = _load_raw()
    return [_public_item(it, now) for it in proj["items"].values()]


def counts(now=None, items=None):
    now = _now_ts(now)
    if items is None:
        items = [_public_item(it, now) for it in _load_raw()["items"].values()]
    else:
        items = list(items)
    open_items = [x for x in items if x.get("status") != "closed"]
    reply_owed = [x for x in open_items if x.get("sla_mode") in ("first_reply", "customer_followup")]
    out = {
        "open": len(open_items),
        "need_first_reply": len(reply_owed),
        "overdue_first": sum(1 for x in open_items if x.get("overdue_first")),
        "unclaimed": sum(1 for x in open_items if x.get("status") == "unclaimed"),
        "overdue_claim": sum(1 for x in open_items if x.get("overdue_claim")),
        "stale_overdue": sum(1 for x in open_items if x.get("stale_overdue")),
        "suspended": sum(1 for x in open_items if x.get("sla_mode") == "suspended"),
        "money_open": sum(1 for x in open_items if x.get("sla_class") == "money"),
        "backlog_open": sum(1 for x in open_items if x.get("backlog")),
        "claimed": sum(1 for x in open_items if x.get("status") in ("claimed", "waiting_owner")),
        "push_failed": sum(1 for x in open_items if x.get("push_failed")),
        "push_retrying": sum(1 for x in open_items if x.get("push_retrying")),
    }
    out["badge"] = out["need_first_reply"]
    out["overdue"] = sum(1 for x in open_items
                         if x.get("overdue_first") or x.get("overdue_claim") or x.get("stale_overdue"))
    out["attention"] = out["overdue"]
    return out


def backlog_summary(proj=None, now=None):
    """存量 1 条汇总摘要（PR-B 推送、面板展示共用）。"""
    now = _now_ts(now)
    if proj is None:
        proj = _load_raw()
    meta = proj.get("_meta") or {}
    stats = meta.get("backlog_stats") if isinstance(meta.get("backlog_stats"), dict) else None
    if not stats:
        stats = _backlog_stats(proj.get("items") or {}, now)
    total = _int(stats.get("total") or 0)
    if total <= 0:
        return "【投诉存量汇总】上线时没有未结投诉，无需清理。"
    bs = stats.get("by_status") if isinstance(stats.get("by_status"), dict) else {}
    oldest = _int(stats.get("oldest_create_ts") or 0)
    age_txt = ""
    if oldest > 0:
        age_h = max(0.0, (now - oldest) / 3600.0)
        if age_h >= 24:
            age_txt = "，最早一条已 %.1f 天" % (age_h / 24.0)
        else:
            age_txt = "，最早一条已 %.1f 小时" % age_h
    return ("【投诉存量汇总】上线时未结 %d 条（等待处理 %d / 处理中 %d），其中资金类 %d 条%s。"
            "全部已标 backlog，只发本条汇总，不逐条提醒/升级；请按值守台投诉页「存量」筛选逐单认领、"
            "回复或结单。" % (total, _int(bs.get("1") or 0), _int(bs.get("2") or 0),
                              _int(stats.get("money") or 0), age_txt))


def backlog_stats(now=None):
    """PR-B：存量统计（_meta.backlog_stats 优先，旧数据按当前投影重算）。"""
    now = _now_ts(now)
    proj = _load_raw()
    meta = proj.get("_meta") or {}
    stats = meta.get("backlog_stats")
    if isinstance(stats, dict) and stats:
        return dict(stats)
    return _backlog_stats(proj.get("items") or {}, now)


def note_push_result(cid, key, ok, error="", covered=False, max_attempts=3, now=None):
    """PR-B 引擎推送回执（唯一写入口，供 sla_engine 调用）。

    ok=True  → 写 push_state[key]={st:sent} 并把 key 追加进 notified_levels（去重）；
    covered  → 被更高档事件覆盖，不推送，记 st:covered（不再补发）；
    失败     → attempts+1，未达上限 st:retry（下轮重试），达上限 st:failed（面板标红）。
    只改本机投影，不写商城库、不发消息。
    """
    cid = _cid_of(cid)
    key = str(key or "").strip()
    if not cid or not key:
        return {"ok": False, "error": "bad args"}
    now = _now_ts(now)
    max_attempts = max(1, _int(max_attempts or 3))
    with _locked():
        proj = _load_raw()
        items = proj["items"]
        cur = items.get(_item_key(cid))
        if not isinstance(cur, dict):
            return {"ok": False, "error": "not found"}
        cur = _norm_item(cur, now)
        pst = dict(cur.get("push_state") or {})
        rec = pst.get(key) if isinstance(pst.get(key), dict) else {}
        if str(rec.get("st") or "") == "sent":
            return {"ok": True, "state": "sent", "skip": True,
                    "attempts": _int(rec.get("a") or 0)}
        n = _int(rec.get("a") or 0)
        if covered:
            rec = {"st": "covered", "a": n, "at": int(now), "err": ""}
        elif ok:
            n += 1
            rec = {"st": "sent", "a": n, "at": int(now), "err": ""}
            nl = list(cur.get("notified_levels") or [])
            if key not in nl:
                nl.append(key)
            cur["notified_levels"] = nl
        else:
            n += 1
            st = "failed" if n >= max_attempts else "retry"
            rec = {"st": st, "a": n, "at": int(now), "err": _mask(error or "", 80)}
        pst[key] = rec
        cur["push_state"] = pst
        cur["updated_at"] = _now_str(now)
        items[_item_key(cid)] = cur
        _atomic_save(CPLT_Q, proj)
        return {"ok": bool(ok), "state": rec["st"], "attempts": n,
                "failed": rec["st"] == "failed"}


# ---------------------------------------------------------------- 状态机（认领/释放/进度）

def _snapshot(it):
    it = it or {}
    return {
        "status": it.get("status"), "assignee": it.get("assignee"),
        "risk": it.get("risk"), "risk_manual": bool(it.get("risk_manual")),
        "needs_owner_decision": bool(it.get("needs_owner_decision")),
        "lock_ver": _int(it.get("lock_ver") or 0),
        "escalate_level": _int(it.get("escalate_level") or 0),
        "first_due_at": it.get("first_due_at"), "claim_due_at": it.get("claim_due_at"),
        "stale_due_at": it.get("stale_due_at"),
        "backlog": bool(it.get("backlog")),
        "owner_summary_masked": _mask(it.get("owner_summary"), 40),
        "note_masked": _mask(it.get("note"), 40),
    }


def _audit_action(action, actor, before, after, note=""):
    return {
        "at": after.get("updated_at") or _now_str(),
        "ticket_id": after.get("ticket_id"), "cplt_id": _int(after.get("cplt_id") or 0),
        "uid": after.get("uid") or "",
        "action": action, "actor": str(actor or ""),
        "before": _snapshot(before), "after": _snapshot(after),
        "note_masked": _mask(note, 40),
    }


def _check_lock(cur, lock_ver):
    if lock_ver is None or str(lock_ver) == "":
        return False, {"ok": False, "error": "lock_ver required", "conflict": True,
                       "item": _public_item(cur)}
    try:
        lv = int(lock_ver)
    except Exception:
        return False, {"ok": False, "error": "bad lock_ver", "conflict": True,
                       "item": _public_item(cur)}
    if _int(cur.get("lock_ver") or 0) != lv:
        return False, {"ok": False, "error": "lock conflict", "conflict": True,
                       "item": _public_item(cur)}
    return True, None


def _is_admin(actor):
    return str(actor or "").strip() in ADMIN_ACTORS


def _require_open_item(items, cid):
    key = _item_key(cid)
    raw = items.get(key)
    if raw is None:
        return None, {"ok": False, "error": "not found", "ticket_id": key, "cplt_id": cid}
    cur = _norm_item(raw)
    if cur.get("status") == "closed":
        return None, {"ok": False, "error": "invalid status", "conflict": True,
                      "item": _public_item(cur)}
    return cur, None


def claim(cid, actor="", lock_ver=None, admin_reassign=False, actor_kind="human"):
    """认领投诉待办。BOT 走 agent_claim（固定 actor），面板走本函数。"""
    cid = _cid_of(cid)
    actor = str(actor or "").strip()
    if not cid:
        return {"ok": False, "error": "bad cplt id"}
    if not actor:
        return {"ok": False, "error": "actor required"}
    now = _now_ts()
    with _locked():
        proj = _load_raw()
        items = proj["items"]
        cur, err = _require_open_item(items, cid)
        if err:
            return err
        ok, cerr = _check_lock(cur, lock_ver)
        if not ok:
            return cerr
        owner0 = str(cur.get("assignee") or "").strip()
        if owner0 and owner0 == actor and cur.get("status") in ("claimed", "waiting_owner"):
            return {"ok": True, "item": _public_item(cur, now), "idempotent": True}
        if owner0 and owner0 != actor:
            if not (admin_reassign and _is_admin(actor)):
                return {"ok": False, "error": "already claimed", "conflict": True,
                        "item": _public_item(cur, now)}
        before = dict(cur)
        cur["status"] = "claimed"
        cur["assignee"] = actor
        cur["claimed_at"] = _now_str(now)
        cur["updated_at"] = _now_str(now)
        cur["last_actor"] = actor
        cur["last_actor_kind"] = actor_kind
        cur["lock_ver"] = _int(before.get("lock_ver") or 0) + 1
        cur["other_replied"] = False
        items[_item_key(cid)] = cur
        _atomic_save(CPLT_Q, proj)
        _append_audit(_audit_action("claim", actor, before, cur))
        return {"ok": True, "item": _public_item(cur, now)}


def release(cid, actor="", reason="", lock_ver=None, admin_release=False):
    cid = _cid_of(cid)
    actor = str(actor or "").strip()
    if not cid:
        return {"ok": False, "error": "bad cplt id"}
    now = _now_ts()
    with _locked():
        proj = _load_raw()
        items = proj["items"]
        cur, err = _require_open_item(items, cid)
        if err:
            return err
        ok, cerr = _check_lock(cur, lock_ver)
        if not ok:
            return cerr
        owner = str(cur.get("assignee") or "").strip()
        if owner and owner != actor and not (admin_release and _is_admin(actor)):
            return {"ok": False, "error": "assignee mismatch", "conflict": True,
                    "item": _public_item(cur, now)}
        before = dict(cur)
        cur["status"] = "unclaimed"
        cur["assignee"] = ""
        cur["claimed_at"] = ""
        if reason:
            cur["note"] = _mask(reason)
        cur["updated_at"] = _now_str(now)
        cur["last_actor"] = actor
        cur["lock_ver"] = _int(before.get("lock_ver") or 0) + 1
        if cur.get("first_reply_ts"):
            cur["other_replied"] = True
        items[_item_key(cid)] = cur
        _atomic_save(CPLT_Q, proj)
        _append_audit(_audit_action("release", actor, before, cur, note=reason))
        return {"ok": True, "item": _public_item(cur, now)}


def progress(cid, actor="", lock_ver=None, status=None, note="", owner_summary="",
             needs_owner_decision=None, risk=None, admin_override=False):
    """写进度/摘要/风险；不能结单、不能外发消息。"""
    cid = _cid_of(cid)
    actor = str(actor or "").strip()
    if not cid:
        return {"ok": False, "error": "bad cplt id"}
    if not actor:
        return {"ok": False, "error": "actor required"}
    requested_status = str(status or "").strip()
    if requested_status and requested_status not in ("claimed", "waiting_owner"):
        return {"ok": False, "error": "invalid status"}
    now = _now_ts()
    with _locked():
        proj = _load_raw()
        items = proj["items"]
        cur, err = _require_open_item(items, cid)
        if err:
            return err
        ok, cerr = _check_lock(cur, lock_ver)
        if not ok:
            return cerr
        owner = str(cur.get("assignee") or "").strip()
        if owner != actor and not (admin_override and _is_admin(actor)):
            return {"ok": False, "error": "assignee mismatch", "conflict": True,
                    "item": _public_item(cur, now)}
        cur_status = str(cur.get("status") or "unclaimed")
        if cur_status not in ("claimed", "waiting_owner"):
            return {"ok": False, "error": "task not claimed", "conflict": True,
                    "item": _public_item(cur, now)}
        new_status = requested_status or cur_status
        if cur_status == "waiting_owner" and new_status != "waiting_owner":
            return {"ok": False, "error": "invalid transition", "conflict": True,
                    "item": _public_item(cur, now)}
        if risk is not None:
            risk = str(risk or "").strip().lower()
            if risk not in VALID_RISKS:
                return {"ok": False, "error": "invalid risk", "item": _public_item(cur, now)}
        else:
            risk = cur.get("risk")
        if isinstance(needs_owner_decision, bool):
            needs = needs_owner_decision
        elif needs_owner_decision is None:
            needs = bool(cur.get("needs_owner_decision"))
        else:
            needs = str(needs_owner_decision).strip().lower() in ("1", "true", "yes", "是")
        if new_status == "waiting_owner":
            needs = True
        before = dict(cur)
        risk_changed = (risk != cur.get("risk"))
        cur["status"] = new_status
        cur["risk"] = risk
        cur["needs_owner_decision"] = bool(needs)
        if risk_changed or (risk is not None and str(risk) != str(before.get("risk"))):
            cur["risk_manual"] = True
        if note:
            cur["note"] = _mask(note)
        if owner_summary:
            cur["owner_summary"] = _mask(owner_summary)
        cur["updated_at"] = _now_str(now)
        cur["last_actor"] = actor
        cur["lock_ver"] = _int(before.get("lock_ver") or 0) + 1
        _recompute_sla(cur, now)
        items[_item_key(cid)] = cur
        _atomic_save(CPLT_Q, proj)
        _append_audit(_audit_action("progress", actor, before, cur,
                                    note=(note or owner_summary or "")))
        return {"ok": True, "item": _public_item(cur, now)}


def agent_claim(cid, lock_ver=None):
    """客服售后 BOT 认领：固定 actor，不信任请求里的 assignee。"""
    return claim(cid, actor=AGENT_ACTOR, lock_ver=lock_ver, admin_reassign=False, actor_kind="agent")


def agent_progress(cid, lock_ver=None, status=None, note="", owner_summary="",
                   needs_owner_decision=None, risk=None):
    return progress(cid, actor=AGENT_ACTOR, lock_ver=lock_ver, status=status, note=note,
                    owner_summary=owner_summary, needs_owner_decision=needs_owner_decision,
                    risk=risk, admin_override=False)


def audit_tail(limit=50):
    try:
        with open(CPLT_AUDIT, "r", encoding="utf-8") as f:
            lines = f.readlines()[-max(1, int(limit)):]
        return [json.loads(x) for x in lines if x.strip()]
    except Exception:
        return []
