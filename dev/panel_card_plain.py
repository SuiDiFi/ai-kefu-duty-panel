# -*- coding: utf-8 -*-
"""卡密明文解密（2026-11-24）—— 商城 ENC1 加密的统一解包口。

背景：商城 2026-11-23 起启用卡密加密（card_crypto.enc_ver=v1），
      xinmeng_card.card_password 变成 ENC1:v1:… 密文；商城前台/工单接口
      给回的**也是密文**（此前误以为 /airuan/order/info 返回明文，实测是密文）。
      明文密钥只在商城服务端（app\\common\\service\\CardCrypto），本机解不了
      → 借**同机只读解密器** card_plain.php 换明文
      （值守台与商城同机：103.236.91.5，/root/kefu_ops 与 /www/wwwroot/gl.monkm.cn）。

只读：不写库、不改订单/投诉状态；解不开就原样返回密文，由调用方决定怎么标注。
用法：
    import panel_card_plain as PCP
    PCP.reveal_order_codes(32625)          # -> [{"card_id":..,"plain":".."}]
    PCP.reveal_batch([32625, 32626])       # -> {32625: [...], ...}
    PCP.reveal_rows(rows, order_id)        # rows 里的 ENC1 密文换明文
"""
import json
import os
import subprocess

BASE = os.path.dirname(os.path.abspath(__file__))
PHP = os.path.join(BASE, "card_plain.php")
if not os.path.isfile(PHP):
    PHP = os.path.join(os.path.dirname(BASE), "card_plain.php")

_CACHE = {}


def reveal_batch(order_ids):
    """批量解密 -> {order_id: [{"card_id":..,"plain":".."}]}（只读，失败空列表）"""
    ids = []
    for x in order_ids or []:
        try:
            i = int(x)
        except Exception:
            continue
        if i > 0 and i not in ids:
            ids.append(i)
    if not ids:
        return {}
    miss = [i for i in ids if i not in _CACHE]
    if miss:
        got = {}
        try:
            p = subprocess.run(["/usr/bin/php", PHP,
                                ",".join(str(i) for i in miss)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=120)
            raw = (p.stdout or b"").decode("utf-8", "ignore").strip()
            data = json.loads(raw) if raw else {}
            got = data.get("items") or {}
        except Exception:
            got = {}
        for i in miss:
            _CACHE[i] = list(got.get(str(i)) or got.get(i) or [])
    return {i: _CACHE.get(i, []) for i in ids}


def reveal_order_codes(order_id):
    """单订单的明文卡密列表 [{"card_id":..,"plain":".."}]"""
    try:
        oid = int(order_id)
    except Exception:
        return []
    if oid <= 0:
        return []
    return reveal_batch([oid]).get(oid) or []


def reveal_rows(rows, order_id=None):
    """把 rows 里的 ENC1 密文换成明文。

    rows 元素为 2 元 (card_id, pw) 或 3 元 (card_id, card_no, pw)，
    最后一列是 card_password。返回同结构的新列表（解不开的原样保留）。
    """
    out = list(rows or [])
    need = False
    for r in out:
        try:
            if str(r[-1] or "").startswith("ENC1:"):
                need = True
                break
        except Exception:
            continue
    if not need or not order_id:
        return out
    plains = reveal_order_codes(order_id)
    if not plains:
        return out
    by_id = {}
    for c in plains:
        try:
            by_id[int(c.get("card_id"))] = str(c.get("plain") or "")
        except Exception:
            continue
    fixed = []
    for r in out:
        try:
            pw = str(r[-1] or "")
        except Exception:
            fixed.append(r)
            continue
        if pw.startswith("ENC1:"):
            p = by_id.get(int(r[0])) or ""
            if p:
                r = (tuple(r[:-1]) + (p,)) if isinstance(r, tuple) else (list(r[:-1]) + [p])
        fixed.append(r)
    return fixed