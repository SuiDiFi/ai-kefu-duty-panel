#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai/weilan.py — 码支付会话与「补单」执行
=====================================================================
⚠️ 本模块是**唯一被允许碰码支付写操作**的地方，且**只能由人工按钮触发**。

红线（写死，配置改不掉）：
  * `supplement()` 只允许从面板 `/api/hanging_supplement` 走，且调用方必须传
    `confirm_paid=True`（人工已勾选「已核对微信到账」）——**平台不校验收款**，
    点下去就是把订单置成已支付并触发商城发货，等于人工断言"钱到了"。
  * AI 侧（datatools / kefu_ai）**绝不 import 本模块的 supplement**，
    只允许用只读的 `orders()` / `find()`。
  * 补单后**必须回读卡密表**校验，接口 200 ≠ 发货成功。

后端（2026-12-07 改造）：
  * 从微蓝 cp.weilan.zone 切换到自建 cpay（pay.monpay.cn）。
  * 只读：`GET /api.php?act=order`（pid + 签名/明文 key），替代微蓝 HTML 抓取。
  * 探活：cpay 无「一人同时在线」限制、无 cookie 会话；alive() 用一次带鉴权的
    查单探测判定服务+密钥是否可用，不再需要推 cookie、不再有静默期。
  * 补单：cpay **没有** HTTP 补单 API，官方链路是后台 markpaid（session+CSRF）。
    本模块改走服务器本地 CLI（ai/cpay_supplement.php），复用后台 markpaid 的
    同一段官方逻辑（status=0 → 置已付 → Notify::sendByTradeNo → 审计），
    并带 confirm_paid 红线。CLI 只在本机可执行，不开放 HTTP。
  * 状态文件名沿用 state/weilan_status.json（面板 wl_status 读它，保持不变）。
