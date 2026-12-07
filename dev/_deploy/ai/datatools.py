# -*- coding: utf-8 -*-
"""只读数据工具层 —— 全部按会话 uid 强隔离，LLM 无法指定查询谁。

安全设计：
  * 会话身份 session(mid/uid/is_tourist) 由引擎注入，不经过 LLM。
  * LLM 只能传 ordersn / keyword / limit 这类参数。
  * 所有 SQL 一律 SELECT，绝不出现 INSERT/UPDATE/DELETE。
  * 注册会员：只能查 mid 自己的数据；订单详情必须校验 uid 归属。
  * 游客：无账号，订单只返回脱敏状态，绝不返回卡密/充值账号。
"""
import json
import os
import re
import subprocess
import sys
import datetime
import time

MYCNF = "/root/kefu_ops/.my.cnf"
DB = "monkm"

# 客户需求档案：AI 在对话中挖出来的需求细节落这里（面板「需求」页读取并展示）
# 结构：{ "<uid>": {uid, nickname, updated_at, items:[{topic, detail, product,
#        next_step, status, source, ts, updated_at, hits}] } }
NEEDS_FILE = "/root/kefu_ops/state/customer_needs.json"
NEEDS_MAX_PER_UID = 20
NEEDS_STATUS = ("待确认", "跟进中", "已解决")

STATUS_TEXT = {
    "-1": "已取消",
    "0": "待付款",
    "1": "待处理",
    "2": "处理中",
    "3": "已完成",
    "4": "已取消",
    "5": "已退款",
}


def _q(sql, timeout=25):
    cmd = ["/usr/bin/mysql", "--defaults-file=" + MYCNF, DB, "--batch", "--raw", "-N", "-e", sql]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("db error: " + p.stderr.decode("utf-8", "ignore").strip()[:200])
    out = p.stdout.decode("utf-8", "ignore")
    rows = []
    for line in out.split("\n"):
        if line.strip() == "":
            continue
        rows.append(line.split("\t"))
    return rows


def _esc(s):
    return str(s).replace("\\", "\\\\").replace("'", "\\'")


def _ts(v):
    try:
        v = int(v)
        if v <= 0:
            return ""
        return datetime.datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _status(v):
    return STATUS_TEXT.get(str(v).strip(), "状态%s" % v)


def _money(v):
    try:
        return ("%.2f" % float(v)).rstrip("0").rstrip(".")
    except Exception:
        return str(v)


# ---------------- 卡密（真发货数据） ----------------
# ⚠ 商城发货数据落 xinmeng_card（按 order_id 关联 xinmeng_order.id），
#   不是 xinmeng_order.recharge_account / recharge_info —— 那两栏实测几乎全空
#   （近 500 单已完成订单：500/500 全空）。只看订单表会把「已发货」误判成「未发货」，
#   进而让 AI 提交「补发卡密」工单（典型误判：客户说兑换码不存在 → 判成没发货）。
# ⚠ 卡密分两栏：card_no（卡号）+ card_password（卡密）。实测大部分只填 card_password，
#   所以判定「有没有卡」必须两栏任一非空即算已发货，不能只认 card_no。
CARD_STATUS = {"1": "未售出", "2": "已发货", "3": "已失效"}


