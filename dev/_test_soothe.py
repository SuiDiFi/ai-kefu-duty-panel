# -*- coding: utf-8 -*-
"""PR-D 自动安抚自测：固定话术/开关/首响 due/时段/已出站/频次/失败/记账/不误判/不解除让位/真人销账。

不碰 MySQL、不碰网络；kw.BASE/ST_DIR 指向临时目录，DB 用行列表模拟。
"""
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import types

TEXT = "您好，您的消息已收到，正在优先处理，请稍候；如有订单号或截图可先补充，方便专员尽快核对。"


def _ts(h, m=0, day=2):
    return time.mktime((2027, 1, day, h, m, 0, 0, 0, -1))


def _fmt(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def run():
    td = tempfile.mkdtemp(prefix="soothe_")
    st = os.path.join(td, "state")
    os.makedirs(st, exist_ok=True)
    os.makedirs(os.path.join(td, "logs"), exist_ok=True)
    os.makedirs(os.path.join(td, "ai", "audit"), exist_ok=True)
    os.environ["KF_OPS_BASE"] = td
    os.environ["KF_AI_CONFIG"] = os.path.join(td, "ai", "config.json")

    # ---------------- 模拟 kefu_watch + 只读 DB 行 ----------------
    rows = []
    seq = [1000]
    flags = {"db_fail": False, "ws_fail": False, "sent": []}

    def next_id():
        seq[0] += 1
        return seq[0]

    def add_customer(uid, msn="客户：在吗", ts=None):
        i = next_id()
        rows.append({"id": i, "uid": str(uid), "to_uid": "k1", "msn": msn,
                     "msn_type": 1, "create_time": float(ts if ts is not None else time.time())})
        return i

    def add_outbound(uid, msn, ts=None):
        i = next_id()
        rows.append({"id": i, "uid": "k1", "to_uid": str(uid), "msn": msn,
                     "msn_type": 1, "create_time": float(ts if ts is not None else time.time())})
        return i

    def _ids(lst):
        return "\n".join(str(x["id"]) for x in lst)

    def db_query(sql, db="monkm"):
        if flags["db_fail"]:
            return None
        s = " ".join((sql or "").split())
        if "xinmeng_kefu_log" not in s:
            return ""
        m = re.search(r"uid in \(([^)]*)\) and to_uid='([^']+)' and msn_type=1 and id > (\d+) and msn='([^']*)' order by id desc limit 1", s)
        if m:
            kids = re.findall(r"'([^']*)'", m.group(1))
            to_uid, gt, msn = m.group(2), int(m.group(3)), m.group(4)
            hit = [r for r in rows if r["uid"] in kids and r["to_uid"] == to_uid
                   and r["msn_type"] == 1 and r["id"] > gt and r["msn"] == msn]
            return str(max([r["id"] for r in hit])) if hit else ""
        m = re.search(r"uid in \(([^)]*)\) and to_uid='([^']+)' and msn_type=1 and id > (\d+) order by id asc(?: limit 1)?", s)
        if m:
            kids = re.findall(r"'([^']*)'", m.group(1))
            to_uid, gt = m.group(2), int(m.group(3))
            hit = sorted([r for r in rows if r["uid"] in kids and r["to_uid"] == to_uid
                          and r["msn_type"] == 1 and r["id"] > gt], key=lambda r: r["id"])
            if "limit 1" in s:
                return str(hit[0]["id"]) if hit else ""
            return _ids(hit)
        m = re.search(r"uid in \(([^)]*)\) and to_uid='([^']+)' and msn_type=1 and create_time > (\d+) order by id asc", s)
        if m:
            kids = re.findall(r"'([^']*)'", m.group(1))
            to_uid, since = m.group(2), float(m.group(3))
            hit = sorted([r for r in rows if r["uid"] in kids and r["to_uid"] == to_uid
                          and r["msn_type"] == 1 and r["create_time"] > since], key=lambda r: r["id"])
            return _ids(hit)
        m = re.search(r"ifnull\(max\(id\),0\) from xinmeng_kefu_log where uid in \(([^)]*)\) and to_uid='([^']+)' and msn_type=1 and id > (\d+)", s)
        if m:
            kids = re.findall(r"'([^']*)'", m.group(1))
            to_uid, gt = m.group(2), int(m.group(3))
            hit = [r["id"] for r in rows if r["uid"] in kids and r["to_uid"] == to_uid
                   and r["msn_type"] == 1 and r["id"] > gt]
            return str(max(hit)) if hit else "0"
        m = re.search(r"ifnull\(max\(id\),0\) from xinmeng_kefu_log where uid='([^']+)' and to_uid in \(([^)]*)\) and msn_type=1", s)
        if m:
            cust = m.group(1)
            kids = re.findall(r"'([^']*)'", m.group(2))
            hit = [r["id"] for r in rows if r["uid"] == cust and r["to_uid"] in kids and r["msn_type"] == 1]
            return str(max(hit)) if hit else "0"
        return ""

    def ws_send(cfg, uid, content, msg_type=1, other=None):
        flags["sent"].append({"uid": str(uid), "msn": content, "type": int(msg_type)})
        if flags["ws_fail"]:
            return False, "ws down"
        add_outbound(uid, content, ts=flags.get("now_ts", time.time()))
        return True, "ok-stub"

    kw = types.ModuleType("kefu_watch")
    kw.BASE = td
    kw.ST_DIR = st
    kw.PAUSE_FILE = os.path.join(st, "pause")
    kw.EVT_DIR = os.path.join(td, "events")
    kw.now_str = lambda: _fmt(flags.get("now_ts", time.time()))
    kw.esc = lambda s: str(s).replace("\\", "\\\\").replace("'", "\\'")

    def _load_json(path, default=None):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return json.loads(json.dumps(default)) if default is not None else None

    def _save_json(path, data, mode=0o600):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        try:
            os.chmod(path, mode)
        except Exception:
            pass

    kw.load_json = _load_json
    kw.save_json = _save_json
    kw.db_query = db_query
    kw.ws_send = ws_send
    kw.load_cfg = lambda: {"db": "monkm", "webhook": {"type": "serverchan-skill"}}
    kw.load_kefu_ids = lambda db="monkm": ["k1"]
    kw.push_via_serverchan_skill = lambda *a, **k: True
    kw.describe = lambda msn, t=1: str(msn)
    kw.ts2str = lambda ts: _fmt(ts)

    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    names = ["kefu_watch", "soothe", "sla_engine", "kefu_duty", "kefu_ai", "queue_sla",
             "complain_queue", "push_fmt", "ai", "ai.engine", "ai.aftersale",
             "ai.datatools", "ai.deepseek"]
    saved = {n: sys.modules.pop(n, None) for n in names}
    try:
        sys.modules["kefu_watch"] = kw
        # kefu_duty 的投诉同步不在本测范围：stub 掉 complain_queue（同 _test_panel_hq）
        cq = types.ModuleType("complain_queue")
        cq.sync_from_db = lambda now=None, dry_run=False: {"ok": True, "open": 0, "backlog_open": 0, "new": [], "closed": []}
        cq.counts = lambda now=None: {"open": 0, "backlog_open": 0, "overdue_first": 0, "overdue_claim": 0}
        cq.backlog_summary = lambda now=None: ""
        sys.modules["complain_queue"] = cq
        import soothe
        assert soothe.ST == st if hasattr(soothe, "ST") else True

        def mk(uid, msg_id, seen, risk="normal", status="unclaimed", assignee="", **extra):
            e = {"uid": uid, "kind": "transfer", "reason": "r", "last_msg": "客户原话",
                 "first_msg": "客户原话", "msg_id": int(msg_id), "ts": float(seen),
                 "seen_ts": float(seen), "at": _fmt(seen), "state": "open",
                 "tier": 0, "last_push_ts": 0, "last_reply_ts": 0, "replies": 0,
                 "owner_role": "客服售后", "status": status, "assignee": assignee,
                 "source": "ai_transfer", "risk": risk, "needs_owner_decision": False,
                 "owner_summary": "", "claimed_at": "",
                 "created_at": _fmt(seen), "updated_at": _fmt(seen),
                 "first_due_at": _fmt(seen + (300 if risk == "money" else 600)),
                 "escalate_at": _fmt(seen + 1800),
                 "last_customer_msg_at": _fmt(seen), "last_agent_reply_at": "",
                 "escalate_level": 0, "last_actor": "", "lock_ver": 0}
            e.update(extra)
            return e

        def call(uid, e, now, **kw2):
            flags["now_ts"] = now
            kw2.setdefault("kefu_ids", ["k1"])
            kw2.setdefault("sleep_fn", lambda s: None)
            return soothe.soothe_if_due({}, uid, e, now=now, **kw2)

        # ---------------- 话术定稿 + 开关默认开启/可热关闭
        assert soothe.SOOTHE_TEXT == TEXT and TEXT == soothe.SOOTHE_TEXT
        for bad in ("退款", "换货", "赔偿", "马上", "立即"):
            assert bad not in TEXT, bad
        s0 = soothe.settings({})
        assert s0["enabled"] is True and s0["due_normal"] == 600 and s0["due_money"] == 300
        assert s0["min_interval"] == 900 and s0["daily_max"] == 3, s0
        for off in (False, "false", "0", "off", "no", "关闭"):
            assert soothe.soothe_enabled({"auto_soothe_enabled": off}) is False, off
        cfgp = os.path.join(td, "ai", "config.json")
        with open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"auto_soothe_enabled": False, "auto_soothe_daily_max": 2}, f)
        assert soothe.soothe_enabled() is False and soothe.settings()["daily_max"] == 2
        os.unlink(cfgp)
        assert soothe.settings()["enabled"] is True
        print("SOOTHE_CONFIG_OK")

        # ---------------- 开关关闭不发
        now = _ts(10, 0)
        c1 = add_customer("u1", ts=now - 900)
        e1 = mk("u1", c1, now - 15 * 60)
        snap1 = json.dumps(e1, ensure_ascii=False, sort_keys=True)
        flags["sent"][:] = []
        r = call("u1", e1, now, acfg={"auto_soothe_enabled": False})
        assert r["status"] == "disabled" and r["ok"] is False and not flags["sent"]
        assert json.dumps(e1, ensure_ascii=False, sort_keys=True) == snap1
        print("SOOTHE_DISABLED_OK")

        # ---------------- 首响 due：普通 10m / 资金或待店主决策 5m
        e2 = mk("u2", add_customer("u2", ts=now - 540), now - 9 * 60)
        r = call("u2", e2, now)
        assert r["status"] == "not_due" and r["risk"] == "normal" and r["due_in"] > 0, r
        e2m = mk("u2m", add_customer("u2m", ts=now - 240), now - 4 * 60, risk="money")
        r = call("u2m", e2m, now)
        assert r["status"] == "not_due" and r["risk"] == "money", r
        # 资金 due 5m（dry_run 不发送）
        e2m2 = mk("u2m2", add_customer("u2m2", ts=now - 300), now - 5 * 60, risk="money")
        flags["sent"][:] = []
        r = call("u2m2", e2m2, now, dry_run=True)
        assert r["status"] == "dry_run" and r["risk"] == "money" and not flags["sent"], r
        # needs_owner_decision 也按资金档 5m
        e2n = mk("u2n", add_customer("u2n", ts=now - 300), now - 5 * 60, risk="normal", needs_owner_decision=True)
        r = call("u2n", e2n, now, dry_run=True)
        assert r["status"] == "dry_run" and r["risk"] == "money", r
        # 普通恰好 10m 可发（dry_run）
        e2d = mk("u2d", add_customer("u2d", ts=now - 600), now - 600)
        r = call("u2d", e2d, now, dry_run=True)
        assert r["status"] == "dry_run" and r["risk"] == "normal", r
        # dry_run 不落状态/不写 sent/不写审计
        assert "soothe_count" not in e2d and not os.path.exists(os.path.join(st, "ai_sent_ids.json"))
        print("SOOTHE_DUE_OK")

        # ---------------- 急停 state/pause
        open(os.path.join(st, "pause"), "w").close()
        e3 = mk("u3", add_customer("u3", ts=now - 1800), now - 1800, risk="money")
        flags["sent"][:] = []
        r = call("u3", e3, now)
        assert r["status"] == "paused" and not flags["sent"], r
        os.unlink(os.path.join(st, "pause"))
        print("SOOTHE_PAUSE_OK")

        # ---------------- 时段：工作时段 09:00–23:00 正常；夜间仅资金类
        n2 = _ts(2, 0)
        e4n = mk("u4n", add_customer("u4n", ts=n2 - 1800), n2 - 1800, risk="normal")
        flags["sent"][:] = []
        r = call("u4n", e4n, n2)
        assert r["status"] == "night" and not flags["sent"] and "soothe_count" not in e4n, r
        e4m = mk("u4m", add_customer("u4m", ts=n2 - 1800), n2 - 1800, risk="money")
        r = call("u4m", e4m, n2)
        assert r["ok"] is True and r["status"] == "sent" and len(flags["sent"]) == 1, r
        for hh, mm, risk, can in ((8, 59, "normal", False), (9, 0, "normal", True),
                                  (22, 59, "normal", True), (23, 0, "normal", False),
                                  (23, 30, "money", True), (0, 30, "normal", False)):
            t = _ts(hh, mm)
            ek = mk("uh", add_customer("uh", ts=t - 3600), t - 3600, risk=risk)
            rr = call("uh", ek, t, dry_run=True)
            assert (rr["status"] == "dry_run") is can, (hh, mm, risk, rr)
        print("SOOTHE_NIGHT_OK")

        # ---------------- 已有客服侧出站（人工/AI 都算）不再安抚；DB 失败保守跳过
        now3 = _ts(11, 0)
        c5 = add_customer("u5", ts=now3 - 1800)
        add_outbound("u5", "人工已回复", ts=now3 - 600)
        e5 = mk("u5", c5, now3 - 1800)
        flags["sent"][:] = []
        r = call("u5", e5, now3)
        assert r["status"] == "skip" and r["reason"] == "agent_replied" and not flags["sent"], r
        # AI 自己发的（已记 ai_sent_ids）同样算出站 → 不重复安抚
        c5b = add_customer("u5b", ts=now3 - 1800)
        ai_row = add_outbound("u5b", "AI 已回复", ts=now3 - 900)
        _save_json(os.path.join(st, "ai_sent_ids.json"), {"ids": [str(ai_row)]})
        e5b = mk("u5b", c5b, now3 - 1800)
        r = call("u5b", e5b, now3)
        assert r["status"] == "skip" and r["reason"] == "agent_replied", r
        os.unlink(os.path.join(st, "ai_sent_ids.json"))
        # DB 失败 → 保守跳过
        c5c = add_customer("u5c", ts=now3 - 1800)
        e5c = mk("u5c", c5c, now3 - 1800)
        flags["db_fail"] = True
        r = call("u5c", e5c, now3)
        flags["db_fail"] = False
        assert r["status"] == "skip" and r["reason"] == "db_unavailable", r
        # 队列缺失 msg_id 时只读回查 DB
        c5d = add_customer("u5d", ts=now3 - 1800)
        e5d = mk("u5d", 0, now3 - 1800)
        r = call("u5d", e5d, now3, dry_run=True)
        assert r["status"] == "dry_run" and r["msg_id"] == c5d, r
        print("SOOTHE_OUTBOUND_OK")

        # ---------------- 发送失败不记账，下一轮可重试
        now4 = _ts(12, 0)
        c6 = add_customer("u6", ts=now4 - 1800)
        e6 = mk("u6", c6, now4 - 1800)
        flags["sent"][:] = []
        flags["ws_fail"] = True
        r = call("u6", e6, now4)
        flags["ws_fail"] = False
        assert r["status"] == "failed" and "ws down" in r.get("error", ""), r
        assert "soothe_count" not in e6 and not os.path.exists(os.path.join(st, "ai_sent_ids.json"))
        aud = os.path.join(td, "ai", "audit")
        assert not any("u6" in open(os.path.join(aud, f), encoding="utf-8").read()
                       for f in os.listdir(aud) if f.endswith(".jsonl"))
        r = call("u6", e6, now4 + 60)
        assert r["ok"] is True and r["status"] == "sent" and r["count"] == 1 and r["log_id"] > c6, r
        print("SOOTHE_FAIL_RETRY_OK")

        # ---------------- 成功记账 + 同消息最多 1 条 + 15m 间隔 + 24h 最多 3 条 + 窗口过期
        now5 = _ts(13, 0)
        c7 = add_customer("u7", ts=now5 - 900)
        e7 = mk("u7", c7, now5 - 900, status="claimed", assignee="op1", lock_ver=3,
                tier=1, escalate_level=1)
        immutable = {k: e7[k] for k in ("status", "assignee", "lock_ver", "tier", "escalate_level",
                                        "risk", "owner_role", "state", "ts", "msg_id", "reason")}
        flags["sent"][:] = []
        r = call("u7", e7, now5)
        assert r["ok"] and r["status"] == "sent" and r["count"] == 1 and r["recorded"] is True, r
        lid1 = r["log_id"]
        assert len(flags["sent"]) == 1 and flags["sent"][0] == {"uid": "u7", "msn": TEXT, "type": 1}
        assert {k: e7[k] for k in immutable} == immutable, (e7, immutable)
        assert e7["soothe_count"] == 1 and e7["last_soothe_ts"] == int(now5)
        assert e7["last_soothe_msg_id"] == lid1 and e7["soothe_msg_id"] == c7
        assert e7["soothe_hist"] == [int(now5)]
        sent_doc = json.load(open(os.path.join(st, "ai_sent_ids.json"), encoding="utf-8"))
        assert str(lid1) in sent_doc["ids"], sent_doc
        audit_lines = []
        for f in os.listdir(aud):
            if f.endswith(".jsonl"):
                audit_lines += [json.loads(x) for x in open(os.path.join(aud, f), encoding="utf-8") if x.strip()]
        rec7 = [x for x in audit_lines if x.get("action") == "soothe" and x.get("uid") == "u7"]
        assert len(rec7) == 1 and rec7[0]["log_id"] == lid1 and rec7[0]["msg_id"] == c7, rec7
        # 同一条客户消息再跑：不再发
        r = call("u7", e7, now5 + 60)
        assert r["status"] == "skip" and r["reason"] == "same_msg" and len(flags["sent"]) == 1, r
        # 客户又发新消息（id 更大），未到 15m 间隔 → interval；到点可发第 2 条
        c7b = add_customer("u7", ts=now5 + 120)
        e7["msg_id"] = c7b
        e7["seen_ts"] = now5 + 120
        r = call("u7", e7, now5 + 120 + 600)          # now5+720：距上次 720s < 900
        assert r["status"] == "skip" and r["reason"] == "interval" and r["retry_in"] > 0, r
        r = call("u7", e7, now5 + 900)
        assert r["ok"] and r["count"] == 2 and len(flags["sent"]) == 2, r
        # 第 3 条：新客户消息 + 满 15m
        c7c = add_customer("u7", ts=now5 + 960)
        e7["msg_id"] = c7c
        e7["seen_ts"] = now5 + 960
        r = call("u7", e7, now5 + 1800)
        assert r["ok"] and r["count"] == 3 and len(e7["soothe_hist"]) == 3, r
        # 第 4 条：新消息但 24h 内已 3 条 → daily_max
        c7d = add_customer("u7", ts=now5 + 1900)
        e7["msg_id"] = c7d
        e7["seen_ts"] = now5 + 1900
        r = call("u7", e7, now5 + 2700)
        assert r["status"] == "skip" and r["reason"] == "daily_max" and r["count_24h"] == 3, r
        assert len(flags["sent"]) == 3 and e7["soothe_count"] == 3, e7
        # 24h 窗口过期后再发（新消息；第 3 条发生在 now5+1800，故到 now5+88201 三条才全部滑出窗口）
        c7e = add_customer("u7", ts=now5 + 88201 - 700)
        e7["msg_id"] = c7e
        e7["seen_ts"] = now5 + 88201 - 700
        r = call("u7", e7, now5 + 88201)
        assert r["ok"] and r["count"] == 4 and len(e7["soothe_hist"]) == 1, r
        print("SOOTHE_QUOTA_OK")

        # ---------------- 不解除 AI 让位：queue 仍在、queue_holds_ai=True、ai_in_charge=False
        hqpath = os.path.join(st, "human_queue.json")
        _save_json(hqpath, {"u7": e7})
        # 给 kefu_ai 提供最小 ai 依赖 stub（同 _test_panel_hq.test_hq_put_owner_fields）
        ai = types.ModuleType("ai")
        ai.__path__ = []
        eng = types.ModuleType("ai.engine")
        eng.VISION_PREFIX = "[图片内容] "
        eng.TRANSFER_REPLY = "这个我帮你找专人处理下 稍等一下"
        afm = types.ModuleType("ai.aftersale")
        dtm = types.ModuleType("ai.datatools")
        dsm = types.ModuleType("ai.deepseek")
        dsm.DeepSeek = object
        ai.engine, ai.aftersale, ai.datatools = eng, afm, dtm
        sys.modules["ai"] = ai
        sys.modules["ai.engine"] = eng
        sys.modules["ai.aftersale"] = afm
        sys.modules["ai.datatools"] = dtm
        sys.modules["ai.deepseek"] = dsm
        sys.modules.pop("kefu_ai", None)
        import kefu_ai as ka
        assert ka.queue_holds_ai("u7") is True, "安抚后 AI 必须继续让位"
        assert ka.ai_in_charge("u7") is False
        assert ka.our_own_reply_exists("u7", 0, {"k1"}) is False, "安抚消息不能被当成真人接管"
        assert ka.our_own_reply_exists("u7", 0, {"k1"}) is False
        assert not os.path.exists(ka.AI_AUTO), "安抚不得写 AI_AUTO"
        # 真人一回复 → our_own_reply_exists=True（仍按原逻辑销账）
        add_outbound("u7", "人工专员：已为您处理", ts=now5 + 86460)
        assert ka.our_own_reply_exists("u7", 0, {"k1"}) is True
        print("SOOTHE_YIELD_OK")

        # ---------------- kefu_duty 集成：main 每轮调用、状态落盘、重复轮不重发、真人回复销账、dry-run
        import kefu_duty as kd
        kd.sla_engine = None          # 本测只验证安抚接线；推送引擎由 _test_sla_engine 专测
        assert kd.soothe is soothe
        hqpath = os.path.join(st, "human_queue.json")
        sentfile = os.path.join(st, "ai_sent_ids.json")
        histpath = os.path.join(st, "hq_history.json")
        for p in (sentfile, histpath, os.path.join(st, "duty_notified.json")):
            if os.path.exists(p):
                os.unlink(p)
        real_now = time.time()
        c10 = add_customer("u10", ts=real_now - 1800)
        q10 = mk("u10", c10, real_now - 1800, risk="money")
        q10["first_due_at"] = _fmt(real_now - 1800 + 300)
        c11 = add_customer("u11", ts=real_now - 1800)
        add_outbound("u11", "人工已回复", ts=real_now - 600)
        q11 = mk("u11", c11, real_now - 1800, risk="money")
        _save_json(hqpath, {"u10": q10, "u11": q11})
        flags["sent"][:] = []
        old_argv = sys.argv
        sys.argv = ["kefu_duty.py"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                kd.main()
        finally:
            sys.argv = old_argv
        assert [x["uid"] for x in flags["sent"]] == ["u10"], flags["sent"]
        q_after = json.load(open(hqpath, encoding="utf-8"))
        # u11 已有人工回复 → 按原逻辑销账归档，不进入安抚
        assert set(q_after.keys()) == {"u10"}, q_after.keys()
        assert q_after["u10"]["soothe_count"] == 1 and q_after["u10"]["last_soothe_ts"] > 0, q_after["u10"]
        assert q_after["u10"]["status"] == "unclaimed" and q_after["u10"]["assignee"] == "", q_after["u10"]
        assert q_after["u10"]["lock_ver"] == 0 and q_after["u10"]["soothe_msg_id"] == c10
        hist0 = json.load(open(histpath, encoding="utf-8"))
        h11 = [x for x in hist0 if x.get("uid") == "u11"]
        assert h11 and h11[0]["closed_by"] == "human-replied" and "soothe_count" not in h11[0], h11
        todo = json.load(open(os.path.join(st, "duty_todo.json"), encoding="utf-8"))
        assert {x["uid"] for x in todo["items"]} == {"u10"}, todo
        sent_ids = [str(x) for x in json.load(open(sentfile, encoding="utf-8"))["ids"]]
        assert str(q_after["u10"]["last_soothe_msg_id"]) in sent_ids, sent_ids
        assert "soothe sent uid=u10" in buf.getvalue(), buf.getvalue()[-500:]
        # 第二轮：不重发
        buf2 = io.StringIO()
        sys.argv = ["kefu_duty.py"]
        try:
            with contextlib.redirect_stdout(buf2):
                kd.main()
        finally:
            sys.argv = old_argv
        assert len(flags["sent"]) == 1, flags["sent"]
        q2 = json.load(open(hqpath, encoding="utf-8"))
        assert q2["u10"]["soothe_count"] == 1
        # 真人回复后下一轮销账归档，安抚字段随档保留；真人仍正常销账
        add_outbound("u10", "人工专员：已为您处理", ts=time.time() + 1)
        buf3 = io.StringIO()
        sys.argv = ["kefu_duty.py"]
        try:
            with contextlib.redirect_stdout(buf3):
                kd.main()
        finally:
            sys.argv = old_argv
        q3 = json.load(open(hqpath, encoding="utf-8"))
        assert "u10" not in q3 and "u11" not in q3, q3
        hist = json.load(open(histpath, encoding="utf-8"))
        rec10 = [x for x in hist if x.get("uid") == "u10"]
        assert rec10 and rec10[0]["closed_by"] == "human-replied" and rec10[0]["soothe_count"] == 1, rec10
        assert "soothe sent" not in buf3.getvalue()
        # dry-run：命中但不发、不记账
        c12 = add_customer("u12", ts=real_now - 1800)
        q12 = mk("u12", c12, real_now - 1800, risk="money")
        _save_json(hqpath, {"u12": q12})
        flags["sent"][:] = []
        sys.argv = ["kefu_duty.py", "--dry-run"]
        buf4 = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf4):
                kd.main()
        finally:
            sys.argv = old_argv
        assert not flags["sent"], flags["sent"]
        assert "[dry-run] would soothe uid=u12" in buf4.getvalue(), buf4.getvalue()[-400:]
        q4 = json.load(open(hqpath, encoding="utf-8"))
        assert "soothe_count" not in q4["u12"], q4["u12"]
        print("SOOTHE_DUTY_OK")
        print("SOOTHE_OK")
    finally:
        for n in names:
            sys.modules.pop(n, None)
        for n, old in saved.items():
            if old is not None:
                sys.modules[n] = old
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    run()
