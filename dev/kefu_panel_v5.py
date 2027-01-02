#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_panel.py — 怪兽商城 AI 值守台 (v3.0)
==========================================
v2 的基础上做三件事：能真正"办事"、能看清客户、手机能用。

v3 新增（服务端）
  * /api/customer  客户档案：等级、余额、最近订单、充值、卡密（只读，直接复用 AI 的取数工具）
  * /api/sandbox   AI 试答沙盒：输入一句话看 AI 会怎么答、用了哪些工具，**不发送给客户**
  * /api/send      以客服身份直接给客户发一句话（真人接管，不用回商城后台）
  * /api/speech    话术库管理：改、删已转正话术（v2 只能加不能改），改完自动同步进 AI
  * /api/stats     今日数据看板：处理量、转人工、静默、发送失败、平均响应耗时

v3 新增（手机端）
  * 移动优先：单列卡片、按钮一律 ≥44px、正文 15px、无横向滚动
  * 顶部横向 tab 切换（待办/会话/工单/话术/试答/数据），不用拖长页面
  * 客户档案用全屏抽屉，手机上能完整看订单和卡密
  * 状态栏固定在顶部：模式、急停、刷新一眼可见

安全
  * 只监听 127.0.0.1，由 nginx 反代（HTTPS）；面板自身再做一次 HTTP Basic 鉴权
  * 写接口白名单：工单确认/驳回、会话释放/撤回、话术增删改正、发消息、急停、模式切换
"""

# ===== S2 拆分（2026-10-17）：业务按域搬去了 panel_*.py，本文件只留 HTTP 层 =====
#   panel_common.py     导入与全局常量（BASE / ST / AUTH / kw / ka / kl / kr / magic_link）
#   panel_ops.py        会话释放 / 急停 / 鉴权 / 操作口令 / 码支付登录态
#   panel_data.py       数据采集、统计、hq 归档、客户需求档案、overview / stream
#   panel_mall.py       客户档案 / 试答沙盒 / 发消息 / 话术库 / 商城投诉
#   panel_aftersale.py  售后单据对齐、换货批准、悬空款补单、工单联动
#   panel_cfg.py        模型接口、AI 售后权限、人工接管自动判断
# 拆分原则：只做搬运不改逻辑。新增/改动一律落到对应模块，不要再往本文件堆代码。
import json
import os
import re
import sys
import glob
import shutil
import datetime
import secrets
import subprocess
import time
import base64
import posixpath
import hashlib        # 大屏 IP 分布缓存的 key 用（构建锚点要求 json/os/sys 连续，别插中间）

from panel_common import (  # noqa: F401
    AI_AUTO, AI_CFG, AI_LOG, AI_RELEASE,
    AI_SILENCE, AUDIT_DIR, AUTH_FILE, BASE,
    BIND, DEEPSEEK_KEY, HQ_HIST, HQ_HIST_MAX,
    HUMAN_Q, MYCNF, NEEDS_FILE, PAUSE_FILE,
    PORT, SERVICES, SPEECH_JSON, SPEECH_SYNC,
    ST, ka, kl, kr,
    kw, magic_link, tsy, _WLOCK,
)
from panel_ops import (  # noqa: F401
    _kefu_ids, release_uid, _auto_del, unrelease_uid,
    set_pause, set_mode, ensure_auth, AUTH,
    OPS_FILE, OPS_FAIL_MAX, OPS_FAIL_WIN, OPS_LOCK_SEC,
    _OPS_FAILS, _OPS_LOCK_UNTIL, _ops_hash, ops_load,
    ops_state, ops_check, ops_set, ops_gate, _ops_rc,
    WL_STATUS, WL_STALE_MIN, wl_status,
)
try:
    import panel_ai_cmd                       # noqa: F401  AI 指挥台（只读商城查询）
except Exception:
    panel_ai_cmd = None
try:
    import panel_clawbot                      # noqa: F401  clawbot 推送状态与授权（2026-10-25）
except Exception:
    panel_clawbot = None
try:
    import panel_mall_refund                  # noqa: F401  订单立即退款（2026-11-18，动钱四道闸）
except Exception:
    panel_mall_refund = None
try:
    import panel_update                       # noqa: F401  管理后台系统更新（PR → 合并 → 点按钮）
except Exception:
    panel_update = None
try:
    import push_fmt                            # noqa: F401  微信推送免密直链的短链跳转
except Exception:
    push_fmt = None
try:
    import complain_queue as cpltq             # noqa: F401  PR-A 投诉待办投影 / SLA / 认领
except Exception:
    cpltq = None
try:
    import panel_upstream                      # noqa: F401  v5.9 上游售后清单（只读核对 + 草稿/复制 + 22:00 短提醒）
except Exception:
    panel_upstream = None
from panel_mall import (  # noqa: F401
    _esc_sql, db_write, sync_speech, speech_list,
    speech_edit, speech_del, _sess_of, customer_info,
    online_status, cust_stats, cust_eval,
    sandbox, send_msg, MALL_HOST,
    MALL_CFG, MALL_TOK_TTL, _mall_tok, CPLT_ST,
    _md5, _mall_sign, _mall_cfg, _mall_req,
    mall_token, db_rows, _cplt_thread, _ts_str,
    CPLT_COLS, _cplt_shape, complains, complain_get,
    complain_reply, complain_wait, _cplt_need_flag, _swap_index,
)
from panel_aftersale import (  # noqa: F401
    _shape_cplt_brief, _open_cplt_rows, open_cplts, _act_cn,
    hanging_supplement, swap_pre, swap_approve, _hanging_scan,
    _acts_with_link, sync_get, sync_set, sync_view,
)
from panel_cfg import (  # noqa: F401
    AI_DIR, MODEL_DEFS, _MODEL_BY_ID, _is_placeholder,
    _key_mask, _key_read, _ai_cfg, models_get,
    model_save, AF_TIERS, _AF_TIER_IDS, _AF_TIER_CN,
    af_tier_get, af_tier_set, AUTO_KEYS, AUTO_SEC_DEFAULTS,
    AUTO_DEFAULT_MIN, _sec2min, ai_auto_get, ai_auto_set,
)
from panel_data import (  # noqa: F401
    today_audit, _minutes_since, _norm_txt, sessions,
    svc_state, health, stats, hist_load,
    hist_save, hist_archive, hist_reopen, hist_closed_uids,
    needs_load, needs_save, demands, overview,
    stream, cached, cache_clear,
)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: F401
from urllib.parse import urlparse, parse_qs  # noqa: F401


# ---------------- 页面（外置成 panel_page.html，mtime 热读：改前端不用重启服务） ----------------
# 以前整张页面（HTML+CSS+JS 约 26 万字节）是内联在这个 .py 里的，kefu_panel.py 因此涨到 7094 行。
# 现在页面单独放 panel_page.html：改前端只更新那一个文件，服务不用重启（mtime 变才重读）。
PAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel_page.html")
_pg_cache = {"mt": 0.0, "html": ""}

# ---------------- 静态资源（token CSS） ----------------
# 与手机进程共享 BASE/static/（本文件与 panel_page.html 同目录即 BASE，两者解析到同一目录）。
# 单层扁平目录 + 扩展名白名单 + realpath 前缀判等，规则同 _media。
STATIC_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC_ALLOWED = {".css": "text/css; charset=utf-8",
                  ".js": "application/javascript; charset=utf-8"}


def ops_pass_state():
    """GET /api/ops_pass 的响应组装（A-5 / ADR-004：只动 HTTP 组装层，panel_ops 一行不动）。

    ops_state() 的旧字段（set/set_at/locked/lock_left_sec/fails/max_fails）原样保留，
    再并入 _ops_rc() 归一化出的 state/lock_min。注意语境翻译：_ops_rc 是「拒绝回执」，
    口令已设且未锁时它给 wrong（含义是「这次尝试被拒」）；状态查询语境必须翻成 ok，
    否则手机端「第二道锁」会把正常态误显成「未设置」。绝不回传口令本身。
    """
    st = ops_state()
    try:
        rc = _ops_rc(st)
    except Exception:
        rc = {}
    rs = str(rc.get("state") or "")
    if rs == "not_set" or not st.get("set"):
        st["state"] = "not_set"
    elif st.get("locked"):
        st["state"] = "locked"
    else:
        st["state"] = "ok"          # 含 _ops_rc 的 wrong：已设未锁的查询态就是 ok
    st["lock_min"] = int(rc.get("lock_min") or 0)
    return st


def page_html():
    """返回整张值守台页面。文件读不到时回落一个显式报错页，绝不静默返回空页。"""
    try:
        mt = os.path.getmtime(PAGE_FILE)
        if mt != _pg_cache["mt"]:
            with open(PAGE_FILE, encoding="utf-8") as f:
                _pg_cache["html"] = f.read()
            _pg_cache["mt"] = mt
    except Exception:
        # 文件读不到：换成显式报错页，并把 mt 归零——否则文件被误删后会一直发旧页面
        _pg_cache["mt"] = 0.0
        _pg_cache["html"] = (
            '<!doctype html><meta charset="utf-8"><title>值守台 · 页面缺失</title>'
            '<body style="font:15px/1.8 system-ui;padding:3em;max-width:46em">'
            '<h2>panel_page.html 读不到</h2>'
            '<p>它应该和 kefu_panel.py 放在同一个目录：<code>' + PAGE_FILE + '</code>。</p>'
            '<p>面板的后台接口不受影响，只是浏览器打不开页面；'
            '把文件放回去后刷新即可，不需要重启服务。</p></body>')
    return _pg_cache["html"]


# ---------------- 页面访问埋点（2026-10-21）----------------
# 目的：让「哪个功能值得留」有**真实数据**可依，而不是靠推断。
# ⚠️ 只记两样东西：**打开了哪个页面** + **时间戳**。
#    绝不记 uid、客户消息、查询词、任何内容——这是功能取舍用的，不是行为监控。
PV_DIR = os.path.join(ST, "pv")
PV_KEEP_DAYS = 30


def track_page(rows):
    """记录一批页面访问（前端攒一批再上报，减少请求数）。"""
    if not isinstance(rows, list):
        return False, "格式应为数组"
    if len(rows) > 200:
        rows = rows[-200:]
    day = time.strftime("%Y%m%d")
    try:
        if not os.path.isdir(PV_DIR):
            os.makedirs(PV_DIR, exist_ok=True)
        fp = os.path.join(PV_DIR, "pv_%s.jsonl" % day)
        with open(fp, "a", encoding="utf-8") as f:
            for r in rows:
                if not isinstance(r, dict):
                    continue
                t = str(r.get("t") or "")[:16]
                if not t or not t.replace("_", "").isalnum():
                    continue
                try:
                    at = int(r.get("at") or 0)
                except Exception:
                    at = 0
                f.write(json.dumps({"t": t, "at": at}, ensure_ascii=False) + "\n")
        _pv_clean()
        return True, "ok"
    except Exception as e:
        return False, str(e)[:120]


def _pv_clean():
    """只留最近 PV_KEEP_DAYS 天，避免文件无限长。"""
    try:
        cut = time.strftime("%Y%m%d", time.localtime(time.time() - PV_KEEP_DAYS * 86400))
        for fn in os.listdir(PV_DIR):
            if fn.startswith("pv_") and fn.endswith(".jsonl"):
                d = fn[3:11]
                if d.isdigit() and d < cut:
                    try:
                        os.remove(os.path.join(PV_DIR, fn))
                    except Exception:
                        pass
    except Exception:
        pass


def pv_stats(days=7):
    """统计各页面访问次数（近 days 天），返回 [{tab, n}]，多的在前。"""
    out = {}
    try:
        cut = time.strftime("%Y%m%d", time.localtime(time.time() - days * 86400))
        for fn in os.listdir(PV_DIR):
            if not (fn.startswith("pv_") and fn.endswith(".jsonl")):
                continue
            d = fn[3:11]
            if not d.isdigit() or d < cut:
                continue
            with open(os.path.join(PV_DIR, fn), encoding="utf-8") as f:
                for line in f:
                    try:
                        t = (json.loads(line) or {}).get("t") or "?"
                    except Exception:
                        continue
                    out[t] = out.get(t, 0) + 1
    except Exception:
        pass
    return [{"tab": k, "n": v} for k, v in sorted(out.items(), key=lambda x: -x[1])]


# ---------------- AI 智能数据大屏（2026-10-21）----------------
# 中间是中国地图：按**会员登录 IP** 定位到省级，叠加涟漪光点与流向中心的粒子线。
# 数据全部来自商城自己的库（只读），AI 报告用 DeepSeek 基于真实统计生成。
GEOIP_DB = "/usr/share/GeoIP/GeoLite2-City.mmdb"
IPGEO_CACHE = os.path.join(ST, "ip_geo.json")
BIG_REPORT_CACHE = os.path.join(ST, "big_report.json")
_PROV_FIX = (("省", ""), ("市", ""), ("自治区", ""), ("特别行政区", ""),
             ("壮族", ""), ("回族", ""), ("维吾尔", ""), ("自治州", ""))


def _bq(sql, timeout=25):
    """只读查询商城库（数据大屏用）。失败返回 []，绝不抛给前端。"""
    try:
        p = subprocess.run(["/usr/bin/mysql", "--defaults-file=" + MYCNF, "monkm",
                            "--batch", "-N", "-e", "set names utf8mb4;" + sql],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        if p.returncode != 0:
            return []
        out = (p.stdout or b"").decode("utf-8", "ignore")
        return [l.split("\t") for l in out.split("\n") if l.strip()]
    except Exception:
        return []


def _norm_prov(s):
    """省份名归一：'江苏省'→'江苏'、'内蒙古自治区'→'内蒙古'，对上地图数据的名字。"""
    s = (s or "").strip()
    for a, b in _PROV_FIX:
        s = s.replace(a, b)
    return s.strip()


def ip_geo(force=False):
    """会员 IP → 省份分布（带缓存：IP 集合没变就不重算，省 5~10 秒）。

    缓存 key = 全部 last_ip 的 md5 + 条数。IP 变了会自动失效重算。
    """
    rows = _bq("select last_ip from xinmeng_member where last_ip<>'' and last_ip is not null")
    ips = [r[0].strip() for r in rows if r and r[0]]
    key = "%d-%s" % (len(ips), hashlib.md5("|".join(sorted(ips)).encode()).hexdigest()[:16])
    if not force:
        try:
            with open(IPGEO_CACHE, encoding="utf-8") as f:
                c = json.load(f)
            if c.get("key") == key:
                return c.get("data") or {}
        except Exception:
            pass
    data = {"provinces": [], "total": len(ips), "located": 0, "unknown": 0}
    try:
        import geoip2.database
        import collections
        db = geoip2.database.Reader(GEOIP_DB)
        cnt = collections.Counter()
        for ip in ips:
            try:
                r = db.city(ip)
                sub = r.subdivisions.most_specific
                nm = sub.names.get("zh-CN") or sub.name or ""
                if not nm and r.city:
                    nm = r.city.names.get("zh-CN") or r.city.name or ""
                n = _norm_prov(nm)
                if n:
                    cnt[n] += 1
                else:
                    data["unknown"] += 1
            except Exception:
                data["unknown"] += 1
        try:
            db.close()
        except Exception:
            pass
        # 地图中心点（省份 cp 坐标）从 china.json 取，前端画光点/流向要用
        cps = {}
        try:
            with open(os.path.join(BASE, "static", "china.json"), encoding="utf-8") as f:
                for f2 in (json.load(f) or {}).get("features") or []:
                    pr = f2.get("properties") or {}
                    if pr.get("name") and pr.get("cp"):
                        cps[pr["name"]] = pr["cp"]
        except Exception:
            pass
        items = []
        for n, k in cnt.most_common():
            items.append({"name": n, "n": k, "cp": cps.get(n) or []})
        data["provinces"] = items
        data["located"] = sum(cnt.values())
        data["unknown"] = len(ips) - data["located"]
        try:
            with open(IPGEO_CACHE, "w", encoding="utf-8") as f:
                json.dump({"key": key, "at": time.time(), "data": data}, f, ensure_ascii=False)
        except Exception:
            pass
    except Exception as e:
        data["error"] = "IP 解析失败：%s" % str(e)[:120]
    return data


def big_data():
    """数据大屏的全部统计数据（一次返回，前端不用来回问）。"""
    out = {"at": time.strftime("%Y-%m-%d %H:%M:%S")}
    # ---- 用户 ----
    def one(sql):
        r = _bq(sql)
        return (r[0][0] if r and r[0] else "0")
    out["用户"] = {
        "总数": int(one("select count(*) from xinmeng_member") or 0),
        "今日新增": int(one("select count(*) from xinmeng_member "
                           "where create_time>=unix_timestamp(curdate())") or 0),
        "昨日新增": int(one("select count(*) from xinmeng_member "
                           "where create_time>=unix_timestamp(curdate()-interval 1 day) "
                           "and create_time<unix_timestamp(curdate())") or 0),
        "近7日新增": int(one("select count(*) from xinmeng_member "
                            "where create_time>=unix_timestamp(now()-interval 7 day)") or 0),
        "活跃7日": int(one("select count(distinct uid) from xinmeng_kefu_log "
                           "where create_time>=unix_timestamp(now()-interval 7 day)") or 0),
        "总订单": int(one("select count(*) from xinmeng_order") or 0),
        "总交易额": "%.2f" % float(one("select ifnull(sum(total_price),0) from xinmeng_order") or 0),
    }
    lv = {}
    for r in _bq("select level_id,count(*) from xinmeng_member group by level_id "
                 "order by count(*) desc limit 8"):
        lv[str(r[0])] = int(r[1])
    out["用户"]["等级分布"] = lv
    # ---- 交易 ----
    out["交易"] = {
        "今日订单": int(one("select count(*) from xinmeng_order "
                           "where create_time>=unix_timestamp(curdate())") or 0),
        "昨日订单": int(one("select count(*) from xinmeng_order "
                           "where create_time>=unix_timestamp(curdate()-interval 1 day) "
                           "and create_time<unix_timestamp(curdate())") or 0),
        "今日金额": "%.2f" % float(one("select ifnull(sum(total_price),0) from xinmeng_order "
                                      "where pay_time>=unix_timestamp(curdate())") or 0),
        "昨日金额": "%.2f" % float(one("select ifnull(sum(total_price),0) from xinmeng_order "
                                      "where pay_time>=unix_timestamp(curdate()-interval 1 day) "
                                      "and pay_time<unix_timestamp(curdate())") or 0),
        "今日已付": int(one("select count(*) from xinmeng_order "
                            "where pay_time>=unix_timestamp(curdate())") or 0),
        "近7日订单": int(one("select count(*) from xinmeng_order "
                            "where create_time>=unix_timestamp(now()-interval 7 day)") or 0),
        "近7日金额": "%.2f" % float(one("select ifnull(sum(total_price),0) from xinmeng_order "
                                      "where pay_time>=unix_timestamp(now()-interval 7 day)") or 0),
    }
    try:
        paid = float(out["交易"]["今日金额"] or 0)
        cnt = int(out["交易"]["今日已付"] or 0)
        out["交易"]["客单价"] = "%.2f" % (paid / cnt) if cnt else "0.00"
    except Exception:
        out["交易"]["客单价"] = "0.00"
    # 近 7 日趋势
    tr = []
    for r in _bq("select from_unixtime(create_time,'%m-%d') d,count(*),"
                 "ifnull(sum(total_price),0) from xinmeng_order "
                 "where create_time>=unix_timestamp(now()-interval 7 day) "
                 "group by d order by d"):
        tr.append({"d": r[0], "n": int(r[1]), "amt": float(r[2] or 0)})
    out["趋势"] = tr
    # 订单状态分布
    st = []
    for r in _bq("select status,count(*) from xinmeng_order "
                 "where create_time>=unix_timestamp(now()-interval 30 day) "
                 "group by status order by count(*) desc"):
        st.append({"s": str(r[0]), "n": int(r[1])})
    out["订单状态"] = st
    # ---- 商品 TOP ----
    top = []
    for r in _bq("select goods_name,count(*) c,ifnull(sum(total_price),0) amt "
                 "from xinmeng_order where create_time>=unix_timestamp(now()-interval 30 day) "
                 "and goods_name<>'' group by goods_name order by c desc limit 15"):
        top.append({"name": r[0], "n": int(r[1]), "amt": float(r[2] or 0)})
    out["热销"] = top
    # ---- 实时订单流 ----
    flow = []
    for r in _bq("select ordersn,uid,goods_name,total_price,status,create_time "
                 "from xinmeng_order order by id desc limit 10"):
        flow.append({"sn": r[0], "uid": r[1], "good": r[2], "amt": r[3],
                     "st": str(r[4]),
                     "t": time.strftime("%H:%M", time.localtime(int(r[5] or 0)))})
    out["订单流"] = flow
    # ---- 地区 ----
    out["地区"] = ip_geo()
    return out


def big_report(force=False):
    """AI 分析报告：把真实统计喂给 DeepSeek 生成洞察（当天只生成一次，可手动刷新）。

    ⚠️ 报告只用统计数字，不含任何客户身份信息。
    """
    today = time.strftime("%Y%m%d")
    if not force:
        try:
            with open(BIG_REPORT_CACHE, encoding="utf-8") as f:
                c = json.load(f)
            if c.get("day") == today and c.get("text"):
                return c
        except Exception:
            pass
    d = big_data()
    u = d.get("用户") or {}
    t = d.get("交易") or {}
    provs = (d.get("地区") or {}).get("provinces") or []
    ptop = "、".join("%s %d人" % (x["name"], x["n"]) for x in provs[:5]) or "无"
    lv = "、".join("等级%s %d人" % (k, v) for k, v in (u.get("等级分布") or {}).items()) or "无"
    top = "、".join("%s(%d单)" % (x["name"][:8], x["n"]) for x in (d.get("热销") or [])[:5]) or "无"
    prompt = (
        "你是一个电商客服运营的数据分析师。下面是商城今天的真实运营数据（JSON 摘要）：\n"
        "用户：总数 %s，今日新增 %s，近7日新增 %s，7日活跃 %s，累计订单 %s，累计交易额 %s\n"
        "等级分布：%s\n"
        "今日订单 %s，今日已付 %s，今日金额 %s，客单价 %s；近7日订单 %s，近7日金额 %s\n"
        "近7日每日趋势：%s\n"
        "近30天订单状态分布：%s\n"
        "近30天热销商品：%s\n"
        "用户IP归属地分布（登录IP定位到省份，Top5）：%s；共 %s 个用户中 %s 个能定位到省\n"
        % (u.get("总数"), u.get("今日新增"), u.get("近7日新增"), u.get("活跃7日"),
           u.get("总订单"), u.get("总交易额"), lv,
           t.get("今日订单"), t.get("今日已付"), t.get("今日金额"), t.get("客单价"),
           t.get("近7日订单"), t.get("近7日金额"),
           "；".join("%s 单%d" % (x["d"], x["n"]) for x in d.get("趋势") or []),
           "；".join("状态%s %d单" % (x["s"], x["n"]) for x in d.get("订单状态") or []),
           top, ptop,
           (d.get("地区") or {}).get("total"), (d.get("地区") or {}).get("located"))
    )
    sys_prompt = ("你是资深电商运营分析师。只输出中文，不要 markdown 标题和代码块。"
                  "写 4 条洞察，每条一行，格式：'【标题】一句话结论 + 一句具体建议'。"
                  "必须基于给定数字，不要编造没有的数据；指出一个风险点和一个增长机会。"
                  "每条不超过 60 字。")
    text = ""
    try:
        from ai.deepseek import DeepSeek
        llm = DeepSeek(os.path.join(BASE, "ai", "deepseek.key"), timeout=45)
        r = llm.chat([{"role": "system", "content": sys_prompt},
                      {"role": "user", "content": prompt}],
                     temperature=0.4, max_tokens=500)
        text = ((r or {}).get("content") or "") if isinstance(r, dict) else str(r or "")
    except Exception as e:
        text = "AI 报告生成失败：%s" % str(e)[:120]
    res = {"day": today, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "text": text.strip()}
    try:
        with open(BIG_REPORT_CACHE, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
    except Exception:
        pass
    return res



# ---------------- 登录页（同样外置成 panel_login.html，mtime 热读） ----------------
# 和 panel_page.html 一样：以前整页内联在 .py 里，现在单独放，改前端不用重启服务。
LOGIN_PAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel_login.html")
_lg_cache = {"mt": 0.0, "html": ""}


def login_html():
    try:
        mt = os.path.getmtime(LOGIN_PAGE_FILE)
        if mt != _lg_cache["mt"]:
            with open(LOGIN_PAGE_FILE, encoding="utf-8") as f:
                _lg_cache["html"] = f.read()
            _lg_cache["mt"] = mt
    except Exception:
        # 同 panel_page.html：读不到就换成显式报错页，mt 归零等文件补回来
        _lg_cache["mt"] = 0.0
        _lg_cache["html"] = (
                '<!doctype html><meta charset="utf-8"><title>值守台 · 登录页缺失</title>'
                '<body style="font:15px/1.8 system-ui;padding:3em;max-width:46em">'
                '<h2>panel_login.html 读不到</h2>'
                '<p>它应该和 kefu_panel.py 放在同一个目录：<code>'
                + LOGIN_PAGE_FILE + '</code>。</p></body>')
    return _lg_cache["html"]



# ---------------- 登录会话（Cookie） ----------------

SESS_FILE = os.path.join(ST, "panel_sessions.json")
SESS_TTL = 12 * 3600
_SESS = {}


def _load_sess():
    global _SESS
    try:
        d = kw.load_json(SESS_FILE, {}) or {}
        _SESS = d if isinstance(d, dict) else {}
    except Exception:
        _SESS = {}
    return _SESS


def _save_sess():
    try:
        kw.save_json(SESS_FILE, _SESS)
    except Exception:
        pass


def sess_new(user):
    tok = secrets.token_urlsafe(24)
    now = time.time()
    for k in list(_SESS.keys()):
        try:
            if now - float(_SESS[k].get("at", now)) > SESS_TTL:
                _SESS.pop(k, None)
        except Exception:
            _SESS.pop(k, None)
    _SESS[tok] = {"user": str(user), "at": now}
    _save_sess()
    return tok


def sess_user(tok):
    if not tok:
        return ""
    e = _SESS.get(tok)
    if not e:
        _load_sess()
        e = _SESS.get(tok)
    if not e:
        return ""
    if time.time() - float(e.get("at", 0)) > SESS_TTL:
        _SESS.pop(tok, None)
        _save_sess()
        return ""
    return str(e.get("user") or "")


_load_sess()


# ---------------- AI 教练（老板直接教 AI 售后知识） ----------------

COACH_FILE = os.path.join(ST, "coach_session.json")
COACH_SYS = """你是怪兽商城的「售后知识教练」。