def _mask_secret(s):
    """卡密脱敏：给 AI 只给前 4 后 4，避免整段卡密进提示词、被复述到别的会话里。"""
    s = (s or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "***" + s[-2:]
    return s[:4] + "***" + s[-4:]


def _order_cards(order_id, limit=5):
    """按 order_id 读订单已发放的卡密。返回 [{卡号, 卡密, 状态}]，查不到返回 []。"""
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
    try:
        rows = _q("select id,ifnull(card_no,''),ifnull(card_password,''),status "
                  "from xinmeng_card where order_id=%d and delete_time=0 "
                  "order by id desc limit %d" % (oid, lim))
    except Exception:
        return []
    # ⚠️ ENC1 密文 → 明文（商城同机只读解密器；2026-11-24）
    #    商城 11-23 起对 card_password 加密；不解密的话掩码后毫无意义。
    #    注意：本模块在 ai/ 下，panel_card_plain 在 /root/kefu_ops 顶层 → 补 sys.path。
    plains = {}
    try:
        if "/root/kefu_ops" not in sys.path:
            sys.path.insert(0, "/root/kefu_ops")
        import panel_card_plain as PCP
        plains = {int(c.get("card_id")): str(c.get("plain") or "")
                  for c in PCP.reveal_order_codes(oid)}
    except Exception:
        plains = {}
    out = []
    for r in rows:
        cid = int(r[0] or 0)
        no = (r[1] or "").strip()
        pw = (r[2] or "").strip()
        if pw.startswith("ENC1:") and plains.get(cid):
            pw = plains[cid]
        if not no and not pw:
            continue
        out.append({"卡号": no, "卡密": pw, "状态": CARD_STATUS.get(str(r[3]).strip(), "状态%s" % r[3])})
    return out


# ---------------- 工具实现 ----------------

def _my_profile(sess):
    mid = sess.get("mid")
    if not mid:
        return {"ok": True, "guest": True, "note": "游客会话，无会员账号"}
    rows = _q("select id,nickname,balance,score,level_id,create_time from xinmeng_member "
              "where id=%d limit 1" % int(mid))
    if not rows:
        return {"ok": False, "error": "未找到会员记录"}
    r = rows[0]
    return {"ok": True, "会员ID": r[0], "昵称": r[1], "账户余额": _money(r[2]),
            "积分": r[3], "注册时间": _ts(r[5])}


def _my_balance(sess):
    mid = sess.get("mid")
    if not mid:
        return {"ok": False, "error": "游客会话无余额信息"}
    rows = _q("select balance from xinmeng_member where id=%d limit 1" % int(mid))
    bal = _money(rows[0][0]) if rows else "0"
    logs = _q("select money,change_type,`before`,`after`,mark,create_time from xinmeng_member_money "
              "where uid=%d order by id desc limit 5" % int(mid))
    recent = []
    for l in logs:
        recent.append({"金额": _money(l[0]), "类型": "增加" if str(l[1]) == "1" else "扣减",
                       "变动后": _money(l[3]), "备注": (l[4] or "")[:40], "时间": _ts(l[5])})
    return {"ok": True, "当前余额": bal, "最近资金变动": recent}


def _my_orders(sess, limit=5, status=None):
    mid = sess.get("mid")
    if not mid:
        return {"ok": False, "error": "游客会话无法按账号查询订单，请客户提供订单号"}
    try:
        limit = max(1, min(int(limit or 5), 10))
    except Exception:
        limit = 5
    cond = " and status=%d" % int(status) if status is not None and str(status) != "" else ""
    rows = _q("select ordersn,goods_name,price,total_price,quantity,status,create_time from xinmeng_order "
              "where uid=%d%s order by id desc limit %d" % (int(mid), cond, limit))
    out = []
    for r in rows:
        out.append({"订单号": r[0], "商品": (r[1] or "")[:60], "单价": _money(r[2]),
                    "数量": r[4], "状态": _status(r[5]), "下单时间": _ts(r[6])})
    return {"ok": True, "订单数": len(out), "订单": out}


def _order_detail(sess, ordersn):
    if not ordersn or len(str(ordersn).strip()) < 8:
        return {"ok": False, "error": "订单号格式不对"}
    sn = _esc(str(ordersn).strip())
    rows = _q("select id,ordersn,uid,goods_name,goods_sku_name,price,total_price,quantity,status,"
              "recharge_account,recharge_password,recharge_info,pay_time,finish_time,create_time,has_back_money "
              "from xinmeng_order where ordersn='%s' limit 1" % sn)
    if not rows:
        return {"ok": False, "error": "没有查到这个订单号，请核对后再发一次"}
    r = rows[0]
    mid = sess.get("mid")
    owner = str(r[2]).strip()
    base = {"订单号": r[1], "商品": (r[3] or "")[:80], "规格": (r[4] or "")[:40],
            "金额": _money(r[6]), "数量": r[7], "状态": _status(r[8]), "下单时间": _ts(r[14])}
    if not mid:
        base["说明"] = "当前为未登录会话，仅返回订单状态类信息"
        return {"ok": True, "脱敏": True, "订单": base}
    if owner != str(int(mid)):
        return {"ok": False, "error": "该订单不属于当前账号，无法查询详情"}
    # 卡密以 xinmeng_card 为准（真发货数据），订单表那两栏只是兜底
    cards = _order_cards(r[0])
    if cards:
        base["卡号"] = _mask_secret(cards[0].get("卡号", ""))
        base["卡密"] = _mask_secret(cards[0].get("卡密", ""))
        base["卡密条数"] = len(cards)
        base["卡密状态"] = cards[0].get("状态", "")
    else:
        base["充值账号"] = (r[9] or "")[:120]
        base["卡密/密码"] = (r[10] or "")[:200]
    if r[11]:
        base["充值信息"] = (r[11] or "")[:200]
    base["支付时间"] = _ts(r[12])
    base["完成时间"] = _ts(r[13])
    if r[15] and float(r[15] or 0) > 0:
        base["已退款金额"] = _money(r[15])
    return {"ok": True, "订单": base}


def _my_recharges(sess, limit=5):
    mid = sess.get("mid")
    if not mid:
        return {"ok": False, "error": "游客会话无法查询充值记录"}
    try:
        limit = max(1, min(int(limit or 5), 10))
    except Exception:
        limit = 5
    rows = _q("select order_sn,title,price,total_price,status,create_time from xinmeng_recharge_log "
              "where uid=%d order by id desc limit %d" % (int(mid), limit))
    out = []
    for r in rows:
        out.append({"充值单号": r[0], "标题": (r[1] or "")[:50], "金额": _money(r[3]),
                    "状态": _status(r[4]), "时间": _ts(r[5])})
    return {"ok": True, "充值记录": out}


def _my_cards(sess):
    mid = sess.get("mid")
    if not mid:
        return {"ok": False, "error": "游客会话无卡密信息"}
    rows = _q("select code,status,expire_time,create_time from xinmeng_goods_card "
              "where uid=%d order by id desc limit 10" % int(mid))
    out = []
    for r in rows:
        out.append({"卡密": r[0], "状态": "可用" if str(r[1]) == "1" else "已停用",
                    "到期时间": _ts(r[2]), "领取时间": _ts(r[3])})
    return {"ok": True, "卡密数": len(out), "卡密": out}


def _my_complains(sess, limit=5):
    """这位客户自己的投诉/售后工单（只读，2026-10-18 老板要求：AI 别再对投诉两眼一黑）。

    踩过的坑：客户在聊天里催「售后四天没人处理」，AI 根本看不见商城投诉表，
    只能说「帮你找专人」——其实工单早在流程里、换货都安排好了，一句话就能稳住客户。
    现在聊天前先查这个，按真实状态回话。
    """
    mid = sess.get("mid")
    if not mid:
        return {"ok": False, "错误": "游客会话查不到投诉，让客户登录会员账号或把投诉内容交给人工"}
    try:
        n = max(1, min(int(limit or 5), 20))
    except Exception:
        n = 5
    try:
        from ai import ticketsync as tsy
        rows = tsy.complains_of(uid=mid, open_only=False, limit=n)
    except Exception as e:
        return {"ok": False, "错误": "投诉查询失败：" + str(e)[:100]}
    out = []
    for r in rows:
        st = str(r.get("st_cn") or "")
        wm = int(r.get("waited_min") or 0)
        item = {
            "投诉号": r.get("id"),
            "订单号": r.get("ordersn") or "",
            "商品": r.get("goods_name") or "",
            "客户提交的问题": (r.get("subject") or "")[:60],
            "状态": st,
            "提交时间": r.get("at") or "",
            "已等待分钟": wm,
        }
        if wm >= 2880:
            item["超时提醒"] = "这条已挂超过 %d 小时，客户很可能在催的就是它" % (wm // 60)
        out.append(item)
    note = ("这是客户自己的投诉/售后工单。回话口径："
            "① 状态「正在处理/待处理」的，明确告诉客户工单在流程中、大概进度，别让人干等；"
            "② 状态「已完结」的，告诉客户已完成，让他去订单里看结果；"
            "③ 查不到就说没查到，别猜、别编工单号；"
            "④ 这些是内部状态，可以说'在流程中/已加急'，不许说工单号、系统、后台这类词。")
    return {"ok": True, "投诉工单数": len(out), "投诉工单": out, "note": note}


# 商品同义词组：命中任一词即整组扩展，避免客户换个叫法就搜不到
SYN_GROUPS = [
    ["多开", "双开", "分身", "多开分身"],
]


# ---------------- 商品分类与需求词别名（v2：类目优先检索） ----------------

_CAT_CACHE = {"ts": 0.0, "rows": None}
ALIAS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "goods_alias.json")


def _cats():
    """分类表缓存 1 小时：{id: {"id":, "name":, "pid":}}"""
    if _CAT_CACHE["rows"] and time.time() - _CAT_CACHE["ts"] < 3600:
        return _CAT_CACHE["rows"]
    try:
        rows = _q("select id,name,pid from xinmeng_goods_category where status=1")
        m = {}
        for r in rows:
            try:
                m[int(r[0])] = {"id": int(r[0]), "name": (r[1] or "").strip(), "pid": int(r[2] or 0)}
            except Exception:
                continue
        _CAT_CACHE.update({"ts": time.time(), "rows": m})
        return m
    except Exception:
        return _CAT_CACHE["rows"] or {}


def _alias_map():
    try:
        with open(ALIAS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return (d.get("需求词映射") or {}) if isinstance(d, dict) else {}
    except Exception:
        return {}


def _cat_ids_by_names(names):
    """按分类名（支持包含匹配）解析出分类 id 列表。"""
    cats = _cats()
    ids = []
    for n in names or []:
        n = str(n or "").strip()
        if not n:
            continue
        for cid, c in cats.items():
            nm = c["name"]
            if nm and (nm == n or n in nm or nm in n) and cid not in ids:
                ids.append(cid)
    return ids


def _cat_sql(ids):
    """category_ids 是逗号分隔字符串（如 "5,6"），必须精确匹配，LIKE '%8%' 会误命中 18/80。"""
    cond = []
    for i in ids:
        i = int(i)
        cond.append("(category_ids='%d' or category_ids like '%d,%%' or category_ids like '%%%%,%d,%%' "
                    "or category_ids like '%%,%d')" % (i, i, i, i))
    return " or ".join(cond)


def _names_of(ids):
    cats = _cats()
    return [cats[i]["name"] for i in ids if i in cats and cats[i]["name"]]


def _brief(s, n=160):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"&[a-z]+;", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n]


def _cats_of_row(cid_str):
    cats = _cats()
    out = []
    for p in str(cid_str or "").split(","):
        p = p.strip()
        if p.isdigit() and int(p) in cats:
            nm = cats[int(p)]["name"]
            if nm and nm not in out:
                out.append(nm)
    return out


def _price_map(sess, gids):
    """按当前客户的会员等级 / vip 取商品售价。

    商城对不同等级客户显示不同价格，价格体系：
      xinmeng_vip_goods_price(vip_id)  —— 针对具体 vip 客户的定价，优先级最高
      xinmeng_goods_price(level_id)    —— 会员等级价（黄金/白银/青铜），price=售价
      xinmeng_goods.face_value         —— 默认标价，等于最低等级的价，只能兜底
    绝不使用 cost_value（成本）与 price1（代理/成本价）对外报价。
    返回 {goods_id_str: float}
    """
    ids = []
    for g in gids:
        t = str(g).strip()
        if t.isdigit():
            ids.append(t)
    if not ids:
        return {}
    inlist = ",".join(ids[:40])
    out = {}

    vip = sess.get("vip_id")
    if vip:
        try:
            rows = _q("select goods_id,saleprice from xinmeng_vip_goods_price "
                      "where vip_id=%d and goods_id in (%s) and saleprice>0 "
                      "order by id desc" % (int(vip), inlist))
            for r in rows:
                k = str(r[0])
                if k in out:
                    continue          # order by id desc，第一条即最新记录
                try:
                    out[k] = float(r[1])
                except Exception:
                    pass
        except Exception:
            pass

    lvl = sess.get("level_id")
    if not lvl and sess.get("mid"):
        # 会话里常常只有 mid 没有 level_id（resolve_session 不查会员表），
        # 直接走下面的 max(price) 兜底会给黄金会员报出青铜价。这里按 mid 补一次等级。
        try:
            rr = _q("select level_id from xinmeng_member where id=%d" % int(sess["mid"]))
            if rr and rr[0][0]:
                lvl = rr[0][0]
                sess["level_id"] = lvl      # 回填，同一轮后续工具不再重复查库
        except Exception:
            pass

    if lvl:
        sql = ("select goods_id,price from xinmeng_goods_price "
               "where level_id=%d and goods_id in (%s) and price>0 "
               "order by id desc" % (int(lvl), inlist))
    else:
        # 游客/无等级：不能回落到 face_value。face_value 是划线原价，实测部分商品
        # 比会员价高出一大截(极品安卓 30 vs 青铜 18)，也有比会员价低的(猪猪侠 16.1 vs 26)，
        # 拿它报价两头不讨好。未登录客户看到的本就是零售价 = 各等级中的最高价。
        sql = ("select goods_id,max(price) from xinmeng_goods_price "
               "where goods_id in (%s) and price>0 group by goods_id" % inlist)
    try:
        rows = _q(sql)
        for r in rows:
            k = str(r[0])
            if k in out:
                continue          # vip 专属价优先，不被等级价覆盖
            try:
                out[k] = float(r[1])
            except Exception:
                pass
    except Exception:
        pass
    return out


# 客户（以及模型）常把整句话当关键词传进来，例如"轻语活动码多少钱"。
# 整词拿去 LIKE 必然命中不了商品名，先剥掉询价/疑问噪音再检索。
_Q_NOISE = ("多少钱一个", "什么价格", "多少钱", "什么价", "怎么卖", "怎么买",
            "好不好用", "可以用吗", "能用吗", "可以吗", "有没有", "推荐一下",
            "怎么下载", "怎么装", "支持吗", "行不行", "报价", "价格", "怎样",
            "怎么样", "在吗", "你好", "请问", "推荐", "来一个", "要一个",
            "有吗", "的吗", "下吗")


def _strip_noise(s):
    """剥掉询价/寒暄噪音，留下商品核心词。剥完为空说明客户没说商品名。"""
    t = (s or "").strip()
    words = sorted(_Q_NOISE, key=len, reverse=True)
    for _ in range(3):                      # 噪音可能叠加，多剥几轮
        changed = False
        for w in words:
            if w in t and (len(t) - len(w)) >= 2:
                t = t.replace(w, "")
                changed = True
        if not changed:
            break
    return t.strip(" 的了啊呀吧呢哈嗯")


def _search_goods(sess, keyword, limit=5):
    """类目优先的商品检索：需求词 -> 分类 -> 分类内商品；价格按客户等级取。"""
    kwd = str(keyword or "").strip()[:24]
    core = _strip_noise(kwd)
    if len(core) >= 2:
        kwd = core
    if len(kwd) < 2:
        return {"ok": False, "error": "关键词太短，请让客户说出商品名"}
    k = _esc(kwd)
    try:
        limit = max(1, min(int(limit or 5), 8))
    except Exception:
        limit = 5

    base = "from xinmeng_goods where is_del=0 and status=1"
    sel = "select id,goods_name,face_value,goods_info,category_ids "

    # 1) 需求词别名 -> 分类（取最长匹配，避免"安卓分身"被"分身"泛化成苹果+安卓）
    hit = []
    amap = _alias_map()
    for word in sorted([w for w in amap.keys() if w], key=len, reverse=True):
        if word in kwd:
            hit += _cat_ids_by_names(amap[word])
            break
    # 2) 关键词本身是分类名（如客户说"苹果分身""定位打卡"）
    hit += _cat_ids_by_names([kwd])
    hit = list(dict.fromkeys(hit))
    cat_names = _names_of(hit)

    rows = []
    if hit:
        # 先在命中分类内按关键词找
        sql = ("%s %s and (%s) and (goods_name like '%%%s%%' or goods_short_name like '%%%s%%') "
               "order by sales_num desc, id desc limit %d" % (sel, base, _cat_sql(hit), k, k, limit))
        rows = _q(sql)
        if not rows:
            # 分类内关键词无命中 -> 给该分类的热销商品
            sql = ("%s %s and (%s) order by sales_num desc, id desc limit %d"
                   % (sel, base, _cat_sql(hit), limit))
            rows = _q(sql)

    # 3) 商品名整词匹配（不再用二字滑窗，避免"苹果活动"拆出"活动"匹配一堆无关商品）
    if not rows:
        sql = ("%s %s and (goods_name like '%%%s%%' or goods_short_name like '%%%s%%') "
               "order by sales_num desc, id desc limit %d" % (sel, base, k, k, limit))
        rows = _q(sql)

    # 3.5) 商品简介全文兜底：客户问功能（如"群发""防撤回"）时靠商品介绍命中
    if not rows:
        sql = ("%s %s and goods_info like '%%%s%%' order by sales_num desc, id desc limit %d"
               % (sel, base, k, limit))
        rows = _q(sql)

    # 4) 同义词扩展兜底（仅整组同义词，不做滑窗）
    if not rows:
        terms = [kwd]
        for grp in SYN_GROUPS:
            if any(x in kwd for x in grp):
                terms.extend(grp)
        likes = " or ".join("goods_name like '%%%s%%' or goods_short_name like '%%%s%%'"
                            % (_esc(t), _esc(t)) for t in terms[:6])
        sql = ("%s %s and (%s) order by sales_num desc, id desc limit %d"
               % (sel, base, likes, limit))
        rows = _q(sql)

    # 5) 前缀递减兜底：客户说"轻语活动码"而商品名是"轻语活动卡"，整词 LIKE 命中不了。
    #    只按前缀从长到短再试，不做任意滑窗（滑窗会把"苹果活动"拆出"活动"误命中一堆）。
    if not rows and len(kwd) >= 3:
        for n in range(len(kwd) - 1, 1, -1):
            pre = _esc(kwd[:n])
            sql = ("%s %s and (goods_name like '%%%s%%' or goods_short_name like '%%%s%%') "
                   "order by sales_num desc, id desc limit %d" % (sel, base, pre, pre, limit))
            try:
                rows = _q(sql)
            except Exception:
                rows = []
            if rows:
                break
        rows = _q(sql)

    pmap = _price_map(sess, [(r[0] if len(r) > 0 else "") for r in rows])
    out = []
    for r in rows:
        gid = str(r[0] if len(r) > 0 else "")
        item = {"商品": (r[1] if len(r) > 1 else "" or "")[:70]}
        pv = pmap.get(gid)
        if pv is not None and pv > 0:
            item["售价"] = _money(pv)
            # 有等级/vip 才是"等级价"；没取到等级时 _price_map 走的是各等级最高价，
            # 必须如实标注为零售价，否则模型会把它当成该客户的等级价照抄给客户。
            item["价格口径"] = ("当前客户等级价" if (sess.get("level_id") or sess.get("vip_id"))
                                else "零售价（该客户未登录或无等级）")
        else:
            # 取不到该客户的等级价就不报价。宁可让客户看页面，也不拿划线价/成本价充数。
            item["售价"] = "页面查看"
            item["价格口径"] = "未取到等级价"
        cs = _cats_of_row(r[4] if len(r) > 4 else "")
        if cs:
            item["分类"] = cs
        info = _brief(r[3] if len(r) > 3 else "")
        if info:
            item["简介"] = info
        out.append(item)

    res = {"ok": True, "关键词": kwd}
    if cat_names:
        res["命中分类"] = cat_names
    if not out:
        res["结果"] = []
        res["note"] = ("在售商品里没有匹配项。严禁凭印象报任何商品名或价格数字；"
                       "不许说有这款、不许说大概多少钱；"
                       "让客户换个叫法、发商品截图，或交给人工")
        return res
    res["结果"] = out
    res["note"] = ("售价已按当前客户的会员等级/专属价取，直接报「售价」字段的数字即可；"
                   "数字必须原样照抄：带小数就带小数（13.5 就报 13.5，不许说成 13 或 14），"
                   "严禁取整、抹零、四舍五入；"
                   "严禁自行换算、严禁报成本价或代理价、严禁说一个比它更低或更高的数；"
                   "若「售价」是页面查看，就照实说以商品页显示为准；"
                   "简介来自商品页，不确定就说以页面为准")
    return res


# ---------------- 工具 schema（OpenAI function calling） ----------------

TOOLS_SPEC = [
    {"type": "function", "function": {
        "name": "get_my_profile",
        "description": "查询当前客户自己的会员资料：昵称、余额、积分、注册时间。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_my_balance",
        "description": "查询当前客户自己的账户余额与最近资金变动明细。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_my_orders",
        "description": "查询当前客户自己最近的订单列表（仅注册会员可用）。",
        "parameters": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数，1-10，默认5"},
            "status": {"type": "integer", "description": "可选，按状态过滤：3已完成 1待处理 2处理中 5已退款"}}}}},
    {"type": "function", "function": {
        "name": "get_order_detail",
        "description": "按订单号查订单详情。注册会员只能查自己的订单；游客仅能查到状态类信息。",
        "parameters": {"type": "object", "properties": {
            "ordersn": {"type": "string", "description": "订单号，例如 M0930453991710809128960"}},
            "required": ["ordersn"]}}},
    {"type": "function", "function": {
        "name": "get_my_recharges",
        "description": "查询当前客户自己的充值记录（仅注册会员可用）。",
        "parameters": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回条数，1-10，默认5"}}}}},
    {"type": "function", "function": {
        "name": "get_my_cards",
        "description": "查询当前客户自己名下的卡密 / 授权码及到期时间。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "search_goods",
        "description": "搜索商城在售商品：按关键词自动匹配商品分类（客户说多开/分身/小号这类口语也能命中），"
                       "返回商品名、售价、所属分类与商品简介（可用于回答功能类问题）。"
                       "问有没有、要推荐、问价格、问支持什么功能时必须先调用它。",
        "parameters": {"type": "object", "properties": {
            "keyword": {"type": "string", "description": "商品关键词，如 苹果多开、网易云、斗战神"},
            "limit": {"type": "integer", "description": "返回条数，1-8，默认5"}},
            "required": ["keyword"]}}},
    {"type": "function", "function": {
        "name": "check_stock",
        "description": "查商品还有没有货（对接站可用库存）。客户问有没有货、还能不能拍、是不是缺货时调用它。"
                       "返回库存数量，0 表示暂时缺货。不要对它没有的商品凭印象说有货。",
        "parameters": {"type": "object", "properties": {
            "keyword": {"type": "string", "description": "商品名关键词，如 凡人修仙、极品安卓"},
            "limit": {"type": "integer", "description": "返回条数，1-8，默认5"}},
            "required": ["keyword"]}}},
    {"type": "function", "function": {
        "name": "check_delivery",
        "description": "核实某个订单的发货状态。客户说付款了没发货、没收到卡密、买了没到货时调用："
                       "先用 get_my_orders 拿到订单号，再用这个核实。"
                       "它会给出是否已发货、以及内部排查结论（内部结论严禁告知客户）。",
        "parameters": {"type": "object", "properties": {
            "ordersn": {"type": "string", "description": "订单号"}},
            "required": ["ordersn"]}}},
    {"type": "function", "function": {
        "name": "submit_action",
        "description": "替客户『办一件事』时使用（例如：客户卡密没收到要补发给他、需要人工在后台改单/补单）。"
                       "本工具【不会立刻执行】，只会生成一条待人工确认的工单，人工确认后才会执行。"
                       "涉及资金、改单、退款、补发、改价、解绑等一律用它，不要口头承诺已经办好。",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["send_msg", "manual"],
                       "description": "send_msg=确认后由系统以客服身份替客户补发一条消息；"
                                      "manual=确认后由人工去后台处理；"
                                      "（不生成新卡密，零成本；订单没卡密会被拒绝执行）；"
                                      "确认后由系统把替代品商品卡发给客户"},
            "summary": {"type": "string", "description": "一句话说明要办什么，给人工看的"},
            "text": {"type": "string", "description": "action=send_msg 时，拟发给客户的正文"},
            "reason": {"type": "string", "description": "客户诉求原因，简短"}},
            "required": ["action", "summary"]}}},
    {"type": "function", "function": {
        "name": "find_alternative",
        "description": "换货专用：客户要换/要退，但商品是不可退换类型（活动码、外侧码、天卡、测试卡）时，"
                       "先用它找符合换货条件的同分类在售替代商品。"
                       "换货条件四项必须全满足：原商品成本≤3元；替代品与原商品同分类；"
                       "替代品成本≤3元且与原商品成本相差≤1元；原单利润≥替代品成本×2。"
                       "任一项不满足会直接告诉你不能换，那就只安抚+为难+说明政策，不要给替代品。",
        "parameters": {"type": "object", "properties": {
            "ref": {"type": "string",
                    "description": "原订单号（如 D1011457898441880633344）或原商品名"},
            "limit": {"type": "integer", "description": "返回几个候选，1-5，默认3"}},
            "required": ["ref"]}}},
    {"type": "function", "function": {
        "name": "push_goods",
        "description": "在客服消息里给当前客户推送一个商品卡片（商城客服后台的「发送商品」同款能力）。"
                       "只在换货场景、把 find_alternative 找到的替代品推给客户时使用。"
                       "推送成功后会自动补一条文字说明。不要对客户提「推送」「系统」这类词。",
        "parameters": {"type": "object", "properties": {
            "goods_id": {"type": "string", "description": "要推送的商品 ID（find_alternative 返回的「商品ID」）"},
            "keyword": {"type": "string", "description": "不知道商品 ID 时，用商品名关键词定位"},
            "note": {"type": "string", "description": "卡片后面那条文字说明；不传则用默认换货话术"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "save_requirement",
        "description": "记录这位客户的需求要点。只要客户说出了任何具体诉求、想买/想办的事、"
                       "或你从对话（包括图片识别内容）里确认到了关键细节，就调用它存下来。"
                       "同一主题重复调用会自动合并更新，不会刷屏。"
                       "它只是记录，不会通知客户，也不会转人工；记录完继续正常答复客户。",
        "parameters": {"type": "object", "properties": {
            "topic": {"type": "string",
                      "description": "需求主题，一句话，例如：买苹果微信多开3个 / 订单M0930补发卡密 / 安卓机登录报错"},
            "detail": {"type": "string",
                       "description": "已确认的细节：平台、型号、数量、预算、报错原文、订单号、时间要求等，越具体越好"},
            "product": {"type": "string", "description": "涉及的商品名（可选，客户没说就留空）"},
            "next_step": {"type": "string", "description": "下一步要办什么 / 还缺什么信息（可选）"},
            "status": {"type": "string", "enum": ["待确认", "跟进中", "已解决"],
                       "description": "默认是跟进中；还缺关键信息用待确认"}},
            "required": ["topic"]}}},
    {"type": "function", "function": {
        "name": "get_my_complaints",
        "description": "查这位客户自己在商城的投诉/售后工单（只读）。"
                       "客户提到售后、投诉、没人处理、催进度、申请退款、换货结果时，先查这个再开口——"
                       "工单在流程中的要把真实状态和进度告诉客户，别让人干等；"
                       "查不到就明说没查到，别猜。",
        "parameters": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "返回最近几条，默认 5，最多 20"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "transfer_to_human",
        "description": "转人工。遇到退款/赔偿/投诉/账号安全/语音或看不懂的媒体消息/查不到或拿不准时调用。"
                       "注意：客户消息带「[图片内容] 」前缀说明图片已被识别成文字，你就是看到了内容，"
                       "不许因为「客户发的是图片」就转人工。",
        "parameters": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "转人工原因，简短"},
            "summary": {"type": "string", "description": "给人工客服的一句话交接摘要"}},
            "required": ["reason"]}}},
]

