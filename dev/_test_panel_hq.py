# -*- coding: utf-8 -*-
import json, os, tempfile, shutil, importlib, sys, threading


def run():
    td = tempfile.mkdtemp(prefix="phq_")
    try:
        mod = type(sys)("panel_common")
        mod.ST = os.path.join(td, "state")
        mod.HUMAN_Q = os.path.join(mod.ST, "human_queue.json")
        mod.AI_SILENCE = os.path.join(mod.ST, "ai_transfer.json")
        mod.AI_AUTO = os.path.join(mod.ST, "ai_auto.json")
        mod.AI_RELEASE = os.path.join(mod.ST, "ai_release.json")
        mod.HQ_HIST = os.path.join(mod.ST, "hq_history.json")
        os.makedirs(mod.ST, exist_ok=True)

        class KW:
            @staticmethod
            def now_str():
                return "2026-12-22 10:00:00"
            @staticmethod
            def load_json(path, default=None):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        return json.load(f)
                except Exception:
                    return default
            @staticmethod
            def save_json(path, data):
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, path)
        mod.kw = KW
        mod._WLOCK = threading.RLock()
        sys.modules["panel_common"] = mod
        sys.modules.pop("panel_hq", None)
        phq = importlib.import_module("panel_hq")

        # unique agent read-only token file
        with open(os.path.join(mod.ST, "queue_agent_token"), "w", encoding="utf-8") as f:
            f.write("agent-token-test\n")

        # seed legacy record (missing new fields) + silence/auto markers
        media_path = "/uploads/kefu/user/123456/20261222/a1b2c3d4e5f6.png"
        mod.kw.save_json(mod.HUMAN_Q, {"1001": {
            "uid": "1001", "kind": "refund", "reason": "want refund",
            "last_msg": "phone 13800138000 card ABCD-EFGH",
            "at": "2026-12-22 09:00:00", "ts": 1,
            "media": media_path,
            "card": {"ok": True, "route": "self_service",
                     "problem": {"type": "download", "self_service": True},
                     "order": {"ordersn": "SO123456789012345", "phone": "138-0013-8000"},
                     "suggestion": "请重新下载"}}})
        mod.kw.save_json(mod.AI_SILENCE, {"1001": {"until": 9999999999}})
        mod.kw.save_json(mod.AI_AUTO, {"1001": {"on": True}})

        r = phq.list_queue()
        assert r["ok"] and r["total"] == 1
        item = r["items"][0]
        assert item["status"] == "unclaimed"
        assert item["lock_ver"] == 0
        assert item["assignee"] == ""
        assert item["kind"] == "refund"
        # legacy fields preserved
        assert item.get("created_at") == "2026-12-22 09:00:00"
        assert item.get("updated_at") == "2026-12-22 09:00:00"
        assert item.get("owner_role") == "客服售后"
        # list response must be de-identified (phone + hyphenated card code)
        dumped_list = json.dumps(r, ensure_ascii=False)
        assert "13800138000" not in dumped_list and "ABCD-EFGH" not in dumped_list
        assert "138-0013-8000" not in dumped_list and "SO123456789012345" not in dumped_list
        # hyphenated phone is fully masked (not partially)
        import hq_mask
        assert hq_mask.mask_text("138-0013-8000") == "[phone]"
        # structural fields preserved: media path and card route/type enums
        assert item["media"] == media_path
        assert item["card"]["route"] == "self_service"
        assert item["card"]["problem"]["self_service"] is True
        assert item["card"]["problem"]["type"] == "download"
        assert item["card"]["suggestion"] == "请重新下载"
        assert item["card"]["ok"] is True

        # agent token + strict-whitelist read-only feed
        assert phq.agent_token_ok("agent-token-test") is True
        assert phq.agent_token_ok("wrong-token") is False
        assert phq.agent_token_ok("") is False
        af = phq.list_agent_tasks()
        assert af["ok"] is True and af["total"] == 1, af
        ai = af["items"][0]
        expected_fields = {
            "uid", "owner_role", "status", "assignee", "kind", "source",
            "reason_masked", "last_msg_masked", "owner_summary_masked",
            "problem_type_masked", "route", "risk", "needs_owner_decision",
            "wait_min", "created_at", "updated_at", "claimed_at",
            "first_due_at", "escalate_at", "escalate_level", "lock_ver",
            "ticket_type", "ticket_id",  # PR-C：合并 feed 增加票据类型/编号（会话项 ticket_type=session）
        }
        assert set(ai.keys()) == expected_fields, sorted(ai.keys())
        assert ai["ticket_type"] == "session" and ai["ticket_id"] == "uid:1001"
        assert ai["uid"] == "1001" and ai["owner_role"] == "客服售后"
        assert ai["status"] == "unclaimed" and ai["assignee"] == ""
        assert ai["kind"] == "refund" and ai["lock_ver"] == 0
        assert ai["problem_type_masked"] == "download"
        assert ai["route"] == "self_service"
        assert ai["needs_owner_decision"] is False
        assert not any(k in ai for k in ("card", "media", "vision", "first_msg", "suggestion"))
        dumped_af = json.dumps(af, ensure_ascii=False)
        assert "13800138000" not in dumped_af and "ABCD-EFGH" not in dumped_af
        assert "138-0013-8000" not in dumped_af and "SO123456789012345" not in dumped_af
        assert media_path not in dumped_af
        assert "请重新下载" not in dumped_af
        assert phq.list_agent_tasks(status="claimed")["total"] == 0
        assert phq.list_agent_tasks(status="not-a-status")["total"] == 0

        # missing lock_ver must NOT allow claim (review finding)
        missing = phq.claim("1001", actor="op2")
        assert missing.get("conflict") is True and "lock_ver required" in str(missing.get("error"))

        # explicit wrong lock_ver also conflict
        bad = phq.claim("1001", actor="op2", lock_ver=999)
        assert bad.get("conflict") is True

        # claim sets status; agent feed can filter claimed items too
        c = phq.claim("1001", actor="op1", lock_ver=0)
        assert c["ok"] and c["item"]["status"] == "claimed" and c["item"]["assignee"] == "op1"
        assert phq.list_agent_tasks(status="claimed")["total"] == 1
        ver = c["item"]["lock_ver"]
        assert ver == 1
        # persisted queue must not keep raw sensitive legacy fields after mutation
        stored_after_claim = mod.kw.load_json(mod.HUMAN_Q, {})["1001"]
        dumped_stored = json.dumps(stored_after_claim, ensure_ascii=False)
        assert "13800138000" not in dumped_stored and "ABCD-EFGH" not in dumped_stored
        assert "138-0013-8000" not in dumped_stored and "SO123456789012345" not in dumped_stored
        assert stored_after_claim["media"] == media_path
        assert stored_after_claim["card"]["route"] == "self_service"
        assert stored_after_claim["card"]["problem"]["self_service"] is True

        # fresh lock_ver but different actor cannot hijack/release/resolve claimed item
        hijack = phq.claim("1001", actor="op2", lock_ver=ver)
        assert hijack.get("conflict") is True and hijack.get("error") == "already claimed"
        deny_rel = phq.release("1001", actor="op2", reason="x", lock_ver=ver)
        assert deny_rel.get("conflict") is True and deny_rel.get("error") == "assignee mismatch"
        deny_rs = phq.resolve("1001", actor="op2", note="x", lock_ver=ver)
        assert deny_rs.get("conflict") is True and deny_rs.get("error") == "assignee mismatch"
        deny_os = phq.owner_summary("1001", actor="op2", summary="x", lock_ver=ver)
        assert deny_os.get("conflict") is True and deny_os.get("error") == "assignee mismatch"
        cur = phq.list_queue()["items"][0]
        assert cur["assignee"] == "op1" and cur["lock_ver"] == ver

        # same-assignee release works
        rel = phq.release("1001", actor="op1", reason="handoff", lock_ver=ver)
        assert rel["ok"] and rel["item"]["status"] == "unclaimed"
        ver = rel["item"]["lock_ver"]

        # concurrent/race: two claims with same stale lock_ver -> only one wins
        results = []
        def worker(name):
            results.append(phq.claim("1001", actor=name, lock_ver=ver))
        t1 = threading.Thread(target=worker, args=("opA",))
        t2 = threading.Thread(target=worker, args=("opB",))
        t1.start(); t2.start(); t1.join(); t2.join()
        ok_count = sum(1 for x in results if x.get("ok") and not x.get("idempotent"))
        conflict_count = sum(1 for x in results if x.get("conflict"))
        assert ok_count == 1 and conflict_count == 1
        cur = phq.list_queue()["items"][0]
        assert cur["status"] == "claimed" and cur["assignee"] in ("opA", "opB")
        ver = cur["lock_ver"]
        owner = cur["assignee"]

        # owner summary by current assignee; sensitive summary masked in stored/audited/listed form
        ws = phq.owner_summary("1001", actor=owner, summary="customer 13800138000 wants refund order SO123456789012345 card 6222020000000000", lock_ver=ver)
        assert ws["ok"] and ws["item"]["status"] == "waiting_owner" and ws["item"]["needs_owner_decision"] is True
        assert ws["item"]["risk"] == "money"
        assert "13800138000" not in json.dumps(ws, ensure_ascii=False)
        assert "SO123456789012345" not in json.dumps(ws, ensure_ascii=False)
        ver = ws["item"]["lock_ver"]
        # stored queue item owner_summary is masked too (no raw sensitive value)
        stored = mod.kw.load_json(mod.HUMAN_Q, {})["1001"]
        assert "13800138000" not in str(stored.get("owner_summary") or "")
        assert "SO123456789012345" not in str(stored.get("owner_summary") or "")
        assert "6222020000000000" not in str(stored.get("owner_summary") or "")

        # waiting_owner item cannot be stolen by claim with fresh lock_ver
        hijack_wait = phq.claim("1001", actor="op2", lock_ver=ver)
        assert hijack_wait.get("conflict") is True and hijack_wait.get("error") == "already claimed"
        # admin actor without explicit flag cannot mutate someone else's item
        no_flag = phq.owner_summary("1001", actor="admin", summary="x", lock_ver=ver)
        assert no_flag.get("conflict") is True and no_flag.get("error") == "assignee mismatch"
        no_esc = phq.mark_escalated("1001", actor="admin", level=1, reason="x", lock_ver=ver)
        assert no_esc.get("conflict") is True and no_esc.get("error") == "assignee mismatch"
        # resolve by wrong actor must fail
        denied = phq.resolve("1001", actor="not-owner", note="done", outcome="resolved", lock_ver=ver)
        assert denied.get("conflict") is True and denied.get("error") == "assignee mismatch"

        # resolve by owner removes from active queue, preserves original fields in archive, clears silence/auto
        archived = {}
        cleaned = []
        def archive_fn(item):
            archived["item"] = dict(item)
        def cleanup_fn(uid):
            s = mod.kw.load_json(mod.AI_SILENCE, {})
            if isinstance(s, dict):
                s.pop(uid, None)
                mod.kw.save_json(mod.AI_SILENCE, s)
            ad = mod.kw.load_json(mod.AI_AUTO, {})
            if isinstance(ad, dict):
                ad.pop(uid, None)
                mod.kw.save_json(mod.AI_AUTO, ad)
            cleaned.append(uid)

        rs = phq.resolve("1001", actor=owner, note="done by owner phone 13800138000 order SO123456789012345", outcome="resolved", lock_ver=ver, archive_fn=archive_fn, cleanup_fn=cleanup_fn)
        assert rs["ok"] and rs["item"]["status"] == "resolved"
        assert phq.list_queue()["total"] == 0
        # original fields preserved in archive; sensitive close_reason masked
        a = archived["item"]
        assert a["uid"] == "1001"
        assert a["kind"] == "refund"
        assert a["reason"] == "want refund"
        assert a["at"] == "2026-12-22 09:00:00"
        assert a["closed_by"] == owner
        assert "13800138000" not in json.dumps(a, ensure_ascii=False)
        assert "SO123456789012345" not in json.dumps(a, ensure_ascii=False)
        assert "138-0013-8000" not in json.dumps(a, ensure_ascii=False)
        assert a["media"] == media_path
        assert a["card"]["route"] == "self_service"
        assert a["card"]["problem"]["self_service"] is True
        assert a["card"]["problem"]["type"] == "download"
        assert cleaned == ["1001"]
        assert mod.kw.load_json(mod.AI_SILENCE, {}) == {}
        assert mod.kw.load_json(mod.AI_AUTO, {}) == {}

        # audit exists and contains required fields + masked sensitive text
        audit_path = os.path.join(mod.ST, "hq_audit.jsonl")
        assert os.path.exists(audit_path)
        rows = [json.loads(x) for x in open(audit_path, "r", encoding="utf-8") if x.strip()]
        actions = [r["action"] for r in rows]
        assert "claim" in actions and "owner_summary" in actions and "resolve" in actions
        # claim audit actor is trusted
        claim_rows = [r for r in rows if r["action"] == "claim" and r.get("after",{}).get("status") == "claimed"]
        assert claim_rows[-1]["actor"] in ("opA","opB","op1")
        # owner summary audit masked
        os_rows = [r for r in rows if r["action"] == "owner_summary"]
        assert os_rows
        m = os_rows[-1]
        assert m["needs_owner_decision"] is True
        assert m["risk"] == "money"
        assert "owner_summary_masked" in m
        dumped = json.dumps(m, ensure_ascii=False)
        assert "13800138000" not in dumped
        assert "SO123456789012345" not in dumped
        assert "6222020000000000" not in dumped
        # resolve audit close_reason masked
        res_rows = [r for r in rows if r["action"] == "resolve"]
        assert res_rows
        rr = res_rows[-1]
        dumped = json.dumps(rr, ensure_ascii=False)
        assert rr.get("close_reason_masked")
        assert "13800138000" not in dumped
        assert "SO123456789012345" not in dumped

        # audit write failure must not silently succeed AND must not change state
        mod.kw.save_json(mod.HUMAN_Q, {"2002": {"uid":"2002","reason":"x","at":"2026-12-22 09:00:00","ts":2}})
        old_append = phq._append_audit
        def boom(_event):
            raise IOError("disk full")
        phq._append_audit = boom
        try:
            err = None
            try:
                phq.claim("2002", actor="op1", lock_ver=0)
            except Exception as e:
                err = e
            assert err is not None
            q = mod.kw.load_json(mod.HUMAN_Q, {})
            assert q["2002"].get("status", "unclaimed") == "unclaimed"
            assert int(q["2002"].get("lock_ver") or 0) == 0
        finally:
            phq._append_audit = old_append

        # resolve audit failure path after archive/cleanup actually wrote files:
        # no ghost audit, no half state (history restored, queue/AI markers intact)
        hist_path = os.path.join(mod.ST, "hq_history.json")
        if os.path.exists(hist_path):
            os.remove(hist_path)
        mod.kw.save_json(mod.HUMAN_Q, {"2003": {"uid":"2003","reason":"r","last_msg":"m","at":"2026-12-22 09:00:00","ts":3}})
        mod.kw.save_json(mod.AI_SILENCE, {"2003": {"until": 1}})
        mod.kw.save_json(mod.AI_AUTO, {"2003": {"on": True}})
        before_rows = len([x for x in open(audit_path, "r", encoding="utf-8") if x.strip()])
        def boom2(_event):
            raise IOError("disk full2")
        def archive_write(item):
            items = mod.kw.load_json(hist_path, []) or []
            items.insert(0, dict(item))
            mod.kw.save_json(hist_path, items)
        def cleanup_write(uid0):
            s = mod.kw.load_json(mod.AI_SILENCE, {}) or {}
            s.pop(uid0, None)
            mod.kw.save_json(mod.AI_SILENCE, s)
            ad = mod.kw.load_json(mod.AI_AUTO, {}) or {}
            ad.pop(uid0, None)
            mod.kw.save_json(mod.AI_AUTO, ad)
        phq._append_audit = boom2
        err = None
        try:
            phq.resolve("2003", actor="panel", note="x", outcome="resolved", lock_ver=0, admin_force=True,
                        archive_fn=archive_write, cleanup_fn=cleanup_write)
        except Exception as e:
            err = e
        finally:
            phq._append_audit = old_append
        assert err is not None
        after_rows = len([x for x in open(audit_path, "r", encoding="utf-8") if x.strip()])
        assert after_rows == before_rows  # no ghost audit
        q = mod.kw.load_json(mod.HUMAN_Q, {})
        assert "2003" in q and q["2003"].get("status", "unclaimed") == "unclaimed"
        assert int(q["2003"].get("lock_ver") or 0) == 0
        assert mod.kw.load_json(mod.AI_SILENCE, {}).get("2003") is not None
        assert mod.kw.load_json(mod.AI_AUTO, {}).get("2003") is not None
        assert mod.kw.load_json(hist_path, []) == []

        # resolve requires lock_ver
        mod.kw.save_json(mod.HUMAN_Q, {"3003": {"uid":"3003","reason":"x","at":"2026-12-22 09:00:00","ts":3}})
        miss = phq.resolve("3003", actor="op1", note="x", outcome="resolved")
        assert miss.get("conflict") is True

        # rotation helper writes a new token, returns path only, invalidates old token
        assert phq.agent_token_ok("agent-token-test") is True
        pth = phq.generate_agent_token()
        assert pth == phq.AGENT_TOKEN_FILE and os.path.exists(pth), pth
        assert phq.agent_token_ok("agent-token-test") is False
        newtok = phq._load_agent_token()
        assert newtok and phq.agent_token_ok(newtok) is True
        assert "agent-token-test" not in newtok

        # PR-2: agent claim/progress, side-file cleanup, message-id helper
        mod.kw.save_json(mod.AI_AUTO, {"9101": {"kind": "no-takeover"}})
        mod.kw.save_json(mod.AI_RELEASE, {"9101": {"floor_id": 1}})
        mod.kw.save_json(mod.HUMAN_Q, {"9101": {
            "uid": "9101", "reason": "old reason", "last_msg": "m", "at": "2026-12-22 09:00:00",
            "ts": 10, "status": "unclaimed", "assignee": "", "lock_ver": 0,
            "first_due_at": "2026-12-22 09:10:00", "escalate_at": "2026-12-22 09:30:00",
            "risk": "normal", "needs_owner_decision": False}})
        assert phq.agent_claim("9101", lock_ver=0)["ok"] is True
        ca = phq.list_queue()["items"][0]
        assert ca["status"] == "claimed" and ca["assignee"] == "客服售后" and ca["lock_ver"] == 1
        assert "9101" not in mod.kw.load_json(mod.AI_AUTO, {})
        assert "9101" not in mod.kw.load_json(mod.AI_RELEASE, {})
        # idempotent same-agent claim; stale lock conflicts
        idem = phq.agent_claim("9101", lock_ver=1)
        assert idem["ok"] and idem.get("idempotent") is True and idem["item"]["lock_ver"] == 1
        assert phq.agent_claim("9101", lock_ver=0).get("conflict") is True
        assert phq.agent_claim("9101", lock_ver=None).get("conflict") is True

        pg = phq.agent_progress("9101", lock_ver=1, status="waiting_owner",
                                note="phone 13800138000 order SO123456789012345",
                                owner_summary="customer 13800138000 wants refund",
                                needs_owner_decision=True, risk="money")
        assert pg["ok"] and pg["item"]["status"] == "waiting_owner"
        assert pg["item"]["assignee"] == "客服售后" and pg["item"]["risk"] == "money"
        assert pg["item"]["needs_owner_decision"] is True and pg["item"]["lock_ver"] == 2
        dumped_pg = json.dumps(pg, ensure_ascii=False)
        assert "13800138000" not in dumped_pg and "SO123456789012345" not in dumped_pg
        assert phq.agent_progress("9101", lock_ver=2, status="claimed").get("conflict") is True
        assert phq.agent_progress("9101", lock_ver=2, status="resolved")["ok"] is False
        assert phq.agent_progress("9101", lock_ver=2, status="waiting_owner", risk="bogus")["ok"] is False
        pg2 = phq.agent_progress("9101", lock_ver=2, note="followup")
        assert pg2["ok"] and pg2["item"]["status"] == "waiting_owner", pg2
        assert pg2["item"]["needs_owner_decision"] is True and pg2["item"]["lock_ver"] == 3, pg2
        # progress requires the assigned agent and lock; another actor's item is rejected
        mod.kw.save_json(mod.HUMAN_Q, {"9102": {
            "uid": "9102", "reason": "r", "at": "2026-12-22 09:00:00", "ts": 11,
            "status": "claimed", "assignee": "op1", "lock_ver": 5}})
        assert phq.agent_progress("9102", lock_ver=5, status="claimed")["ok"] is False
        # BOT reply id helper writes ai_sent_ids (PR-3 send path will call it)
        assert phq.record_agent_reply("9101", log_id=9999) is True
        assert "9999" in (mod.kw.load_json(phq.AI_SENT_FILE, {"ids": []}).get("ids") or [])
        assert phq.record_agent_reply("9101", log_id=9999) is True
        assert (mod.kw.load_json(phq.AI_SENT_FILE, {"ids": []}).get("ids") or []).count("9999") == 1

        # audit failure on agent claim must roll queue + AI side files back
        mod.kw.save_json(mod.AI_AUTO, {"9103": {"kind": "no-takeover"}})
        mod.kw.save_json(mod.AI_RELEASE, {"9103": {"floor_id": 1}})
        mod.kw.save_json(mod.HUMAN_Q, {"9103": {
            "uid": "9103", "reason": "r", "at": "2026-12-22 09:00:00", "ts": 12,
            "status": "unclaimed", "assignee": "", "lock_ver": 0}})
        old_append_agent = phq._append_audit
        def boom_agent(_event):
            raise IOError("audit disk full")
        phq._append_audit = boom_agent
        try:
            err = None
            try:
                phq.agent_claim("9103", lock_ver=0)
            except Exception as e:
                err = e
            assert err is not None
            q3 = mod.kw.load_json(mod.HUMAN_Q, {})["9103"]
            assert q3.get("status") == "unclaimed" and int(q3.get("lock_ver") or 0) == 0
            assert "9103" in mod.kw.load_json(mod.AI_AUTO, {})
            assert "9103" in mod.kw.load_json(mod.AI_RELEASE, {})
        finally:
            phq._append_audit = old_append_agent

        print("PANEL_HQ_OK")
    finally:
        shutil.rmtree(td, ignore_errors=True)
        sys.modules.pop("panel_hq", None)
        sys.modules.pop("panel_common", None)