"""
import datetime
import hashlib
import json
import os
import subprocess
import time

try:
    import requests
except Exception:                                   # pragma: no cover
    requests = None

try:
    import kefu_watch as kw
    BASE = kw.BASE
    ST_DIR = kw.ST_DIR
except Exception:                                   # 单测/离线兜底
    BASE = "/root/kefu_ops"
    ST_DIR = os.path.join(BASE, "state")

# ---- cpay 后端配置（state/cpay.json，chmod 600；字段：pid/key/site）----
CFG_FILE = os.path.join(ST_DIR, "cpay.json")
STATUS_FILE = os.path.join(ST_DIR, "weilan_status.json")
BASEE = "https://pay.monpay.cn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 服务器本地补单 CLI（随本项目部署到 /root/kefu_ops/ai/cpay_supplement.php）
CLI = os.path.join(BASE, "ai", "cpay_supplement.php")

# 保活状态（进程内）：cpay 无会话冲突，这里只保留接口兼容。
_KA = {"last": 0.0, "quiet_until": 0.0, "ok": False}


def _cfg():
    """读 cpay 配置。兼容旧 weilan_cookies.json 存在但不再使用。"""
    try:
        with open(CFG_FILE, encoding="utf-8") as f:
            c = json.load(f)
        if str(c.get("pid") or "").strip() and str(c.get("key") or "").strip():
            return {"pid": str(c["pid"]).strip(), "key": str(c["key"]).strip(),
                    "site": str(c.get("site") or BASEE).rstrip("/")}
    except Exception:
        pass
    return {}


def _log(msg):
    try:
        print("[weilan %s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg), flush=True)
    except Exception:
        pass


def save_status(ok, detail, quiet=False, quiet_left_min=0):
    """把支付通道状态写进 state/weilan_status.json，供面板红点读取。

    面板只从这个文件读，绝不自己发请求探活（兼容原有契约）。
    cpay 下 quiet 恒为 False（无会话顶号问题），保留字段以兼容前端。
    """
    try:
        d = {"ok": bool(ok), "detail": str(detail)[:200],
             "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             "ts": time.time(), "quiet": bool(quiet),
             "quiet_left_min": int(quiet_left_min or 0), "backend": "cpay"}
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        return d
    except Exception:
        return {}


def status():
    """读回刚写的状态（测试/排障用）。"""
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _sign(params, key):
    """易支付签名：ksort 后拼 k=v&... 直接追加密钥，md5 小写。"""
    p = {k: str(v) for k, v in params.items() if v not in ("", None)}
    raw = "&".join("%s=%s" % (k, p[k]) for k in sorted(p.keys())) + key
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _query(params, timeout=20):
    """GET 查单接口。返回 dict 或抛错。"""
    if requests is None:
        raise RuntimeError("requests 不可用")
    c = _cfg()
    if not c:
        raise RuntimeError("未配置 cpay（state/cpay.json 缺少 pid/key）")
    url = c["site"] + "/api.php"
    r = requests.get(url, params=params, headers={"User-Agent": UA}, timeout=timeout)
    j = r.json()
    if not isinstance(j, dict):
        raise RuntimeError("cpay 返回异常")
    return j


def session():
    """兼容旧接口：cpay 用 API 密钥鉴权，不需要 cookie 会话。"""
    return None


def alive(s=None):
    """通道是否可用。返回 (ok, detail)。

    cpay 用一次「签名错误的查单」探测服务可达性——服务端会返回明确的
    code=-1/签名校验失败；能拿到 JSON 就说明站点+API 在线。再检查本地 CLI
    是否存在（补单能力）。不再触碰 cookie、不会顶任何人下线。
    """
    c = _cfg()
    if not c:
        return False, "未配置 cpay（state/cpay.json 缺少 pid/key）"
    try:
        if requests is None:
            return False, "requests 不可用"
        r = requests.get(c["site"] + "/api.php",
                         params={"act": "order", "pid": c["pid"], "out_trade_no": "__alive__",
                                 "sign": "0" * 32},
                         headers={"User-Agent": UA}, timeout=20)
        j = r.json()
        if not isinstance(j, dict) or "code" not in j:
            return False, "cpay 返回异常（非 JSON）"
        # code=-1 且 msg 含「签名」= 服务在线、接口工作正常
        if int(j.get("code") or 0) == -1 and "签名" in str(j.get("msg") or ""):
            pass
        elif int(j.get("code") or 0) not in (1, -1):
            return False, "cpay 返回异常（code=%s）" % j.get("code")
    except Exception as e:
        return False, "连不上 cpay：" + str(e)[:80]
    if not os.path.exists(CLI):
        return False, "cpay 补单 CLI 不存在（%s）——补单能力不可用" % CLI
    return True, "ok（cpay / %s）" % c["site"]


def keepalive(min_gap=1800, quiet_sec=7200, s=None):
    """接口兼容：cpay 无 cookie 会话，不需要保活。

    仍按 min_gap 节流探一次活并落盘，让面板能看到通道状态。
    quiet_sec 参数保留但不再产生静默期（无顶号问题）。
    """
    now = time.time()
    if now - _KA["last"] < min_gap:
        return False, "距上次探测不足 %d 分钟，跳过" % (min_gap // 60)
    _KA["last"] = now
    ok, detail = alive()
    _KA["ok"] = bool(ok)
    save_status(ok, detail)
    if ok:
        _log("cpay keepalive ok")
    return ok, detail


def ka_status():
    """给面板显示用的状态（兼容原接口）。"""
    now = time.time()
    return {
        "quiet": False,
        "quiet_left_min": 0,
        "last_min_ago": int((now - _KA["last"]) // 60) if _KA["last"] else -1,
    }


def _to_ts(v):
    if isinstance(v, str) and len(v) >= 19:
        try:
            return int(time.mktime(time.strptime(v[:19], "%Y-%m-%d %H:%M:%S")))
        except Exception:
            return None
    try:
        return int(v)
    except Exception:
        return None


def orders(pages=3, s=None):
    """兼容旧接口：cpay 无「列表」HTTP API。

    补单链路实际只用 `find(uid,money,at_ts)` / `supplement_for_order()`，
    二者均按商城订单号走 api.php 精确查单，不依赖订单列表。
    本函数保留为返回空列表，避免调用方 import 报错。
    """
    return []


def find(uid, money, at_ts, win_sec=1200, pages=15, s=None):
    """兼容旧接口：按商城订单号精确查（uid 参数在补单链路里传的是 ordersn）。

    返回的 dict 字段与原微蓝一致：{no, out_trade_no, uid, money, real, at, pay, notify}
    其中 no = cpay trade_no，供 supplement() 使用。
    """
    out_trade_no = str(uid or "").strip()
    if not out_trade_no:
        return None
    c = _cfg()
    if not c:
        return None
    try:
        p = {"act": "order", "pid": c["pid"], "out_trade_no": out_trade_no,
             "sign": _sign({"act": "order", "pid": c["pid"], "out_trade_no": out_trade_no}, c["key"])}
        j = _query(p)
        if int(j.get("code") or 0) != 1:
            return None
        target = float(j.get("real_money") or j.get("money") or 0)
        # 金额校验：传进来的 money 与 cpay 实付/原金额任一接近即可
        try:
            if abs(float(money) - target) >= 0.02 and abs(float(money) - float(j.get("money") or 0)) >= 0.02:
                return None
        except Exception:
            pass
        # 时间窗校验（可选）：pay_time 与 at_ts 相差过大则拒绝
        pts = _to_ts(j.get("pay_time") or "")
        ats = _to_ts(at_ts)
        if pts and ats and abs(pts - ats) > int(win_sec):
            return None
        st = int(j.get("status") or 0)
        return {"no": str(j.get("trade_no") or ""),
                "out_trade_no": str(j.get("out_trade_no") or ""),
                "uid": str(uid or ""), "money": str(j.get("money") or ""),
                "real": str(j.get("real_money") or ""),
                "at": str(j.get("pay_time") or ""),
                "pay": "已支付" if st == 1 else str(j.get("status_text") or "未支付"),
                "notify": "", "status": st}
    except Exception as e:
        _log("find fail %s" % str(e)[:80])
        return None


def supplement(flow_no, confirm_paid=False, s=None):
    """补单：本地 CLI 走 cpay 官方 markpaid 链路。

    confirm_paid 必须为 True（人工已核对到账的断言）。
    flow_no = cpay trade_no。
    """
    flow_no = str(flow_no or "").strip()
    if not flow_no:
        return False, "订单号不合法"
    if not confirm_paid:
        return False, "未确认收款，拒绝补单（平台不核验收款，点下去就等于断言钱到了）"
    if not os.path.exists(CLI):
        return False, "cpay 补单 CLI 不存在（%s）" % CLI
    try:
        p = subprocess.run(["php", CLI, flow_no, "confirm_paid=1"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40)
        out = (p.stdout or b"").decode("utf-8", "replace").strip()
        err = (p.stderr or b"").decode("utf-8", "replace").strip()
    except Exception as e:
        return False, "补单执行失败：" + str(e)[:100]
    if p.returncode != 0:
        return False, "补单失败：%s" % (out or err)[:160]
    try:
        j = json.loads(out)
    except Exception:
        return False, "补单返回异常：%s" % out[:160]
    if str(j.get("ok") or "").lower() not in ("1", "true"):
        return False, "补单失败：" + str(j.get("detail") or j.get("msg") or "")[:160]
    _log("supplement %s -> ok" % flow_no)
    return True, {"flow_no": flow_no, "trade_no": flow_no,
                  "detail": str(j.get("detail") or ""), "backend": "cpay"}


def supplement_for_order(ordersn, uid, money, at_ts, confirm_paid=False, pages=15):
    """按商城订单号补单。匹配不到一律拒绝（转人工）。

    与旧版差异：cpay 按 out_trade_no=ordersn 精确查单，不再依赖
    uid+金额+时间的模糊匹配（更稳，且无「翻 N 页找不到」问题）。
    """
    if not confirm_paid:
        return False, "未确认收款，拒绝补单"
    o = find(ordersn, money, at_ts, pages=pages)
    if not o:
        return False, ("在 cpay 里没找到订单 %s（金额=%s 时间=%s）——"
                       "无法定位平台侧那笔，转人工处理" % (ordersn, money, str(at_ts)[:19]))
    warn = ""
    if o.get("pay") != "已支付":
        warn = ("cpay 该笔状态是「%s」（平台认为没收到钱）；你已人工核对到账，仍继续补单"
                % o.get("pay"))
    ok, d = supplement(o["no"], confirm_paid=confirm_paid)
    if ok and isinstance(d, dict):
        d["warn"] = warn
        d["cpay_pay"] = o.get("pay")
        d["flow_no"] = o.get("no")
        d["weilan_pay"] = o.get("pay")   # 兼容面板旧字段
    return ok, d
