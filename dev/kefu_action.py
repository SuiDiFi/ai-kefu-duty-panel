#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_action.py — AI「写操作」工单队列与执行器（执行前必须人工确认）
=====================================================================
纪律：
  * AI 侧只【提交工单】，绝不直接执行写操作；
  * 工单落 state/ai_action_queue.json，pending -> confirmed / rejected / executed / failed；
  * 只有人工在值守台(kf.monshop.cn)或命令行确认后，才由本模块执行业务动作；
  * 动作白名单：
      - send_msg    : 以坐席身份给该客户补发一条消息（人工可在确认时改写正文）
      - manual      : 不写任何业务数据，仅落一条"已确认，等待人工去后台处理"
      - resend_card : 把订单【已发放】的卡密重新发给客户（不生成新卡密，零成本重发）
      - swap_goods  : 给客户推送替代品商品卡 + 文字说明
   白名单外的一律拒绝执行。
  * 全部动作写 ai/audit/action_YYYYMMDD.jsonl 留痕。

resend_card / swap_goods 的红线（写死，配置改不掉）：
  * resend_card 只【重发已存在的卡密】——订单在卡密表查不到卡密时一律拒绝执行，
    因为那是"未发货"不是"补发"，补发必须先由人工在码支付/商城点补单确认收款。
    本执行器**绝不调用码支付补单接口**（它不校验收款，会把没付款的单置成已支付）。
  * 订单状态为 已取消(-1/4) / 未付款(0) / 已退款(5) 一律拒绝补发（补了就是白送）。
  * 发送后必须回读 xinmeng_kefu_log 校验真的落库——接口返回 200 ≠ 发货成功。
  * 不做 refund（退款全自动已明确砍掉）。

用法：
  python3 kefu_action.py --list
  python3 kefu_action.py --confirm A0001 [--text "改写后的正文"]
  python3 kefu_action.py --reject A0001