# ---------------- 换货：找替代商品 ----------------
# 不可退换商品（活动码/外侧码/天卡/测试卡）的换货规则（2026-10-16 用户决策「统一到 3 元成本」，
# 与 ai/aftersale.py 四项护栏口径一致）：
#   原商品成本价（xinmeng_goods.cost_value）≤ 3 元时，
#   才允许给客户一个【同分类、成本 ≤3 元且与原商品相差 ≤1 元、利润垫达标】的在售替代商品。
REPLACE_COST_LIMIT = 3.0        # 原商品/替代品成本上限（用户规则：0-3 元区间）
ALT_COST_DIFF_MAX = 1.0         # 替代品与原商品成本相差上限（"成本类似"）
PROFIT_PAD_TIMES = 2.0          # 利润安全垫：原单利润 ≥ 替代品成本 × 2

# 时长卡（用户 2026-10-16 决策）：数字+天卡（3天卡/7天卡/30天卡）或周卡，一律不予退还——
# 话术安抚+说明政策后汇报人工，不走换货、不引导发起订单售后
DURATION_CARD_RE = re.compile(r"\d\s*天卡|周卡")
# 图片域名前缀（商城前台）
IMG_HOST = "https://gl.monkm.cn"


def _find_goods_row(name):
    """按商品名在商品表里定位（订单里的商品名常带 sku 后缀，用前缀匹配）。"""
    nm = (name or "").strip()
    if not nm:
        return None
    k = _esc(nm[:70])
    rows = _q("select id,goods_name,face_value,goods_info,category_ids,cost_value,"
              "real_price,goods_img,status,is_del,sales_num,stock_num from xinmeng_goods "
              "where is_del=0 and status=1 and goods_name like '%s%%' "
              "order by id desc limit 1" % k)
    if rows:
        return rows[0]
    # 订单名与商品名不完全一致（如斗战神59包 vs 8059）：取前 6 个字再试
    if len(nm) >= 6:
        k2 = _esc(nm[:6])
        rows = _q("select id,goods_name,face_value,goods_info,category_ids,cost_value,"
                  "real_price,goods_img,status,is_del,sales_num,stock_num from xinmeng_goods "
                  "where is_del=0 and status=1 and goods_name like '%s%%' "
                  "order by id desc limit 1" % k2)
        if rows:
            return rows[0]
    return None


