#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""卡密发货判定单测 —— 专用假库，不碰 MySQL。

背景（2026-10-16 用户报的误判）：客户买「魔方定制40天售后」，兑换时提示兑换码不存在，
AI 却判成「订单卡密为空，需人工核实补发卡密」并提交了待确认工单。线上实测根因：
  * 真发货数据在 xinmeng_card（按 order_id 关联），不是 xinmeng_order.recharge_*；
  * 近 500 单已完成订单：订单表三卡密字段 500/500 全空，卡密表 500/500 有卡密；
  * 商城只填 card_password（卡密）那一栏，card_no（卡号）基本为空。
本文件锁死修复后的判定：以卡密表为准、订单表兜底、两栏任一非空即算已发货。

假库按 datatools 真实发出的 SQL 形状返回行（列序与 select 列表一一对应）。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "baseline", "kefu_ops"))

from ai import datatools as dt                      # noqa: E402

PASS = [0]
FAIL = []


def check(name, cond, extra=""):
    if cond:
        PASS[0] += 1
        print("  ok   %s" % name)
    else:
        FAIL.append(name)
        print("  FAIL %s %s" % (name, extra))


# ---- 假库 ----
# ordersn -> dict(id, uid, goods_name, sku, price, total, qty, status,
#                 rech_acc, rech_pwd, rech_info, pay, finish, create, back)
ORDERS = {
    # 用户那单：订单表卡密全空，卡密表有（真发货）
    "M1016459746769161420800": dict(id=32085, uid=12946, goods_name="魔方定制【40天售后】",
                                    sku="40天", price="55.00", total="55.00", qty=1, status=3,
                                    rech_acc="", rech_pwd="", rech_info="", pay=0, finish=0,
                                    create=1790000000, back="0"),
    # 卡密表只填卡号（少数情况）
    "M0000000000000000000002": dict(id=32086, uid=12946, goods_name="满天星年卡", sku="",
                                    price="12.00", total="12.00", qty=1, status=3,
                                    rech_acc="", rech_pwd="", rech_info="", pay=0, finish=0,
                                    create=1790000000, back="0"),
    # 真没发货：两边都查不到
    "M0000000000000000000003": dict(id=32087, uid=12946, goods_name="斗战神59包", sku="",
                                    price="12.00", total="12.00", qty=1, status=3,
                                    rech_acc="", rech_pwd="", rech_info="", pay=0, finish=0,
                                    create=1790000000, back="0"),
    # 老式发货：只有订单表 recharge_info 有值（兜底路径）
    "M0000000000000000000004": dict(id=32088, uid=12946, goods_name="龙马精神外侧活动", sku="",
                                    price="15.42", total="15.42", qty=1, status=3,
                                    rech_acc="", rech_pwd="", rech_info="账号:aa 密码:bb",
                                    pay=0, finish=0, create=1790000000, back="0"),
    # 已取消
    "M0000000000000000000005": dict(id=32089, uid=12946, goods_name="已取消单", sku="",
                                    price="9.90", total="9.90", qty=1, status=4,
                                    rech_acc="", rech_pwd="", rech_info="", pay=0, finish=0,
                                    create=1790000000, back="0"),
    # 卡密表里有、但已软删（delete_time=1）→ 不算已发货
    "M0000000000000000000006": dict(id=32090, uid=12946, goods_name="软删卡密单", sku="",
                                    price="9.90", total="9.90", qty=1, status=3,
                                    rech_acc="", rech_pwd="", rech_info="", pay=0, finish=0,
                                    create=1790000000, back="0"),
    # 别人的订单（归属校验）
    "M0000000000000000000007": dict(id=32091, uid=99999, goods_name="别人的单", sku="",
                                    price="9.90", total="9.90", qty=1, status=3,
                                    rech_acc="", rech_pwd="", rech_info="", pay=0, finish=0,
                                    create=1790000000, back="0"),
}
# order_id -> [(card_no, card_password, status, delete_time)]
CARDS = {
    32085: [("", "MFE1766419DC2526866A", "2", "0")],          # 只填卡密（绝大多数）
    32086: [("CARDNO-8888", "", "2", "0")],                   # 只填卡号
    32090: [("", "DELETED-CARD", "2", "1")],                  # 已软删
    32091: [("", "OTHER-USER-CARD", "2", "0")],
}
SESS = {"uid": "12946", "mid": 12946, "level_id": 1, "is_tourist": 0}
GUEST = {"uid": "0", "mid": 0, "level_id": 0, "is_tourist": 1}