你的服务对象不是客户，是商城老板本人。他用口语描述售后场景、处理办法、口径，
你要帮他：1) 听懂并复述确认；2) 补齐容易漏的边界（不退换的情况、时间限制、表达禁忌）；
3) 把结论整理成客服可以直接照说的短句。

回答要求：
- 中文口语，短句，不要写长报告，不要用一堆 markdown 标题和项目符号。
- 涉及能不能退、几天内、要不要加钱、多久到账，必须说清楚；不确定的就明说不确定，不许编。
- 最后单独给 2-4 行「可以直接对客户说的话」，每行一句，像真人打字，不加标点。
"""


def _coach_ctx():
    try:
        with open(os.path.join(BASE, "ai", "biz_rules.json"), encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return ""
    lines = []
    for p in (d.get("售后政策") or []):
        seg = "退换政策 %s：%s" % (p.get("分类", ""), p.get("退换", ""))
        if p.get("例外"):
            seg += "（例外：%s）" % p["例外"]
        lines.append(seg)
    for g in (d.get("商品事实") or []):
        lines.append("商品事实 %s：%s" % (g.get("商品", ""), g.get("事实", "")))
    for k in (d.get("售后实战知识") or []):
        lines.append("实战 %s：%s" % (k.get("场景", ""), k.get("事实", "")))
    return "\n".join(lines)[:2500]


def coach_history():
    d = kw.load_json(COACH_FILE, {"messages": []}) or {}
    return list(d.get("messages") or [])


def coach_chat(text):
    import deepseek
    hist = coach_history()[-20:]
    msgs = [{"role": "system", "content": COACH_SYS + "\n\n【目前已录入的知识】\n" + _coach_ctx()}]
    for m in hist:
        msgs.append({"role": m.get("role", "user"), "content": m.get("content", "")})
    msgs.append({"role": "user", "content": text})
    llm = deepseek.DeepSeek(DEEPSEEK_KEY)
    r = llm.chat(msgs, temperature=0.4, max_tokens=900)
    ans = (r.get("content") or "").strip()
    hist.append({"role": "user", "content": text})
    hist.append({"role": "assistant", "content": ans})
    kw.save_json(COACH_FILE, {"messages": hist[-40:]})
    return {"ok": True, "answer": ans, "candidates": _cand_from(ans)}


def coach_knowledge():
    try:
        with open(os.path.join(BASE, "ai", "biz_rules.json"), encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return []
    out = []
    src = d.get("售后实战知识") or []
    for i, k in enumerate(src):
        if not isinstance(k, dict):
            continue
        out.append({"i": i, "场景": k.get("场景", ""), "事实": k.get("事实", "")})
    return out


def coach_del(idx):
    path = os.path.join(BASE, "ai", "biz_rules.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        return False, "读取规则库失败：%s" % str(e)[:80]
    src = d.get("售后实战知识") or []
    try:
        i = int(idx)
    except Exception:
        return False, "下标不合法"
    if i < 0 or i >= len(src):
        return False, "条目不存在"
    bak = path + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    gone = src.pop(i)
    try:
        shutil.copy2(path, bak)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写入失败：%s" % str(e)[:80]
    return True, "已删除：%s" % str(gone.get("场景") or gone.get("事实") or "")[:30]


# ---------------- AI 知识库（四来源统一视图） ----------------

KB_BOSS = os.path.join(BASE, "ai", "boss_style.json")
KB_RULE = os.path.join(BASE, "ai", "biz_rules.json")
# 结构化分组：写回时按 t/c 两个字段映射
KB_DICT_GROUPS = {"售后政策": ("分类", "退换"), "商品事实": ("商品", "事实")}
KB_STR_GROUPS = ["人工不在期间", "售后通用规则", "未发货排查", "充值未到账排查", "可查数据", "对客户表达纪律"]


def _kb_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _kb_dump(path, d):
    bak = path + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    shutil.copy2(path, bak)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    return bak


def kb_items():
    out = []
    sp = _kb_json(SPEECH_JSON)
    for it in (sp.get("items") or []):
        out.append({"src": "official", "grp": "后台官方话术", "i": it.get("id"),
                    "title": it.get("title") or "", "content": it.get("content") or "",
                    "cate": it.get("cate") or ""})
    b = _kb_json(KB_BOSS)
    for k, it in enumerate(b.get("标准话术") or []):
        if not isinstance(it, dict):
            continue
        out.append({"src": "boss", "grp": "老板标准话术", "i": k,
                    "title": it.get("场景", ""), "content": it.get("答", "")})
    r = _kb_json(KB_RULE)
    for k, it in enumerate(r.get("售后实战知识") or []):
        if not isinstance(it, dict):
            continue
        out.append({"src": "practical", "grp": "售后实战知识", "i": k,
                    "title": it.get("场景", ""), "content": it.get("事实", "")})
    for grp, (tk, ck) in KB_DICT_GROUPS.items():
        for k, it in enumerate(r.get(grp) or []):
            if not isinstance(it, dict):
                continue
            out.append({"src": "rule", "grp": grp, "i": k,
                        "title": str(it.get(tk) or ""), "content": str(it.get(ck) or "")})
    for grp in KB_STR_GROUPS:
        for k, s in enumerate(r.get(grp) or []):
            if isinstance(s, dict):
                head = s.get("场景") or s.get("分类") or (list(s.values()) or [""])[0]
                out.append({"src": "rule", "grp": grp, "i": k, "title": str(head)[:24],
                            "content": json.dumps(s, ensure_ascii=False)})
            else:
                out.append({"src": "rule", "grp": grp, "i": k,
                            "title": str(s)[:24], "content": str(s)})
    return out


def kb_save(src, grp, i, title, content):
    title = (title or "").strip()
    content = (content or "").strip()
    if not content:
        return False, "内容不能为空"
    if src == "official":
        if not str(i).isdigit():
            return False, "id 不合法"
        ok, msg = db_write("update xinmeng_kefu_speechcraft set name='%s',content='%s' where id=%d"
                           % (_esc_sql(title or content[:12]), _esc_sql(content), int(i)))
        if not ok:
            return False, "写库失败：" + msg[:160]
        sync_speech()
        return True, "已更新官方话术，AI 会优先沿用"
    if src == "boss":
        d = _kb_json(KB_BOSS)
        arr = d.setdefault("标准话术", [])
        if i < 0 or i >= len(arr):
            return False, "条目不存在"
        arr[i]["场景"] = title
        arr[i]["答"] = content
        _kb_dump(KB_BOSS, d)
        return True, "已更新老板标准话术"
    if src == "practical":
        d = _kb_json(KB_RULE)
        arr = d.setdefault("售后实战知识", [])
        if i < 0 or i >= len(arr):
            return False, "条目不存在"
        arr[i]["场景"] = title or content[:16]
        arr[i]["事实"] = content
        _kb_dump(KB_RULE, d)
        return True, "已更新售后实战知识"
    if src == "rule":
        d = _kb_json(KB_RULE)
        arr = d.get(grp)
        if not isinstance(arr, list) or i < 0 or i >= len(arr):
            return False, "条目不存在"
        if grp in KB_DICT_GROUPS:
            tk, ck = KB_DICT_GROUPS[grp]
            if isinstance(arr[i], dict):
                arr[i][tk] = title
                arr[i][ck] = content
            else:
                arr[i] = {tk: title, ck: content}
        else:
            arr[i] = content
        _kb_dump(KB_RULE, d)
        return True, "已更新业务规则（%s）" % grp
    return False, "未知来源"


def kb_del(src, grp, i):
    if src == "official":
        if not str(i).isdigit():
            return False, "id 不合法"
        ok, msg = db_write("delete from xinmeng_kefu_speechcraft where id=%d" % int(i))
        if not ok:
            return False, "删除失败：" + msg[:160]
        sync_speech()
        return True, "已删除官方话术"
    path = KB_BOSS if src == "boss" else KB_RULE
    key = {"boss": "标准话术", "practical": "售后实战知识"}.get(src, grp)
    d = _kb_json(path)
    arr = d.get(key)
    if not isinstance(arr, list) or i < 0 or i >= len(arr):
        return False, "条目不存在"
    arr.pop(i)
    _kb_dump(path, d)
    return True, "已删除（原文件已备份）"


def kb_add(src, grp, title, content):
    title = (title or "").strip()
    content = (content or "").strip()
    if not content:
        return False, "内容不能为空"
    if src == "official":
        cid = _ensure_cate(grp or "教练沉淀")
        if not cid:
            return False, "话术分类创建失败"
        ok, msg = db_write(
            "insert into xinmeng_kefu_speechcraft (kefu_id,pid,name,content,sort,create_time) "
            "values ('1',%d,'%s','%s',9,%d)" % (cid, _esc_sql(title or content[:12]),
                                                _esc_sql(content), int(time.time())))
        if not ok:
            return False, "写库失败：" + msg[:160]
        sync_speech()
        return True, "已新增官方话术"
    path = KB_BOSS if src == "boss" else KB_RULE
    key = {"boss": "标准话术", "practical": "售后实战知识"}.get(src, grp or "售后实战知识")
    d = _kb_json(path)
    arr = d.setdefault(key, [])
    if src == "boss":
        arr.append({"场景": title or content[:16], "答": content})
    elif src == "practical":
        arr.append({"场景": title or content[:16], "事实": content, "对客户说法": ""})
    elif key in KB_DICT_GROUPS:
        tk, ck = KB_DICT_GROUPS[key]
        arr.append({tk: title, ck: content})
    else:
        arr.append(content)
    _kb_dump(path, d)
    return True, "已新增到「%s」" % key


def _cand_from(text):
    t = text or ""
    m = re.search(u"可以直接对客户说的话", t)
    if m:
        t = t[m.end():]
    out = []
    for ln in (t or "").split("\n"):
        s = ln.strip().strip("-•*·").strip()
        s = re.sub(r"^\d+[.、)]\s*", "", s).strip('"“” ')
        if len(s) < 8 or len(s) > 160:
            continue
        if not re.search(u"[\u4e00-\u9fa5]", s):
            continue
        if s.endswith(u"：") or s.endswith(":"):
            continue
        if s in out:
            continue
        out.append(s)
    return out[-6:]


def coach_reset():
    kw.save_json(COACH_FILE, {"messages": []})
    return True, "已清空对话（不影响已入库的知识）"


def _ensure_cate(name):
    out = kw.db_query("select id from xinmeng_kefu_speechcraftcate "
                      "where name='%s' and pid=0 order by id limit 1" % _esc_sql(name))
    if out:
        v = (out.strip().split("\n")[0] or "").strip()
        if v.isdigit():
            return int(v)
    ok, _m = db_write("insert into xinmeng_kefu_speechcraftcate (kefu_id,type,sort,pid,name) "
                      "values ('1',1,9,0,'%s')" % _esc_sql(name))
    if not ok:
        return 0
    out = kw.db_query("select id from xinmeng_kefu_speechcraftcate "
                      "where name='%s' and pid=0 order by id desc limit 1" % _esc_sql(name))
    if out:
        v = (out.strip().split("\n")[0] or "").strip()
        if v.isdigit():
            return int(v)
    return 0


def coach_save(op, content, scene="", say=""):
    content = (content or "").strip()
    if len(content) < 6:
        return False, "内容太短，不入库"
    if op == "speech":
        cid = _ensure_cate("教练沉淀")
        if not cid:
            return False, "话术分类创建失败"
        ok, msg = db_write(
            "insert into xinmeng_kefu_speechcraft (kefu_id,pid,name,content,sort,create_time) "
            "values ('1',%d,'%s','%s',9,%d)" % (cid, _esc_sql(content[:12]),
                                                _esc_sql(content), int(time.time())))
        if not ok:
            return False, "写库失败：" + msg[:160]
        sync_speech()
        return True, "已存为话术，AI 下次对话即生效"
    path = os.path.join(BASE, "ai", "biz_rules.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        return False, "读取规则库失败：%s" % str(e)[:80]
    d.setdefault("售后实战知识", [])
    if scene:
        # 结构化入库（教练经验提炼）：保留 AI 整理好的场景/事实/对客户说法
        d["售后实战知识"].append({"场景": str(scene).strip()[:30] or content[:20],
                                  "事实": content,
                                  "对客户说法": str(say or "").strip()[:200]})
    else:
        sc = re.split(u"[：:，,。；;！!？?]", content)[0].strip()[:20] or content[:20]
        d["售后实战知识"].append({"场景": sc, "事实": content, "对客户说法": ""})
    bak = path + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        shutil.copy2(path, bak)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写入失败：%s" % str(e)[:80]
    return True, "已存为售后知识（备份 %s）" % os.path.basename(bak)


# ---------------- 教练经验自动提炼入库 ----------------
# 老板和教练聊完一轮后，把「已经谈定」的结论提炼成结构化知识。
# 自动开：直接写进 biz_rules.json 的「售后实战知识」，同时记一批日志，可整批撤销。
# 自动关：只返回候选，前端列出来由老板手动点「入库」。

COACH_AUTO_FILE = os.path.join(ST, "coach_auto.json")
# 面板是 ThreadingHTTPServer：两条教练消息连着发时，两次「提炼→去重→写库」会并发
# 读改写同一个 biz_rules.json，后写的会把先写的吞掉（撤销也会对不齐）。
# 用可重入锁把整段串起来（extract 内部会调 auto_write，同一线程要能再进）。
import threading
_COACH_KB_LOCK = threading.RLock()
COACH_EXT_SYS = """你是「经验提炼员」。下面是一段商城老板和 AI 售后教练的对话记录。
只把对话里已经谈定、没有歧义的结论整理成 JSON 数组，每条一个对象：
{"场景":"一句话场景，20字以内","事实":"处理办法和口径，写清条件与边界","对客户说法":"可以直接照说的一句话，没有就空串"}
规则：
- 还在探讨、没有定论的不要；老板说"不确定""再说""看看"的不要。
- 老板只是举例、假设、反问的内容不要。
- 和常识重复、没有信息量的不要；纯安慰、纯客套不要。
- 最多 3 条；没有就输出 []。
- 只输出 JSON 数组本身，不要解释、不要 markdown 代码块。"""


def _auto_load():
    d = kw.load_json(COACH_AUTO_FILE, {}) or {}
    if not isinstance(d, dict):
        d = {}
    # 默认开：老板要的就是"学完自动入库"
    av = d.get("auto", 1)
    auto = 0 if av in (0, "0", False, "false", "False") else 1
    return {"auto": auto, "log": [x for x in (d.get("log") or []) if isinstance(x, dict)]}


def _auto_save(d):
    kw.save_json(COACH_AUTO_FILE, {"auto": d.get("auto", 1), "log": (d.get("log") or [])[:30]})


def coach_auto_get():
    d = _auto_load()
    lg = d["log"]
    out = []
    for b in lg[:5]:
        its = b.get("items") or [{}]
        out.append({"at": b.get("at", 0), "n": len(b.get("items") or []),
                    "scene": str((its[0] or {}).get("场景") or "")[:20]})
    return {"auto": bool(d["auto"]), "n": len(lg), "log": out}


def coach_auto_set(on):
    d = _auto_load()
    d["auto"] = 1 if on else 0
    _auto_save(d)
    return True, ("已开启：聊完自动把经验写进知识库" if on else "已改为手动确认后再入库")


def _ngrams(s, n=2):
    s = re.sub(r"[\s，。、；：！？,.;:!?（）()【】\[\]「」]", "", str(s or ""))
    s = s.replace(u'"', u"").replace(u"'", u"")
    if len(s) < n:
        return set([s]) if s else set()
    return set(s[i:i + n] for i in range(len(s) - n + 1))


def _sim(a, b):
    A, B = _ngrams(a), _ngrams(b)
    if not A or not B:
        return 0.0
    return len(A & B) / float(len(A | B))


def _kb_dup(scene, fact, say):
    """新经验和已有知识足够像就不重复入库（同一问题聊几次只留一条）。"""
    new = "%s %s %s" % (scene, fact, say or "")
    cand = []
    r = _kb_json(KB_RULE)
    for k in (r.get("售后实战知识") or []):
        if isinstance(k, dict):
            cand.append("%s %s %s" % (k.get("场景", ""), k.get("事实", ""), k.get("对客户说法", "")))
    for k in (r.get("售后政策") or []):
        if isinstance(k, dict):
            cand.append("%s %s %s" % (k.get("分类", ""), k.get("退换", ""), k.get("例外", "")))
    for k in (r.get("商品事实") or []):
        if isinstance(k, dict):
            cand.append("%s %s" % (k.get("商品", ""), k.get("事实", "")))
    for grp in KB_STR_GROUPS:
        for s in (r.get(grp) or []):
            cand.append(str(s))
    b = _kb_json(KB_BOSS)
    for k in (b.get("标准话术") or []):
        if isinstance(k, dict):
            cand.append("%s %s" % (k.get("场景", ""), k.get("答", "")))
    for c in cand:
        if c.strip() and _sim(new, c) >= 0.62:
            return True
    return False


def _parse_items(ans):
    t = ans or ""
    i, j = t.find("["), t.rfind("]")
    if i < 0 or j <= i:
        return []
    try:
        arr = json.loads(t[i:j + 1])
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    out = []
    for e in arr:
        if not isinstance(e, dict):
            continue
        sc = str(e.get(u"场景") or "").strip()[:30]
        fc = str(e.get(u"事实") or "").strip()[:400]
        sy = str(e.get(u"对客户说法") or "").strip()[:200]
        if len(sc) < 2 or len(fc) < 8:
            continue
        out.append({u"场景": sc, u"事实": fc, u"对客户说法": sy})
        if len(out) >= 3:
            break
    return out


def coach_auto_write(items):
    with _COACH_KB_LOCK:
        path = KB_RULE
        d = _kb_json(path)
        arr = d.setdefault(u"售后实战知识", [])
        added = []
        for it in items:
            arr.append({u"场景": it[u"场景"], u"事实": it[u"事实"],
                        u"对客户说法": it.get(u"对客户说法") or ""})
            added.append(it)
        _kb_dump(path, d)
        au = _auto_load()
        au["log"].insert(0, {"at": int(time.time()), "items": added})
        _auto_save(au)
        return added


def coach_auto_undo():
    with _COACH_KB_LOCK:
        au = _auto_load()
        if not au["log"]:
            return False, "没有可撤销的自动入库记录"
        items = (au["log"][0].get("items") or [])
        path = KB_RULE
        d = _kb_json(path)
        arr = d.setdefault(u"售后实战知识", [])
        gone = 0
        for it in items:
            for k, e in enumerate(arr):
                if (str(e.get(u"场景") or "") == str(it.get(u"场景") or "")
                        and str(e.get(u"事实") or "") == str(it.get(u"事实") or "")):
                    arr.pop(k)
                    gone += 1
                    break
        _kb_dump(path, d)
        au["log"] = au["log"][1:]
        _auto_save(au)
        if gone:
            return True, "已撤销 %d 条自动入库（规则库原文件已自动备份）" % gone
        return True, "该批条目已不在库中（可能被手动改过），日志已清理"


def coach_extract():
    auto = bool(_auto_load()["auto"])
    with _COACH_KB_LOCK:
        # 等锁期间可能又来了新消息，进锁后重新读一遍历史
        hist = coach_history()
        if not hist:
            return {"ok": True, "auto": auto, "items": [], "added": [], "dup": 0}
        tr = []
        for m in hist[-12:]:
            tr.append((u"老板" if m.get("role") == "user" else u"教练") + u"：" +
                      str(m.get("content") or "")[:500])
        import deepseek
        msgs = [{"role": "system", "content": COACH_EXT_SYS},
                {"role": "user", "content": "\n".join(tr) + "\n\n请按规则输出 JSON 数组。"}]
        try:
            llm = deepseek.DeepSeek(DEEPSEEK_KEY)
            r = llm.chat(msgs, temperature=0.2, max_tokens=700)
            ans = (r.get("content") or "").strip()
        except Exception as e:
            return {"ok": False, "auto": auto, "items": [], "added": [], "dup": 0,
                    "error": str(e)[:160]}
        items = _parse_items(ans)
        kept, dup = [], 0
        for it in items:
            if _kb_dup(it[u"场景"], it[u"事实"], it.get(u"对客户说法")):
                dup += 1
                continue
            kept.append(it)
        if auto and kept:
            return {"ok": True, "auto": True, "items": [],
                    "added": coach_auto_write(kept), "dup": dup}
        return {"ok": True, "auto": auto, "items": kept, "added": [], "dup": dup}




# ---------------- 客户图片 / 对话查看 ----------------

# 客户发来的图片存在站点 webroot 的 public/uploads/kefu/ 下，msn 里存的是相对路径
MEDIA_ROOT = "/www/wwwroot/gl.monkm.cn/public"
MEDIA_ALLOWED = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp"}


def conv(uid):
    """某一客户与坐席的完整对话（不含系统提示），供面板查看图片/语音。"""
    u = kw.esc(str(uid))
    q = ("select id,uid,to_uid,create_time,msn_type,"
         "replace(replace(msn,char(10),' '),char(13),' ') "
         "from xinmeng_kefu_log "
         "where (uid='%s' or to_uid='%s') and msn_type<>10000 order by id desc limit 80"
         % (u, u))
    out = kw.db_query(q)
    rows = []
    if out:
        kids = set(_kefu_ids())
        for line in out.split("\n"):
            p = line.split("\t")
            if len(p) < 6:
                continue
            try:
                mt = int(p[4] or 1)
            except Exception:
                mt = 1
            rows.append({"id": int(p[0]),
                         "from": "kefu" if p[1] in kids else "user",
                         "time": kw.ts2str(int(p[3] or 0)),
                         "msn_type": mt, "msn": p[5]})
    rows.reverse()
    return {"uid": str(uid), "rows": rows}


def _media(self, q):
    """把客户发来的图片按相对路径从站点 webroot 读出并流式返回（同源、带登录态）。"""
    import os as _os, posixpath
    rel = (q.get("p") or [""])[0].strip()
    # 白名单：客服对话图 /uploads/kefu/ 与 商城用户上传（投诉截图）/uploads/user/
    _OK = ("/uploads/kefu/", "/uploads/user/")
    if not rel.startswith(_OK):
        return self._send(400, {"error": "bad path"})
    clean = posixpath.normpath(rel)
    if ".." in clean or not clean.startswith(_OK):
        return self._send(400, {"error": "bad path"})
    full = _os.path.realpath(MEDIA_ROOT + clean)
    base = _os.path.realpath(MEDIA_ROOT)
    if not (full == base or full.startswith(base + _os.sep)):
        return self._send(400, {"error": "bad path"})
    ext = _os.path.splitext(full)[1].lower()
    ctype = MEDIA_ALLOWED.get(ext)
    if not ctype:
        return self._send(400, {"error": "unsupported"})
    try:
        with open(full, "rb") as f:
            data = f.read()
    except Exception:
        return self._send(404, {"error": "not found"})
    self.send_response(200)
    self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(data)))
    self.send_header("Cache-Control", "private, max-age=300")
    self.end_headers()
    try:
        self.wfile.write(data)
    except Exception:
        pass
    return None


# ---------------- 实时推送（SSE）+ 操作回执 ----------------
# 面板原先是 15 秒轮询。这里加一条 /api/events 长连接把变更即时推下去，
# 轮询退化成兜底（SSE 通了放慢到 60 秒，断了立刻回 15 秒），不改任何数据结构。
# 事件两类：op=某次动作的回执（谁在什么时候做了什么、成功没有）；sync=state 文件被改过。

import queue as _sse_queue
import threading as _sse_thread

SSE_QUEUES = set()       # 每个订阅者一个 Queue
SSE_LOCK = _sse_thread.Lock()
SSE_LOG = []             # 最近的操作回执；新连接回放最近 10 条，页面刷新不丢上下文
SSE_LOG_MAX = 40
SSE_SIG = [""]
SSE_ON = [False]
SSE_ACTIONS = (("send_msg", "发消息"), ("set_pause", "急停开关"),
               ("set_mode", "切换模式"), ("release_uid", "释放会话"),
               ("unrelease_uid", "撤回会话"))


def sse_publish(kind, text, extra=None):
    """推一条事件给所有在线面板，返回在线订阅数。kind: op / sync。"""
    ev = {"kind": kind, "text": str(text or ""),
          "at": datetime.datetime.now().strftime("%H:%M:%S"), "ts": time.time()}
    if extra:
        ev.update(extra)
    if kind == "op":
        SSE_LOG.append(ev)
        del SSE_LOG[:-SSE_LOG_MAX]
    line = "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
    with SSE_LOCK:
        subs = list(SSE_QUEUES)
    for q in subs:
        try:
            q.put_nowait(line)
        except Exception:
            with SSE_LOCK:
                SSE_QUEUES.discard(q)
    return len(subs)


def _sse_sig():
    """state 关键文件的 mtime+size 指纹：变了说明后台（AI / 督办 / 另一个面板）动过数据"""
    out = []
    for fn in ("human_queue.json", "ai_transfer.json", "ai_release.json",
               "duty_todo.json", "hq_history.json", "customer_needs.json",
               "pending_actions.json", "speech_candidates.json"):
        try:
            s = os.stat(os.path.join(ST, fn))
            out.append("%s:%d:%d" % (fn, s.st_mtime_ns, s.st_size))
        except OSError:
            out.append(fn + ":-")
    return "|".join(out)


def sse_start():
    """首个订阅到达时才起巡检线程（不在 import 时起，方便脚本直接 import 做自检）"""
    if SSE_ON[0]:
        return
    SSE_ON[0] = True
    SSE_SIG[0] = _sse_sig()

    def loop():
        while True:
            try:
                sig = _sse_sig()
                if sig != SSE_SIG[0]:
                    SSE_SIG[0] = sig
                    if SSE_QUEUES:
                        sse_publish("sync", "数据有更新")
            except Exception:
                pass
            time.sleep(2.0)

    _sse_thread.Thread(target=loop, daemon=True).start()


def sse_wrap(name, label):
    """给已有动作函数套一层，把它的 detail 当操作回执推出去（不改原函数）"""
    fn = globals().get(name)
    if not callable(fn):
        return
    def inner(*a, **k):
        try:
            r = fn(*a, **k)
        except Exception as e:
            sse_publish("op", "%s：失败 %s" % (label, str(e)[:80]), {"ok": False})
            raise
        if isinstance(r, tuple) and r:
            ok, det = bool(r[0]), (str(r[1]) if len(r) > 1 else "")
        else:
            ok, det = True, ""
        sse_publish("op", "%s：%s" % (label, det or ("成功" if ok else "失败")), {"ok": ok})
        return r
    inner.__name__ = name
    globals()[name] = inner


def sse_wrap_boot():
    for _n, _l in SSE_ACTIONS:
        sse_wrap(_n, _l)
class H(BaseHTTPRequestHandler):

    def log_message(self, *a):
        pass

    def _cookie(self, name):
        c = self.headers.get("Cookie") or ""
        for part in c.split(";"):
            kv = part.strip().split("=", 1)
            if len(kv) == 2 and kv[0].strip() == name:
                return kv[1].strip()
        return ""

    def _agent_token(self):
        h = (self.headers.get("Authorization") or "").strip()
        if h.lower().startswith("bearer "):
            return h[7:].strip()
        return (self.headers.get("X-Kefu-Agent-Token") or "").strip()

    def _auth_ok(self, page=False):
        if sess_user(self._cookie("kf_sid")):
            return True
        # 页面只看登录 Cookie：浏览器记住的 Basic 凭证不算登录，
        # 否则老用户永远被直接放行、看不到登录页
        if page:
            return False
        h = self.headers.get("Authorization") or ""
        if not h.startswith("Basic "):
            return False
        try:
            import base64
            u, p = base64.b64decode(h[6:]).decode("utf-8", "ignore").split(":", 1)
        except Exception:
            return False
        return u == AUTH["user"] and p == AUTH["pass"]

    def _send(self, code, body, ctype="application/json; charset=utf-8", cookie=None):
        # 注意：str 一律当原文发送（页面是 HTML，不能过 json.dumps，否则整页变成
        # 带转义引号的字符串）；只有 dict/list 才序列化成 JSON。
        if isinstance(body, bytes):
            raw = body
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        # 页面一律不缓存：否则改完版式用户浏览器还抱着旧 HTML
        if ctype.startswith("text/html"):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
        elif ctype.startswith("application/json"):
            # API 同样禁缓存：版本号/更新状态/服务状态必须每次读最新
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except Exception:
            pass

    def _guard(self):
        pth = urlparse(self.path).path
        if pth.startswith("/api/hq/agent/"):
            # Agent routes have their own read-only/restricted token and never
            # accept panel cookies or panel Basic credentials.
            try:
                import panel_hq as _phq_agent
                if _phq_agent.agent_token_ok(self._agent_token()):
                    return True
            except Exception:
                pass
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        if self._auth_ok(page=not pth.startswith("/api/")):
            return True
        # 页面一律 302 到自定义登录页，绝不给浏览器回 401+WWW-Authenticate，
        # 否则浏览器会弹系统原生 Basic 弹窗（改过密码后尤甚，老凭证一直被重放）
        # 只回状态码，绝不回 WWW-Authenticate —— 那个头就是浏览器弹原生登录框的开关。
        # 脚本直接带 Authorization 仍能过鉴权（不依赖这个头）。
        if pth.startswith("/api/") or (self.headers.get("X-Requested-With") or "").strip():
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        self.send_response(302)
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def _static(self, p):
        """GET /static/<file>。p 已为 urlparse 后的路径。
        单层扁平目录（文件名出现分隔符直接 404）+ normpath 防 .. + realpath 前缀判等
        + 扩展名白名单。响应显式加 no-store：tokens.css 改动必须即时可见。"""
        rel = p[len("/static/"):]
        if not rel or "/" in rel or "\\" in rel:
            return self._send(404, {"error": "not found"})
        clean = posixpath.normpath("/" + rel)
        if ".." in clean:
            return self._send(400, {"error": "bad path"})
        full = os.path.realpath(STATIC_ROOT + clean)
        base = os.path.realpath(STATIC_ROOT)
        if not (full == base or full.startswith(base + os.sep)):
            return self._send(400, {"error": "bad path"})
        ctype = STATIC_ALLOWED.get(os.path.splitext(full)[1].lower())
        if not ctype:
            return self._send(400, {"error": "unsupported"})
        try:
            with open(full, "rb") as f:
                data = f.read()
        except Exception:
            return self._send(404, {"error": "not found"})
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # 缓存分级（2026-10-22 移动端弱网优化）：
        #   tokens.*.css 会频繁改动 → 保持 no-store，改完刷新即见
        #   echarts.min.js / china_data.js 这类**大且几乎不变**的文件 → 长缓存，
        #   否则 785KB 每次打开都重下（移动网络下这是最致命的一项）
        name = os.path.basename(full).lower()
        if name.startswith("tokens.") and name.endswith(".css"):
            self.send_header("Cache-Control", "no-store")
        elif len(data) > 20000:
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        else:
            self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass
        return None

    def do_GET(self):
        if urlparse(self.path).path == "/login":
            return self._send(200, login_html(), "text/html; charset=utf-8")
        if urlparse(self.path).path == "/api/session":
            # 只认登录 Cookie（和页面鉴权一致），不给 Basic 开后门，
            # 否则浏览器记住的 Basic 会让登录页误判"已登录"来回跳
            return self._send(200, {"user": sess_user(self._cookie("kf_sid"))})
        # ---- 免密直链：微信告警附带的一次性 HMAC 登录令牌 ----
        # 验签通过 -> 直接建会话并 302 回面板（与账密登录同权同时长）；
        # 失败/过期/重放 -> 静默走原登录流程，不泄露原因，不影响原登录方式
        # 注：此分支原由对方直接打在线上产物上，2026-10-16 接管后并入构建源，
        #     否则每次重建都会把免密登录抹掉
        _mg = (parse_qs(urlparse(self.path).query or "").get("magic") or [""])[0]
        if _mg and magic_link is not None and not urlparse(self.path).path.startswith("/api/"):
            try:
                _ok, _who = magic_link.verify(_mg)
                if _ok:
                    _tok = sess_new(AUTH["user"])
                    # PR-B：可选站内安全落地路径（如 /cplt/123）；非法/缺省回退 "/"
                    _nxt = (parse_qs(urlparse(self.path).query or "").get("next") or [""])[0]
                    try:
                        _loc = push_fmt.safe_next(_nxt) if push_fmt is not None else ""
                    except Exception:
                        _loc = ""
                    _loc = _loc or "/"
                    self.send_response(302)
                    self.send_header("Location", _loc)
                    self.send_header("Set-Cookie",
                                     "kf_sid=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                                     % (_tok, SESS_TTL))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            except Exception:
                pass
        # ---- 短链：微信推送里的一键免登录入口，验签仍由目标 magic 令牌负责 ----
        _pth = urlparse(self.path).path
        if _pth.startswith("/s/"):
            _dest = push_fmt.resolve(_pth[3:].strip("/")) if push_fmt is not None else ""
            if _dest:
                self.send_response(302)
                self.send_header("Location", _dest)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._send(404, "链接已失效，请重新获取免密直链", "text/plain; charset=utf-8")
            return
        if not self._guard():
            return
        p = urlparse(self.path).path
        q = parse_qs(urlparse(self.path).query or "")
        if p.startswith("/static/"):
            return self._static(p)
        if p in ("/", "/index.html", "/upstream-list") or (p.startswith("/cplt/") and p[6:].strip("/").isdigit()):
            # PR-B：/cplt/<id> 为投诉详情深链落地（前端启动时读取 pathname 并选中该单）
            # v5.9：/upstream-list 为上游售后清单深链落地（22:00 短提醒免密直链直达清单页）
            return self._send(200, page_html(), "text/html; charset=utf-8")
        if p == "/api/overview":
            ov = overview()
            # P0-A1: ?? 08:30 ??? overview ????????????>=90??
            try:
                from panel_monitor import maybe_daily_snapshot
                maybe_daily_snapshot(lambda: ov, hour=8, minute=30, days_keep=90)
            except Exception:
                pass
            return self._send(200, ov)
        if p == "/api/stream":
            # Keep legacy default behavior when no paging/filter params are provided.
            has_paging = any(k in q for k in ("days", "from", "to", "limit", "cursor", "n"))
            try:
                days = int((q.get("days") or [3])[0])
            except Exception:
                days = 3
            try:
                limit = int((q.get("limit") or q.get("n") or [400])[0])
            except Exception:
                limit = 400
            try:
                cursor = int((q.get("cursor") or [0])[0])
            except Exception:
                cursor = 0
            from_s = (q.get("from") or [""])[0]
            to_s = (q.get("to") or [""])[0]
            data = stream(limit, days=max(1, min(days, 30)), from_s=from_s, to_s=to_s, cursor=cursor)
            if isinstance(data, dict):
                # legacy no-arg callers: return old rows shape only
                if not has_paging:
                    return self._send(200, {"rows": data.get("rows", [])})
                data.setdefault("ok", True)
                return self._send(200, data)
            return self._send(200, {"rows": data})
        if p == "/api/bigdata":
            # AI 智能数据大屏：全部统计一次返回（IP 分布有缓存，不会每次都重解析）
            # ⚠️ 必须在 **GET** 区——前端 api('/api/bigdata') 不带 body，走的是 GET
            #    （2026-10-21 踩过：路由误放进 POST 区 → 接口返回 not found）
            try:
                return self._send(200, big_data())
            except Exception as e:
                return self._send(200, {"error": "统计失败：" + str(e)[:160]})
        if p == "/api/bigdata/report":
            # AI 分析报告（DeepSeek 生成，当天缓存；f=1 强制重生成）
            try:
                f = 1 if (q.get("f") or ["0"])[0] in ("1", "true") else 0
                return self._send(200, big_report(force=bool(f)))
            except Exception as e:
                return self._send(200, {"text": "报告生成失败：" + str(e)[:160]})
        if p == "/api/aftersale_digest":
            # 最近一次售后 AI 日报（面板内可读，不依赖微信推送是否成功）
            if panel_clawbot is None:
                return self._send(200, {"ok": False, "error": "clawbot 模块未加载"})
            try:
                return self._send(200, panel_clawbot.last_digest())
            except Exception as e:
                return self._send(200, {"ok": False, "error": "读取失败：" + str(e)[:150]})
        if p == "/api/clawbot_status":
            # clawbot（微信机器人）推送通道状态：凭证可读性 / token 年龄 / 冷却 / 最近失败
            if panel_clawbot is None:
                return self._send(200, {"error": "clawbot 模块未加载"})
            try:
                return self._send(200, panel_clawbot.status())
            except Exception as e:
                return self._send(200, {"error": "读取失败：" + str(e)[:160]})
        if p == "/api/complain_quick":
            # 商城投诉管理的快捷回复（xinmeng_kefu_speechcraft），
            # 供投诉工单输入框上方的快捷按钮用（2026-10-27 老板要求）。
            # 只读，不改话术库。
            rows = _bq("select name,content from xinmeng_kefu_speechcraft "
                       "order by sort,id")
            items = [{"name": str(r[0]), "content": str(r[1])}
                     for r in rows if len(r) > 1 and str(r[1]).strip()]
            return self._send(200, {"ok": True, "items": items})
        if p == "/api/pv_stats":
            # 页面访问统计（近 N 天各页面被打开多少次）
            try:
                d = int((q.get("d") or [7])[0])
            except Exception:
                d = 7
            return self._send(200, {"rows": pv_stats(max(1, min(d, 30))),
                                    "days": max(1, min(d, 30))})
        if p == "/api/hq/agent/tasks":
            try:
                import panel_hq as phq
                return self._send(200, phq.list_agent_tasks(
                    status=(q.get("status") or [""])[0],
                    assignee=(q.get("assignee") or [""])[0],
                    limit=(q.get("limit") or [100])[0],
                    ticket_type=(q.get("type") or q.get("ticket_type") or [""])[0],
                    include_backlog=(q.get("include_backlog") or ["0"])[0]))
            except Exception as e:
                return self._send(200, {"ok": False, "items": [], "error": str(e)[:160]})
        if p == "/api/hq/queue":
            try:
                import panel_hq as phq
                return self._send(200, phq.list_queue(
                    status=(q.get("status") or [""])[0],
                    assignee=(q.get("assignee") or [""])[0],
                    limit=(q.get("limit") or [200])[0]))
            except Exception as e:
                return self._send(200, {"ok": False, "items": [], "error": str(e)[:160]})
        if p == "/api/hq_history":
            try:
                has_paging = any(k in q for k in ("from", "to", "status", "limit", "cursor"))
                from_s = (q.get("from") or [""])[0]
                to_s = (q.get("to") or [""])[0]
                status = (q.get("status") or [""])[0]
                try:
                    limit = int((q.get("limit") or [300])[0])
                except Exception:
                    limit = 300
                try:
                    cursor = int((q.get("cursor") or [0])[0])
                except Exception:
                    cursor = 0
                items = hist_load()
                if not has_paging:
                    # legacy shape
                    return self._send(200, {"items": items})
                try:
                    from panel_monitor import query_hq_history
                    data = query_hq_history(items, from_s=from_s, to_s=to_s, status=status, limit=limit, cursor=cursor)
                except Exception:
                    data = {"items": items, "total": len(items) if isinstance(items, list) else 0, "limit": limit, "cursor": 0, "next_cursor": None}
                data.setdefault("ok", True)
                return self._send(200, data)
            except Exception as e:
                return self._send(200, {"ok": False, "items": [], "error": str(e)[:160]})
        if p == "/api/hanging_fact":
            # 疑似悬空单的全链路事实（只读商城库，不登录码支付、不写任何数据）
            try:
                from ai import hanging as hg
                return self._send(200, {"fact": hg.fact((q.get("ordersn") or [""])[0])})
            except Exception as e:
                return self._send(200, {"fact": {"ok": False, "error": str(e)[:160]}})
        if p == "/api/swap_pre":
            # 换货「执行前事实」（只读）：订单 + 原商品 + 替代品四护栏 + 闸门结论 + 上次换货记录
            try:
                return self._send(200, swap_pre((q.get("ordersn") or [""])[0],
                                                goods_id=(q.get("goods_id") or [""])[0],
                                                keyword=(q.get("keyword") or [""])[0],
                                                channel=(q.get("channel") or ["session"])[0],
                                                uid=(q.get("uid") or [""])[0],
                                                cid=(q.get("cid") or ["0"])[0]))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160],
                                        "ordersn": (q.get("ordersn") or [""])[0],
                                        "结论": "读不到换货事实"})
        if p == "/api/swap_log":
            # 换货台账：谁在哪个通道、什么时候、给哪单换了什么（「同订单只换一次」的依据）
            try:
                from ai import afguard as ag
                return self._send(200, {"items": ag.recent(60)})
            except Exception as e:
                return self._send(200, {"items": [], "error": str(e)[:160]})
        if p == "/api/complains":
            try:
                return self._send(200, complains(status=(q.get("status") or ["0"])[0],
                                                page=(q.get("page") or ["1"])[0],
                                                limit=(q.get("limit") or ["30"])[0],
                                                kw=(q.get("q") or [""])[0],
                                                flt=(q.get("flt") or [""])[0]))
            except Exception as e:
                return self._send(200, {"items": [], "total": 0, "wait": 0, "error": str(e)[:200]})
        if p == "/api/complain":
            try:
                it = complain_get((q.get("id") or ["0"])[0])
            except Exception as e:
                it = None
            return self._send(200, {"item": it, "error": "" if it else "找不到这条投诉"})
        if p == "/api/complain_counts":
            # PR-A：导航角标 / 全局告急横幅用（读投影，最多每 30s 查一次商城库）
            try:
                if cpltq is None:
                    return self._send(200, {"ok": False, "error": "投诉投影模块未加载"})
                cpltq.sync_if_due()
                c = cpltq.counts()
                if c.get("backlog_open"):
                    c["backlog_summary"] = cpltq.backlog_summary()
                return self._send(200, {"ok": True, "counts": c})
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/demands":
            try:
                return self._send(200, {"items": demands()})
            except Exception as e:
                return self._send(200, {"items": [], "error": str(e)[:160]})
        if p == "/api/stats":
            return self._send(200, stats())
        if p == "/api/speech":
            return self._send(200, speech_list())
        if p == "/api/models":
            try:
                return self._send(200, models_get())
            except Exception as e:
                return self._send(200, {"items": [], "error": str(e)[:200]})
        if p == "/api/af_tier":
            return self._send(200, af_tier_get())
        if p == "/api/ops_pass":
            # 操作口令只看状态（是否设置/是否被锁/剩余锁定分钟），绝不回传口令本身
            return self._send(200, ops_pass_state())
        if p in ("/api/update/status", "/api/update/log"):
            # 系统更新：状态 / 增量日志。面板本身只做读取，真更新跑独立 worker。
            if panel_update is None:
                return self._send(200, {"error": "系统更新模块未加载", "items": [], "visible": False})
            try:
                who = sess_user(self._cookie("kf_sid"))
                fetch_remote = (q.get("fetch") or ["0"])[0].lower() in ("1", "true", "yes")
                if p == "/api/update/status":
                    return self._send(200, panel_update.status(
                        who, AUTH.get("user"), fetch_remote=fetch_remote))
                since = (q.get("since") or ["0"])[0]
                return self._send(200, panel_update.recent(
                    since, who, AUTH.get("user"), fetch_remote=fetch_remote))
            except Exception as e:
                return self._send(200, {"error": str(e)[:160], "items": [], "visible": False})
        if p == "/api/ai_auto":
            return self._send(200, ai_auto_get())
        if p == "/api/me":
            return self._send(200, {"user": AUTH["user"]})
        if p == "/api/coach/history":
            return self._send(200, {"messages": coach_history()})
        if p == "/api/coach/knowledge":
            try:
                return self._send(200, {"items": coach_knowledge()})
            except Exception as e:
                return self._send(200, {"items": [], "error": str(e)[:160]})
        if p == "/api/coach/auto":
            return self._send(200, coach_auto_get())
        if p == "/api/kb":
            try:
                return self._send(200, {"items": kb_items()})
            except Exception as e:
                return self._send(200, {"items": [], "error": str(e)[:160]})
        if p == "/api/media":
            return _media(self, q)
        if p == "/api/conv":
            return self._send(200, conv((q.get("uid") or [""])[0]))
        if p == "/api/customer":
            return self._send(200, customer_info((q.get("uid") or [""])[0]))
        if p == "/api/events":
            return self._sse()
        if p == "/api/opslog":
            return self._send(200, {"items": SSE_LOG[-SSE_LOG_MAX:], "online": len(SSE_QUEUES)})
        if p == "/api/online":
            # 客户在线状态（商城 WS 在线登记，只读 Redis）：面板轮询用，不带档案重查询
            uid = (q.get("uid") or [""])[0]
            r = online_status(uid)
            r["uid"] = str(uid)
            return self._send(200, r)
        if p == "/api/cust_eval":
            # AI 客户评估（优质/老/新/普通 + 理由 + 接待建议）：带 6h 缓存，AI 不可用走规则兜底
            uid = (q.get("uid") or [""])[0]
            try:
                return self._send(200, cust_eval(uid, refresh=int((q.get("refresh") or ["0"])[0] or 0)))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/cust_stats":
            # 只要消费统计、不要 AI 评估时用（纯 SQL，毫秒级）
            uid = (q.get("uid") or [""])[0]
            try:
                return self._send(200, cust_stats(uid))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/sync_mode":
            return self._send(200, sync_get())
        if p == "/api/sync_view":
            return self._send(200, sync_view())
        if p == "/api/upstream/view":
            # 上游售后清单：只读视图（登录会话校验由 _guard 负责）。
            # 店主 2027-01-02 10:55 口径：软件类激活码明文显示（不再脱敏）；
            # 服务端按 order_id 现取明文，响应 no-store，不落盘/不进日志/URL。
            if panel_upstream is None:
                return self._send(200, {"ok": False, "detail": "上游清单模块未加载"})
            try:
                day = (q.get("day") or [""])[0]
                who = sess_user(self._cookie("kf_sid")) or "panel"
                return self._send(200, panel_upstream.batch_view(day, with_plain=True, by=who))
            except Exception:
                return self._send(200, {"ok": False, "detail": "读取上游清单失败"})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if urlparse(self.path).path == "/api/login":
            return self._do_login()
        if not self._guard():
            return
        p = urlparse(self.path).path
        raw_b = self._body()
        # ⚠️ body 可能是**数组**（埋点上报就是数组）。这里若直接假定 dict，
        #    任何数组 body 都会在下面 b.get("id") 处抛 AttributeError → 502。
        #    2026-10-21 真出过：埋点每次上报都 502，面板日志刷 AttributeError。
        #    归一：非 dict 一律当空 dict；原文留给需要的路由自己取。
        b = raw_b if isinstance(raw_b, dict) else {}
        aid = str(b.get("id") or "")
        if p == "/api/hq/agent/claim":
            try:
                import panel_hq as phq
                return self._send(200, phq.agent_claim(
                    str(b.get("uid") or ""), b.get("lock_ver"),
                    ticket_id=str(b.get("ticket_id") or "")))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/hq/agent/progress":
            try:
                import panel_hq as phq
                nodv = b.get("needs_owner_decision")
                if not isinstance(nodv, bool):
                    nodv = None
                return self._send(200, phq.agent_progress(
                    str(b.get("uid") or ""), b.get("lock_ver"),
                    status=str(b.get("status") or ""),
                    note=str(b.get("note") or ""),
                    owner_summary=str(b.get("owner_summary") or ""),
                    needs_owner_decision=nodv,
                    risk=b.get("risk"),
                    ticket_id=str(b.get("ticket_id") or "")))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/ops_pass":
            # 设置/修改操作口令（首次设置不需要旧口令）
            ok, detail = ops_set(b.get("old_pass"), b.get("new_pass"))
            return self._send(200, {"ok": bool(ok), "detail": str(detail)})
        if p in ("/api/update/start", "/api/update/rollback", "/api/update/ack"):
            # 系统更新：登录闸门（_guard）+ 账号白名单 + 操作口令 + 显式确认，四道锁缺一不可
            if panel_update is None:
                return self._send(200, {"ok": False, "detail": "系统更新模块未加载"})
            who = sess_user(self._cookie("kf_sid"))
            if p == "/api/update/ack":
                return self._send(200, {"ok": panel_update.ack_alert()})
            _ok, _msg = ops_gate(b)
            if not _ok:
                return self._send(200, {"ok": False, "detail": _msg})
            try:
                if p == "/api/update/start":
                    ok, detail = panel_update.start(b.get("pr"), who, b.get("confirm"),
                                                    AUTH.get("user"))
                else:
                    ok, detail = panel_update.rollback(who, AUTH.get("user"))
                if ok:
                    try:
                        sse_publish("update", detail, {"ok": True, "phase": "start"})
                    except Exception:
                        pass
                return self._send(200, {"ok": bool(ok), "detail": str(detail)})
            except Exception as e:
                return self._send(200, {"ok": False, "detail": str(e)[:200]})
        if p == "/api/confirm":
            ai_text, item_uid = "", ""
            try:
                it0 = ka.get(aid) or {}
                ai_text = str((it0.get("payload") or {}).get("text") or "")
                item_uid = str(it0.get("uid") or "")
                # 会真的吐卡密 / 真的发货的工单类型，加要一次操作口令
                if str(it0.get("type") or "") in ("resend_card", "swap_goods"):
                    _ok, _msg = ops_gate(b)
                    if not _ok:
                        # 手机指挥台转发这条路由时只看机器可读回执，不解析中文文案
                        try:
                            _rc = _ops_rc()
                        except Exception:
                            _rc = {}
                        return self._send(200, {
                            "ok": False, "detail": _msg,
                            "state": str(_rc.get("state") or ""),
                            "lock_min": int(_rc.get("lock_min") or 0)})
            except Exception:
                pass
            ok, detail = ka.confirm(aid, override_text=b.get("text"), by="panel")
            hv = str(b.get("text") or "").strip()
            if ok and hv and kr is not None and _norm_txt(hv) != _norm_txt(ai_text):
                try:
                    kr.add(uid=item_uid, ai_text=ai_text, human_text=hv,
                           src="override", note="工单%s" % aid)
                except Exception:
                    pass
            # P2-1：确认/驳回都会改变工单列表，缓存立刻失效，别让处理完的还挂在列表里
            cache_clear("pending_actions", "stats")
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/reject":
            ok, detail = ka.reject(aid, by="panel", note=b.get("reason"))
            cache_clear("pending_actions", "stats")
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/hanging_done":
            # 只写本地台账（让这条从巡检清单消失），不写商城表、不调码支付
            try:
                from ai import hanging as hg
                ok, detail = hg.mark_done(b.get("ordersn"), by="panel", note=b.get("note") or "")
                # N4：标记后这条要从巡检清单消失，而 hanging 缓存 TTL 60s
                # ——不清的话老板点了「已核对」，列表里那条最多还在 1 分钟。
                if ok:
                    cache_clear("hanging")
                return self._send(200, {"ok": bool(ok), "detail": str(detail)})
            except Exception as e:
                return self._send(200, {"ok": False, "detail": str(e)[:160]})
        if p == "/api/hanging_supplement":
            # 一键补单（写操作！）：操作口令 + 人工显式确认收款，码支付平台自己不核验
            _ok, _msg = ops_gate(b)
            if not _ok:
                return self._send(200, {"ok": False, "detail": _msg})
            ok, detail = hanging_supplement(b.get("ordersn"),
                                            confirm_paid=bool(b.get("confirm_paid")),
                                            note=b.get("note") or "")
            # N1：补单成功要立刻从悬空款清单消失。幂等锁能挡住重复发货，但老板会以为
            # 没生效而反复点（资金动作，反复点很危险）——所以必须清缓存。
            if ok:
                cache_clear("hanging")
            out = {"ok": bool(ok), "detail": str(detail) if not ok else ""}
            if ok and isinstance(detail, dict):
                out.update(detail)
            return self._send(200, out)
        if p == "/api/swap_exec":
            # 换货（写操作！）：操作口令 + 人工批准 + 前端二次确认，闸门判定 notice 时只发说明
            _ok, _msg = ops_gate(b)
            if not _ok:
                return self._send(200, {"ok": False, "detail": _msg})
            ok, detail = swap_approve(b.get("ordersn"), b.get("goods_id"), b.get("keyword"),
                                      b.get("channel"), b.get("uid"), b.get("cid"),
                                      confirm=bool(b.get("confirm")), note=b.get("note") or "")
            # N2：_swap_index 的 swap_done 标记是**防重复换货**的闸门
            #（同一订单不许在会话/投诉两个通道各换一次）。它来自 open_cplts 缓存（TTL 20s），
            # 换完不立刻清 → 这 20 秒内还可能再换一次。所以这两个 key 必须立刻失效。
            if ok:
                cache_clear("open_cplts", "pending_actions")
            out = {"ok": bool(ok), "detail": str(detail) if not ok else ""}
            if ok and isinstance(detail, dict):
                out.update(detail)
            return self._send(200, out)
        if p == "/api/swap_reset":
            # 人工显式重置「同订单只换一次」（历史留痕不删）——开闸等于允许再发一次货，也要操作口令
            _ok, _msg = ops_gate(b)
            if not _ok:
                return self._send(200, {"ok": False, "detail": _msg})
            try:
                from ai import afguard as ag
                ok, detail = ag.reset(b.get("ordersn"), by="panel", note=b.get("note") or "")
                # N2 同理：重置闸门 = 允许再换一次，标记要立刻生效，别等缓存过期
                if ok:
                    cache_clear("open_cplts", "pending_actions")
                return self._send(200, {"ok": bool(ok), "detail": str(detail)})
            except Exception as e:
                return self._send(200, {"ok": False, "detail": str(e)[:160]})
        if p == "/api/complain_reply":
            # 商城投诉回复：只走商城后台官方接口，不在值守台里直接改商城表
            ok, detail = complain_reply(aid, b.get("text"), b.get("status"))
            # P2-1：回复会改投诉状态/线程，相关缓存失效
            cache_clear("open_cplts", "complain_wait")
            # PR-A：回复后立刻回读投影（首响/挂起/结单/末条来源都变了）
            if ok and cpltq is not None:
                try:
                    cpltq.sync_from_db()
                except Exception:
                    pass
            return self._send(200, {"ok": bool(ok), "detail": str(detail)})
        if p == "/api/complain_claim":
            try:
                _ok, _msg = ops_gate(b)
                if not _ok:
                    return self._send(200, {"ok": False, "detail": _msg})
                if cpltq is None:
                    return self._send(200, {"ok": False, "error": "投诉投影模块未加载"})
                actor = sess_user(self._cookie("kf_sid")) or str(AUTH.get("user") or "panel")
                res = cpltq.claim(str(b.get("id") or b.get("cplt_id") or ""), actor=actor,
                                  lock_ver=b.get("lock_ver"),
                                  admin_reassign=bool(b.get("admin_reassign")))
                if res.get("ok"):
                    cache_clear("open_cplts", "pending_actions")
                return self._send(200, res)
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/complain_release":
            try:
                _ok, _msg = ops_gate(b)
                if not _ok:
                    return self._send(200, {"ok": False, "detail": _msg})
                if cpltq is None:
                    return self._send(200, {"ok": False, "error": "投诉投影模块未加载"})
                actor = sess_user(self._cookie("kf_sid")) or str(AUTH.get("user") or "panel")
                res = cpltq.release(str(b.get("id") or b.get("cplt_id") or ""), actor=actor,
                                    reason=str(b.get("reason") or ""), lock_ver=b.get("lock_ver"),
                                    admin_release=bool(b.get("admin_release")))
                if res.get("ok"):
                    cache_clear("open_cplts", "pending_actions")
                return self._send(200, res)
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/complain_progress":
            try:
                _ok, _msg = ops_gate(b)
                if not _ok:
                    return self._send(200, {"ok": False, "detail": _msg})
                if cpltq is None:
                    return self._send(200, {"ok": False, "error": "投诉投影模块未加载"})
                actor = sess_user(self._cookie("kf_sid")) or str(AUTH.get("user") or "panel")
                nodv = b.get("needs_owner_decision")
                if not isinstance(nodv, bool):
                    nodv = None
                res = cpltq.progress(str(b.get("id") or b.get("cplt_id") or ""), actor=actor,
                                     lock_ver=b.get("lock_ver"),
                                     status=str(b.get("status") or ""),
                                     note=str(b.get("note") or ""),
                                     owner_summary=str(b.get("owner_summary") or ""),
                                     needs_owner_decision=nodv,
                                     risk=b.get("risk"),
                                     admin_override=bool(b.get("admin_override")))
                if res.get("ok"):
                    cache_clear("open_cplts", "pending_actions")
                return self._send(200, res)
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/model_save":
            ok, detail = model_save(b.get("id"), b.get("enabled"), b.get("base_url"),
                                    b.get("model"), b.get("timeout"), b.get("api_key"))
            return self._send(200, {"ok": bool(ok), "detail": str(detail)})
        if p == "/api/af_tier":
            ok, detail = af_tier_set(b.get("tier"))
            return self._send(200, {"ok": bool(ok), "detail": str(detail)})
        if p == "/api/sync_mode":
            ok, detail = sync_set(b.get("auto_close"))
            return self._send(200, {"ok": bool(ok), "detail": str(detail)})
        if p == "/api/ai_auto":
            en = b.get("enabled")
            ok, detail = ai_auto_set(en if isinstance(en, bool) else None, b.get("secs"))
            return self._send(200, {"ok": bool(ok), "detail": str(detail)})
        if p == "/api/release":
            uid = str(b.get("uid") or "")
            if not uid:
                return self._send(400, {"ok": False, "detail": "uid 必填"})
            ok, detail = release_uid(uid)
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/unrelease":
            ok, detail = unrelease_uid(str(b.get("uid") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/adopt":
            cid = str(b.get("id") or "")
            txt = str(b.get("text") or "").strip()
            if txt and kr is not None:
                try:
                    r0, m0 = kr.set_text(cid, txt)
                    if not r0 and "不存在" in str(m0):
                        kr.add(uid=str(b.get("uid") or ""), ai_text=str(b.get("ai") or ""),
                               human_text=txt, src="rewrite")
                except Exception:
                    pass
            ok, detail = kl.adopt(cid, cate=str(b.get("cate") or ""),
                                  title=str(b.get("title") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/drop":
            ok, detail = kl.drop(str(b.get("id") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/rewrite":
            if kr is None:
                return self._send(200, {"ok": False, "detail": "kefu_rewrite 未加载"})
            ok, detail = kr.add(uid=str(b.get("uid") or ""), ai_text=str(b.get("ai") or ""),
                                human_text=str(b.get("text") or ""), src="rewrite")
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/speech":
            op = str(b.get("op") or "")
            if op == "edit":
                ok, detail = speech_edit(b.get("id"), b.get("title"), b.get("content"))
            elif op == "del":
                ok, detail = speech_del(b.get("id"))
            else:
                ok, detail = False, "op 必须是 edit 或 del"
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/send":
            ok, detail = send_msg(str(b.get("uid") or ""), str(b.get("text") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/sandbox":
            return self._send(200, sandbox(str(b.get("uid") or ""), str(b.get("text") or "")))
        if p == "/api/ai_cmd":
            # AI 指挥台（2026-10-20）：老板用一句话查商城 / 加扣余额。
            # 查询类**只读**直接返回；加/扣款只返回「待确认计划」，不在此执行
            # —— 真正写库走 /api/ai_money（还要过操作口令）。
            if panel_ai_cmd is None:
                return self._send(200, {"ok": False, "类型": "未识别",
                                        "error": "AI 指挥台模块未加载"})
            try:
                return self._send(200, panel_ai_cmd.run(str(b.get("text") or "")))
            except Exception as e:
                return self._send(200, {"ok": False, "类型": "异常",
                                        "error": "执行出错：" + str(e)[:150]})
        if p == "/api/ai_member":
            # ===== 改等级 / 改状态 / 改密码（用户管理 · 三道锁）=====
            # 锁1 参数校验在 exec_member 与 cmd_*（含用户存在性校验——changeLevel 不校验）
            # 锁2 操作口令  锁3 二次确认  锁4 本地审计（商城后台自己有操作日志）
            # ⚠️ 与 ai_money 同样原则：**不信任前端数值**，计划由后端重新生成。
            if panel_ai_cmd is None:
                return self._send(200, {"ok": False, "detail": "AI 指挥台模块未加载"})
            op = str(b.get("op") or "")
            if op not in ("等级", "状态", "密码"):
                return self._send(200, {"ok": False, "detail": "op 必须是 等级/状态/密码"})
            if not b.get("confirm"):
                return self._send(200, {"ok": False, "detail": "缺少二次确认"})
            _ok, _msg = ops_gate(b)
            if not _ok:
                return self._send(200, {"ok": False, "detail": _msg})
            try:
                uid = str(b.get("uid") or "")
                if not uid.isdigit():
                    return self._send(200, {"ok": False, "detail": "uid 不合法"})
                if op == "等级":
                    plan, err = None, None
                    # 后端重新解析等级（不信任前端传的 level_id）
                    t = "改等级 %s %s" % (uid, str(b.get("level") or ""))
                    r0 = panel_ai_cmd.cmd_setlevel(t)
                    if not r0.get("ok") or r0.get("类型") != "改等级待确认":
                        return self._send(200, {"ok": False,
                                                "detail": r0.get("error") or "等级参数不合法"})
                    plan = r0["计划"]
                elif op == "状态":
                    t = "%s %s" % ("启用" if str(b.get("on")) in ("1", "true") else "禁用", uid)
                    r0 = panel_ai_cmd.cmd_setstatus(t)
                    if not r0.get("ok") or r0.get("类型") != "改状态待确认":
                        return self._send(200, {"ok": False,
                                                "detail": r0.get("error") or "状态参数不合法"})
                    plan = r0["计划"]
                else:  # 密码
                    pwd = str(b.get("password") or "")
                    t = "改密码 %s%s" % (uid, (" " + pwd) if pwd else "")
                    r0 = panel_ai_cmd.cmd_resetpwd(t)
                    if not r0.get("ok") or r0.get("类型") != "改密码待确认":
                        return self._send(200, {"ok": False,
                                                "detail": r0.get("error") or "密码参数不合法"})
                    plan = r0["计划"]
                ok, detail = panel_ai_cmd.exec_member(plan)
                try:
                    ka.audit({"op": "ai_member_" + op, "uid": uid,
                              "target": plan.get("目标等级") or plan.get("目标状态") or
                                        ("随机密码" if plan.get("随机") else "指定密码"),
                              "reason": plan.get("原因") or "", "by": "panel",
                              "via": "AI指挥台", "ok": bool(ok),
                              "detail": str(detail)[:160]})
                except Exception:
                    pass
                return self._send(200, {"ok": bool(ok), "detail": str(detail),
                                        "计划": plan})
            except Exception as e:
                return self._send(200, {"ok": False, "detail": "执行出错：" + str(e)[:150]})
        if p == "/api/order_refund_check":
            # 订单退款护栏预检（只读）：前端点「立即退款」前先问一次能不能退
            if panel_mall_refund is None:
                return self._send(200, {"ok": False, "detail": "退款模块未加载"})
            try:
                return self._send(200, panel_mall_refund.check(
                    str((b or {}).get("ordersn") or b.get("ordersn") or "")))
            except Exception as e:
                return self._send(200, {"ok": False, "detail": "预检失败：" + str(e)[:150]})
        if p == "/api/order_refund":
            # ⚠️ 订单退款（走商城管理后台原生接口）：操作口令 + 护栏 + 审计
            #    rtype: full=全退(dual status=5) / cards=按张退(back_order+card_list)
            #           status=仅改状态(dual status=2/4)
            if panel_mall_refund is None:
                return self._send(200, {"ok": False, "detail": "退款模块未加载"})
            _ok, _msg = ops_gate(b)
            if not _ok:
                return self._send(200, {"ok": False, "detail": _msg})
            try:
                r = panel_mall_refund.order_refund(
                    str((b or {}).get("ordersn") or ""),
                    rtype=str((b or {}).get("rtype") or "full"),
                    amount=(b or {}).get("amount"),
                    status=str((b or {}).get("status") or "5"),
                    content=str((b or {}).get("content") or ""),
                    oper_note=str((b or {}).get("note") or ""))
                return self._send(200, r)
            except Exception as e:
                return self._send(200, {"ok": False,
                                        "detail": "退款执行异常：" + str(e)[:180]})
        if p == "/api/clawbot_acquire":
            # 重新获取 context_token（需 35 秒内手机给 bot 发过消息；前端会轮询重试）
            if panel_clawbot is None:
                return self._send(200, {"ok": False, "detail": "模块未加载"})
            ok, detail = panel_clawbot.acquire()
            return self._send(200, {"ok": bool(ok), "detail": str(detail)[:600]})
        if p == "/api/clawbot_resync":
            # 用 iLink 游标里的 botToken 刷新凭证（secret 轮转后自愈）
            if panel_clawbot is None:
                return self._send(200, {"ok": False, "detail": "模块未加载"})
            ok, detail = panel_clawbot.resync()
            return self._send(200, {"ok": bool(ok), "detail": str(detail)[:600]})
        if p == "/api/aftersale_digest_repush":
            # 重推今天的日报（推不出去也不影响面板里查看）
            if panel_clawbot is None:
                return self._send(200, {"ok": False, "detail": "模块未加载"})
            ok, detail = panel_clawbot.repush_digest()
            return self._send(200, {"ok": bool(ok), "detail": str(detail)[:400]})
        if p == "/api/clawbot_reset":
            # 手动清零「连续失败」计数与冷静期（通道已恢复但计数卡住时用）
            if panel_clawbot is None:
                return self._send(200, {"ok": False, "detail": "模块未加载"})
            ok = panel_clawbot.reset_fail()
            return self._send(200, {"ok": bool(ok),
                                    "detail": "已清零失败计数" if ok else "清零失败"})
        if p == "/api/clawbot_test":
            # 推送一条测试消息，验证通道真的通
            if panel_clawbot is None:
                return self._send(200, {"ok": False, "detail": "模块未加载"})
            ok, detail = panel_clawbot.test_push(str(b.get("text") or ""))
            return self._send(200, {"ok": bool(ok), "detail": str(detail)[:600]})
        if p == "/api/clawbot_token":
            # ⚠️ 写 botToken 属敏感操作：必须先过操作口令，且格式严格校验
            if panel_clawbot is None:
                return self._send(200, {"ok": False, "detail": "模块未加载"})
            _ok, _msg = ops_gate(b)
            if not _ok:
                return self._send(200, {"ok": False, "detail": _msg})
            ok, detail = panel_clawbot.save_token(str(b.get("token") or ""))
            return self._send(200, {"ok": bool(ok), "detail": str(detail)[:300]})
        if p == "/api/track_page":
            # 页面访问埋点上报：只收「页面名+时间戳」，不收任何内容
            rows = raw_b.get("rows") if isinstance(raw_b, dict) else raw_b
            ok, detail = track_page(rows)
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/ai_money":
            # ===== 加款 / 扣款执行（资金动作 · 四道锁）=====
            # 锁1 单笔上限 100 元、锁2 操作口令、锁3 二次确认、锁4 留痕（商城流水 + 本地审计）
            #
            # ⚠️ 关键安全点：**不信任前端传来的金额/余额**。
            #    后端只用 uid+amount+kind 重新生成计划（_money_plan 会再走一遍上限与
            #    余额校验），所以前端就算被改包把 10 改成 9999，也会被上限拦住。
            if panel_ai_cmd is None:
                return self._send(200, {"ok": False, "detail": "AI 指挥台模块未加载"})
            kind = str(b.get("kind") or "")
            if kind not in ("add", "cut"):
                return self._send(200, {"ok": False, "detail": "kind 必须是 add 或 cut"})
            if not b.get("confirm"):
                return self._send(200, {"ok": False, "detail": "缺少二次确认"})
            _ok, _msg = ops_gate(b)                     # 锁2 操作口令
            if not _ok:
                return self._send(200, {"ok": False, "detail": _msg})
            try:
                plan, err = panel_ai_cmd._money_plan(  # 锁1 上限/余额校验（后端重算）
                    b.get("uid"), b.get("amount"), kind, str(b.get("reason") or ""))
                if err:
                    return self._send(200, {"ok": False, "detail": err})
                ok, detail = panel_ai_cmd.exec_money(plan)   # 写余额 + 写商城流水
                # 锁4 留痕：本地审计再记一笔（商城流水已在 exec_money 里写了）
                try:
                    ka.audit({"op": "ai_money_" + kind, "uid": plan.get("uid"),
                              "amount": plan.get("金额"),
                              "before": plan.get("变动前"), "after": plan.get("变动后"),
                              "reason": plan.get("原因"), "by": "panel",
                              "via": "AI指挥台", "ok": bool(ok),
                              "detail": str(detail)[:160]})
                except Exception:
                    pass
                return self._send(200, {"ok": bool(ok), "detail": str(detail),
                                        "计划": plan})
            except Exception as e:
                return self._send(200, {"ok": False,
                                        "detail": "执行出错：" + str(e)[:150]})
        if p == "/api/need_op":
            uid = str(b.get("uid") or "")
            topic = str(b.get("topic") or "")
            op = str(b.get("op") or "")
            if not uid or not topic:
                return self._send(400, {"ok": False, "detail": "uid 与 topic 必填"})
            # P1-1：needs 的 load→改→save 是 read-modify-write，整段锁住
            with _WLOCK:
                d = needs_load()
                rec = d.get(uid) or {}
                items = rec.get("items") or []
                left = [x for x in items if (x.get("topic") or "") != topic]
                if len(left) == len(items):
                    return self._send(200, {"ok": False, "detail": "未找到该需求"})
                if op == "delete":
                    rec["items"] = left
                    msg = "已删除需求「%s」" % topic[:24]
                else:
                    for x in items:
                        if (x.get("topic") or "") == topic:
                            x["status"] = "已解决"
                            x["updated_at"] = kw.now_str()
                    msg = "需求「%s」已标记解决" % topic[:24]
                if not left and op == "delete":
                    d.pop(uid, None)
                else:
                    rec["updated_at"] = kw.now_str()
                    d[uid] = rec
                needs_save(d)
            return self._send(200, {"ok": True, "detail": msg})
        if p == "/api/hist_del":
            # 历史待办删除（区别于销账：销账是入档，这是把留档彻底删掉）。
            # 唯一键 = "uid_closed_ts"（同一 uid 可能销账多次，uid 不唯一；
            # 分隔符用下划线而不是 |，前端 esc()=encodeURIComponent 会把 | 编成 %7C 导致匹配不上）。
            # 兼容单条 key / uid，也支持 keys 数组批量。
            raw = b.get("keys")
            keys = [str(x) for x in raw if str(x)] if isinstance(raw, list) else []
            one = str(b.get("key") or b.get("uid") or "")
            if one:
                keys.append(one)
            if not keys:
                return self._send(400, {"ok": False, "detail": "key 必填"})
            ks = set(keys)
            only_uid = all(("_" not in k) for k in ks)   # 只给了裸 uid → 删该 uid 的全部留档
            # P1-1：load→过滤→save 必须是一个原子临界区，否则删的瞬间别人归档一条就被我们覆盖掉
            gone = 0
            with _WLOCK:
                try:
                    items = hist_load()
                except Exception as e:
                    return self._send(200, {"ok": False, "detail": "读取失败：" + str(e)[:120], "done": 0})
                keep = []
                for it in items:
                    u = str(it.get("uid", "") or "")
                    full = u + "_" + str(it.get("closed_ts") or "")
                    if full in ks or (only_uid and u in ks):
                        gone += 1
                        continue
                    keep.append(it)
                if gone:
                    hist_save(keep)
            return self._send(200, {"ok": gone > 0, "done": gone,
                                    "detail": ("已删除 %d 条历史留档" % gone) if gone else "没有匹配的历史留档"})
        if p == "/api/hq/claim":
            try:
                _ok, _msg = ops_gate(b)
                if not _ok:
                    return self._send(200, {"ok": False, "detail": _msg})
                import panel_hq as phq
                actor = sess_user(self._cookie("kf_sid")) or str(AUTH.get("user") or "panel")
                return self._send(200, phq.claim(str(b.get("uid") or ""), actor=actor,
                                                 lock_ver=b.get("lock_ver"),
                                                 admin_reassign=bool(b.get("admin_reassign"))))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/hq/release":
            try:
                _ok, _msg = ops_gate(b)
                if not _ok:
                    return self._send(200, {"ok": False, "detail": _msg})
                import panel_hq as phq
                actor = sess_user(self._cookie("kf_sid")) or str(AUTH.get("user") or "panel")
                return self._send(200, phq.release(str(b.get("uid") or ""), actor=actor,
                                                   reason=str(b.get("reason") or ""), lock_ver=b.get("lock_ver"),
                                                   admin_release=bool(b.get("admin_release"))))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/hq/resolve":
            try:
                _ok, _msg = ops_gate(b)
                if not _ok:
                    return self._send(200, {"ok": False, "detail": _msg})
                import panel_hq as phq
                uid = str(b.get("uid") or "")
                actor = sess_user(self._cookie("kf_sid")) or str(AUTH.get("user") or "panel")
                note = str(b.get("note") or b.get("close_reason") or "")
                outcome = str(b.get("outcome") or "resolved")
                lock_ver = b.get("lock_ver")
                def _archive(item):
                    # preserve original queue fields; add close metadata (compat with hq_close history)
                    hist_archive(item, actor or "panel")
                def _cleanup(uid0):
                    # parity with /api/hq_close: clear AI_SILENCE and AI_AUTO for resolved uid
                    s = kw.load_json(AI_SILENCE, {})
                    if isinstance(s, dict) and uid0 in s:
                        s.pop(uid0, None)
                        kw.save_json(AI_SILENCE, s)
                    ad = kw.load_json(AI_AUTO, {})
                    if isinstance(ad, dict) and uid0 in ad:
                        ad.pop(uid0, None)
                        kw.save_json(AI_AUTO, ad)
                res = phq.resolve(uid, actor=actor, note=note, outcome=outcome, lock_ver=lock_ver,
                                  archive_fn=_archive, cleanup_fn=_cleanup,
                                  admin_force=bool(b.get("admin_force")))
                if res.get("ok"):
                    cache_clear("stats", "pending_actions", "open_cplts")
                return self._send(200, res)
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p in ("/api/hq/owner_summary", "/api/hq_owner_summary"):
            try:
                _ok, _msg = ops_gate(b)
                if not _ok:
                    return self._send(200, {"ok": False, "detail": _msg})
                import panel_hq as phq
                actor = sess_user(self._cookie("kf_sid")) or str(AUTH.get("user") or "panel")
                return self._send(200, phq.owner_summary(str(b.get("uid") or ""), actor=actor,
                                                         summary=str(b.get("summary") or ""),
                                                         needs_owner_decision=bool(b.get("needs_owner_decision", True)),
                                                         lock_ver=b.get("lock_ver"),
                                                         admin_override=bool(b.get("admin_override"))))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/hq/escalate":
            try:
                _ok, _msg = ops_gate(b)
                if not _ok:
                    return self._send(200, {"ok": False, "detail": _msg})
                import panel_hq as phq
                actor = sess_user(self._cookie("kf_sid")) or str(AUTH.get("user") or "panel")
                return self._send(200, phq.mark_escalated(str(b.get("uid") or ""), actor=actor,
                                                         level=b.get("level") or 0, reason=str(b.get("reason") or ""),
                                                         lock_ver=b.get("lock_ver"),
                                                         admin_override=bool(b.get("admin_override"))))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)[:160]})
        if p == "/api/hq_close":
            # 支持单条（uid）与批量（uids 数组）两种入参，批量用于待办页勾选多条一次销账
            uid = str(b.get("uid") or "")
            raw = b.get("uids")
            uids = [str(x) for x in raw if str(x)] if isinstance(raw, list) else ([uid] if uid else [])
            if not uids:
                return self._send(400, {"ok": False, "detail": "uid 必填"})
            try:
                # P1-1：批量销账横跨 4 个 state 文件的 load→改→save，整段锁住。
                # 不锁的后果：两条并发销账，后写的整份覆盖先写的——另一条待办凭空消失、
                # 留档也丢。hist_archive 内部还会再取同一把 RLock（可重入，不会自锁）。
                with _WLOCK:
                    d = kw.load_json(HUMAN_Q, {}) or {}
                    s = kw.load_json(AI_SILENCE, {})
                    sil_ch = False
                    if isinstance(s, dict):
                        for u in uids:
                            if u in s:
                                s.pop(u, None)
                                sil_ch = True
                    if sil_ch:
                        kw.save_json(AI_SILENCE, s)
                    q_ch, done, fail = False, [], []
                    for u in uids:
                        e = d.pop(u, None) if (isinstance(d, dict) and u in d) else None
                        if e is not None:
                            q_ch = True
                        try:
                            # 转入历史待办；队列里没有（静默/督办来源）也留档，保证待办页不再显示
                            hist_archive(e or {"uid": u, "kind": "", "reason": "",
                                               "last_msg": "", "media": "", "at": kw.now_str(),
                                               "ts": time.time()}, "panel")
                            done.append(u)
                        except Exception:
                            fail.append(u)
                    if q_ch:
                        kw.save_json(HUMAN_Q, d)
                    _ad = kw.load_json(AI_AUTO, {})
                    if isinstance(_ad, dict):
                        _ac = False
                        for u in uids:
                            if u in _ad:
                                _ad.pop(u, None)
                                _ac = True
                        if _ac:
                            kw.save_json(AI_AUTO, _ad)     # 销账 = 人工已处理完，撤标记
                if len(uids) == 1:
                    detail = "已销账并转入历史待办 uid=%s" % uids[0]
                else:
                    detail = "已批量销账 %d 条（成功 %d，失败 %d）" % (len(uids), len(done), len(fail))
                # N3：销账改了 human_queue，stats（今日待处理/转人工计数，TTL 30s）
                # 与 pending_actions 必须立刻失效 —— 否则老板销完账，待办页的计数
                # 还写着旧数字，最容易怀疑「是不是没销成功」又点一次。
                cache_clear("stats", "pending_actions", "open_cplts")
                # 售后联动：销账后只提示「该客户还有未结投诉」，**绝不自动回复商城投诉**
                try:
                    if tsy is not None:
                        tips = []
                        for u in uids:
                            cs = tsy.complains_of(uid=u, open_only=True, limit=5)
                            if cs:
                                tips.append("uid %s 还有 %d 条未结投诉（%s）"
                                            % (u, len(cs), "、".join("#%s" % c["id"] for c in cs[:3])))
                        if tips:
                            detail += "；" + "；".join(tips) + "，去「投诉」页处理"
                except Exception:
                    pass
                return self._send(200, {"ok": not fail, "detail": detail,
                                        "done": done, "fail": fail})
            except Exception as e:
                return self._send(200, {"ok": False, "detail": "销账失败：%s" % e})
        if p == "/api/pause":
            ok, detail = set_pause(bool(b.get("on")))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/upstream/check":
            # 只读核对：仅调商城 GET order/info；不写商城、不改单、不退款
            if panel_upstream is None:
                return self._send(200, {"ok": False, "detail": "上游清单模块未加载"})
            try:
                day = str(b.get("day") or "").strip()
                return self._send(200, panel_upstream.check_batch(
                    day or None, force=bool(b.get("force")), by="panel"))
            except Exception:
                return self._send(200, {"ok": False, "detail": "核对失败，请稍后重试"})
        if p.startswith("/api/upstream/"):
            # 敏感动作统一闸门：值守台登录会话 + 操作口令（服务端 ops_gate 校验，不信前端自称）
            if panel_upstream is None:
                return self._send(200, {"ok": False, "detail": "上游清单模块未加载"})
            _ok, _msg = ops_gate(b)
            if not _ok:
                return self._send(200, {"ok": False, "detail": _msg, "ops_denied": True})
            who = sess_user(self._cookie("kf_sid")) or "panel"
            day = str(b.get("day") or "").strip()
            try:
                if p == "/api/upstream/import":
                    return self._send(200, panel_upstream.import_draft(
                        b.get("text"), day or None, by=who))
                if p == "/api/upstream/generate":
                    return self._send(200, panel_upstream.generate_draft(day or None, by=who))
                if p == "/api/upstream/confirm":
                    return self._send(200, panel_upstream.confirm_batch(day, by=who))
                if p == "/api/upstream/mark":
                    return self._send(200, panel_upstream.mark_item(
                        day, b.get("id"), upstream_status=b.get("upstream_status"),
                        note=b.get("note"), aftersale_type=b.get("aftersale_type"), by=who))
                if p == "/api/upstream/exclude":
                    return self._send(200, panel_upstream.exclude_item(
                        day, b.get("id"), b.get("reason") or "", by=who))
                if p == "/api/upstream/reveal":
                    return self._send(200, panel_upstream.reveal_item(day, b.get("id"), by=who))
                if p == "/api/upstream/copy":
                    return self._send(200, panel_upstream.build_copy_text(
                        day, str(b.get("supplier") or ""), by=who))
                return self._send(404, {"error": "not found"})
            except Exception:
                # 异常信息一律不回显，避免把卡密/草稿带进响应或错误日志
                return self._send(200, {"ok": False, "detail": "操作失败，请稍后重试"})
        if p == "/api/mode":
            ok, detail = set_mode(str(b.get("mode") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/logout":
            tok = self._cookie("kf_sid")
            if tok in _SESS:
                _SESS.pop(tok, None)
                _save_sess()
            return self._send(200, {"ok": True, "detail": "已退出登录"},
                             cookie="kf_sid=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
        if p == "/api/passwd":
            return self._do_passwd(b)
        if p == "/api/coach/chat":
            try:
                return self._send(200, coach_chat(str(b.get("text") or "")))
            except Exception as e:
                return self._send(200, {"ok": False, "answer": "", "candidates": [],
                                        "error": str(e)[:200]})
        if p == "/api/coach/history":
            return self._send(200, {"messages": coach_history()})
        if p == "/api/coach/reset":
            ok, detail = coach_reset()
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/coach/save":
            ok, detail = coach_save(str(b.get("op") or ""), str(b.get("content") or ""),
                                 str(b.get("scene") or ""), str(b.get("say") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/coach/del":
            ok, detail = coach_del(b.get("i"))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/coach/auto":
            ok, detail = coach_auto_set(bool(b.get("on")))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/coach/extract":
            try:
                return self._send(200, coach_extract())
            except Exception as e:
                return self._send(200, {"ok": False, "items": [], "added": [],
                                        "dup": 0, "error": str(e)[:160]})
        if p == "/api/coach/undo":
            ok, detail = coach_auto_undo()
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/kb/save":
            try:
                ok, detail = kb_save(str(b.get("src") or ""), str(b.get("grp") or ""),
                                     int(b.get("i")), str(b.get("title") or ""),
                                     str(b.get("content") or ""))
            except Exception as e:
                ok, detail = False, "参数异常：" + str(e)[:120]
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/kb/del":
            try:
                ok, detail = kb_del(str(b.get("src") or ""), str(b.get("grp") or ""), int(b.get("i")))
            except Exception as e:
                ok, detail = False, "参数异常：" + str(e)[:120]
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/kb/add":
            try:
                ok, detail = kb_add(str(b.get("src") or ""), str(b.get("grp") or ""),
                                    str(b.get("title") or ""), str(b.get("content") or ""))
            except Exception as e:
                ok, detail = False, "参数异常：" + str(e)[:120]
            return self._send(200, {"ok": ok, "detail": str(detail)})
        return self._send(404, {"error": "not found"})


    def _sse(self):
        """SSE 长连接：先回放最近的操作回执，之后实时推；20 秒无事件发心跳保活。
        注意：绝不能走 _send（它会写 Content-Length，长连接就断了）。"""
        sse_start()
        q = _sse_queue.Queue(maxsize=200)
        with SSE_LOCK:
            SSE_QUEUES.add(q)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")   # 关键：让 nginx 不缓冲，否则事件全被攒住
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"retry: 3000\n\n")
            for ev in SSE_LOG[-10:]:
                e2 = dict(ev)
                e2["replay"] = 1   # 标记为历史回放：前端照常展示，但不参与去重判定
                self.wfile.write(("data: " + json.dumps(e2, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    line = q.get(timeout=20)
                except _sse_queue.Empty:
                    line = ": ping\n\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
        except Exception:
            pass
        finally:
            with SSE_LOCK:
                SSE_QUEUES.discard(q)

    def _do_login(self):
        b = self._body()
        u = str(b.get("user") or "").strip()
        pw = str(b.get("pass") or "")
        if u == AUTH["user"] and pw == AUTH["pass"]:
            tok = sess_new(u)
            return self._send(200, {"ok": True, "user": u},
                             cookie="kf_sid=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                                    % (tok, SESS_TTL))
        return self._send(200, {"ok": False, "detail": "账号或密码错误"})

    def _do_passwd(self, b):
        old = str(b.get("old_pass") or "")
        if old != AUTH["pass"]:
            return self._send(200, {"ok": False, "detail": "当前密码不正确"})
        nu = str(b.get("user") or "").strip()
        np_ = str(b.get("new_pass") or "").strip()
        if not nu and not np_:
            return self._send(200, {"ok": False, "detail": "没有要修改的内容"})
        if np_ and len(np_) < 6:
            return self._send(200, {"ok": False, "detail": "新密码至少 6 位"})
        if nu:
            AUTH["user"] = nu
        if np_:
            AUTH["pass"] = np_
        try:
            kw.save_json(AUTH_FILE, AUTH)
        except Exception as e:
            return self._send(200, {"ok": False, "detail": "保存失败：%s" % str(e)[:120]})
        for k in list(_SESS.keys()):
            if k != self._cookie("kf_sid"):
                _SESS.pop(k, None)
        _save_sess()
        return self._send(200, {"ok": True, "detail": "已更新登录账号密码，其它设备的登录已失效"})


try:
    sse_wrap_boot()
except Exception:
    pass


def main():
    srv = ThreadingHTTPServer((BIND, PORT), H)
    print("kefu_panel v3 on http://%s:%d (user=%s)" % (BIND, PORT, AUTH.get("user")), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