def test_http_routes():
    """HTTP smoke test: real Handler routes /api/hq/*, trusted actor, de-identified responses, ops gate."""
    import time as _time
    import urllib.error
    import urllib.request

    td = tempfile.mkdtemp(prefix="phq_http_")
    saved_modules = {}
    stub_names = ['kefu_panel_v5', 'panel_hq', 'panel_common', 'panel_ops', 'panel_data',
                  'panel_mall', 'panel_aftersale', 'panel_cfg', 'panel_update',
                  'panel_ai_cmd', 'panel_clawbot', 'panel_mall_refund', 'push_fmt']
    for n in stub_names:
        saved_modules[n] = sys.modules.pop(n, None)
    try:
        class Dummy:
            def __call__(self, *a, **k):
                return None
            def __getattr__(self, name):
                return Dummy()
            def __iter__(self):
                return iter(())
            def __bool__(self):
                return False

        def make_module(name, attrs=None):
            m = type(sys)(name)
            m.__dict__.update(attrs or {})
            def __getattr__(attr):
                if attr.startswith("__"):
                    raise AttributeError(attr)
                return Dummy()
            m.__getattr__ = __getattr__
            return m

        base = make_module("panel_common")
        base.BASE = td
        base.ST = os.path.join(td, "state")
        os.makedirs(base.ST, exist_ok=True)
        base.HUMAN_Q = os.path.join(base.ST, "human_queue.json")
        base.AI_SILENCE = os.path.join(base.ST, "ai_transfer.json")
        base.AI_AUTO = os.path.join(base.ST, "ai_auto.json")
        base.AI_RELEASE = os.path.join(base.ST, "ai_release.json")
        base.HQ_HIST = os.path.join(base.ST, "hq_history.json")
        base.HQ_HIST_MAX = 300
        base.AUDIT_DIR = os.path.join(base.ST, "audit")
        base.AI_LOG = os.path.join(base.ST, "ai.log")
        base.AI_CFG = os.path.join(base.ST, "ai.json")
        base.AUTH_FILE = os.path.join(base.ST, "auth.json")
        base.MYCNF = os.path.join(base.ST, "my.cnf")
        base.SPEECH_JSON = os.path.join(base.ST, "speech.json")
        base.SPEECH_SYNC = os.path.join(base.ST, "speech_sync.py")
        base.DEEPSEEK_KEY = os.path.join(base.ST, "deepseek.key")
        base.BIND = "127.0.0.1"
        base.PORT = 8899
        base.AI_RELEASE = os.path.join(base.ST, "ai_release.json")
        base.PAUSE_FILE = os.path.join(base.ST, "pause.json")
        base.NEEDS_FILE = os.path.join(base.ST, "customer_needs.json")
        base.SERVICES = []
        base._WLOCK = threading.RLock()

        class KW:
            ST_DIR = base.ST
            AUTH = {"user": "admin", "pass": "x"}
            @staticmethod
            def now_str():
                return "2026-12-22 10:00:00"
            @staticmethod
            def load_json(path, default=None):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        return json.load(f)
                except Exception:
                    return default
            @staticmethod
            def save_json(path, data):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = path + "." + str(threading.get_ident()) + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, path)
            @staticmethod
            def now():
                return _time.time()
            @staticmethod
            def now_ts():
                return _time.time()

        base.kw = KW
        base.ka = Dummy()
        base.kl = Dummy()
        base.kr = Dummy()
        base.magic_link = None
        base.tsy = None
        sys.modules["panel_common"] = base

        def ops_gate_ok(b=None):
            return True, ""

        sys.modules["panel_ops"] = make_module("panel_ops", {
            "AUTH": {"user": "admin", "pass": "x"},
            "os_gate": None,
            "ops_gate": ops_gate_ok,
            "ops_state": lambda *a, **k: {"set": True},
            "ops_check": lambda *a, **k: (True, ""),
            "ops_set": lambda *a, **k: (True, ""),
            "_ops_rc": lambda *a, **k: {"state": "ok", "lock_min": 0},
            "_OPS_FAILS": [],
            "_OPS_LOCK_UNTIL": 0,
            "OPS_FILE": os.path.join(base.ST, "ops_pass.json"),
            "OPS_FAIL_MAX": 5, "OPS_FAIL_WIN": 300, "OPS_LOCK_SEC": 300,
            "WL_STATUS": {}, "WL_STALE_MIN": 10,
            "ops_load": lambda: {}, "ops_hash": lambda *a, **k: "",
        })

        def hist_load():
            v = KW.load_json(base.HQ_HIST, [])
            return v if isinstance(v, list) else []

        def hist_save(items):
            KW.save_json(base.HQ_HIST, items[:base.HQ_HIST_MAX])

        def hist_archive(entry, by="panel"):
            rec = dict(entry or {})
            rec["uid"] = str(rec.get("uid", "") or "")
            rec["closed_at"] = KW.now_str()
            rec["closed_ts"] = _time.time()
            rec["closed_by"] = by
            rec["superseded"] = False
            items = hist_load()
            items.insert(0, rec)
            hist_save(items)
            return rec

        sys.modules["panel_data"] = make_module("panel_data", {
            "hist_load": hist_load, "hist_save": hist_save, "hist_archive": hist_archive,
            "hist_reopen": lambda *a, **k: None, "hist_closed_uids": lambda *a, **k: [],
            "cache_clear": lambda *a, **k: None,
            "cached": lambda *a, **k: None,
            "needs_load": lambda *a, **k: {}, "needs_save": lambda *a, **k: None,
            "today_audit": lambda *a, **k: [],
        })
        sys.modules["panel_mall"] = make_module("panel_mall")
        sys.modules["panel_aftersale"] = make_module("panel_aftersale")
        sys.modules["panel_cfg"] = make_module("panel_cfg")
        for n in ('panel_update', 'panel_ai_cmd', 'panel_clawbot', 'panel_mall_refund', 'push_fmt'):
            sys.modules[n] = make_module(n)

        KW.save_json(base.HUMAN_Q, {"1001": {
            "uid": "1001", "reason": "r", "last_msg": "phone 13800138000 card ABCD-EFGH",
            "at": "2026-12-22 09:00:00", "ts": 1,
            "media": "/uploads/kefu/user/1001/secret.png",
            "card": {"ok": True, "route": "self_service",
                     "problem": {"type": "download"}, "suggestion": "请重新下载"}}})
        with open(os.path.join(base.ST, "queue_agent_token"), "w", encoding="utf-8") as f:
            f.write("agent-token-test\n")
        kp = importlib.import_module('kefu_panel_v5')

        # trusted login session + ops gate for this local handler test
        kp._auth_ok = lambda self, page=False: True
        kp.sess_user = lambda tok='': 'tester'
        gate = {"ok": True}
        kp.ops_gate = lambda b=None: (gate["ok"], "" if gate["ok"] else "locked")

        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(('127.0.0.1', 0), kp.H)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever)
        th.daemon = True
        th.start()
        try:
            def post(path, payload):
                req = urllib.request.Request(
                    f'http://127.0.0.1:{port}{path}',
                    data=json.dumps(payload).encode('utf-8'),
                    headers={'Content-Type': 'application/json'})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            def req(method, path, payload=None, headers=None):
                data = json.dumps(payload).encode('utf-8') if payload is not None else None
                hdr = {'Content-Type': 'application/json'}
                hdr.update(headers or {})
                req0 = urllib.request.Request(
                    f'http://127.0.0.1:{port}{path}', data=data, headers=hdr, method=method)
                try:
                    with urllib.request.urlopen(req0, timeout=5) as resp:
                        raw = resp.read().decode('utf-8', 'ignore')
                        try:
                            return resp.status, json.loads(raw)
                        except Exception:
                            return resp.status, raw
                except urllib.error.HTTPError as e:
                    raw = e.read().decode('utf-8', 'ignore')
                    try:
                        return e.code, json.loads(raw)
                    except Exception:
                        return e.code, raw

            # 0) agent read-only feed: dedicated token only; never panel auth
            st, body = req('GET', '/api/hq/agent/tasks')
            assert st == 401, (st, body)
            st, body = req('GET', '/api/hq/agent/tasks', headers={'Authorization': 'Bearer wrong'})
            assert st == 401, (st, body)
            st, body = req('GET', '/api/hq/agent/tasks', headers={'Authorization': 'Basic YWRtaW46eA=='})
            assert st == 401, (st, body)
            st, body = req('GET', '/api/hq/agent/tasks', headers={'Authorization': 'Bearer agent-token-test'})
            assert st == 200 and body.get('ok') is True, (st, body)
            assert body['total'] == 1 and body['items'][0]['uid'] == '1001', body
            item0 = body['items'][0]
            assert item0['owner_role'] == '客服售后' and item0['status'] == 'unclaimed', item0
            assert not any(k in item0 for k in ('media', 'card', 'vision', 'first_msg', 'suggestion')), item0
            dump0 = json.dumps(body, ensure_ascii=False)
            assert '13800138000' not in dump0 and 'ABCD-EFGH' not in dump0, dump0
            assert '请重新下载' not in dump0 and 'secret.png' not in dump0, dump0
            st, body = req('GET', '/api/hq/agent/tasks', headers={'X-Kefu-Agent-Token': 'agent-token-test'})
            assert st == 200 and body.get('ok') is True, (st, body)
            # agent token cannot reach existing panel/queue routes
            saved_sess_user = kp.sess_user
            kp.sess_user = lambda tok='': ''
            try:
                st, _ = req('GET', '/api/hq/queue', headers={'Authorization': 'Bearer agent-token-test'})
                assert st == 401, st
                st, _ = req('GET', '/api/overview', headers={'Authorization': 'Bearer agent-token-test'})
                assert st == 401, st
                st, _ = req('POST', '/api/hq/claim', payload={'uid': '1001', 'lock_ver': 0},
                            headers={'Authorization': 'Bearer agent-token-test'})
                assert st == 401, st
                # agent route still works with its own token when no panel session exists
                st, body = req('GET', '/api/hq/agent/tasks',
                               headers={'Authorization': 'Bearer agent-token-test'})
                assert st == 200 and body.get('ok') is True, (st, body)
            finally:
                kp.sess_user = saved_sess_user

            # 0b) agent write APIs: fixed actor, lock_ver, progress, redaction
            qseed = KW.load_json(base.HUMAN_Q, {}) or {}
            qseed["9201"] = {"uid": "9201", "reason": "r2", "last_msg": "m",
                             "at": "2026-12-22 09:00:00", "ts": 1, "status": "unclaimed",
                             "assignee": "", "lock_ver": 0, "risk": "normal",
                             "needs_owner_decision": False}
            KW.save_json(base.HUMAN_Q, qseed)
            st, body = req('POST', '/api/hq/agent/claim',
                           payload={'uid': '9201', 'lock_ver': 0, 'assignee': 'hacker'},
                           headers={'Authorization': 'Bearer agent-token-test'})
            assert st == 200 and body.get('ok') is True, (st, body)
            assert body['item']['assignee'] == '客服售后' and body['item']['status'] == 'claimed', body
            assert body['item']['lock_ver'] == 1, body
            st, body = req('POST', '/api/hq/agent/progress',
                           payload={'uid': '9201', 'lock_ver': 1, 'status': 'waiting_owner',
                                    'note': 'phone 13800138000 order SO123456789012345',
                                    'owner_summary': 'phone 13800138000 wants refund',
                                    'needs_owner_decision': True, 'risk': 'money'},
                           headers={'X-Kefu-Agent-Token': 'agent-token-test'})
            assert st == 200 and body.get('ok') is True, (st, body)
            assert body['item']['status'] == 'waiting_owner' and body['item']['risk'] == 'money', body
            assert body['item']['lock_ver'] == 2, body
            dump_pg = json.dumps(body, ensure_ascii=False)
            assert '13800138000' not in dump_pg and 'SO123456789012345' not in dump_pg, dump_pg
            st, body = req('POST', '/api/hq/agent/claim',
                           payload={'uid': '9201', 'lock_ver': 0},
                           headers={'Authorization': 'Bearer agent-token-test'})
            assert st == 200 and body.get('conflict') is True, (st, body)
            st, body = req('POST', '/api/hq/agent/progress',
                           payload={'uid': '9201', 'lock_ver': 2, 'status': 'claimed'},
                           headers={'Authorization': 'Bearer agent-token-test'})
            assert st == 200 and body.get('ok') is False and body.get('conflict') is True, (st, body)
            st, _ = req('POST', '/api/hq/agent/claim', payload={'uid': '9201', 'lock_ver': 2})
            assert st == 401, st

            # 1) claim uses trusted session user, ignores body assignee
            r1 = post('/api/hq/claim', {"uid": "1001", "lock_ver": 0, "assignee": "hacker"})
            assert r1.get('ok') is True, r1
            assert r1['item']['assignee'] == 'tester', r1
            ver = r1['item']['lock_ver']

            # 2) documented path /api/hq/owner_summary works and masks sensitive summary
            r2 = post('/api/hq/owner_summary', {"uid": "1001", "lock_ver": ver,
                                                 "summary": "phone 13800138000 card ABCD1234EFGH5678"})
            assert r2.get('ok') is True, r2
            assert r2['item']['status'] == 'waiting_owner'
            dumped = json.dumps(r2, ensure_ascii=False)
            assert '13800138000' not in dumped and 'ABCD1234EFGH5678' not in dumped, dumped
            ver2 = r2['item']['lock_ver']

            # 3) legacy alias still works
            r3 = post('/api/hq_owner_summary', {"uid": "1001", "lock_ver": ver2, "summary": "ok"})
            assert r3.get('ok') is True, r3

            # 4) ops gate denial blocks write and does not change state
            gate["ok"] = False
            r4 = post('/api/hq/claim', {"uid": "1001", "lock_ver": r3['item']['lock_ver']})
            assert r4.get('ok') is False and r4.get('detail') == 'locked', r4
            gate["ok"] = True
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)
        print('PANEL_HQ_HTTP_OK')
    finally:
        for n, old in saved_modules.items():
            sys.modules.pop(n, None)
            if old is not None:
                sys.modules[n] = old
        shutil.rmtree(td, ignore_errors=True)