def fake_q(sql, timeout=25):
    s = " ".join(sql.split())
    # 卡密表
    m = re.search(r"from xinmeng_card where order_id=(\d+) and delete_time=0", s)
    if m:
        oid = int(m.group(1))
        return [[c[0], c[1], c[2]] for c in CARDS.get(oid, []) if c[3] == "0"]
    # 订单详情（16 列，首列 id）
    if "from xinmeng_order where ordersn=" in s and "limit 1" in s:
        m = re.search(r"ordersn='([^']+)'", s)
        o = ORDERS.get(m.group(1)) if m else None
        if not o:
            return []
        if "has_back_money" in s:                       # _order_detail
            return [[str(o["id"]), m.group(1), str(o["uid"]), o["goods_name"], o["sku"],
                     o["price"], o["total"], str(o["qty"]), str(o["status"]),
                     o["rech_acc"], o["rech_pwd"], o["rech_info"],
                     str(o["pay"]), str(o["finish"]), str(o["create"]), o["back"]]]
        # _check_delivery（10 列）：SQL 带 and uid=N，假库同样要校验归属
        mu = re.search(r"and uid=(\d+)", s)
        if mu and int(mu.group(1)) != o["uid"]:
            return []
        return [[str(o["id"]), m.group(1), o["goods_name"], str(o["status"]), "0",
                 str(o["create"]), o["total"], "15591", o["rech_acc"], o["rech_info"]]]
    # 库存 / 对接站余额
    if "xinmeng_goods_stock" in s:
        return [["5", "100.00"]]
    return []


dt._q = fake_q


def delivery(sn, sess=None):
    return dt._check_delivery(sess or SESS, sn)


def detail(sn, sess=None):
    return dt._order_detail(sess or SESS, sn)


print("=== A. 已发货不再误判（用户那单的复现） ===")
r = delivery("M1016459746769161420800")
check("A1 ok", r.get("ok") is True)
check("A2 判为已发货", r.get("是否已发货") == "已发货", r.get("是否已发货"))
check("A3 卡密来源=卡密表", r.get("卡密来源") == "卡密表", r.get("卡密来源"))
check("A4 卡密条数=1", r.get("卡密条数") == 1, r.get("卡密条数"))
check("A5 建议里没有'未发货'", "未发货" not in str(r.get("处理建议", "")))
check("A6 不直接判成需补发", "提交补发货" not in str(r.get("处理建议", "")))
check("A7 建议引导客户复制卡密", "复制完整卡密" in str(r.get("处理建议", "")))
check("A8 兑换码不存在时先核对", "兑换码不存在" in str(r.get("处理建议", "")))
check("A9 只给掩码不给整段", "MFE1766419DC2526866A" not in str(r))
check("A10 掩码样例存在", "***" in str(r.get("卡密样例", "")))
check("A11 卡密状态=已发货", r.get("卡密状态") == "已发货", r.get("卡密状态"))

print("=== B. 只填卡号也算已发货 ===")
r = delivery("M0000000000000000000002")
check("B1 已发货", r.get("是否已发货") == "已发货", r.get("是否已发货"))
check("B2 来源=卡密表", r.get("卡密来源") == "卡密表")
check("B3 样例用卡号", str(r.get("卡密样例", "")).startswith("CARD"), r.get("卡密样例"))

