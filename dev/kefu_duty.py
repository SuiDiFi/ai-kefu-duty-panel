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
try:
    import queue_sla  # noqa: E402  PR-2: 待办 SLA 计算（普通 / 资金）
except Exception:
    queue_sla = None
try:
    import complain_queue  # noqa: E402  PR-A: 投诉待办投影同步（只读商城库）
except Exception:
    complain_queue = None
try:
    import sla_engine  # noqa: E402  PR-B: 统一升级引擎与微信推送（唯一推送写入者）
except Exception:
    sla_engine = None
try:
    import soothe  # noqa: E402  PR-D: 人工待办让位期自动安抚（固定模板，店主已批准开启）
except Exception:
    soothe = None

BASE = kw.BASE
ST = kw.ST_DIR
AUDIT_DIR = os.path.join(BASE, "ai", "audit")
LOG = os.path.join(BASE, "logs", "kefu_duty.log")
TODO = os.path.join(ST, "duty_todo.json")
NOTIFIED = os.path.join(ST, "duty_notified.json")
PAUSE = os.path.join(ST, "pause")
SENT_IDS = os.path.join(ST, "ai_sent_ids.json")

# 旧档位仅作兼容兜底；PR-2 起以 queue_sla 计算普通/资金 SLA。
LEVELS = [(30, "30分钟"), (120, "2小时"), (360, "6小时"), (1440, "24小时")]
SCAN_HOURS = 24
WORKBENCH = "https://m.taojing.xyz/kefukss/kefu/pc"
# 人工接管队列（kefu_ai 维护，持久化）：不随 SCAN_HOURS 过期，
# 保证"转人工后没人接手"的会话永远留在待办里，不再自己消失
HUMAN_Q = os.path.join(ST, "human_queue.json")
HQ_HIST = os.path.join(ST, "hq_history.json")
HQ_HIST_MAX = 300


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
    """从持久化人工接管队列取待办（不受 SCAN_HOURS 限制），保留 SLA 所需字段。"""
    out = {}
    try:
        d = kw.load_json(HUMAN_Q, {}) or {}
    except Exception:
        return out
    for uid, e in (d or {}).items():
        if not isinstance(e, dict):
            continue
        out[str(uid)] = {
            "uid": str(uid),
            "ts": float(e.get("ts", time.time()) or time.time()),
            "at": e.get("at") or "-",
            "reason": (e.get("reason") or "")[:60],
            "user_msg": (e.get("last_msg") or "")[:60],
            "created_at": e.get("created_at") or e.get("at") or "",
            "claimed_at": e.get("claimed_at") or "",
            "status": e.get("status") or "unclaimed",
            "assignee": e.get("assignee") or "",
            "owner_role": e.get("owner_role") or "客服售后",
            "risk": e.get("risk") or "normal",
            "needs_owner_decision": bool(e.get("needs_owner_decision")),
            "first_due_at": e.get("first_due_at") or "",
            "escalate_at": e.get("escalate_at") or "",
            "escalate_level": int(e.get("escalate_level") or 0),
        }
    return out