def test_hq_put_owner_fields():
    """kefu_ai.hq_put writes queue ownership/SLA defaults, preserves claimed state."""
    import copy
    import types

    td = tempfile.mkdtemp(prefix="phq_put_")
    state = {}
    names = ["kefu_watch", "kefu_ai", "ai", "ai.engine", "ai.aftersale",
             "ai.datatools", "ai.deepseek"]
    saved = {}
    for n in names:
        saved[n] = sys.modules.pop(n, None)
    try:
        kw = types.ModuleType("kefu_watch")
        kw.BASE = td
        kw.ST_DIR = os.path.join(td, "state")
        os.makedirs(kw.ST_DIR, exist_ok=True)
        kw.PAUSE_FILE = os.path.join(kw.ST_DIR, "pause")
        kw.now_str = lambda: "2026-12-25 10:00:00"
        kw.load_json = lambda path, default=None: copy.deepcopy(state.get(path, default))
        kw.save_json = lambda path, data: state.__setitem__(path, copy.deepcopy(data))
        sys.modules["kefu_watch"] = kw

        ai = types.ModuleType("ai")
        ai.__path__ = []
        eng = types.ModuleType("ai.engine")
        eng.VISION_PREFIX = "[图片内容] "
        eng.TRANSFER_REPLY = "这个我帮你找专人处理下 稍等一下"
        af = types.ModuleType("ai.aftersale")
        dt = types.ModuleType("ai.datatools")
        ds = types.ModuleType("ai.deepseek")
        ds.DeepSeek = object
        ai.engine = eng
        ai.aftersale = af
        ai.datatools = dt
        sys.modules["ai"] = ai
        sys.modules["ai.engine"] = eng
        sys.modules["ai.aftersale"] = af
        sys.modules["ai.datatools"] = dt
        sys.modules["ai.deepseek"] = ds
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        sys.modules.pop("kefu_ai", None)
        ka = importlib.import_module("kefu_ai")

        ka.hq_put("5001", "transfer", "测试原因",
                  "客户消息 phone 13800138000 card ABCD-EFGH", 123)
        e = ka.hq_all()["5001"]
        assert e["owner_role"] == "客服售后", e
        assert e["status"] == "unclaimed" and e["assignee"] == "", e
        assert e["source"] == "ai_transfer" and e["risk"] == "normal", e
        assert e["needs_owner_decision"] is False, e
        assert e["lock_ver"] == 0 and e["escalate_level"] == 0, e
        assert e["created_at"] == "2026-12-25 10:00:00", e
        assert e["updated_at"] == "2026-12-25 10:00:00", e
        assert e["last_customer_msg_at"] == "2026-12-25 10:00:00", e
        assert e["first_due_at"] and e["escalate_at"], e
        assert "13800138000" not in str(e.get("last_msg") or ""), e

        ka.hq_put("5001", "ticket", "工单", "x", 124, source="ticket")
        e2 = ka.hq_all()["5001"]
        assert e2["kind"] == "ticket" and e2["source"] == "ticket", e2
        assert e2["owner_role"] == "客服售后", e2

        state[ka.HUMAN_Q] = {"5002": {
            "uid": "5002", "reason": "x", "at": "2026-12-01 00:00:00",
            "ts": 1.0, "status": "claimed", "assignee": "op1"}}
        ka.hq_put("5002", "takeover", "r", "m", 125)
        e3 = ka.hq_all()["5002"]
        assert e3["status"] == "claimed" and e3["assignee"] == "op1", e3
        assert e3["owner_role"] == "客服售后" and e3["source"] == "takeover", e3
        assert e3.get("first_due_at") and e3.get("escalate_at"), e3

        # PR-2: open queue holds AI even when stale AI_RELEASE exists
        assert ka.queue_holds_ai("5002") is True
        assert ka.ai_in_charge("5002") is False
        state[ka.AI_RELEASE] = {"6001": {"floor_id": 10}}
        assert ka.queue_holds_ai("6001") is False
        assert ka.ai_in_charge("6001") is True
        qmap = state.setdefault(ka.HUMAN_Q, {})
        qmap["6001"] = {"uid": "6001", "status": "claimed", "assignee": "客服售后", "ts": 1.0}
        assert ka.queue_holds_ai("6001") is True
        assert ka.ai_in_charge("6001") is False
        # process_one holds (returns None without touching engine/LLM) while a queue item exists
        kw.db_query = lambda sql, db="monkm": ""
        kw.esc = lambda s: str(s)
        held = ka.process_one(
            {"db": "monkm", "webhook": {}},
            {"mode": "shadow", "aftersale_tier": "off"},
            object(), "5002",
            {"id": 200, "text": "客户继续追问", "msn_type": 1, "is_tourist": 0},
            [], {"k1"}, {})
        assert held is None
        assert "5002" in ka.hq_all()
        print("PANEL_HQ_PUT_OK")
    finally:
        for n in names:
            sys.modules.pop(n, None)
        for n, old in saved.items():
            if old is not None:
                sys.modules[n] = old
        shutil.rmtree(td, ignore_errors=True)


