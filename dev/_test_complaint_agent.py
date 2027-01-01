# -*- coding: utf-8 -*-
"""PR-C 自测：BOT 投诉 feed/认领/进度脱敏 + 签名 webhook 唤醒（去重/重试/夜间/配置）。"""
import hashlib
import hmac
import importlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types


def _ts(h, m=0, day=1):
    return time.mktime((2027, 1, day, h, m, 0, 0, 0, -1))


def _thread(*msgs):
    return json.dumps([{"type": t, "time": ts, "content": c} for t, ts, c in msgs],
                      ensure_ascii=False)


def _row(cid, status=1, create=0, thread=None, subject="登录闪退", **extra):
    r = {
        "id": str(cid), "uid": "u%d" % cid, "goods_name": "商品%d" % cid,
        "goods_id": "9", "subject": subject, "ordersn": "SN%d" % cid,
        "order_id": str(100 + cid), "status": str(status),
        "create_time": str(int(create)), "update_time": str(int(create + 30)),
        "reply_time": "0", "delete_time": "0",
        "content": thread if thread is not None else _thread((0, int(create), "打不开")),
    }
    r.update(extra)
    return r


def run():
    td = tempfile.mkdtemp(prefix="cplta_")
    st = os.path.join(td, "state")
    os.makedirs(st, exist_ok=True)
    os.makedirs(os.path.join(td, "logs"), exist_ok=True)
    os.environ["KF_CPLT_STATE_DIR"] = st
    os.environ["KF_SHORT_STATE"] = st
    os.environ["KF_OPS_BASE"] = td
    os.environ["KF_AI_CONFIG"] = os.path.join(td, "no_such_ai.json")

    kw = types.ModuleType("kefu_watch")
    kw.ST_DIR = st
    kw.BASE = td
    kw.cfg = {"webhook": {"type": "serverchan-skill", "clawbot": {"enabled": True}}}

    def _load_json(path, default=None):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    def _save_json(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp.%s" % threading.get_ident()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)

    kw.load_json = _load_json
    kw.save_json = _save_json
    kw.load_cfg = lambda: kw.cfg
    kw.now_str = lambda: "2027-01-01 10:00:00"
    kw.esc = lambda s: str(s)
    kw.load_kefu_ids = lambda *a, **k: []
    kw.db_query = lambda *a, **k: ""
    kw.push_via_serverchan_skill = lambda *a, **k: True

    class _Claw:
        @staticmethod
        def push(title, body, cfg=None, tag="", magic_uid=None):
            return True

    kw.clawbot_push = _Claw

    base = types.ModuleType("panel_common")
    base.BASE = td
    base.ST = st
    base.kw = kw
    base._WLOCK = threading.RLock()
    base.HUMAN_Q = os.path.join(st, "human_queue.json")
    base.AI_SILENCE = os.path.join(st, "ai_silence.json")
    base.AI_AUTO = os.path.join(st, "ai_auto.json")
    base.AI_RELEASE = os.path.join(st, "ai_release.json")
    base.HQ_HIST = os.path.join(st, "hq_history.json")

    mg = types.ModuleType("magic_link")
    mg.link = lambda uid, evt="", ttl=1800: "https://kf.monshop.cn/?magic=TOK"
    mg.base_url = lambda: "https://kf.monshop.cn"

    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    names = ["kefu_watch", "panel_common", "complain_queue", "panel_hq",
             "push_fmt", "sla_engine", "magic_link"]
    saved = {n: sys.modules.pop(n, None) for n in names}
    try:
        sys.modules["kefu_watch"] = kw
        sys.modules["panel_common"] = base
        sys.modules["magic_link"] = mg
        cq = importlib.import_module("complain_queue")
        phq = importlib.import_module("panel_hq")
        se = importlib.import_module("sla_engine")
        import push_fmt  # noqa: F401

        T = _ts(10, 0, day=1)
        # ---------------- 投影：首轮存量 1-5（5 之后关闭），二轮新增 6 普通 / 7 资金 / 8 普通（由 BOT 认领）
        r = {}
        r[1] = _row(1, 1, T - 3600, subject="闪退")
        r[2] = _row(2, 1, T - 1800, subject="账号问题 13800001111 订单 S1234567890",
                    thread=_thread((0, T - 1800, "手机13800001111 订单S1234567890 打不开")))
        r[3] = _row(3, 1, T - 900, subject="订单退款申请",
                    thread=_thread((0, T - 900, "我要退款")))
        r[4] = _row(4, 1, T - 600, subject="登录闪退")
        r[5] = _row(5, 1, T - 300, subject="登录闪退")
        out = cq.sync_from_rows([r[i] for i in range(1, 6)], [], now=T)
        assert out["first_sync"] and out["backlog"] == 5, out

        T1 = T + 1
        r[6] = _row(6, 1, T1, subject="登录闪退 13800001111",
                    thread=_thread((0, T1, "验证码123456 手机13800001111 登录闪退")))
        r[7] = _row(7, 1, T1, subject="订单退款申请",
                    thread=_thread((0, T1, "重复扣款了 我要退款")))
        r[8] = _row(8, 1, T1, subject="无法下载 订单S1234567890")
        cq.sync_from_rows([r[i] for i in (1, 2, 3, 4, 6, 7, 8)],
                          [{"id": "5", "status": "3", "delete_time": "0"}], now=T1)
        m = cq.get_map(now=T1)
        assert m[6]["backlog"] is False and m[7]["risk"] == "money" and m[8]["status"] == "unclaimed"
        # 脱敏保存：投影里只有脱敏后的 last_msg_masked，不存原文
        assert "13800001111" not in m[6]["last_msg_masked"] and m[6]["last_msg_masked"], m[6]["last_msg_masked"]
        assert "123456" not in m[6]["last_msg_masked"], m[6]["last_msg_masked"]

        # ---------------- BOT feed：脱敏 + 合并会话待办
        _save_json(base.HUMAN_Q, {"u1": {"uid": "u1", "status": "unclaimed", "ts": time.time() - 300,
                                         "last_msg": "手机 13800001111 在吗"}})
        feed = phq.list_agent_tasks()
        # 默认不带存量：会话1 + 新投诉3（6/7/8；5已关闭，1-4存量不返回）
        assert feed["ok"] and feed["total"] == 1 + 3, feed["total"]
        by_t = {x["ticket_id"]: x for x in feed["items"]}
        assert by_t["uid:u1"]["ticket_type"] == "session" and by_t["uid:u1"]["uid"] == "u1"
        c6 = by_t["cplt:6"]
        assert c6["ticket_type"] == "complain" and c6["cplt_id"] == 6 and c6["uid"] == ""
        assert c6["backlog"] is False and c6["status"] == "unclaimed" and c6["owner_role"] == "客服售后"
        assert "13800001111" not in c6["subject_masked"] and "SN6" not in json.dumps(c6, ensure_ascii=False)
        assert "ordersn" not in c6 and "uid\": \"u6" not in json.dumps(c6, ensure_ascii=False)
        assert "13800001111" not in c6["last_msg_masked"] and "123456" not in c6["last_msg_masked"]
        assert c6["first_due_at"] and c6["claim_due_at"] and "escalate_level" in c6 and "lock_ver" in c6
        assert "cplt:1" not in by_t and "cplt:5" not in by_t
        c7 = by_t["cplt:7"]
        assert c7["risk"] == "money" and c7["sla_class"] == "money"
        # include_backlog=1 才带出存量；已关闭(5)永不返回
        fall = phq.list_agent_tasks(include_backlog=True)
        by_all = {x["ticket_id"]: x for x in fall["items"]}
        assert fall["total"] == 1 + 7 and by_all["cplt:1"]["backlog"] is True and "cplt:5" not in by_all
        assert phq.list_agent_tasks(ticket_type="complain")["total"] == 3
        assert phq.list_agent_tasks(ticket_type="complain", include_backlog="1")["total"] == 7
        assert all(x["ticket_type"] == "complain" for x in phq.list_agent_tasks(ticket_type="complain")["items"])
        assert phq.list_agent_tasks(ticket_type="session")["total"] == 1
        assert phq.list_agent_tasks(status="unclaimed", ticket_type="complain")["total"] == 3
        assert phq.list_agent_tasks(status="unclaimed", ticket_type="complain", include_backlog=True)["total"] == 7
        assert phq.list_agent_tasks(status="unclaimed", assignee="").get("ok")
        print("FEED_OK")

        # ---------------- BOT 认领/进度：ticket_id 路由 + 固定 actor + 脱敏返回 + lock_ver
        cl = phq.agent_claim("", lock_ver=0, ticket_id="cplt:6")
        assert cl["ok"] and cl["ticket_type"] == "complain" and cl["ticket_id"] == "cplt:6", cl
        it = cl["item"]
        assert it["status"] == "claimed" and it["assignee"] == "客服售后" and it["lock_ver"] == 1
        assert it["ticket_type"] == "complain" and it["uid"] == "" and "ordersn" not in it
        assert "13800001111" not in json.dumps(it, ensure_ascii=False)
        idem = phq.agent_claim("cplt:6", lock_ver=1)
        assert idem["ok"] and idem.get("idempotent") is True, idem
        bad = phq.agent_claim("", lock_ver=0, ticket_id="cplt:6")
        assert not bad["ok"] and bad.get("conflict") and bad["ticket_id"] == "cplt:6", bad
        assert "ordersn" not in bad["item"] and bad["item"]["uid"] == ""
        assert "13800001111" not in json.dumps(bad, ensure_ascii=False)
        nolock = phq.agent_claim("", lock_ver=None, ticket_id="cplt:7")
        assert not nolock["ok"] and nolock.get("conflict"), nolock
        pg = phq.agent_progress("", lock_ver=1, status="waiting_owner",
                                note="客户电话13800001111 要求退款",
                                owner_summary="订单 S1234567890 申请退款", risk="money",
                                ticket_id="cplt:6")
        assert pg["ok"] and pg["item"]["status"] == "waiting_owner", pg
        assert pg["item"]["needs_owner_decision"] is True and pg["item"]["lock_ver"] == 2
        assert "13800001111" not in pg["item"]["note_masked"]
        assert "S1234567890" not in pg["item"]["owner_summary_masked"]
        assert pg["item"]["owner_summary_masked"] and pg["item"]["risk"] == "money"
        closed = phq.agent_progress("", lock_ver=2, status="closed", ticket_id="cplt:6")
        assert not closed["ok"] and closed["error"] == "invalid status", closed
        back = phq.agent_progress("", lock_ver=2, status="claimed", ticket_id="cplt:6")
        assert not back["ok"] and back["error"] == "invalid transition", back
        badrisk = phq.agent_progress("", lock_ver=2, risk="bogus", ticket_id="cplt:6")
        assert not badrisk["ok"] and badrisk["error"] == "invalid risk", badrisk
        conf = phq.agent_progress("", lock_ver=1, note="x", ticket_id="cplt:6")
        assert not conf["ok"] and conf.get("conflict") and "ordersn" not in conf["item"], conf
        # 普通会话 uid 仍走原路径（向后兼容）
        scl = phq.agent_claim("u1", lock_ver=0)
        assert scl["ok"] and scl["item"]["uid"] == "u1" and scl["item"]["status"] == "claimed", scl
        assert "ticket_type" not in scl or scl.get("ticket_type") != "complain"
        # hq_audit 记录投诉认领/进度（脱敏）
        audit = []
        with open(os.path.join(st, "hq_audit.jsonl"), encoding="utf-8") as f:
            audit = [json.loads(x) for x in f if x.strip()]
        acts = [(a.get("action"), a.get("ticket_id"), a.get("actor")) for a in audit]
        assert ("complain_claim", "cplt:6", "客服售后") in acts, acts
        assert ("complain_progress", "cplt:6", "客服售后") in acts, acts
        assert "13800001111" not in json.dumps(audit, ensure_ascii=False)
        assert "S1234567890" not in json.dumps(audit, ensure_ascii=False)
        print("AGENT_CLAIM_PROGRESS_OK")

        # ---------------- 签名 webhook 唤醒
        cfg_on = {"webhook": {"type": "serverchan-skill", "clawbot": {"enabled": True},
                              "duty_wakeup": {"enabled": True, "url": "https://openbot.example.invalid/hook/abc",
                                              "secret": "s3cr3t-test-key"}}}
        cfg_off = {"webhook": {"type": "serverchan-skill", "clawbot": {"enabled": True},
                               "duty_wakeup": {"enabled": False, "url": "", "secret": ""}}}
        cfg_bad = {"webhook": {"duty_wakeup": {"enabled": True, "url": "https://x.invalid/h", "secret": ""}}}
        night_cfg = {"work_start": 9, "work_end": 23, "retry_max": 3}
        reqs = []
        mode = {"r": 200}

        def fake_post(url, data, headers, timeout):
            reqs.append((url, data, headers, timeout))
            return mode["r"]

        # 关闭/缺配置：不发请求
        w = se.process_wakes(now=T + 120, root_cfg=cfg_off, push_cfg=night_cfg, http_post=fake_post)
        assert w["status"] == "disabled" and not reqs, w
        w = se.process_wakes(now=T + 120, root_cfg=cfg_bad, push_cfg=night_cfg, http_post=fake_post)
        assert w["status"] == "misconfigured" and not reqs, w
        # 固定签名函数校验（与 OpenBot 例一致：HMAC(secret, "<ts>.<id>.<body>")）
        body0 = '{"type":"complaint.wakeup","data":{}}'
        exp0 = hmac.new(b"s3cr3t-test-key", ("1800000000." + "a" * 32 + "." + body0).encode("utf-8"),
                        hashlib.sha256).hexdigest()
        assert se.sign_wake("s3cr3t-test-key", "1800000000", "a" * 32, body0) == exp0
        okp, errp, didp = se.post_wake("https://u.invalid", body0, "s3cr3t-test-key", ts="1800000000",
                                       delivery_id="a" * 32, http_post=fake_post)
        assert okp and errp == "" and didp == "a" * 32 and reqs[-1][2]["X-OpenBot-Signature"] == "sha256=" + exp0
        reqs[:] = []

        # 新增 9 普通（10:01）；10:02 首轮：6/8 已被 BOT 认领跳过；7 资金 + 9 普通 各发 new
        cur8 = cq.get_item(8, now=T + 60)
        c8 = phq.agent_claim("", lock_ver=cur8["lock_ver"], ticket_id="cplt:8")
        assert c8["ok"], c8
        r[9] = _row(9, 1, T + 60, subject="无法登录")
        cq.sync_from_rows([r[i] for i in (1, 2, 3, 4, 6, 7, 8, 9)], [], now=T + 60)
        w = se.process_wakes(now=T + 120, root_cfg=cfg_on, push_cfg=night_cfg, http_post=fake_post)
        assert w["status"] == "ok", w
        sent = {x["ticket_id"]: x for x in w["sent"]}
        assert set(sent) == {"cplt:7", "cplt:9"}, w
        assert len(reqs) == 2
        for url, data, headers, timeout in reqs:
            assert url == cfg_on["webhook"]["duty_wakeup"]["url"] and timeout == 8
            ts = headers["X-OpenBot-Timestamp"]
            did = headers["X-OpenBot-Delivery-Id"]
            body = data.decode("utf-8")
            assert ts.isdigit() and len(did) == 32
            exp = hmac.new(b"s3cr3t-test-key", ("%s.%s.%s" % (ts, did, body)).encode("utf-8"),
                           hashlib.sha256).hexdigest()
            assert headers["X-OpenBot-Signature"] == "sha256=" + exp
            assert headers["Content-Type"].startswith("application/json")
            obj = json.loads(body)
            assert obj["type"] == "complaint.wakeup"
            d = obj["data"]
            assert d["status"] == "unclaimed" and d["backlog"] is False
            assert d["ticket_id"] in ("cplt:7", "cplt:9") and d["event"] == "new"
            assert d["dedup_key"] == d["ticket_id"] + ":new"
            assert d["first_due_at"] and d["claim_due_at"] and isinstance(d["wait_min"], int)
            # 事件体不含主题/消息/客户 uid/订单号/手机号
            txt = body
            assert "13800001111" not in txt and "SN" not in txt and "subject" not in txt
            assert "退款" not in txt and "u7" not in txt and "u9" not in txt
        d7 = [json.loads(x[1].decode("utf-8"))["data"] for x in reqs if json.loads(x[1].decode("utf-8"))["data"]["ticket_id"] == "cplt:7"][0]
        assert d7["risk"] == "money" and d7["cplt_id"] == 7
        # 幂等：同事件不重复发
        reqs[:] = []
        w = se.process_wakes(now=T + 130, root_cfg=cfg_on, push_cfg=night_cfg, http_post=fake_post)
        assert not reqs and not w["sent"] and w["status"] == "ok", w
        print("WAKE_SENT_SIGN_OK")

        # 10:17：7（资金 10 分认领）和 9（普通 15 分认领）的 claim_overdue 到期 → 各再发 1 条最高档，
        # 未发的低档 first_overdue 记 covered 不补发（new 已在首轮发过）
        reqs[:] = []
        w = se.process_wakes(now=T + 17 * 60, root_cfg=cfg_on, push_cfg=night_cfg, http_post=fake_post)
        evs = {x["ticket_id"]: x["event"] for x in w["sent"]}
        assert evs == {"cplt:7": "claim_overdue", "cplt:9": "claim_overdue"}, w
        assert len(reqs) == 2
        for x in w["sent"]:
            assert x.get("covered") == ["first_overdue"], x
        stt = json.load(open(se.ENGINE_FILE, encoding="utf-8"))
        assert stt["wake"]["cplt:9:first_overdue"]["st"] == "covered", stt["wake"]
        assert stt["wake"]["cplt:9:claim_overdue"]["st"] == "sent"
        # 认领后不再唤醒
        cur9 = cq.get_item(9, now=T + 16 * 60)
        c9 = phq.agent_claim("", lock_ver=cur9["lock_ver"], ticket_id="cplt:9")
        assert c9["ok"], c9
        cur7 = cq.get_item(7, now=T + 16 * 60)
        c7 = phq.agent_claim("", lock_ver=cur7["lock_ver"], ticket_id="cplt:7")
        assert c7["ok"], c7
        reqs[:] = []
        w = se.process_wakes(now=T + 20 * 60, root_cfg=cfg_on, push_cfg=night_cfg, http_post=fake_post)
        assert not reqs and not w["sent"], w
        print("WAKE_DEDUP_COVER_OK")

        # ---------------- 夜间仅资金：day2 08:58 新建 10 普通 / 11 资金；08:59 只发 11；09:05 补发 10
        Tn = _ts(8, 58, day=2)
        rows_now = [r[i] for i in (1, 2, 3, 4, 6, 7, 8, 9)]
        r[10] = _row(10, 1, Tn, subject="无法登录")
        r[11] = _row(11, 1, Tn, subject="订单退款申请",
                     thread=_thread((0, Tn, "退款")))
        rows_now += [r[10], r[11]]
        cq.sync_from_rows(rows_now, [], now=Tn)
        reqs[:] = []
        w = se.process_wakes(now=Tn + 60, root_cfg=cfg_on, push_cfg=night_cfg, http_post=fake_post)
        assert {x["ticket_id"] for x in w["sent"]} == {"cplt:11"}, w
        assert "cplt:10" in {x["ticket_id"] for x in w["deferred"]}, w
        stt = json.load(open(se.ENGINE_FILE, encoding="utf-8"))
        assert "cplt:10:new" not in stt["wake"], stt["wake"]
        reqs[:] = []
        w = se.process_wakes(now=_ts(9, 5, day=2), root_cfg=cfg_on, push_cfg=night_cfg, http_post=fake_post)
        evs = {x["ticket_id"]: x["event"] for x in w["sent"]}
        assert evs.get("cplt:10") == "new", evs
        print("WAKE_NIGHT_OK")

        # ---------------- 失败重试 3 次 → failed 终态不再发
        Tf = _ts(10, 0, day=2)
        r[12] = _row(12, 1, Tf, subject="无法登录")
        cq.sync_from_rows(rows_now + [r[12]], [], now=Tf)
        mode["r"] = (False, "http_500")

        def _req12():
            n = 0
            for _u, _d, _h, _t in reqs:
                try:
                    if json.loads(_d.decode("utf-8")).get("data", {}).get("ticket_id") == "cplt:12":
                        n += 1
                except Exception:
                    pass
            return n

        reqs[:] = []
        for i, t in enumerate((Tf + 60, Tf + 120, Tf + 180)):
            w = se.process_wakes(now=t, root_cfg=cfg_on, push_cfg=night_cfg, http_post=fake_post)
            rec = json.load(open(se.ENGINE_FILE, encoding="utf-8"))["wake"]["cplt:12:new"]
            assert rec["a"] == i + 1, (i, rec)
            assert rec["st"] == ("failed" if i == 2 else "retry"), rec
        assert _req12() == 3, _req12()
        w = se.process_wakes(now=Tf + 240, root_cfg=cfg_on, push_cfg=night_cfg, http_post=fake_post)
        assert _req12() == 3, "failed 终态不应再重试"
        assert json.load(open(se.ENGINE_FILE, encoding="utf-8"))["wake"]["cplt:12:new"]["st"] == "failed"
        mode["r"] = 200
        print("WAKE_RETRY_FAIL_OK")

        # ---------------- process_all 集成 + pause 急停
        Tr = _ts(11, 0, day=2)
        r[13] = _row(13, 1, Tr, subject="无法登录")
        cq.sync_from_rows(rows_now + [r[12], r[13]], [], now=Tr)
        reqs[:] = []
        res = se.process_all(now=Tr + 60, cfg=cfg_on, push_cfg=night_cfg,
                             push_fn=lambda t, b: True, http_post=fake_post)
        assert res["wake"]["status"] == "ok" and any(x["ticket_id"] == "cplt:13" for x in res["wake"]["sent"]), res["wake"]
        assert res["counts"]["wake_sent"] >= 1 and res["counts"]["wake_status"] == "ok", res["counts"]
        open(os.path.join(st, "pause"), "w").close()
        reqs[:] = []
        res2 = se.process_all(now=Tr + 120, cfg=cfg_on, push_cfg=night_cfg,
                              push_fn=lambda t, b: True, http_post=fake_post)
        assert res2["paused"] is True and res2["wake"]["status"] == "paused" and not reqs, res2
        os.remove(os.path.join(st, "pause"))
        print("WAKE_PROCESS_ALL_OK")

        print("COMPLAINT_AGENT_OK")
    finally:
        for n in names:
            sys.modules.pop(n, None)
            if saved.get(n) is not None:
                sys.modules[n] = saved[n]
        for k in ("KF_CPLT_STATE_DIR", "KF_SHORT_STATE", "KF_OPS_BASE", "KF_AI_CONFIG"):
            os.environ.pop(k, None)
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    run()
