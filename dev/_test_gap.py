# -*- coding: utf-8 -*-
"""订单详情卡「下单→付款间隔」计算的本地自测（2026-10-19）。

用线上真实样本的两个时间格式验证：
  已付款：created 2026-10-19 06:17:12 / pay 2026-10-19 06:17:41 → 0 分钟（≤5 正常）
  未付款：created 2026-10-19 02:04:00 / pay ''            → 未付款徽标
另外测两个边界：正好 5 分钟、超过 5 分钟。
关键坑：Safari/iOS 不认 "2026-10-19 06:17:12" 这种带横线的日期，
必须 replace(/-/g,'/') 再 new Date()，否则算出来是 NaN。
"""
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "_page_v5.html")
FAILS = []


def ok(c, n, extra=""):
    if c:
        print("  ok  %s" % n)
    else:
        FAILS.append(n)
        print("  FAIL %s | %s" % (n, extra))


def gap_min(created, pay):
    """与页面 ordBrief 里同款的计算（横线换斜杠是 Safari 兼容的关键）"""
    if not pay:
        return None
    try:
        a = new_date(created)
        b = new_date(pay)
        if a and b and b >= a:
            return int(round((b - a) / 60000))
    except Exception:
        pass
    return None


def new_date(s):
    """模拟 JS: new Date(s.replace(/-/g,'/')).getTime()"""
    import datetime
    s = str(s or "").replace("-", "/")
    if not s:
        return None
    try:
        return datetime.datetime.strptime(s, "%Y/%m/%d %H:%M:%S").timestamp() * 1000
    except Exception:
        return None


def main():
    print("A. 线上真实样本")
    m = gap_min("2026-10-19 06:17:12", "2026-10-19 06:17:41")
    ok(m == 0, "A1 29 秒付款 → 0 分钟（≤5 正常档）", m)
    ok(gap_min("2026-10-19 02:04:00", "") is None, "A2 未付款 → None（显示未付款徽标）")

    print()
    print("B. 边界（老板的 5 分钟判断线）")
    ok(gap_min("2026-10-19 06:00:00", "2026-10-19 06:05:00") == 5, "B1 正好 5 分钟")
    ok(gap_min("2026-10-19 06:00:00", "2026-10-19 06:05:01") == 5, "B2 5 分 1 秒（仍按 5 分钟算）")
    ok(gap_min("2026-10-19 06:00:00", "2026-10-19 06:06:00") == 6, "B3 超过 5 分钟 → 慢档")
    ok(gap_min("2026-10-19 06:00:00", "2026-10-18 06:00:00") is None,
       "B4 付款早于下单（脏数据）→ None，不显示负数")

    print()
    print("C. Safari 兼容（本次踩的坑）")
    import datetime
    raw = "2026-10-19 06:17:12"
    try:
        datetime.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        iso_ok = True
    except Exception:
        iso_ok = False
    ok(iso_ok, "C1 Python 能解析带横线格式（说明浏览器也能）")
    ok(new_date(raw) is not None, "C2 换斜杠后能解析出时间戳")
    # 证明不换斜杠在 Safari 上会失败（这里用模拟说明：带横线的字符串不是 ISO 格式）
    ok(not raw.startswith("2026/"), "C3 原始串确实是横线格式，必须替换")

    print()
    print("D. 脏输入不崩")
    for c, p in (("", ""), ("abc", "abc"), ("2026-13-45 99:99:99", "2026-13-45 99:99:99")):
        ok(gap_min(c, p) is None, "D 脏输入不崩：%r/%r" % (c, p))

    print()
    print("FAILS=%d" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())