# -*- coding: utf-8 -*-
"""PR-B 统一升级引擎自测：时段/夜间资金规则、推送通道、投诉事件去重与重试、存量摘要、短链 next。"""
import importlib
import json
import os
import sys
import tempfile
import time
import types

NOW_DAY = 1_800_000_000.0


def _ts(h, m=0, day=1):
    return time.mktime((2027, 1, day, h, m, 0, 0, 0, -1))


def _thread(*msgs):
    return json.dumps([{"type": t, "time": ts, "content": c} for t, ts, c in msgs],
                      ensure_ascii=False)


def _row(cid, status=1, create=0, thread=None, subject="闪退无法使用", **extra):
    r = {
        "id": str(cid), "uid": "u%d" % cid, "goods_name": "商品%d" % cid,
        "goods_id": "9", "subject": subject, "ordersn": "SN%d" % cid,
        "order_id": str(100 + cid), "status": str(status),
        "create_time": str(int(create)), "update_time": str(int(create + 60)),
        "reply_time": "0", "delete_time": "0",
        "content": thread if thread is not None else _thread((0, int(create), "你好")),
    }
    r.update(extra)
    return r


def run():
    td = tempfile.mkdtemp(prefix="slae_")
    st = os.path.join(td, "state")
    os.makedirs(st, exist_ok=True)
    os.makedirs(os.path.join(td, "logs"), exist_ok=True)
    os.environ["KF_SHORT_STATE"] = st
    os.environ["KF_OPS_BASE"] = td
    os.environ["KF_AI_CONFIG"] = os.path.join(td, "no_such_ai_config.json")

    kw = types.ModuleType("kefu_watch")
    kw.ST_DIR = st
    kw.BASE = td
    kw.calls = []

    class _Claw:
        enabled = True
        result = True

        @classmethod
        def push(cls, title, body, cfg=None, tag="", magic_uid=None):
            kw.calls.append(("claw", title, body, tag))
            return bool(cls.result)

    kw.clawbot_push = _Claw

    def _sch(title, desp, options=""):
        kw.calls.append(("sch", title, desp, options))
        return True

    kw.push_via_serverchan_skill = _sch
    kw.load_cfg = lambda: {"webhook": {"type": "serverchan-skill", "clawbot": {"enabled": True}}}

    mg = types.ModuleType("magic_link")
    mg.token_ok = True
    mg.link = lambda uid, evt="", ttl=1800: ("https://kf.monshop.cn/?magic=TOK"
                                             if mg.token_ok else "")
    mg.base_url = lambda: "https://kf.monshop.cn"

    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    names = ["kefu_watch", "complain_queue", "push_fmt", "sla_engine", "magic_link"]
    saved = {n: sys.modules.pop(n, None) for n in names}
    try:
        sys.modules["kefu_watch"] = kw
        sys.modules["magic_link"] = mg
        cq = importlib.import_module("complain_queue")
        pf = importlib.import_module("push_fmt")
        se = importlib.import_module("sla_engine")
        assert se.ST == st and se.ENGINE_FILE == os.path.join(st, "sla_engine.json")

        # ---------------- 时段与夜间资金规则
        assert se.allow_push(now=_ts(10, 0), risk="normal") is True
        assert se.allow_push(now=_ts(9, 0), risk="normal") is True
        assert se.allow_push(now=_ts(8, 59), risk="normal") is False
        assert se.allow_push(now=_ts(22, 59), risk="normal") is True
        assert se.allow_push(now=_ts(23, 0), risk="normal") is False
        assert se.allow_push(now=_ts(23, 30), risk="money") is True
        assert se.allow_push(now=_ts(2, 0), risk="normal") is False
        assert se.allow_push(now=_ts(2, 0), risk="money") is True
        assert se.allow_push(now=_ts(2, 0), risk="normal", push_cfg={"night_money_only": False}) is True
        assert se.allow_push(now=_ts(2, 0), risk="normal", push_cfg={"work_start": 0, "work_end": 24}) is True
        print("WINDOW_OK")

        # ---------------- 推送通道：clawbot 为准，serverchan 停用不算送达
        open(os.path.join(st, "serverchan_disabled"), "w").close()
        kw.calls[:] = []
        _Claw.result = True
        ok, err = se.push_wechat("T1", "B1", root_cfg=kw.load_cfg())
        assert ok is True and err == "", (ok, err)
        assert [c[0] for c in kw.calls] == ["claw"], kw.calls
        kw.calls[:] = []
        _Claw.result = False
        ok, err = se.push_wechat("T2", "B2", root_cfg=kw.load_cfg())
        assert ok is False and "clawbot_false" in err, (ok, err)
        ok, err = se.push_wechat("T3", "B3", root_cfg={"webhook": {"type": "serverchan-skill", "clawbot": {"enabled": False}}})
        assert ok is False and "no_channel" in err, (ok, err)
        _Claw.result = True
        print("CHANNEL_OK")

        # ---------------- 短链与 next 安全校验 / 文案
        assert pf.safe_next("/cplt/123") == "/cplt/123"
        for bad in ("", "/", "//evil.com", "https://evil.com/x", "/cplt/1?x=1",
                    "/cplt/../x", "/\\evil", "/cplt/1#a", "/cplt/1 2", "cplt/1"):
            assert pf.safe_next(bad) == "" or bad == "/", (bad, pf.safe_next(bad))
            if bad == "/":
                continue
        url = pf.magic_short("boss", evt="cplt:123", next="/cplt/123")
        assert url.startswith("https://kf.monshop.cn/s/"), url
        code = url.rsplit("/", 1)[1]
        raw = pf.resolve(code)
        assert raw == "https://kf.monshop.cn/?magic=TOK&next=/cplt/123", raw
        u2 = pf.magic_short("boss", evt="panel")
        raw2 = pf.resolve(u2.rsplit("/", 1)[1])
        assert raw2 == "https://kf.monshop.cn/?magic=TOK" and "next=" not in raw2, raw2
        assert pf.safe_next("//evil") == ""
        url_bad = pf.magic_short("boss", evt="x", next="//evil.com")
        rawb = pf.resolve(url_bad.rsplit("/", 1)[1])
        assert "next=" not in rawb, rawb
        assert pf.cplt_link(123).startswith("https://kf.monshop.cn/s/")
        mg.token_ok = False
        assert pf.cplt_short(123) == "" and pf.cplt_link(123) == "https://kf.monshop.cn/"
        mg.token_ok = True
        item = {"cplt_id": 9, "subject": "订单退款申请", "goods_name": "年卡", "sla_class": "money",
                "risk": "money", "status": "unclaimed", "clock_ts": _ts(10, 0), "create_ts": _ts(10, 0)}
        t, b = pf.complain("claim_overdue", item, now_ts=_ts(10, 20), link="https://kf.monshop.cn/s/x")
        assert "运营店长" in t and "认领超时" in b and "订单退款申请" in b and "年卡" in b and "已等：20 分钟" in b and "https://kf.monshop.cn/s/x" in b, (t, b)
        t, b = pf.complain("l2", item, now_ts=_ts(12, 0), link="")
        assert "同步店主" in t and "L2" in b, (t, b)
        print("SHORT_AND_FMT_OK")

        # ---------------- 投影 + 引擎主流程
        # 首次同步（10:00）：1 条存量 backlog
        T0 = _ts(10, 0)
        r0 = _row(1, 1, T0 - 7200, subject="老投诉")
        out = cq.sync_from_rows([r0], [], now=T0)
        assert out["first_sync"] and cq.get_item(1, now=T0)["backlog"] is True

        # 10:01 新来 2 条非存量：10 普通 / 11 资金
        T1 = _ts(10, 1)
        r10 = _row(10, 1, T1, subject="闪退无法使用")
        r11 = _row(11, 1, T1, subject="订单退款申请",
                   thread=_thread((0, T1, "我要退款")))
        out = cq.sync_from_rows([r0, r10, r11], [], now=T1)
        m = cq.get_map(now=T1)
        assert m[10]["backlog"] is False and m[11]["backlog"] is False and m[11]["sla_class"] == "money"

        pushes = []

        def fake_push(title, body):
            pushes.append((title, body))
            return True

        # 10:02 首轮：存量摘要 1 条 + #10 new + #11 new；backlog #1 不推
        res = se.process_all(now=_ts(10, 2), push_fn=fake_push, cfg=kw.load_cfg(),
                             push_cfg={"work_start": 9, "work_end": 23, "retry_max": 3})
        assert res["summary"]["status"] == "sent" and res["summary"]["attempts"] == 1, res
        assert len(pushes) == 3, [p[0] for p in pushes]
        assert pushes[0][0].startswith("[投诉存量汇总] 上线时未结 1 条"), pushes[0][0]
        titles = [p[0] for p in pushes[1:]]
        assert any("投诉#10" in x and "[投诉新单]" in x for x in titles), titles
        assert any("投诉#11" in x and "资金/争议" in x for x in titles), titles
        m = cq.get_map(now=_ts(10, 2))
        assert m[10]["notified_levels"] == ["new"] and m[11]["notified_levels"] == ["new"]
        assert m[1]["notified_levels"] == [] and m[1]["push_state"] == {}
        stj = json.load(open(se.ENGINE_FILE, encoding="utf-8"))
        assert stj["summary"]["st"] == "sent" and "10" not in stj["session"]

        # 重复轮次：不重复推
        pushes[:] = []
        res = se.process_all(now=_ts(10, 3), push_fn=fake_push, cfg=kw.load_cfg(),
                             push_cfg={"work_start": 9, "work_end": 23, "retry_max": 3})
        assert pushes == [] and res["counts"]["pushed"] == 0, res["counts"]
        print("NEW_AND_SUMMARY_OK")

        # 10:20（普通 10 分首响 / 15 分认领均到期）：#10 取最高档 claim_overdue → 运营店长，first_overdue 记 covered
        pushes[:] = []
        res = se.process_all(now=_ts(10, 20), push_fn=fake_push, cfg=kw.load_cfg(),
                             push_cfg={"work_start": 9, "work_end": 23, "retry_max": 3})
        got = {r["ticket_id"]: r["event"] for r in (res["complains"]["pushed"] or [])}
        assert got.get("cplt:10") == "claim_overdue", res["complains"]
        assert got.get("cplt:11") == "claim_overdue", res["complains"]  # 资金同样 20 分已过
        assert res["summary"].get("skip") is True
        m = cq.get_map(now=_ts(10, 20))
        assert m[10]["notified_levels"] == ["new", "claim_overdue"], m[10]["notified_levels"]
        assert m[10]["push_state"]["first_overdue"]["st"] == "covered", m[10]["push_state"]
        assert any("运营店长" in t and "投诉#10" in t for t, _ in pushes), pushes
        print("CLAIM_OVERDUE_OK")

        # 10:35 L1 → 运营店长
        pushes[:] = []
        res = se.process_all(now=_ts(10, 35), push_fn=fake_push, cfg=kw.load_cfg(),
                             push_cfg={"work_start": 9, "work_end": 23, "retry_max": 3})
        m = cq.get_map(now=_ts(10, 35))
        assert m[10]["notified_levels"][-1] == "l1", m[10]["notified_levels"]
        assert any("L1" in t and "运营店长" in t and "投诉#10" in t for t, _ in pushes), pushes
        print("L1_OK")

        # 夜间 23:30：普通新单顺延；资金新单立即推（23:35 时资金认领 10 分未到，只推 new）
        Tn = _ts(23, 30)
        r13 = _row(13, 1, Tn, subject="闪退无法使用")
        r14 = _row(14, 1, Tn, subject="重复扣款了",
                   thread=_thread((0, Tn, "重复扣款")))
        cq.sync_from_rows([r0, r10, r11, r13, r14], [], now=Tn)
        pushes[:] = []
        night_cfg = {"work_start": 9, "work_end": 23, "retry_max": 3}
        res = se.process_all(now=_ts(23, 35), push_fn=fake_push, cfg=kw.load_cfg(), push_cfg=night_cfg)
        pushed_tickets = {r["ticket_id"] for r in (res["complains"]["pushed"] or [])}
        deferred = {r["ticket_id"] for r in (res["complains"]["deferred"] or [])}
        assert "cplt:14" in pushed_tickets and "cplt:13" not in pushed_tickets, (pushed_tickets, deferred)
        assert "cplt:13" in deferred, deferred
        m = cq.get_map(now=_ts(23, 35))
        assert m[13]["push_state"] == {} and m[14]["notified_levels"] == ["new"], (m[13]["push_state"], m[14]["notified_levels"])
        # 夜间：只放行资金类事件（#11 资金 L2 到期可推），普通类事件（#10/#13 升级档）只能顺延
        pushes[:] = []
        res = se.process_all(now=_ts(23, 38), push_fn=fake_push, cfg=kw.load_cfg(), push_cfg=night_cfg)
        night_pushed = res["complains"]["pushed"] or []
        assert night_pushed and all(r["risk"] == "money" for r in night_pushed), night_pushed
        assert len(res["complains"]["deferred"]) >= 1, res["counts"]
        # 次日 09:05 工作时段：普通 #13 的 new 补推；#14 资金 L1/L2 也已到期
        pushes[:] = []
        res = se.process_all(now=_ts(9, 5, day=2), push_fn=fake_push, cfg=kw.load_cfg(), push_cfg=night_cfg)
        m = cq.get_map(now=_ts(9, 5, day=2))
        assert "new" in m[13]["notified_levels"] or m[13]["notified_levels"], m[13]["notified_levels"]
        assert m[14]["notified_levels"], m[14]["notified_levels"]
        print("NIGHT_OK")

        # 失败重试：11:00 新单 #16，连推 3 次失败 → failed 标红，之后不再重试
        T2 = _ts(11, 0)
        r16 = _row(16, 1, T2, subject="闪退无法使用")
        cq.sync_from_rows([r0, r10, r11, r13, r14, r16], [], now=T2)
        fails = []

        def bad_push(title, body):
            fails.append(title)
            return False, "clawbot_false"

        for i, t in enumerate((_ts(11, 1), _ts(11, 2), _ts(11, 3))):
            res = se.process_all(now=t, push_fn=bad_push, cfg=kw.load_cfg(), push_cfg=night_cfg)
            it16 = cq.get_item(16, now=t)
            assert it16["push_state"]["new"]["a"] == i + 1, it16["push_state"]
            if i < 2:
                assert it16["push_state"]["new"]["st"] == "retry", it16["push_state"]
            else:
                assert it16["push_state"]["new"]["st"] == "failed", it16["push_state"]
        it16 = cq.get_item(16, now=_ts(11, 4))
        assert it16["push_failed"] == ["new"] and it16["push_fail"] == 1 and it16["push_retrying"] == []
        assert it16["notified_levels"] == [], it16["notified_levels"]
        cn = cq.counts(now=_ts(11, 4))
        assert cn["push_failed"] >= 1, cn
        nfail = len(fails)
        res = se.process_all(now=_ts(11, 5), push_fn=bad_push, cfg=kw.load_cfg(), push_cfg=night_cfg)
        assert len(fails) == nfail, "failed 事件不应继续重试"
        assert cq.get_item(16, now=_ts(11, 5))["push_state"]["new"]["st"] == "failed"
        print("RETRY_FAIL_RED_OK")

        # 急停：state/pause 存在时整轮跳过
        with open(os.path.join(st, "pause"), "w") as f:
            f.write("1")
        pushes[:] = []
        res = se.process_all(now=_ts(11, 6), push_fn=fake_push, cfg=kw.load_cfg(), push_cfg=night_cfg)
        assert res.get("paused") is True and pushes == [], res
        os.remove(os.path.join(st, "pause"))
        print("PAUSE_OK")

        # due_events：挂起跟进 / 待店主决策 / backlog / 已结
        assert se.due_events({"status": "unclaimed", "backlog": True, "overdue_first": True}) == []
        assert se.due_events({"status": "closed", "overdue_first": True}) == []
        ev = se.due_events({"status": "claimed", "sla_mode": "suspended", "stale_overdue": True,
                            "needs_owner_decision": False})
        assert ev == ["stale_due", "new"], ev
        ev = se.due_events({"status": "waiting_owner", "sla_mode": "first_reply", "level_now": 2,
                            "overdue_first": True, "overdue_claim": False,
                            "needs_owner_decision": True})
        assert set(ev) == {"waiting_owner", "first_overdue", "l1", "l2", "new"}, ev
        print("DUE_EVENTS_OK")

        # 会话待办 push_session：夜间普通顺延 / 白天成功 / 失败重试到 failed / forget
        r = se.push_session("u9", 1, "T", "B", risk="normal", now=_ts(23, 30), push_fn=fake_push,
                            push_cfg=night_cfg, root_cfg=kw.load_cfg())
        assert r.get("deferred") and not r.get("ok"), r
        pushes[:] = []
        r = se.push_session("u9", 1, "T", "B", risk="normal", now=_ts(9, 10, day=2), push_fn=fake_push,
                            push_cfg=night_cfg, root_cfg=kw.load_cfg())
        assert r["ok"] and r["status"] == "sent" and len(pushes) == 1, r
        r = se.push_session("u9", 1, "T", "B", risk="normal", now=_ts(9, 11, day=2), push_fn=fake_push,
                            push_cfg=night_cfg, root_cfg=kw.load_cfg())
        assert r.get("skip") and r["ok"], r
        for i in range(3):
            r = se.push_session("u8", 2, "T", "B", risk="normal", now=_ts(9, 10 + i, day=2),
                                push_fn=bad_push, push_cfg=night_cfg, root_cfg=kw.load_cfg())
            assert r["status"] == ("failed" if i == 2 else "retry"), r
        r = se.push_session("u8", 2, "T", "B", risk="normal", now=_ts(9, 20, day=2),
                            push_fn=fake_push, push_cfg=night_cfg, root_cfg=kw.load_cfg())
        assert r.get("skip") and r["status"] == "failed", r
        assert se.forget_session("u8") is True and se.forget_session("u8") is False
        stj = json.load(open(se.ENGINE_FILE, encoding="utf-8"))
        assert "u8" not in stj["session"] and stj["session"]["u9"]["l1"]["st"] == "sent", stj["session"]
        # 夜间资金会话：立即推
        r = se.push_session("u7", 2, "T", "B", risk="money", now=_ts(23, 30), push_fn=fake_push,
                            push_cfg=night_cfg, root_cfg=kw.load_cfg())
        assert r["ok"] and r["status"] == "sent", r
        print("SESSION_PUSH_OK")

        print("SLA_ENGINE_OK")
    finally:
        for n in names:
            sys.modules.pop(n, None)
            if saved.get(n) is not None:
                sys.modules[n] = saved[n]
        for k in ("KF_SHORT_STATE", "KF_OPS_BASE", "KF_AI_CONFIG"):
            os.environ.pop(k, None)
        import shutil
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    run()