def _cat_ids(cid_str):
    out = []
    for p in str(cid_str or "").split(","):
        p = p.strip()
        if p.isdigit():
            out.append(int(p))
    return out


def _find_alternative(sess, ref="", limit=3):
    """换货用：按原商品（订单号或商品名）找符合四项护栏的同分类在售替代商品。

    四项护栏（2026-10-16 与 aftersale.py 统一）：原商品成本 ≤3 元；
    替代品同分类；替代品成本 ≤3 元且与原商品相差 ≤1 元；原单利润 ≥ 替代品成本×2。
    任一项不满足返回不可换，AI 就只能安抚+为难，不许给替代品。
    时长卡（数字+天卡/周卡）一律不可换：只安抚+汇报人工（用户 2026-10-16 决策）。
    """
    ref = (ref or "").strip()
    if not ref:
        return {"ok": False, "note": "请传原订单号或原商品名"}
    name = ref
    src = None
    paid = None
    # 商城订单号形如 D1011... / M0808...（可选字母前缀 + 至少8位数字）
    if len(ref) >= 8 and re.match(r"^[A-Za-z]?\d{8,}$", ref):
        sn = _esc(ref[:40])
        # 带上 total_price/quantity：利润垫护栏要算"原单实付"（与 aftersale 同口径）
        rows = _q("select goods_name,goods_id,total_price,quantity from xinmeng_order "
                  "where ordersn='%s' limit 1" % sn)
        if not rows:
            return {"ok": False, "note": "没查到这个订单号，换不了就直接安抚+说明政策"}
        name = rows[0][0] or ""
        try:
            tot = float(rows[0][2] or 0)
            qty = max(1, int(rows[0][3] or 1))
            if tot > 0:
                paid = tot / qty
        except Exception:
            paid = None
        # 订单自带的 goods_id 最可靠，优先按它定位原商品（商品名常带 sku 后缀，前缀匹配会飘）
        try:
            ogid = int(rows[0][1])
            r = _q("select id,goods_name,face_value,goods_info,category_ids,cost_value,"
                   "real_price,goods_img,status,is_del,sales_num,stock_num from xinmeng_goods "
                   "where id=%d limit 1" % ogid)
            if r:
                src = r[0]
        except Exception:
            src = None
    if src is None:
        src = _find_goods_row(name)
    if not src:
        return {"ok": False, "note": "商品表里找不到「%s」，换不了就直接安抚+说明政策" % name[:30]}
    sid, sname, _, _, scats, scost, sreal, _, _, _, _, _ = src
    try:
        scost_f = float(scost or 0)
    except Exception:
        scost_f = 0.0
    # 时长卡（数字+天卡/周卡）一律不可换：只安抚+汇报人工，不走换货流程
    if DURATION_CARD_RE.search(str(sname or "")):
        return {"ok": False, "可换": False, "原商品": sname[:60], "成本": _money(scost),
                "note": "时长卡类商品（数字+天卡/周卡）按用户决策不予退还：话术安抚+说明政策后"
                        "汇报人工，不走换货、不引导发起订单售后"}
    if scost_f > REPLACE_COST_LIMIT:
        return {"ok": False,
                "可换": False,
                "原商品": sname[:60],
                "成本": _money(scost),
                "note": "原商品成本超过 %.0f 元，不满足换货条件。只安抚+表现为难+说明不支持退换，"
                        "不给替代品、不承诺退钱，客户不接受就 transfer_to_human。" % REPLACE_COST_LIMIT}
    # 利润垫需要"原单实付"：订单号带入的用订单实付；按商品名查的用该客户等级售价兜底
    # （与 aftersale.py 同口径；都拿不到就不给换，保守）
    if paid is None:
        try:
            pv = (_price_map(sess, [str(sid)]) or {}).get(str(sid))
            paid = float(pv) if (pv is not None and float(pv) > 0) else None
        except Exception:
            paid = None
    cats = _cat_ids(scats)
    if not cats:
        return {"ok": False, "note": "原商品没有分类信息，换不了就直接安抚+说明政策"}
    incl = ",".join(str(c) for c in cats[:4])
    try:
        limit = max(1, min(int(limit or 3), 5))
    except Exception:
        limit = 3
    # 同分类 + 成本≤3元 + 与原商品相差≤1元 + 在售 + 排除原商品本身（先多取一些候选，下面再精排）
    lo = max(0.01, scost_f - ALT_COST_DIFF_MAX)
    hi = min(REPLACE_COST_LIMIT, scost_f + ALT_COST_DIFF_MAX)
    sql = ("select id,goods_name,face_value,goods_info,category_ids,cost_value,goods_img,"
           "sales_num,stock_num from xinmeng_goods where is_del=0 and status=1 "
           "and cost_value>0 and cost_value<=%.2f and cost_value between %.2f and %.2f "
           "and id<>%d and category_ids regexp '(^|,)(%s)(,|$)' "
           "order by sales_num desc, id desc limit %d"
           % (REPLACE_COST_LIMIT, lo, hi, int(sid), "|".join(str(c) for c in cats), limit * 6))
    rows = _q(sql)
    pmap = _price_map(sess, [(r[0] if len(r) > 0 else "") for r in rows])
    out = []
    for r in rows:
        gid = str(r[0] if len(r) > 0 else "")
        # 时长卡（数字+天卡/周卡）不做替代品：用户 2026-10-16 决策"一律不予退还、
        # 不走换货"，把时长卡当换货方案推出去等于又塞给客户一个退不了的商品
        if DURATION_CARD_RE.search(str(r[1] if len(r) > 1 else "")):
            continue
        pv = pmap.get(gid)
        out.append({
            "商品ID": gid,
            "商品": (r[1] if len(r) > 1 else "")[:70],
            "成本": _money(r[5]),
            "售价": _money(pv) if (pv is not None and pv > 0) else "页面查看",
            "销量": int(r[7] or 0) if str(r[7] or "").strip().isdigit() else 0,
            "库存": int(r[8] or 0) if str(r[8] or "").strip().isdigit() else 0,
            "_cats": str(r[4] or ""),
        })
    if not out:
        # rows 非空但候选全是时长卡（被上面 continue 掉）：不算"没找到"，说明白原因
        why = ("同分类候选全是时长卡类（数字+天卡/周卡），按用户决策不做换货" if rows else
               "同分类里没找到成本 %.2f~%.2f 元、相差 %.0f 元以内的在售替代品"
               % (lo, hi, ALT_COST_DIFF_MAX))
        return {"ok": False, "可换": True, "原商品": sname[:60],
                "note": "%s，换不了就直接安抚+为难，不硬推" % why}
    # 精排：category_ids 最后一位通常是最细分类（如 5=宽泛父类 / 313=苹果活动），
    # 只沾父类会推出小时卡、天卡之类不相关商品，必须优先同叶子分类；
    # 其次看商品名关键词重合度（外侧/活动/斗战神…），最后才看销量。
    leaf = cats[-1] if cats else None
    base = re.sub(r"[（(].*?[）)]", "", sname or "")
    kws = [t for t in re.split(r"[^0-9A-Za-z\u4e00-\u9fff]+", base) if len(t) >= 2]

    def _rank(it):
        sc = 0.0
        if leaf and leaf in _cat_ids(it.get("_cats")):
            sc += 1000.0
        nm = it.get("商品") or ""
        sc += 100.0 * sum(1 for k in kws if k in nm)
        try:
            sc += min(float(it.get("销量") or 0), 9999) / 100000.0
        except Exception:
            pass
        return -sc

    out.sort(key=_rank)
    for it in out:
        it.pop("_cats", None)
    # 利润垫护栏：原单实付 - 原商品成本 ≥ 替代品成本 × 2（拿不到实付就不给换，保守）
    ok = []
    for it in out:
        try:
            ac = float(it.get("成本") or 0)
        except Exception:
            ac = 0.0
        if paid is not None and (paid - scost_f) >= ac * PROFIT_PAD_TIMES:
            ok.append(it)
    out = out[:limit]
    if not ok:
        why = ("有候选但利润垫未达标（原单利润需≥替代品成本×2）" if out else
               "同分类里没找到成本 %.2f~%.2f 元、相差 %.0f 元以内的在售替代品"
               % (lo, hi, ALT_COST_DIFF_MAX))
        return {"ok": False, "可换": True, "原商品": sname[:60], "成本": _money(scost),
                "note": "%s。换不了就直接安抚+为难+说明政策，不给替代品、不承诺退钱，"
                        "客户不接受就 transfer_to_human" % why}
    res = {"ok": True, "可换": True, "原商品": sname[:60], "成本": _money(scost),
           "替代品": ok[:limit],
           "note": ("替代品与原商品同分类、成本均在 %.0f 元以内且相差不超过 %.0f 元、"
                    "原单利润≥替代品成本×2，四项护栏全过，可以换。"
                    "选一个推给客户（用 push_goods），并跟客户说清楚：这类型不支持退换，"
                    "但可以给他换个同类的，让他在订单记录里边发起订单售后，人工看到会给通过。"
                    % (REPLACE_COST_LIMIT, ALT_COST_DIFF_MAX))}
    return res


