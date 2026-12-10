#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_clawbot_daemon.py — 值守台 ⇄ 微信 ClawBot 端到端直连守护进程
====================================================================
定位（方案 A：服务器自包含 daemon，全程不经过 WorkBuddy）：

    老板微信 --iLink getupdates 长轮询--> 本 daemon --> 直接读写 state 文件
    推送方向仍走 clawbot_push.py（ilink sendmessage，与入站同一协议脚本）

  * 入站游标：复用 push_cache.json 的 get_updates_buf（协议支持多连接独立游标，
    与 WorkBuddy 连接、推送方向各自消费，互不干扰——已实测验证）
  * 出站回复：用入站消息自带的 context_token，随收随刷新（天然保活，
    老板每周任意聊一句即可远超 7 天刷新阈值）
  * 凭证：wechat_clawbot_push_mcp.get_token_from_settings() 三级优先级
    （credentials.json 明文 -> iLink 游标自愈 -> settings.json 兼容）

命令集（只读，直接执行）：
  帮助            命令清单
  状态            守护进程/协议通道/token/急停/待办/面板自检
  待办            当前待接管清单（state/duty_todo.json）
  告警            近两日 L2/L3 告警（events/kefu_*.jsonl）
  详情 <客户ID>   单个客户全貌（队列+待办+静默窗+最近事件）
  直链            生成面板免密登录链接（magic_link，30 分钟一次性）

命令集（写操作，Y/N 二次确认，120 秒过期）：
  接管 <客户ID>   我亲自接手：待办销账归档 + AI 静默窗延长（不抢话）
  销账 <客户ID>   问题解决：待办归档 + 解除 AI 静默（AI 恢复参与）
  急停            全局停止 AI 发送（监听/审计继续，touch state/pause）
  恢复            解除急停
  Y / 是 / 确认   执行待确认操作      N / 否 / 取消   放弃

安全模型：
  * owner 白名单 state/clawbot_owner.json：首次以协议缓存 user_id 初始化
    （即老板本人）；非 owner 消息只记审计，不执行、不回复
  * 写操作必须二次确认；所有命令记 logs/clawbot_cmd.log 审计
  * 日志不输出任何 token / 凭证内容
  * 与面板 / kefu_duty / kefu_ai 共用同一份 state 文件，语义逐字对齐：
    销账 = 面板 /api/hq_close（归档+清静默）；接管 = 销账 + 延长静默窗

systemd（部署时安装）：
  /etc/systemd/system/kefu-clawbot.service  Type=simple Restart=always

调试用法：
  python3 kefu_clawbot_daemon.py --selftest      # 自检（不联网）
  python3 kefu_clawbot_daemon.py --cmd "待办"     # 本地干跑分发器（不发送、不改文件）
  python3 kefu_clawbot_daemon.py --cmd "接管 14289" --live   # 干跑但真实执行写操作
  python3 kefu_clawbot_daemon.py --once           # 只轮询一轮（约 35 秒）后退出
