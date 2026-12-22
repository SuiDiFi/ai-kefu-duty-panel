# -*- coding: utf-8 -*-
import json, os, tempfile, shutil, importlib, sys

def run():
    td = tempfile.mkdtemp(prefix="phq_")
    try:
        mod = type(sys)("panel_common")
        mod.ST = os.path.join(td, "state")
        mod.HUMAN_Q = os.path.join(mod.ST, "human_queue.json")
        os.makedirs(mod.ST, exist_ok=True)
        class KW:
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
        import threading
        mod._WLOCK = threading.RLock()
        sys.modules["panel_common"] = mod
        sys.modules.pop("panel_hq", None)
        phq = importlib.import_module("panel_hq")

        # seed legacy record (missing new fields)
        mod.kw.save_json(mod.HUMAN_Q, {"1001": {"uid":"1001","reason":"refund","at":"2026-12-22 09:00:00","ts":1}})

        r = phq.list_queue()
        assert r["ok"] and r["total"] == 1
        item = r["items"][0]
        assert item["status"] == "unclaimed"
        assert item["lock_ver"] == 0
        assert item["assignee"] == ""

        c = phq.claim("1001", assignee="op1")
        assert c["ok"] and c["item"]["status"] == "claimed" and c["item"]["assignee"] == "op1"
        ver = c["item"]["lock_ver"]

        # conflict
        bad = phq.claim("1001", assignee="op2", lock_ver=0)
        assert bad.get("conflict") is True

        # release
        rel = phq.release("1001", actor="op1", reason="handoff", lock_ver=ver)
        assert rel["ok"] and rel["item"]["status"] == "unclaimed"

        # owner summary / waiting owner
        cur = phq.list_queue()["items"][0]
        ws = phq.owner_summary("1001", actor="op1", summary="needs owner refund decision", lock_ver=cur["lock_ver"])
        assert ws["ok"] and ws["item"]["status"] == "waiting_owner" and ws["item"]["needs_owner_decision"] is True

        # resolve removes from active queue
        cur = phq.list_queue()["items"][0]
        rs = phq.resolve("1001", actor="op1", note="done", outcome="resolved", lock_ver=cur["lock_ver"])
        assert rs["ok"] and rs["item"]["status"] == "resolved"
        assert phq.list_queue()["total"] == 0

        # audit exists
        assert os.path.exists(os.path.join(mod.ST, "hq_audit.jsonl"))
        print("PANEL_HQ_OK")
    finally:
        shutil.rmtree(td, ignore_errors=True)
        sys.modules.pop("panel_hq", None)
        sys.modules.pop("panel_common", None)

if __name__ == "__main__":
    run()
