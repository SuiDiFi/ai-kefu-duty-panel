# -*- coding: utf-8 -*-
"""系统更新引擎自测：临时 git 仓库跑完整 PR 更新 + 失败自动回滚。

直接同步调用 worker（绕开 Popen），把「更新状态机」本身验干净；
start() 只测它的拒绝分支（不启动进程的那些）。
"""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import panel_update as U

for _svc in ("kefu-panel.service", "kefu-ai.service", "kefu-watch.service",
             "kefu-clawbot.service", "kefu-mobile.service"):
    assert _svc in U.DEFAULT_SERVICES, (_svc, U.DEFAULT_SERVICES)

TMP = tempfile.mkdtemp(prefix="kf_upd_test_")
REPO = os.path.join(TMP, "repo")
ORIGIN = os.path.join(TMP, "origin.git")
os.makedirs(REPO)


def g(args, cwd=REPO):
    p = subprocess.run(["git"] + args, cwd=cwd, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True)
    if p.returncode:
        raise RuntimeError("git %s: %s" % (" ".join(args), p.stdout))
    return p.stdout.strip()


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]

try:
    g(["init", "-q"])
    g(["config", "user.name", "test"])
    g(["config", "user.email", "test@example.com"])
    with open(os.path.join(REPO, "app.py"), "w") as f:
        f.write("V1 = 1\n")
    g(["add", "app.py"])
    g(["commit", "-qm", "init"])
    g(["init", "--bare", "-q", ORIGIN])
    g(["remote", "add", "origin", ORIGIN])
    g(["push", "-q", "origin", "master"])

    def merge_pr(num, code, msg):
        g(["checkout", "-q", "-b", "pr" + str(num)])
        with open(os.path.join(REPO, "app.py"), "w") as f:
            f.write(code)
        g(["add", "app.py"])
        g(["commit", "-qm", "change"])
        g(["checkout", "-q", "master"])
        g(["merge", "--no-ff", "-qm", "Merge pull request #%d %s" % (num, msg),
           "pr" + str(num)])
        g(["push", "-q", "origin", "master"])

    merge_pr(123, "V1 = 2\n", "ok")
    g(["reset", "--hard", "HEAD^1"])   # 本地落后于 origin：模拟「PR 已合并、还没点更新」

    U.BASE = TMP
    U.ST = os.path.join(TMP, "state")
    U.CFG_FILE = os.path.join(U.ST, "system_update.json")
    U.STATE_FILE = os.path.join(U.ST, "system_update_state.json")
    U.LOG_FILE = os.path.join(U.ST, "system_update.log")
    U.ALERT_FILE = os.path.join(U.ST, "system_update_alert.json")
    os.makedirs(U.ST, exist_ok=True)
    with open(U.CFG_FILE, "w", encoding="utf-8") as f:
        json.dump({"enabled": True, "repo_dir": REPO, "branch": "master",
                   "remote": "origin", "services": [],
                   "health_url": "http://127.0.0.1:%d/" % port,
                   "allowed_users": [], "health_wait_sec": 3}, f)

    def run_job(jid, job):
        U._write(os.path.join(U.ST, U.JOB_PREFIX + jid + ".json"), job)
        U._worker(jid)
        return U.status()

    # 1) 正常 PR 更新
    head = g(["rev-parse", "HEAD"])
    st = run_job("t1", {"action": "update", "pr": "#123", "sha": head[:12],
                        "operator": "tester", "from_sha": head[:12]})
    print("case1:", st["phase"], st["last_detail"])
    assert st["phase"] == "success", st
    assert st["backup_tag"].startswith("bak_upd_"), st
    assert open(os.path.join(REPO, "app.py")).read() == "V1 = 2\n"
    assert U._logs(0) and st["alert"] is None
    tag1 = st["backup_tag"]

    # 2) 带语法错误的 PR → 自检失败 → 自动回滚
    merge_pr(124, "def broken(:\n", "bad")
    g(["reset", "--hard", "HEAD^1"])
    head2 = g(["rev-parse", "HEAD"])
    st = run_job("t2", {"action": "update", "pr": "124", "sha": head2[:12],
                        "operator": "tester", "from_sha": head[:12]})
    print("case2:", st["phase"], st["last_detail"])
    assert st["phase"] == "rolled_back", st
    assert st["backup_tag"] != tag1, "秒内连续更新的备份 tag 重名了"
    assert open(os.path.join(REPO, "app.py")).read() == "V1 = 2\n", "没有回滚到上一版"
    assert st["alert"] is None, "自动回滚成功不应告警"

    # 3) 闸门：未确认 / 非 merge commit 必须拒绝
    assert U.start("124", "tester", "", "admin")[0] is False
    g(["checkout", "-q", "-b", "direct"])
    with open(os.path.join(REPO, "app.py"), "w") as f:
        f.write("V1 = 3\n")
    g(["add", "app.py"])
    g(["commit", "-qm", "direct change"])
    direct = g(["rev-parse", "HEAD"])
    g(["checkout", "-q", "master"])
    ok, msg, sha = U._resolve_pr(REPO, direct[:12], "origin", "master")
    assert ok is False and "不是 PR 合并提交" in msg, msg

    # 3.4) squash 合并提交（标题带 (#编号)）必须被接受（仓库用 squash and merge）
    g(["checkout", "-q", "master"])
    with open(os.path.join(REPO, "app.py"), "w") as f:
        f.write("V1 = 4\n")
    g(["add", "app.py"])
    g(["commit", "-qm", "feat: something (#999)"])
    sq = g(["rev-parse", "HEAD"])
    g(["push", "-q", "-f", "origin", "master"])   # 测试用：强制让 origin/master 指向该 squash 提交
    ok2, _, sha2 = U._resolve_pr(REPO, sq[:12], "origin", "master")
    assert ok2 and sha2 == sq[:12], "squash (#999) 应被接受：" + str((ok2, sha2))
    print("squash commit accepted:", sha2)

    # 3.5) 版本与升级说明：读真实 RELEASE_NOTES.md 顶部一段
    ver, notes = U._release()
    assert ver.startswith("v5."), "版本号没读到：" + ver
    assert notes and any("短链" in n for n in notes), "升级说明没读到：" + str(notes)
    stt = U.status()
    assert stt.get("version") == ver and stt.get("release_notes") == notes, "status 未带版本/说明"
    print("release notes:", ver, len(notes), "lines")

    # 3.6) systemd-run 独立 transient unit 启动命令 + 缺 systemd-run 时拒绝旧回退
    argv = U._spawn_systemd_argv("/usr/bin/systemd-run", "1799_1234",
                                 "/root/kefu_ops/state/system_update_worker.err")
    assert argv[0] == "/usr/bin/systemd-run"
    assert any(a.startswith("--unit=kefu-update-") for a in argv)
    assert "--collect" in argv and "--quiet" in argv
    assert any(a.startswith("--property=StandardOutput=append:") for a in argv)
    assert any(a.startswith("--property=StandardError=append:") for a in argv)
    assert argv[-2:] == ["--worker", "1799_1234"] and "--" in argv
    old_mode, old_which, old_run = U.WORKER_MODE, U.shutil.which, U.subprocess.run
    captured = {}

    def _fake_srun_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["kw"] = kw
        return SimpleNamespace(returncode=0, stdout=b"")

    try:
        U.WORKER_MODE = "systemd"
        U.shutil.which = lambda name: "/usr/bin/systemd-run" if name == "systemd-run" else None
        U.subprocess.run = _fake_srun_run
        ok_s, detail_s = U._spawn({"action": "update", "pr": "#123", "operator": "tester",
                                   "from_sha": "abc"})
        assert ok_s and detail_s.startswith("kefu-update-"), (ok_s, detail_s)
        assert captured["cmd"][0] == "/usr/bin/systemd-run"
        assert "--worker" in captured["cmd"]
        U.shutil.which = lambda name: None
        ok_missing, msg_missing = U._spawn({"action": "update", "pr": "#123",
                                            "operator": "tester", "from_sha": "abc"})
        assert ok_missing is False and "systemd-run" in msg_missing, (ok_missing, msg_missing)
    finally:
        U.WORKER_MODE, U.shutil.which, U.subprocess.run = old_mode, old_which, old_run

    # 3.7) 旧 worker 在重启面板时被 systemd 杀掉 -> 新面板回读 HEAD+健康后自动标成功
    head_now = g(["rev-parse", "HEAD"])
    old_alive = U._alive
    try:
        U._alive = lambda pid: False
        U._write(U.STATE_FILE, {"phase": "restart", "running": True, "pid": 999999,
                                "to_sha": head_now[:12], "started_at": "2026-01-01 00:00:00",
                                "ended_at": "", "last_ok": None, "last_detail": ""})
        stt = U.status()
        print("auto-recover:", stt["phase"], stt["last_ok"], stt["last_detail"])
        assert stt["phase"] == "success" and stt["last_ok"] is True and stt["running"] is False, stt
        U._write(U.STATE_FILE, {"phase": "verify", "running": True, "pid": 999999,
                                "to_sha": head_now[:12], "started_at": "2026-01-01 00:00:00",
                                "ended_at": "", "last_ok": None, "last_detail": ""})
        stt2 = U.status()
        assert stt2["phase"] == "failed" and stt2["running"] is False, stt2
        U._write(U.STATE_FILE, {"phase": "restart", "running": True, "pid": 999999,
                                "to_sha": "deadbeef0000", "started_at": "2026-01-01 00:00:00",
                                "ended_at": "", "last_ok": None, "last_detail": ""})
        stt3 = U.status()
        assert stt3["phase"] == "failed", stt3

        # 宽限期：健康未通过先保持 running，超时才标 failed
        old_quick = U._quick_health
        try:
            U._quick_health = lambda cfg: False
            U._write(U.STATE_FILE, {"phase": "restart", "running": True, "pid": 999999,
                                    "to_sha": head_now[:12], "started_at": "2026-01-01 00:00:00",
                                    "ended_at": "", "last_ok": None, "last_detail": ""})
            stt_wait = U.status()
            assert stt_wait["running"] is True and stt_wait["phase"] == "restart", stt_wait
            old_ts = time.time() - 200
            os.utime(U.STATE_FILE, (old_ts, old_ts))
            stt_exp = U.status()
            assert stt_exp["running"] is False and stt_exp["phase"] == "failed", stt_exp
        finally:
            U._quick_health = old_quick
    finally:
        U._alive = old_alive

    # 4) 验证真实面板用的 worker 拉起路径（本地测试显式 direct；线上走 systemd-run）
    shutil.copy(os.path.join(HERE, "panel_update.py"), os.path.join(TMP, "panel_update.py"))
    before = set(os.listdir(U.ST))
    old_mode = U.WORKER_MODE
    U.WORKER_MODE = "direct"
    try:
        ok, pid = U._spawn({"action": "update", "pr": "#123", "operator": "tester",
                            "from_sha": g(["rev-parse", "HEAD"])[:12]})
        assert ok, pid
        time.sleep(4)
        after = set(os.listdir(U.ST))
        state = U._state()
        print("spawn probe:", pid, state["phase"], sorted(after - before))
        assert state["phase"] != "idle", "worker 没有写状态文件：" + sorted(after - before)
    finally:
        U.WORKER_MODE = old_mode
    print("ALL_TESTS_PASSED")
finally:
    srv.shutdown()
    shutil.rmtree(TMP, ignore_errors=True)
