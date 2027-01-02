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
    U.FETCH_IPS_FILE = os.path.join(U.ST, "system_update_fetch_ips.json")
    U.FETCH_CHANNEL_FILE = os.path.join(U.ST, "system_update_channel.json")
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

    # 3.5b) 版本号严格解析与数字段比较：不合法的标题绝不当作版本号
    assert U._parse_version("v5.3") == (5, 3)
    assert U._parse_version("5.3.1") == (5, 3, 1)
    assert U._parse_version("v5.4 未发布") is None
    assert U._parse_version("") is None and U._parse_version(None) is None
    assert U._cmp_version("v5.10", "v5.9") == 1
    assert U._cmp_version("v5.3", "5.3.0") == 0
    assert U._cmp_version("v5.4", "v5.3") == 1
    assert U._cmp_version("v5.4 草案", "v5.3") is None
    assert U._release_text("## v5.4 草案\n- 草稿\n") == ("", ["草稿"])
    assert U._release_text("## v5.4\n- 新功能\n") == ("v5.4", ["新功能"])
    print("version parse/compare ok")

    # 3.5c) 关键场景：线上跑 v5.3、上游发布 v5.4 时必须能发现并给出完整提示信息
    #       旧逻辑只看本地缓存的 origin/*，没人 fetch 时上游 v5.4 永远不显示。
    #       这里用临时发布说明固定「本地 v5.3」，避免仓库升版后测试失去意义。
    old_release_file = U.RELEASE_FILE
    local_notes = os.path.join(TMP, "RELEASE_NOTES_local.md")
    with open(local_notes, "w", encoding="utf-8") as f:
        f.write("## v5.3\n- 本地版本 v5.3 测试\n")
    U.RELEASE_FILE = local_notes
    try:
        st0 = U.status()
        assert st0["version"] == "v5.3" and st0["has_update"] is False and st0["behind"] == 0, st0
        pusher = os.path.join(TMP, "pusher")
        g(["clone", "-q", ORIGIN, pusher], cwd=TMP)
        g(["config", "user.name", "test"], cwd=pusher)
        g(["config", "user.email", "test@example.com"], cwd=pusher)
        with open(os.path.join(pusher, "RELEASE_NOTES.md"), "w", encoding="utf-8") as f:
            f.write("## v5.4\n- 目标版本 v5.4 测试\n")
        g(["add", "RELEASE_NOTES.md"], cwd=pusher)
        g(["commit", "-qm", "docs: release v5.4"], cwd=pusher)
        g(["push", "-q", "origin", "master"], cwd=pusher)
        # 还没 fetch：本地缓存的 origin/master 仍是旧的 → 旧行为会完全看不到 v5.4
        stale = U.status()
        assert stale["has_update"] is False and stale["latest_version"] == "", stale
        # ?fetch=1（前端后台轮询/进入更新页会带）→ 发现 v5.4，版本号/短哈希/说明/时间齐全
        U._LAST_FETCH_AT, U._LAST_FETCH_ERR = 0.0, ""
        fresh = U.status(fetch_remote=True)
        print("v5.3 -> v5.4:", fresh["version"], "->", fresh["latest_version"],
              fresh["latest_sha"], "behind", fresh["behind"])
        assert fresh["version"] == "v5.3", fresh
        assert fresh["has_update"] is True and fresh["behind"] == 1 and fresh["ahead"] == 0, fresh
        assert fresh["latest_version"] == "v5.4" and fresh["version_cmp"] == 1, fresh
        assert fresh["latest_notes"] == ["目标版本 v5.4 测试"], fresh
        assert fresh["latest_sha"] == g(["rev-parse", "--short", "origin/master"]), fresh
        assert fresh["latest_msg"] == "docs: release v5.4" and fresh["latest_at"], fresh
        assert fresh["check_error"] == "", fresh
        assert fresh["head_at"] and fresh["head_msg"], fresh
        # 没有 RELEASE_NOTES.md 的提交 → 目标版本为空，绝不编造
        assert U._release_at(REPO, "HEAD") == ("", [])

        # fetch 节流：同一窗口内只真正 fetch 一次；失败结果在窗口内保持一致
        old_git, old_last, old_err = U._git, U._LAST_FETCH_AT, U._LAST_FETCH_ERR
        calls = []
        try:
            U._git = lambda repo, *a, **kw: (calls.append(a), (0, ""))[1]
            U._LAST_FETCH_AT, U._LAST_FETCH_ERR = 0.0, ""
            assert U._fetch_remote({"repo_dir": REPO, "remote": "origin", "branch": "master"}) == ""
            assert U._fetch_remote({"repo_dir": REPO, "remote": "origin", "branch": "master"}) == ""
            assert len(calls) == 1 and calls[0][:3] == ("fetch", "origin", "master"), calls
            assert U._release_at(REPO, "origin/master")[0] == "v5.4"
            U._LAST_FETCH_AT = 0.0
            U._git = lambda repo, *a, **kw: (125, "boom")
            err = U._fetch_remote({"repo_dir": REPO, "remote": "origin", "branch": "master"})
            assert err.startswith("拉取远端失败"), err
            assert U._fetch_remote({"repo_dir": REPO, "remote": "origin", "branch": "master"}) == err
        finally:
            U._git, U._LAST_FETCH_AT, U._LAST_FETCH_ERR = old_git, old_last, old_err
    finally:
        U.RELEASE_FILE = old_release_file

    # 本地快进后恢复「已是最新」；本地领先也不得误报有更新
    g(["merge", "--ff-only", "-q", "origin/master"])
    st_done = U.status()
    assert st_done["has_update"] is False and st_done["latest_version"] == "v5.4", st_done
    with open(os.path.join(REPO, "app.py"), "a") as f:
        f.write("# local only\n")
    g(["add", "app.py"])
    g(["commit", "-qm", "local only"])
    st2 = U.status()
    assert st2["has_update"] is False and st2["ahead"] == 1 and st2["behind"] == 0, st2
    g(["reset", "--hard", "-q", "origin/master"])
    print("has_update / fetch throttle ok")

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

    # 3.8) v5.6/v5.7：远端拉取多线路短超时回退（旧固定 IP/DNS 失效时仍能在预算内成功）
    old_git, old_last, old_err = U._git, U._LAST_FETCH_AT, U._LAST_FETCH_ERR
    calls = []
    first_ip = U.FETCH_FALLBACK_IPS[0]

    def _fake_fetch_git(repo, *a, **kw):
        calls.append(a)
        if "http.curloptresolve=github.com:443:" + first_ip in a:
            return 0, "ok"
        return 125, "timeout"

    try:
        U._git = _fake_fetch_git
        U._LAST_FETCH_AT, U._LAST_FETCH_ERR = 0.0, ""
        cfg_t = {"repo_dir": REPO, "remote": "origin", "branch": "master"}
        err_f = U._fetch_remote(cfg_t, force=True, budget=12.0)
        assert err_f == "", err_f
        assert calls[0][:3] == ("fetch", "origin", "master"), calls[0]
        assert calls[1][:3] == ("remote", "get-url", "origin"), calls[1]
        assert len(calls) >= 3 and any("http.curloptresolve=github.com:443:" + first_ip in x for x in calls[2]), calls[:4]
        assert any("+refs/heads/master:refs/remotes/origin/master" in x for x in calls[2]), calls[2]
        # 全部失败时返回明确错误，且尝试次数受候选列表限制（不无限重试）
        calls[:] = []
        U._LAST_FETCH_AT = 0.0
        U._git = lambda repo, *a, **kw: (calls.append(a), (125, "timeout"))[1]
        err_f2 = U._fetch_remote(cfg_t, force=True, budget=12.0)
        assert err_f2.startswith("拉取远端失败"), err_f2
        assert 3 <= len(calls) <= 3 + len(U.FETCH_FALLBACK_IPS), len(calls)
        # force=True 可绕过 5 秒节流；普通调用仍节流
        calls[:] = []
        U._LAST_FETCH_AT, U._LAST_FETCH_ERR = time.time(), "cached_err"
        assert U._fetch_remote(cfg_t) == "cached_err" and not calls
        assert U._fetch_remote(cfg_t, force=True, budget=12.0).startswith("拉取远端失败")
        assert calls, "force=True 应真正尝试fetch"
    finally:
        U._git, U._LAST_FETCH_AT, U._LAST_FETCH_ERR = old_git, old_last, old_err
    print("fetch fallback ok")

    # 3.9) v5.7：origin 是 ghproxy 代理时，回退自动提取直连 GitHub 地址并按 IP 拉取，
    #      且用显式 refspec 更新 origin/<branch>（按 URL fetch 不会自动更新远端跟踪分支）
    calls[:] = []

    def _proxy_git(repo, *a, **kw):
        calls.append(a)
        if a[:3] == ("remote", "get-url", "origin"):
            return 0, "https://ghproxy.net/https://github.com/SuiDiFi/ai-kefu-duty-panel.git"
        if "fetch" in a and "http.curloptresolve=github.com:443:" + first_ip in a:
            return 0, "ok"
        return 125, "timeout"

    try:
        U._git = _proxy_git
        U._LAST_FETCH_AT, U._LAST_FETCH_ERR = 0.0, ""
        err_p = U._fetch_remote(cfg_t, force=True, budget=12.0)
        assert err_p == "", err_p
        fb = [c for c in calls if "fetch" in c and "http.curloptresolve=github.com:443:" + first_ip in c]
        assert fb, calls
        c0 = fb[0]
        assert "fetch" in c0 and "https://github.com/SuiDiFi/ai-kefu-duty-panel.git" in c0, c0
        assert "+refs/heads/master:refs/remotes/origin/master" in c0, c0
        assert not any("ghproxy.net" in str(x) for x in c0), c0
        # v5.8：主通道失败后先运行时探测（ls-remote），真实 fetch 成功的 IP 写入缓存与通道状态
        assert any("ls-remote" in c for c in calls), calls
        chv, chw = U._channel_view()
        assert chv and chv["primary_ok"] is False and chv["fallback_used"] is True, chv
        assert chv["fallback_ip"] == first_ip and chv["ok"] is True, chv
        assert "主通道拉取失败" in chw and "备用线路" in chw, chw
        ips_cache = U._read(U.FETCH_IPS_FILE, {})
        assert ips_cache.get("ok") and ips_cache["ok"][0]["ip"] == first_ip, ips_cache
        # 非 GitHub 的自建 remote 不强行改直连，退回 remote 名回退
        U._git = lambda repo, *a, **kw: (0, "https://git.example.com/team/repo.git") if a[:2] == ("remote", "get-url") else (125, "timeout")
        assert U._direct_github_url(REPO, "origin") == ""
        U._git = lambda repo, *a, **kw: (0, "git@github.com:Foo/Bar.git")
        assert U._direct_github_url(REPO, "origin") == "https://github.com/Foo/Bar.git"
    finally:
        U._git, U._LAST_FETCH_AT, U._LAST_FETCH_ERR = old_git, old_last, old_err
    print("fetch proxy fallback ok")

    # 3.10) v5.8：可配置 IP 池 + 运行时探测刷新 + 主通道异常提示/恢复清除 + 更新页提示
    assert U._fallback_ip_pool({}) == list(U.FETCH_FALLBACK_IPS)
    assert U._fallback_ip_pool({"fetch_fallback_ips": "10.0.0.1, 10.0.0.2;bad 10.0.0.1"}) == ["10.0.0.1", "10.0.0.2"]
    assert U._fallback_ip_pool({"fetch_fallback_ips": ["bad", "999.1.1.1"]}) == list(U.FETCH_FALLBACK_IPS)
    assert U._fallback_ip_pool({"fetch_fallback_ips": ["10.0.0.5"]}) == ["10.0.0.5"]
    direct_url = "https://github.com/SuiDiFi/ai-kefu-duty-panel.git"
    for _p in (U.FETCH_IPS_FILE, U.FETCH_CHANNEL_FILE):
        try:
            os.remove(_p)
        except Exception:
            pass
    pool = ["10.0.0.1", "10.0.0.2", "10.0.0.3"]
    calls = []

    def _pool_git(repo, *a, **kw):
        calls.append(a)
        if a[:3] == ("remote", "get-url", "origin"):
            return 0, "https://ghproxy.net/" + direct_url
        if "ls-remote" in a:
            if "http.curloptresolve=github.com:443:10.0.0.3" in a:
                return 0, "sha\trefs/heads/master"
            return 124, "timeout"
        if "fetch" in a and "http.curloptresolve=github.com:443:10.0.0.3" in a:
            return 0, "ok"
        return 124, "timeout"

    cfg_pool = {"repo_dir": REPO, "remote": "origin", "branch": "master",
                "fetch_fallback_ips": "10.0.0.1,10.0.0.2,10.0.0.3",
                "fetch_probe_timeout_sec": 0.5, "fetch_probe_total_sec": 1.0}
    try:
        U._git = _pool_git
        U._LAST_FETCH_AT, U._LAST_FETCH_ERR = 0.0, ""
        err_pool = U._fetch_remote(cfg_pool, force=True, budget=12.0)
        assert err_pool == "", err_pool
        probe_calls = [c for c in calls if "ls-remote" in c]
        assert len(probe_calls) == 3 and all(any(ip in str(c) for c in probe_calls) for ip in pool), probe_calls
        fetch_calls = [c for c in calls if "fetch" in c]
        # 第 1 次是主通道 fetch origin；回退先试实时探测可用的 10.0.0.3，不使用内置池 IP
        assert fetch_calls[0][:3] == ("fetch", "origin", "master"), fetch_calls[0]
        assert "http.curloptresolve=github.com:443:10.0.0.3" in fetch_calls[1], fetch_calls[:3]
        assert not any("140.82.116.3" in str(c) for c in calls), calls
        cache = U._read(U.FETCH_IPS_FILE, {})
        assert cache.get("ok") and cache["ok"][0]["ip"] == "10.0.0.3" and cache.get("direct") == direct_url, cache
        chv, chw = U._channel_view()
        assert chv["primary_ok"] is False and chv["fallback_used"] is True and chv["fallback_ip"] == "10.0.0.3", chv
        assert "主通道拉取失败" in chw and "10.0.0.3" in chw, chw
        st_page = U.status()
        assert st_page.get("check_warning") == chw and st_page["fetch_channel"]["fallback_ip"] == "10.0.0.3", st_page.get("check_warning")
        # 缓存 TTL 内不重复探测：第二次回退直接用缓存 IP
        calls[:] = []
        U._LAST_FETCH_AT, U._LAST_FETCH_ERR = 0.0, ""
        err_pool2 = U._fetch_remote(cfg_pool, force=True, budget=12.0)
        assert err_pool2 == "", err_pool2
        assert not any("ls-remote" in c for c in calls), "TTL 内不应重复探测：%r" % calls[:3]
        f2 = [c for c in calls if "fetch" in c]
        assert "http.curloptresolve=github.com:443:10.0.0.3" in f2[1], f2[:2]
        # 主通道恢复后清除 check_warning
        U._git = lambda repo, *a, **kw: (0, "ok") if "fetch" in a else (0, "")
        U._LAST_FETCH_AT, U._LAST_FETCH_ERR = 0.0, ""
        assert U._fetch_remote(cfg_pool, force=True, budget=12.0) == ""
        chv2, chw2 = U._channel_view()
        assert chv2["primary_ok"] is True and chw2 == "", (chv2, chw2)
        assert U.status().get("check_warning") == ""
        # 全部通道失败时给出明确错误与告警文案
        U._git = lambda repo, *a, **kw: (0, direct_url) if a[:2] == ("remote", "get-url") else (124, "timeout")
        U._LAST_FETCH_AT, U._LAST_FETCH_ERR = 0.0, ""
        err_all = U._fetch_remote(cfg_pool, force=True, budget=4.0)
        assert err_all.startswith("拉取远端失败") and "主通道" in err_all and "备用线路" in err_all, err_all
        chv3, chw3 = U._channel_view()
        assert chv3["primary_ok"] is False and chv3["fallback_used"] is False and chv3["ok"] is False, chv3
        assert "备用线路也未能拉取成功" in chw3, chw3
    finally:
        U._git, U._LAST_FETCH_AT, U._LAST_FETCH_ERR = old_git, old_last, old_err
    # 更新页必须展示主通道异常提示（两份 HTML 内容一致）
    page_a = open(os.path.join(HERE, "_page_v5.html"), encoding="utf-8").read()
    page_b = open(os.path.join(HERE, "panel_page.html"), encoding="utf-8").read()
    assert "check_warning" in page_a and "拉取通道" in page_a and "updChannelWarn" in page_a
    assert page_a.replace("\r\n", "\n") == page_b.replace("\r\n", "\n")
    print("fetch v5.8 probe/config/channel warning ok")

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
