# -*- coding: utf-8 -*-
"""从 HTML 里抽出所有内联 <script> 正文，逐个交给 node --check 做语法校验。

为什么必须有这一步：主 script 里一个多余的 ')' 会让整段 JS 直接挂掉，
表现为「登录进去所有按钮点了都没反应」，而页面上看起来一切正常。
CSS/HTML 的错只会难看，JS 语法错是让整站失去交互 —— 部署前必跑。

用法（必须在 dev/ 目录跑）：python _check_syntax.py [文件名，默认 _page_v5.html]
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
_LOCAL_NODE = r"C:\Users\along\.workbuddy\binaries\node\versions\22.22.2-6\node.exe"
NODE = (os.environ.get("NODE_BIN") or shutil.which("node")
        or (_LOCAL_NODE if os.path.isfile(_LOCAL_NODE) else "node"))


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "_page_v5.html"
    path = os.path.join(HERE, name)
    with open(path, encoding="utf-8") as f:
        html = f.read()

    blocks = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S)
    print("文件 %s：抽出 %d 段内联 script" % (name, len(blocks)))
    if not blocks:
        raise SystemExit("[FAIL] 没抽到任何 script，检查正则/文件")

    bad = 0
    for i, code in enumerate(blocks):
        if not code.strip():
            continue
        fd, tmp = tempfile.mkstemp(suffix=".js")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(code)
            p = subprocess.run([NODE, "--check", tmp], capture_output=True, text=True)
            if p.returncode != 0:
                bad += 1
                print("\n[FAIL] 第 %d 段 script 语法错误：\n%s" % (i + 1, (p.stderr or "").strip()[:1500]))
            else:
                print("  [OK] 第 %d 段（%d chars）" % (i + 1, len(code)))
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # CSS 块：只查花括号平衡（不平衡会静默吃掉后面的规则，最难查）
    styles = re.findall(r"<style\b[^>]*>(.*?)</style>", html, re.S)
    for j, css in enumerate(styles):
        if css.count("{") != css.count("}"):
            bad += 1
            print("[FAIL] 第 %d 段 style 花括号不平衡：{ =%d  } =%d" % (j + 1, css.count("{"), css.count("}")))
        else:
            print("  [OK] 第 %d 段 style（%d 对花括号）" % (j + 1, css.count("{")))

    if bad:
        raise SystemExit("\n[FAIL] 共 %d 处问题，禁止部署" % bad)
    print("\n[OK] JS 语法 + CSS 括号平衡全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
