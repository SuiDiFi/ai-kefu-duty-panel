# -*- coding: utf-8 -*-
"""值守台「订单处理 · 订单退款」——与商城管理后台同链路的四种退款类型。

⚠️ 2026-11-18 老板要求：值守台操作，退单流程走商城管理后台系统；
   支持全退 / 部分退 / 按张退 / 仅改状态，交互与商城后台一致。

实现（全部走商城后台原生 API，与后台按钮同链路）：
  · 全退        POST /airuan/order/dual  {ids:[oid], status:"5"}
                → 商城完整退款：status→5 + 余额打款 + 流水(mark=订单退款)
                  + 日志「airuan订单余额退款xx元」（实测 2026-11-19 与后台手动退款
                  日志格式完全一致，流水写入有数秒延迟）
  · 部分退款    POST /api/admin/v1/user/money {uid, money:"+x", mark}
                （官方 v2api「用户加款/扣款接口」115：正加负扣，mark 可写订单号）
                → 部分金额打入余额，订单状态保持交易成功（部分退不关单），
                  工单留痕 + mark 内含订单号可追溯。
                  ⚠️ 按张退（back_order+card_list）已移除：实测商城撤单队列
                  无 worker，提交后永不落账（测试订单 A/B 40 秒+无变化），
                  界面保留只会误导。
  · 仅改状态    POST /airuan/order/dual  {ids:[oid], status:"2/4", content}
                → 只改售后/订单状态，不打款

鉴权：复用 panel_mall 的 admin 登录态（mall_token，与投诉「提交处理」同套）。
四道闸门：护栏预检 → 前端二次确认 → 操作口令（ops_gate）→ 审计留痕。
"""
import json
import os
import time

BASE = "/root/kefu_ops"
MYCNF = os.path.join(BASE, ".my.cnf")

try:
    import panel_mall as PM
except Exception:
    PM = None

MAX_ONCE = 500.0
STATUS_CN = {"-1": "已关闭", "0": "待付款", "1": "已付款", "2": "处理中",
             "3": "交易成功", "4": "已取消", "5": "已退款"}


def _q(sql, timeout=30):
    """只读查询商城库。失败返回 []。"""
    try:
        p = subprocess_run(sql)
        return p
    except Exception:
        return []


def subprocess_run(sql, timeout=30):
    import subprocess as sp
    p = sp.run(
        ["/usr/bin/mysql", "--defaults-file=" + MYCNF, "monkm",
         "--batch", "-N", "-e", "set names utf8mb4;" + sql],
        stdout=sp.PIPE, stderr=sp.PIPE, timeout=timeout)
    if p.returncode != 0:
        return []
    out = (p.stdout or b"").decode("utf-8", "ignore")
    return [l.split("\t") for l in out.split("\n") if l.strip()]


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "\\'")


def _num(v):
    try:
        f = float(v)
        return f if f == f else None
    except Exception:
        return None


