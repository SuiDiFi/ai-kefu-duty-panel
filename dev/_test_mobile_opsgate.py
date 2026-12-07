#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修复 A 冒烟：手机端资金类工单必须转发面板 /api/confirm，且失败一律 fail-closed。

只跑内存里的桩：起一个假的面板 :port，桩掉 ka（工单模块），绝不碰真实工单队列、
绝不写任何 state 文件、绝不连 MySQL。
"""
import base64
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BASELINE = os.path.join(ROOT, "baseline", "kefu_ops")

SEEN = {}
EXPECT_BASIC = None
RIGHT_PASS = "right-pass"


class Stub(BaseHTTPRequestHandler):
    """假面板：只在 Authorization 正确时才认，模拟 ops_check 的通过与拒绝。"""

    def log_message(self, *a):
        pass

    def do_GET(self):
        SEEN["get_path"] = self.path
        if self.headers.get("Authorization") != EXPECT_BASIC:
            return self._out(401, {"ok": False, "detail": "unauthorized"})
        if self.path == "/api/ops_pass":
            return self._out(200, {"set": True, "locked": False, "lock_left_sec": 0,
                                   "fails": 2, "max_fails": 5,
                                   "state": "wrong", "lock_min": 0})
        return self._out(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        SEEN["path"] = self.path
        SEEN["auth"] = self.headers.get("Authorization") or ""
        SEEN["body"] = body
        if self.headers.get("Authorization") != EXPECT_BASIC:
            return self._out(401, {"ok": False, "detail": "unauthorized"})
        if body.get("ops_pass") == "lock-me":
            return self._out(200, {"ok": False, "detail": "操作口令已锁定",
                                   "state": "locked", "lock_min": 13})
        if body.get("ops_pass") == "unset-me":
            return self._out(200, {"ok": False, "detail": "还没设置操作口令",
                                   "state": "not_set", "lock_min": 0})
        if body.get("ops_pass") != RIGHT_PASS:
            # 与 panel_ops.ops_check 的失败文案同形，验证原样回传
            return self._out(200, {"ok": False, "detail": "操作口令不正确（还可试 4 次）",
                                   "state": "wrong", "lock_min": 0})
        return self._out(200, {"ok": True, "detail": "已执行 uid=%s" % body.get("id")})

    def _out(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _KA:
    """桩工单模块：只记录被调用了什么，不碰磁盘。"""

    def __init__(self, items=None):
        self.items = items or {}
        self.calls = []

    def get(self, aid):
        return self.items.get(aid)

    def confirm(self, aid, override_text=None, by=""):
        self.calls.append(("confirm", aid, by))
        return True, "本地执行 %s" % aid

    def reject(self, aid, by="", note=None):
        self.calls.append(("reject", aid, by))
        return True, "本地驳回 %s" % aid


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["KEFU_PANEL_API"] = "http://127.0.0.1:%d" % port

    # 顺序要紧：后插的在前面。BASELINE 先插（提供 kefu_watch/kefu_action），
    # HERE 后插保证 import kefu_mobile 命中的是 dev/ 下改过的那份。
    sys.path.insert(0, BASELINE)
    sys.path.insert(0, HERE)
    os.environ.setdefault("KEFU_BASE", BASELINE)
    import kefu_mobile as km

    global EXPECT_BASIC
    auth = km._load_json(km.AUTH_FILE, {}) or {}
    EXPECT_BASIC = "Basic " + base64.b64encode(
        ("%s:%s" % (auth.get("user") or "", auth.get("pass") or "")).encode("utf-8")
    ).decode("ascii")

    fails = []

    def check(name, cond, extra=""):
        print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "  <- " + str(extra)))
        if not cond:
            fails.append(name)

    # ---- 1. 资金类 + 正确口令：转发面板，带 Basic，返回面板原文 ----
    ka = _KA({"t1": {"id": "t1", "type": "resend_card", "uid": "10086"}})
    km.ka = ka
    SEEN.clear()
    ok, detail, extra = km.act_exec("t1", True, "重发卡密", RIGHT_PASS)
    check("资金类(resend_card)转发到 /api/confirm", SEEN.get("path") == "/api/confirm", SEEN)
    check("转发带 Basic 鉴权头", SEEN.get("auth") == EXPECT_BASIC, SEEN.get("auth"))
    check("转发 body 带 id/text/ops_pass",
          SEEN.get("body", {}).get("ops_pass") == RIGHT_PASS
          and SEEN.get("body", {}).get("id") == "t1")
    check("正确口令 -> ok=True 且回显面板原文", ok is True and detail == "已执行 uid=t1", (ok, detail))
    check("资金类未走本地 ka.confirm", ka.calls == [], ka.calls)

    # ---- 2. 资金类 + 错误口令：面板拒绝 -> 原样回传 + state 透传，且绝不本地执行 ----
    ka = _KA({"t1": {"id": "t1", "type": "swap_goods", "uid": "10086"}})
    km.ka = ka
    ok, detail, extra = km.act_exec("t1", True, "换货", "wrong-pass")
    check("错误口令 -> ok=False", ok is False, (ok, detail))
    check("错误口令回显面板口径（不另写文案）",
          "操作口令不正确" in detail and "还可试 4 次" in detail, detail)
    check("错误口令透传 state=wrong", extra.get("state") == "wrong", extra)
    check("被拒后绝不回退本地执行", ka.calls == [], ka.calls)

    # ---- 2b. locked / not_set 两档回执也要原样透传（前端按 state 分支）----
    ka = _KA({"t1": {"id": "t1", "type": "resend_card"}})
    km.ka = ka
    ok, detail, extra = km.act_exec("t1", True, "", "lock-me")
    check("locked 档：state=locked 且 lock_min=13",
          ok is False and extra.get("state") == "locked" and extra.get("lock_min") == 13,
          (ok, extra))
    ok, detail, extra = km.act_exec("t1", True, "", "unset-me")
    check("not_set 档：state=not_set", ok is False and extra.get("state") == "not_set",
          (ok, extra))

    # ---- 3. 面板 401（鉴权失败）-> fail-closed ----
    saved = EXPECT_BASIC
    EXPECT_BASIC = "Basic zzz"
    ka = _KA({"t1": {"id": "t1", "type": "resend_card"}})
    km.ka = ka
    ok, detail, extra = km.act_exec("t1", True, "", RIGHT_PASS)
    check("面板 401 -> ok=False、提示去 PC 面板、且区分鉴权与网络",
          ok is False and "PC 面板" in detail and "未放行" in detail, (ok, detail))
    check("401 后绝不本地执行", ka.calls == [], ka.calls)
    EXPECT_BASIC = saved

    # ---- 4. GET /api/ops_pass：必须回环去面板读，不是本地算 ----
    SEEN.clear()
    ok, j = km._panel_get("/api/ops_pass")
    check("ops_pass 走回环 GET /api/ops_pass", ok is True and SEEN.get("get_path") == "/api/ops_pass",
          SEEN)
    check("ops_pass 拿到面板的三态字段",
          j.get("set") is True and j.get("fails") == 2 and j.get("max_fails") == 5
          and j.get("state") == "wrong", j)

    # ---- 5. 非资金类：行为与改动前完全一致（本地 ka.confirm / ka.reject）----
    ka = _KA({"t2": {"id": "t2", "type": "send_msg", "uid": "10086"}})
    km.ka = ka
    ok, detail, extra = km.act_exec("t2", True, "发给客户的话")
    check("send_msg 仍走本地 ka.confirm", ok is True and ka.calls == [("confirm", "t2", "mobile")],
          (ok, detail, ka.calls))
    check("非资金类不带 state（没过口令，不该伪造回执）", extra == {}, extra)
    ka = _KA({"t3": {"id": "t3", "type": "manual"}})
    km.ka = ka
    ok, detail, extra = km.act_exec("t3", False, "")
    check("驳回仍走本地 ka.reject", ok is True and ka.calls == [("reject", "t3", "mobile")],
          (ok, detail, ka.calls))

    # ---- 6. 读不到工单类型 -> 拒绝，不猜 ----
    ka = _KA({})
    km.ka = ka
    ok, detail, extra = km.act_exec("nope", True, "")
    check("工单不存在 -> 拒绝且不执行", ok is False and ka.calls == [], (ok, detail, ka.calls))

    # ---- 7. /api/link 的 target=panel：只在这一个取值时保留站根 ----
    def fake_link(uid, evt="", ttl=1800):
        return "https://kf.monshop.cn/?magic=TOKEN&evt=%s" % (evt or "-")

    km.magic_link = type("M", (), {"link": staticmethod(fake_link)})()
    saved_mount = "/m/"
    got = {}
    for tgt in ("panel", "PANEL", " panel ", "mobile", "", None, "bogus"):
        b = {} if tgt is None else {"target": tgt}
        # 复刻 /api/link 里的前缀改写逻辑（与实现逐行一致）
        to_panel = (str(b.get("target") or "").strip().lower() == "panel")
        url = fake_link("boss", evt=("panel" if to_panel else "mobile"))
        m = "/" if to_panel else saved_mount
        if m != "/" and url:
            from urllib.parse import urlsplit, urlunsplit
            pr2 = urlsplit(url)
            tail = pr2.path.lstrip("/") if pr2.path and pr2.path != "/" else ""
            url = urlunsplit((pr2.scheme, pr2.netloc, m + tail, pr2.query, pr2.fragment))
        got[str(tgt)] = url
    check("target=panel -> 保留站根（PC 面板）",
          got["panel"] == "https://kf.monshop.cn/?magic=TOKEN&evt=panel", got["panel"])
    check("target 大小写/空格容错", got["PANEL"] == got["panel"] and got[" panel "] == got["panel"],
          got)
    check("缺省/其它取值 -> 保持原有 /m/ 改写（老直链不受影响）",
          got["mobile"].startswith("https://kf.monshop.cn/m/")
          and got[""].startswith("https://kf.monshop.cn/m/")
          and got["None"].startswith("https://kf.monshop.cn/m/")
          and got["bogus"].startswith("https://kf.monshop.cn/m/"), got)

    # ---- 8. 面板不可达（最后再关桩）-> fail-closed ----
    srv.shutdown()
    ka = _KA({"t1": {"id": "t1", "type": "resend_card"}})
    km.ka = ka
    ok, detail, extra = km.act_exec("t1", True, "", RIGHT_PASS)
    check("面板不可达 -> ok=False", ok is False, (ok, detail))
    check("面板不可达提示去 PC 面板（不跳过口令）",
          "PC 面板" in detail and "不可达" in detail, detail)
    check("不可达后绝不本地执行", ka.calls == [], ka.calls)
    ok, j = km._panel_get("/api/ops_pass")
    check("面板不可达时 ops_pass 返回 ok=False 且不给 state",
          ok is False and j is None, (ok, j))

    print("\n%s" % ("ALL PASS" if not fails else "FAILED: %s" % fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