"""
import argparse
import datetime
import json
import os
import sys
import time

sys.path.insert(0, "/root/kefu_ops")
import kefu_watch as kw  # noqa: E402

BASE = kw.BASE
ST = kw.ST_DIR
QUEUE = os.path.join(ST, "ai_action_queue.json")
LOG = os.path.join(BASE, "logs", "kefu_action.log")
AUDIT_DIR = os.path.join(BASE, "ai", "audit")

WHITELIST = {
    "send_msg": "以坐席身份给客户补发一条消息（正文可在确认时修改）",
    "manual": "不写业务数据，仅确认由人工去后台处理",
    "resend_card": "把订单已发放的卡密重新发给客户（不生成新卡密，零成本重发）",
    "swap_goods": "给客户推送替代品商品卡 + 文字说明（换货，需人工批准）",
}

# 订单状态 -> 禁止补发卡密的理由（补了就是白送 / 或根本没付款）
# 0=待付款 1=已付待处理 2=处理中 3=已完成 -1/4=已取消 5=已退款
CARD_BLOCK_STATUS = {
    "-1": "订单已取消",
    "0": "订单未付款（未付款不能补发，先核实收款）",
    "4": "订单已取消",
    "5": "订单已退款",
}

STATUS_CN = {
    "-1": "已取消", "0": "待付款", "1": "已付款", "2": "处理中",
    "3": "已完成", "4": "已取消", "5": "已退款",
}


def log(msg):
    line = "[%s] %s" % (kw.now_str(), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def audit(rec):
    rec["at"] = kw.now_str()
    day = datetime.datetime.now().strftime("%Y%m%d")
    try:
        with open(os.path.join(AUDIT_DIR, "action_%s.jsonl" % day), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _load():
    d = kw.load_json(QUEUE, {"seq": 0, "items": []})
    if not isinstance(d, dict):
        d = {"seq": 0, "items": []}
    d.setdefault("seq", 0)
    d.setdefault("items", [])
    return d


def _save(d):
    tmp = QUEUE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, QUEUE)


def submit(uid, atype, summary, payload=None, reason="", source="ai"):
    """AI / 人工提交一条写操作工单（pending），不执行任何业务动作。"""
    atype = (atype or "").strip()
    if atype not in WHITELIST:
        return None
    d = _load()
    d["seq"] = int(d.get("seq", 0)) + 1
    item = {
        "id": "A%04d" % d["seq"], "uid": str(uid or ""), "type": atype,
        "summary": (summary or "")[:200], "payload": payload or {},
        "reason": (reason or "")[:200], "status": "pending",
        "at": kw.now_str(), "source": source,
        "decided_at": "", "decided_by": "", "executed_at": "", "result": "",
    }
    d["items"].append(item)
    d["items"] = d["items"][-800:]
    _save(d)
    log("submit %s uid=%s type=%s summary=%s" % (item["id"], uid, atype, item["summary"][:50]))
    audit({"op": "submit", "item": item})
    return item


def get(aid):
    for it in _load()["items"]:
        if it.get("id") == aid:
            return it
    return None


def pending():
    return [x for x in _load()["items"] if x.get("status") == "pending"]


def recent(n=50):
    return _load()["items"][-n:][::-1]


def _update(aid, **fields):
    d = _load()
    for it in d["items"]:
        if it.get("id") == aid:
            it.update(fields)
            _save(d)
            return it
    return None


# ---------------- 业务动作：查库 -> 真发 -> 回读校验 ----------------

def _esc(s):
    return str(s).replace("\\", "\\\\").replace("'", "\\'")


def _sql(sql, timeout=25):
    """查 monkm 库，返回 rows（每行为按制表符切分后的 list）。

    注意 kw.db_query 返回的是 mysql --batch 的原始字符串（失败返回 None），
    不像 ai.datatools._q 那样已经切好行——这里必须自己切，否则 rows[0] 会是单个字符。
    """
    try:
        out = kw.db_query(sql, "monkm", timeout=timeout)
    except Exception as e:
        log("sql error: " + str(e)[:120])
        return []
    if not out:
        return []
    rows = []
    for line in str(out).split("\n"):
        if line.strip() == "":
            continue
        rows.append(line.split("\t"))
    return rows


def _order_by_sn(ordersn, mid=None):
    """按订单号查订单。给了 mid 就额外校验归属，防止把别人的卡密发给这个人。"""
    sn = _esc(str(ordersn or "").strip()[:40])
    if not sn:
        return None
    w = ""
    if str(mid or "").strip().isdigit():
        w = " and uid=%d" % int(mid)
    rows = _sql("select id,ordersn,goods_name,status,uid from xinmeng_order "
                "where ordersn='%s'%s limit 1" % (sn, w))
    return rows[0] if rows else None


def _cards_of(order_id, limit=3):
    """读订单已发放的卡密。返回 [(卡号, 卡密)]，两栏任一非空即算有效。

    ⚠️ 第一列必须是**非空**的 id：kw.db_query 会对整个输出做 strip()，
    首行如果是「\t卡密」（卡号为空）前导制表符会被吃掉，split 后只剩一列 -> IndexError。
    真实环境踩过一次（补过单的订单 card_no 正好为空）。
    """
    try:
        oid = int(order_id)
    except Exception:
        return []
    if oid <= 0:
        return []
    try:
        lim = max(1, min(int(limit or 5), 20))
    except Exception:
        lim = 5
    rows = _sql("select id,ifnull(card_no,''),ifnull(card_password,'') from xinmeng_card "
                "where order_id=%d and delete_time=0 order by id desc limit %d" % (oid, lim))
    # ⚠️ ENC1 密文 → 明文（商城同机只读解密器；2026-11-24）
    #    商城 11-23 起对 card_password 加密，不解密会把 ENC1:… 密文发给客户。
    try:
        import panel_card_plain as PCP
        rows = PCP.reveal_rows(rows, oid)
    except Exception:
        pass
    out = []
    for r in rows:
        if len(r) < 3:
            continue
        no = (r[1] or "").strip()
        pw = (r[2] or "").strip()
        if no or pw:
            out.append((no, pw))
    return out


def _card_text(cards, goods_name=""):
    """组卡密文本。日常微信档：短、用「你」、几乎不用标点；卡密本身不能插标点。"""
    parts = []
    for no, pw in cards[:3]:
        if no and pw:
            parts.append("卡号 %s 卡密 %s" % (no, pw))
        elif pw:
            parts.append("卡密 %s" % pw)
        else:
            parts.append("卡号 %s" % no)
    return ("给你补发下卡密  " + "  ".join(parts) + "  复制完整别带空格")[:400]


def _last_log_id():
    rows = _sql("select ifnull(max(id),0) from xinmeng_kefu_log")
    try:
        return int(str(rows[0][0]).strip() or 0)
    except Exception:
        return 0


def _verify_sent(uid, after_id, needles=None, tries=4, gap=1.2):
    """回读 xinmeng_kefu_log 确认消息真的落库（接口 200 ≠ 成功）。

    坐席发出的消息：uid=坐席(kN)，to_uid=客户。needles 给定时要求命中任一关键字。
    """
    u = _esc(str(uid or "").strip()[:40])
    if not u:
        return False
    for _ in range(max(1, int(tries))):
        try:
            time.sleep(gap)
        except Exception:
            pass
        rows = _sql("select id,replace(msn,char(10),' ') from xinmeng_kefu_log "
                    "where to_uid='%s' and id>%d order by id desc limit 5" % (u, int(after_id)))
        if not rows:
            continue
        if not needles:
            return True
        blob = " ".join(str((r[1] if len(r) > 1 else "") or "") for r in rows)
        for n in needles:
            n = str(n or "").strip()
            if n and n in blob:
                return True
    return False


def precheck(item):
    """给批准人看的「执行前事实」——只摆事实、不做决定、不执行任何动作。

    面板在工单展开区展示它，让人在点「确认执行」之前就知道会不会被红线拦下，
    以及这笔到底是不是「没发货」（那种要人工先补单，不是补发）。
    """
    item = item or {}
    t = item.get("type")
    p = item.get("payload") or {}
    out = {}
    if t == "resend_card":
        sn = str(p.get("ordersn") or "").strip()
        out["订单号"] = sn or "-"
        row = _order_by_sn(sn, p.get("mid"))
        if not row:
            out["订单"] = "查不到（订单号错，或不归属该客户）"
            out["结论"] = "执行会被拒绝"
            return out
        st = str(row[3]).strip()
        out["商品"] = str(row[2] or "")[:40]
        out["订单状态"] = STATUS_CN.get(st, st)
        cards = _cards_of(row[0])
        out["卡密条数"] = len(cards)
        if st in CARD_BLOCK_STATUS:
            out["结论"] = "拒绝执行：" + CARD_BLOCK_STATUS[st]
        elif not cards:
            out["结论"] = ("订单在卡密表查不到卡密，属「未发货」不是「补发」——执行会被拒绝；"
                           "需人工先在码支付/商城点补单并确认收款后再发货")
        else:
            out["结论"] = ("可重发：把已发放的 %d 条卡密再发一次，不生成新卡密、零成本" % len(cards))
        return out
    if t == "swap_goods":
        gid = str(p.get("goods_id") or "").strip()
        kwd = str(p.get("keyword") or "").strip()
        out["替代品"] = kwd or (("商品ID " + gid) if gid else "-")
        if gid.isdigit():
            rows = _sql("select id,goods_name,ifnull(face_value,'') from xinmeng_goods "
                        "where id=%d and is_del=0 and status=1 limit 1" % int(gid))
            if not rows:
                out["结论"] = "该商品ID 查不到或已下架，执行会被拒绝"
                return out
            if len(rows[0]) < 3:
                out["结论"] = "商品信息读取异常，执行会被拒绝"
                return out
            out["替代品"] = str(rows[0][1] or "")[:40]
            if str(rows[0][2] or "").strip():
                out["售价"] = str(rows[0][2])
        out["结论"] = "会给客户推送该商品卡 + 文字说明"
        return out
    if t == "send_msg":
        out["结论"] = "会以客服身份给客户发一条消息"
        return out
    if t == "manual":
        out["结论"] = "只标记已确认，不写任何业务数据"
        return out
    return out


def _exec_resend_card(item):
    """重发订单【已存在】的卡密。零成本，但必须先确认订单已付款且确实发过卡密。"""
    p = item.get("payload") or {}
    uid = str(item.get("uid") or "").strip()
    ordersn = str(p.get("ordersn") or "").strip()
    mid = p.get("mid") or p.get("member_id") or ""
    if not uid:
        return False, "缺少客户会话标识，已中止"
    if not ordersn:
        return False, "缺少订单号，已中止"

    row = _order_by_sn(ordersn, mid)
    have_mid = str(mid or "").strip().isdigit()
    if not row:
        return False, ("订单 %s 查不到%s，已中止"
                       % (ordersn[:20], "或不归属该会员" if have_mid else ""))

    st = str(row[3]).strip()
    if st in CARD_BLOCK_STATUS:
        return False, "拒绝执行：%s（订单 %s）" % (CARD_BLOCK_STATUS[st], ordersn[:20])

    cards = _cards_of(row[0])
    if not cards:
        return False, ("拒绝执行：订单 %s 在卡密表查不到任何卡密——这属于「未发货」不是「补发」，"
                       "需人工先在码支付/商城点补单确认收款后再发货，本执行器不代发" % ordersn[:20])

    text = _card_text(cards, str(row[2] or ""))
    before = _last_log_id()
    try:
        cfg = kw.load_cfg()
    except Exception as e:
        return False, "配置不可用：" + str(e)[:80]
    ok, detail = kw.ws_send(cfg, uid, text, 1)
    if not ok:
        return False, "卡密发送失败（%s）" % str(detail)[:80]

    # 回读校验：接口成功不代表落库成功
    needle = [(c[1] or c[0]) for c in cards[:1]]
    if not _verify_sent(uid, before, needle):
        return False, ("发送接口已返回成功，但回读 xinmeng_kefu_log 未找到该卡密消息，"
                       "请人工到会话里核对（判定为失败，不标记执行成功）")
    return True, "已重发卡密给客户（订单 %s，%d 条），回读校验通过" % (ordersn[:20], len(cards))


def _exec_swap_goods(item):
    """推送替代品商品卡 + 文字兜底。底层复用 datatools._push_goods（与后台「发送商品」同构）。"""
    p = item.get("payload") or {}
    uid = str(item.get("uid") or "").strip()
    gid = str(p.get("goods_id") or "").strip()
    kwd = str(p.get("keyword") or p.get("goods_name") or "").strip()
    note = str(p.get("note") or "").strip()
    if not uid:
        return False, "缺少客户会话标识，已中止"
    if not gid and not kwd:
        return False, "缺少替代商品（goods_id 或 keyword），已中止"
    try:
        from ai import datatools as dt
    except Exception as e:
        return False, "datatools 不可用：" + str(e)[:80]

    sess = {"uid": uid, "mid": p.get("mid") or ""}
    before = _last_log_id()
    try:
        r = dt._push_goods(sess, goods_id=gid, keyword=kwd, note=note)
    except Exception as e:
        return False, "推送异常：" + str(e)[:120]
    r = r if isinstance(r, dict) else {}
    if not r.get("ok"):
        return False, "推送失败：" + str(r.get("note") or "")[:150]

    needles = [gid] if gid.isdigit() else []
    if not _verify_sent(uid, before, needles):
        return False, ("推送接口已返回成功，但回读 xinmeng_kefu_log 未找到该商品卡消息，"
                       "请人工到会话里核对（判定为失败，不标记执行成功）")
    return True, "已推送替代品「%s」给客户，回读校验通过" % str(r.get("商品") or kwd or gid)[:40]


def _goods_name(gid="", keyword=""):
    """按商品ID / 关键词查在售商品名（用于话术与回读校验的关键字）。"""
    gid = str(gid or "").strip()
    kwd = str(keyword or "").strip()
    if gid.isdigit():
        rows = _sql("select id,goods_name from xinmeng_goods where id=%d "
                    "and is_del=0 and status=1 limit 1" % int(gid))
        if rows and len(rows[0]) > 1:
            return str(rows[0][1] or "")[:70]
    if len(kwd) >= 2:
        rows = _sql("select id,goods_name from xinmeng_goods where is_del=0 and status=1 "
                    "and goods_name like '%%%s%%' order by sales_num desc, id desc limit 1"
                    % _esc(kwd[:30]))
        if rows and len(rows[0]) > 1:
            return str(rows[0][1] or "")[:70]
    return ""


def swap_exec(ordersn="", goods_id="", keyword="", alt_name="", alt_cost=None,
              channel="session", uid="", cid=0, by="human", goods="",
              price="", reply_fn=None, note="", guards_fail=None):
    """人工批准后执行换货。**双通道去重**：先执行的真发货，另一通道只发说明文字。

    channel:
      session  —— 客服会话里推替代品商品卡 + 文字说明（真发货）
      complain —— 商城投诉线程里回复换货说明（投诉通道发不了商品卡，只能文字）
                  发送动作由调用方通过 reply_fn 注入（避免 kefu_action 反向依赖面板）

    mode（由 ai/afguard.check 判定，不是这里决定）:
      ship   —— 真发货 / 完整换货说明
      notice —— 该订单已在另一通道换过，本通道**只发说明性文字，绝不再发一次货**

    红线：闸门拦下即返回失败，绝不发送；发送失败不写台账（允许人工重试）；
    成功才写台账，台账是「同订单只换一次 / 同通道只发一次」的唯一依据。
    """
    ordersn = str(ordersn or "").strip()
    channel = str(channel or "session").strip()
    if channel not in ("session", "complain"):
        return False, "通道不合法：%s" % channel[:20]
    try:
        from ai import afguard as ag
    except Exception as e:
        return False, "换货闸门不可用：" + str(e)[:120]

    alt_name = str(alt_name or "").strip() or _goods_name(goods_id, keyword)
    alt = {"goods_id": str(goods_id or "").strip(), "name": alt_name[:70], "cost": alt_cost}
    g = {}
    try:
        g = ag.check(ordersn=ordersn, alt=alt, channel=channel, goods=goods,
                     guards_fail=guards_fail)
    except Exception as e:
        return False, "闸门判定异常，已中止：" + str(e)[:120]
    if not isinstance(g, dict) or g.get("block"):
        return False, str((g or {}).get("reason") or "闸门拦下，拒绝执行")[:200]

    mode = str(g.get("mode") or "ship")
    text = ag.swap_text(alt_name, ordersn, channel, mode, price)
    if note and channel == "complain" and mode == "ship":
        text = text + "\n" + str(note)[:300]

    before = _last_log_id()
    if channel == "session":
        uid = str(uid or "").strip()
        if not uid:
            return False, "缺少客户会话标识，已中止"
        if mode == "ship":
            try:
                from ai import datatools as dt
            except Exception as e:
                return False, "datatools 不可用：" + str(e)[:80]
            try:
                r = dt._push_goods({"uid": uid, "mid": ""}, goods_id=str(goods_id or ""),
                                   keyword=str(keyword or ""), note=text)
            except Exception as e:
                return False, "推送异常：" + str(e)[:120]
            r = r if isinstance(r, dict) else {}
            if not r.get("ok"):
                return False, "推送失败：" + str(r.get("note") or "")[:150]
            alt_name = str(r.get("商品") or alt_name)[:70]
            needles = [str(goods_id)] if str(goods_id or "").strip().isdigit() else None
        else:
            try:
                cfg = kw.load_cfg()
            except Exception as e:
                return False, "配置不可用：" + str(e)[:80]
            ok, detail = kw.ws_send(cfg, uid, text, 1)
            if not ok:
                return False, "说明消息发送失败（%s）" % str(detail)[:80]
            needles = [alt_name] if alt_name else None
        if not _verify_sent(uid, before, needles):
            return False, ("已返回成功，但回读 xinmeng_kefu_log 未找到该消息，"
                           "请人工到会话里核对（判定为失败，不写台账）")
        sent_via = "会话消息"
    else:
        if reply_fn is None:
            return False, "投诉通道缺少回复函数，已中止"
        try:
            ok, detail = reply_fn(text)
        except Exception as e:
            return False, "投诉回复异常：" + str(e)[:120]
        if not ok:
            return False, "投诉回复失败：" + str(detail)[:160]
        sent_via = "投诉回复"

    rec = None
    try:
        rec = ag.record(ordersn=ordersn, alt={"goods_id": str(goods_id or ""),
                                              "name": alt_name, "cost": alt_cost},
                        channel=channel, by=by, uid=uid, cid=cid, goods=goods,
                        order_id=int(((g.get("order") or {}).get("order_id") or 0)),
                        text=text, mode=mode)
    except Exception as e:
        # 货已经发出去了，台账写不进去也要把话说清楚，绝不静默
        return True, ("已通过%s发送，但写台账失败（%s）——去重可能失效，请人工留意别重复换"
                      % (sent_via, str(e)[:80]))
    log("swap_exec %s ch=%s mode=%s alt=%s by=%s" % (ordersn[:20], channel, mode,
                                                     alt_name[:24], by))
    audit({"op": "swap_exec", "ordersn": ordersn, "channel": channel, "mode": mode,
           "alt": alt_name, "uid": uid, "cid": cid, "by": by, "text": text[:300],
           "ledger_id": (rec or {}).get("id", "")})
    return True, {
        "ordersn": ordersn, "channel": channel, "mode": mode,
        "alt": alt_name, "ledger": (rec or {}).get("id", ""),
        "warns": list(g.get("warns") or []),
        "detail": ("已通过%s%s：%s" % (sent_via, "真发货" if mode == "ship" else "只发说明",
                                   alt_name[:30])),
        "text": text,
    }


def execute(item, override_text=None):
    """仅执行白名单动作。返回 (ok, detail)。"""
    t = item.get("type")
    if t == "send_msg":
        text = (override_text or (item.get("payload") or {}).get("text") or "").strip()
        if not text:
            return False, "消息内容为空，已中止"
        cfg = kw.load_cfg()
        ok, detail = kw.ws_send(cfg, item.get("uid"), text)
        return bool(ok), str(detail)[:200]
    if t == "manual":
        return True, "已确认，等待人工在后台处理（本执行器不写业务数据）"
    if t == "resend_card":
        return _exec_resend_card(item)
    if t == "swap_goods":
        return _exec_swap_goods(item)
    return False, "动作不在白名单内，拒绝执行：%s" % t


def confirm(aid, override_text=None, by="human"):
    it = get(aid)
    if not it:
        return False, "工单不存在：%s" % aid
    if it.get("status") != "pending":
        return False, "工单状态为 %s，不可重复处理" % it.get("status")
    # 执行器内部任何异常都不许冒泡到面板 API（否则点一下确认就是 500），
    # 一律标记 failed 并留痕，由人工接手。
    try:
        ok, detail = execute(it, override_text)
    except Exception as e:
        ok, detail = False, "执行器内部异常，已中止并标记失败：" + str(e)[:120]
        log("confirm %s -> EXCEPTION %s" % (aid, str(e)[:150]))
    st = "executed" if ok else "failed"
    _update(aid, status=st, decided_at=kw.now_str(), decided_by=by,
            executed_at=kw.now_str() if ok else "", result=str(detail)[:300])
    log("confirm %s -> %s | %s" % (aid, st, str(detail)[:120]))
    audit({"op": "confirm", "id": aid, "status": st, "detail": str(detail)[:300],
           "override_text": (override_text or "")[:500], "by": by})
    return ok, detail


def reject(aid, by="human", note=None):
    """驳回。note=人工填的驳回原因（如「已人工处理完」「系统误判」），留痕用。"""
    it = get(aid)
    if not it:
        return False, "工单不存在：%s" % aid
    if it.get("status") != "pending":
        return False, "工单状态为 %s，不可重复处理" % it.get("status")
    fields = {"status": "rejected", "decided_at": kw.now_str(), "decided_by": by}
    if note is not None:
        fields["note"] = str(note)[:200]
    _update(aid, **fields)
    log("reject %s note=%s" % (aid, str(note or "")[:60]))
    audit({"op": "reject", "id": aid, "by": by, "note": str(note or "")[:200]})
    return True, "已驳回"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--confirm")
    ap.add_argument("--reject")
    ap.add_argument("--text", default=None, help="确认时改写 send_msg 的正文")
    a = ap.parse_args()
    if a.list:
        for it in recent(30):
            print("%s [%s] uid=%s type=%s %s | %s" % (
                it["id"], it["status"], it["uid"], it["type"], it["at"], it["summary"][:60]))
        if not recent(1):
            print("(队列为空)")
        return
    if a.confirm:
        ok, detail = confirm(a.confirm, override_text=a.text)
        print(("OK " if ok else "FAIL ") + str(detail))
        return
    if a.reject:
        ok, detail = reject(a.reject)
        print(("OK " if ok else "FAIL ") + str(detail))
        return
    ap.print_help()


if __name__ == "__main__":
    main()
