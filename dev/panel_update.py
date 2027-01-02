# -*- coding: utf-8 -*-
"""panel_update.py — 值守台后台「系统更新」引擎（2026-12-07）

设计要点：
1. 只接受「已合并 PR」：更新前必须给出 PR 编号或合并提交 SHA，并校验它是 merge commit
   且已存在于远端分支上。直接推代码 / 未走 PR 的提交一律拒绝。
2. 真更新跑在**独立 worker 进程**：更新会重启 kefu-panel 自己，
   若放在面板线程里，进程一重启状态就丢了。面板只负责校验 + 拉起 worker，
   之后通过 state/log 文件回显进度（SSE 只做提醒，轮询才是真相）。
3. 失败自动回滚：打 git tag 备份 → 拉代码 → 语法自检 → 重启 → 健康检查；
   任一步失败就 reset --hard 回备份 tag 并重启，再失败则落告警文件 + 可选 webhook。
4. 无通用 shell 执行面：所有命令都是固定白名单，PR 参数正则校验后才进 git 参数。
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import shutil
import sys
import threading
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
ST = os.path.join(BASE, "state")
RELEASE_FILE = os.path.join(BASE, "RELEASE_NOTES.md")
CFG_FILE = os.path.join(ST, "system_update.json")
STATE_FILE = os.path.join(ST, "system_update_state.json")
LOG_FILE = os.path.join(ST, "system_update.log")
ALERT_FILE = os.path.join(ST, "system_update_alert.json")
JOB_PREFIX = "system_update_job_"
LOG_MAX = 500
# auto = 用 systemd-run 独立 transient unit（线上）；direct 仅本地/非 systemd 测试显式使用
WORKER_MODE = os.environ.get("KEFU_UPDATE_WORKER_MODE", "auto").strip().lower()
RECOVER_GRACE_SEC = 90
_VER_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$", re.I)
_FETCH_LOCK = threading.Lock()
_LAST_FETCH_AT = 0.0
_LAST_FETCH_ERR = ""
FETCH_MIN_INTERVAL = 5
# 远端拉取容错（2027-01-02 v5.6）：GitHub 直连 DNS 或旧固定 IP 可能在部分线路失效，
# 旧实现一次 git fetch 超时 120s 会把「点更新」请求卡过浏览器 20s 超时（nginx 499），任务根本没创建。
# 现在：主通道（仓库当前 git 配置/DNS）失败后，按候选 IP 用 `git -c http.curloptresolve=...`
# 逐个短超时重试；总时长受 budget 限制，失败时调用方可用已缓存的远端引用继续或明确报错。
FETCH_ATTEMPT_TIMEOUT = 4.0
# v5.7（2027-01-02）：GitHub 线路封锁会轮换，候选 IP 池扩为近期实测可用的一组
# （140.82.116.3/121.4/113.4/114.4、20.200.245.247、4.237.22.38 等），可用者排前。
FETCH_FALLBACK_IPS = ("140.82.116.3", "140.82.121.4", "140.82.113.4", "140.82.114.4",
                      "20.200.245.247", "4.237.22.38", "140.82.112.3", "140.82.114.3",
                      "20.247.166.64")
# v5.8（2027-01-02）：不再依赖仓库里持久化的 http.curloptresolve 单 IP pin。
#   * 回退候选池可由 state/system_update.json 的 fetch_fallback_ips 覆盖；
#   * 主通道失败后按 TTL 运行时并发探测候选 IP（结果缓存 state/system_update_fetch_ips.json），
#     每次回退仍用 `git -c http.curloptresolve=...` 显式携带当次 IP（命令级 -c 覆盖仓库旧 pin）；
#   * 主通道失败/备用线路接管记录到 state/system_update_channel.json，status() 暴露
#     fetch_channel 与 check_warning，更新页显示明确提示；主通道恢复后自动清除提示。
FETCH_IPS_FILE = os.path.join(ST, "system_update_fetch_ips.json")
FETCH_CHANNEL_FILE = os.path.join(ST, "system_update_channel.json")
_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
_GITHUB_URL_RE = re.compile(r"https?://(?:www\.)?github\.com/[^\s]+", re.I)
PHASES = ("idle", "precheck", "backup", "pull", "verify", "restart",
          "health", "success", "rollback", "rolled_back", "failed")

DEFAULT_SERVICES = [
    "kefu-panel.service",
    "kefu-ai.service",
    "kefu-watch.service",
    "kefu-clawbot.service",
    "kefu-mobile.service",
]
DEFAULT_CFG = {
    "enabled": True,
    "system": "kefu_panel",
    "repo_dir": BASE,
    "branch": "main",
    "remote": "origin",
    "services": list(DEFAULT_SERVICES),
    "health_url": "http://127.0.0.1:8899/api/session",
    "allowed_users": [],          # 空 = 所有已登录管理员（面板只有一个管理员账号）
    "alert_webhook": "",          # 可选：失败/回滚失败时 POST JSON，不放任何密钥
    "health_wait_sec": 60,
    # v5.8 远端拉取回退（全部可选，不填即用内置默认）：
    "fetch_fallback_ips": [],     # GitHub 回退候选 IPv4 池（数组或逗号分隔字符串）；空=内置池
    "fetch_probe_ttl_sec": 1800,  # 动态探测缓存有效期（秒）；<=0 表示每次回退都实时探测刷新
    "fetch_probe_timeout_sec": 1.8,  # 单个候选 IP 的 ls-remote 探测超时（秒，0.5–4）
    "fetch_probe_total_sec": 2.5,    # 整轮并发探测最长等待（秒，1–5）
}
DEFAULT_STATE = {
    "phase": "idle", "running": False, "pid": 0, "action": "",
    "pr": "", "operator": "", "from_sha": "", "to_sha": "", "backup_tag": "",
    "started_at": "", "ended_at": "", "last_ok": None, "last_detail": "",
}


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp." + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _cfg():
    d = _read(CFG_FILE, {})
    out = dict(DEFAULT_CFG)
    if isinstance(d, dict):
        out.update(d)
    return out


def _state():
    d = _read(STATE_FILE, {})
    out = dict(DEFAULT_STATE)
    if isinstance(d, dict):
        out.update(d)
    return out


def _clean(text, limit=400):
    """日志脱敏：任何 token/pass/key/secret=xxx 都只留键名；超长截断。"""
    s = str(text or "")
    s = re.sub(r"(?i)\b(token|passwd|password|pass|secret|api[_-]?key|key)=([^\s&'\"]+)",
               r"\1=***", s)
    lines = [x[:200] for x in s.splitlines() if x.strip()]
    return "\n".join(lines[-12:])[:limit]


def _log(step, text, level="info"):
    """追加一条 JSONL 日志；id 取现有最大值 +1（worker 与面板不同进程，不用内存计数）。"""
    try:
        items = _logs(0)
        nid = (items[-1].get("id") or 0) + 1 if items else 1
    except Exception:
        nid = 1
    row = {"id": nid, "at": _now(), "step": step,
           "level": level, "text": _clean(text)}
    os.makedirs(ST, exist_ok=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        try:
            os.chmod(LOG_FILE, 0o600)
        except Exception:
            pass
        # 控制体积：只留最近 LOG_MAX 条
        if nid % 50 == 0:
            allrows = _logs(0)
            if len(allrows) > LOG_MAX:
                with open(LOG_FILE, "w", encoding="utf-8") as f:
                    for r in allrows[-LOG_MAX:]:
                        f.write(json.dumps(r, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return row


def _logs(since=0):
    out = []
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if isinstance(r, dict) and int(r.get("id") or 0) > int(since or 0):
                    out.append(r)
    except Exception:
        pass
    return out[-LOG_MAX:]


def _cmd(args, cwd=None, timeout=120):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"   # 绝不弹交互凭证
    env["LC_ALL"] = "C"
    try:
        p = subprocess.run(list(args), cwd=cwd or BASE, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return p.returncode, _clean(p.stdout)
    except subprocess.TimeoutExpired:
        return 124, "命令超时（%ss）" % timeout
    except Exception as e:
        return 125, _clean(str(e))


def _git(repo, *args, timeout=90):
    return _cmd(["git"] + list(args), cwd=repo, timeout=timeout)


def _git_raw(repo, *args, timeout=60):
    """同 _git，但不做 _clean 截断/脱敏——用于读取完整 RELEASE_NOTES 等文件内容。"""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    try:
        p = subprocess.run(["git"] + list(args), cwd=repo, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return p.returncode, (p.stdout or "")
    except subprocess.TimeoutExpired:
        return 124, ""
    except Exception as e:
        return 125, str(e)


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _resolve_pr(repo, pr, remote, branch):
    """PR 编号 / 合并提交 SHA → 提交哈希。找不到或不是 merge commit 就报错。"""
    s = str(pr or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9A-Za-z\-]{1,40}", s):
        return False, "PR 只能填数字编号或提交 SHA（1-40 位字母数字/横线）", ""
    sha = ""
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", s):
        rc, out = _git(repo, "rev-parse", "--verify", s + "^{commit}")
        if rc == 0:
            sha = out.strip().splitlines()[-1] if out.strip() else ""
    if not sha and s.isdigit():
        rc, out = _git(repo, "log", "--all", "--grep=#" + s, "--format=%H", "-n", "5")
        if rc == 0 and out.strip():
            sha = out.strip().splitlines()[0]
    if not sha:
        return False, "找不到该 PR 对应的提交：%s（确认已合并并 fetch 过）" % s, ""
    # 允许两类提交：① 真 merge commit（≥2 父）；② squash 合并（仓库用 squash，
    # 提交标题带 (#123)，是 PR 合并的产物）。其它直推提交一律拒绝。
    rc, out = _git(repo, "rev-list", "--parents", "-n", "1", sha)
    parts = (out or "").split()
    is_merge = rc == 0 and len(parts) >= 3
    is_squash = False
    if not is_merge:
        rc2, msg = _git(repo, "log", "-1", "--format=%s", sha)
        is_squash = rc2 == 0 and re.search(r"\(#\d+\)", msg or "") is not None
    if not (is_merge or is_squash):
        return False, "该提交不是 PR 合并提交（merge 或带 (#编号) 的 squash），拒绝部署", ""
    # 必须已经落在远端目标分支上
    rc, _ = _git(repo, "merge-base", "--is-ancestor", sha, remote + "/" + branch)
    if rc != 0:
        return False, "该合并提交不在 %s/%s 上，拒绝部署" % (remote, branch), ""
    return True, "已校验 PR 合并提交", sha[:12]


def _parse_version(text):
    """严格解析版本号（v5.3 / 5.3.1）；不合法返回 None，绝不把任意标题当版本。"""
    m = _VER_RE.match(str(text or "").strip())
    if not m:
        return None
    try:
        return tuple(int(x) for x in m.group(1).split("."))
    except Exception:
        return None


def _cmp_version(a, b):
    """按数字段比较版本号；任一方不合法返回 None。返回 -1/0/1。"""
    ta, tb = _parse_version(a), _parse_version(b)
    if ta is None or tb is None:
        return None
    n = max(len(ta), len(tb))
    ta = ta + (0,) * (n - len(ta))
    tb = tb + (0,) * (n - len(tb))
    return (ta > tb) - (ta < tb)


def _release_text(text):
    """解析 RELEASE_NOTES 文本顶部一段：返回 (版本号, 升级说明行列表)。"""
    title, notes = "", []
    started = False
    for line in str(text or "").splitlines():
        s = line.strip()
        if s.startswith("## "):
            if started:
                break
            raw = s[3:].strip()
            # 版本号必须符合 vX.Y[.Z]；不符合的标题不显示为版本号
            title = raw if _parse_version(raw) is not None else ""
            started = True
            continue
        if started and s.startswith("- "):
            notes.append(s[2:].strip())
        elif started and s and not s.startswith("#"):
            # 段落正文里的非列表行也收进来（说明可能不是列表）
            notes.append(s)
    return title, notes[:8]


def _release():
    """读本地 RELEASE_NOTES.md 顶部一段：返回 (版本号, 升级说明行列表)。读不到返回空。"""
    try:
        with open(RELEASE_FILE, encoding="utf-8") as f:
            return _release_text(f.read())
    except Exception:
        return "", []


def _release_at(repo, rev):
    """从指定提交（如 origin/main）读取 RELEASE_NOTES.md；目标版本只认仓库真实内容。"""
    for path in ("dev/RELEASE_NOTES.md", "RELEASE_NOTES.md"):
        rc, out = _git_raw(repo, "show", "%s:%s" % (rev, path), timeout=20)
        if rc == 0 and out.strip():
            return _release_text(out)
    return "", []


def _fmt_git_time(s):
    """'2026-12-25 22:42:41 +0800' -> '2026-12-25 22:42:41'。"""
    parts = str(s or "").strip().split()
    if len(parts) >= 2:
        return " ".join(parts[:2])
    return parts[0] if parts else ""


def _direct_github_url(repo, remote):
    """把 origin 的 URL 解析成直连 GitHub 地址（用于按 IP 回退拉取）。

    线上 origin 可能是 ghproxy 等代理（如 https://ghproxy.net/https://github.com/OWNER/REPO.git），
    此时 `-c http.curloptresolve=github.com:443:<ip>` 对代理主机不生效，回退会全部失败；
    这里从 URL 中提取 https://github.com/OWNER/REPO(.git) 作为回退直连目标。
    非 GitHub 仓库返回空串，调用方继续用 remote 名回退（保持兼容）。
    """
    rc, out = _git(repo, "remote", "get-url", remote, timeout=10)
    url = (out or "").strip()
    if rc != 0 or not url:
        return ""
    m = _GITHUB_URL_RE.search(url)
    if m:
        return m.group(0)
    if url.startswith("git@github.com:"):
        return "https://github.com/" + url.split(":", 1)[1]
    return ""


def _valid_ipv4(ip):
    m = _IPV4_RE.fullmatch(str(ip or "").strip())
    if not m:
        return False
    try:
        return all(0 <= int(x) <= 255 for x in m.groups())
    except Exception:
        return False


def _fallback_ip_pool(cfg):
    """回退候选 IP 池：state/system_update.json 的 fetch_fallback_ips 优先，否则内置池。

    配置支持 IPv4 数组或逗号/空格分隔字符串；只接受合法 IPv4（防止任意字符串进入 git 参数），
    没有合法项时回退内置 FETCH_FALLBACK_IPS。
    """
    raw = (cfg or {}).get("fetch_fallback_ips")
    vals = []
    if isinstance(raw, str):
        vals = re.split(r"[\s,;]+", raw.strip())
    elif isinstance(raw, (list, tuple)):
        vals = list(raw)
    out = []
    for v in vals:
        ip = str(v or "").strip()
        if _valid_ipv4(ip) and ip not in out:
            out.append(ip)
    return out or list(FETCH_FALLBACK_IPS)


def _probe_opts(cfg):
    def _num(key, default, lo, hi):
        try:
            v = float((cfg or {}).get(key, default))
        except Exception:
            v = float(default)
        return max(lo, min(hi, v))
    return (_num("fetch_probe_ttl_sec", 1800, 0, 7 * 86400),
            _num("fetch_probe_timeout_sec", 1.8, 0.5, 4.0),
            _num("fetch_probe_total_sec", 2.5, 1.0, 5.0))


def _cached_ips(direct, ttl, pool):
    """返回 TTL 内且在候选池中的最近可用 IP 排序。

    无缓存 / 已过期 / 仓库不匹配 / ttl<=0 返回 None（触发实时探测）；有效但空的结果返回 []。
    """
    if ttl <= 0:
        return None
    c = _read(FETCH_IPS_FILE, {})
    if not isinstance(c, dict):
        return None
    try:
        at = float(c.get("at") or 0)
    except Exception:
        at = 0
    if not at or time.time() - at > ttl:
        return None
    if str(c.get("direct") or "") != str(direct or ""):
        return None
    ok = c.get("ok")
    if not isinstance(ok, list):
        return None
    out = []
    for x in ok:
        ip = x.get("ip") if isinstance(x, dict) else str(x)
        if ip in pool and ip not in out:
            out.append(ip)
    return out


def _remember_working_ip(direct, ip, pool, ms=None):
    """把本次真实回退成功的 IP 写进缓存最前（保留其余可用 IP），后续拉取优先使用。"""
    prev = _read(FETCH_IPS_FILE, {})
    rows = []
    if (isinstance(prev, dict) and str(prev.get("direct") or "") == str(direct or "")
            and isinstance(prev.get("ok"), list)):
        for x in prev["ok"]:
            pip = x.get("ip") if isinstance(x, dict) else str(x)
            if pip in pool and pip != ip and pip not in [r["ip"] for r in rows]:
                row = {"ip": pip}
                if isinstance(x, dict) and x.get("ms") is not None:
                    row["ms"] = x.get("ms")
                rows.append(row)
    row = {"ip": ip}
    if ms is not None:
        row["ms"] = int(ms)
    _write(FETCH_IPS_FILE, {"at": time.time(), "direct": direct,
                            "ok": [row] + rows[:max(0, len(pool) - 1)],
                            "probed": list(pool)})


def _probe_fallback_ips(repo, direct, branch, ips, timeout=1.8, total=2.5):
    """运行时并发探测候选 IP（git ls-remote，按握手+引用列表耗时排序），总等待不超过 total 秒。

    探测只用于排序候选，真正拉取仍逐个执行 git fetch；全部探测失败时按候选池原顺序继续尝试。
    `-c http.curloptresolve=...` 只在单次命令生效，会覆盖仓库里持久化的旧 pin，不依赖它。
    """
    results = []
    lock = threading.Lock()

    def _one(ip):
        t0 = time.time()
        rc, out = _git(repo, "-c", "http.curloptresolve=github.com:443:" + ip,
                       "ls-remote", direct, "refs/heads/" + branch, timeout=timeout)
        if rc == 0 and (out or "").strip():
            with lock:
                results.append((round((time.time() - t0) * 1000.0, 1), ip))

    threads = [threading.Thread(target=_one, args=(ip,), daemon=True) for ip in ips]
    for t in threads:
        t.start()
    end = time.time() + max(0.3, float(total or 1.0))
    for t in threads:
        t.join(max(0.0, end - time.time()))
    with lock:
        snap = list(results)
    snap.sort()
    return [ip for _, ip in snap]


def _record_channel(primary_ok, primary_err="", fallback_used=False, fallback_ip="", ok=False,
                    budget=0.0, repeat_sec=1800):
    """持久化最近一次拉取的通道健康状态；返回 (row, should_log, prev)。

    主通道失败后即使备用线路成功也会记录 primary_ok=false，供 status() 和更新页给出
    「主通道（代理/默认线路）异常，已切换备用线路」的明确提示；同状态 30 分钟内不重复刷日志。
    """
    prev = _read(FETCH_CHANNEL_FILE, {})
    if not isinstance(prev, dict):
        prev = {}
    now_ts = time.time()
    row = {
        "at": _now(), "ts": int(now_ts),
        "primary_ok": bool(primary_ok),
        "primary_err": "" if primary_ok else (_clean(primary_err or "超时")[:160] or "超时"),
        "fallback_used": bool(fallback_used and not primary_ok),
        "fallback_ip": str(fallback_ip or "") if (fallback_used and not primary_ok) else "",
        "ok": bool(ok),
        "budget": round(float(budget or 0), 1),
    }
    try:
        last_log = float(prev.get("logged_ts") or 0)
    except Exception:
        last_log = 0.0
    changed = ((not prev) or bool(prev.get("primary_ok")) != row["primary_ok"]
               or (prev.get("fallback_ip") or "") != row["fallback_ip"]
               or bool(prev.get("ok")) != row["ok"])
    should_log = changed or (now_ts - last_log >= repeat_sec)
    if should_log:
        row["logged_ts"] = int(now_ts)
    elif prev.get("logged_ts"):
        row["logged_ts"] = prev["logged_ts"]
    _write(FETCH_CHANNEL_FILE, row)
    return row, should_log, prev


def _channel_view():
    """给 status() 的通道视图与告警文案；主通道正常或尚无记录时无提示。"""
    c = _read(FETCH_CHANNEL_FILE, {})
    if not isinstance(c, dict) or not c.get("at"):
        return None, ""
    view = {"at": c.get("at") or "", "primary_ok": bool(c.get("primary_ok")),
            "primary_err": c.get("primary_err") or "",
            "fallback_used": bool(c.get("fallback_used")),
            "fallback_ip": c.get("fallback_ip") or "", "ok": bool(c.get("ok"))}
    warn = ""
    if not view["primary_ok"]:
        err = view["primary_err"] or "超时/不可达"
        if view["fallback_used"] and view["ok"]:
            via = (" " + view["fallback_ip"]) if view["fallback_ip"] else ""
            warn = ("主通道拉取失败（%s），已自动切换备用线路%s 成功；请检查当前 origin 代理/默认通道是否失效。"
                    % (err, via))
        elif not view["ok"]:
            warn = ("主通道拉取失败（%s），备用线路也未能拉取成功（%s）；请检查服务器到 GitHub/代理的网络后重试。"
                    % (err, view["at"] or "—"))
    return view, warn


def _try_fallback_ips(repo, remote, direct, refspec, ips, attempted, deadline):
    """在 deadline 内逐个尝试候选 IP；成功返回 (True, ip, ms, "")，全失败返回 (False, "", None, err)。"""
    last_err = ""
    for ip in ips:
        if ip in attempted:
            continue
        left = deadline - time.time()
        if left <= 0.4:
            break
        attempted.add(ip)
        per = min(FETCH_ATTEMPT_TIMEOUT, left)
        t0 = time.time()
        if direct:
            rc, out = _git(repo, "-c", "http.curloptresolve=github.com:443:" + ip,
                           "fetch", direct, refspec, timeout=per)
        else:
            rc, out = _git(repo, "-c", "http.curloptresolve=github.com:443:" + ip,
                           "fetch", remote, refspec, timeout=per)
        if rc == 0:
            return True, ip, round((time.time() - t0) * 1000.0, 1), ""
        last_err = ((("direct ip %s: " % ip) if direct else ("ip %s: " % ip)) + _clean(out))[:120]
    return False, "", None, last_err


def _fetch_remote(cfg, force=False, budget=9.0):
    """按需 fetch 远端（带锁 + 节流 + 多线路短超时回退），返回错误文本或空串。

    并发请求不静默跳过：等锁最多 3 秒，拿到锁后若已过窗口直接返回上次结果，
    保证同一时刻多个检查不会一个看到新版本、另一个看到旧缓存。
    force=True 用于「点更新」：忽略 5 秒节流，但总耗时受 budget 限制（避免卡过前端超时）。
    v5.7：回退统一用显式 refspec 更新 refs/remotes/<remote>/<branch>（按 URL 拉取不会自动
    更新远端跟踪分支）；若 origin 是代理 URL，则直接从原 URL 提取 GitHub 直连地址再按 IP 试。
    v5.8：主通道失败后不再盲目按固定顺序试：候选池可由配置覆盖，按 TTL 运行时探测刷新，
    本次真实成功的 IP 写回缓存优先；主通道失败/恢复记录到通道状态，供页面明确提示。
    主通道始终先用仓库当前 origin 配置；不读取也不依赖仓库里持久化的 http.curloptresolve pin。
    """
    global _LAST_FETCH_AT, _LAST_FETCH_ERR
    now = time.time()
    if not force and now - _LAST_FETCH_AT < FETCH_MIN_INTERVAL:
        return _LAST_FETCH_ERR
    if not _FETCH_LOCK.acquire(timeout=3):
        return _LAST_FETCH_ERR
    try:
        if not force and time.time() - _LAST_FETCH_AT < FETCH_MIN_INTERVAL:
            return _LAST_FETCH_ERR
        repo = cfg.get("repo_dir") or BASE
        remote = cfg.get("remote") or "origin"
        branch = cfg.get("branch") or "main"
        refspec = "+refs/heads/%s:refs/remotes/%s/%s" % (branch, remote, branch)
        budget = max(2.0, float(budget or 9.0))
        deadline = time.time() + budget
        # 1) 主通道：仓库当前 origin 配置（代理 URL 走代理；直连 URL 走 DNS），单次短超时
        per = min(FETCH_ATTEMPT_TIMEOUT, max(0.5, deadline - time.time()))
        rc, out = _git(repo, "fetch", remote, branch, timeout=per)
        if rc == 0:
            _LAST_FETCH_AT = time.time()
            _LAST_FETCH_ERR = ""
            _row, _log_it, _prev = _record_channel(primary_ok=True, ok=True, budget=budget)
            if _log_it and isinstance(_prev, dict) and _prev and not _prev.get("primary_ok"):
                _log("fetch", "主通道拉取已恢复正常")
            return ""
        primary_err = _clean(out) or "超时"
        direct = _direct_github_url(repo, remote)
        pool = _fallback_ip_pool(cfg)
        ttl, per_to, total_to = _probe_opts(cfg)
        ordered = list(pool)
        probe_note = ""
        if direct:
            cached = _cached_ips(direct, ttl, pool)
            if cached is not None:
                ordered = cached + [x for x in pool if x not in cached]
                probe_note = "缓存可用%d/%d" % (len(cached), len(pool))
            else:
                p_left = deadline - time.time()
                if p_left > 1.3:
                    probed = _probe_fallback_ips(repo, direct, branch, pool, timeout=per_to,
                                                 total=min(total_to, max(0.8, p_left - 0.7)))
                    ordered = probed + [x for x in pool if x not in probed]
                    probe_note = "实时探测可用%d/%d" % (len(probed), len(pool))
                else:
                    probe_note = "预算不足未探测"
        attempted = set()
        ok, used_ip, used_ms, last_err = _try_fallback_ips(
            repo, remote, direct, refspec, ordered, attempted, deadline)
        _LAST_FETCH_AT = time.time()
        if ok:
            _LAST_FETCH_ERR = ""
            if direct and used_ip in pool:
                _remember_working_ip(direct, used_ip, pool, used_ms)
            _row, _log_it, _prev = _record_channel(
                primary_ok=False, primary_err=primary_err, fallback_used=True,
                fallback_ip=(used_ip if direct else ""), ok=True, budget=budget)
            if _log_it:
                _log("fetch", "主通道拉取失败（%s）；已自动切换备用线路%s 成功（%s，%.2fs）；请检查代理/默认通道" % (
                    _clean(primary_err)[:100], (" " + used_ip) if (direct and used_ip) else "",
                    probe_note or "候选池", (used_ms or 0.0) / 1000.0), "warn")
            return ""
        _LAST_FETCH_ERR = "拉取远端失败：主通道（%s）；备用线路（%s）" % (
            _clean(primary_err)[:100], (last_err or probe_note or "无可用线路")[:120])
        _row, _log_it, _prev = _record_channel(
            primary_ok=False, primary_err=primary_err, fallback_used=False, ok=False, budget=budget)
        if _log_it:
            _log("fetch", _LAST_FETCH_ERR, "warn")
        return _LAST_FETCH_ERR
    finally:
        _FETCH_LOCK.release()


def visible(user=None, admin_user=""):
    cfg = _cfg()
    if not cfg.get("enabled"):
        return False
    allow = cfg.get("allowed_users") or []
    if not allow:
        return True            # 面板只有管理员账号，登录闸门已挡住其他人
    who = user or admin_user
    return bool(who) and who in allow


def _quick_health(cfg):
    """轻量健康检查：health_url 非 5xx 且配置的服务均 active。"""
    url = cfg.get("health_url") or ""
    if url:
        try:
            r = urllib.request.urlopen(url, timeout=3)
            r.read(64)
            if getattr(r, "status", 200) >= 500:
                return False
        except Exception:
            return False
    svcs = cfg.get("services") or []
    if svcs:
        rc, out = _cmd(["systemctl", "is-active"] + list(svcs), timeout=20)
        if rc != 0 or "inactive" in out or "failed" in out:
            return False
    return True


def _recover_dead_worker(st, cfg):
    """旧版 worker 随面板重启被杀后的兜底。

    只有已经进入 restart/health 阶段、当前 HEAD 已匹配 to_sha、且健康检查通过，
    才视为更新实际完成并自动确认成功；否则返回是否仍在重启宽限期内，宽限期内不写失败。
    """
    if str(st.get("phase") or "") not in ("restart", "health"):
        return "", False
    to_sha = str(st.get("to_sha") or "").strip()
    if len(to_sha) < 7:
        return "", False
    repo = cfg.get("repo_dir") or BASE
    rc, out = _git(repo, "rev-parse", "HEAD", timeout=15)
    head = (out or "").strip().splitlines()[-1] if (out or "").strip() else ""
    if rc != 0 or not head.startswith(to_sha):
        return "", False
    if _quick_health(cfg):
        return ("更新成功（重启后自动回读确认：目标 %s 已在位，服务健康；"
                "原 worker 已随面板重启退出）" % to_sha[:12]), False
    try:
        age = time.time() - os.path.getmtime(STATE_FILE)
    except Exception:
        age = 10 ** 9
    return "", age <= RECOVER_GRACE_SEC


def status(user=None, admin_user="", fetch_remote=False):
    cfg = _cfg()
    st = _state()
    if st.get("running") and st.get("pid") and not _alive(st["pid"]):
        recovered, waiting = _recover_dead_worker(st, cfg)
        if recovered:
            st.update(running=False, pid=0, phase="success", last_ok=True,
                      ended_at=_now(), last_detail=recovered)
            _write(STATE_FILE, st)
            _log("health", recovered)
        elif not waiting:
            st["running"] = False
            st["phase"] = "failed"
            st["last_detail"] = "更新进程意外退出，请查看日志并人工确认"
            _write(STATE_FILE, st)
    repo = cfg.get("repo_dir") or BASE
    remote_ref = (cfg.get("remote") or "origin") + "/" + (cfg.get("branch") or "main")
    check_error = ""
    if fetch_remote and not st.get("running"):
        check_error = _fetch_remote(cfg)
    # 当前版本：读本地 RELEASE_NOTES.md；读不到时回退到 HEAD 提交里的文件
    version, release_notes = _release()
    if not version:
        version, release_notes = _release_at(repo, "HEAD")
    head, head_full, head_msg, head_at = "", "", "", ""
    rc, out = _git(repo, "rev-parse", "--short", "HEAD", timeout=15)
    if rc == 0 and out.strip():
        head = out.strip().splitlines()[-1].strip()
    rc, out = _git(repo, "rev-parse", "HEAD", timeout=15)
    if rc == 0 and out.strip():
        head_full = out.strip().splitlines()[-1].strip()
    rc, out = _git(repo, "log", "-1", "--format=%s%n%ci", "HEAD", timeout=15)
    if rc == 0 and out.strip():
        lines = out.strip().splitlines()
        head_msg = lines[0].strip() if lines else ""
        head_at = _fmt_git_time(lines[1]) if len(lines) > 1 else ""
    # 远端最新提交（供前端「检查更新 / 一键更新」展示目标）
    latest_sha, latest_full, latest_msg, latest_at = "", "", "", ""
    rc, out = _git(repo, "rev-parse", "--short", remote_ref, timeout=15)
    if rc == 0 and out.strip():
        latest_sha = out.strip().splitlines()[-1].strip()
    rc, out = _git(repo, "rev-parse", remote_ref, timeout=15)
    if rc == 0 and out.strip():
        latest_full = out.strip().splitlines()[-1].strip()
    if latest_full:
        rc, out = _git(repo, "log", "-1", "--format=%s%n%ci", latest_full, timeout=15)
        if rc == 0 and out.strip():
            lines = out.strip().splitlines()
            latest_msg = lines[0].strip() if lines else ""
            latest_at = _fmt_git_time(lines[1]) if len(lines) > 1 else ""
    # 目标版本只从 origin/main 对应提交的 RELEASE_NOTES.md 读取，绝不猜版本号
    latest_version, latest_notes = _release_at(repo, remote_ref) if latest_full else ("", [])
    # 有更新按提交图判定：本地严格落后于远端才提示（本地领先/分叉不误报）
    ahead, behind = 0, 0
    if head_full and latest_full:
        rc, out = _git(repo, "rev-list", "--left-right", "--count",
                       "HEAD..." + remote_ref, timeout=15)
        if rc == 0 and out.strip():
            parts = out.strip().split()
            if len(parts) >= 2:
                try:
                    ahead, behind = int(parts[0]), int(parts[1])
                except Exception:
                    ahead, behind = 0, 0
    has_update = bool(latest_full and head_full and behind > 0 and ahead == 0)
    diverged = bool(behind > 0 and ahead > 0)
    version_cmp = _cmp_version(latest_version, version) if (latest_version and version) else None
    rc, out = _git(repo, "status", "--porcelain", "--untracked-files=no", timeout=15)
    dirty = bool(out.strip()) if rc == 0 else True
    ch_view, ch_warn = _channel_view()
    return {
        "visible": visible(user, admin_user),
        "enabled": bool(cfg.get("enabled")),
        "system": cfg.get("system") or "kefu_panel",
        "branch": cfg.get("branch") or "master",
        "head": head, "head_full": head_full, "head_msg": head_msg, "head_at": head_at,
        "dirty": dirty,
        "version": version, "release_notes": release_notes,
        "latest_sha": latest_sha, "latest_full": latest_full,
        "latest_msg": latest_msg, "latest_at": latest_at,
        "latest_version": latest_version, "latest_notes": latest_notes,
        "behind": behind, "ahead": ahead,
        "has_update": has_update, "diverged": diverged,
        "version_cmp": version_cmp,
        "check_error": check_error, "checked_at": _now(),
        "check_warning": ch_warn, "fetch_channel": ch_view,
        "phase": st.get("phase") or "idle",
        "running": bool(st.get("running")),
        "action": st.get("action") or "", "pr": st.get("pr") or "",
        "operator": st.get("operator") or "", "backup_tag": st.get("backup_tag") or "",
        "from_sha": st.get("from_sha") or "", "to_sha": st.get("to_sha") or "",
        "started_at": st.get("started_at") or "", "ended_at": st.get("ended_at") or "",
        "last_ok": st.get("last_ok"), "last_detail": st.get("last_detail") or "",
        "alert": _read(ALERT_FILE, None),
    }


def recent(since=0, user=None, admin_user="", fetch_remote=False):
    return {"items": _logs(since), "status": status(user, admin_user, fetch_remote=fetch_remote)}


def _spawn_systemd_argv(srun, jid, err_path):
    """systemd-run 独立 transient unit：与 kefu-panel 不在同一 cgroup，重启面板不会带走 worker。"""
    unit = "kefu-update-%s" % jid.replace("_", "-")
    return [
        srun, "--unit=" + unit, "--collect", "--quiet", "--service-type=exec",
        "--property=StandardOutput=append:" + err_path,
        "--property=StandardError=append:" + err_path,
        "--property=WorkingDirectory=" + BASE,
        "--", sys.executable, os.path.join(BASE, "panel_update.py"),
        "--worker", jid,
    ]


def _spawn(job):
    os.makedirs(ST, exist_ok=True)
    jid = "%d_%d" % (int(time.time()), os.getpid() % 10000)
    job["id"] = jid
    job_path = os.path.join(ST, JOB_PREFIX + jid + ".json")
    _write(job_path, job)
    err_path = os.path.join(ST, "system_update_worker.err")
    try:
        # worker 崩溃也要有痕迹：stdout/stderr 追加到 state 文件，不进面板日志
        with open(err_path, "a", encoding="utf-8"):
            pass
        if (WORKER_MODE or "auto").lower() != "direct":
            srun = shutil.which("systemd-run")
            if not srun:
                raise RuntimeError("未找到 systemd-run，拒绝回退到会随面板重启被 systemd 连带终止的旧启动方式")
            argv = _spawn_systemd_argv(srun, jid, err_path)
            r = subprocess.run(argv, cwd=BASE, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=30)
            if r.returncode != 0:
                out = (r.stdout or b"").decode("utf-8", "ignore").strip()
                raise RuntimeError("systemd-run 启动失败 rc=%s：%s" % (r.returncode, out[:200]))
            return True, "kefu-update-" + jid.replace("_", "-")
        # 仅本地/非 systemd 测试显式设置 KEFU_UPDATE_WORKER_MODE=direct；线上不走这里
        errf = open(err_path, "a", encoding="utf-8")
        p = subprocess.Popen(
            [sys.executable, os.path.join(BASE, "panel_update.py"), "--worker", jid],
            cwd=BASE, stdin=subprocess.DEVNULL, stdout=errf,
            stderr=subprocess.STDOUT, start_new_session=True)
        errf.close()
        return True, str(p.pid)
    except Exception as e:
        try:
            os.remove(job_path)
        except Exception:
            pass
        return False, str(e)


def start(pr, operator, confirm, admin_user=""):
    """HTTP 层调用：校验通过后拉起 worker。返回 (ok, detail)。"""
    if not visible(admin_user=admin_user):
        return False, "当前账号无权使用系统更新"
    cfg = _cfg()
    st = _state()
    if st.get("running"):
        return False, "已有更新任务正在执行（%s），请等它结束" % (st.get("phase") or "运行")
    if str(confirm or "").strip() not in ("更新", "UPDATE", "update"):
        return False, "缺少确认令牌（confirm=更新）"
    repo = cfg.get("repo_dir") or BASE
    rc, out = _git(repo, "rev-parse", "--is-inside-work-tree", timeout=15)
    if rc != 0 or "true" not in (out or "").lower():
        return False, "服务器目录不是 Git 仓库（%s），无法按 PR 流程更新" % repo
    rc, out = _git(repo, "status", "--porcelain", "--untracked-files=no", timeout=15)
    if rc != 0 or (out or "").strip():
        return False, "服务器代码目录有未提交改动，拒绝更新（请先处理或 stash）"
    # 先 fetch 再校验 PR（带锁/节流/多线路回退，总时长受限）；拉取失败时若本地已有
    # 缓存的远端引用则继续用它，并在日志/回执里明确说明，避免请求线程被网络卡死。
    remote = cfg.get("remote") or "origin"
    branch = cfg.get("branch") or "main"
    remote_ref = remote + "/" + branch
    fetch_err = _fetch_remote(cfg, force=True, budget=12.0)
    rc_ref, ref_out = _git(repo, "rev-parse", "--verify", remote_ref + "^{commit}", timeout=10)
    if rc_ref != 0 or not (ref_out or "").strip():
        msg = "读取远端最新版本失败：" + (fetch_err or _clean(ref_out) or remote_ref + " 不存在")
        _log("precheck", "一键更新失败：" + msg, "err")
        return False, msg
    # 不填 PR 号 = 更新到远端 main 最新合并提交（一键更新）
    if not str(pr or "").strip():
        rc, out = _git(repo, "rev-parse", "--short", remote_ref, timeout=15)
        if rc != 0:
            msg = "读取远端最新版本失败：" + _clean(out)
            _log("precheck", "一键更新失败：" + msg, "err")
            return False, msg
        pr = out.strip().splitlines()[-1]
        _log("precheck", "一键更新：目标为远端最新 " + pr +
             ("（远端拉取失败，使用上次缓存的远端提交）" if fetch_err else ""),
             "warn" if fetch_err else "info")
    elif fetch_err:
        _log("precheck", "拉取远端失败，使用本地缓存的远端引用校验：" + fetch_err, "warn")
    ok, msg, sha = _resolve_pr(repo, pr, remote, branch)
    if not ok:
        _log("precheck", "一键更新被拒绝：" + msg, "err")
        return False, msg
    rc, cur = _git(repo, "rev-parse", "HEAD", timeout=15)
    if rc != 0:
        return False, "读取当前版本失败：" + _clean(cur)
    cur_full = (cur or "").strip()
    if cur_full and sha == cur_full[:12]:
        if fetch_err:
            # 拉取失败且缓存远端与本地一致：无法确认远端是否更新，明确提示稍后重试，不假装已是最新
            msg = fetch_err + "；当前缓存的远端版本已是 " + cur_full[:12] + "，请稍后重试"
            _log("precheck", "一键更新未执行：" + msg, "warn")
            return False, msg
        _log("verify", "已是目标版本，跳过更新（" + cur_full[:12] + "）")
        return True, "当前已是最新版本（%s），无需更新" % cur_full[:12]
    job = {"action": "update", "pr": str(pr).strip(), "sha": sha,
           "operator": operator or "", "from_sha": cur_full[:12]}
    ok, detail = _spawn(job)
    if not ok:
        _log("error", "启动更新进程失败：" + detail, "err")
        return False, "启动更新进程失败：" + detail
    _log("start", "已提交更新任务 PR=%s 操作人=%s" % (job["pr"], job["operator"]))
    return True, "已开始更新，下方日志会实时刷新"


def rollback(operator, admin_user=""):
    """人工回滚（同样拉起独立 worker）。"""
    if not visible(admin_user=admin_user):
        return False, "当前账号无权使用系统更新"
    st = _state()
    if st.get("running"):
        return False, "已有更新任务正在执行"
    tag = st.get("backup_tag") or ""
    if not tag:
        return False, "没有可回滚的备份点"
    ok, detail = _spawn({"action": "rollback", "tag": tag, "operator": operator or ""})
    if not ok:
        return False, "启动回滚进程失败：" + detail
    _log("start", "已提交人工回滚 tag=%s 操作人=%s" % (tag, operator))
    return True, "已开始回滚，下方日志会实时刷新"


def ack_alert():
    try:
        os.remove(ALERT_FILE)
    except Exception:
        pass
    return True


# ---------------- worker（独立进程，重启面板也不断） ----------------

def _set_state(**kw):
    st = _state()
    st.update(kw)
    _write(STATE_FILE, st)


def _alert(reason):
    cfg = _cfg()
    row = {"at": _now(), "system": cfg.get("system") or "kefu_panel",
           "detail": _clean(reason), "phase": (_state().get("phase") or "")}
    _write(ALERT_FILE, row)
    _log("alert", "告警：" + row["detail"], "err")
    url = cfg.get("alert_webhook") or ""
    if not url:
        return
    try:
        req = urllib.request.Request(
            url, data=json.dumps(row, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception as e:
        _log("alert", "告警 webhook 发送失败：" + _clean(str(e)), "warn")


def _health(cfg):
    wait = int(cfg.get("health_wait_sec") or 60)
    url = cfg.get("health_url") or ""
    deadline = time.time() + max(10, wait)
    last = ""
    while time.time() < deadline:
        try:
            r = urllib.request.urlopen(url, timeout=3)
            r.read(64)
            if r.status < 500:
                svcs = cfg.get("services") or []
                if svcs:
                    rc, out = _cmd(["systemctl", "is-active"] + list(svcs), timeout=20)
                    if rc == 0 and "inactive" not in out and "failed" not in out:
                        return True, "健康检查通过"
                    last = "HTTP 正常但服务未 active：" + out
                else:
                    return True, "健康检查通过"
        except Exception as e:
            last = _clean(str(e))
        time.sleep(3)
    return False, "健康检查超时：" + (last or "服务未恢复")


def _restart(cfg):
    svcs = cfg.get("services")
    if svcs == []:          # 显式空列表 = 纯代码更新，不重启（测试/特殊部署用）
        _log("restart", "配置跳过服务重启")
        return
    svcs = svcs or list(DEFAULT_SERVICES)
    _log("restart", "重启服务：" + " ".join(svcs))
    rc, out = _cmd(["systemctl", "restart"] + list(svcs), timeout=180)
    if rc != 0:
        raise RuntimeError("服务重启失败：" + out)
    _log("restart", "重启命令已返回")


def _rollback_to(tag, cfg, reason):
    repo = cfg.get("repo_dir") or BASE
    _log("rollback", "开始自动回滚到 %s（原因：%s）" % (tag, reason), "warn")
    rc, out = _git(repo, "reset", "--hard", tag, timeout=120)
    if rc != 0:
        _alert("回滚失败：git reset --hard %s 失败：%s；原失败：%s" % (tag, out, reason))
        return False
    try:
        _restart(cfg)
        ok, detail = _health(cfg)
    except Exception as e:
        ok, detail = False, str(e)
    if ok:
        _log("rollback", "已回滚到 %s 并恢复服务" % tag, "warn")
        return True
    _alert("回滚后服务仍未恢复（%s）；备份点 %s；请立即人工介入" % (detail, tag))
    return False


def _worker(jid):
    job = _read(os.path.join(ST, JOB_PREFIX + jid + ".json"), None)
    if not isinstance(job, dict):
        return
    cfg = _cfg()
    repo = cfg.get("repo_dir") or BASE
    action = job.get("action") or "update"
    started = _now()
    _set_state(running=True, pid=os.getpid(), action=action, phase="precheck",
               pr=job.get("pr") or "", operator=job.get("operator") or "",
               from_sha=job.get("from_sha") or "", to_sha="", backup_tag="",
               started_at=started, ended_at="", last_ok=None, last_detail="")
    _log("start", "更新 worker 启动 action=%s pid=%s" % (action, os.getpid()))
    tag = job.get("tag") or ""
    from_sha = job.get("from_sha") or ""
    ok = False
    try:
        if action == "rollback":
            ok = _rollback_to(tag, cfg, "人工触发回滚")
            _set_state(phase="rolled_back" if ok else "failed", last_ok=False,
                       ended_at=_now(), last_detail=("已人工回滚到 " + tag) if ok
                       else "人工回滚失败，请看告警")
            return
        # --- precheck ---
        rc, out = _git(repo, "rev-parse", "--is-inside-work-tree", timeout=15)
        if rc != 0:
            raise RuntimeError("不是 Git 仓库：" + out)
        rc, out = _git(repo, "status", "--porcelain", "--untracked-files=no", timeout=15)
        if rc != 0 or (out or "").strip():
            raise RuntimeError("工作区不干净：" + out)
        remote = cfg.get("remote") or "origin"
        branch = cfg.get("branch") or "main"
        fetch_err = _fetch_remote(cfg, force=True, budget=20.0)
        if fetch_err:
            # 拉取失败：若本地有缓存的远端引用（如刚由面板拉过）则继续，否则报错回滚
            rc_ref, ref_out = _git(repo, "rev-parse", "--verify",
                                   remote + "/" + branch + "^{commit}", timeout=10)
            if rc_ref != 0 or not (ref_out or "").strip():
                raise RuntimeError(fetch_err)
            _log("precheck", "拉取远端失败，使用本地缓存的远端引用继续：" + fetch_err, "warn")
        ok2, msg, sha = _resolve_pr(repo, job.get("pr"), remote, branch)
        if not ok2:
            raise RuntimeError(msg)
        rc, cur = _git(repo, "rev-parse", "HEAD", timeout=15)
        from_sha = (cur or "").strip()[:12]
        if sha == from_sha:
            _set_state(phase="success", last_ok=True, ended_at=_now(),
                       last_detail="已经是该 PR 的版本，无需更新")
            _log("verify", "已是目标版本，跳过更新")
            return
        # --- backup：tag 必须唯一，秒内连续更新也不能撞名（否则会回滚到旧备份） ---
        base = "bak_upd_" + time.strftime("%Y%m%d_%H%M%S")
        tag, n = base, 1
        while True:
            rc, _ = _git(repo, "rev-parse", "--verify", "refs/tags/" + tag, timeout=15)
            if rc != 0:
                break
            tag = "%s_%d" % (base, n)
            n += 1
        rc, out = _git(repo, "tag", tag, from_sha, timeout=30)
        if rc != 0:
            raise RuntimeError("打备份 tag 失败：" + out)
        _set_state(backup_tag=tag, phase="backup")
        _log("backup", "备份点：" + tag)
        # --- pull ---
        _set_state(phase="pull")
        rc, out = _git(repo, "merge", "--ff-only", sha, timeout=120)
        if rc != 0:
            raise RuntimeError("合并 PR 失败：" + out)
        _set_state(to_sha=sha)
        _log("pull", "已更新到 " + sha)
        # --- verify：改了哪些 .py 就编译哪些 ---
        _set_state(phase="verify")
        rc, out = _git(repo, "diff", "--name-only", from_sha + ".." + sha, timeout=30)
        changed = [x.strip() for x in (out or "").splitlines()
                   if x.strip().endswith(".py") and "/" not in x.strip()]
        for name in changed:
            rc2, out2 = _cmd([sys.executable, "-m", "py_compile", os.path.join(repo, name)],
                             timeout=60)
            if rc2 != 0:
                raise RuntimeError("语法自检失败：" + name + " " + out2)
        _log("verify", "语法自检通过（%d 个 py 文件）" % len(changed))
        # --- deploy：把仓库 dev/ 下运行文件同步到线上平铺目录（只动白名单，不碰 state/）---
        sync_script = os.path.join(repo, "dev", "sync_flat.py")
        if os.path.isfile(sync_script):
            rc3, out3 = _cmd([sys.executable, sync_script], cwd=repo, timeout=120)
            if rc3 != 0:
                raise RuntimeError("同步 dev/ 到线上失败：" + out3)
            _log("verify", "已同步 dev/ 运行文件到线上平铺目录：" + _clean(out3)[:160])
        # --- restart + health ---
        _set_state(phase="restart")
        _restart(cfg)
        _set_state(phase="health")
        ok, detail = _health(cfg)
        if not ok:
            raise RuntimeError(detail)
        _log("health", "健康检查通过")
        _set_state(phase="success", running=False, pid=0, last_ok=True,
                   ended_at=_now(), last_detail="更新成功 → " + sha)
    except Exception as e:
        reason = _clean(str(e))
        _log("error", "更新失败：" + reason, "err")
        if tag and from_sha:
            ok = _rollback_to(tag, cfg, reason)
            _set_state(phase="rolled_back" if ok else "failed", last_ok=False,
                       ended_at=_now(), last_detail=("失败后已自动回滚到 " + tag) if ok
                       else "自动回滚失败，请立即人工介入")
        else:
            _alert("更新失败且没有备份点：" + reason)
            _set_state(phase="failed", last_ok=False, ended_at=_now(),
                       last_detail="更新失败（无备份点）：" + reason)
    finally:
        _set_state(running=False, pid=0)
        try:
            os.remove(os.path.join(ST, JOB_PREFIX + jid + ".json"))
        except Exception:
            pass


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        _worker(sys.argv[2])
    else:
        print("panel_update.py --worker <job_id>", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