def archive_queue_item(item, by="human-replied"):
    """销账留档（与 kefu_ai/panel 的 hq_history 结构兼容），避免静默删未归档队列项。"""
    rec = dict(item or {})
    uid = str(rec.get("uid") or "")
    if not uid:
        return False
    rec["uid"] = uid
    rec["closed_at"] = kw.now_str()
    rec["closed_ts"] = time.time()
    rec["closed_by"] = by
    try:
        rec["waited_min"] = int((time.time() - float(rec.get("ts") or time.time())) // 60)
    except Exception:
        rec["waited_min"] = 0
    rec["superseded"] = False
    try:
        import hq_mask as _hq_mask
        rec = _hq_mask.sanitize_item(rec)
    except Exception:
        pass
    try:
        items = kw.load_json(HQ_HIST, []) or []
        if not isinstance(items, list):
            items = []
        items.insert(0, rec)
        kw.save_json(HQ_HIST, items[:HQ_HIST_MAX])
        return True
    except Exception as e:
        log("archive fail uid=%s: %r" % (uid, e))
        return False


def _sla_for(item, now):
    """Return SLA projection; fallback to legacy level thresholds if queue_sla missing."""
    it = item or {}
    if queue_sla is not None:
        return queue_sla.apply_sla(it, now)
    waited_min = int(max(0, now - float(it.get("ts") or now)) // 60)
    lvl = 0
    for i, (mins, _) in enumerate(LEVELS):
        if waited_min >= mins:
            lvl = i + 1
    return {"first_due_at": "", "escalate_at": "", "escalate_level": lvl, "sla_class": "normal"}


def sync_complains(dry_run=False, now=None):
    """PR-A：每轮只读同步商城投诉到 state/complain_queue.json（存量标 backlog）。"""
    if complain_queue is None:
        return {"ok": False, "error": "complain_queue missing"}, {}, ""
    try:
        res = complain_queue.sync_from_db(now=now, dry_run=bool(dry_run))
    except Exception as e:
        log("complain sync fail: %r" % (e,))
        return {"ok": False, "error": str(e)[:160]}, {}, ""
    counts, summary = {}, ""
    try:
        counts = complain_queue.counts(now=now)
        summary = complain_queue.backlog_summary(now=now) if counts.get("backlog_open") else ""
    except Exception:
        pass
    log("complain sync: open=%s backlog_open=%s new=%s closed=%s overdue_first=%s overdue_claim=%s%s"
        % (res.get("open"), res.get("backlog_open"), len(res.get("new") or []),
           len(res.get("closed") or []), counts.get("overdue_first"), counts.get("overdue_claim"),
           " [dry-run]" if dry_run else ""))
    return res, counts, summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只展示不推送、不落状态")
    args = ap.parse_args()

    if os.path.exists(PAUSE) and not args.dry_run:
        log("pause flag present, skip")
        return

    kefu_ids = kw.load_kefu_ids()
    try:
        _load_cfg = getattr(kw, "load_cfg", None)
        _duty_cfg = (_load_cfg() if callable(_load_cfg) else {}) or {}
    except Exception:
        _duty_cfg = {}
    # 持久化队列是权威（保留 status/assignee/risk/SLA 字段）；审计流水只补队列里没有的旧 uid
    trs = collect_queue()
    for uid, e in collect_transfers().items():
        if uid not in trs:
            trs[uid] = e
    # 已销账的待办不再督办、也不再回到待办页（重新开单会解除屏蔽）
    closed = hist_closed_uids()
    for u in [u for u in trs if u in closed]:
        trs.pop(u, None)
    try:
        raw_queue = kw.load_json(HUMAN_Q, {}) or {}
    except Exception:
        raw_queue = {}
    if not isinstance(raw_queue, dict):
        raw_queue = {}
    notified = kw.load_json(NOTIFIED, {}) or {}
    todo = []
    now = time.time()
    queue_changed = False

    for uid, t in sorted(trs.items(), key=lambda x: -x[1]["ts"]):
        qitem = raw_queue.get(uid) if isinstance(raw_queue.get(uid), dict) else None
        if human_takeover(uid, t["ts"], kefu_ids):
            notified.pop(uid, None)
            # 真人已接手：先写脱敏历史留档再从队列移除，不再静默丢弃。
            if qitem is not None and not args.dry_run:
                qfull = dict(qitem)
                qfull.setdefault("uid", uid)
                if archive_queue_item(qfull, "human-replied"):
                    raw_queue.pop(uid, None)
                    queue_changed = True
                    if sla_engine is not None:
                        try:
                            sla_engine.forget_session(uid)
                        except Exception:
                            pass
            continue

        waited = int((now - t["ts"]) / 60)
        sla_item = qitem if qitem is not None else {
            "uid": uid, "ts": t["ts"], "risk": t.get("risk") or "normal",
            "needs_owner_decision": bool(t.get("needs_owner_decision")),
        }
        sla = _sla_for(sla_item, now)
        stage = int(sla.get("escalate_level") or 0)

        if qitem is not None:
            qnew = dict(qitem)
            changed = False
            checks = [
                ("owner_role", qitem.get("owner_role") or "客服售后"),
                ("first_due_at", sla.get("first_due_at") or ""),
                ("escalate_at", sla.get("escalate_at") or ""),
                ("escalate_level", max(int(qitem.get("escalate_level") or 0), stage)),
            ]
            for key, val in checks:
                if qnew.get(key) != val:
                    qnew[key] = val
                    changed = True
            if changed:
                raw_queue[uid] = qnew
                queue_changed = True
            qitem = qnew
            stage = int(qnew.get("escalate_level") or stage)

            # PR-D：AI 让位期自动安抚（固定模板；仅对仍在人工队列的待办，超首响 due 且无客服侧出站才发）
            if soothe is not None:
                try:
                    if args.dry_run:
                        _sres = soothe.soothe_if_due(_duty_cfg, uid, qitem, now=now,
                                                     kefu_ids=kefu_ids, dry_run=True)
                        if _sres.get("status") == "dry_run":
                            log("[dry-run] would soothe uid=%s risk=%s msg_id=%s"
                                % (uid, _sres.get("risk") or "-", _sres.get("msg_id") or 0))
                    else:
                        _sres = soothe.soothe_if_due(_duty_cfg, uid, qitem, now=now, kefu_ids=kefu_ids)
                        if _sres.get("ok"):
                            raw_queue[uid] = qitem
                            queue_changed = True
                            log("soothe sent uid=%s log_id=%s count=%s risk=%s recorded=%s"
                                % (uid, _sres.get("log_id"), _sres.get("count"),
                                   _sres.get("risk") or "-", _sres.get("recorded")))
                        elif _sres.get("status") == "failed":
                            log("soothe FAILED uid=%s err=%s" % (uid, _sres.get("error") or "-"))
                        elif _sres.get("status") == "error":
                            log("soothe error uid=%s: %s" % (uid, _sres.get("error") or "-"))
                except Exception as e:
                    log("soothe error uid=%s: %r" % (uid, e))

        meta = qitem or t
        todo.append({
            "uid": uid, "waited_min": waited, "at": t.get("at") or "-",
            "reason": t.get("reason") or "", "user_msg": t.get("user_msg") or "",
            "status": meta.get("status") or "unclaimed",
            "assignee": meta.get("assignee") or "",
            "owner_role": meta.get("owner_role") or "客服售后",
            "risk": meta.get("risk") or "normal",
            "needs_owner_decision": bool(meta.get("needs_owner_decision")),
            "first_due_at": sla.get("first_due_at") or meta.get("first_due_at") or "",
            "escalate_at": sla.get("escalate_at") or "",
            "escalate_level": stage,
            "created_at": meta.get("created_at") or t.get("at") or "",
            "claimed_at": meta.get("claimed_at") or "",
        })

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
        elif sla_engine is not None:
            # PR-B：统一经 sla_engine 推送（clawbot 主通道 + 工作时段/夜间资金规则 + 成功才记账 + 失败重试）
            _srisk = "money" if str(meta.get("risk") or "").lower() == "money" else "normal"
            pres = sla_engine.push_session(uid, stage, title, body, risk=_srisk, now=now)
            if pres.get("ok"):
                notified[uid] = stage
            if not pres.get("deferred") and not pres.get("skip"):
                log("escalate uid=%s stage=%d waited=%smin push=%s status=%s attempts=%s err=%s"
                    % (uid, stage, waited, pres.get("ok"), pres.get("status"),
                       pres.get("attempts"), pres.get("error") or "-"))
            elif pres.get("skip") and pres.get("status") == "failed" and not args.dry_run:
                log("escalate uid=%s stage=%d push=FAILED (max attempts, see state/sla_engine.json)"
                    % (uid, stage))
        else:
            ok = kw.push_via_serverchan_skill(
                title, body, json.dumps({"tags": "售后|待接管"}, ensure_ascii=False))
            if ok:
                notified[uid] = stage
            log("escalate uid=%s stage=%d waited=%smin push=%s" % (uid, stage, waited, ok))

    _cres, _ccounts, _csummary = sync_complains(args.dry_run, now=now)
    # PR-B：统一升级引擎——存量摘要（1 条）+ 投诉逐单推送/升级（唯一推送写入者）
    _eres = {}
    if sla_engine is not None:
        try:
            _eres = sla_engine.process_all(now=now, dry_run=args.dry_run)
            if _eres.get("paused"):
                log("sla push skipped: pause flag present")
            elif not args.dry_run:
                _ec_c = _eres.get("complains") or {}
                for _r in (_ec_c.get("pushed") or []):
                    log("complain push: %s event=%s ok=True covered=%s"
                        % (_r.get("ticket_id"), _r.get("event"), ",".join(_r.get("covered") or []) or "-"))
                for _r in (_ec_c.get("retry") or []):
                    log("complain push RETRY: %s event=%s status=%s attempts=%s err=%s"
                        % (_r.get("ticket_id"), _r.get("event"), _r.get("status"),
                           _r.get("attempts"), _r.get("error") or "-"))
                for _r in (_ec_c.get("failed") or []):
                    log("complain push FAILED: %s event=%s attempts=%s err=%s (panel red)"
                        % (_r.get("ticket_id"), _r.get("event"), _r.get("attempts"), _r.get("error") or "-"))
                _s = _eres.get("summary") or {}
                if not _s.get("skip") and _s.get("status") in ("sent", "retry", "failed"):
                    log("complain summary push: status=%s attempts=%s err=%s"
                        % (_s.get("status"), _s.get("attempts"), _s.get("error") or "-"))
                # PR-C：BOT 唤醒 webhook（未配置时 status=disabled，静默）
                _wk = _eres.get("wake") or {}
                if _wk.get("status") == "misconfigured":
                    log("wake webhook misconfigured: webhook.duty_wakeup url/secret missing (disabled此轮跳过)")
                for _r in (_wk.get("sent") or []):
                    log("wake sent: %s event=%s delivery=%s"
                        % (_r.get("ticket_id"), _r.get("event"), _r.get("delivery_id") or "-"))
                for _r in (_wk.get("retry") or []):
                    log("wake RETRY: %s event=%s attempts=%s err=%s"
                        % (_r.get("ticket_id"), _r.get("event"), _r.get("attempts"), _r.get("error") or "-"))
                for _r in (_wk.get("failed") or []):
                    log("wake FAILED: %s event=%s attempts=%s err=%s"
                        % (_r.get("ticket_id"), _r.get("event"), _r.get("attempts"), _r.get("error") or "-"))
            elif args.dry_run:
                _ec_c = _eres.get("complains") or {}
                for _r in (_ec_c.get("pushed") or []):
                    log("[dry-run] would push complaint %s event=%s | %s"
                        % (_r.get("ticket_id"), _r.get("event"), _r.get("title") or ""))
                for _r in ((_eres.get("wake") or {}).get("sent") or []):
                    log("[dry-run] would wake BOT %s event=%s" % (_r.get("ticket_id"), _r.get("event")))
        except Exception as e:
            log("sla engine fail: %r" % (e,))
    if not args.dry_run:
        if queue_changed:
            try:
                import hq_mask as _hq_mask
                save_q = _hq_mask.sanitize_queue(raw_queue)
            except Exception:
                save_q = raw_queue
            kw.save_json(HUMAN_Q, save_q)
        kw.save_json(NOTIFIED, notified)
        todo_doc = {"updated": kw.now_str(), "items": todo}
        if _ccounts:
            todo_doc["complains"] = _ccounts
        if _csummary:
            todo_doc["complain_summary"] = _csummary
        if _eres:
            todo_doc["sla_push"] = _eres.get("counts") or {}
        kw.save_json(TODO, todo_doc)
    log("scan done: transfers=%d todo=%d%s" % (len(trs), len(todo), " [dry-run]" if args.dry_run else ""))
    for it in todo:
        log("  TODO uid=%s waited=%smin status=%s assignee=%s stage=%s reason=%s msg=%s"
            % (it["uid"], it["waited_min"], it.get("status"), it.get("assignee") or "-",
               it.get("escalate_level"), it["reason"] or "-", it["user_msg"] or "-"))
    # v5.9 上游售后清单：挂现有 kefu-duty.timer（每 10 分钟）做当日批次低频只读核对 + 22:00 短提醒。
    # 任何异常只记日志，不影响原值班扫描；日志不输出卡密/清单正文。
    try:
        import panel_upstream as _pu
        _pres = _pu.tick(dry_run=args.dry_run)
        _pc = _pres.get("checked") or {}
        if _pc:
            if _pc.get("dry_run"):
                log("upstream check: [dry-run] day=%s" % _pc.get("day"))
            elif _pc.get("ok"):
                log("upstream check: day=%s checked=%s at=%s" % (_pc.get("day"), _pc.get("checked"), _pc.get("at")))
            elif not _pc.get("cooldown"):
                log("upstream check skipped: %s" % str(_pc.get("detail") or _pc.get("error") or "-")[:80])
        _pr = _pres.get("reminder") or {}
        if _pr:
            if _pr.get("dry_run"):
                log("upstream reminder: [dry-run] day=%s count=%s" % (_pr.get("day"), (_pr.get("summary") or {}).get("total", 0)))
            else:
                log("upstream reminder: day=%s ok=%s count=%s" % (_pr.get("day"), _pr.get("ok"), _pr.get("count", 0)))
    except Exception as e:
        log("upstream hook fail: %s" % str(e)[:120])


if __name__ == "__main__":
    main()
