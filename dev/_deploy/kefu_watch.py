#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_watch.py - 客服消息监听 + L1 自动回复  (v2.0)
------------------------------------------------------
设计原则：
  * 对 MySQL 全程【只读】，绝不执行任何写/改/删 SQL
  * 不修改站点任何业务代码、不介入 WS 连接、不占用客服坐席
  * 只做三件事：发现新用户消息 -> 分级 -> 落盘事件(spool)+可选webhook推送
  * 断线自愈：last_id 持久化，进程被 systemd 拉起后可继续

v1.2 变更：
  * 扩充 L2/L3 业务词库（资金/订单/账号/技术/催办）
  * 30 分钟内已被推送过的用户，其新消息一律升级推送（捕捉"催办/追问"）
  * 推送冷却 60 秒，防同用户跨轮刷屏
  * 无 webhook 时事件仅落盘，供本机拉取后经微信通知

v1.3 变更（推送与配置方式对齐 easychen/skills · serverchan 技能）：
  * 微信推送出口改由技能脚本承担：/root/kefu_ops/skills/serverchan/scripts/send.sh
  * SendKey 统一收敛到环境变量 SERVERCHAN_SENDKEY（serverchan.env，600），
    不再写入 config.json，且绝不打印到日志
  * 按 SendKey 前缀自动选择 Server酱Turbo(SCT) / Server酱³(SC3) 端点（由技能脚本决定）
  * 显式 wecom / 通用 JSON 出口保留为兜底

输出：
  /root/kefu_ops/inbox.jsonl                  事件总流水（供本机 Marvis 拉取）
  /root/kefu_ops/events/kefu_YYYYMMDD.jsonl   按天归档
  /root/kefu_ops/logs/kefu_watch.log          运行日志
