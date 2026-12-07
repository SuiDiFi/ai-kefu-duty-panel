# -*- coding: utf-8 -*-
"""售后处理规则系统（2026-10-25 按老板规则实现）

老板给定的规则（逐条落地，不自作主张）：

一、可退判定 = 综合五个维度
    D1 商品本身性质          —— 活动款/秒杀/特价/时长卡等属"性质上不可退"
    D2 订单时效              —— 超出该商品售后时效即不可退
    D3 价格合理性            —— 毛利空间：溢价充足可退；薄利/异常单谨慎
    D4 是否存在可行解决方案  —— 能补链接/能引导使用 = 优先解决，不退款
    D5 故障类型分流          —— **链接类 与 使用类 必须分开判定**：
         · 链接类（暂无下载链接 / 网址无法打开）→ 找上家补链接
         · 使用类（用户不会使用）      → 引导教程
         · 确实无法使用（装了打不开/版本不对/被封）→ 换货或退款

二、上家对接：主要上家 = **翠花姐姐**（docking_id=6），沟通渠道 = **微信**

三、提交流程：先记录「商品名 + 卡密」，再由**人工**复制发上家微信。
    信息采集沿用商城后台投诉管理模块的口径（投诉表 goods_name + 订单发货信息），
    本模块负责把它们整合成一段**可直接复制**的文本，不代替人发消息。

四、到账核对：**只看订单状态**。上游退款后我方商城自动同步，
    实测「退款流水时间 ≈ 订单 update_time」且 **status=5**（9/10 精确匹配，
    差值 0~1 秒），所以 status=5 判定为"已退款已同步"。

五、补偿额度：**不启用**（本模块不含任何补偿/加款逻辑）

## 安全边界
· 纯只读：不改订单、不改投诉、不退款、不加款
· 不自动对外发消息（微信提交永远由人来做）
"""

import re
import time

# ---------------- 故障类型（老板要求区分）----------------
F_LINK = "链接类"            # 暂无下载链接 / 网址无法打开
F_USAGE = "使用类"           # 用户不会使用
F_BROKEN = "确实无法使用"     # 装了打不开 / 版本不对 / 被封
F_UNKNOWN = "未识别"

# 链接类关键词（注意：先判链接类，再判使用类，最后判"确实无法使用"）
KW_LINK = ("下载链接", "暂无下载", "链接打不开", "网址打不开", "打不开链接",
           "链接失效", "网址失效", "404", "地址打不开", "链接进不去",
           "没有链接", "链接没了", "补链接", "发链接")
# 使用类关键词（"不会用"这类是人的问题，不是商品问题）
KW_USAGE = ("不会用", "不会使用", "怎么用", "怎么弄", "怎么安装", "如何安装",
            "如何使用", "教程", "步骤", "不会弄", "教一下", "怎么操作",
            "不会下载", "怎么下载")
# 确实无法使用（商品/软件本身的问题）
KW_BROKEN = ("用不了", "无法使用", "不能用", "打不开", "闪退", "装不上",
             "安装失败", "链接打不开也是", "版本不对", "更新失败", "被封",
             "封禁", "无法登录", "登不上", "登录不了", "失效了", "无效")

# 商品性质上不可退（与 ai/aftersale.py 的 NO_REFUND_NAME_PATTERNS 保持一致）
NO_REFUND_NAMES = ("不可退", "秒杀", "活动款", "活动", "特价", "周卡", "天卡")
DURATION_CARD_RE = re.compile(r"\d\s*天卡|周卡|日卡")

# 默认售后时效（小时）——政策表没配时的兜底，老板可改
DEFAULT_WINDOW_H = 120.0

# 判定结果
OK, WARN, BLOCK, NA = "通过", "风险", "否决", "不适用"

# 上家
SUPPLIER_MAIN = "翠花姐姐"
SUPPLIER_MAIN_DOCKING = "6"
SUPPLIER_CHANNEL = "微信"
DOCKING_NAMES = {"3": "商战", "4": "将军封面", "6": "翠花姐姐",
                 "7": "企店", "8": "蜜蜂汇云"}

# 订单状态：实测 status=5 = 上游退款已同步
ORDER_REFUNDED = "5"


def fault_type(text, ctype_id=0):
    """判故障类型。ctype_id 来自投诉类型（77 软件无法使用 / 78 链接无法下载）。

    优先级：链接类 → 使用类 → 确实无法使用 → 未识别。
    为什么先判链接类：客户说"打不开"时，是"链接失效"还是"软件崩了"，
    处理路径完全不同（补链接 vs 换货/退款），不能混。
    """
    t = str(text or "")
    low = t.lower()
    try:
        cid = int(ctype_id or 0)
    except Exception:
        cid = 0
    # 投诉类型是最强信号
    if cid == 78:
        return F_LINK, ["投诉类型：地址链接无法下载"]
    if cid == 77:
        return F_BROKEN, ["投诉类型：软件无法使用"]
    hit = [w for w in KW_LINK if w in low]
    if hit:
        return F_LINK, hit[:4]
    hit = [w for w in KW_USAGE if w in low]
    if hit:
        return F_USAGE, hit[:4]
    hit = [w for w in KW_BROKEN if w in t]
    if hit:
        return F_BROKEN, hit[:4]
    return F_UNKNOWN, []


