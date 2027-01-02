# -*- coding: utf-8 -*-
"""发布门禁自测：版本号解析/数字段比较 + 每个 PR 必须递增（临时 git 仓库）。"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import _check_version_bump as C  # noqa: E402


def g(args, cwd):
    p = subprocess.run(["git"] + args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if p.returncode != 0:
        raise RuntimeError("git %s: %s" % (" ".join(args), p.stdout.decode("utf-8", "replace")))


def run():
    assert C.parse_top_version("# t\n\n## v5.6\n- x\n") == "v5.6"
    assert C.parse_top_version("## v5.4 草案\n- x\n") == ""
    assert C.parse_top_version("") == ""
    assert C.ver_tuple("v5.6") == (5, 6) and C.ver_tuple("5.10.1") == (5, 10, 1)
    assert C.ver_tuple("v5.6 (2027-01-02)") is None
    assert C.cmp_ver("v5.10", "v5.9") == 1
    assert C.cmp_ver("v5.6", "5.6.0") == 0
    assert C.cmp_ver("v5.6", "v5.5") == 1 and C.cmp_ver("v5.5", "v5.6") == -1
    assert C.cmp_ver("bad", "v5.5") is None

    # 真实仓库当前版本必须合法且至少 v5.6
    cur = C.parse_top_version(C._read_worktree())
    assert cur and C.cmp_ver(cur, "v5.6") >= 0, cur

    td = tempfile.mkdtemp(prefix="verbump_")
    try:
        dev = os.path.join(td, "dev")
        os.makedirs(dev)
        shutil.copy(os.path.join(HERE, "_check_version_bump.py"), os.path.join(dev, "_check_version_bump.py"))
        g(["init", "-q"], td)
        g(["config", "user.name", "t"], td)
        g(["config", "user.email", "t@example.com"], td)
        notes = os.path.join(dev, "RELEASE_NOTES.md")

        def write(ver, notes_lines="- 测试\n"):
            with open(notes, "w", encoding="utf-8") as f:
                f.write("# 说明\n\n## %s\n\n%s" % (ver, notes_lines))
            g(["add", "-A"], td)

        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        def run_check(base="HEAD"):
            p = subprocess.run([sys.executable, "-X", "utf8", os.path.join(dev, "_check_version_bump.py"),
                                "--base", base],
                               cwd=td, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
            return p.returncode, p.stdout.decode("utf-8", "replace")

        write("v5.5")
        g(["commit", "-qm", "release v5.5"], td)
        # 1) 递增 v5.6 → 通过
        write("v5.6", "- 2027-01-02 发布：测试\n")
        rc, out = run_check()
        assert rc == 0 and "[OK]" in out and "v5.5" in out and "v5.6" in out, out
        # 2) 同版本号（未递增）→ 拒绝
        write("v5.5")
        rc, out = run_check()
        assert rc == 1 and "[FAIL]" in out and "v5.5" in out, out
        # 3) 降级 → 拒绝
        write("v5.4")
        rc, out = run_check()
        assert rc == 1 and "[FAIL]" in out and "v5.4" in out, out
        # 4) 标题带日期不是合法版本号 → 拒绝
        write("v5.6 (2027-01-02)")
        rc, out = run_check()
        assert rc == 1 and "[FAIL]" in out, out
        # 5) v5.10 > v5.9 按数字段比较 → 通过
        write("v5.9")
        g(["commit", "-qm", "bump 5.9"], td)
        write("v5.10")
        rc, out = run_check()
        assert rc == 0 and "[OK]" in out and "v5.10" in out, out
        # 6) 不带 base → 只校验当前版本合法
        rc, out = run_check(base="")
        assert rc == 0 and "[OK]" in out, out
        print("VERSION_BUMP_OK")
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    run()
