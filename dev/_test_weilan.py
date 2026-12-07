#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai/weilan.py 单测 —— 桩化 requests（不碰网络、不碰码支付）。

覆盖：登录态三种判定 / 订单行解析 / find 三元组匹配 / supplement 红线（未确认收款拒执行）/
补单两步（缺第二步不算成功）/ supplement_for_order 的两种拒绝 / 模块红线。
"""
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "_deploy", "ai"))
import weilan                                   # noqa: E402

_TMP = tempfile.mkdtemp(prefix="weilan_")
weilan.ST_DIR = _TMP
weilan.COOKIE_FILE = os.path.join(_TMP, "weilan_cookies.json")

# 一行真实的订单列表 HTML 片段（格式与线上一致）
ROW_HTML = ("<tr><td>流水号：20261017040044917387 商户订单号：E459930789375639552 "
            "用户：10000 9.90 (9.90) 2026-10-17 04:00:44 已超时 / 通知失败</td></tr>"
            "<tr><td>流水号：20261016155306140177 商户订单号：E459747673122013184 "
            "用户：12946 55.00 (55.01) 2026-10-16 15:53:06 已支付 / 通知失败</td></tr>")

STATE = {"order_page": ROW_HTML, "conflict": False, "login": False,
         "supp_ret": None, "open_ok": True, "gets": [], "posts": []}


class FakeResp:
    def __init__(self, text="", url="", status=200):
        self.text, self.url, self.status_code = text, url, status

    def json(self):
        return STATE["supp_ret"] if STATE["supp_ret"] is not None else {}


class FakeSession:
    def __init__(self):
        self.cookies = {}
        self.headers = {}

    def get(self, url, timeout=20, **kw):
        STATE["gets"].append(url)
        if "member/order" in url:
            if STATE["conflict"]:
                return FakeResp("信息提示 同一帐号同一时刻只能一人在线! 点击这里")
            if STATE["login"]:
                return FakeResp("用户登录 账号 密码", url="https://cp.weilan.zone/member/login/")
            return FakeResp(STATE["order_page"])
        return FakeResp("支付成功,跳转中...")

    def post(self, url, timeout=30, data=None, headers=None, **kw):
        STATE["posts"].append({"url": url, "data": data or {}})
        if "OrderSupplement" in url:
            return FakeResp(json.dumps(STATE["supp_ret"] or {}))
        return FakeResp("{}")


class FakeRequests:
    Session = FakeSession


weilan.requests = FakeRequests()

# 预置 cookie 文件
with open(weilan.COOKIE_FILE, "w", encoding="utf-8") as f:
    json.dump({"cookies": [{"name": "wlkazmlauth", "value": "x" * 20}]}, f)

PASS, FAIL = 0, []


def ck(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append("%s %s" % (name, extra))
        print("  FAIL %s %s" % (name, extra))


def reset(**kw):
    STATE.update({"order_page": ROW_HTML, "conflict": False, "login": False,
                  "supp_ret": None, "open_ok": True, "gets": [], "posts": []})
    STATE.update(kw)


# ================= A. 登录态判定 =================
print("A. alive 登录态判定")
reset()
ok, d = weilan.alive()
ck("A1 正常在线", ok and d == "ok", str(d))
reset(conflict=True)
ok, d = weilan.alive()
ck("A2 在线冲突被识别", (not ok) and "只能一人在线" in d, str(d))
reset(login=True)
ok, d = weilan.alive()
ck("A3 登录失效被识别", (not ok) and "失效" in d, str(d))
reset(order_page="完全没有关键字的页面")
ok, d = weilan.alive()
ck("A4 异常页被识别", (not ok) and "异常" in d, str(d))

# ================= B. orders 解析 =================
print("B. orders 订单解析")
reset()
lst = weilan.orders(pages=1)
ck("B1 解析出 2 行", len(lst) == 2, str(len(lst)))
ck("B2 字段齐全", all(k in lst[0] for k in
   ("no", "out_trade_no", "uid", "money", "real", "at", "pay", "notify")), str(lst[0]))
ck("B3 流水号", lst[0]["no"] == "20261017040044917387", lst[0]["no"])
ck("B4 商户订单号", lst[0]["out_trade_no"] == "E459930789375639552", lst[0]["out_trade_no"])
ck("B5 支付状态", lst[1]["pay"] == "已支付", lst[1]["pay"])
ck("B6 通知状态", lst[1]["notify"] == "通知失败", lst[1]["notify"])
ck("B7 金额", lst[0]["money"] == "9.90", lst[0]["money"])
reset(conflict=True)
try:
    weilan.orders(pages=1)
    ck("B8 在线冲突抛错", False, "没抛")
except RuntimeError as e:
    ck("B8 在线冲突抛错", "在线冲突" in str(e), str(e))

# ================= C. find 三元组匹配 =================
print("C. find 匹配")
reset()
o = weilan.find("10000", "9.90", "2026-10-17 04:00:42")
ck("C1 命中", o is not None and o["no"] == "20261017040044917387", str(o))
o = weilan.find("10000", "9.90", "2026-10-17 06:00:00")     # 超 20min 窗口
ck("C2 超时不匹配", o is None, str(o))
o = weilan.find("10000", "55.00", "2026-10-17 04:00:42")    # 金额不符
ck("C3 金额不符不匹配", o is None, str(o))
o = weilan.find("12946", "55.00", "2026-10-16 15:53:06")
ck("C4 另一 uid 命中", o is not None and o["uid"] == "12946", str(o))
ck("C5 uid 非数字返回 None", weilan.find("abc", "9.9", "2026-10-17 04:00:42") is None)
ck("C6 时间戳格式也认", weilan.find("10000", "9.90", 1792180842) is not None)

# ================= D. supplement 红线 =================
print("D. supplement 红线")
reset(supp_ret={"status": "0", "msg": "补单成功",
                "url": "https://m.taojing.xyz/addons/pay/index/returnurl?x=1"})
ok, d = weilan.supplement("20261017040044917387", confirm_paid=False)
ck("D1 未确认收款拒绝", (not ok) and "未确认收款" in d, str(d))
ck("D2 未确认收款不发请求", not STATE["posts"], str(STATE["posts"]))
ok, d = weilan.supplement("abc", confirm_paid=True)
ck("D3 流水号非法拒绝", (not ok) and "不合法" in d, str(d))

reset(supp_ret={"status": "1", "msg": "补单失败，订单不存在"})
ok, d = weilan.supplement("999", confirm_paid=True)
ck("D4 平台拒绝时如实返回", (not ok) and "拒绝补单" in d, str(d))
ck("D5 平台拒绝不打开 returnurl", not STATE["gets"] or all("returnurl" not in g for g in STATE["gets"]),
   str(STATE["gets"]))

reset(supp_ret={"status": "0", "msg": "补单成功", "url": ""})
ok, d = weilan.supplement("20261017040044917387", confirm_paid=True)
ck("D6 没有 returnurl 判失败", (not ok) and "returnurl" in d, str(d))

# ================= E. 补单两步 =================
print("E. 补单两步")
reset(supp_ret={"status": "0", "msg": "补单成功，请关注新开页面",
                "url": "https://m.taojing.xyz/addons/pay/index/returnurl?pid=14720&sign=aa"})
ok, d = weilan.supplement("20261017040044917387", confirm_paid=True)
ck("E1 两步都成功", ok, str(d))
ck("E2 返回 return_url", isinstance(d, dict) and d.get("return_url", "").startswith("http"), str(d))
ck("E3 走了 POST", any("OrderSupplement" in x["url"] for x in STATE["posts"]), str(STATE["posts"]))
ck("E4 POST 参数正确", STATE["posts"] and STATE["posts"][0]["data"] == {"ajax": 1, "id": "20261017040044917387"},
   str(STATE["posts"]))
ck("E5 第二步打开了 returnurl", any("returnurl" in g for g in STATE["gets"]), str(STATE["gets"]))

reset(supp_ret={"status": "0", "msg": "ok", "url": "https://m.taojing.xyz/x?y=1"})
STATE["gets"] = []
# 让打开 returnurl 抛错
_orig_get = FakeSession.get


def _bad_get(self, url, timeout=20, **kw):
    STATE["gets"].append(url)
    if "taojing" in url:
        raise OSError("connection reset")
    return _orig_get(self, url, timeout, **kw)


FakeSession.get = _bad_get
ok, d = weilan.supplement("20261017040044917387", confirm_paid=True)
FakeSession.get = _orig_get
ck("E6 第二步失败如实报", (not ok) and "returnurl 失败" in d, str(d))

# ================= F. supplement_for_order =================
print("F. supplement_for_order")
reset(supp_ret={"status": "0", "msg": "ok",
                "url": "https://m.taojing.xyz/addons/pay/index/returnurl?pid=14720"})
ok, d = weilan.supplement_for_order("M1", "10000", "9.90", "2026-10-17 04:00:42",
                                    confirm_paid=True)
# 码支付那笔是「已超时」——平台状态不是硬闸门，人工确认到账就放行，但带回警告
ck("F1 已超时+确认到账也放行", ok, str(d))
ck("F1b 带回平台状态警告", isinstance(d, dict) and "已超时" in str(d.get("warn")), str(d))
ck("F1c 带回平台原状态", isinstance(d, dict) and d.get("weilan_pay") == "已超时", str(d))

reset()
ok, d = weilan.supplement_for_order("M1", "10000", "9.90", "2026-10-17 09:00:00",
                                    confirm_paid=True)
ck("F2 匹配不到拒绝并提示转人工", (not ok) and "转人工" in d, str(d))

reset(supp_ret={"status": "0", "msg": "ok",
                "url": "https://m.taojing.xyz/addons/pay/index/returnurl?pid=14720"})
ok, d = weilan.supplement_for_order("M1", "12946", "55.00", "2026-10-16 15:53:06",
                                    confirm_paid=True)
ck("F3 已支付则补单成功", ok, str(d))
reset(supp_ret={"status": "0", "msg": "ok",
                "url": "https://m.taojing.xyz/addons/pay/index/returnurl?pid=14720"})
ok, d = weilan.supplement_for_order("M1", "12946", "55.00", "2026-10-16 15:53:06",
                                    confirm_paid=False)
ck("F4 不传确认收款则整条拒绝", (not ok) and "未确认收款" in d, str(d))

# ================= G. 模块红线 =================
print("G. 模块红线")
src = open(os.path.join(HERE, "_deploy", "ai", "weilan.py"), encoding="utf-8").read()
import re as _re
ck("G1 不 import datatools（避免 AI 侧拿到 supplement）",
   not _re.search(r"^\s*(from|import)\s+\S*datatools", src, _re.M))
ck("G2 不 import kefu_ai", not _re.search(r"^\s*(from|import)\s+\S*kefu_ai", src, _re.M))
ck("G3 supplement 有 confirm_paid 闸门", "confirm_paid" in src)
ck("G4 无定时轮询（无 while True）", "while True" not in src)
ck("G5 写死只读商城库之外的唯一出口是 OrderSupplement",
   src.count("OrderSupplement") >= 1 and "xinmeng_order" not in src)

# ================= H. keepalive 保活 =================
print("H. keepalive 保活")
weilan._KA.update({"last": 0.0, "quiet_until": 0.0})
reset()
ok, d = weilan.keepalive(min_gap=0)
ck("H1 保活成功", ok, str(d))
ok, d = weilan.keepalive(min_gap=99999)
ck("H2 太频繁就跳过", (not ok) and "不足" in d, str(d))
reset(conflict=True)
weilan._KA.update({"last": 0.0, "quiet_until": 0.0})
ok, d = weilan.keepalive(min_gap=0, quiet_sec=7200)
ck("H3 人工在用则静默", (not ok) and "静默期" in d, str(d))
ck("H4 静默期内不再请求", weilan.keepalive(min_gap=0)[1].startswith("静默期中"),
   weilan.keepalive(min_gap=0)[1])
st = weilan.ka_status()
ck("H5 状态可读", st.get("quiet") is True and st.get("quiet_left_min") > 0, str(st))
weilan._KA.update({"last": 0.0, "quiet_until": 0.0})
reset()
ok, d = weilan.keepalive(min_gap=0)
ck("H6 静默过后恢复", ok, str(d))

# ---- I. 保活结果落盘（面板红点读的就是这个，绝不自己探活） ----
weilan._KA.update({"last": 0.0, "quiet_until": 0.0, "ok": False})
reset()
weilan.keepalive(min_gap=0)
s1 = weilan.status()
ck("I1 落了盘", bool(s1), str(s1))
ck("I2 记录 ok", s1.get("ok") is True, str(s1))
ck("I3 带时间戳", bool(s1.get("at")) and float(s1.get("ts") or 0) > 0, str(s1))
ck("I4 非静默", s1.get("quiet") is False, str(s1))
weilan._KA.update({"last": 0.0, "quiet_until": 0.0, "ok": False})
reset(conflict=True)
weilan.keepalive(min_gap=0, quiet_sec=7200)
s2 = weilan.status()
ck("I5 人工占用也落盘", s2.get("quiet") is True and s2.get("quiet_left_min") > 0, str(s2))
ck("I6 占用时 ok=False（此刻补单会踢人）", s2.get("ok") is False, str(s2))
weilan._KA.update({"last": 0.0, "quiet_until": 0.0, "ok": False})
reset(conflict=True)
weilan.keepalive(min_gap=0, quiet_sec=7200)
weilan.keepalive(min_gap=0)          # 第二次：还在静默期
s3 = weilan.status()
ck("I7 静默期内仍刷新静默剩余", s3.get("quiet") is True, str(s3))
ck("I8 落盘内容不含 cookie/密码",
   "cookie" not in json.dumps(s3, ensure_ascii=False).lower() and
   "password" not in json.dumps(s3, ensure_ascii=False).lower(), str(s3))

print()
print("通过 %d 项，失败 %d 项" % (PASS, len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  - " + f)
shutil.rmtree(_TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