def _push_goods(sess, goods_id="", keyword="", note=""):
    """在客服消息里推送商品卡片（与商城客服后台「发送商品」完全同构）。

    协议（已逆向服务端 BaseHandler::chat() 实证）：
      发送  {"type":"chat","data":{"msn":"<商品ID>","type":4,"to_uid":<uid>}}
      服务端见到 msn_type==4 会自动 getKefuGoods(msn,uid) 附上 productInfo
      (goods_img/goods_price/goods_name)，客户端才渲染得出商品卡片。
      注意 msn 必须是纯商品ID字符串——曾把整包卡片 JSON 塞进 msn，服务端拿它
      查商品查不到，客户端只会显示「商品已下架」，客户什么都看不到。

    推送成功后紧接着补一条文本说明，防止卡片在客户端渲染不出来时客户看不到内容。
    """
    gid = str(goods_id or "").strip()
    kwd = str(keyword or "").strip()[:30]
    row = None
    if gid.isdigit():
        r = _q("select id,goods_name,face_value,goods_img,category_ids,cost_value,sales_num "
               "from xinmeng_goods where id=%d and is_del=0 and status=1 limit 1" % int(gid))
        if r:
            row = r[0]
    if row is None and len(kwd) >= 2:
        k = _esc(kwd)
        r = _q("select id,goods_name,face_value,goods_img,category_ids,cost_value,sales_num "
               "from xinmeng_goods where is_del=0 and status=1 and goods_name like '%%%s%%' "
               "order by sales_num desc, id desc limit 1" % k)
        if r:
            row = r[0]
    if row is None:
        return {"ok": False, "note": "没找到这个商品，推不了，改成文字告诉客户商品名"}

    uid = str(sess.get("uid") or "").strip()
    if not uid:
        return {"ok": False, "note": "无法确定客户身份，推送失败"}
    price = None
    try:
        pmap = _price_map(sess, [str(row[0])])
        pv = pmap.get(str(row[0]))
        if pv is not None and pv > 0:
            price = _money(pv)
    except Exception:
        price = None
    img = (row[3] or "").strip()
    card = {
        "goods_id": int(row[0]),
        "id": int(row[0]),
        "goods_name": (row[1] or "")[:80],
        "price": price or "0.00",
        "image": (IMG_HOST + img) if img.startswith("/") else img,
        "sales_num": int(row[6] or 0) if str(row[6] or "").strip().isdigit() else 0,
        "category_ids": str(row[4] or ""),
        "url": "%s/goods/detail?id=%d" % (IMG_HOST, int(row[0])),
    }
    try:
        import kefu_watch as kw
    except Exception as e:
        return {"ok": False, "note": "kefu_watch 不可用：" + str(e)[:80]}
    try:
        cfg = kw.load_cfg()
    except Exception as e:
        return {"ok": False, "note": "配置不可用：" + str(e)[:80]}

    # 1) 商品卡片：msn=商品ID(纯数字字符串)、type=4，服务端自动附 productInfo
    ok1, d1 = kw.ws_send(cfg, uid, str(int(row[0])), 4)
    if not ok1:
        return {"ok": False, "note": "商品卡片发送失败（%s）。改成文字把商品名和价格告诉客户" % str(d1)[:60]}
    # 2) 紧跟一条文本说明（卡片渲染兜底）
    txt = note or ("给你换个这个  %s  %s  你在订单记录里边发起订单售后 我这边给你盯着"
                   % (card["goods_name"], card["price"]))
    ok2, d2 = kw.ws_send(cfg, uid, txt, 1)
    return {"ok": True,
            "note": "商品卡片 + 文字说明都已发给客户。不要跟客户说「推送/系统」这类词，"
                    "就像你自己手动发了一个商品给他。",
            "商品": card["goods_name"], "售价": card["price"],
            "文字已发": bool(ok2)}


