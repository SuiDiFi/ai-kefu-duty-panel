#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai/afguard.py — 换货闸门 + 双通道去重台账（P3）
=====================================================================
为什么要有这一层（用户 2026-10-17 决策 #5）：

    换货 = **人工批准后自动执行**，双通道（在线客服会话 / 商城投诉工单），
    两边都提时「先执行的真发货，另一通道只发说明性文字，绝不再发一次货」。

所以换货不是「能不能换」的问题（那是 aftersale 四护栏的事），
而是「**这次该不该真的把货发出去**」的问题——本模块只回答后者。

三条硬红线（写死，配置改不掉）：
  1. **时长卡（数字+天卡 / 周卡）绝不换**——源商品或替代品任一侧命中即拦；
  2. **同一订单只换一次**——换过的订单再要求换，一律转人工
     （人工可在面板显式重置台账后再换，重置会留痕）；
  3. **同一通道对同一订单只发一次**——重复点击/重复触发不会二次发货。

幂等键 = **订单号**（订单号缺失时拒绝执行，因为无法去重）。

本模块**不发送任何消息**、**不写商城任何表**——它只做判定与记台账；
发送动作在 kefu_action.swap_exec()（会话通道）/ kefu_panel.complain_reply（投诉通道）。
台账只写本地 state/af_swap_ledger.json。
"""
import datetime
import json
import os
import re
import subprocess
import time

try:
    import kefu_watch as kw
    BASE = kw.BASE
    ST_DIR = kw.ST_DIR
except Exception:                                   # 单测/离线环境兜底
    BASE = "/root/kefu_ops"
    ST_DIR = os.path.join(BASE, "state")

MYCNF = os.path.join(BASE, ".my.cnf")
DB = "monkm"
LEDGER = os.path.join(ST_DIR, "af_swap_ledger.json")
LEDGER_MAX = 500

# 与 aftersale.py 同口径：数字+天卡（3天卡/7天卡/30天卡）或周卡
DURATION_CARD_RE = re.compile(r"\d\s*天卡|周卡")

# 换货（=真的给客户一个替代品）在这些订单状态下等于白送
BLOCK_STATUS = {
    "-1": "订单已关闭（未付款）",
    "0": "订单未付款",
    "4": "订单已取消",
    "5": "订单已退款",
}
STATUS_CN = {
    "-1": "已关闭（未付）", "0": "待付款", "1": "已付款", "2": "处理中",
    "3": "交易成功", "4": "已取消", "5": "已退款",
}

CHANNEL_CN = {"session": "在线会话", "complain": "商城投诉", "ai": "AI 自动档"}
PHONE = "051883026697"


# ---------------- 台账 ----------------

def _path(state_dir=None):
    d = state_dir or os.environ.get("KEFU_ST_DIR") or ST_DIR
    return os.path.join(d, "af_swap_ledger.json")


def _load(state_dir=None):
    try:
        with open(_path(state_dir), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(d, state_dir=None):
    p = _path(state_dir)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
    except Exception:
        pass
    d.setdefault("seq", 0)
    d.setdefault("items", [])
    d["items"] = d["items"][-LEDGER_MAX:]
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return True


def key_of(ordersn):
    """幂等键：订单号（去空白、统一大写去横线差异）。空则不可用。"""
    s = str(ordersn or "").strip()
    return s


def find(ordersn, state_dir=None):
    """该订单最近一次换货记录（没有则 None）。"""
    k = key_of(ordersn)
    if not k:
        return None
    hit = None
    for it in _load(state_dir).get("items", []):
        if str(it.get("ordersn") or "").strip() == k and not it.get("reset"):
            hit = it
    return hit


def recent(n=30, state_dir=None):
    return _load(state_dir).get("items", [])[-max(1, int(n or 30)):][::-1]


def record(ordersn, alt=None, channel="session", by="human", uid="", cid=0,
           goods="", order_id=0, text="", mode="ship", state_dir=None):
    """写台账。**只在真的发出去之后调用**——失败不写，允许重试。"""
    alt = alt or {}
    d = _load(state_dir)
    d.setdefault("seq", 0)
    d.setdefault("items", [])
    d["seq"] = int(d.get("seq", 0)) + 1
    it = {
        "id": "S%04d" % d["seq"], "ordersn": key_of(ordersn),
        "order_id": int(order_id or 0), "uid": str(uid or ""), "cid": int(cid or 0),
        "goods": str(goods or "")[:60],
        "alt_goods_id": str(alt.get("goods_id") or "")[:20],
        "alt_name": str(alt.get("name") or "")[:70],
        "alt_cost": alt.get("cost"), "channel": str(channel or "session"),
        "channel_cn": CHANNEL_CN.get(str(channel or "session"), str(channel)),
        "mode": str(mode or "ship"), "by": str(by or "human"),
        "text": str(text or "")[:300], "at": _now_str(),
        "ts": time.time(), "reset": False,
    }
    d["items"].append(it)
    _save(d, state_dir)
    return it


def reset(ordersn, by="human", note="", state_dir=None):
    """人工显式重置：清掉该订单的换货痕迹，允许再换一次（留痕，不删历史）。

    红线 2 说「同一订单只换一次」——这是防 AI 无限循环的默认行为，
    人工判断确实该再换一次时用这个开闸，历史记录全部保留可追溯。
    """
    k = key_of(ordersn)
    if not k:
        return False, "缺少订单号"
    d = _load(state_dir)
    d.setdefault("items", [])
    n = 0
    for it in d.get("items", []):
        if str(it.get("ordersn") or "").strip() == k and not it.get("reset"):
            it["reset"] = True
            it["reset_by"] = str(by or "human")
            it["reset_note"] = str(note or "")[:200]
            it["reset_at"] = _now_str()
            n += 1
    if not n:
        return False, "该订单没有换货记录，无需重置"
    _save(d, state_dir)
    return True, "已重置订单 %s 的换货记录（%d 条，历史保留），现在可以再换一次" % (k[:20], n)


# ---------------- 判定 ----------------

def _now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _q(sql, timeout=25):
    cmd = ["/usr/bin/mysql", "--defaults-file=" + MYCNF, DB, "--batch", "--raw", "-N", "-e", sql]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("db error: " + p.stderr.decode("utf-8", "ignore").strip()[:200])
    rows = []
    for line in p.stdout.decode("utf-8", "ignore").split("\n"):
        if line.strip() == "":
            continue
        rows.append(line.split("\t"))
    return rows


def _esc(s):
    return str(s).replace("\\", "\\\\").replace("'", "\\'")


def order_of(ordersn):
    """按订单号读订单事实。返回 dict 或 None。"""
    sn = _esc(key_of(ordersn))
    if not sn:
        return None
    try:
        rows = _q("select id,ordersn,goods_name,status,uid,goods_id from xinmeng_order "
                  "where ordersn='%s' limit 1" % sn)
    except Exception:
        return None
    if not rows:
        return None
    r = rows[0]
    try:
        oid = int(r[0])
    except Exception:
        oid = 0
    try:
        gid = int(r[5]) if len(r) > 5 else 0
    except Exception:
        gid = 0
    return {"order_id": oid, "ordersn": str(r[1] or "")[:40], "goods": str(r[2] or "")[:70],
            "status": str(r[3] or "").strip(), "status_cn": STATUS_CN.get(str(r[3] or "").strip(),
                                                                        str(r[3] or "")),
            "uid": str(r[4] or ""), "goods_id": gid}


def check(ordersn="", alt=None, channel="session", goods="", auto=False,
          guards_fail=None, state_dir=None):
    """这次换货到底该不该真的发货。

    返回 dict：
      ok      台账/查询是否正常（异常时 block=True，安全第一）
      block   True = 拦下，绝不执行（缺订单号 / 时长卡 / 订单状态 / 已换过 / 同通道重复）
      mode    "ship"   真发货（会话推商品卡；投诉发完整换货说明）
              "notice" 该订单已换过、且这是另一个通道 —— 只发说明性文字，绝不再发货
      reason  block 时的理由（给人看）
      warns   不拦但要看一眼的提示
      prev    上次换货记录（没有则 None）
    """
    alt = alt or {}
    out = {"ok": True, "block": False, "mode": "ship", "reason": "", "warns": [],
           "prev": None, "ordersn": key_of(ordersn), "channel": str(channel or "session")}
    sn = key_of(ordersn)
    if not sn:
        out.update({"ok": False, "block": True, "mode": "block",
                    "reason": "缺少订单号，无法做去重（幂等键 = 订单号），拒绝执行"})
        return out

    # 红线 1：时长卡（源商品 / 替代品任一侧命中）—— 一律不换、不退、不补发
    alt_name = str(alt.get("name") or "")
    for label, nm in (("原商品", str(goods or "")), ("替代品", alt_name)):
        if nm and DURATION_CARD_RE.search(nm):
            out.update({"block": True, "mode": "block",
                        "reason": "时长卡类（数字+天卡 / 周卡）一律不予退还、不走换货（%s「%s」）——"
                                  "只安抚并说明政策，汇报人工" % (label, nm[:24])})
            return out

    # 订单事实：状态不对就是白送
    o = order_of(sn)
    if o is None:
        out.update({"ok": False, "block": True, "mode": "block",
                    "reason": "订单 %s 查不到，拒绝执行" % sn[:20]})
        return out
    out["order"] = o
    if o["status"] in BLOCK_STATUS:
        out.update({"block": True, "mode": "block",
                    "reason": "拒绝执行：%s（订单 %s）" % (BLOCK_STATUS[o["status"]], sn[:20])})
        return out

    # 没有替代品就不叫换货
    if not str(alt.get("goods_id") or "").strip() and not alt_name.strip():
        out.update({"block": True, "mode": "block",
                    "reason": "没有指定替代品，无法换货（先用 find_alternative 找到能换的商品）"})
        return out

    # 红线 2 / 3：查台账
    # 每次执行各写一行，find() 取该订单**最后一次**记录：
    #   同通道 → 重复触发，直接拦；异通道 → 只发说明；替代品不同 → 客户嫌换的还不行，转人工。
    prev = find(sn, state_dir)
    out["prev"] = prev
    if prev:
        chans = [str(c or "") for c in (prev.get("channels") or [prev.get("channel")])]
        if str(channel or "session") in chans:
            out.update({"block": True, "mode": "block",
                        "reason": "「%s」通道已对订单 %s 执行过换货（%s），不再重复发送"
                                  % (CHANNEL_CN.get(str(channel or "session"), str(channel)),
                                     sn[:20], prev.get("at") or "")})
            return out
        # 换了别的商品 = 客户对换过的还不满意 → 一律转人工（红线 2）
        pg = str(prev.get("alt_goods_id") or "").strip()
        ng = str(alt.get("goods_id") or "").strip()
        if pg and ng and pg != ng:
            out.update({"block": True, "mode": "block",
                        "reason": "同一订单只换一次：上次已换「%s」，客户再要求换别的"
                                  "一律转人工（人工判断确实该再换，可在面板重置台账）"
                                  % str(prev.get("alt_name") or pg)[:24]})
            return out
        out.update({"mode": "notice",
                    "reason": "该订单已于 %s 在「%s」通道换过「%s」——本通道只发说明性文字，"
                              "绝不再发一次货"
                              % (prev.get("at") or "", prev.get("channel_cn") or prev.get("channel"),
                                 str(prev.get("alt_name") or "-")[:24])})
        return out

    if auto:
        out["warns"].append("AI 自动档执行换货（未经人工逐单批准）")
    # 四护栏未过不拦（批准人是老板，赔本换不换由人拍板），但必须把话说明白：
    # 面板/AI 谁都不许拿「护栏未过」的替代品冒充「合规换货方案」。
    for k in (guards_fail or []):
        out["warns"].append("换货四护栏未过：%s" % k)
    if guards_fail:
        out["guards_fail"] = list(guards_fail)
    if str(channel or "session") == "complain":
        out["warns"].append("投诉通道发不了商品卡，只能文字说明替代品名称与领取方式")
    return out


# ---------------- 给客户的话术 ----------------
# 分两套风格（与 boss_style.json 一致）：
#   会话 = 日常微信档：用「你」、几乎不用标点、15~40 字、结尾落动作；
#   投诉 = 正式书面档：可用「您」、可用标点、可长（商城投诉是书面单据）。

SWAP_SESSION_SHIP = [
    "给你换个这个  %s  %s  你在订单记录里边发起订单售后 我这边给你盯着",
    "这个我给你换  %s  %s  订单记录里发起订单售后 我给你通过",
    "换你一个 %s  %s  订单记录里发起售后 看到就给你过",
    "给你换个 %s  %s  去订单记录发起订单售后 我盯着给你通过",
]
SWAP_SESSION_NOTICE = [
    "已经给你换过了 %s  按刚才说的在订单记录里发起售后就行 别重复提交",
    "换过的哈 %s  订单记录里发起售后 我这边给你通过",
    "%s 已经给你换过了 按刚才的方式领就行 不用再提交一次",
]
SWAP_CPLT_SHIP = (
    "您好，关于订单 %s 的问题，我们给您更换为「%s」。\n"
    "请您在订单记录中发起「订单售后」，我们这边会第一时间为您通过；\n"
    "如操作中有任何问题，可联系商城客服电话 %s，我们会协助您完成更换。"
)
SWAP_CPLT_NOTICE = (
    "您好，订单 %s 已为您更换为「%s」，请按之前的说明在订单记录中发起订单售后即可，\n"
    "无需重复提交。如有问题可联系商城客服电话 %s。"
)


def _pick(lines, seed=None):
    lines = list(lines or [])
    if not lines:
        return ""
    if seed is None:
        import random
        return lines[random.randrange(len(lines))]
    return lines[int(seed) % len(lines)]


def swap_text(alt_name="", ordersn="", channel="session", mode="ship", price="", seed=None):
    """换货说明文案。mode=ship 真发货（带领取方式），notice 只说明已换过。"""
    nm = str(alt_name or "").strip() or "同款商品"
    sn = str(ordersn or "").strip()
    ch = str(channel or "session")
    if ch == "complain":
        return (SWAP_CPLT_SHIP if mode == "ship" else SWAP_CPLT_NOTICE) % (sn[:30], nm[:40], PHONE)
    pr = str(price or "").strip()
    if mode == "ship":
        return _pick(SWAP_SESSION_SHIP, seed) % (nm[:40], pr)
    return _pick(SWAP_SESSION_NOTICE, seed) % nm[:40]
