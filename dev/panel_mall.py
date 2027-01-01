# -*- coding: utf-8 -*-
"""panel_mall.py — 客户档案 / 试答沙盒 / 发消息 / 话术库 / 商城投诉

S2 拆分（2026-10-17）：从 kefu_panel.py 整段搬出，**逻辑一字未改**。
以后要改这块直接改本文件，别再把代码堆回 kefu_panel.py（那边只留 HTTP 层）。
"""
import json
import os
import re
import sys
import subprocess
import time
from panel_common import (  # noqa: F401
    AI_CFG, DEEPSEEK_KEY, MYCNF, SPEECH_JSON,
    SPEECH_SYNC, ST, kw, tsy,
)
from panel_ops import (_kefu_ids)  # noqa: F401
try:
    import complain_queue as cpltq
except Exception:  # 投影模块缺失时退化为旧行为（无 SLA 标记），不拖垮投诉页
    cpltq = None


# ---------------- v3：客户档案 / 试答沙盒 / 发消息 / 话术库管理 ----------------

def _esc_sql(s):
    return str(s if s is not None else "").replace("\\", "\\\\").replace("'", "\\'")


# P2-3 / P3-1（2026-10-18 审查方指令）：搜索关键词的输入校验。
# 现状是全项目 SQL 靠字符串拼接 + _esc_sql 手工转义；中期要换 pymysql 参数化，
# 短期先把最暴露的入口（投诉搜索 kw / 换货替代品关键词）收紧：
#   1) 字符集白名单——只放行中英数字与常见分隔符，引号/反斜杠/分号/注释符直接进不来
#      （连 _esc_sql 都摸不到它们，双保险）；
#   2) LIKE 通配符转义——% 和 _ 都在白名单内（真实数据里有：_ 见于昵称 h5user_1001），
#      所以必须转义，否则用户输入一个 % 就匹配全表、搜索失真（P3-1）；
#   3) 长度上限 40。
_KW_OK = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9 _\-\@\.\/#\:%]+$")


def _esc_like(s, maxlen=40):
    """搜索词清洗：白名单外字符剔除 + LIKE 通配符转义 + 限长。返回可安全拼进 LIKE 的串。"""
    t = str(s if s is not None else "").strip()[:maxlen]
    if not t:
        return ""
    if not _KW_OK.match(t):
        # 不整笔拒掉（用户体验差），只留合法字符——非法字符根本进不了 SQL
        t = "".join(ch for ch in t if _KW_OK.match(ch))
    if not t:
        return ""
    # 白名单内已无 ' 和 \ ，_esc_sql 这里兜个底（防以后白名单被放宽）
    t = _esc_sql(t)
    t = t.replace("%", "\\%").replace("_", "\\_")
    return t