def check(ordersn):
    """只读护栏预检 + 订单快照（含卡密列表，供按张退选择）。"""
    sn = str(ordersn or "").strip()
    r = {"ok": False, "reason": "", "ordersn": sn}
    if not sn:
        r["reason"] = "订单号为空"
        return r
    rows = _q("select id,ordersn,uid,goods_name,status,pay_type,total_price,"
              "pay_time,docking_id,docking_info,goods_id from xinmeng_order "
              "where ordersn='%s' and delete_time=0 limit 1" % _esc(sn))
    if not rows:
        r["reason"] = "没找到这个订单"
        return r
    row = rows[0]
    oid, uid = row[0], int(row[2])
    # ⚠️ 变量名别叫 status：模块级有同名函数 status()（退款后状态查询），
    #    局部同名会把它变成本地变量 → 之后一旦调用 status() 就是 UnboundLocalError
    goods, st = str(row[3] or ""), str(row[4]).strip()
    money = _num(row[6])
    pay_time = int(row[7] or 0)
    d_id = str(row[8] or "0").strip()
    d_info = str(row[9] or "").strip()
    is_docking = bool(d_id not in ("0", "") or d_info)

    if st == "5":
        r["reason"] = "该订单已是已退款状态"
        return r
    if pay_time <= 0:
        r["reason"] = "订单未支付，无需退款"
        return r
    if money is None or money <= 0:
        r["reason"] = "订单金额异常（%s）" % money
        return r
    if money > MAX_ONCE:
        r["reason"] = ("金额 %.2f 超过单笔上限 %.0f，请去商城管理后台操作"
                       % (money, MAX_ONCE))
        return r
    dup = _q("select id from xinmeng_member_money where order_id=%d and "
             "trade_type=2 and change_type=1 limit 1" % int(oid))
    if dup:
        r["reason"] = "该订单已存在退款流水，不能重复退款"
        return r
    cards = _q("select id,card_password from xinmeng_card where order_id=%d "
               "limit 20" % int(oid))
    # ENC1 密文 → 明文（商城同机只读解密器；2026-11-24）
    try:
        import panel_card_plain as PCP
        cards = PCP.reveal_rows(cards, oid)
    except Exception:
        pass
    r.update({"ok": True, "order_id": int(oid), "uid": uid,
              "money": "%.2f" % money, "goods": goods[:40],
              "status_now": st, "is_docking": is_docking,
              "cards": [{"id": c[0], "pwd": c[1]} for c in cards if c[1]],
              "到达提示": ("对接商品：撤单后商城走上游流程，到账时间视上家而定"
                          if is_docking else "自营商品：撤单后商城立即退款到余额")})
    return r


def _refund_flow_done(oid):
    rows = _q("select o.status, m.id from xinmeng_order o "
              "left join xinmeng_member_money m on m.order_id=o.id "
              "and m.trade_type=2 and m.change_type=1 where o.id=%d "
              "and o.delete_time=0 limit 1" % int(oid))
    if not rows:
        return False
    return str(rows[0][0]).strip() == "5" and bool(rows[0][1])


def dual(oid, status, content=""):
    """POST /airuan/order/dual——后台订单处理（改状态；status=5 时打款退款）。"""
    if PM is None:
        raise RuntimeError("panel_mall 未加载")
    tok = PM.mall_token()
    body = {"ids": [int(oid)], "status": str(status)}
    if content:
        body["content"] = str(content)[:200]
    return PM._mall_req("POST", "/airuan/order/dual", body, tok=tok)


def _v2_headers(data_json):
    """v2api 签名（官方文档 39）：sign=sha1(13位毫秒时间戳+data+apikey)。

    apikey 存放 state/mall_admin.json 的 apikey 字段——在商城后台
    「设置-后台用户-管理员列表-编辑」页查看/生成后填入（一次性配置）。
    """
    import hashlib
    cfg = (PM._mall_cfg() if PM else {}) or {}
    key = str(cfg.get("apikey") or "").strip()
    if not key:
        raise RuntimeError(
            "未配置商城 API 密钥：请在商城后台「设置-后台用户-管理员列表-编辑」"
            "复制 apikey，写入 /root/kefu_ops/state/mall_admin.json 的 apikey 字段"
            "（或发给值守台管理员配置）。配置后部分退款立即可用。")
    ts = str(round(time.time() * 1000))
    sign = hashlib.sha1((ts + data_json + key).encode("utf-8")).hexdigest()
    return {"Content-Type": "application/json; charset=utf-8",
            "Sign": sign, "Timestamp": ts, "UserId": str(cfg.get("user") or "airuan")}


def money_op(uid, amount, mark):
    """POST /api/admin/v1/user/money——官方加款/扣款（v2api 115）。

    money 正加负扣；流水 mark 由商城写入（含本函数传入的备注）。
    部分退款的打款通道（官方 API，与值守台 md5 通道不同签名体系）。
    """
    import ssl
    import urllib.request
    body = {"uid": int(uid), "money": str(amount), "mark": str(mark or "")[:200]}
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    hdr = _v2_headers(json.dumps(body, ensure_ascii=False, separators=(",", ":"),
                                 sort_keys=True))
    hdr["Content-Length"] = str(len(data))
    host = getattr(PM, "MALL_HOST", "gl.monkm.cn")
    req = urllib.request.Request(
        "https://" + host + "/api/admin/v1/user/money", data=data,
        headers=hdr, method="POST")
    with urllib.request.urlopen(req, timeout=25,
                                context=ssl.create_default_context()) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except Exception:
        return {"code": -1, "msg": raw[:200]}


