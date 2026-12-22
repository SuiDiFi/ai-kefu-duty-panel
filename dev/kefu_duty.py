#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_duty.py — 售后「转人工督办」看护 (v1.0)
====================================================
职责：盯住所有【已转人工但无人接管】的会话，超时按档位升级微信提醒，
      直到真人坐席回复为止；并把当前待办清单落到 state/duty_todo.json。

边界：只读 MySQL(monkm.xinmeng_kefu_log) + 只读审计与台账；只写自己的 state 文件；
      绝不代发消息、绝不改站点数据与业务表。
急停：touch state/pause

用法：
  python3 kefu_duty.py --dry-run   只打印待办与将推送的内容，不真推
  python3 kefu_duty.py             正常一轮（建议由 systemd timer 每 10 分钟调用）
"""
import argparse
import datetime
import glob
import json
import os
import sys
import time

sys.path.insert(0, "/root/kefu_ops")
import kefu_watch as kw  # noqa: E402

BASE = kw.BASE
ST = kw.ST_DIR
AUDIT_DIR = os.path.join(BASE, "ai", "audit")
LOG = os.path.join(BASE, "logs", "kefu_duty.log")
TODO = os.path.join(ST, "duty_todo.json")
NOTIFIED = os.path.join(ST, "duty_notified.json")
PAUSE = os.path.join(ST, "pause")
SENT_IDS = os.path.join(ST, "ai_sent_ids.json")

# 升级档位：等待达到对应分钟数即提醒一次，每档只提醒一次
LEVELS = [(30, "30分钟"), (120, "2小时"), (360, "6小时"), (1440, "24小时")]
SCAN_HOURS = 24
WORKBENCH = "https://m.taojing.xyz/kefukss/kefu/pc"
# 人工接管队列（kefu_ai 维护，持久化）：不随 SCAN_HOURS 过期，
# 保证"转人工后没人接手"的会话永远留在待办里，不再自己消失
HUMAN_Q = os.path.join(ST, "human_queue.json")
HQ_HIST = os.path.join(ST, "hq_history.json")


def hist_closed_uids():
    """已销账、且之后未被重新开单的 uid：不再进待办、也不再督办推送。
    与 kefu_ai / kefu_panel 共用同一份 hq_history.json。"""
    d = kw.load_json(HQ_HIST, []) or []
    out = set()
    if isinstance(d, list):
        for r in d:
            if r.get("uid") and not r.get("superseded"):
                out.add(str(r["uid"]))
    return out


def log(msg):
    line = "[%s] %s" % (kw.now_str(), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def ts_of(s):
    try:
        return int(time.mktime(datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timetuple()))
    except Exception:
        return 0


def fmt_min(m):
    if m < 60:
        return "%d 分钟" % m
    if m < 1440:
        return "%.1f 小时" % (m / 60.0)
    return "%.1f 天" % (m / 1440.0)


def collect_transfers():
    cutoff = time.time() - SCAN_HOURS * 3600
    latest = {}
    for fp in sorted(glob.glob(os.path.join(AUDIT_DIR, "ai_*.jsonl"))):
        try:
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if r.get("action") != "transfer":
                        continue
                    ts = ts_of(r.get("at") or "")
                    if ts < cutoff:
                        continue
                    uid = str(r.get("uid") or "")
                    if not uid:
                        continue
                    if uid not in latest or ts > latest[uid]["ts"]:
                        latest[uid] = {
                            "uid": uid, "ts": ts, "at": r.get("at"),
                            "reason": ((r.get("transfer") or {}).get("reason") or "")[:60],
                            "user_msg": (r.get("user_msg") or "")[:60],
                        }
        except Exception as e:
            log("read audit fail %s: %r" % (fp, e))
    return latest


def human_takeover(uid, since_ts, kefu_ids):
    sent = set(str(x) for x in (kw.load_json(SENT_IDS, {"ids": []}).get("ids") or []))
    kin = ",".join("'%s'" % kw.esc(x) for x in kefu_ids)
    sql = ("select id from xinmeng_kefu_log where uid in (%s) and to_uid='%s' "
           "and msn_type=1 and create_time > %d order by id asc"
           % (kin, kw.esc(uid), int(since_ts)))
    out = kw.db_query(sql)
    if out is None:
        return True
    for ln in out.split("\n"):
        ln = ln.strip()
        if ln and ln not in sent:
            return True
    return False


def last_customer_msg(uid, kefu_ids):
    kin = ",".join("'%s'" % kw.esc(x) for x in kefu_ids)
    sql = ("select msn from xinmeng_kefu_log where uid='%s' and to_uid in (%s) "
           "and msn_type=1 order by id desc limit 1" % (kw.esc(uid), kin))
    out = kw.db_query(sql)
    if not out:
        return ""
    for ln in out.split("\n"):
        ln = ln.strip()
        if ln:
            return ln[:80]
    return ""


def collect_queue():
    """从持久化人工接管队列取待办（不受 SCAN_HOURS 限制）。"""
    out = {}
    try:
        d = kw.load_json(HUMAN_Q, {}) or {}
    except Exception:
        return out
    for uid, e in (d or {}).items():
        out[str(uid)] = {
            "uid": str(uid),
            "ts": float(e.get("ts", time.time())),
            "at": e.get("at") or "-",
            "reason": (e.get("reason") or "")[:60],
            "user_msg": (e.get("last_msg") or "")[:60],
        }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只展示不推送、不落状态")
    args = ap.parse_args()

    if os.path.exists(PAUSE) and not args.dry_run:
        log("pause flag present, skip")
        return

    kefu_ids = kw.load_kefu_ids()
    trs = collect_transfers()
    for uid, e in collect_queue().items():
        if uid not in trs or e["ts"] < trs[uid]["ts"]:
            trs[uid] = e
    # 已销账的待办不再督办、也不再回到待办页（重新开单会解除屏蔽）
    closed = hist_closed_uids()
    for u in [u for u in trs if u in closed]:
        trs.pop(u, None)
    notified = kw.load_json(NOTIFIED, {}) or {}
    todo = []
    now = time.time()

    for uid, t in sorted(trs.items(), key=lambda x: -x[1]["ts"]):
        if human_takeover(uid, t["ts"], kefu_ids):
            notified.pop(uid, None)
            # 真人已接手 -> 从持久化队列销账
            try:
                d = kw.load_json(HUMAN_Q, {}) or {}
                if uid in d:
                    d.pop(uid, None)
                    try:
                        import hq_mask as _hq_mask
                        d = _hq_mask.sanitize_queue(d)
                    except Exception:
                        pass
                    kw.save_json(HUMAN_Q, d)
            except Exception:
                pass
            continue
        waited = int((now - t["ts"]) / 60)
        todo.append({"uid": uid, "waited_min": waited, "at": t["at"],
                     "reason": t["reason"], "user_msg": t["user_msg"]})

        stage = 0
        for i, (mins, _) in enumerate(LEVELS):
            if waited >= mins:
                stage = i + 1
        if stage == 0:
            continue
        if notified.get(uid, 0) >= stage:
            continue

        title = "[售后待接管] 客户%s 已等%s" % (uid, fmt_min(waited))
        fmt = getattr(kw, "push_fmt", None)
        body = (fmt.duty(uid, fmt_min(waited), t["at"] or "-", t["reason"] or "-",
                         t["user_msg"] or "-", last_customer_msg(uid, kefu_ids) or "-",
                         WORKBENCH)
                if fmt else
                ("【客户】%s\n【已等待】%s（自 %s 转人工）\n【转人工原因】%s\n"
                 "【客户原话】%s\n【最后一条消息】%s\n【处理入口】%s"
                 % (uid, fmt_min(waited), t["at"] or "-", t["reason"] or "-",
                    t["user_msg"] or "-", last_customer_msg(uid, kefu_ids) or "-", WORKBENCH)))
        if args.dry_run:
            log("[dry-run] would push stage=%d | %s\n%s" % (stage, title, body))
        else:
            ok = kw.push_via_serverchan_skill(
                title, body, json.dumps({"tags": "售后|待接管"}, ensure_ascii=False))
            notified[uid] = stage
            log("escalate uid=%s stage=%d waited=%smin push=%s" % (uid, stage, waited, ok))

    if not args.dry_run:
        kw.save_json(NOTIFIED, notified)
        kw.save_json(TODO, {"updated": kw.now_str(), "items": todo})
    log("scan done: transfers=%d todo=%d%s" % (len(trs), len(todo), " [dry-run]" if args.dry_run else ""))
    for it in todo:
        log("  TODO uid=%s waited=%smin reason=%s msg=%s"
            % (it["uid"], it["waited_min"], it["reason"] or "-", it["user_msg"] or "-"))


if __name__ == "__main__":
    main()