def db_write(sql):
    p = subprocess.run(["mysql", "--defaults-file=" + MYCNF, "monkm", "-e", sql],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    ok = p.returncode == 0
    msg = (p.stderr or p.stdout or b"").decode("utf-8", "ignore").strip()
    return ok, msg


def sync_speech():
    p = subprocess.run([sys.executable, SPEECH_SYNC], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=60)
    return p.returncode == 0, (p.stdout or p.stderr or b"").decode("utf-8", "ignore").strip()


def speech_list():
    try:
        with open(SPEECH_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"items": [], "autoreply": []}


def speech_edit(sid, title, content):
    if not str(sid).isdigit():
        return False, "id 不合法"
    sets = []
    if title is not None:
        sets.append("name='%s'" % _esc_sql(title))
    if content is not None:
        sets.append("content='%s'" % _esc_sql(content))
    if not sets:
        return False, "没有要改的内容"
    ok, msg = db_write("update xinmeng_kefu_speechcraft set %s where id=%d"
                       % (",".join(sets), int(sid)))
    if not ok:
        return False, "写库失败：" + msg[:200]
    sync_speech()
    return True, "已更新话术 %s，AI 下次对话即生效" % sid


def speech_del(sid):
    if not str(sid).isdigit():
        return False, "id 不合法"
    ok, msg = db_write("delete from xinmeng_kefu_speechcraft where id=%d" % int(sid))
    if not ok:
        return False, "删除失败：" + msg[:200]
    sync_speech()
    return True, "已删除话术 %s" % sid


def _sess_of(uid):
    import kefu_ai
    sess = kefu_ai.resolve_session(str(uid), 0, 1)
    sess["uid"] = str(uid)
    return sess


# ---------------- v3.1：客户在线状态（商城 WS 在线登记，2026-10-18）----------------
# 商城 WS 服务把每个在线连接登记进 Redis（db8，前缀同 presence.json 的 cache_prefix）：
#   <前缀>ws_pc_<uid>   —— 该 uid 当前有活跃连接，TTL≈210s（客户端心跳/消息驱动刷新）
#   <前缀>ws_h5_<uid> / ws_app_<uid> —— 其他端通道（预留；目前线上只见 pc 通道）
#   <前缀>_ws_1_<uid>   —— 半小时内连接过的键，TTL≈1800s
# 语义：ws_* 存活 ≈ 客户约 3.5 分钟内在商城活跃；_ws_1_ 存活 ≈ 半小时内上过线。
# ⚠️ 不发心跳的客户端（例如我们自己的客服端）连接活着键也会掉——所以「未检出」
#    只说明没探到在线连接，不等于客户一定不在，UI 措辞按此设计，不写"客户已离开"。
PRESENCE_JSON = os.path.join(ST, "presence.json")
WS_CHANNELS = ("ws_pc_", "ws_h5_", "ws_app_")
WS_RECENT_KEY = "_ws_1_"
WS_RECENT_TTL = 1800


def _presence_redis():
    """读 presence.json 拿 redis db 与 key 前缀；读不到回退 db8 + 空前缀（不炸）。"""
    prefix, db = "", 8
    try:
        with open(PRESENCE_JSON, "r", encoding="utf-8") as f:
            c = json.load(f) or {}
        prefix = str(c.get("cache_prefix") or "")
        r = c.get("redis") or {}
        db = int(r.get("db") or 8)
    except Exception:
        pass
    return prefix, db


def _redis_ttl(db, key):
    """redis TTL：>0 剩余秒数；-1 永久；-2 键不存在（redis-cli 探不到也按 -2）。"""
    try:
        p = subprocess.run(["redis-cli", "-n", str(db), "ttl", key],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        return int((p.stdout or b"").decode("utf-8", "ignore").strip() or -2)
    except Exception:
        return -2


def online_status(uid):
    """客户是否在商城：只读 Redis 在线登记，零写、不惊动商城任何服务。"""
    u = str(uid or "").strip()
    out = {"online": False, "recent": False}
    if not u.isdigit():
        return out          # 游客 uid（非会员 id）没有会员身份，谈不上商城在线
    prefix, db = _presence_redis()
    for ch in WS_CHANNELS:
        ttl = _redis_ttl(db, prefix + ch + u)
        if ttl > 0:
            out.update({"online": True, "ch": ch.rstrip("_"), "ttl": ttl})
            return out
    ttl = _redis_ttl(db, prefix + WS_RECENT_KEY + u)
    if ttl > 0:
        out.update({"recent": True, "recent_ttl": ttl})
    return out


# ---------------- v3.2：客户消费水平 + AI 客户评估（2026-10-18 老板要求）----------------
# 面板「客户档案」要能一眼看出这人是不是优质客户/老客户/新客户。
# 两步走：先只读聚合商城消费数据（订单数/累计实付/首末单/退款/累计充值/注册时长），
# 再让 AI 按这些数据定性；AI 不可用（网络/密钥/超时）时按同一口径规则兜底，
# 面板永远有结论。结果按 uid + 数据指纹缓存 6 小时，不重复烧 token。
CUST_EVAL_FILE = os.path.join(ST, "cust_eval.json")
CUST_EVAL_TTL = 6 * 3600
CUST_EVAL_MAX = 300
# 消费统计窗口：只认近 1 年（老板 2026-10-18 要求「真实商城历史 1 年内有效数据」）
CUST_STATS_WINDOW = 365 * 86400
# 优质客户硬门槛：近 1 年有效订单 >= 5 笔即算，不论金额（老板 2026-10-18 定）
QUALITY_MIN_ORDERS = 5
# 另一条金额路径：近 1 年累计实付 >= 100 元（大额少量也算）
QUALITY_MIN_PAID = 100.0

# AI 定性口径（规则兜底与 prompt 用同一套，保证两者结论不会互相打脸）
# 2026-10-18 老板定稿：
#   * 有效订单 = 近 1 年内、已付款（pay_time>0）且未退款未取消（status 不在 4/5）；
#   * 优质客户 = 近 1 年有效订单 >= 5 笔，**不论金额**（老板原话）；
#     另保留一条金额路径：近 1 年累计实付 >= 100 元也认（大额少量）。
EVAL_SYS = """你是怪兽商城的客户价值评估助手。按给出的商城消费数据判断客户类型，只输出 JSON。

数据口径（很重要，别算错）：
  * 统计范围是**近 1 年**（商城真实历史订单，1 年以前的不再计入）。
  * 订单数 / 累计实付 **只统计有效订单**：近 1 年内、已付款（pay_time>0）、
    且未退款未取消。
  * 未付款单（下单没付钱、被系统关闭）和退款取消单 **不算消费、不算订单数**，
    它们只是"下单意向"，不能拿来证明这人有消费力。

类型口径（四选一）：
  优质客户：近 1 年有效订单 >= 5 笔（**不论金额**，老板定的硬门槛），
           或近 1 年累计实付 >= 100 元
  老客户  ：注册 >= 60 天且近 1 年至少有 1 笔有效订单
  新客户  ：首笔有效订单在 7 天内，或近 1 年没有有效订单
  普通客户：以上都不满足

只输出这一行 JSON，不要任何解释/代码块：
{"tag":"优质客户","reason":"30字内理由，要带数据（有效订单口径、近1年）","tip":"30字内接待建议"}"""
EVAL_FALLBACK_TIP = "正常接待即可"


def _f2(v):
    try:
        return "%.2f" % float(v or 0)
    except Exception:
        return "0.00"


def cust_stats(uid):
    """客户商城消费水平：只读聚合，零写。游客/查不到返回 ok=False。"""
    u = str(uid or "").strip()
    out = {"uid": u, "ok": False, "error": ""}
    if not u.isdigit():
        out["error"] = "游客会话，无会员账号"
        return out
    sess = _sess_of(u)
    mid = sess.get("mid")
    if not mid:
        out["error"] = "游客会话，无会员账号"
        return out
    out["ok"] = True
    out["mid"] = int(mid)
    out["nickname"] = sess.get("nickname") or ""
    try:
        # 第一列必须是必非空的 id（db_query 会 strip，两列且首列为空会少列）
        row = kw.db_query(
            "select id,level_id,ifnull(total_recharge_money,0),create_time,login_count "
            "from xinmeng_member where id=%d limit 1" % int(mid))
        p = (row or "").split("\t")
        if len(p) >= 5:
            out["level_id"] = int(p[1] or 0)
            out["recharge_sum"] = _f2(p[2])
            reg = int(p[3] or 0)
            out["reg_at"] = time.strftime("%Y-%m-%d", time.localtime(reg)) if reg > 0 else ""
            out["reg_days"] = max(0, int((time.time() - reg) // 86400)) if reg > 0 else 0
            out["login_count"] = int(p[4] or 0)
    except Exception:
        pass
    # 统计窗口：只认近 1 年（老板 2026-10-18 要求「历史 1 年内真实数据」）
    cut = int(time.time()) - CUST_STATS_WINDOW
    out["window_days"] = CUST_STATS_WINDOW // 86400
    try:
        # ⚠️ 只算「有效订单」：近 1 年内 + pay_time>0（真付了钱）+ status 不在 4/5（没退没取消）。
        # 2026-10-18 踩过：把所有单（含未付款、已关闭、已退款）都算进去，
        # uid 14564 共 8 单里只有 3 单有效，却被算成「累计 ¥89 / 7 单」→ 误判优质客户。
        row = kw.db_query(
            "select count(*),ifnull(sum(total_price),0),ifnull(min(create_time),0),"
            "ifnull(max(create_time),0) "
            "from xinmeng_order where uid=%d and pay_time>0 and status not in (4,5) "
            "and create_time>=%d" % (int(mid), cut))
        p = (row or "").split("\t")
        if len(p) >= 4:
            out["orders"] = int(p[0] or 0)
            out["paid_sum"] = _f2(p[1])
            fa, la = int(p[2] or 0), int(p[3] or 0)
            out["first_at"] = time.strftime("%Y-%m-%d", time.localtime(fa)) if fa > 0 else ""
            out["last_at"] = time.strftime("%Y-%m-%d", time.localtime(la)) if la > 0 else ""
    except Exception:
        pass
    try:
        # 无效单单独统计（同样限近 1 年），面板上如实摆出来但不混进消费力
        row = kw.db_query(
            "select sum(pay_time=0),sum(status in (4,5)),count(*) "
            "from xinmeng_order where uid=%d and create_time>=%d" % (int(mid), cut))
        p = (row or "").split("\t")
        if len(p) >= 3:
            out["unpaid"] = int(p[0] or 0)
            out["refunds"] = int(p[1] or 0)
            out["orders_all"] = int(p[2] or 0)
    except Exception:
        pass
    try:
        row = kw.db_query(
            "select ifnull(goods_name,'') from xinmeng_order where uid=%d and create_time>=%d "
            "order by id desc limit 1" % (int(mid), cut))
        if row:
            out["last_goods"] = (row.split("\t")[0] or "")[:40]
    except Exception:
        pass
    for k in ("orders", "paid_sum", "first_at", "last_at", "refunds", "unpaid", "orders_all",
              "recharge_sum", "reg_days", "login_count", "window_days"):
        out.setdefault(k, 0 if k in ("orders", "refunds", "unpaid", "orders_all",
                                     "reg_days", "login_count") else "")
    return out


def _eval_by_rules(st):
    """AI 不可用时的规则兜底：口径与 EVAL_SYS 完全一致。"""
    try:
        paid = float(st.get("paid_sum") or 0)
    except Exception:
        paid = 0.0
    orders = int(st.get("orders") or 0)
    days = int(st.get("reg_days") or 0)
    if orders >= QUALITY_MIN_ORDERS:
        tag = "优质客户"
        reason = "近 1 年有效订单 %d 笔（>=%d 不论金额），复购型客户" % (orders, QUALITY_MIN_ORDERS)
    elif paid >= QUALITY_MIN_PAID:
        tag = "优质客户"
        reason = "近 1 年累计实付 %.2f 元，大额客户" % paid
    elif days >= 60 and orders >= 1:
        tag = "老客户"
        reason = "注册 %d 天、近 1 年 %d 笔有效订单，回头客" % (days, orders)
    elif orders == 0:
        tag = "新客户"
        reason = "注册 %d 天，近 1 年还没有有效订单" % days
    else:
        tag = "新客户"
        reason = "首单较近（近 1 年有效 %d 单，累计 %.2f 元）" % (orders, paid)
    return {"tag": tag, "reason": reason, "tip": EVAL_FALLBACK_TIP, "by": "rules"}


def _eval_cache_load():
    try:
        with open(CUST_EVAL_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _eval_cache_save(cache):
    try:
        if len(cache) > CUST_EVAL_MAX:               # 只留最近的一半，防无限涨
            keep = sorted(cache.items(), key=lambda kv: kv[1].get("at", 0))[-CUST_EVAL_MAX // 2:]
            cache = dict(keep)
        tmp = CUST_EVAL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, CUST_EVAL_FILE)
    except Exception:
        pass


def _eval_parse(text):
    """从模型输出里抠 JSON：剥代码块 → 找第一个 { 到最后一个 } → 解析。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1]
        if t.endswith("```"):
            t = t[:-3]
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        r = json.loads(t[i:j + 1])
    except Exception:
        return None
    if not isinstance(r, dict) or not r.get("tag"):
        return None
    tag = str(r.get("tag") or "")[:12]
    if tag not in ("优质客户", "老客户", "新客户", "普通客户"):
        return None
    return {"tag": tag,
            "reason": str(r.get("reason") or "")[:60],
            "tip": str(r.get("tip") or EVAL_FALLBACK_TIP)[:60],
            "by": "ai"}


def cust_eval(uid, refresh=0):
    """AI 评估客户类型（优质/老/新/普通）+ 理由 + 接待建议。带 6h 缓存，AI 挂了走规则兜底。"""
    # ⚠️ 路由那边 refresh 来自 query string（"0"/"1" 字符串）——非空字符串都是真值，
    # 必须转成数字再判断，否则缓存判定会被永远跳过，每次开档案都真调一次模型烧 token。
    try:
        refresh = int(refresh or 0)
    except Exception:
        refresh = 0
    st = cust_stats(uid)
    if not st.get("ok"):
        return {"ok": False, "error": st.get("error") or "查不到会员", "stats": st}
    fp = "%s|%s|%s|%s|%s" % (st.get("orders"), st.get("paid_sum"), st.get("first_at"),
                             st.get("reg_days"), st.get("recharge_sum"))
    now = time.time()
    cache = _eval_cache_load()
    hit = cache.get(str(uid)) or {}
    if not refresh and hit.get("fp") == fp and now - float(hit.get("at") or 0) < CUST_EVAL_TTL:
        r = dict(hit.get("r") or {})
        r.update({"ok": True, "cached": 1, "stats": st})
        return r
    r = None
    try:
        import deepseek
        llm = deepseek.DeepSeek(DEEPSEEK_KEY)
        brief = ("uid=%s 昵称=%s 等级id=%s 注册=%s(%s天) 登录次数=%s "
                 "【统计范围：近 %s 年】近1年有效订单数=%s 近1年累计实付=%s元 首单=%s 最近下单=%s "
                 "(近1年已下单总数=%s，其中未付款=%s、退款或取消=%s，这些不算消费) "
                 "累计充值=%s元 最近购买=%s"
                 % (st.get("uid"), st.get("nickname") or "-", st.get("level_id") or "-",
                    st.get("reg_at") or "-", st.get("reg_days"), st.get("login_count"),
                    int(st.get("window_days") or 365) // 365,
                    st.get("orders"), st.get("paid_sum"), st.get("first_at") or "无",
                    st.get("last_at") or "无", st.get("orders_all"), st.get("unpaid"),
                    st.get("refunds"), st.get("recharge_sum"),
                    st.get("last_goods") or "无"))
        m = llm.chat([{"role": "system", "content": EVAL_SYS},
                      {"role": "user", "content": brief}],
                     temperature=0.3, max_tokens=200)
        r = _eval_parse(m.get("content"))
    except Exception:
        r = None
    if not r:
        r = _eval_by_rules(st)
    cache[str(uid)] = {"fp": fp, "at": now, "r": r}
    _eval_cache_save(cache)
    r = dict(r)
    r.update({"ok": True, "cached": 0, "stats": st})
    return r


def customer_info(uid):
    """客户档案：复用 AI 自己的取数工具，保证和 AI 看到的完全一致。"""
    from ai import datatools
    sess = _sess_of(uid)
    out = {"uid": str(uid), "ok": True, "err": ""}
    lv = {1: "黄金会员", 2: "白银会员", 3: "青铜会员"}
    try:
        # level_id 以前从 sess 取，而 resolve_session 不查会员表 → 档案里人人都是
        # 「未登录/游客」（假的）。商城客服设置已关游客咨询，会话 uid 必是会员 id，
        # 这里直接查会员表拿真实等级；只有真的取不到 mid 才保留游客字样。
        lid = 0
        if sess.get("mid"):
            row = kw.db_query("select level_id from xinmeng_member where id=%d limit 1"
                              % int(sess["mid"]))
            if row:
                try:
                    lid = int(str(row).strip().split("\n")[0] or 0)
                except Exception:
                    lid = 0
        out["level"] = lv.get(lid, "普通会员" if sess.get("mid") else "未登录/游客")
        out["level_id"] = lid or None
        out["nickname"] = sess.get("nickname") or ""
    except Exception:
        pass
    out["online"] = online_status(uid)
    for key, name, args in (("profile", "get_my_profile", {}),
                            ("balance", "get_my_balance", {}),
                            ("orders", "get_my_orders", {"limit": 8}),
                            ("recharges", "get_my_recharges", {"limit": 8}),
                            ("cards", "get_my_cards", {})):
        try:
            raw = datatools.call(name, args, sess)
            try:
                out[key] = json.loads(raw)
            except Exception:
                out[key] = raw
        except Exception as e:
            out[key] = None
            out["err"] = str(e)[:120]
    return out


def sandbox(uid, text):
    """AI 试答：走完整的 decide 流程，但绝不发送。"""
    import kefu_ai
    from ai import engine
    import deepseek
    try:
        with open(AI_CFG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        llm = deepseek.DeepSeek(DEEPSEEK_KEY)
        sess = _sess_of(uid)
        hist = kefu_ai.session_history(str(uid), 10 ** 12, kefu_ids=_kefu_ids()) or []
        hist = [{"from": h.get("from"), "msn": h.get("msn")} for h in hist]
        r = engine.decide(llm, sess, hist, text, cfg)
        return {"ok": True, "action": r.get("action", ""), "text": r.get("text", ""),
                "used": r.get("used") or [], "transfer": (r.get("transfer") or {}).get("reason", ""),
                "error": r.get("error", ""), "ticket": r.get("ticket", "")}
    except Exception as e:
        return {"ok": False, "text": "", "used": [], "error": str(e)[:200]}


def send_msg(uid, text):
    text = (text or "").strip()
    if not text:
        return False, "内容为空"
    if len(text) > 500:
        return False, "太长（上限 500 字）"
    cfg = kw.load_cfg()
    ok, detail = kw.ws_send(cfg, str(uid), text)
    return bool(ok), ("已发给 uid=%s" % uid) if ok else ("发送失败：%s" % str(detail)[:150])


# ---------------- 商城投诉（订单 → 投诉管理） ----------------
# 读：本机 MySQL 只读 SELECT（零写、不碰商城任何文件）
# 写：只走商城后台官方接口 POST /airuan/complain/dual，和后台页面点「提交处理」完全同一条链路
MALL_HOST = "gl.monkm.cn"
# 签名盐 2026-10-18（P1-3）从源码移到 state/mall_admin.json：源码外泄即可伪造签名，
# 盐与账密同处管理。代码里不再留任何写死的值——读不到就明确报错，绝不静默回退。
MALL_CFG = os.path.join(ST, "mall_admin.json")
MALL_TOK_TTL = 5400
_mall_tok = {"tok": "", "at": 0.0}
CPLT_ST = {1: ("等待处理", "dn"), 2: ("正在处理", "wn"), 3: ("处理完成", "ok"), 4: ("终止售后", "")}


def _md5(s):
    import hashlib
    return hashlib.md5((s or "").encode("utf-8")).hexdigest()


def _mall_salt():
    """签名盐：只从 state/mall_admin.json 的 salt 字段读（P1-3，2026-10-18）。

    以前硬编码在源码里（反模式：源码外泄即可伪造后台请求签名）。
    现在盐与商城后台账密同文件管理；读不到就抛错，绝不回退写死的值——
    静默回退等于把刚堵上的洞又留一道暗门。
    """
    c = _mall_cfg()
    s = str(c.get("salt") or "").strip()
    if not s:
        raise RuntimeError("未配置商城签名盐（state/mall_admin.json 缺少 salt 字段）")
    return s


def _mall_sign():
    """后台请求签名：Sign = md5(md5(N + t)) + t，N = md5(SALT)，t 为秒级时间戳。"""
    t = str(int(time.time()))
    return _md5(_md5(_md5(_mall_salt()) + t)) + t


def _mall_cfg():
    try:
        with open(MALL_CFG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _mall_req(method, path, body=None, tok=None, timeout=25):
    import ssl
    import urllib.request
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    hdr = {"Content-Type": "application/json", "Accept": "application/json", "Sign": _mall_sign()}
    if tok:
        hdr["Authorization"] = "Bearer " + tok
    if data:
        hdr["Content-Length"] = str(len(data))
    req = urllib.request.Request("https://" + MALL_HOST + path, data=data, headers=hdr, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:
        raw = r.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except Exception:
        return {"code": -1, "msg": raw[:200]}


def mall_token(force=False):
    now = time.time()
    if not force and _mall_tok["tok"] and now - _mall_tok["at"] < MALL_TOK_TTL:
        return _mall_tok["tok"]
    c = _mall_cfg()
    u, p = str(c.get("user") or ""), str(c.get("pass") or "")
    if not u or not p:
        raise RuntimeError("未配置商城后台账号（state/mall_admin.json）")
    r = _mall_req("POST", "/airuan/login",
                  {"username": u, "password": p, "captchaType": "blockPuzzle", "captchaVerification": ""})
    tok = str(((r or {}).get("data") or {}).get("token") or "")
    if not tok:
        raise RuntimeError("商城后台登录失败：" + json.dumps(r, ensure_ascii=False)[:160])
    _mall_tok["tok"], _mall_tok["at"] = tok, now
    return tok


def db_rows(sql):
    """只读查询。用 --xml 输出：内容里带制表符/换行也不会把列切坏。"""
    import xml.etree.ElementTree as ET
    p = subprocess.run(["mysql", "--defaults-file=" + MYCNF, "monkm", "--xml", "-e", sql],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or b"").decode("utf-8", "ignore").strip()[:200])
    out = []
    for row in ET.fromstring(p.stdout.decode("utf-8", "replace")).findall("row"):
        d = {}
        for f in row.findall("field"):
            d[f.get("name")] = f.text
        out.append(d)
    return out


def _cplt_thread(raw):
    try:
        arr = json.loads(raw or "[]")
    except Exception:
        arr = []
    if isinstance(arr, dict):
        arr = [arr]
    out = []
    for m in arr:
        if not isinstance(m, dict):
            continue
        out.append({"from": "kefu" if int(m.get("type") or 0) == 1 else "user",
                    "ts": int(m.get("time") or 0),
                    "screenshot": m.get("screenshot") or "",
                    "msn": m.get("content") or ""})
    return out


def _ts_str(t):
    try:
        t = int(t or 0)
    except Exception:
        return ""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t > 0 else ""


CPLT_COLS = ("id,uid,nickname,goods_name,goods_id,subject,ordersn,order_id,status,"
             "create_time,update_time,reply_time,total_price,supplier_name,content")


def _cplt_shape(r):
    th = _cplt_thread(r.get("content"))
    r.pop("content", None)
    last = th[-1] if th else {}
    for k in ("id", "uid", "goods_id", "order_id", "status", "create_time", "update_time", "reply_time"):
        try:
            r[k] = int(r.get(k) or 0)
        except Exception:
            r[k] = 0
    r["thread"] = th
    r["msgs"] = len(th)
    r["at"] = _ts_str(r.get("create_time"))
    r["up_at"] = _ts_str(r.get("update_time") or r.get("create_time"))
    r["reply_at"] = _ts_str(r.get("reply_time"))
    r["last"] = (("客服：" if last.get("from") == "kefu" else "") + (last.get("msn") or ""))[:160]
    r["last_from"] = last.get("from") or ""
    r["st_cn"], r["st_kind"] = CPLT_ST.get(r["status"], ("未知", ""))
    r["waited_min"] = max(0, int((time.time() - r["create_time"]) // 60)) if r["create_time"] else 0
    return r


CPLT_FLTS = ("unclaimed", "overdue", "money", "suspended", "backlog", "claimed")


def _cplt_q_merge(items, qmap=None):
    """把 complain_queue 投影（认领/风险/SLA/兜底）合并到投诉行；无投影则给保守默认值。"""
    if not isinstance(items, list):
        return items
    if qmap is None and cpltq is not None:
        try:
            qmap = cpltq.get_map()
        except Exception:
            qmap = {}
    qmap = qmap or {}
    for it in items:
        try:
            cid = int(it.get("id") or 0)
        except Exception:
            cid = 0
        q = qmap.get(cid) or {}
        mall_st = int(it.get("status") or 0)
        open_mall = mall_st in (1, 2)
        it["ticket_id"] = q.get("ticket_id") or (("cplt:%d" % cid) if cid else "")
        it["q_status"] = q.get("status") or ("unclaimed" if open_mall else "closed")
        it["assignee"] = q.get("assignee") or ""
        it["claimed_at"] = q.get("claimed_at") or ""
        it["risk"] = q.get("risk") or "normal"
        it["risk_manual"] = bool(q.get("risk_manual"))
        it["sla_mode"] = q.get("sla_mode") or ""
        it["sla_class"] = q.get("sla_class") or "normal"
        it["level_now"] = int(q.get("level_now") or 0)
        it["first_due_at"] = q.get("first_due_at") or ""
        it["claim_due_at"] = q.get("claim_due_at") or ""
        it["stale_due_at"] = q.get("stale_due_at") or ""
        it["first_due_ts"] = int(q.get("first_due_ts") or 0)
        it["claim_due_ts"] = int(q.get("claim_due_ts") or 0)
        it["stale_due_ts"] = int(q.get("stale_due_ts") or 0)
        it["unclaimed"] = bool(q.get("unclaimed"))
        it["overdue_first"] = bool(q.get("overdue_first"))
        it["overdue_first_min"] = int(q.get("overdue_first_min") or 0)
        it["overdue_claim"] = bool(q.get("overdue_claim"))
        it["overdue_claim_min"] = int(q.get("overdue_claim_min") or 0)
        it["stale_overdue"] = bool(q.get("stale_overdue"))
        it["stale_overdue_min"] = int(q.get("stale_overdue_min") or 0)
        it["backlog"] = bool(q.get("backlog"))
        it["needs_owner_decision"] = bool(q.get("needs_owner_decision"))
        it["owner_summary"] = q.get("owner_summary") or ""
        it["note"] = q.get("note") or ""
        it["lock_ver"] = int(q.get("lock_ver") or 0)
        it["group_key"] = q.get("group_key") or ""
        it["linked_session_uid"] = q.get("linked_session_uid") or ""
        it["soothe_count"] = int(q.get("soothe_count") or 0)
        it["last_soothe_ts"] = int(q.get("last_soothe_ts") or 0)
        it["first_reply_at"] = _ts_str(q.get("first_reply_ts") or 0)
        it["last_customer_at"] = _ts_str(q.get("last_customer_ts") or 0)
        it["last_kefu_at"] = _ts_str(q.get("last_kefu_ts") or 0)
        it["other_replied"] = bool(q.get("other_replied"))
        it["overdue"] = bool(q.get("overdue_first") or q.get("overdue_claim")
                             or q.get("stale_overdue"))
        if not open_mall:
            it["unclaimed"] = False
            it["overdue"] = False
            it["overdue_first"] = False
            it["overdue_claim"] = False
            it["stale_overdue"] = False
    return items


def _cplt_match_flt(it, flt):
    if not flt:
        return True
    if flt == "unclaimed":
        return bool(it.get("unclaimed")) and it.get("sla_mode") != "suspended"
    if flt == "overdue":
        return bool(it.get("overdue"))
    if flt == "money":
        return it.get("sla_class") == "money" and it.get("status") in (1, 2)
    if flt == "suspended":
        return it.get("sla_mode") == "suspended" and it.get("status") in (1, 2)
    if flt == "backlog":
        return bool(it.get("backlog"))
    if flt == "claimed":
        return it.get("q_status") in ("claimed", "waiting_owner")
    return True


def _cplt_urgency(it):
    """逾期优先，其次级别、资金类、等待时长。返回升序排序键。"""
    over = bool(it.get("overdue"))
    suspended = it.get("sla_mode") == "suspended"
    od = max(int(it.get("overdue_first_min") or 0), int(it.get("overdue_claim_min") or 0),
             int(it.get("stale_overdue_min") or 0))
    # 逾期最紧急按逾期最久；同档资金类 > 普通；同档等待最久优先
    return (0 if over else 1,
            -int(it.get("level_now") or 0),
            1 if suspended else 0,
            0 if it.get("sla_class") == "money" else 1,
            -od,
            int(it.get("create_time") or 0),
            -int(it.get("id") or 0))


def _cplt_query_rows(where_sql, lim=None, off=0):
    sql = "select %s from xinmeng_complain where %s order by id desc" % (CPLT_COLS, where_sql)
    if lim is not None:
        sql += " limit %d offset %d" % (int(lim), int(off))
    out = []
    for r in db_rows(sql):
        out.append(_cplt_shape(r))
    return out


def complains(status=0, page=1, limit=30, kw="", flt=""):
    where = ["delete_time=0"]
    try:
        st = int(status or 0)
    except Exception:
        st = 0
    if st not in (0, 1, 2, 3, 4):
        st = 0
    if st:
        where.append("status=%d" % st)
    k = str(kw or "").strip()
    if k:
        # P2-3/P3-1：白名单清洗 + LIKE 通配符转义（见 _esc_like）
        e = _esc_like(k)
        if e:
            if e.isdigit():
                where.append("(id=%s or uid=%s or ordersn like '%%%s%%' or nickname like '%%%s%%' or goods_name like '%%%s%%')" % (e, e, e, e, e))
            else:
                where.append("(ordersn like '%%%s%%' or nickname like '%%%s%%' or goods_name like '%%%s%%' or subject like '%%%s%%')" % (e, e, e, e))
    w = " and ".join(where)
    try:
        lim = max(1, min(int(limit or 30), 100))
    except Exception:
        lim = 30
    try:
        pg = max(1, int(page or 1))
    except Exception:
        pg = 1
    flt = str(flt or "").strip().lower()
    if flt not in CPLT_FLTS:
        flt = ""
    # 面板懒同步兜底（30s 一次；失败不影响读旧投影）
    if cpltq is not None:
        try:
            cpltq.sync_if_due()
        except Exception:
            pass
    qmap, qcounts = {}, {}
    if cpltq is not None:
        try:
            qmap = cpltq.get_map()
            qcounts = cpltq.counts(items=list(qmap.values()))
            if qcounts.get("backlog_open"):
                qcounts["backlog_summary"] = cpltq.backlog_summary()
        except Exception:
            qmap, qcounts = {}, {}
    start = (pg - 1) * lim
    items = []
    open_rows = []
    try:
        if st in (0, 1, 2):
            w_open = list(where)
            if st == 0:
                w_open.append("status in (1,2)")
            open_rows = _cplt_query_rows(" and ".join(w_open), lim=2000, off=0)
            _cplt_need_flag(open_rows)
            _cplt_q_merge(open_rows, qmap)
            if flt:
                open_rows = [it for it in open_rows if _cplt_match_flt(it, flt)]
            open_rows.sort(key=_cplt_urgency)

        if st in (1, 2):
            total = len(open_rows)
            items = open_rows[start:start + lim]
        elif st in (3, 4):
            if flt:
                total = 0
            else:
                rows = db_rows("select count(*) c from xinmeng_complain where %s" % w)
                total = int((rows[0] if rows else {}).get("c") or 0)
                items = _cplt_query_rows(w, lim=lim, off=start)
                _cplt_need_flag(items)
                _cplt_q_merge(items, qmap)
        else:  # st == 0
            if flt:
                total = len(open_rows)
                items = open_rows[start:start + lim]
            else:
                w_closed = w + " and status in (3,4)"
                rows = db_rows("select count(*) c from xinmeng_complain where %s" % w_closed)
                closed_total = int((rows[0] if rows else {}).get("c") or 0)
                total = len(open_rows) + closed_total
                need = lim
                if start < len(open_rows):
                    items = open_rows[start:start + need]
                    need -= len(items)
                if need > 0:
                    c_off = max(0, start - len(open_rows))
                    crows = _cplt_query_rows(w_closed, lim=need, off=c_off)
                    _cplt_need_flag(crows)
                    _cplt_q_merge(crows, qmap)
                    items += crows
    except Exception as e:
        return {"items": [], "total": 0, "wait": 0, "error": str(e)[:200],
                "counts": qcounts, "flt": flt}
    wait = 0
    try:
        rows = db_rows("select count(*) c from xinmeng_complain where delete_time=0 and status=1")
        wait = int((rows[0] if rows else {}).get("c") or 0)
    except Exception:
        pass
    return {"items": items, "total": total, "wait": wait, "page": pg, "limit": lim,
            "counts": qcounts, "flt": flt}


def complain_get(cid):
    try:
        cid = int(cid)
    except Exception:
        return None
    if cpltq is not None:
        try:
            cpltq.sync_if_due()
        except Exception:
            pass
    try:
        rows = db_rows("select %s from xinmeng_complain where id=%d" % (CPLT_COLS, cid))
    except Exception:
        return None
    if not rows:
        return None
    _cplt_need_flag([rows[0]])
    it = _cplt_shape(rows[0])
    if cpltq is not None:
        try:
            q = cpltq.get_item(cid)
            _cplt_q_merge([it], {cid: q} if q else {})
        except Exception:
            pass
    return it


def complain_reply(cid, content, status=2):
    """回复投诉：只走商城后台官方接口 /airuan/complain/dual。"""
    content = (content or "").strip()
    if not content:
        return False, "回复内容为空"
    if len(content) > 2000:
        return False, "回复太长（上限 2000 字；商城后台实测可容纳长指引文本）"
    try:
        cid = int(cid)
    except Exception:
        return False, "投诉 id 不合法"
    try:
        st = int(status or 2)
    except Exception:
        st = 2
    if st not in (2, 3, 4):
        st = 2
    try:
        rows = db_rows("select uid,ordersn,order_id from xinmeng_complain where id=%d" % cid)
    except Exception as e:
        return False, "读单失败：" + str(e)[:160]
    if not rows:
        return False, "找不到投诉 %d" % cid
    ordersn = rows[0].get("ordersn") or ""
    cplt_uid = str(rows[0].get("uid") or "").strip()
    try:
        cplt_oid = int(rows[0].get("order_id") or 0)
    except Exception:
        cplt_oid = 0
    payload = {"id": cid, "ordersn": ordersn, "content": content, "screenshot": "", "status": st}
    r, err = None, ""
    for attempt in (0, 1):
        try:
            r = _mall_req("POST", "/airuan/complain/dual", payload, tok=mall_token(force=bool(attempt)))
            break
        except Exception as e:
            err = str(e)[:160]
    if r is None:
        return False, "提交失败：" + err
    # 以数据库为准判定成败：不依赖后台返回码的字面量
    okdb = False
    try:
        chk = db_rows("select content from xinmeng_complain where id=%d" % cid)
        th = _cplt_thread((chk[0] if chk else {}).get("content"))
        if th and th[-1].get("msn") == content and th[-1].get("from") == "kefu":
            okdb = True
    except Exception:
        pass
    if not okdb and int((r or {}).get("code") or 0) != 200:
        return False, "提交失败：" + str((r or {}).get("msg") or r)[:160]
    detail = "已回复投诉 %d，状态改为「%s」" % (cid, CPLT_ST[st][0])
    # 售后联动：只找**同订单**的会话待办（同 uid 不同订单不连坐）。
    # 默认只提示不自动销账（af_sync_auto_close=true 才自动销），反向永不自动回复投诉。
    if tsy is not None and st in (3, 4):
        try:
            r2 = tsy.on_complain_closed({"id": cid, "uid": cplt_uid,
                                         "ordersn": ordersn, "order_id": cplt_oid})
            if r2.get("closed"):
                detail += "；已同步销账该订单的会话待办 uid=%s" % r2.get("uid")
            elif r2.get("linked"):
                detail += "；该订单还有会话待办 uid=%s（点待办页销账）" % r2.get("uid")
        except Exception:
            pass
    return True, detail


def complain_wait():
    try:
        rows = db_rows("select count(*) c from xinmeng_complain where delete_time=0 and status=1")
        return int((rows[0] if rows else {}).get("c") or 0)
    except Exception:
        return 0



def _cplt_need_flag(items):
    """给投诉条目标「同订单有没有会话待办」+「这笔订单换过货没」（防两个通道重复换）。"""
    if not isinstance(items, list):
        return items
    try:
        _swp = _swap_index()
    except Exception:
        _swp = {}
    for it in items:
        try:
            it["swap_done"] = _swp.get(str(it.get("ordersn") or "").strip())
        except Exception:
            it["swap_done"] = None
    if tsy is None:
        return items
    for it in items if isinstance(items, list) else []:
        nd = tsy.linked_need(it)
        it["has_need"] = bool(nd)
        if nd:
            try:
                it["need_wait_min"] = int((time.time() - float(nd.get("ts", time.time()))) // 60)
            except Exception:
                it["need_wait_min"] = 0
            it["need_kind"] = str(nd.get("kind") or "")[:20]
        else:
            it["need_wait_min"] = 0
            it["need_kind"] = ""
    return items



def _swap_index(limit=300):
    """订单号 -> 最近一次换货记录（供待办/投诉行标「已换货」，避免两边重复换）。"""
    out = {}
    try:
        from ai import afguard as ag
    except Exception:
        return out
    try:
        for it in ag.recent(limit):
            k = str(it.get("ordersn") or "").strip()
            if not k or it.get("reset"):
                continue
            out[k] = {"at": it.get("at", ""), "alt": it.get("alt_name", ""),
                      "channel_cn": it.get("channel_cn", ""), "mode": it.get("mode", ""),
                      "by": it.get("by", ""), "id": it.get("id", "")}
    except Exception:
        pass
    return out