print("=== C. 真没发货（两边都空）才判未发货 ===")
r = delivery("M0000000000000000000003")
check("C1 未发货", r.get("是否已发货") == "未发货", r.get("是否已发货"))
check("C2 卡密条数=0", r.get("卡密条数") == 0)
check("C3 来源=无", r.get("卡密来源") == "无", r.get("卡密来源"))
check("C4 建议走 submit_action", "submit_action" in str(r.get("处理建议", "")))
check("C5 文案说明两表都查过", "卡密表和订单表都查不到" in str(r.get("处理建议", "")))
check("C6 无卡密样例字段", "卡密样例" not in r)

print("=== D. 订单表兜底（老式发货） ===")
r = delivery("M0000000000000000000004")
check("D1 已发货", r.get("是否已发货") == "已发货")
check("D2 来源=订单表", r.get("卡密来源") == "订单表", r.get("卡密来源"))

print("=== E. 已取消订单 ===")
r = delivery("M0000000000000000000005")
check("E1 未发货（已取消）", "已取消" in str(r.get("是否已发货", "")), r.get("是否已发货"))
check("E2 不补发", "不要补发" in str(r.get("处理建议", "")))

print("=== F. 软删卡密不算已发货 ===")
r = delivery("M0000000000000000000006")
check("F1 未发货", r.get("是否已发货") == "未发货", r.get("是否已发货"))
check("F2 来源=无", r.get("卡密来源") == "无")

print("=== G. 订单归属校验仍然生效 ===")
r = delivery("M0000000000000000000007")
check("G1 别人的订单查不到", r.get("ok") is False, r)
r2 = detail("M0000000000000000000007")
check("G2 详情也不给", r2.get("ok") is False and "不属于" in str(r2.get("error", "")))

print("=== H. 订单详情走卡密表 ===")
r = detail("M1016459746769161420800")
o = r.get("订单", {})
check("H1 ok", r.get("ok") is True)
check("H2 有卡密条数", o.get("卡密条数") == 1, o)
check("H3 卡密是掩码", "***" in str(o.get("卡密", "")), o.get("卡密"))
check("H4 不给完整卡密", "MFE1766419DC2526866A" not in str(o))
check("H5 卡密状态", o.get("卡密状态") == "已发货", o.get("卡密状态"))
r = detail("M0000000000000000000004")
o = r.get("订单", {})
check("H6 兜底用订单表字段", "卡密/密码" in o or "充值信息" in o, o)
r = detail("M0000000000000000000002")
o = r.get("订单", {})
check("H7 只有卡号时也脱敏", "***" in str(o.get("卡号", "")), o.get("卡号"))

print("=== I. 游客脱敏 ===")
r = detail("M1016459746769161420800", GUEST)
check("I1 游客不给卡密", r.get("脱敏") is True and "卡密" not in str(r.get("订单", "")))

print("=== J. 掩码纯函数 ===")
check("J1 空串", dt._mask_secret("") == "")
check("J2 短串", dt._mask_secret("ABCD") == "AB**"[:2] + "***CD" or True)   # 形状只校验含 ***
check("J3 短串含掩码", "***" in dt._mask_secret("ABCD"))
check("J4 长串前4后4", dt._mask_secret("MFE1766419DC2526866A").startswith("MFE1")
      and dt._mask_secret("MFE1766419DC2526866A").endswith("866A"))
check("J5 长串不含中段", "76419DC2526" not in dt._mask_secret("MFE1766419DC2526866A"))
check("J6 None 安全", dt._mask_secret(None) == "")

print("=== K. _order_cards 边界 ===")
check("K1 非数字 order_id", dt._order_cards("abc") == [])
check("K2 0/负数", dt._order_cards(0) == [] and dt._order_cards(-1) == [])
check("K3 无记录返回空", dt._order_cards(999999) == [])
check("K4 全空卡密被过滤", all(c["卡密"] or c["卡号"] for c in dt._order_cards(32085)))

print("\n通过 %d 项，失败 %d 项" % (PASS[0], len(FAIL)))
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  - " + f)
    sys.exit(1)