def _dim(name, verdict, note):
    return {"维度": name, "判定": verdict, "说明": note}


def judge(order, text, ctype_id=0, policy=None, goods_cost=None, now=None):
    """五维判定，返回结构化结论。

    order: dict(order) 至少含 goods_name/total_price/pay_time/status/docking_id/
           docking_info/recharge_info
    policy: {refundable, window_hours, name} 或 None（商品级政策，没有就兜底）
    goods_cost: 成本（元），拿不到就 None
    """
    now = now or time.time()
    o = order or {}
    gname = str(o.get("goods_name") or "")
    price = float(o.get("total_price") or 0)
    pay = int(o.get("pay_time") or 0)
    elapsed_h = (now - pay) / 3600.0 if pay else None
    ft, ft_hit = fault_type(text, ctype_id)
    dims = []

    # ===== D1 商品本身性质 =====
    d1 = OK
    d1_note = "商品性质未限制"
    for w in NO_REFUND_NAMES:
        if w in gname:
            d1, d1_note = BLOCK, "商品名含「%s」→ 性质上不可退" % w
            break
    if d1 == OK:
        m = DURATION_CARD_RE.search(gname)
        if m:
            d1, d1_note = BLOCK, "时长卡（%s）→ 性质上不可退" % m.group(0)
    if d1 == OK and policy and not policy.get("refundable", True):
        d1, d1_note = BLOCK, "售后政策标记不可退（%s）" % (policy.get("name") or "")
    dims.append(_dim("商品本身性质", d1, d1_note))

    # ===== D2 订单时效 =====
    win = None
    if policy and policy.get("window_hours"):
        try:
            win = float(policy["window_hours"])
        except Exception:
            win = None
    if win is None:
        win = DEFAULT_WINDOW_H
    if elapsed_h is None:
        dims.append(_dim("订单时效", NA, "无付款时间，无法判定"))
    elif elapsed_h > win:
        dims.append(_dim("订单时效", BLOCK,
                         "已过 %.0f 小时（限 %.0f 小时）" % (elapsed_h, win)))
    else:
        dims.append(_dim("订单时效", OK,
                         "已过 %.0f 小时，在 %.0f 小时内" % (elapsed_h, win)))

    # ===== D3 价格合理性 =====
    # ⚠️ 成本可能来自不同数据源，可能是元组/字符串 → 统一安全转换，
    #    否则一个脏值就让整条工单分类失败（2026-10-25 踩过：float(tuple) TypeError）。
    _c = goods_cost
    if isinstance(_c, (list, tuple)):
        _c = _c[0] if _c else None
    try:
        cost = float(_c) if _c is not None else 0.0
    except Exception:
        cost = 0.0
    if price <= 0:
        dims.append(_dim("价格合理性", BLOCK, "订单金额异常（%.2f）" % price))
    elif cost <= 0:
        dims.append(_dim("价格合理性", NA, "无成本数据，无法算毛利"))
    else:
        gross = (price - cost) / price if price else 0
        if price < cost:
            dims.append(_dim("价格合理性", WARN,
                             "售价 %.2f 低于成本 %.2f，退款即亏损" % (price, cost)))
        elif gross >= 0.5:
            dims.append(_dim("价格合理性", OK,
                             "毛利 %.0f%%（售 %.2f / 成本 %.2f），价格空间充足"
                             % (gross * 100, price, cost)))
        elif gross < 0.1:
            dims.append(_dim("价格合理性", WARN,
                             "毛利仅 %.0f%%，退款伤本，优先换货/补发"
                             % (gross * 100)))
        else:
            dims.append(_dim("价格合理性", OK,
                             "毛利 %.0f%%，可正常处理" % (gross * 100)))

    # ===== D4 是否存在可行解决方案 =====
    if ft == F_LINK:
        dims.append(_dim("可行解决方案", OK, "可向上家补发新链接（有解）"))
        solvable = True
    elif ft == F_USAGE:
        dims.append(_dim("可行解决方案", OK, "可引导使用（有解）"))
        solvable = True
    elif ft == F_BROKEN:
        dims.append(_dim("可行解决方案", BLOCK, "客户侧已排除使用问题，商品侧无解"))
        solvable = False
    else:
        dims.append(_dim("可行解决方案", NA, "故障类型未识别，需人工确认"))
        solvable = None

    # ===== D5 故障类型（分流）=====
    dims.append(_dim("故障类型", NA,
                     ("%s（命中：%s）" % (ft, "、".join(ft_hit))) if ft_hit else ft))

    # ===== 综合结论 =====
    blocks = [d["维度"] for d in dims if d["判定"] == BLOCK]
    warns = [d["维度"] for d in dims if d["判定"] == WARN]

    if ft == F_LINK:
        # 老板 2026-10-26 定：**链接打不开一律标「看情况」转人工**。
        # 原因：链接问题可能只是补个链接，也可能客户已经不想要了要退，
        #       系统猜不出来，交给人判断（人情世故）。
        verdict, path = "看情况", "人工判断"
        one = "链接类问题：先找上家补新链接；是否退款看情况，转人工定"
        if "商品本身性质" in blocks or "订单时效" in blocks:
            one += "（注意：%s 已否决，原则上不退）" \
                   % "、".join([b for b in blocks if b in ("商品本身性质", "订单时效")])
    elif ft == F_USAGE:
        verdict, path = "先解决", "引导使用"
        one = "使用类问题：先按步骤引导客户，不退款"
        if "商品本身性质" in blocks or "订单时效" in blocks:
            one += "（注意：%s 已否决，只能引导使用）" \
                   % "、".join([b for b in blocks if b in ("商品本身性质", "订单时效")])
    elif ft == F_BROKEN:
        if "商品本身性质" in blocks:
            verdict, path = "不可退", "拒绝并说明"
            one = "商品性质不可退（%s）" % next(
                (d["说明"] for d in dims if d["维度"] == "商品本身性质"), "")
        elif "订单时效" in blocks:
            verdict, path = "不可退", "拒绝并说明"
            one = "已超售后时效，不可退"
        elif "价格合理性" in blocks:
            verdict, path = "需人工", "人工判断"
            one = "订单金额异常，人工确认后再处理"
        else:
            verdict, path = "可退", "退款"
            one = "确实无法使用且无商品性质/时效限制 → 可退款"
            if "价格合理性" in warns:
                one += "（注意：毛利偏低，建议先试换货）"
    else:
        verdict, path = "需人工", "人工判断"
        one = "未识别故障类型，需人工确认客户真实诉求"
        if "商品本身性质" in blocks or "订单时效" in blocks:
            verdict, path = "不可退", "拒绝并说明"
            one = "商品性质或时效已否决（%s）" % "、".join(blocks)

    # ===== 上家 & 备料 =====
    did = str(o.get("docking_id") or "")
    sup_name = DOCKING_NAMES.get(did, "")
    src = "订单 docking_id=%s" % did
    if not sup_name:
        # 老板规则：主要上家就是翠花姐姐。订单没带 docking_id（=0/空）时
        # 默认走上家，不要显示"未知"让人猜（2026-10-25 实测这批订单都是 0）。
        sup_name = SUPPLIER_MAIN
        src = "订单未带 docking_id，按主要上家默认"
    supplier = {"名称": sup_name, "docking_id": did or "-", "渠道": SUPPLIER_CHANNEL,
                "是否主上家": sup_name == SUPPLIER_MAIN, "依据": src}

    return {
        "结论": verdict, "处理路径": path, "故障类型": ft, "一句话": one,
        "五维": dims,
        "时效": ("%.1f 小时 / 限 %.0f 小时" % (elapsed_h, win)) if elapsed_h else "",
        "上家": supplier,
    }