def partial_refund(ordersn, amount, oper_note=""):
    """部分退款：官方加款接口打部分金额到客户余额。

    护栏：
      · 订单已支付、未全退
      · 金额 > 0 且 ≤ 订单金额
      · 累计已退（本订单历史加款流水，mark 含订单号）+ 本次 ≤ 订单金额
    订单状态**不变**（部分退不关单）——与商城部分退款业务一致。
    """
    c = check(ordersn)
    if not c.get("ok") and "已是已退款" not in (c.get("reason") or ""):
        return {"ok": False, "detail": c.get("reason") or "护栏未通过",
                "check": c}
    oid, uid = c["order_id"], c["uid"]
    total = _num(c["money"]) or 0.0
    amt = _num(amount)
    if amt is None or amt <= 0:
        return {"ok": False, "detail": "退款金额必须大于 0", "check": c}
    if amt > MAX_ONCE:
        return {"ok": False,
                "detail": "金额 %.2f 超过单笔上限 %.0f，请去商城管理后台操作"
                          % (amt, MAX_ONCE), "check": c}
    # 累计已退：加款流水（mark 含本订单号）
    sn_esc = _esc(str(ordersn))
    hist_rows = _q("select ifnull(sum(money),0) from xinmeng_member_money "
                   "where uid=%d and trade_type=2 and mark like '%%%s%%'"
                   % (uid, sn_esc))
    hist = _num(hist_rows[0][0]) if hist_rows else 0.0
    if hist + amt > total + 0.001:
        return {"ok": False,
                "detail": "累计退款将超过订单金额（已退 %.2f + 本次 %.2f > 订单 %.2f）"
                          % (hist, amt, total), "check": c}
    try:
        r = money_op(uid, "%.2f" % amt,
                     "订单部分退款 ¥%.2f（%s）" % (amt, ordersn))
    except RuntimeError as e:
        return {"ok": False, "detail": str(e)[:220],
                "need_apikey": True, "check": c}
    except Exception as e:
        return {"ok": False, "detail": "请求商城后台异常：" + str(e)[:150],
                "check": c}
    code = int((r or {}).get("code") or 0)
    msg = str((r or {}).get("msg") or "")
    ok = code == 200
    detail = ("部分退款 ¥%.2f 已打入客户 uid %d 的商城余额（订单保持交易成功）"
              % (amt, uid)) if ok else "商城拒绝：" + (msg or "未知错误")
    try:
        import kefu_action as ka
        ka.audit({"op": "mall_refund_partial", "by": "panel", "via": "值守台",
                  "ok": ok, "ordersn": str(ordersn)[:40], "order_id": oid,
                  "uid": uid, "amount": "%.2f" % amt, "累计已退": "%.2f"
                  % (hist + (amt if ok else 0)),
                  "note": str(oper_note)[:120] or detail[:120]})
    except Exception:
        pass
    return {"ok": ok, "detail": detail, "ordersn": str(ordersn),
            "money": "%.2f" % amt, "uid": uid, "累计已退": "%.2f"
            % (hist + (amt if ok else 0)), "check": c}


