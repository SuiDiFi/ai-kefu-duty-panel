#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai/weilan.py（cpay 后端）单测 —— 桩化 requests 与本地 CLI，不碰网络、不碰线上。

覆盖：配置读取 / 签名算法 / alive 探活 / find 精确查单与金额时间窗 /
supplement 红线（confirm_paid）与 CLI 成功失败 / supplement_for_order 拒绝分支 /
公开接口与状态文件兼容。
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "_deploy", "ai"))
import weilan                                   # noqa: E402

_TMP = tempfile.mkdtemp(prefix="wl_cpay_")
weilan.ST_DIR = _TMP
weilan.CFG_FILE = os.path.join(_TMP, "cpay.json")
weilan.STATUS_FILE = os.path.join(_TMP, "weilan_status.json")
weilan.CLI = os.path.join(_TMP, "cpay_supplement.php")

with open(weilan.CFG_FILE, "w", encoding="utf-8") as f:
    json.dump({"pid": "83920855", "key": "test_key_123", "site": "https://pay.monpay.cn"}, f)

PASS, FAIL = 0, []


def ck(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append("%s %s" % (name, extra))
        print("  FAIL %s %s" % (name, extra))


STATE = {"query": {}, "gets": [], "cli_ok": True, "cli_out": "", "cli_rc": 0}
ORDER = {"code": 1, "msg": "success", "trade_no": "20261207123456123456",
         "out_trade_no": "E459930789375639552", "type": "wxpay", "name": "test",
         "money": "9.90", "real_money": "9.93", "status": 0,
         "status_text": "未支付", "pay_time": "2026-12-07 12:34:56"}


class FakeResp:
    def __init__(self, j, status=200):
        self._j, self.status_code = j, status
        self.text = json.dumps(j)

    def json(self):
        return self._j


class FakeRequests:
    @staticmethod
    def get(url, params=None, headers=None, timeout=20):
        STATE["gets"].append((url, params))
        if "act" in (params or {}):
            return FakeResp(dict(ORDER, **STATE["query"]))
        return FakeResp({"code": -1, "msg": "签名校验失败"})


weilan.requests = FakeRequests()


class FakeP:
    def __init__(self, rc, out, err=""):
        self.returncode, self.stdout, self.stderr = rc, out.encode(), err.encode()


def fake_run(cmd, **kw):
    if STATE["cli_ok"]:
        return FakeP(0, json.dumps({"ok": 1, "detail": "已标记支付并发起回调"}))
    return FakeP(STATE["cli_rc"], STATE["cli_out"] or json.dumps({"ok": 0, "detail": "订单状态不允许补单"}))


weilan.subprocess.run = fake_run

print("A. 配置与签名")
c = weilan._cfg()
ck("A1 配置读取", c["pid"] == "83920855" and c["key"] == "test_key_123", str(c))
sg = weilan._sign({"act": "order", "pid": "83920855", "out_trade_no": "E1"}, "k")
ck("A2 签名格式", len(sg) == 32 and sg == sg.lower(), sg)
ck("A3 签名确定性", sg == weilan._sign({"out_trade_no": "E1", "pid": "83920855", "act": "order"}, "k"), sg)

print("B. alive 探活")
ok, d = weilan.alive()
ck("B1 CLI 缺失时探活失败", (not ok) and "CLI" in d, str(d))
# 放一个假 CLI 文件
with open(weilan.CLI, "w", encoding="utf-8") as f:
    f.write("<?php // stub")
ok, d = weilan.alive()
ck("B2 正常探活", ok and "cpay" in d, str(d))
ck("B3 探活不打 cookie", not any("member/order" in u for u, _ in STATE["gets"]), str(STATE["gets"]))

print("C. find 精确查单")
o = weilan.find("E459930789375639552", "9.90", "2026-12-07 12:34:56")
ck("C1 命中", o is not None and o["no"] == ORDER["trade_no"], str(o))
ck("C2 字段兼容", all(k in o for k in ("no", "out_trade_no", "uid", "money", "real", "at", "pay", "notify")), str(o))
o = weilan.find("E459930789375639552", "99.00", "2026-12-07 12:34:56")
ck("C3 金额不符拒绝", o is None, str(o))
o = weilan.find("E459930789375639552", "9.90", "2026-12-07 13:34:56")
ck("C4 时间超窗拒绝", o is None, str(o))
STATE["query"] = {"code": -1, "msg": "订单不存在"}
ck("C5 查无此单", weilan.find("NO", "9.9", "2026-12-07 12:34:56") is None)
STATE["query"] = {}

print("D. supplement 补单红线")
ok, d = weilan.supplement(ORDER["trade_no"], confirm_paid=False)
ck("D1 未确认拒执行", (not ok) and "未确认" in d, str(d))
ok, d = weilan.supplement(ORDER["trade_no"], confirm_paid=True)
ck("D2 确认后成功", ok and d.get("trade_no") == ORDER["trade_no"], str(d))
STATE["cli_ok"] = False
ok, d = weilan.supplement(ORDER["trade_no"], confirm_paid=True)
ck("D3 CLI 失败如实报", (not ok) and "状态不允许" in d, str(d))
STATE["cli_ok"] = True

print("E. supplement_for_order")
ok, d = weilan.supplement_for_order("E459930789375639552", "10000", "9.90", "2026-12-07 12:34:56", confirm_paid=True)
ck("E1 未支付也放行但带警告", ok and "警告" not in str(d) and d.get("warn"), str(d))
ok, d = weilan.supplement_for_order("E459930789375639552", "10000", "9.90", "2026-12-07 12:34:56", confirm_paid=False)
ck("E2 未确认整条拒绝", (not ok) and "未确认" in d, str(d))
STATE["query"] = {"code": -1, "msg": "订单不存在"}
ok, d = weilan.supplement_for_order("NO", "10000", "9.90", "2026-12-07 12:34:56", confirm_paid=True)
ck("E3 找不到转人工", (not ok) and "转人工" in d, str(d))
STATE["query"] = {}

print("F. 状态与接口兼容")
d = weilan.save_status(True, "ok")
ck("F1 状态文件名兼容", weilan.STATUS_FILE.endswith("weilan_status.json"), weilan.STATUS_FILE)
ck("F2 backend 标记", d.get("backend") == "cpay", str(d))
ck("F3 公开函数齐全", all(callable(getattr(weilan, x, None)) for x in
   ("alive", "keepalive", "ka_status", "orders", "find", "supplement",
    "supplement_for_order", "status", "save_status", "session")))
ck("F4 orders 兼容返回列表", weilan.orders() == [])

print("\n通过 %d，失败 %d" % (PASS, len(FAIL)))
if FAIL:
    sys.exit(1)
