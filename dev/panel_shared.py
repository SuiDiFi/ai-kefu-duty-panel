# -*- coding: utf-8 -*-
"""panel_shared.py — 纯读数据采集函数（面板与手机共用，单一事实源）

B2-3（2026-10-18）：从 panel_data.py 逐字搬入，只 import panel_common。
面板（panel_data）与手机（kefu_mobile）都从本文件取这批纯读函数，消除两套
服务的重复维护与排序漂移。

🔴 import 白名单：只允许 import panel_common。
   禁止 import panel_ops / panel_mall / panel_aftersale / panel_cfg。
   其中 panel_ops 模块体有 ensure_auth() 落盘副作用 + _OPS_FAILS/_OPS_LOCK_UNTIL
   模块级全局（活在面板进程）。手机进程 import 它就会另起一套计数 + 落盘副作用，
   所以本文件（以及依赖它的 kefu_mobile）绝不能连带 import panel_ops。
"""
import json
import os
import datetime
import subprocess
import time
from panel_common import (  # noqa: F401
    AUDIT_DIR, HQ_HIST, HQ_HIST_MAX, NEEDS_FILE, SERVICES, kw,
)


# ---------------- 服务状态单一事实源（P2-1，2026-10-18）----------------
# 原来是 panel_data 与 kefu_mobile 各写一份 systemctl 循环，两边异常处理/服务清单
# 会慢慢漂移。核心逻辑收在这里；面板要 {服务: 状态} 字典、手机要 list+心跳+急停，
# 各自在外面转形状，但"怎么问 systemctl"只有这一处。


def svc_active_map():
    """六个服务的 active 状态：{服务名: active/inactive/unknown}。"""
    out = {}
    for s in SERVICES:
        try:
            p = subprocess.run(["systemctl", "is-active", s],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
            out[s] = (p.stdout or b"").decode("utf-8", "ignore").strip() or "unknown"
        except Exception:
            out[s] = "unknown"
    return out


# ---------------- TTL 缓存（P2-1，2026-10-18）----------------
# 面板每 15 秒全量重算 overview，其中 systemctl×6、商城库 7 天扫描、投诉计数、
# 换货台账这类低频数据根本不用那么勤：单面板一天 ≈3.4 万次子进程创建，加手机端
# 约 5 万次/天，纯浪费。按 key 缓存，ttl 秒内重复调用直接返回上次结果。
_CACHE = {}


def cached(key, ttl, fn):
    """按 key 的 TTL 缓存。ttl 秒内的重复调用不发子进程、不查库。"""
    now = time.time()
    hit = _CACHE.get(key)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    v = fn()
    _CACHE[key] = (now, v)
    return v


def cache_clear(*keys):
    """写操作成功后调用：剔掉对应 key，别让"刚确认完的工单"还在列表里挂十几秒。

    不传 keys = 全清（用于设置类改动，影响面广的情况）。
    """
    if not keys:
        _CACHE.clear()
        return
    for k in keys:
        _CACHE.pop(k, None)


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
    if limit is None or limit <= 0:
        return rows
    return rows[-limit:]


def hist_load():
    d = kw.load_json(HQ_HIST, [])
    return d if isinstance(d, list) else []


def hist_closed_uids():
    """已销账、且之后未被重新开单的 uid 集合：这些不再占用待办页。"""
    out = set()
    for r in hist_load():
        if r.get("uid") and not r.get("superseded"):
            out.add(str(r["uid"]))
    return out


def needs_load():
    try:
        with open(NEEDS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def demands():
    """扁平化的客户需求列表，按最近更新倒序（未解决的在前）。"""
    out = []
    for uid, rec in (needs_load() or {}).items():
        nick = (rec or {}).get("nickname") or ""
        for it in ((rec or {}).get("items") or []):
            out.append({
                "uid": str(uid), "nickname": nick,
                "topic": it.get("topic", ""), "detail": it.get("detail", ""),
                "product": it.get("product", ""), "next_step": it.get("next_step", ""),
                "status": it.get("status", "跟进中"),
                "at": it.get("updated_at") or it.get("at", ""),
                "hits": int(it.get("hits", 0) or 0),
            })
    def _sk(x):
        return (0 if x.get("status") == "已解决" else 1, x.get("at") or "")
    out.sort(key=_sk, reverse=True)
    return out