def _submit_action(sess, action, summary, text="", reason="", goods_id="",
                   ordersn="", keyword="", note=""):
    """把「替客户办一件事」写成待人工确认工单，绝不直接执行。"""
    try:
        import kefu_action as ka
    except Exception as e:
        return {"ok": False, "note": "工单服务不可用：" + str(e)[:80]}
    action = (action or "").strip()
    if action in ("resend_card", "swap_goods"):
        # 2026-10-26 老板决定：重发卡密/换货不再由 AI 做，改为引导客户自助
        return {"ok": False, "note": "该动作已停用：不要再提重发卡密或换货。"
                "请用 action=send_msg 引导客户——卡密去商城「订单记录」自查"
                "（右上角可筛近三个月）；换货让客户打客服电话 0518-83026697。"}
    if action not in ("send_msg", "manual"):
        return {"ok": False, "note": "该动作不允许，请改用 transfer_to_human"}
    mid = sess.get("mid") or ""
    if action == "send_msg":
        payload = {"text": (text or "").strip()[:800]}
    elif action == "resend_card":
        sn = str(ordersn or "").strip()
        if not sn:
            return {"ok": False, "note": "补发卡密必须带订单号（ordersn），先让客户发订单号"}
        payload = {"ordersn": sn[:40], "mid": mid}
    elif action == "swap_goods":
        g = str(goods_id or "").strip()
        k = str(keyword or "").strip()
        if not g and not k:
            return {"ok": False, "note": "换货必须给替代品 goods_id 或商品名，"
                                         "先用 find_alternative 找到能换的商品"}
        payload = {"goods_id": g[:20], "keyword": k[:30], "note": (note or "").strip()[:120],
                   "mid": mid}
    else:
        payload = {}
    item = ka.submit(sess.get("uid"), action, summary, payload=payload,
                     reason=reason, source="ai")
    if not item:
        return {"ok": False, "note": "工单提交失败，请改用 transfer_to_human"}
    return {"ok": True, "ticket": item["id"],
            "note": ("已提交，但**必须人工点确认才会真的发出去**（现在还没发，别让客户以为马上就有）。"
                     "跟客户说如实说法，例如「已经帮你提交重发了 客服确认后就发给你」；"
                     "严禁说成「我帮你重发一次 稍等下 / 我这就给你发 / 马上发好」这类"
                     "让客户以为已经在处理、马上就能拿到的话（2026-10-18 就是这么踩的坑）；"
                     "可以给客户一条自己就能办的路：着急的话打商城客服电话 051883026697，补款补发卡密都能办；"
                     "严禁提工单、系统、AI、内部编号等词，也不要承诺具体完成时间。")}