def submit_text(goods_name, card_info, ordersn, upstream_sn="", supplier="翠花姐姐",
                reason=""):
    """生成可直接复制发给上家微信的备料文本。

    ⚠️ 只生成文本，**不代替人发送**（老板明确：人工复制发上家微信）。
    """
    lines = ["【退款申请】上家：%s" % (supplier or SUPPLIER_MAIN)]
    lines.append("商品：%s" % (goods_name or "-"))
    lines.append("单号：%s" % (ordersn or "-"))
    if upstream_sn:
        lines.append("上游单号：%s" % upstream_sn)
    # 标签用「发货信息」而不是「卡密」：本商城的发货内容可能是
    # 充值账号/手机号/QQ/上游单号，不一定是卡密（实测 recharge_info 里就是这些）
    lines.append("发货信息：%s" % (card_info or "（无发货记录）"))
    if reason:
        lines.append("客户问题：%s" % reason[:120])
    lines.append("申请时间：%s" % time.strftime("%Y-%m-%d %H:%M"))
    return "\n".join(lines)


def refund_synced(order):
    """到账核对：**只看订单状态**。

    实测：上游退款后我方商城自动同步，订单 status=5 且 update_time
    与退款流水时间相差 0~1 秒（9/10 精确匹配）。
    所以 status==5 → 已退款已到账；否则未同步。
    """
    st = str((order or {}).get("status") or "")
    return {
        "已退款": st == ORDER_REFUNDED,
        "订单状态": st or "-",
        "说明": ("订单状态 5 = 上游已退款并同步到本商城"
                 if st == ORDER_REFUNDED else "订单状态非 5，退款尚未同步"),
    }