def test_queue_sla():
    import queue_sla as S
    now = 1_800_000_000.0
    normal = {"ts": now - 45 * 60, "risk": "normal", "needs_owner_decision": False}
    out = S.apply_sla(normal, now)
    assert out["sla_class"] == "normal" and out["escalate_level"] == 1, out
    assert out["first_due_at"] == S.fmt_ts(normal["ts"] + 10 * 60), out
    assert out["escalate_at"] == S.fmt_ts(normal["ts"] + 2 * 3600), out
    money = {"ts": now - 45 * 60, "risk": "money", "needs_owner_decision": False}
    mout = S.apply_sla(money, now)
    assert mout["sla_class"] == "money" and mout["escalate_level"] == 1, mout
    assert mout["first_due_at"] == S.fmt_ts(money["ts"] + 5 * 60), mout
    assert mout["escalate_at"] == S.fmt_ts(money["ts"] + 2 * 3600), mout
    old = {"ts": now - 7 * 3600, "risk": "normal"}
    oout = S.apply_sla(old, now)
    assert oout["escalate_level"] == 3 and oout["escalate_at"] == "", oout
    money_old = {"ts": now - 7 * 3600, "risk": "normal", "needs_owner_decision": True}
    mo = S.apply_sla(money_old, now)
    assert mo["sla_class"] == "money" and mo["escalate_level"] == 2, mo
    assert S.stage_label(money_old, 2) == "2小时"
    assert S.stage_label(old, 3) == "6小时"
    legacy = {"created_at": S.fmt_ts(now - 31 * 60), "risk": "normal"}
    assert S.escalation_level(legacy, now) == 1
    before = {"ts": now, "risk": "normal"}
    assert S.escalation_level(before, now) == 0
    assert S.claim_due_ts(before) == now + 15 * 60
    assert S.claim_due_ts({"ts": now, "risk": "money"}) == now + 10 * 60
    print("QUEUE_SLA_OK")


