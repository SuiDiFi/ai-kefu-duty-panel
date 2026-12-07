# -*- coding: utf-8 -*-
"""S1 单测：页面外置成 panel_page.html / panel_login.html + mtime 热读。

- 从 kefu_panel_v4.py 抠 page_html；从 kefu_panel_v5.py（产物）抠 login_html
- 断言：正常读 / mtime 变才重读 / 文件缺失回落显式报错页（绝不静默空页）/ 补回文件即恢复
"""
import os
import sys
import io
import json
import time
import shutil
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
V4 = os.path.join(HERE, "kefu_panel_v4.py")
V5 = os.path.join(HERE, "kefu_panel_v5.py")
FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s %s" % (name, extra))


def grab(path, start, end):
    src = io.open(path, encoding="utf-8").read()
    a = src.index(start)
    b = src.index(end, a)
    return src[a:b]


def build(fn_name, start_mark, end_mark, path, tmp, file_name):
    code = grab(path, start_mark, end_mark)
    ns = {"os": os, "__file__": os.path.join(tmp, "kefu_panel.py")}
    exec(compile(code, "<pg>", "exec"), ns)
    assert fn_name in ns, fn_name
    return ns[fn_name], os.path.join(tmp, file_name)


def main():
    tmp = tempfile.mkdtemp(prefix="s1page_")
    try:
        print("A. panel_page.html（源在 v4）")
        page_html, PF = build("page_html", 'PAGE_FILE = os.path.join', "class H(BaseHTTPRequestHandler):", V4, tmp, "panel_page.html")
        io.open(PF, "w", encoding="utf-8").write("<html>v1</html>")
        h = page_html()
        ok(h == "<html>v1</html>", "A1 能读到页面", h)
        ok(page_html() == h, "A2 重复调用走缓存（同一份）", page_html())
        time.sleep(0.01)
        io.open(PF, "w", encoding="utf-8").write("<html>v2</html>")
        os.utime(PF, (time.time() + 2, time.time() + 2))     # 强制 mtime 变
        ok(page_html() == "<html>v2</html>", "A3 mtime 变 → 热更新，不用重启", page_html())
        # 内容变了但 mtime 被显式还原 → 仍返回缓存（证明"按 mtime 判断"而不是每次都读）
        mt2 = os.path.getmtime(PF)
        io.open(PF, "w", encoding="utf-8").write("<html>v3</html>")
        os.utime(PF, (mt2, mt2))
        ok(page_html() == "<html>v2</html>", "A4 mtime 不变 → 用缓存", page_html())
        os.remove(PF)
        h = page_html()
        ok("panel_page.html 读不到" in h, "A5 文件缺失 → 显式报错页", h[:80])
        ok("kefu_panel.py" in h and h.strip() != "", "A6 报错页说清文件该放哪且非空", h[:120])
        ok("<html>v1" not in h, "A7 不会把旧页面当新页面发出去", h[:80])
        io.open(PF, "w", encoding="utf-8").write("<html>v4</html>")
        os.utime(PF, (time.time() + 3, time.time() + 3))
        ok(page_html() == "<html>v4</html>", "A8 文件补回来 → 自动恢复", page_html())

        print("B. panel_login.html（构建注入，源在产物）")
        login_html, LF = build("login_html", 'LOGIN_PAGE_FILE = os.path.join', "# ---------------- 登录会话（Cookie）", V5, tmp, "panel_login.html")
        io.open(LF, "w", encoding="utf-8").write("<html>login</html>")
        ok(login_html() == "<html>login</html>", "B1 能读到登录页", login_html())
        os.remove(LF)
        h = login_html()
        ok("panel_login.html 读不到" in h and h.strip() != "",
           "B2 缺失 → 显式报错页", h[:80])

        print("C. 产物里不该再有内联页面")
        v5 = io.open(V5, encoding="utf-8").read()
        ok('PAGE = r"""' not in v5, "C1 不再有 PAGE = r\"\"\"", "")
        ok('LOGIN_PAGE = r"""' not in v5, "C2 不再有 LOGIN_PAGE = r\"\"\"", "")
        ok("def page_html()" in v5 and "def login_html()" in v5, "C3 两个热读函数都在", "")
        ok("panel_page.html" in v5 and "panel_login.html" in v5, "C4 指向外置文件", "")

        print("D. 产物与源页面逐字节一致（外置不等于改内容）")
        pg = io.open(os.path.join(HERE, "panel_page.html"), encoding="utf-8").read()
        src = io.open(os.path.join(HERE, "_page_v5.html"), encoding="utf-8").read()
        ok(pg == src, "D1 panel_page.html == _page_v5.html", "%d vs %d" % (len(pg), len(src)))
        lg = io.open(os.path.join(HERE, "panel_login.html"), encoding="utf-8").read()
        src2 = io.open(os.path.join(HERE, "_login.html"), encoding="utf-8").read()
        ok(lg == src2, "D2 panel_login.html == _login.html", "%d vs %d" % (len(lg), len(src2)))

        print("")
        print("FAILS=%d" % len(FAILS))
        return 1 if FAILS else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