def _needs_load():
    try:
        with open(NEEDS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _needs_save(d):
    try:
        os.makedirs(os.path.dirname(NEEDS_FILE), exist_ok=True)
        tmp = NEEDS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, NEEDS_FILE)
        return True
    except Exception:
        return False


def _save_requirement(sess, topic, detail="", product="", next_step="", status="跟进中"):
    """把挖出来的客户需求要点落到 state/customer_needs.json。

    同一 uid + 同一 topic 视为一条需求：已存在则合并更新（细节取更长的那条，
    次数 +1），不存在则新增。返回该客户已有需求概览，方便模型知道记过什么、不再重复问。
    """
    uid = str(sess.get("uid") or "").strip()
    topic = (topic or "").strip()[:60]
    if not uid:
        return {"ok": False, "note": "无法确定客户身份，未记录"}
    if not topic:
        return {"ok": False, "note": "需求主题为空，未记录"}
    st = (status or "").strip()
    if st not in NEEDS_STATUS:
        st = "跟进中"
    now = time.time()
    now_s = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M")

    d = _needs_load()
    rec = d.get(uid) or {"uid": uid, "nickname": (sess.get("nickname") or "")[:30],
                         "updated_at": now_s, "items": []}
    rec["nickname"] = rec.get("nickname") or (sess.get("nickname") or "")[:30]
    items = rec.get("items") or []

    hit = None
    for it in items:
        if (it.get("topic") or "").strip() == topic:
            hit = it
            break
    if hit is None:
        hit = {"topic": topic, "detail": "", "product": "", "next_step": "",
               "status": st, "source": "AI对话", "ts": now, "at": now_s,
               "updated_at": now_s, "hits": 0}
        items.append(hit)
    # 细节/下一步：新值非空就覆盖；新值比旧值长也覆盖（补充了更多信息）
    for key, val in (("detail", detail), ("product", product), ("next_step", next_step)):
        val = (val or "").strip()[:400]
        if not val:
            continue
        old = (hit.get(key) or "")
        if len(val) >= len(old):
            hit[key] = val
    hit["status"] = st
    hit["updated_at"] = now_s
    hit["hits"] = int(hit.get("hits", 0) or 0) + 1

    def _sk(x):
        try:
            return datetime.datetime.strptime(
                x.get("updated_at") or "", "%Y-%m-%d %H:%M").timestamp()
        except Exception:
            return float(x.get("ts") or 0)

    items.sort(key=_sk, reverse=True)
    rec["items"] = items[:NEEDS_MAX_PER_UID]
    rec["updated_at"] = now_s
    d[uid] = rec
    _needs_save(d)

    others = [{"主题": it.get("topic"), "状态": it.get("status")}
              for it in rec["items"] if it.get("topic") != topic][:4]
    return {"ok": True, "note": "需求已记录（面板「需求」页可见）。继续正常答复客户，"
                                "不要跟客户说「已记录/已存档/系统」这类词。",
            "本次": {"主题": topic, "状态": st},
            "该客户已有需求": len(rec["items"]), "其它需求": others}


def _check_stock(sess, keyword, limit=5):
    """查商品库存（对接站可用库存）。0 即暂时缺货。
    只返回库存数量，不返回对接站名称/余额——那是内部信息，不能让 AI 说给客户。
    """
    kwd = _strip_noise(str(keyword or "").strip()[:24])
    if len(kwd) < 2:
        return {"ok": False, "error": "关键词太短，请让客户说出商品名"}
    try:
        limit = max(1, min(int(limit or 5), 8))
    except Exception:
        limit = 5

    rows = []
    for term in [kwd] + [kwd[:n] for n in range(len(kwd) - 1, 1, -1)]:
        if len(term) < 2:
            break
        rows = _q("select goods_name,stock_num from xinmeng_goods_stock "
                  "where goods_name like '%%%s%%' order by stock_num desc limit %d"
                  % (_esc(term), limit))
        if rows:
            break

    out = []
    for r in rows:
        try:
            num = int(r[1])
        except Exception:
            num = 0
        item = {"商品": (r[0] or "")[:50], "库存": num,
                "有无货": "有货" if num > 0 else "缺货"}
        out.append(item)

    res = {"ok": True, "关键词": kwd}
    if not out:
        res["结果"] = []
        res["note"] = "没查到这个商品的库存记录，不要凭印象说有货或没货，交人工核实"
        return res
    res["结果"] = out
    res["note"] = ("库存为对接站可用库存，0 表示暂时缺货。"
                   "有货就说有货，缺货就照实说暂时缺货并让客户晚点再试；"
                   "严禁透露对接站、上游渠道等内部信息")
    return res


