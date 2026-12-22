# -*- coding: utf-8 -*-
import json, os, tempfile, shutil, importlib, sys

def run():
    td = tempfile.mkdtemp(prefix="pmon_")
    try:
        # fake module panel_common with minimal ST/AUDIT_DIR/kw
        mod = type(sys)("panel_common")
        mod.ST = os.path.join(td, "state")
        mod.AUDIT_DIR = os.path.join(td, "audit")
        os.makedirs(mod.ST, exist_ok=True)
        os.makedirs(mod.AUDIT_DIR, exist_ok=True)
        class KW:
            @staticmethod
            def load_json(path, default=None):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        return json.load(f)
                except Exception:
                    return default
        mod.kw = KW
        sys.modules["panel_common"] = mod
        # ensure clean import
        sys.modules.pop("panel_monitor", None)
        pm = importlib.import_module("panel_monitor")
        # build snapshot
        ov = {"stats":{"total":10,"reply":7,"transfer":2,"silence":1,"takeover":0},
              "needs":[{"kind":"queue"},{"kind":"silence"}],
              "pending_actions":[{"status":"pending","action":"send_msg"}],
              "open_cplts":{"total":3},"mode":"live","paused":False}
        # write hq_history for count
        with open(os.path.join(mod.ST, "hq_history.json"), "w", encoding="utf-8") as f:
            json.dump([{"at":"2099-01-01 00:00:00","uid":"1"}], f)
        snap = pm.build_stats_snapshot(ov, days_keep=90)
        assert snap["ai"]["transfer"] == 2
        assert snap["needs"]["total"] == 2
        # query_hq_history pagination
        items=[{"uid":"1","at":"2026-12-20 10:00:00","status":"closed"},
               {"uid":"2","at":"2026-12-21 10:00:00","status":"closed"},
               {"uid":"3","at":"2026-12-22 10:00:00","status":"open"}]
        r = pm.query_hq_history(items, from_s="2026-12-21", to_s="2026-12-22", limit=1, cursor=0)
        assert r["total"] == 2 and len(r["items"]) == 1 and r["next_cursor"] == 1
        # stream query from audit
        day = "20261222"
        with open(os.path.join(mod.AUDIT_DIR, f"ai_{day}.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"at":"2026-12-22 09:00:00","uid":"9","user_msg":"hi","reply":"ok","action":"reply","sent":True,"latency_ms":12})+"\n")
        s = pm.query_stream(days=30, from_s="2026-12-22", to_s="2026-12-22", limit=10, cursor=0)
        assert s["total"] == 1 and s["rows"][0]["uid"] == "9"
        print("PANEL_MONITOR_OK")
    finally:
        shutil.rmtree(td, ignore_errors=True)
        sys.modules.pop("panel_monitor", None)
        sys.modules.pop("panel_common", None)

if __name__ == "__main__":
    run()