def test_duty_sla():
    import copy
    import time
    import types
    td = tempfile.mkdtemp(prefix="duty_")
    st = os.path.join(td, "state")
    os.makedirs(st, exist_ok=True)
    os.makedirs(os.path.join(td, "ai", "audit"), exist_ok=True)
    state = {}
    kw = types.ModuleType("kefu_watch")
    kw.BASE = td
    kw.ST_DIR = st
    kw.now_str = lambda: "2026-12-25 12:00:00"
    kw.load_json = lambda p, d=None: copy.deepcopy(state.get(p, d))
    kw.save_json = lambda p, data: state.__setitem__(p, copy.deepcopy(data))
    kw.db_query = lambda *a, **k: ""
    kw.load_kefu_ids = lambda *a, **k: ["k1"]
    kw.esc = lambda s: str(s)
    kw.push_via_serverchan_skill = lambda *a, **k: True
    cq = types.ModuleType("complain_queue")
    cq.seen = []
    cq.sync_from_db = lambda now=None, dry_run=False: (cq.seen.append(dry_run) or
        {"ok": True, "open": 2, "backlog_open": 0, "new": [], "closed": []})
    cq.counts = lambda now=None: {"open": 2, "backlog_open": 0, "overdue_first": 0, "overdue_claim": 0}
    cq.backlog_summary = lambda now=None: ""
    names = ["kefu_watch", "kefu_duty", "complain_queue"]
    saved = {n: sys.modules.pop(n, None) for n in names}
    try:
        sys.modules["kefu_watch"] = kw
        sys.modules["complain_queue"] = cq
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        kd = importlib.import_module("kefu_duty")
        assert kd.queue_sla is not None
        kd.sla_engine = None  # PR-B：本用例只验证投影/SLA stub；升级引擎由 _test_sla_engine.py 专测
        now = time.time()
        qpath = os.path.join(st, "human_queue.json")
        hpath = os.path.join(st, "hq_history.json")
        state[qpath] = {
            "d_new": {"uid": "d_new", "ts": now - 45 * 60, "at": "x",
                      "status": "unclaimed", "assignee": "", "risk": "normal",
                      "needs_owner_decision": False, "escalate_level": 0},
            "d_money": {"uid": "d_money", "ts": now - 45 * 60, "at": "x",
                        "status": "claimed", "assignee": "客服售后", "risk": "money",
                        "needs_owner_decision": True, "escalate_level": 0},
            "d_old": {"uid": "d_old", "ts": now - 60 * 60, "at": "x",
                      "reason": "r", "last_msg": "m", "status": "claimed",
                      "assignee": "客服售后", "lock_ver": 1},
        }
        kd.human_takeover = lambda uid, ts, kefu_ids: uid == "d_old"
        old_argv = sys.argv
        sys.argv = ["kefu_duty.py"]
        try:
            kd.main()
        finally:
            sys.argv = old_argv
        q = state[qpath]
        assert "d_old" not in q
        assert q["d_new"]["escalate_level"] == 1, q["d_new"]
        assert q["d_new"]["first_due_at"] == kd.queue_sla.fmt_ts(now - 45 * 60 + 10 * 60)
        assert q["d_new"]["escalate_at"] == kd.queue_sla.fmt_ts(now - 45 * 60 + 2 * 3600)
        assert q["d_money"]["escalate_level"] == 1, q["d_money"]
        assert q["d_money"]["first_due_at"] == kd.queue_sla.fmt_ts(now - 45 * 60 + 5 * 60)
        hist = state.get(hpath) or []
        assert hist and hist[0]["uid"] == "d_old" and hist[0]["closed_by"] == "human-replied"
        todo = state.get(os.path.join(st, "duty_todo.json")) or {}
        by_uid = {it["uid"]: it for it in todo.get("items") or []}
        assert by_uid["d_new"]["status"] == "unclaimed", by_uid
        assert by_uid["d_money"]["risk"] == "money", by_uid["d_money"]
        assert by_uid["d_money"]["assignee"] == "客服售后", by_uid["d_money"]
        assert by_uid["d_new"]["escalate_level"] == 1, by_uid["d_new"]
        assert kd.complain_queue is cq and cq.seen == [False], cq.seen
        assert todo.get("complains", {}).get("open") == 2, todo
        print("DUTY_SLA_OK")
    finally:
        for n in names:
            sys.modules.pop(n, None)
        for n, old in saved.items():
            if old is not None:
                sys.modules[n] = old
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    run()
    test_http_routes()
    test_hq_put_owner_fields()
    test_queue_sla()
    test_duty_sla()