def _check_delivery(sess, ordersn):
    """核实订单发货状态，并给 AI 一个内部排查结论（不发给客户）。
    老板口径：支付后未发货，先看订单，再看对接站有没有余额；
    对接站有余额仍未发货，多半是微信支付监控手机掉线、回调没成功。
    """
    sn = str(ordersn or "").strip()[:40]
    if not sn:
        return {"ok": False, "error": "需要订单号，让客户把订单号发过来"}
    mid = sess.get("mid")
    if not mid:
        return {"ok": False, "error": "游客会话没法核实订单，让客户登录会员账号或把订单号交给人工"}

    rows = _q("select id,ordersn,goods_name,status,docking_status,create_time,total_price,"
              "goods_id,ifnull(recharge_account,''),ifnull(recharge_info,'') "
              "from xinmeng_order where ordersn='%s' and uid=%d limit 1"
              % (_esc(sn), int(mid)))
    if not rows:
        return {"ok": False, "error": "没找到这个订单号，让客户核对订单号"}

    r = rows[0]
    order_id = r[0]
    goods_name = (r[2] or "")
    status = r[3]
    create_time = _ts(r[5])
    total_price = _money(r[6])
    # 发货判定以 xinmeng_card 为准：订单表 recharge_* 实测几乎全空，只看它会 100% 误判
    cards = _order_cards(order_id)
    has_card = bool(cards) or bool((r[8] or "").strip() or (r[9] or "").strip())
    card_src = "卡密表" if cards else ("订单表" if has_card else "无")

    # 内部排查：库存 + 对接站余额（不出现在对客户话术里）
    inner = []
    try:
        gid = int(r[7])
        st = _q("select s.stock_num, d.balance from xinmeng_goods_stock s "
                "left join xinmeng_docking d on d.id=s.docking_id "
                "where s.goods_id=%d limit 1" % gid)
        if st:
            try:
                num = int(st[0][0])
            except Exception:
                num = 0
            bal = st[0][1] if len(st[0]) > 1 else None
            inner.append("库存=%d" % num)
            if num <= 0:
                inner.append("该商品库存为0")
            try:
                bal_f = float(bal)
            except Exception:
                bal_f = None
            if bal_f is not None:
                if bal_f <= 0:
                    inner.append("对接站余额为0，很可能是上游欠费导致没发货")
                else:
                    inner.append("对接站有余额")
    except Exception:
        pass

    st = str(status).strip()
    if has_card:
        shipped = "已发货"
        suggest = ("卡密已发放（%s %d 条），让客户到订单详情或商品页复制完整卡密；"
                   "不要承诺补发，也不要在对话里整段复述卡密" % (card_src, max(1, len(cards))))
        if cards:
            suggest += ("。客户说「兑换码不存在/无效」时，先让他核对是否复制完整（别带空格、别少复制），"
                        "仍不行再走 submit_action 交人工核实，不要直接判成没发货")
    elif st in ("-1", "4"):
        # 已取消的订单不该补发：补了就是白送
        shipped = "未发货（订单已取消）"
        suggest = "订单已取消，不要补发；问客户是不是要重新下单，或交人工确认"
    elif st == "5":
        shipped = "未发货（已退款）"
        suggest = "订单已退款，按退款处理，不要补发"
    elif st in ("0",):
        shipped = "未付款"
        suggest = "订单还没付款，让客户先完成付款"
    elif st in ("1", "2"):
        shipped = "处理中"
        suggest = "订单还在处理中，让客户稍等，不用重复提交"
    elif any("余额为0" in x for x in inner):
        shipped = "未发货"
        suggest = "疑似上游欠费/缺货，走 submit_action 提交补发或补单"
    elif any("库存为0" in x for x in inner):
        shipped = "未发货"
        suggest = "暂时缺货，走 submit_action 提交，或让客户晚点再试"
    else:
        shipped = "未发货"
        suggest = ("卡密表和订单表都查不到卡密（确认为未发货），多半是支付回调掉线（监控手机关机），"
                   "走 submit_action 提交补发货")

    out = {
        "ok": True,
        "订单号": sn,
        "商品": goods_name[:60],
        "下单时间": create_time,
        "金额": total_price,
        "订单状态": _status(status),
        "是否已发货": shipped,
        "卡密条数": len(cards),
        "卡密来源": card_src,
        "内部排查": "；".join(inner) or "无",
        "处理建议": suggest,
        "对客户说法": "我帮你查下 稍等",
        "note": ("「内部排查」「处理建议」「定性」「订单日志」「需人工核对微信到账」「核对指引」"
                 "都只给你自己判断用，绝不能把对接站、余额、回调、掉线、日志时间、内部编号"
                 "这些内容说给客户；对客户只念「对客户说法」那条，"
                 "或者按它的意思用口语重新说一遍（用「你」、少标点、别像机器人）。"),
    }
    if cards:
        # 只给掩码：够 AI 判断「发过了」，不够它整段复述出去
        c0 = cards[0]
        out["卡密样例"] = _mask_secret(c0.get("卡号", "")) or _mask_secret(c0.get("卡密", ""))
        out["卡密状态"] = c0.get("状态", "")

    # 挂上「悬空款」事实：订单日志时间线 + 定性 + **给客户说的话（老板语气，换着花样）**。
    # 「对客户说法」会被 hanging 按场景覆写——原来那句「我帮你查下 稍等」太干，
    # 客户一听就是机器人。只读商城库，不登录码支付；拿不到就静默跳过，绝不影响主流程。
    try:
        from ai import hanging as _hg
        _f = _hg.fact(sn)
        if _f.get("ok"):
            out["定性"] = _f.get("verdict", "")
            out["订单日志"] = [x.get("mark", "") for x in _f.get("log", [])][-6:]
            if _f.get("对客户说法"):
                out["对客户说法"] = _f.get("对客户说法")
            if _f.get("need_human"):
                out["需人工核对微信到账"] = True
                out["核对指引"] = _f.get("hint", "")
    except Exception:
        pass
    return out


_HANDLERS = {
    "get_my_profile": lambda s, a: _my_profile(s),
    "get_my_balance": lambda s, a: _my_balance(s),
    "get_my_orders": lambda s, a: _my_orders(s, a.get("limit", 5), a.get("status")),
    "get_order_detail": lambda s, a: _order_detail(s, a.get("ordersn", "")),
    "get_my_recharges": lambda s, a: _my_recharges(s, a.get("limit", 5)),
    "get_my_cards": lambda s, a: _my_cards(s),
    "search_goods": lambda s, a: _search_goods(s, a.get("keyword", ""), a.get("limit", 5)),
    "check_stock": lambda s, a: _check_stock(s, a.get("keyword", ""), a.get("limit", 5)),
    "check_delivery": lambda s, a: _check_delivery(s, a.get("ordersn", "")),
    "submit_action": lambda s, a: _submit_action(
        s, a.get("action", ""), a.get("summary", ""), a.get("text", ""), a.get("reason", ""),
        ordersn=a.get("ordersn", ""), goods_id=a.get("goods_id", ""),
        keyword=a.get("keyword", ""), note=a.get("note", "")),
    "find_alternative": lambda s, a: _find_alternative(s, a.get("ref", ""), a.get("limit", 3)),
    "push_goods": lambda s, a: _push_goods(s, a.get("goods_id", ""), a.get("keyword", ""),
                                          a.get("note", "")),
    "save_requirement": lambda s, a: _save_requirement(
        s, a.get("topic", ""), a.get("detail", ""), a.get("product", ""),
        a.get("next_step", ""), a.get("status", "跟进中")),
    "get_my_complaints": lambda s, a: _my_complains(s, a.get("limit", 5)),
}


def call(name, args, sess):
    """执行工具，永远返回字符串（供 LLM 阅读）。异常一律吞掉并返回可读错误。"""
    if name == "transfer_to_human":
        return "已转接人工"
    fn = _HANDLERS.get(name)
    if not fn:
        return "未知工具"
    try:
        res = fn(sess, args or {})
    except Exception as e:
        return "查询失败：" + str(e)[:120]
    txt = json.dumps(res, ensure_ascii=False)
    return txt[:1500]