"""
import argparse
import datetime
import glob
import json
import os
import socket
import sys
import time

BASE = os.environ.get("KEFU_BASE", "/root/kefu_ops")
CLAW_DIR = os.path.join(BASE, "clawbot")
sys.path.insert(0, CLAW_DIR)
sys.path.insert(0, BASE)
import wechat_clawbot_push_mcp as iw  # noqa: E402  （iLink 协议脚本，纯标准库）
import magic_link  # noqa: E402  （免密直链签名）
try:
    import push_fmt  # noqa: E402  （短链 + 统一排版）
except Exception:
    push_fmt = None

ST = os.path.join(BASE, "state")
LOGS = os.path.join(BASE, "logs")
EV_DIR = os.path.join(BASE, "events")
AI_CFG = os.path.join(BASE, "ai", "config.json")
CFG_FILE = os.path.join(BASE, "config.json")
PAUSE_FILE = os.path.join(ST, "pause")
TODO_FILE = os.path.join(ST, "duty_todo.json")
HUMAN_Q = os.path.join(ST, "human_queue.json")
HQ_HIST = os.path.join(ST, "hq_history.json")
HQ_HIST_MAX = 300
AI_SILENCE = os.path.join(ST, "ai_transfer.json")
AI_RELEASE = os.path.join(ST, "ai_release.json")
OWNER_FILE = os.path.join(ST, "clawbot_owner.json")
PENDING_FILE = os.path.join(ST, "clawbot_pending.json")
CMD_LOG = os.path.join(LOGS, "clawbot_cmd.log")
AUTH_FILE = os.path.join(ST, "panel_auth.json")
HEARTBEAT_FILE = os.path.join(ST, "clawbot_heartbeat.json")  # 看门狗心跳（kefu_duty 巡检）

PENDING_TTL = 120           # 二次确认有效期（秒）
PANEL_HOST = "127.0.0.1"
PANEL_PORT = 8899
ALERT_LEVELS = ("L2", "L3")
DEFAULT_SILENCE_SEC = 1800  # 与 ai/config.json transfer_silence_sec 默认值一致

DRY = False                 # --cmd 干跑默认True；--live 关闭
_START_TS = time.time()
_MSG_COUNT = 0
_LAST_POLL = 0
_DUMPED = False

for _d in (LOGS, ST):
    try:
        os.makedirs(_d, exist_ok=True)
    except Exception:
        pass


# ------------------------- 基础工具 -------------------------

def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(CMD_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, obj, mode=0o600):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return True
    except Exception as e:
        log("save %s fail: %r" % (path, e))
        return False


def fmt_min(m):
    m = int(m or 0)
    if m < 60:
        return "%d 分钟" % m
    if m < 1440:
        return "%.1f 小时" % (m / 60.0)
    return "%.1f 天" % (m / 1440.0)


def hm(ts):
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime("%H:%M")
    except Exception:
        return "-"


# ------------------------- 入站消息解析 -------------------------

def extract_text(m):
    """从入站消息取文本。协议出站用 item_list[].text_item.text，入站按同构推断，
    同时兜底 text/content 等常见字段；首批消息会 dump 结构供校准。"""
    il = m.get("item_list")
    if isinstance(il, list):
        for it in il:
            if isinstance(it, dict):
                ti = it.get("text_item")
                if isinstance(ti, dict):
                    t = (ti.get("text") or "").strip()
                    if t:
                        return t
    for k in ("text", "content", "msg", "message", "value"):
        v = m.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def dump_msg(m):
    """进程内首条消息 dump 一次结构（token 打码），供字段名校准。"""
    global _DUMPED
    if _DUMPED:
        return
    _DUMPED = True
    try:
        safe = {}
        for k, v in m.items():
            if "token" in k.lower():
                safe[k] = "<redacted len=%s>" % len(str(v))
            elif isinstance(v, (str, int, float, bool)) or v is None:
                safe[k] = (v[:120] + "…") if isinstance(v, str) and len(v) > 120 else v
            elif isinstance(v, list):
                safe[k] = ["<%s>" % type(x).__name__ for x in v]
            else:
                safe[k] = "<%s>" % type(v).__name__
        log("MSG-STRUCT " + json.dumps(safe, ensure_ascii=False)[:700])
    except Exception as e:
        log("dump_msg fail: %r" % (e,))


# ------------------------- owner 白名单 -------------------------

def panel_user():
    d = _load_json(AUTH_FILE, {}) or {}
    return str(d.get("user") or "boss")


def ensure_owner(uid):
    """首次以协议缓存 user_id 初始化 owner（即老板本人）；返回是否有权执行。"""
    d = _load_json(OWNER_FILE, {}) or {}
    if not d.get("owner"):
        cache = {}
        try:
            cache = iw.load_cache() or {}
        except Exception:
            pass
        seed = str(cache.get("user_id") or uid or "")
        if not seed:
            return False
        d = {"owner": seed, "init_at": now_str(),
             "init_by": "cache-seed" if cache.get("user_id") else "first-message"}
        _save_json(OWNER_FILE, d)
        log("owner initialized (%s): %s" % (d["init_by"], seed))
    return str(d.get("owner")) == str(uid)


# ------------------------- 命令解析 -------------------------

ALIASES = {
    "帮助": "help", "help": "help", "?": "help", "？": "help",
    "状态": "status", "status": "status",
    "待办": "todo", "todo": "todo",
    "告警": "alerts", "alert": "alerts", "alerts": "alerts",
    "详情": "detail", "detail": "detail",
    "直链": "link", "link": "link", "退款单": "refundable", "备料": "prep", "取备料": "prep", "可退": "refundable", "售后单": "refundable", "售后": "aftersale", "退款单查询": "refundable", "登录": "link",
    "接管": "takeover", "接手": "takeover", "takeover": "takeover",
    "销账": "close", "close": "close", "办完": "close",
    "急停": "pause", "pause": "pause", "停止": "pause",
    "恢复": "resume", "resume": "resume", "继续": "resume",
}
CONFIRM_WORDS = {"y", "yes", "是", "确认", "好的", "好", "ok", "对"}
CANCEL_WORDS = {"n", "no", "否", "取消", "算了", "不"}
WRITE_OPS = ("takeover", "close", "pause", "resume")


def parse_cmd(t):
    t = (t or "").strip()
    for alias in sorted(ALIASES, key=len, reverse=True):
        if t.lower().startswith(alias.lower()):
            return ALIASES[alias], t[len(alias):].strip()
    return None, ""


# ------------------------- 待确认状态机 -------------------------

def pend_load():
    d = _load_json(PENDING_FILE, {}) or {}
    if not isinstance(d, dict) or not d.get("op"):
        return None
    if time.time() > float(d.get("expire", 0) or 0):
        return None
    return d


def pend_set(op, arg=""):
    d = {"op": op, "arg": str(arg or ""), "ts": time.time(),
         "expire": time.time() + PENDING_TTL, "at": now_str()}
    _save_json(PENDING_FILE, d)
    return d


def pend_clear():
    try:
        if os.path.exists(PENDING_FILE):
            os.remove(PENDING_FILE)
    except Exception:
        pass


# ------------------------- 数据读取（只读命令） -------------------------

def silence_sec():
    d = _load_json(AI_CFG, {}) or {}
    try:
        return int(d.get("transfer_silence_sec", DEFAULT_SILENCE_SEC) or DEFAULT_SILENCE_SEC)
    except Exception:
        return DEFAULT_SILENCE_SEC


def panel_up():
    try:
        s = socket.create_connection((PANEL_HOST, PANEL_PORT), timeout=1.5)
        s.close()
        return True
    except Exception:
        return False


def token_info():
    try:
        cache = iw.load_cache() or {}
    except Exception:
        cache = {}
    at = float(cache.get("acquired_at", 0) or 0)
    has = bool(cache.get("context_token") and cache.get("user_id"))
    age = (time.time() - at) if (has and at) else None
    return {"has": has, "age_days": (age / 86400.0) if age is not None else None,
            "cursor": bool(cache.get("get_updates_buf"))}


def build_help():
    return (
        "【值守台微信命令】\n"
        "待办 — 当前待接管清单\n"
        "告警 — 近两日 L2/L3 告警\n"
        "详情 客户ID — 单个客户全貌\n"
        "售后 — 待处理订单的产品名+激活码\n"
        "直链 — 面板免密登录链接（30分钟一次性）\n"
        "状态 — 进程/通道/急停自检\n"
        "\n"
        "写操作（回复 Y 确认，2分钟内有效）：\n"
        "接管 客户ID — 我亲自接手：停督办+AI静默\n"
        "销账 客户ID — 问题解决：待办归档+AI恢复\n"
        "急停 — 全局停止 AI 发送\n"
        "恢复 — 解除急停\n"
        "\n"
        "非本人消息不执行；所有命令留审计日志。"
    )


def build_status():
    ti = token_info()
    cfg = _load_json(CFG_FILE, {}) or {}
    ch = ((cfg.get("webhook") or {}).get("clawbot") or {})
    todo = _load_json(TODO_FILE, {}) or {}
    items = todo.get("items") or []
    hq = _load_json(HUMAN_Q, {}) or {}
    up = time.time() - _START_TS
    lines = ["【值守台状态】"]
    lines.append("守护进程: 运行中（已运行 %s，处理消息 %d 条）"
                 % (fmt_min(up / 60), _MSG_COUNT))
    lines.append("协议通道: %s" % ("已开启" if ch.get("enabled") else "未开启(config.json)"))
    if ti["has"]:
        if ti["age_days"] is None:
            lines.append("token: 已缓存（时间未知，建议续期）")
        else:
            flag = "临近续期(>7天)" if ti["age_days"] >= 7 else "正常"
            lines.append("token: 已缓存 %.1f 天（%s）" % (ti["age_days"], flag))
    else:
        lines.append("token: 缺失（请先 --acquire 或在微信给 bot 发消息）")
    lines.append("入站游标: %s" % ("就绪" if ti["cursor"] else "空（首条消息后自动建立）"))
    lines.append("急停: %s" % ("已急停（AI 停发）" if os.path.exists(PAUSE_FILE) else "未急停"))
    lines.append("待办: %d 条 | 人工队列: %d 人" % (len(items), len(hq) if isinstance(hq, dict) else 0))
    lines.append("面板(8899): %s" % ("在线" if panel_up() else "不在线"))
    bu = magic_link.base_url()
    lines.append("直链地址: %s" % bu)
    return "\n".join(lines)


def build_todo():
    todo = _load_json(TODO_FILE, {}) or {}
    items = todo.get("items") or []
    if not items:
        hq = _load_json(HUMAN_Q, {}) or {}
        n = len(hq) if isinstance(hq, dict) else 0
        extra = "\n（人工队列 %d 人，督办扫描每 10 分钟一轮，稍后同步）" % n if n else ""
        return "待办清零，AI 均在正常处理。" + extra
    lines = ["【待接管清单】（更新于 %s）" % (todo.get("updated") or "-")]
    for i, it in enumerate(items[:10], 1):
        lines.append("%d. %s 已等%s" % (i, it.get("uid"), fmt_min(it.get("waited_min", 0))))
        lines.append("   原因: %s" % (it.get("reason") or "-"))
        lines.append("   原话: %s" % (it.get("user_msg") or "-"))
    if len(items) > 10:
        lines.append("…共 %d 条，发「详情 客户ID」看单条" % len(items))
    return "\n".join(lines)


def _event_files():
    days = []
    for off in (0, 1):
        days.append(datetime.date.today() - datetime.timedelta(days=off))
    out = []
    for d in days:
        fp = os.path.join(EV_DIR, "kefu_%s.jsonl" % d.strftime("%Y%m%d"))
        if os.path.isfile(fp):
            out.append(fp)
    return out


def build_alerts():
    rows = []
    for fp in _event_files():
        try:
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if r.get("level") in ALERT_LEVELS:
                        rows.append(r)
        except Exception as e:
            log("read events fail %s: %r" % (fp, e))
    if not rows:
        return "近两日无 L2/L3 告警。"
    rows = rows[-8:]
    lines = ["【近两日告警 L2/L3】"]
    for r in reversed(rows):
        msg = (r.get("last_msg") or "").replace("\n", " ")[:26]
        lines.append("%s %s 客户%s %s" % (
            (r.get("last_time") or "")[5:16], r.get("level"), r.get("uid"), msg))
    lines.append("发「详情 客户ID」看全貌；「直链」进面板处理")
    return "\n".join(lines)


def build_detail(uid):
    uid = str(uid or "").strip()
    if not uid:
        return "用法：详情 客户ID（如 详情 14289）"
    hq = _load_json(HUMAN_Q, {}) or {}
    e = hq.get(uid) if isinstance(hq, dict) else None
    todo = _load_json(TODO_FILE, {}) or {}
    tit = next((x for x in (todo.get("items") or []) if str(x.get("uid")) == uid), None)
    sil = (_load_json(AI_SILENCE, {}) or {}).get(uid) or {}
    rel = (_load_json(AI_RELEASE, {}) or {}).get(uid) or {}
    lines = ["【客户 %s 详情】" % uid]
    if e:
        lines.append("状态: 待接管（%s）" % (e.get("kind") or "转人工"))
        lines.append("开单: %s" % (e.get("at") or "-"))
        lines.append("原因: %s" % (e.get("reason") or "-"))
        lines.append("最后消息: %s" % (e.get("last_msg") or "-"))
        if e.get("media"):
            lines.append("图片: %s" % e.get("media"))
        if e.get("vision"):
            lines.append("图片识别: %s" % str(e.get("vision"))[:80])
        try:
            lines.append("已等: %s" % fmt_min((time.time() - float(e.get("ts", time.time()))) / 60))
        except Exception:
            pass
    elif tit:
        lines.append("状态: 待接管（督办清单）")
        lines.append("已等: %s" % fmt_min(tit.get("waited_min", 0)))
        lines.append("原因: %s" % (tit.get("reason") or "-"))
    else:
        lines.append("状态: 未开单（或已销账）")
    until = float(sil.get("until", 0) or 0)
    if until > time.time():
        lines.append("AI 静默窗: 至 %s（%s）" % (hm(until), sil.get("reason") or "让位真人"))
    else:
        lines.append("AI 静默窗: 无")
    if rel:
        lines.append("释放水位: id %s（%s）" % (rel.get("floor_id", "-"), rel.get("at") or "-"))
    evs = []
    for fp in _event_files():
        try:
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    if '"uid": "%s"' % uid not in line and '"uid":"%s"' % uid not in line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if str(r.get("uid")) == uid:
                        evs.append(r)
        except Exception:
            pass
    if evs:
        lines.append("最近事件:")
        for r in evs[-2:]:
            lines.append("  %s %s %s" % ((r.get("last_time") or "")[5:16],
                                          r.get("level"), (r.get("last_msg") or "")[:24]))
    lines.append("「接管 %s」亲自接手 |「销账 %s」标记解决" % (uid, uid))
    return "\n".join(lines)


def build_link():
    bu = magic_link.base_url()
    if bu.startswith("http://127.0.0.1") or bu.startswith("http://localhost"):
        return ("直链未配置外网地址（当前 %s，仅本机可达）。\n"
                "请在 config.json -> webhook.clawbot.magic_base_url 或环境变量 "
                "MAGIC_BASE_URL 配置面板外网地址后重试。" % bu)
    url = push_fmt.magic_short(panel_user()) if push_fmt else ""
    if not url:
        url = magic_link.link(panel_user(), evt="")
    if push_fmt:
        return push_fmt.link_block(url)
    return ("【值守台免密直链 · 手机端】30 分钟内有效，仅限一次，请勿转发：\n%s" % url)


# ------------------------- 写操作（Y/N 确认后执行） -------------------------


def build_refundable(arg=""):
    """可退换售后单查询（2026-10-24）

    数据来自 panel_aftersale_ai（复用 ai/aftersale 的政策与问题分类口径）。
    只读：不改投诉状态、不改订单、不退款。
    """
    try:
        import panel_aftersale_ai as AA
    except Exception as e:
        return "售后模块不可用：%s" % str(e)[:80]
    try:
        r = AA.query(arg or "", limit=12)
        return AA.format_query(r)
    except Exception as e:
        return "查询出错：%s" % str(e)[:100]



def build_aftersale(arg=""):
    """待处理售后整理（2026-10-28）：投诉管理里全部待处理订单的
    产品名+激活码，按老板定的纯格式输出（产品名一行、激活码每行一个）。
    只读，不改投诉状态、不改订单、不退款。
    """
    try:
        import panel_aftersale_ai as AA
    except Exception as e:
        return "售后模块不可用：%s" % str(e)[:80]
    try:
        return AA.digest_pending_codes()
    except Exception as e:
        return "整理出错：%s" % str(e)[:100]


def build_aftersale_sources(arg=""):
    """「售后」命令新版：按卡密货源渠道分批，返回 [(渠道标签, 正文), ...]。

    每条消息只含一个上家的卡密，前面带渠道标签；老板可直接转发给对应上家，
    不再自己按前缀/商品猜是谁家的。
    """
    try:
        import panel_aftersale_ai as AA
    except Exception as e:
        return [("售后模块不可用", "售后模块不可用：%s" % str(e)[:80])]
    try:
        parts = AA.digest_pending_sources()
    except Exception as e:
        return [("整理出错", "整理出错：%s" % str(e)[:100])]
    out = []
    for src, text in parts:
        out.append((src, "【售后 · %s】\n%s" % (src, text)))
    return out


def build_prep(arg=""):
    """取某单的备料文本（商品名 + 卡密/充值账号 + 单号 + 上家）。

    老板流程：先记录商品名与卡密，再**人工**复制发上家微信。
    这里只把内容整合好，不代替人发送。
    """
    try:
        import panel_aftersale_ai as AA
    except Exception as e:
        return "售后模块不可用：%s" % str(e)[:80]
    try:
        return AA.prep(arg or "")
    except Exception as e:
        return "生成失败：%s" % str(e)[:100]


def hist_archive(entry, by="clawbot", note=""):
    """与 kefu_panel/kefu_ai 的 hist_archive 语义一致：整条待办转入历史留档。"""
    if not entry:
        entry = {}
    rec = dict(entry)
    rec["uid"] = str(entry.get("uid", "") or "")
    rec["closed_at"] = now_str()
    rec["closed_ts"] = time.time()
    rec["closed_by"] = by
    try:
        rec["waited_min"] = int((time.time() - float(entry.get("ts", time.time()))) // 60)
    except Exception:
        rec["waited_min"] = 0
    rec["superseded"] = False
    if note:
        rec["note"] = note[:80]
    items = _load_json(HQ_HIST, [])
    if not isinstance(items, list):
        items = []
    items.insert(0, rec)
    _save_json(HQ_HIST, items[:HQ_HIST_MAX])


def mark_silence(uid, reason):
    """延长 AI 静默窗（与 kefu_ai.mark_transfer_silence 同语义）。"""
    d = _load_json(AI_SILENCE, {}) or {}
    if not isinstance(d, dict):
        d = {}
    now = time.time()
    d[str(uid)] = {"ts": now, "until": now + silence_sec(), "reason": (reason or "")[:60],
                   "at": now_str()}
    _save_json(AI_SILENCE, d)
    return now + silence_sec()


def clear_silence(uid):
    d = _load_json(AI_SILENCE, {}) or {}
    if isinstance(d, dict) and str(uid) in d:
        d.pop(str(uid), None)
        _save_json(AI_SILENCE, d)


def close_uid(uid, by="clawbot", note=""):
    """销账：与面板 /api/hq_close 一致（归档 + 解除静默，AI 恢复参与）。
    返回该 uid 原本是否在人工队列中。"""
    uid = str(uid or "").strip()
    q = _load_json(HUMAN_Q, {}) or {}
    e, in_q = None, False
    if isinstance(q, dict) and uid in q:
        e = q.pop(uid, None)
        in_q = e is not None
        if in_q:
            _save_json(HUMAN_Q, q)
    if not e:
        # 队列里没有（静默/督办来源）也留档，保证待办页不再显示
        e = {"uid": uid, "kind": "", "reason": "", "last_msg": "",
             "media": "", "at": now_str(), "ts": time.time()}
    e["uid"] = uid  # 兜底：老队列条目可能缺 uid 字段
    hist_archive(e, by=by, note=note)
    clear_silence(uid)
    return in_q


def op_takeover(uid):
    """接管：销账归档 + 延长 AI 静默窗（老板亲自处理期间 AI 不抢话）。"""
    uid = str(uid or "").strip()
    if not uid:
        return "用法：接管 客户ID"
    in_q = close_uid(uid, by="clawbot", note="微信接管")
    until = mark_silence(uid, "clawbot接管")
    msg = "已接管 %s：督办停止，待办已归档%s；AI 静默至 %s。" % (
        uid, "" if in_q else "（原本就不在队列）", hm(until))
    bu = magic_link.base_url()
    if not bu.startswith("http://127.0.0.1") and not bu.startswith("http://localhost"):
        url = push_fmt.magic_short(panel_user()) if push_fmt else ""
        if not url:
            url = magic_link.link(panel_user(), evt="")
        msg += "\n\n" + (push_fmt.link_block(url) if push_fmt else
                         "值守台直链(30分钟一次性)：\n%s" % url)
    else:
        msg += "\n（直链未配置外网地址，去面板请手动登录）"
    return msg


def op_close(uid):
    uid = str(uid or "").strip()
    if not uid:
        return "用法：销账 客户ID"
    in_q = close_uid(uid, by="clawbot", note="微信销账")
    return "已销账 %s：待办归档，AI 恢复参与%s。" % (
        uid, "" if in_q else "（原本就不在队列）")


def op_pause():
    try:
        open(PAUSE_FILE, "a").close()
        return "已急停：AI 停止发送（监听与审计继续）。发「恢复」解除。"
    except Exception as e:
        return "急停失败：%r" % (e,)


def op_resume():
    try:
        if os.path.exists(PAUSE_FILE):
            os.remove(PAUSE_FILE)
        return "已恢复：AI 恢复自动回复。"
    except Exception as e:
        return "恢复失败：%r" % (e,)


def confirm_prompt(op, arg):
    if op == "takeover":
        return ("【确认接管】客户 %s\n将执行：\n1. 待办销账并归档（停止督办）\n"
                "2. AI 静默窗延长 %d 分钟（不抢话）\n回复 Y 确认，N 取消（2分钟内有效）"
                % (arg, silence_sec() // 60))
    if op == "close":
        return ("【确认销账】客户 %s\n将执行：待办归档 + 解除 AI 静默（AI 恢复参与）\n"
                "回复 Y 确认，N 取消（2分钟内有效）" % arg)
    if op == "pause":
        return ("【确认急停】将全局停止 AI 发送（监听/审计继续）\n"
                "回复 Y 确认，N 取消（2分钟内有效）")
    if op == "resume":
        return ("【确认恢复】解除急停，AI 恢复自动回复\n"
                "回复 Y 确认，N 取消（2分钟内有效）")
    return "未知操作"


def execute_write(op, arg):
    if DRY:
        return "[干跑] 将执行 %s %s（未改任何文件）" % (op, arg)
    if op == "takeover":
        return op_takeover(arg)
    if op == "close":
        return op_close(arg)
    if op == "pause":
        return op_pause()
    if op == "resume":
        return op_resume()
    return "未知操作"


# ------------------------- 分发器 -------------------------

def dispatch(text):
    """处理一条命令文本，返回回复文本（可能为空串=不回复）。"""
    global _MSG_COUNT
    t = (text or "").strip()
    if not t:
        return ""
    low = t.lower()
    _MSG_COUNT += 1

    pend = pend_load()
    if low in CONFIRM_WORDS:
        if pend:
            op, arg = pend.get("op"), pend.get("arg", "")
            pend_clear()
            log("CONFIRM %s %s -> exec" % (op, arg))
            return execute_write(op, arg)
        return "没有待确认的操作。发「帮助」查看命令。"
    if low in CANCEL_WORDS:
        if pend:
            op, arg = pend.get("op"), pend.get("arg", "")
            pend_clear()
            log("CANCEL %s %s" % (op, arg))
            return "已取消 %s %s。" % (op, arg)
        return "没有待确认的操作。"

    cmd, arg = parse_cmd(t)
    if cmd is None:
        return "未识别的命令。发「帮助」查看可用命令。"
    if cmd in WRITE_OPS:
        if cmd in ("takeover", "close") and not arg:
            return "用法：%s 客户ID（如 %s 14289）" % (
                "接管" if cmd == "takeover" else "销账",
                "接管" if cmd == "takeover" else "销账")
        pend_set(cmd, arg)
        log("WRITE-ASK %s %s" % (cmd, arg))
        return confirm_prompt(cmd, arg)

    log("READ %s %s" % (cmd, arg))
    if cmd == "help":
        return build_help()
    if cmd == "status":
        return build_status()
    if cmd == "todo":
        return build_todo()
    if cmd == "alerts":
        return build_alerts()
    if cmd == "detail":
        return build_detail(arg)
    if cmd == "link":
        return build_link()
    if cmd == "aftersale":
        return build_aftersale(arg)
    if cmd == "refundable":
        return build_refundable(arg)
    if cmd == "prep":
        return build_prep(arg)
    return "未实现的命令。"


# ------------------------- 入站处理与长轮询 -------------------------

def reply(text):
    if not text:
        return True
    ok, code, detail = iw.do_send(text)
    if ok:
        return True
    log("reply FAIL code=%s detail=%s" % (code, str(detail)[:150]))
    if code == "TOKEN_EXPIRED":
        time.sleep(2)
        ok, code, detail = iw.do_send(text)
        if ok:
            return True
        log("reply retry FAIL code=%s detail=%s" % (code, str(detail)[:150]))
    return False


def handle_msg(m):
    global _MSG_COUNT
    uid = str(m.get("from_user_id") or "")
    text = extract_text(m)
    dump_msg(m)
    if not ensure_owner(uid):
        log("IGNORE non-owner msg from %s" % uid)
        return
    log("CMD from owner | %s" % (text[:100] or "<空文本>"))
    # 「售后」按货源渠道分批发送（2026-12-09）：一条消息只放一个上家的卡密，
    # 渠道标签在抬头，老板可直接转发。其余命令仍走原来的单条回复路径。
    cmd, arg = parse_cmd(t)
    if cmd == "aftersale":
        for _i, (_src, _text) in enumerate(build_aftersale_sources(arg)):
            if _i:
                time.sleep(1)      # 轻微间隔，避免 iLink 连发被限流
            reply(_text)
        return
    try:
        out = dispatch(text)
    except Exception as e:
        log("dispatch error: %r" % (e,))
        out = "命令执行出错：%r（已记日志）" % (e,)
    reply(out)


def poll_once():
    """长轮询一轮。返回处理的消息条数。"""
    global _LAST_POLL
    cache = {}
    try:
        cache = iw.load_cache() or {}
    except Exception as e:
        log("load_cache fail: %r" % (e,))
    cursor = cache.get("get_updates_buf", "")
    try:
        bearer = iw.get_token_from_settings()
    except Exception as e:
        log("credentials unavailable: %s" % str(e)[:150])
        time.sleep(60)
        return 0
    status, resp = iw.ilink_post(
        "/ilink/bot/getupdates",
        {"get_updates_buf": cursor, "base_info": {"channel_version": iw.CHANNEL_VERSION}},
        bearer,
    )
    _LAST_POLL = time.time()
    # ---- 看门狗心跳：每轮长轮询返回即刷新；僵死则停更，由 kefu_duty 巡检重启 ----
    try:
        _save_json(HEARTBEAT_FILE, {"ts": int(_LAST_POLL), "pid": os.getpid()})
    except Exception as _e:
        log("heartbeat write fail: %r" % (_e,))
    if "errcode" in resp:
        log("getupdates errcode %s %s" % (resp.get("errcode"), str(resp.get("errmsg"))[:80]))
        time.sleep(10)
        return 0
    if resp.get("get_updates_buf"):
        cache["get_updates_buf"] = resp["get_updates_buf"]
    msgs = resp.get("msgs") or []
    n = 0
    for m in msgs:
        if not isinstance(m, dict):
            continue
        ct = m.get("context_token")
        if ct:
            # 天然保活：收到任何消息即用消息里的 token 刷新缓存
            cache["context_token"] = ct
            if m.get("from_user_id"):
                cache["user_id"] = m["from_user_id"]
            cache["acquired_at"] = int(time.time())
            try:
                iw.save_cache(cache)
            except Exception as e:
                log("save_cache fail: %r" % (e,))
        n += 1
        try:
            handle_msg(m)
        except Exception as e:
            log("handle_msg error: %r" % (e,))
    return n


def main_loop():
    log("daemon start (pid=%d, base=%s)" % (os.getpid(), BASE))
    backoff = 5
    while True:
        try:
            poll_once()
            backoff = 5
            time.sleep(1)  # 长轮询本身已阻塞约 35 秒，此处仅作呼吸
        except KeyboardInterrupt:
            log("daemon stop (keyboard)")
            return
        except Exception as e:
            log("poll error: %r" % (e,))
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)


# ------------------------- 自检 / 干跑 -------------------------

def selftest():
    ok = True
    print("== kefu_clawbot_daemon selftest ==")
    print("BASE: %s" % BASE)
    script = os.path.join(CLAW_DIR, "wechat_clawbot_push_mcp.py")
    print("协议脚本: %s (%s)" % (script, "在位" if os.path.isfile(script) else "缺失"))
    if not os.path.isfile(script):
        ok = False
    try:
        bearer = iw.get_token_from_settings()
        print("凭证: 可读取（%s…）" % str(bearer).split(":", 1)[0][:8])
    except Exception as e:
        print("凭证: 不可用 — %s" % str(e)[:120])
        ok = False
    ti = token_info()
    print("token 缓存: %s" % ("有" if ti["has"] else "无（需先获取）"))
    print("入站游标: %s" % ("有" if ti["cursor"] else "无"))
    own = _load_json(OWNER_FILE, {}) or {}
    print("owner 白名单: %s" % (own.get("owner") or "未初始化（首条消息自动初始化）"))
    cfg = _load_json(CFG_FILE, {}) or {}
    ch = ((cfg.get("webhook") or {}).get("clawbot") or {})
    print("推送开关 webhook.clawbot.enabled: %s" % bool(ch.get("enabled")))
    print("直链地址: %s" % magic_link.base_url())
    print("面板账号: %s" % panel_user())
    print("面板(8899): %s" % ("在线" if panel_up() else "不在线"))
    print("急停标志: %s" % ("存在（AI 停发中）" if os.path.exists(PAUSE_FILE) else "无"))
    print("== %s ==" % ("PASS" if ok else "FAIL（见上）"))
    return 0 if ok else 1


def main():
    global DRY
    ap = argparse.ArgumentParser(description="值守台 ⇄ 微信 ClawBot 端到端直连守护进程")
    ap.add_argument("--once", action="store_true", help="只轮询一轮后退出")
    ap.add_argument("--selftest", action="store_true", help="自检（不联网）")
    ap.add_argument("--cmd", default="", help="本地干跑一条命令（不发送微信）")
    ap.add_argument("--live", action="store_true", help="配合 --cmd：真实执行写操作")
    args = ap.parse_args()

    if args.selftest:
        sys.exit(selftest())
    if args.cmd:
        DRY = not args.live
        out = dispatch(args.cmd)
        print("---- 回复文本 ----")
        print(out or "<空>")
        print("---- 结束（DRY=%s）----" % DRY)
        sys.exit(0)
    if args.once:
        n = poll_once()
        log("once done: %d msg(s)" % n)
        sys.exit(0)
    main_loop()


if __name__ == "__main__":
    main()