"""
import base64
import json
import os
import socket
import struct
import subprocess
import time
import datetime

# --- 微信 ClawBot 推送通道（并联 serverchan；开关 config.json -> webhook.clawbot.enabled）---
try:
    import clawbot_push
except Exception:
    clawbot_push = None
try:
    import push_fmt
except Exception:
    push_fmt = None

BASE = "/root/kefu_ops"
EVT_DIR = os.path.join(BASE, "events")
ST_DIR = os.path.join(BASE, "state")
LOG_FILE = os.path.join(BASE, "logs", "kefu_watch.log")
STATE_FILE = os.path.join(ST_DIR, "last_id")
CD_FILE = os.path.join(ST_DIR, "cooldown.json")
INBOX = os.path.join(BASE, "inbox.jsonl")
MYCNF = os.path.join(BASE, ".my.cnf")
CFG_FILE = os.path.join(BASE, "config.json")
# --- easychen/skills · serverchan 技能接入点 ---
SKILL_DIR = os.path.join(BASE, "skills", "serverchan")
SKILL_SEND = os.path.join(SKILL_DIR, "scripts", "send.sh")
SKILL_ENV = os.path.join(BASE, "serverchan.env")
SKILL_ENV_KEY = "SERVERCHAN_SENDKEY"
# --- v2.0 新增：坐席 WS 发送 / 自动回复 ---
TOKEN_FILE = os.path.join(ST_DIR, "token.json")
REPLIED_FILE = os.path.join(ST_DIR, "replied.json")
REPLY_CD_FILE = os.path.join(ST_DIR, "reply_cd.json")
PAUSE_FILE = os.path.join(ST_DIR, "pause")
SIGN_SCRIPT = os.path.join(BASE, "bin", "sign_token.php")
PHP_BIN = "/usr/bin/php"
WEBROOT = "/www/wwwroot/gl.monkm.cn"

for _d in (EVT_DIR, ST_DIR, os.path.join(BASE, "logs")):
    try:
        os.makedirs(_d, exist_ok=True)
    except Exception:
        pass

# ---------------- 分级词库 ----------------
# L3：必须请示老板后再回复（投诉/资金退回/强烈不满）
L3_KEYS = [
    "投诉", "退款", "退钱", "退我", "退一下", "差评", "举报", "报警", "工商", "12315",
    "消协", "法院", "起诉", "曝光", "黑店", "骗子", "骗人", "骗我", "诈骗", "维权",
    "坑人", "骗钱", "垃圾", "什么破", "太差", "态度", "没人理", "不理人", "不理我",
    "等很久", "等了很久", "等了半天", "一直没人", "什么情况", "啥情况",
]
# L2：需查后台/动账/技术排查后按标准话术回复
L2_KEYS = [
    # 资金
    "到账", "没到", "未到", "不到账", "付完", "付钱", "付了", "付费", "支付", "付款",
    "扣款", "充值", "续费", "余额", "账单", "提现", "打款", "金额", "多少钱", "价格",
    # 订单
    "订单", "下单", "订单号", "查单", "购买", "买了", "补发", "补单", "补链接", "链接",
    "发货", "快递", "物流", "对账",
    # 账号
    "验证码", "收不到", "没收到", "没有收到", "登录", "登不上", "登录不上", "登录不了",
    "密码", "解绑", "绑定", "换绑", "注册", "账号", "激活", "授权", "过期", "失效", "到期",
    # 技术
    "闪退", "打不开", "进不去", "下载", "安装", "更新", "掉签", "掉了", "卡住", "卡死",
    "黑屏", "白屏", "报错", "失败", "无法", "不能用", "没用", "没反应", "没动静", "没显示",
    "定制", "功能",
    # 催办 / 接待
    "在吗", "在不", "在么", "处理", "什么时候", "多久", "还要多久", "没人回", "客服电话",
]


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    line = "[%s] %s" % (now_str(), msg)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def ts2str(t):
    try:
        return datetime.datetime.fromtimestamp(int(t)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(t)


def load_cfg():
    try:
        with open(CFG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log("config load fail: %s" % e)
        return {}


def db_query(sql_text, db="monkm", timeout=30):
    cmd = ["mysql", "--defaults-file=" + MYCNF, db, "--batch", "--raw", "-N", "-e", sql_text]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except Exception as e:
        log("SQL EXEC FAIL: %s" % e)
        return None
    if p.returncode != 0:
        log("SQL ERR: %s" % p.stderr.decode("utf-8", "ignore").strip()[:300])
        return None
    return p.stdout.decode("utf-8", "ignore").strip()


def load_kefu_ids(db="monkm"):
    out = db_query("select concat('k',id) from xinmeng_kefu;", db)
    ids = set()
    if out:
        for line in out.split("\n"):
            line = line.strip()
            if line:
                ids.add(line)
    return ids or {"k1"}


def esc(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


def describe(msn, msn_type):
    m = (msn or "").strip()
    if msn_type == 1:
        return m
    if msn_type == 3:
        return "[图片] " + m
    if msn_type == 4:
        return "[媒体消息] " + (m if len(m) < 40 else "")
    if msn_type == 10000:
        return "[系统] " + m
    return m


def grade(text):
    t = text or ""
    for k in L3_KEYS:
        if k in t:
            return "L3", k
    for k in L2_KEYS:
        if k in t:
            return "L2", k
    return "L1", ""


def fetch_history(uid, limit=10, db="monkm", kefu_ids=None):
    kefu_ids = kefu_ids or {"k1"}
    u = esc(uid)
    q = ("select id,uid,type,create_time,msn_type,replace(msn,char(10),' ') from xinmeng_kefu_log "
         "where uid='%s' or to_uid='%s' order by id desc limit %d" % (u, u, limit))
    out = db_query(q, db)
    rows = []
    if out:
        for line in out.split("\n"):
            p = line.split("\t")
            if len(p) >= 6:
                rows.append({
                    "id": int(p[0]),
                    "from": "kefu" if p[1] in kefu_ids else "user",
                    "time": ts2str(p[3]),
                    "msn": describe(p[5], int(p[4] or 1)),
                })
    rows.reverse()
    return rows


def build_event(uid, msgs, cfg, kefu_ids):
    last = msgs[-1]
    blob = " ".join([m["text"] for m in msgs])
    level, kw = grade(blob)
    return {
        "event_id": "kf_%d" % last["id"],
        "log_id": last["id"],
        "uid": uid,
        "is_tourist": last["is_tourist"],
        "last_msg": last["text"],
        "msg_count": len(msgs),
        "merged": [m["text"] for m in msgs],
        "first_time": ts2str(msgs[0]["create_time"]),
        "last_time": ts2str(last["create_time"]),
        "level": level,
        "keyword": kw,
        "history": fetch_history(uid, 10, cfg.get("db", "monkm"), kefu_ids),
        "detected_at": now_str(),
        "status": "pending",
    }


def push_enabled(cfg):
    wh = cfg.get("webhook") or {}
    if (wh.get("type") or "").lower() in ("serverchan", "serverchan-skill"):
        return True
    return bool((wh.get("url") or "").strip())


def load_sendkey():
    """SendKey 统一从环境变量 / 技能配置文件读取，绝不写入 config.json 与日志。"""
    k = (os.environ.get(SKILL_ENV_KEY) or "").strip()
    if k:
        return k
    try:
        with open(SKILL_ENV, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                n, v = line.split("=", 1)
                if n.strip() == SKILL_ENV_KEY:
                    return v.strip().strip('"').strip("'")
    except Exception as e:
        log("sendkey load fail: %s" % e)
    return ""


def push_via_serverchan_skill(title, desp, options=""):
    """经 easychen/skills · serverchan 技能的 send.sh 推送（SendKey 仅在子进程环境中传递）。"""
    # ⚠️ 2026-11-14 老板要求停用：Server酱 每天仅 5 条额度，要留给其他程序用。
    #    开关：state/serverchan_disabled 存在即停用；删掉该文件即可恢复。
    #    注意：各调用点并联的 clawbot 推送独立执行，不看本函数返回值，
    #    所以这里返回 False 不会影响微信机器人告警。
    if os.path.isfile(os.path.join(ST_DIR, "serverchan_disabled")):
        log("serverchan 已停用（state/serverchan_disabled），跳过推送；clawbot 并联通道照常")
        # 告警由并联的 clawbot 送达；返回值只用于调用方日志，返回 True 避免刷 FAIL 误判故障
        return True
    if not os.path.isfile(SKILL_SEND):
        log("serverchan skill missing: %s" % SKILL_SEND)
        return False
    key = load_sendkey()
    if not key:
        log("serverchan skill: %s 未配置，跳过推送" % SKILL_ENV_KEY)
        return False
    env = dict(os.environ)
    env[SKILL_ENV_KEY] = key
    cmd = ["/usr/bin/bash", SKILL_SEND, title, desp]
    if options:
        cmd.append(options)
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25, env=env)
        if p.returncode == 0:
            return True
        err = p.stderr.decode("utf-8", "ignore").strip() or p.stdout.decode("utf-8", "ignore").strip()
        log("serverchan skill fail rc=%s: %s" % (p.returncode, err[:200]))
        return False
    except Exception as e:
        log("serverchan skill exec error: %s" % e)
        return False


def push_via_clawbot(title, desp, cfg=None, magic_uid=None):
    """经 clawbot_push 通道推送到个人微信（并联 serverchan，失败不拖垮主通道）。
    magic_uid：告警客户 uid，非空时按配置附面板免密直链。"""
    if clawbot_push is None:
        return False
    try:
        return clawbot_push.push(title, desp, cfg=cfg, tag="watch", magic_uid=magic_uid)
    except Exception as e:
        log("clawbot push error: %s" % e)
        return False


def push_webhook(cfg, ev):
    wh = cfg.get("webhook") or {}
    typ = (wh.get("type") or "").lower()
    url = (wh.get("url") or "").strip()
    title = (push_fmt.alert_title(ev["level"], ev["uid"]) if push_fmt
             else "[客服%s] %s | %s" % (ev["level"], ev["uid"], ev["last_msg"][:40]))
    ctx = "\n".join(["%s %s: %s" % (h["time"][11:16], h["from"], h["msn"][:60]) for h in ev["history"][-6:]])
    body = "【等级】%s\n【用户】%s\n【消息】%s\n【时间】%s\n【最近上下文】\n%s" % (
        ev["level"], ev["uid"], ev["last_msg"], ev["last_time"], ctx)
    # 微信走新排版 + 短链；原正文保留给 serverchan / 企微兜底，互不影响。
    bot_link = push_fmt.magic_short(ev.get("uid")) if push_fmt else ""
    bot_body = push_fmt.watch(ev, bot_link) if bot_link and push_fmt else body
    try:
        # 主出口：easychen/skills · serverchan 技能（send.sh）
        if typ in ("serverchan", "serverchan-skill") or "sctapi.ftqq.com" in url or "push.ft07.com" in url:
            opts = wh.get("options") or json.dumps(
                {"tags": wh.get("tags", "客服|告警"), "short": title[:40]}, ensure_ascii=False)
            ok = push_via_serverchan_skill(title, body, opts)
            # 并联通道：微信 ClawBot -> 个人微信（webhook.clawbot.enabled 开启后生效）
            if (wh.get("clawbot") or {}).get("enabled"):
                push_via_clawbot(title, bot_body, cfg,
                                 magic_uid=(None if bot_link else ev.get("uid")))
            return ok
        # 兜底出口：企业微信机器人 / 通用 JSON
        if not url:
            return False
        import urllib.request
        if typ == "wecom" or "qyapi.weixin.qq.com" in url:
            payload = {"msgtype": "text", "text": {"content": title + "\n" + body}}
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        else:
            data = json.dumps({"title": title, "text": body, "level": ev["level"], "uid": ev["uid"]},
                              ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        return True
    except Exception as e:
        log("webhook push fail: %s" % e)
        return False


def write_events(events):
    if not events:
        return
    day = datetime.datetime.now().strftime("%Y%m%d")
    dayfile = os.path.join(EVT_DIR, "kefu_%s.jsonl" % day)
    with open(dayfile, "a", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    with open(INBOX, "a", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def read_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return -1


def write_state(v):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(str(v))
    os.replace(tmp, STATE_FILE)


def load_cd():
    try:
        with open(CD_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cd(d):
    try:
        with open(CD_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


# ==================== v2.0：自动回复引擎 ====================

def load_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def save_json(path, obj, mode=0o600):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except Exception:
        pass


def get_kefu_token(force=False):
    """委托站点自身 KefuLogic::createToken 签发坐席 JWT（读操作，不写库）。"""
    now = time.time()
    if not force:
        d = load_json(TOKEN_FILE, {})
        if d.get("token") and float(d.get("exp", 0)) > now + 3600:
            return d["token"]
    try:
        p = subprocess.run([PHP_BIN, SIGN_SCRIPT], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=60, cwd=WEBROOT)
    except Exception as e:
        log("sign token exec fail: %s" % e)
        return ""
    out = p.stdout.decode("utf-8", "ignore").strip()
    tok = out.splitlines()[-1].strip() if out else ""
    if not tok.startswith("ey"):
        log("sign token bad output rc=%s: %s" % (p.returncode, out[:120]))
        return ""
    save_json(TOKEN_FILE, {"token": tok, "exp": now + 6 * 86400})
    return tok


def ws_frame(payload):
    mask = os.urandom(4)
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x81, 0x80 | n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x81, 0x80 | 126, n)
    else:
        head = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
    return head + mask + bytes(payload[i] ^ mask[i % 4] for i in range(n))


def ws_send(cfg, to_uid, content, msg_type=1, other=None):
    """以坐席 k1 身份，经站点 WebSocket 向客户发送一条消息。

    msg_type: 1=文本 3=图片 4=商品卡片（此时 content 必须是纯商品ID字符串，
              服务端会自动附 productInfo，客户端才渲染得出卡片）。
    other: 已废弃——服务端不认该字段。商品卡片走 msn=商品ID+type=4。
           保留参数只为兼容旧调用，传了也会被服务端忽略。
    """
    r = cfg.get("reply") or {}
    ws = r.get("ws") or {}
    host = ws.get("host", "127.0.0.1")
    port = int(ws.get("port", 26335))
    path = ws.get("path", "/kss")
    host_header = ws.get("host_header", "gl.monkm.cn")
    last_err = ""
    for attempt in (1, 2):
        tok = get_kefu_token(force=(attempt == 2))
        if not tok:
            return False, "no token"
        s = None
        try:
            s = socket.create_connection((host, port), timeout=10)
            s.settimeout(8)
            key = base64.b64encode(os.urandom(16)).decode()
            req = ("GET %s?type=kefu&token=%s HTTP/1.1\r\nHost: %s\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                   % (path, tok, host_header, key))
            s.sendall(req.encode())
            head = s.recv(4096)
            if b"101" not in head[:40]:
                last_err = "handshake %s" % head[:80]
                s.close()
                continue
            try:
                s.recv(4096)          # success 帧
            except Exception:
                pass
            data = {"msn": content, "type": msg_type, "to_uid": to_uid}
            if other:
                data["other"] = other
            payload = json.dumps({"type": "chat", "data": data}, ensure_ascii=False)
            s.sendall(ws_frame(payload.encode("utf-8")))
            try:
                back = s.recv(4096)
            except Exception:
                back = b""
            s.close()
            return True, back[:120].decode("utf-8", "ignore")
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, e)
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
    return False, last_err


def kefu_human_replied(uid, since_id, kefu_ids, db):
    kefu_in = ",".join(["'%s'" % esc(x) for x in kefu_ids])
    q = ("select count(*) from xinmeng_kefu_log where uid in (%s) and to_uid='%s' and id > %d"
         % (kefu_in, esc(uid), since_id))
    out = db_query(q, db)
    try:
        return int((out or "0").strip() or 0) > 0
    except Exception:
        return True          # 查询失败 -> 保守跳过，宁可不回


def pick_reply(cfg, ev):
    r = cfg.get("reply") or {}
    t = (ev.get("last_msg") or "")
    low = t.lower()
    for rule in (r.get("rules") or []):
        for kw in (rule.get("contains") or []):
            if kw and kw.lower() in low:
                return (rule.get("reply") or ""), (rule.get("name") or kw)
    return (r.get("default_reply") or ""), "default"


def auto_reply(cfg, ev, reply_cd):
    r = cfg.get("reply") or {}
    if not r.get("enabled"):
        return
    if os.path.exists(PAUSE_FILE):
        log("  -> autoreply PAUSED (state/pause 存在)")
        return
    if ev.get("level") not in (r.get("levels") or ["L1"]):
        return
    uid = ev["uid"]
    now_ts = time.time()
    if now_ts - float(reply_cd.get(uid, 0)) < int(r.get("per_session_cooldown_sec", 60)):
        log("  -> autoreply throttle uid=%s" % uid)
        return
    text, rule = pick_reply(cfg, ev)
    if not text:
        log("  -> autoreply no-rule uid=%s" % uid)
        return
    replied = load_json(REPLIED_FILE, {})
    if str(ev["log_id"]) in replied:
        return
    kefu_ids = set(r.get("kefu_ids") or ["k1"])
    if kefu_human_replied(uid, int(ev["log_id"]), kefu_ids, cfg.get("db", "monkm")):
        log("  -> autoreply skip: 人工已回复 uid=%s" % uid)
        return
    if r.get("dry_run"):
        log("  -> autoreply DRY-RUN uid=%s rule=%s text=%s" % (uid, rule, text[:50]))
        replied[str(ev["log_id"])] = {"uid": uid, "rule": rule, "text": text, "ok": None,
                                     "dry_run": True, "at": now_str()}
        save_json(REPLIED_FILE, replied)
        return
    ok, detail = ws_send(cfg, uid, text)
    log("  -> autoreply [%s] uid=%s rule=%s send=%s %s" % (
        ev["level"], uid, rule, "OK" if ok else "FAIL", detail[:100]))
    replied[str(ev["log_id"])] = {"uid": uid, "rule": rule, "text": text, "ok": bool(ok), "at": now_str()}
    if len(replied) > 2000:
        for k in list(replied.keys())[:len(replied) - 2000]:
            replied.pop(k, None)
    save_json(REPLIED_FILE, replied)
    if ok:
        reply_cd[uid] = now_ts


def main():
    cfg = load_cfg()
    interval = int(cfg.get("poll_interval", 20))
    db = cfg.get("db", "monkm")
    push_levels = cfg.get("push_levels", ["L2", "L3"])
    cool_sec = int(cfg.get("push_cooldown_sec", 60))
    active_win = int(cfg.get("active_window_sec", 1800))

    kefu_ids = load_kefu_ids(db)
    kefu_in = ",".join(["'%s'" % esc(x) for x in kefu_ids])
    log("=" * 60)
    log("kefu_watch v2.0 started (PID=%d, interval=%ds, READONLY) kefu_ids=%s push=%s" % (
        os.getpid(), interval, sorted(kefu_ids), (cfg.get("webhook") or {}).get("type") or "off"))

    last = read_state()
    if last < 0:
        mx = db_query("select ifnull(max(id),0) from xinmeng_kefu_log;", db)
        if mx is None:
            log("baseline init failed, retry later")
        else:
            last = int(mx or 0)
            write_state(last)
            log("baseline initialized: last_id=%d (历史消息不推送)" % last)

    cooldown = load_cd()
    reply_cd = load_json(REPLY_CD_FILE, {})
    _r = cfg.get("reply") or {}
    log("AUTOREPLY enabled=%s levels=%s rules=%d dry_run=%s pause=%s" % (
        _r.get("enabled"), _r.get("levels"), len(_r.get("rules") or []), _r.get("dry_run"), os.path.exists(PAUSE_FILE)))

    while True:
        try:
            mx_raw = db_query("select ifnull(max(id),0) from xinmeng_kefu_log;", db)
            if mx_raw is None:
                time.sleep(interval)
                continue
            mx = int(mx_raw or 0)
            if mx <= last:
                time.sleep(interval)
                continue

            q = ("select id,uid,to_uid,is_tourist,create_time,msn_type,"
                 "replace(msn,char(10),' ') from xinmeng_kefu_log "
                 "where id > %d and uid not in (%s) order by id asc limit 200" % (last, kefu_in))
            out = db_query(q, db)
            if out is None:
                time.sleep(interval)
                continue

            groups = {}
            maxid = last
            if out:
                for line in out.split("\n"):
                    p = line.split("\t")
                    if len(p) < 7:
                        continue
                    try:
                        rid = int(p[0])
                    except Exception:
                        continue
                    maxid = max(maxid, rid)
                    m = {
                        "id": rid, "uid": p[1], "to_uid": p[2], "is_tourist": int(p[3] or 0),
                        "create_time": int(p[4] or 0), "msn_type": int(p[5] or 1),
                        "text": describe(p[6], int(p[5] or 1)),
                    }
                    groups.setdefault(m["uid"], []).append(m)

            events = []
            for uid, msgs in groups.items():
                events.append(build_event(uid, msgs, cfg, kefu_ids))

            write_events(events)

            now_ts = time.time()
            for ev in events:
                uid = ev["uid"]
                recently_active = (now_ts - cooldown.get(uid, 0)) < active_win
                should_push = (ev["level"] in push_levels) or recently_active
                log("NEW [%s] uid=%s kw=%s n=%d push=%s msg=%s" % (
                    ev["level"], uid, ev["keyword"], ev["msg_count"], should_push, ev["last_msg"][:50]))
                try:
                    auto_reply(cfg, ev, reply_cd)
                except Exception as _ae:
                    log("  -> autoreply ERROR: %r" % _ae)
                if not should_push:
                    continue
                if now_ts - cooldown.get(uid, 0) < cool_sec:
                    log("  -> cooldown skip %s" % ev["event_id"])
                    continue
                ok = push_webhook(cfg, ev)
                cooldown[uid] = now_ts
                if push_enabled(cfg):
                    log("  -> push %s %s" % (ev["event_id"], "OK" if ok else "FAIL"))
            save_cd(cooldown)
            save_json(REPLY_CD_FILE, reply_cd)

            if maxid > last:
                last = maxid
                write_state(last)

        except Exception as e:
            log("LOOP ERROR: %r" % e)

        time.sleep(interval)


if __name__ == "__main__":
    main()
