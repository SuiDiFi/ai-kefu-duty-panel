# -*- coding: utf-8 -*-
import json, os, tempfile, shutil, importlib, sys, threading


def run():
    td = tempfile.mkdtemp(prefix="phq_")
    try:
        mod = type(sys)("panel_common")
        mod.ST = os.path.join(td, "state")
        mod.HUMAN_Q = os.path.join(mod.ST, "human_queue.json")
        mod.AI_SILENCE = os.path.join(mod.ST, "ai_silence.json")
        mod.AI_AUTO = os.path.join(mod.ST, "ai_auto.json")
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

        # seed legacy record (missing new fields) + silence/auto markers
        mod.kw.save_json(mod.HUMAN_Q, {"1001": {"uid":"1001","kind":"refund","reason":"want refund","last_msg":"pay me back","at":"2026-12-22 09:00:00","ts":1}})
        mod.kw.save_json(mod.AI_SILENCE, {"1001": {"until": 9999999999}})
        mod.kw.save_json(mod.AI_AUTO, {"1001": {"on": True}})

        r = phq.list_queue()
        assert r["ok"] and r["total"] == 1
        item = r["items"][0]
        assert item["status"] == "unclaimed"
        assert item["lock_ver"] == 0
        assert item["assignee"] == ""
        assert item["kind"] == "refund" and item["last_msg"] == "pay me back"

        # missing lock_ver must NOT allow claim (review finding)
        missing = phq.claim("1001", assignee="op2")
        assert missing.get("conflict") is True and "lock_ver required" in str(missing.get("error"))

        # explicit wrong lock_ver also conflict
        bad = phq.claim("1001", assignee="op2", lock_ver=999)
        assert bad.get("conflict") is True

        # valid claim
        c = phq.claim("1001", assignee="op1", actor="op1", lock_ver=0)
        assert c["ok"] and c["item"]["status"] == "claimed" and c["item"]["assignee"] == "op1"
        ver = c["item"]["lock_ver"]
        assert ver == 1

        # concurrent/race: two claims with same stale lock_ver -> only one wins
        # first reset to unclaimed
        rel = phq.release("1001", actor="op1", reason="handoff", lock_ver=ver)
        assert rel["ok"] and rel["item"]["status"] == "unclaimed"
        ver = rel["item"]["lock_ver"]
        results = []
        def worker(name):
            results.append(phq.claim("1001", assignee=name, actor=name, lock_ver=ver))
        t1 = threading.Thread(target=worker, args=("opA",))
        t2 = threading.Thread(target=worker, args=("opB",))
        t1.start(); t2.start(); t1.join(); t2.join()
        ok_count = sum(1 for x in results if x.get("ok") and not x.get("idempotent"))
        conflict_count = sum(1 for x in results if x.get("conflict"))
        assert ok_count == 1 and conflict_count == 1
        cur = phq.list_queue()["items"][0]
        assert cur["status"] == "claimed" and cur["assignee"] in ("opA", "opB")
        ver = cur["lock_ver"]

        # owner summary / waiting owner with sensitive summary masked in audit
        ws = phq.owner_summary("1001", actor="op1", summary="customer 13800138000 wants refund order SO123456789012345", lock_ver=ver)
        assert ws["ok"] and ws["item"]["status"] == "waiting_owner" and ws["item"]["needs_owner_decision"] is True
        assert ws["item"]["risk"] == "money"
        ver = ws["item"]["lock_ver"]

        # resolve removes from active queue, preserves original fields in archive, clears silence/auto, same transaction semantics
        archived = {}
        cleaned = []
        def archive_fn(item):
            archived["item"] = dict(item)
        def cleanup_fn(uid):
            # simulate /api/hq_close side effects
            s = mod.kw.load_json(mod.AI_SILENCE, {})
            if isinstance(s, dict):
                s.pop(uid, None)
                mod.kw.save_json(mod.AI_SILENCE, s)
            ad = mod.kw.load_json(mod.AI_AUTO, {})
            if isinstance(ad, dict):
                ad.pop(uid, None)
                mod.kw.save_json(mod.AI_AUTO, ad)
            cleaned.append(uid)

        rs = phq.resolve("1001", actor="op1", note="done by owner", outcome="resolved", lock_ver=ver, archive_fn=archive_fn, cleanup_fn=cleanup_fn)
        assert rs["ok"] and rs["item"]["status"] == "resolved"
        assert phq.list_queue()["total"] == 0
        # original fields preserved in archive
        a = archived["item"]
        assert a["uid"] == "1001"
        assert a["kind"] == "refund"
        assert a["reason"] == "want refund"
        assert a["last_msg"] == "pay me back"
        assert a["at"] == "2026-12-22 09:00:00"
        assert a["close_reason"] == "done by owner"
        assert a["closed_by"] == "op1"
        # cleanup executed
        assert cleaned == ["1001"]
        assert mod.kw.load_json(mod.AI_SILENCE, {}) == {}
        assert mod.kw.load_json(mod.AI_AUTO, {}) == {}

        # audit exists and contains required fields + masked sensitive text
        audit_path = os.path.join(mod.ST, "hq_audit.jsonl")
        assert os.path.exists(audit_path)
        rows = [json.loads(x) for x in open(audit_path, "r", encoding="utf-8") if x.strip()]
        actions = [r["action"] for r in rows]
        assert "claim" in actions and "owner_summary" in actions and "resolve" in actions
        # claim audit has before/after lock versions and no request-body actor forgery surface (actor passed explicitly)
        claim_rows = [r for r in rows if r["action"] == "claim" and r.get("after",{}).get("status") == "claimed"]
        assert claim_rows[-1]["actor"] in ("opA","opB","op1")
        # owner summary audit masked
        os_rows = [r for r in rows if r["action"] == "owner_summary"]
        assert os_rows
        m = os_rows[-1]
        assert m["needs_owner_decision"] is True
        assert m["risk"] == "money"
        assert "owner_summary_masked" in m
        assert "13800138000" not in (m.get("owner_summary_masked") or "")
        assert "SO123456789012345" not in (m.get("owner_summary_masked") or "")
        # resolve audit includes close_reason
        res_rows = [r for r in rows if r["action"] == "resolve"]
        assert res_rows and res_rows[-1]["close_reason"] == "done by owner"

        # audit write failure must not silently succeed
        mod.kw.save_json(mod.HUMAN_Q, {"2002": {"uid":"2002","reason":"x","at":"2026-12-22 09:00:00","ts":2}})
        def boom(_event):
            raise IOError("disk full")
        old_audit = phq._audit
        phq._audit = boom
        try:
            err = None
            try:
                phq.claim("2002", assignee="op1", actor="op1", lock_ver=0)
            except Exception as e:
                err = e
            assert err is not None
            # state should not advance when audit write fails
            q = mod.kw.load_json(mod.HUMAN_Q, {})
            assert q["2002"].get("status", "unclaimed") == "unclaimed"
            assert int(q["2002"].get("lock_ver") or 0) == 0
        finally:
            phq._audit = old_audit

        # resolve requires lock_ver
        mod.kw.save_json(mod.HUMAN_Q, {"3003": {"uid":"3003","reason":"x","at":"2026-12-22 09:00:00","ts":3}})
        miss = phq.resolve("3003", actor="op1", note="x", outcome="resolved")  # missing lock_ver
        assert miss.get("conflict") is True

        print("PANEL_HQ_OK")
    finally:
        shutil.rmtree(td, ignore_errors=True)
        sys.modules.pop("panel_hq", None)
        sys.modules.pop("panel_common", None)

if __name__ == "__main__":
    run()
