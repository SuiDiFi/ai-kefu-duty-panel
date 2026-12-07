# -*- coding: utf-8 -*-
"""panel_aftersale.py — 售后单据对齐 / 换货批准 / 悬空款补单 / 工单联动

S2 拆分（2026-10-17）：从 kefu_panel.py 整段搬出，**逻辑一字未改**。
以后要改这块直接改本文件，别再把代码堆回 kefu_panel.py（那边只留 HTTP 层）。
"""
import time
from panel_common import (  # noqa: F401
    HUMAN_Q, ka, kw, tsy,
)
from panel_mall import (CPLT_ST, _esc_sql, _esc_like, _swap_index, complain_reply, db_rows)  # noqa: F401


# ---------------- 售后单据对齐（会话待办 ↔ 商城投诉 ↔ 待确认工单） ----------------
# 三套单据原本互不通信，人工在会话里处理完、投诉单还挂着（或反过来），就会重复处理。
# 关联键：order_id 为主（投诉表/订单表/卡密表三方都有），ordersn 为辅。
# ⚠️ 不再按 uid 连坐：同一个客户可能有多笔订单、多条投诉，按 uid 联动会跨单误伤。
# 反向（销账待办 → 结投诉）永远只提示，系统绝不替人工回复商城投诉。


def _shape_cplt_brief(r):
    """投诉简要（给待办行 / 工作台列表用）。"""
    try:
        stt = int(r.get("status") or 0)
    except Exception:
        stt = 0
    try:
        oid = int(r.get("order_id") or 0)
    except Exception:
        oid = 0
    try:
        ct = int(r.get("create_time") or 0)
    except Exception:
        ct = 0
    return {"id": int(r.get("id") or 0), "uid": str(r.get("uid") or ""),
            "ordersn": r.get("ordersn") or "", "order_id": oid,
            "goods_name": (r.get("goods_name") or "")[:40],
            "subject": (r.get("subject") or "")[:40],
            "status": stt, "st_cn": CPLT_ST.get(stt, ("未知", ""))[0],
            "create_time": ct,
            "waited_min": int((time.time() - ct) // 60) if ct > 0 else 0}


def _open_cplt_rows(limit=60):
    """未结投诉原始行（一次查库，供列表与关联复用）。"""
    try:
        return db_rows("select id,uid,ordersn,order_id,goods_name,subject,status,create_time "
                       "from xinmeng_complain where delete_time=0 and status in (1,2) "
                       "order by id desc limit %d" % max(1, min(int(limit or 60), 200)))
    except Exception:
        return []


def open_cplts(limit=60):
    """工作台「投诉」tab：未结投诉，每条标出同订单有没有会话待办。"""
    if tsy is None:
        return [_shape_cplt_brief(r) for r in _open_cplt_rows(limit)]
    out = []
    _swp = _swap_index()
    for c in tsy.open_complains(limit=limit):
        d = dict(c)
        d["swap_done"] = _swp.get(str(d.get("ordersn") or "").strip())
        nd = tsy.linked_need(c)
        if nd:
            try:
                d["need_wait_min"] = int((time.time() - float(nd.get("ts", time.time()))) // 60)
            except Exception:
                d["need_wait_min"] = 0
            d["need_kind"] = str(nd.get("kind") or "")
        out.append(d)
    return out


def _act_cn(t):
    """工单「点了会做什么」的人话说明——只在界面展示，不改变执行行为。"""
    t = str(t or "")
    if t == "send_msg":
        return "会给客户发一条消息"
    if t == "manual":
        return "只标记已确认，不写任何业务数据"
    if t == "resend_card":
        return "会把该订单【已发放】的卡密重新发给客户（不生成新卡密）；订单没卡密会自动拒绝"
    if t == "swap_goods":
        return "会给客户推送替代品商品卡 + 文字说明"
    return t or "-"


def hanging_supplement(ordersn, confirm_paid=False, note=""):
    """一键补单（人工按钮触发）。

    链路：读订单事实 -> 幂等锁（已有卡密就禁补）-> 码支付两步补单 -> 回读卡密表 -> 记台账。

    ⚠️ 码支付补单**不校验收款**（平台弹窗原文"补单后，本订单将被设置为已支付"），
    所以 confirm_paid 必须由人工显式确认（前端要求输入「已到账」），
    本函数只是把这句断言落实成动作，绝不自行判定"钱到了"。
    """
    if not confirm_paid:
        return False, "未确认收款，拒绝补单（码支付补单不核验收款，点下去就等于断言钱到了）"
    try:
        from ai import hanging as hg
        from ai import weilan
    except Exception as e:
        return False, "模块不可用：" + str(e)[:120]

    f = hg.fact(ordersn)
    if not f.get("ok"):
        return False, str(f.get("error") or "读不到这个订单")[:160]

    # 幂等锁 1：已经有卡密 → 绝不补（补了就是重复发货）
    if int(f.get("cards") or 0) > 0:
        return False, ("这笔已经有 %d 条卡密了，不需要补单（防止重复发货）" % int(f.get("cards")))
    # 幂等锁 2：定性不是"需要人工"的（已退款 / 未付款）→ 不补
    if not f.get("need_human"):
        return False, "这笔的定性是「%s」，不该走补单" % str(f.get("verdict"))[:60]

    ok, d = weilan.supplement_for_order(ordersn, f.get("uid"), f.get("money"),
                                        f.get("created_at"), confirm_paid=True)
    if not ok:
        return False, str(d)[:200]

    # 回读卡密表：接口成功 ≠ 商城真发货，必须看到新卡密才算完成
    got = None
    for _ in range(10):
        time.sleep(1.5)
        try:
            f2 = hg.fact(ordersn)
        except Exception:
            f2 = {}
        if int(f2.get("cards") or 0) > 0:
            got = f2
            break
    if not got:
        return False, ("补单两步都成功了，但回读卡密表还没看到新卡密——"
                       "请人工到商城订单里确认是否已发货（可能只是延迟）")

    try:
        hg.mark_done(ordersn, by="panel", note=(note or "一键补单成功")[:200])
    except Exception:
        pass
    return True, {
        "ordersn": ordersn,
        "cards": int(got.get("cards") or 0),
        "cards_masked": got.get("cards_masked") or [],
        "verdict": got.get("verdict") or "",
        "detail": "补单成功，商城已发货（卡密 %d 条）" % int(got.get("cards") or 0),
    }


def swap_pre(ordersn="", goods_id="", keyword="", channel="session", uid="", cid=0):
    """换货「执行前事实」——只摆事实、不执行。

    给批准人看六件事：订单状态、原商品、替代品（含四护栏结论）、
    闸门结论（真发货 / 只发说明 / 拦下）、上次换货记录、点了会做什么。
    """
    channel = str(channel or "session").strip()
    out = {"ok": False, "ordersn": str(ordersn or "").strip(), "channel": channel,
           "goods": "", "status_cn": "", "alt": None, "guards": {}, "guard_note": "",
           "guards_fail": [], "gate": {}, "prev": None, "结论": "", "error": ""}
    try:
        from ai import afguard as ag
    except Exception as e:
        out["error"] = "换货闸门不可用：" + str(e)[:120]
        return out
    sn = str(ordersn or "").strip()
    if not sn:
        out["error"] = "缺少订单号（换货去重的幂等键就是订单号）"
        return out
    o = ag.order_of(sn)
    if not o:
        out["error"] = "查不到订单 %s" % sn[:20]
        return out
    out.update({"ok": True, "goods": o["goods"], "status": o["status"],
                "status_cn": o["status_cn"], "order_uid": o["uid"],
                "order_id": o["order_id"]})
    if channel == "session" and not str(uid or "").strip():
        uid = o["uid"]
    sess = {"uid": str(uid or o["uid"]), "mid": o["uid"]}

    # 原商品成本 / 分类 / 实付（四护栏要用的三个输入）
    src_cost, cats, paid = 0.0, [], None
    try:
        from ai import aftersale as af
        from ai import datatools as dt
        g = af._goods_by_id(o["goods_id"])
        if g:
            try:
                src_cost = float(g[3] or 0)
            except Exception:
                src_cost = 0.0
            try:
                cats = dt._cat_ids(str(g[2] or "")) or []
            except Exception:
                cats = []
        for r in db_rows("select ifnull(total_price,0),ifnull(quantity,1) "
                         "from xinmeng_order where id=%d" % int(o["order_id"])):
            try:
                q = max(1, int(r.get("quantity") or 1))
                t = float(r.get("total_price") or 0)
                if t > 0:
                    paid = t / q
            except Exception:
                paid = None
    except Exception as e:
        out["error"] = "读商品/订单失败：" + str(e)[:120]
        return out
    out["src_cost"] = round(src_cost, 2)
    out["paid"] = round(paid, 2) if paid is not None else None

    # 替代品：人工指定优先，否则按四护栏自动找
    gid = str(goods_id or "").strip()
    kwd = str(keyword or "").strip()
    if gid or kwd:
        alt = {"goods_id": gid, "name": kwd, "cost": None, "sale": None}
        try:
            # P2-3：替代品关键词同样走白名单清洗（这个词可能来自 AI 的 find_alternative，
            # 而 AI 的参数受客户消息影响——等于客户可控，不能只靠 _esc_sql）
            w = ("id=%d" % int(gid)) if gid.isdigit() else \
                ("goods_name like '%%%s%%'" % _esc_like(kwd[:30]))
            for r in db_rows("select id,goods_name,ifnull(cost_value,0) from xinmeng_goods "
                             "where is_del=0 and status=1 and %s "
                             "order by sales_num desc, id desc limit 1" % w):
                alt = {"goods_id": str(r.get("id") or gid), "name": str(r.get("goods_name") or kwd),
                       "cost": float(r.get("cost_value") or 0) or None, "sale": None}
        except Exception:
            pass
        out["alt"] = alt
        out["guard_note"] = "人工指定，未走四护栏"
    else:
        try:
            sw = af._find_swap(o["goods_id"], o["goods"], src_cost, cats, sess, paid) or {}
        except Exception as e:
            sw = {"note": "替代品评估异常：" + str(e)[:80]}
        a = sw.get("alt") or None
        if a:
            out["alt"] = {"goods_id": str(a.get("goods_id") or ""), "name": a.get("name") or "",
                          "cost": a.get("cost"), "sale": a.get("sale")}
        out["guards"] = sw.get("guards") or {}
        out["guard_note"] = ("四护栏全过" if sw.get("ready")
                             else (sw.get("note") or "未评估"))
        out["guards_fail"] = [k for k, v in (out["guards"] or {}).items() if not v]

    if not out["alt"]:
        out["结论"] = "没有可用替代品（%s）——换不了，只能安抚或转人工" % (out["guard_note"] or "-")
        return out

    try:
        gate = ag.check(ordersn=sn, alt=out["alt"], channel=channel, goods=o["goods"],
                        guards_fail=out.get("guards_fail"))
    except Exception as e:
        out["结论"] = "闸门判定异常，拒绝执行：" + str(e)[:120]
        return out
    out["gate"] = gate
    out["prev"] = gate.get("prev")
    warn = ""
    if out.get("guards_fail"):
        warn = "⚠ 四护栏未过（%s）——仍要换需人工确认：" % "、".join(out["guards_fail"])[:60]
    if gate.get("block"):
        out["结论"] = "拒绝执行：" + str(gate.get("reason") or "")[:160]
    elif gate.get("mode") == "notice":
        out["结论"] = "只发说明、不再发货：" + str(gate.get("reason") or "")[:160]
    elif channel == "complain":
        out["结论"] = warn + "会在投诉线程回复换货说明（投诉通道发不了商品卡）：换成「%s」" \
                      % str(out["alt"]["name"])[:30]
    else:
        out["结论"] = warn + "会在会话里推「%s」商品卡 + 文字说明（真发货）" \
                      % str(out["alt"]["name"])[:30]
    return out


def swap_approve(ordersn="", goods_id="", keyword="", channel="session", uid="", cid=0,
                 confirm=False, note=""):
    """人工批准后执行换货（双通道 + 幂等去重）。

    channel=session  → 会话里推替代品商品卡（真发货）
    channel=complain → 投诉线程回复换货说明（发不了商品卡，只文字）
    闸门判定为 notice 时两个通道都只发说明性文字，绝不再发一次货。
    """
    if not confirm:
        return False, "未确认，拒绝执行（换货会真的把替代品发给客户，无法撤销）"
    channel = str(channel or "session").strip()
    if channel not in ("session", "complain"):
        return False, "通道不合法：%s" % channel[:20]
    pre = swap_pre(ordersn=ordersn, goods_id=goods_id, keyword=keyword,
                   channel=channel, uid=uid, cid=cid)
    if not pre.get("ok"):
        return False, str(pre.get("error") or "读不到订单事实")[:200]
    alt = pre.get("alt") or {}
    if not alt:
        return False, str(pre.get("结论") or "没有可用替代品")[:200]
    # ⚠️ uid 留痕兜底（2026-10-20 修）：投诉通道常常只给 cid 不给 uid
    #（前端 swCplt 曾传空字符串），导致换货台账里 uid 为空——
    # 事后查"这笔换给谁了"查不到。这里从订单事实里回填，不依赖调用方传全。
    if not str(uid or "").strip():
        try:
            uid = str((pre.get("sess") or {}).get("uid")
                      or (pre.get("alt") or {}).get("uid") or "")
        except Exception:
            uid = ""
    reply_fn = None
    if channel == "complain":
        try:
            _cid = int(cid or 0)
        except Exception:
            _cid = 0
        if not _cid:
            return False, "投诉通道必须给投诉号（cid）"

        def reply_fn(text, _c=_cid):                       # noqa: E306
            return complain_reply(_c, text, 2)
    else:
        if not str(uid or "").strip():
            return False, "会话通道必须给客户会话标识（uid）"
    price = ""
    try:
        if alt.get("sale"):
            price = "%.2f" % float(alt["sale"])
    except Exception:
        price = ""
    return ka.swap_exec(
        ordersn=str(ordersn or "").strip(),
        goods_id=str(alt.get("goods_id") or ""),
        keyword=(str(keyword or "").strip() or ("" if str(alt.get("goods_id") or "").strip()
                                                else str(alt.get("name") or ""))),
        alt_name=str(alt.get("name") or ""), alt_cost=alt.get("cost"),
        channel=channel, uid=str(uid or "").strip(),
        cid=int(cid or 0) if str(cid or "").strip().isdigit() else 0,
        by="panel", goods=str(pre.get("goods") or ""), price=price,
        reply_fn=reply_fn, note=str(note or ""),
        guards_fail=pre.get("guards_fail") or [])


def _hanging_scan(days=7):
    """疑似悬空款巡检清单（只读商城库）。hanging 模块不可用时返回空，绝不影响面板其它数据。"""
    try:
        from ai import hanging as hg
        return hg.scan(days=days) or []
    except Exception as e:
        print("[hanging] scan fail: %s" % str(e)[:120], flush=True)
        return []


def _acts_with_link(items):
    """给待确认工单补关联单据：同订单投诉优先，其次同客户其它订单的投诉。"""
    hq = {}
    if tsy is not None:
        try:
            hq = kw.load_json(HUMAN_Q, {}) or {}
        except Exception:
            hq = {}
    if not isinstance(hq, dict):
        hq = {}
    out = []
    for it in items if isinstance(items, list) else []:
        d = dict(it)
        u = str(it.get("uid") or "")
        e = hq.get(u)
        if tsy is not None and isinstance(e, dict):
            sn, oid = tsy.order_of_need(e)
            try:
                d["cplt"] = tsy.complains_for_need(u, sn, oid)
            except Exception:
                d["cplt"] = []
        else:
            d.setdefault("cplt", [])
        d["has_need"] = isinstance(e, dict)
        # ⚠️ 模块不可用时也要给「点了会做什么」，否则工单卡片会缺字（见单测 H5）
        d["act_cn"] = _act_cn(it.get("type"))
        # 执行前事实：让人在点「确认执行」前就知道会不会被红线拦下
        try:
            d["pre"] = ka.precheck(it)
        except Exception:
            d["pre"] = {}
        out.append(d)
    return out


def sync_get():
    """售后联动配置：只有一个开关（投诉结单后是否自动销账同订单待办）。"""
    if tsy is None:
        return {"auto_close": False, "desc": "联动模块不可用", "counts": {},
                "error": "ticketsync 不可用"}
    g = tsy.sync_get()
    try:
        g["counts"] = tsy.view()["counts"]
    except Exception:
        g["counts"] = {}
    return g


def sync_set(auto_close=None):
    if tsy is None:
        return False, "联动模块不可用"
    if auto_close is None:
        return False, "没有要改的内容"
    return tsy.set_auto_close(bool(auto_close))


def sync_view():
    """未结投诉 + 同订单两边都有的（供设置页展示）。"""
    if tsy is None:
        return {"open": [], "both": [], "counts": {}}
    return tsy.view()
