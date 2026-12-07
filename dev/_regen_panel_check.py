# -*- coding: utf-8 -*-
"""从 _page_v5.html 重抽主 <script> 块 → _panel_check.js（本地单测的数据源）。
改完 _page_v5.html 必须跑一次，否则 _test_sheet.js 测的是旧代码。"""
import io

SRC = u"_page_v5.html"
DST = u"_panel_check.js"

with io.open(SRC, encoding="utf-8") as f:
    html = f.read()

start = html.index(u"<script>") + len(u"<script>")
end = html.index(u"</script>", start)
code = html[start:end]

# 和旧版保持一致：首尾不留空行
code = code.strip(u"\n")

with io.open(DST, u"w", encoding="utf-8", newline=u"\n") as f:
    f.write(code + u"\n")

print(u"lines=%d chars=%d" % (code.count(u"\n") + 1, len(code)))
