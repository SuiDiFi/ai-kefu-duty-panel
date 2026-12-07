#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B2-2 冒烟：手机端 hist_del / demand_op 写操作收口到面板，本地不再写共享状态。

只跑内存桩：起一个假面板 :port（/api/hist_del、/api/need_op），绝不碰真实 state 文件、
绝不连 MySQL、绝不本地写 hq_history.json / customer_needs.json。
用法：python _test_mobile_writer.py（需在 dev/ 下跑）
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
PANEL_MODE = "ok"      # ok | reject | gone0


class Stub(BaseHTTPRequestHandler):
    """假面板：只在 Authorization 正确时才认，模拟 hist_del/need_op 的通过与拒绝。"""

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        SEEN["path"] = self.path
        SEEN["auth"] = self.headers.get("Authorization") or ""
        SEEN["body"] = body
        if self.headers.get("Authorization") != EXPECT_BASIC:
            return self._out(401, {"ok": False, "detail": "unauthorized"})
        if self.path == "/api/hist_del":
            if PANEL_MODE == "gone0":
                return self._out(200, {"ok": False, "done": 0, "detail": "没有匹配的历史留档"})
            return self._out(200, {"ok": True, "done": 2, "detail": "已删除 2 条历史留档"})
        if self.path == "/api/need_op":
            if PANEL_MODE == "reject":
                return self._out(200, {"ok": False, "detail": "未找到该需求"})
            return self._out(200, {"ok": True, "detail": "需求「要退货」已标记解决"})
        return self._out(404, {"error": "not found"})

    def _out(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main():
    global PANEL_MODE, EXPECT_BASIC
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["KEFU_PANEL_API"] = "http://127.0.0.1:%d" % port

    # 顺序要紧：后插的在前。BASELINE 先插（提供 kefu_watch/kefu_action），
    # HERE 后插保证 import kefu_mobile 命中的是 dev/ 下改过的那份。
    sys.path.insert(0, BASELINE)
    sys.path.insert(0, HERE)
    os.environ.setdefault("KEFU_BASE", BASELINE)
    import kefu_mobile as km

    auth = km._load_json(km.AUTH_FILE, {}) or {}
    EXPECT_BASIC = "Basic " + base64.b64encode(
        ("%s:%s" % (auth.get("user") or "", auth.get("pass") or "")).encode("utf-8")
    ).decode("ascii")

    fails = []

    def check(name, cond, extra=""):
        print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "  <- " + str(extra)))
        if not cond:
            fails.append(name)

    # 本地写守卫：B2-2 后 hist_del/demand_op 绝不该再调用 _save_json（退出写入者行列）
    local_writes = []

    def guarded_save(path, obj):
        local_writes.append(path)

    km._save_json = guarded_save

    # ---- 1. hist_del：转发面板 /api/hist_del，body 只带 keys，归一成 ok/detail ----
    PANEL_MODE = "ok"
    SEEN.clear()
    ok, detail = km.hist_del(["10086_20241001", "10087_20241002"])
    check("hist_del 转发到 /api/hist_del", SEEN.get("path") == "/api/hist_del", SEEN)
    check("hist_del 带 Basic 鉴权头", SEEN.get("auth") == EXPECT_BASIC, SEEN.get("auth"))
    check("hist_del body 只带 keys 数组",
          SEEN.get("body") == {"keys": ["10086_20241001", "10087_20241002"]}, SEEN.get("body"))
    check("hist_del 归一返回 ok/detail（面板 done/detail 被归一）",
          ok is True and detail == "已删除 2 条历史留档", (ok, detail))

    # ---- 2. hist_del 空 keys：本地挡掉，不碰面板 ----
    SEEN.clear()
    ok, detail = km.hist_del([])
    check("hist_del 空 keys 本地挡掉", ok is False and detail == "key 必填", (ok, detail))
    check("hist_del 空 keys 不请求面板", "path" not in SEEN, SEEN)

    # ---- 3. hist_del 面板回 ok=False（gone=0）也要归一透传 ----
    PANEL_MODE = "gone0"
    SEEN.clear()
    ok, detail = km.hist_del(["99999_20240101"])
    check("hist_del gone=0 -> ok=False 透传面板文案",
          ok is False and detail == "没有匹配的历史留档", (ok, detail))
    PANEL_MODE = "ok"

    # ---- 4. demand_op：转发面板 /api/need_op，body {uid,topic,op} ----
    SEEN.clear()
    ok, detail = km.demand_op("10086", "要退货", "solve")
    check("demand_op 转发到 /api/need_op", SEEN.get("path") == "/api/need_op", SEEN)
    check("demand_op 带 Basic", SEEN.get("auth") == EXPECT_BASIC, SEEN.get("auth"))
    check("demand_op body {uid,topic,op}",
          SEEN.get("body") == {"uid": "10086", "topic": "要退货", "op": "solve"}, SEEN.get("body"))
    check("demand_op 返回 ok/detail", ok is True and detail == "需求「要退货」已标记解决", (ok, detail))

    # ---- 5. demand_op 面板拒绝 -> 透传（未找到该需求）----
    PANEL_MODE = "reject"
    SEEN.clear()
    ok, detail = km.demand_op("10086", "不存在", "solve")
    check("demand_op 面板拒绝透传", ok is False and detail == "未找到该需求", (ok, detail))
    PANEL_MODE = "ok"

    # ---- 6. demand_op 缺 uid/topic：本地挡掉 ----
    SEEN.clear()
    ok, detail = km.demand_op("", "x", "solve")
    check("demand_op 缺 uid 本地挡掉", ok is False and detail == "uid 与 topic 必填", (ok, detail))
    check("demand_op 缺参不请求面板", "path" not in SEEN, SEEN)

    # ---- 7. 面板 401（鉴权失败）-> fail-closed ----
    saved = EXPECT_BASIC
    EXPECT_BASIC = "Basic zzz"
    SEEN.clear()
    ok, detail = km.hist_del(["10086_20241001"])
    check("hist_del 面板 401 -> fail-closed 提示去 PC 面板",
          ok is False and "PC 面板" in detail, (ok, detail))
    ok, detail = km.demand_op("10086", "要退货", "solve")
    check("demand_op 面板 401 -> fail-closed", ok is False and "PC 面板" in detail, (ok, detail))
    EXPECT_BASIC = saved

    # ---- 8. 面板不可达 -> fail-closed ----
    srv.shutdown()
    SEEN.clear()
    ok, detail = km.hist_del(["10086_20241001"])
    check("hist_del 面板不可达 -> fail-closed",
          ok is False and "PC 面板" in detail and "不可达" in detail, (ok, detail))
    ok, detail = km.demand_op("10086", "要退货", "solve")
    check("demand_op 面板不可达 -> fail-closed",
          ok is False and "PC 面板" in detail and "不可达" in detail, (ok, detail))

    # ---- 9. 本地写守卫：全程无本地写共享状态 ----
    check("全程无本地 _save_json（退出写入者行列）", local_writes == [], local_writes)

    print("\n%s" % ("ALL PASS" if not fails else "FAILED: %s" % fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
