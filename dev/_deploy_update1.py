# -*- coding: utf-8 -*-
"""部署「系统更新」按钮（值守台侧，TAG=upd1）。

只推本次改动的文件：panel_update.py / kefu_panel_v5.py / panel_page.html。
备份 → 推 .new → 语法自检 → 比对字节 → 原子替换 → 初始化配置 → 重启 → 健康检查 → journalctl。
自检不过绝不替换、绝不重启（照 HANDOVER.md §4.5 部署铁律）。
"""
import hashlib
import os
import time

import paramiko

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
OPS = "/root/kefu_ops"
TAG = "upd1"
FILES = [
    ("dev/panel_update.py", OPS + "/panel_update.py"),
    ("dev/kefu_panel_v5.py", OPS + "/kefu_panel_v5.py"),
    ("dev/panel_page.html", OPS + "/panel_page.html"),
]

cli = paramiko.SSHClient()
cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
cli.connect("103.236.91.5", 22, "root",
            key_filename=os.path.expanduser("~/.ssh/id_ed25519"), timeout=30,
            allow_agent=False, look_for_keys=False)


def run(cmd, t=300):
    _, o, e = cli.exec_command(cmd, timeout=t)
    out = (o.read() or b"").decode("utf-8", "ignore").strip()
    err = (e.read() or b"").decode("utf-8", "ignore").strip()
    return (out + (" |ERR " + err if err else "")).strip()


def md5(path):
    return hashlib.md5(open(path, "rb").read()).hexdigest()


print("[1] 备份")
for rel, remote in FILES:
    print("   ", run("cp -a %s %s.bak_%s 2>/dev/null; echo done" % (remote, remote, TAG)))

print("[2] 推 .new")
s = cli.open_sftp()
for rel, remote in FILES:
    s.put(os.path.join(ROOT, rel), remote + ".new")
s.close()

print("[3] 语法自检")
ok = True
for rel, remote in FILES:
    if not remote.endswith(".py"):
        continue
    r = run("cp -f %s.new /tmp/_chk_upd.py && python3 -m py_compile /tmp/_chk_upd.py "
            "&& echo PY_OK; rm -f /tmp/_chk_upd.py" % remote)
    good = "PY_OK" in r
    ok = ok and good
    print("   ", os.path.basename(remote), "OK" if good else "FAIL", r[:160])
if not ok:
    print("!! 自检不过，终止（不替换、不重启）")
    cli.close()
    raise SystemExit(1)

print("[4] 比对字节")
bad = 0
for rel, remote in FILES:
    local = md5(os.path.join(ROOT, rel))
    remote_md5 = run("md5sum %s.new | cut -d' ' -f1" % remote)
    same = local in remote_md5
    bad += 0 if same else 1
    print("   ", os.path.basename(remote), "OK" if same else "MISMATCH")
if bad:
    print("!! 字节不一致，终止（不替换、不重启）")
    cli.close()
    raise SystemExit(1)

print("[5] 原子替换")
for rel, remote in FILES:
    print("   ", run("mv -f %s.new %s && echo replaced" % (remote, remote)))

print("[6] 初始化更新配置（已存在则不覆盖）")
cfg = os.path.join(OPS, "state", "system_update.json")
run("mkdir -p " + OPS + "/state")
cfg_cmd = ("[ -f %s ] || cat > %s <<'JSON'\n"
           "{\n"
           "  \"enabled\": true,\n"
           "  \"system\": \"kefu_panel\",\n"
           "  \"repo_dir\": \"%s\",\n"
           "  \"branch\": \"master\",\n"
           "  \"remote\": \"origin\",\n"
           "  \"services\": [\"kefu-panel.service\"],\n"
           "  \"health_url\": \"http://127.0.0.1:8899/api/session\",\n"
           "  \"allowed_users\": [],\n"
           "  \"alert_webhook\": \"\",\n"
           "  \"health_wait_sec\": 60\n"
           "}\n"
           "JSON\n"
           "chmod 600 %s; echo cfg_ready" % (cfg, cfg, OPS, cfg))
print("   ", run(cfg_cmd))
print("   git 状态:", run("cd %s && git rev-parse --is-inside-work-tree 2>&1 && "
                       "git remote -v | head -2" % OPS, t=60))

print("[7] 重启与健康检查")
print("   ", run("systemctl restart kefu-panel", t=180))
time.sleep(8)
print("   服务:", run("systemctl is-active kefu-panel"))
print("   HTTP:", run("curl -s -o /dev/null -w '%{http_code}' "
                    "http://127.0.0.1:8899/api/session"))

print("[8] journalctl")
print(run("journalctl -u kefu-panel -n 15 --no-pager | tail -15", t=120))
cli.close()
print("DEPLOY_DONE")
