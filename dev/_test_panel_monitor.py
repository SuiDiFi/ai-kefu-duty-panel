# -*- coding: utf-8 -*-
import json, os, tempfile, shutil, importlib, sys, threading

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

        # build snapshot with REAL overview shape (open_cplts list, pending uses type)
        ov = {"stats":{"total":10,"reply":7,"transfer":2,"silence":1,"takeover":0},
              "needs":[{"kind":"queue"},{"kind":"silence"}],
              "pending_actions":[{"status":"pending","type":"send_msg"}],
              "open_cplts":[{"id":1},{"id":2},{"id":3}],"mode":"live","paused":False}
        snap = pm.build_stats_snapshot(ov, days_keep=90)
        assert snap["open_cplts"]["total"] == 3
        assert snap["pending_actions"]["by_action"]["send_msg"] == 1
        assert snap["pending_actions"]["by_action"].get("unknown", 0) == 0
        assert snap["ai"]["transfer"] == 2

        # hq_history: prefer at over closed_at; no-timestamp must not leak into ranged query
        items = [{"uid":"u1","closed_at":"2026-12-21 10:00:00","at":"2026-12-21 10:00:00","status":"closed"},
                 {"uid":"u2","closed_at":"2026-12-22 10:00:00","at":"2026-12-21 09:00:00","status":"closed"},
                 {"uid":"u3","closed_at":"","at":"","status":"closed"}]
        p = pm.query_hq_history(items, from_s="2026-12-21", to_s="2026-12-21", limit=1, cursor=0)
        assert p["total"] == 2
        assert p["items"][0]["uid"] == "u1"
        assert p["next_cursor"] == 1
        p2 = pm.query_hq_history(items, from_s="2026-12-21", to_s="2026-12-21", limit=1, cursor=p["next_cursor"])
        assert p2["items"][0]["uid"] == "u2"
        p3 = pm.query_hq_history(items, from_s="2026-12-21", to_s="2026-12-21", limit=10, cursor=0)
        assert all(x.get("uid") != "u3" for x in p3["items"])

        # stream pagination across 14+ days with explicit from/to (must not be limited to last 3 files)
        for d in range(1, 20):
            day = "202612%02d" % d
            fp = os.path.join(mod.AUDIT_DIR, "ai_%s.jsonl" % day)
            with open(fp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"at": "2026-12-%02d 10:00:00" % d, "uid": str(d), "user_msg":"m","reply":"r","action":"ai_reply","sent":True,"tools":[],"latency_ms":1,"skip":"","transfer":{}}, ensure_ascii=False) + "\n")
        s = pm.query_stream(days=30, from_s="2026-12-01", to_s="2026-12-19", limit=5, cursor=0)
        assert s["total"] == 19
        assert len(s["rows"]) == 5
        assert s["next_cursor"] == 5
        s_last = pm.query_stream(days=30, from_s="2026-12-01", to_s="2026-12-05", limit=10, cursor=0)
        assert s_last["total"] == 5

        # maybe_daily_snapshot idempotent and concurrent-safe
        calls = {"n": 0}
        def ovfn():
            calls["n"] += 1
            return ov
        import datetime as _real_dt
        fixed_now = _real_dt.datetime(2026, 12, 22, 8, 31, 0)
        fixed_ts = fixed_now.timestamp()
        class FakeDatetimeModule:
            class datetime:
                @classmethod
                def now(cls):
                    return fixed_now
                @staticmethod
                def strptime(*a, **k):
                    return _real_dt.datetime.strptime(*a, **k)
                @staticmethod
                def fromtimestamp(*a, **k):
                    return _real_dt.datetime.fromtimestamp(*a, **k)
        old_dt_mod = pm._dt
        old_time_time = pm.time.time
        pm._dt = FakeDatetimeModule
        pm.time.time = lambda: fixed_ts
        try:
            dayfp = os.path.join(mod.ST, "monitor_snapshots", "stats_2026-12-22.json")
            if os.path.exists(dayfp): os.remove(dayfp)
            # simulate stale file from another day should not be counted as same-day snapshot
            stale = os.path.join(mod.ST, "monitor_snapshots", "stats_2026-12-21.json")
            with open(stale, "w", encoding="utf-8") as f:
                json.dump({"day":"2026-12-21","generated_at":"2026-12-21 08:31:00","open_cplts":{"total":1},"needs":{"total":0},"pending_actions":{"total":0},"ai":{"total":0,"transfer":0}}, f)
            results = []
            def worker():
                results.append(pm.maybe_daily_snapshot(ovfn, hour=8, minute=30, days_keep=90))
            threads = [threading.Thread(target=worker) for _ in range(6)]
            for th in threads: th.start()
            for th in threads: th.join()
            assert sum(1 for r in results if r.get("created")) == 1
            assert sum(1 for r in results if r.get("skipped") == "exists") >= 1
            snaps = pm.list_snapshots(days=90)
            assert any(s.get("day") == "2026-12-22" for s in snaps)
            assert len([s for s in snaps if s.get("day") == "2026-12-22"]) == 1
        finally:
            pm._dt = old_dt_mod
            pm.time.time = old_time_time
        print("PANEL_MONITOR_OK")
    finally:
        shutil.rmtree(td, ignore_errors=True)
        sys.modules.pop("panel_monitor", None)
        sys.modules.pop("panel_common", None)

if __name__ == "__main__":
    run()