def order_refund(ordersn, rtype="full", amount=None, status="5",
                 content="", oper_note="", wait_sec=90):
    """主入口：rtype = full / partial / status。"""
    if rtype == "partial":
        return partial_refund(ordersn, amount, oper_note)
    c = check(ordersn)
    if not c.get("ok"):
        return {"ok": False, "detail": c.get("reason") or "护栏未通过",
                "check": c, "到账": False}
    oid, uid = c["order_id"], c["uid"]
    amt = _num(c["money"]) or 0.0

    if PM is None:
        return {"ok": False, "detail": "panel_mall 未加载",
                "check": c, "到账": False}
    try:
        tok = PM.mall_token()
    except Exception as e:
        return {"ok": False, "detail": "商城后台登录失败：" + str(e)[:150],
                "check": c, "到账": False}

    resp, detail, ok = None, "", False
    try:
        if rtype == "full":
            resp = dual(oid, "5", str(content or oper_note or "")[:200])
        elif rtype == "status":
            if str(status) not in ("2", "4"):
                return {"ok": False,
                        "detail": "仅改状态只允许 2=正在处理 / 4=终止售后",
                        "check": c, "到账": False}
            resp = dual(oid, str(status), str(content or oper_note or "")[:200])
        else:
            return {"ok": False, "detail": "未知退款类型 " + str(rtype),
                    "check": c, "到账": False}
    except Exception as e:
        return {"ok": False, "detail": "请求商城后台异常：" + str(e)[:150],
                "check": c, "到账": False}

    code = int((resp or {}).get("code") or 0)
    msg = str((resp or {}).get("msg") or "")
    msg_list = ((resp or {}).get("data") or {}).get("msg_list") or []
    sub = "; ".join("%s:%s" % (x.get("id"), x.get("msg"))
                    for x in msg_list if isinstance(x, dict))
    if code != 200:
        try:
            import kefu_action as ka
            ka.audit({"op": "mall_refund", "by": "panel", "via": "值守台",
                      "ok": False, "ordersn": str(ordersn)[:40], "order_id": oid,
                      "uid": uid, "rtype": rtype, "amount": "%.2f" % amt,
                      "note": "商城拒绝：" + (msg or "")[:80] + sub[:80]})
        except Exception:
            pass
        return {"ok": False,
                "detail": "商城拒绝：%s%s" % (msg or "未知错误",
                                             ("（" + sub + "）") if sub else ""),
                "check": c, "到账": False}

    # 全退轮询落账（自营一般秒级，流水写入有数秒延迟）
    到账 = False
    if rtype == "full":
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if _refund_flow_done(oid):
                到账 = True
                break
            time.sleep(4)
        detail = ("已退款 ¥%.2f，已打入客户 uid %d 的商城余额"
                  % (amt, uid)) if 到账 else (
            "撤单申请成功，商城退款处理中——到账后订单卡显示已退款")
    else:
        detail = "订单状态已改为「%s」%s" % (
            {"2": "正在处理", "4": "终止售后"}.get(str(status), str(status)),
            ("（" + sub + "）") if sub else "")

    try:
        import kefu_action as ka
        ka.audit({"op": "mall_refund", "by": "panel", "via": "值守台",
                  "ok": True, "ordersn": str(ordersn)[:40], "order_id": oid,
                  "uid": uid, "rtype": rtype, "amount": "%.2f" % amt,
                  "status_to": str(status), "到账": bool(到账),
                  "note": str(oper_note or content)[:120] or detail[:120]})
    except Exception:
        pass
    return {"ok": True, "detail": detail, "到账": bool(到账),
            "ordersn": str(ordersn), "money": "%.2f" % amt, "uid": uid,
            "rtype": rtype, "check": c}


def status(ordersn):
    """退款后状态查询（前端刷新抽屉用）。"""
    sn = str(ordersn or "").strip().replace("'", "")
    rows = _q("select o.id,o.status,m.id,m.admin_id,"
              + "from_unixtime(m.create_time),m.money from xinmeng_order o "
              + "left join xinmeng_member_money m on m.order_id=o.id "
              + "and m.trade_type=2 and m.change_type=1 "
              + "where o.ordersn='%s' and o.delete_time=0 limit 1" % _esc(sn))
    if not rows:
        return {"ok": False, "detail": "订单不存在"}
    r = rows[0]
    st = str(r[1]).strip()
    return {"ok": True, "status": st, "status_cn": STATUS_CN.get(st, st),
            "refunded": bool(r[3]), "refund_time": str(r[4] or ""),
            "refund_money": str(r[5] or "")}
