# -*- coding: utf-8 -*-
"""搜索词白名单清洗单测（P2-3 / P3-1，2026-10-18 审查方指令）。

背景：全项目 SQL 字符串拼接，_esc_sql 只转义 \\ 和 '。短期先把最暴露的
搜索入口收紧：白名单字符集 + LIKE 通配符转义 + 限长。
做法与 _test_ops_pass.py 一致：把 _esc_sql/_esc_like 从 panel_mall.py 抠出来 exec。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "panel_mall.py")
FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s %s" % (name, extra))


def build():
    src = open(SRC, encoding="utf-8").read()
    a = src.index("def _esc_sql(")
    b = src.index("def db_write(", a)
    ns = {"re": __import__("re")}
    exec(compile(src[a:b], "<sqlguard>", "exec"), ns)
    return ns


def main():
    ns = build()
    f = ns["_esc_like"]

    print("A. 正常输入原样通过")
    ok(f("安卓小黄鸭") == "安卓小黄鸭", "A1 中文商品名", f("安卓小黄鸭"))
    ok(f("瑶光活动码") == "瑶光活动码", "A2 中文+活动")
    ok(f("M1018460469662530928640") == "M1018460469662530928640", "A3 订单号", f("M1018460469662530928640"))
    # _ 在白名单内（昵称 h5user_1001 需要它），但会被转义成 \_ 以便按字面匹配
    ok(f("a-b_c.d/e#f:g@h") == "a-b\\_c.d/e#f:g@h", "A4 白名单内符号（_ 转义）", f("a-b_c.d/e#f:g@h"))
    ok(f("h5user_10010046") == "h5user\\_10010046", "A5 昵称按字面搜", f("h5user_10010046"))

    print("B. 注入特征字符被剥掉")
    ok(f("a'b") == "ab", "B1 单引号剥掉", f("a'b"))
    ok(f('a"b') == "ab", "B2 双引号剥掉", f('a"b'))
    ok(f("a;drop table x") == "adrop table x", "B3 分号剥掉", f("a;drop table x"))
    ok(f("x' or '1'='1") == "x or 11", "B4 经典注入串被拆", f("x' or '1'='1"))
    ok(f("a\\b") == "ab", "B5 反斜杠剥掉（比转义更稳）", f("a\\b"))
    ok(f("--注释") == "--注释", "B6 连字符在白名单内（在引号串里无害）", f("--注释"))

    print("C. LIKE 通配符转义（P3-1：输入 % 不再匹配全表）")
    ok(f("100%") == "100\\%", "C1 % 转义", f("100%"))
    ok(f("a_b") == "a\\_b", "C2 _ 转义", f("a_b"))
    ok(f("%' or 1=1 --") == "\\% or 11 --", "C3 通配符+注入：引号没了、% 转义了", repr(f("%' or 1=1 --")))

    print("D. 边界")
    ok(f("") == "", "D1 空串", repr(f("")))
    ok(f("   ") == "", "D2 纯空格", repr(f("   ")))
    ok(f(None) == "", "D3 None", repr(f(None)))
    ok(len(f("啊" * 100)) == 40, "D4 超长截到 40", len(f("啊" * 100)))
    ok(f("安卓 小黄鸭") == "安卓 小黄鸭", "D5 中间空格保留", f("安卓 小黄鸭"))

    print("")
    print("FAILS=%d" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
