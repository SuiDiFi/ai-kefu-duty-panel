#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_ai.py — 外挂式 AI 售后坐席  (v1.0, shadow-first)
--------------------------------------------------------------
在 kefu_watch.py 既有的「只读监听 + 坐席 WS 发送」通道之上，替换关键词应答机为
LLM + 只读工具调用（订单/卡密/余额/充值/商品），并按用户强隔离。

安全与纪律：
  * MySQL 全程只读，绝不写库；不修改站点任何业务代码。
  * 会话身份由引擎解析并注入工具，LLM 无法指定查询哪个用户。
  * 分级闸门：命中投诉/退款/账号安全 -> 直接转人工，不消耗 token。
  * 售后分析卡：命中闸门的消息先过 ai/aftersale.py —— 自助类旁路闸门由 AI 直接解决，
    决策类带分析卡转人工（待办即决策包）；自动档（aftersale_tier=auto）且替代品
    四项护栏全过时，AI 直接执行换货（push_goods）避免退款。任何异常降级回原流程。
  * 影子模式（mode=shadow）默认开启：AI 只生成不发送，结果推送供人工比对。
  * 全局急停：state/pause 存在即停发。
  * 审计：ai/audit/ai_YYYYMMDD.jsonl 全量留痕。

用法：
  python3 kefu_ai.py                 常驻监听（systemd）
  python3 kefu_ai.py --once          跑一轮后退出
  python3 kefu_ai.py --test UID TEXT 模拟某个会话，打印 AI 决策（不发送）
  python3 kefu_ai.py --check         自检（配置/依赖/DB/当日统计）
"""
import argparse
import base64
import json
import os
import posixpath
import re
import sys
import time
import datetime
import urllib.request as _ureq

sys.path.insert(0, "/root/kefu_ops")
import kefu_watch as kw                      # noqa: E402  复用 WS 发送 / 推送 / DB
from ai import engine                        # noqa: E402
from ai import aftersale, datatools          # noqa: E402  售后分析卡 / 工具分发（自动换货）
from ai.deepseek import DeepSeek             # noqa: E402
try:
    import hq_mask as _hq_mask
except Exception:
    _hq_mask = None

AI_DIR = os.path.join(kw.BASE, "ai")
AI_CFG = os.path.join(AI_DIR, "config.json")
AI_LOG = os.path.join(kw.BASE, "logs", "kefu_ai.log")
AUDIT_DIR = os.path.join(AI_DIR, "audit")
AI_LAST = os.path.join(kw.ST_DIR, "ai_last_id")
AI_SENT = os.path.join(kw.ST_DIR, "ai_sent_ids.json")
AI_CD = os.path.join(kw.ST_DIR, "ai_cd.json")
AI_REPLIED = os.path.join(kw.ST_DIR, "ai_replied.json")
AI_TRANSFER = os.path.join(kw.ST_DIR, "ai_transfer.json")
AI_RELEASE = os.path.join(kw.ST_DIR, "ai_release.json")
# AI 自动接管标记（持久化）：转人工后真人久久没接手 / 真人接手后一直没再说话，
# AI 接管回话时登记在这里，面板待办显示「AI 已接管」，真人一回复即清除。
AI_AUTO = os.path.join(kw.ST_DIR, "ai_auto.json")
# 人工接管队列（持久化）：转人工 / 待确认工单后一直挂着，直到真人回复或人工关闭，
# 不随静默窗、不随督办扫描窗过期消失 —— 修掉"客户被空转安抚耗着"的老问题
HUMAN_Q = os.path.join(kw.ST_DIR, "human_queue.json")
QUEUE_OWNER_ROLE = "客服售后"
QUEUE_FIRST_DUE_SEC = 10 * 60
QUEUE_ESCALATE_SEC = 30 * 60


def _queue_ts_str(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))


def _hq_save(d):
    """Persist human queue with sensitive fields masked, preserving media/card structure."""
    try:
        if _hq_mask is not None:
            d = _hq_mask.sanitize_queue(d)
    except Exception:
        pass
    kw.save_json(HUMAN_Q, d)

os.makedirs(AUDIT_DIR, exist_ok=True)
# aftersale 的自助解决状态文件与各 state/*.json 同目录（默认写死 /root/kefu_ops/state，
# 这里按实际部署路径兜底，换机不丢）
os.environ.setdefault("KEFU_ST_DIR", kw.ST_DIR)


# ---------------- 视觉模型（客户图片识别） ----------------
# DeepSeek 是纯文本模型，读不了客户发来的图片。这里把图片交给视觉模型转成文字，
# 再回灌给文本引擎正常应答；识别失败（未配置 / 读不到图 / 调用报错）一律返回 None，
# 下方走原有的人工兜底文案，不影响现有逻辑。
#
# 关键点：客户图片不需要走微信 media_get 下载 —— 商城已把它落到站点目录，
# xinmeng_kefu_log.msn 存的就是相对路径 /uploads/kefu/user/<uid>/<date>/<hash>.png，
# 直接从磁盘读即可（与面板 /api/media 同源同一份文件）。

# 与面板 _media 保持一致：图片实体在商城站点 public 目录下
MEDIA_ROOT = "/www/wwwroot/gl.monkm.cn/public"
_MIME_BY_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}
VISION_KEY_FILE = os.path.join(kw.BASE, "ai", "vision.key")
VISION_PROMPT = ("请用简洁中文描述这张图片里与售后相关的内容：订单号、软件/设备名称、"
                 "报错文字、金额、截图所属页面等。看不清或不确定的地方要说“不确定”，"
                 "不要编造。若图片与售后无关，直接说明。")


def _load_media_bytes(rel):
    """按相对路径从站点目录读图片，返回 (bytes, mime)；读不到/不合法返回 (None, "")。
    带路径穿越防护：必须落在 MEDIA_ROOT 内，且扩展名在白名单里。"""
    rel = (rel or "").strip()
    if not rel.startswith("/uploads/"):
        return None, ""
    clean = posixpath.normpath(rel)
    if ".." in clean or not clean.startswith("/uploads/"):
        return None, ""
    full = os.path.realpath(MEDIA_ROOT + clean)
    base = os.path.realpath(MEDIA_ROOT)
    if not (full == base or full.startswith(base + os.sep)):
        return None, ""
    if not os.path.isfile(full):
        return None, ""
    mime = _MIME_BY_EXT.get(os.path.splitext(full)[1].lower())
    if not mime:
        return None, ""
    try:
        with open(full, "rb") as f:
            return f.read(), mime
    except Exception as e:
        log("vision: 读图失败 %s %r" % (rel[:80], e))
        return None, ""


def _vision_key(vc):
    """优先用 config.json 的 vision.api_key；否则读 ai/vision.key（与 deepseek.key 同套路）。"""
    k = (vc.get("api_key") or "").strip()
    if k:
        return k
    try:
        if os.path.exists(VISION_KEY_FILE):
            return (open(VISION_KEY_FILE, encoding="utf-8").read() or "").strip()
    except Exception:
        pass
    return ""


def vision_describe(media_ref, acfg):
    """把客户图片转成文字描述。未配置/失败返回 None。兼容任何 OpenAI 格式的多模态端点。"""
    vc = (acfg or {}).get("vision") or {}
    if vc.get("enabled") is False:
        return None
    key = _vision_key(vc)
    if not key or not media_ref:
        return None
    try:
        data, mime = _load_media_bytes(media_ref)
        if not data:
            log("vision: 取不到图片 %s" % str(media_ref)[:80])
            return None
        max_bytes = int(vc.get("max_bytes") or 8000000)
        if len(data) > max_bytes:
            log("vision: 图片过大 %d bytes，跳过" % len(data))
            return None
        b64 = base64.b64encode(data).decode("ascii")
        url = (vc.get("base_url") or "https://open.bigmodel.cn/api/paas/v4").rstrip("/") \
            + "/chat/completions"
        body = {"model": vc.get("model") or "glm-4v-flash",
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": vc.get("prompt") or VISION_PROMPT},
                    {"type": "image_url",
                     "image_url": {"url": "data:%s;base64,%s" % (mime, b64)}}]}],
                "max_tokens": int(vc.get("max_tokens") or 300)}
        # 免费档容易被限流：失败自动重试一次，仍失败才交回人工兜底
        obj = None
        for attempt in range(int(vc.get("retries") or 1) + 1):
            try:
                req = _ureq.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                    headers={"Content-Type": "application/json",
                                             "Authorization": "Bearer " + key})
                raw = _ureq.urlopen(req, timeout=int(vc.get("timeout") or 45)).read()
                obj = json.loads(raw)
                break
            except Exception as e:
                if attempt == int(vc.get("retries") or 1):
                    raise
                log("vision: 第 %d 次调用失败（%r），重试" % (attempt + 1, e))
                time.sleep(2)
        if not isinstance(obj, dict):
            return None
        if obj.get("error"):
            log("vision: 接口报错 %s" % str(obj["error"])[:160])
            return None
        txt = (obj.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        # 思考型模型会把推理过程一起吐出来，只保留结论
        txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S)
        txt = re.sub(r"</?answer>", "", txt).strip()
        return txt or None
    except Exception as e:
        log("vision_describe failed: %r" % e)
        return None


def log(msg):
    line = "[%s] %s" % (kw.now_str(), msg)
    try:
        with open(AI_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def load_ai_cfg():
    try:
        with open(AI_CFG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log("ai config load fail: %s" % e)
        return {}


def audit(rec):
    day = datetime.datetime.now().strftime("%Y%m%d")
    rec["at"] = kw.now_str()
    try:
        with open(os.path.join(AUDIT_DIR, "ai_%s.jsonl" % day), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---------------- 会话身份 ----------------

def resolve_session(uid, is_tourist, msg_type=1):
    s = {"uid": str(uid), "is_tourist": int(is_tourist or 0), "mid": None,
         "nickname": "", "msg_type": int(msg_type or 1)}
    if re.match(r"^\d+$", str(uid)):
        try:
            mid = int(uid)
            row = kw.db_query("select id,nickname from xinmeng_member where id=%d limit 1" % mid)
            if row:
                p = row.split("\t")
                s["mid"] = int(p[0])
                s["nickname"] = (p[1] if len(p) > 1 else "")[:30]
        except Exception:
            pass
    return s


def session_history(uid, before_id, limit=14, kefu_ids=None):
    """会话上下文。msn_type=10000 是站点自动发的“客服不在线”系统提示，不进 AI 上下文。"""
    kefu_ids = kefu_ids or set(["k1"])
    u = kw.esc(uid)
    q = ("select id,uid,create_time,msn_type,replace(msn,char(10),' ') from xinmeng_kefu_log "
         "where (uid='%s' or to_uid='%s') and id < %d and msn_type<>10000 "
         "order by id desc limit %d" % (u, u, int(before_id), limit))
    out = kw.db_query(q)
    rows = []
    if out:
        for line in out.split("\n"):
            p = line.split("\t")
            if len(p) >= 5:
                rows.append({
                    "id": int(p[0]),
                    "from": "kefu" if p[1] in kefu_ids else "user",
                    "time": kw.ts2str(p[2]),
                    "msn": kw.describe(p[4], int(p[3] or 1)),
                })
    rows.reverse()
    return rows


# ---------------- 人工接管判定 ----------------

def load_sent_ids():
    d = kw.load_json(AI_SENT, {"ids": []})
    if isinstance(d, list):
        d = {"ids": d}
    return d


def our_own_reply_exists(uid, since_id, kefu_ids):
    """since_id 之后是否有【真人坐席】回复 -> 人工已接管，AI 让位。
    只认 msn_type=1 的坐席文本；msn_type=10000（站点自动“客服不在线”提示）不算。"""
    sent = set(str(x) for x in load_sent_ids().get("ids", []))
    kefu_in = ",".join(["'%s'" % kw.esc(x) for x in kefu_ids])
    out = kw.db_query("select id from xinmeng_kefu_log where uid in (%s) and to_uid='%s' "
                      "and msn_type=1 and id > %d order by id asc"
                      % (kefu_in, kw.esc(uid), int(since_id)))
    if out is None:
        return True                      # 查不到 -> 保守跳过
    for line in out.split("\n"):
        line = line.strip()
        if line and line not in sent:
            return True
    return False


def record_our_reply(uid, kefu_ids):
    """发送成功后，回捞本条坐席消息的 log id 并登记，供人工接管判定排除自己。"""
    kefu_in = ",".join(["'%s'" % kw.esc(x) for x in kefu_ids])
    out = kw.db_query("select ifnull(max(id),0) from xinmeng_kefu_log where uid in (%s) "
                      "and to_uid='%s' and msn_type=1" % (kefu_in, kw.esc(uid)))
    if not out:
        return
    try:
        mid = int(out.strip().split("\n")[0] or 0)
    except Exception:
        return
    if mid <= 0:
        return
    d = load_sent_ids()
    ids = d.get("ids", [])
    ids.append(str(mid))
    d["ids"] = ids[-3000:]
    kw.save_json(AI_SENT, d)


def last_human_reply(uid, kefu_ids, limit=50):
    """最后一条【真人坐席】回复 -> {"id":, "ts":(unix秒), "text":}；没有真人回复返回 None。

    与 our_own_reply_exists 同源口径：只认 msn_type=1 的坐席文本，
    AI 自己发出的（AI_SENT 里登记过的 id）一律不算真人。
    ts 用来算"人工多久没说话了"——自动接管的空闲判定就靠它。"""
    sent = set(str(x) for x in load_sent_ids().get("ids", []))
    kefu_in = ",".join(["'%s'" % kw.esc(x) for x in kefu_ids]) or "''"
    out = kw.db_query("select id,create_time,msn from xinmeng_kefu_log where uid in (%s) "
                      "and to_uid='%s' and msn_type=1 order by id desc limit %d"
                      % (kefu_in, kw.esc(uid), int(limit)))
    if out is None:
        return None
    for line in out.split("\n"):
        line = line.strip()
        if not line:
            continue
        p = line.split("\t")
        if not p or str(p[0]) in sent:
            continue                      # AI 自己发的 -> 不算真人接管
        try:
            return {"id": int(p[0]), "ts": float(p[1] or 0),
                    "text": (p[2] if len(p) > 2 else "")[:120]}
        except Exception:
            continue
    return None


# ---------------- 转人工静默（避免 AI 抢答 / 空承诺） ----------------

def _silence_map():
    d = kw.load_json(AI_TRANSFER, {})
    return d if isinstance(d, dict) else {}


def in_transfer_silence(uid, acfg):
    """该会话是否处于「已转人工、真人未接管」的静默窗内。"""
    ent = _silence_map().get(str(uid))
    if not ent:
        return False
    return time.time() < float(ent.get("until", 0))


def mark_transfer_silence(uid, acfg, reason=""):
    """转人工后标记静默：窗口内 AI 不再对该会话生成/发送回复，把空间让给真人。"""
    d = _silence_map()
    now = time.time()
    dur = int(acfg.get("transfer_silence_sec", 1800))
    d[str(uid)] = {"ts": now, "until": now + dur, "reason": (reason or "")[:60],
                   "at": kw.now_str()}
    kw.save_json(AI_TRANSFER, d)


def clear_transfer_silence(uid):
    d = _silence_map()
    if str(uid) in d:
        d.pop(str(uid), None)
        kw.save_json(AI_TRANSFER, d)


# ---------------- 会话释放（人工接管后把会话交还 AI） ----------------

def release_map():
    d = kw.load_json(AI_RELEASE, {})
    return d if isinstance(d, dict) else {}


def release_floor(uid):
    """返回该会话的释放水位：id <= 水位的真人消息不再阻断 AI。"""
    ent = release_map().get(str(uid))
    try:
        return int(ent.get("floor_id", 0)) if ent else 0
    except Exception:
        return 0


def do_release(uid, kefu_ids, reason="", by="manual"):
    """人工释放：以该客户当前最后一条坐席消息 id 为水位，水位之前的真人发言不再让 AI 永久让位。
    by: manual=面板/命令行手工释放；auto-idle=人工接手后空闲太久，系统自动交还（见 auto 段）。"""
    kefu_in = ",".join(["'%s'" % kw.esc(x) for x in kefu_ids])
    out = kw.db_query("select ifnull(max(id),0) from xinmeng_kefu_log where uid in (%s) "
                      "and to_uid='%s' and msn_type=1" % (kefu_in, kw.esc(uid)))
    floor = 0
    try:
        if out:
            floor = int((out.strip().split("\n")[0] or "0"))
    except Exception:
        floor = 0
    d = release_map()
    d[str(uid)] = {"floor_id": floor, "at": kw.now_str(), "by": by, "note": (reason or "")[:80]}
    kw.save_json(AI_RELEASE, d)
    clear_transfer_silence(uid)
    log("  -> release uid=%s floor_id=%d by=%s" % (uid, floor, by))
    return floor


# ---------------- 人工接管自动判断（AI 自动接管 / 自动释放） ----------------
# 两个"客户发消息没人理"的空洞，靠这套自动判断补上：
#   ① 转人工后真人久久没接手（no-takeover）→ 到点 AI 收回会话自己回，待办仍留给人工；
#   ② 真人接手回复过但之后一直没再说话（idle）→ 到点自动释放（等同人工点释放），AI 继续回。
# 真人一开口（任何一条真人消息）就让位：清标记、关待办，回到原有的人工优先语义。
# 总开关与两个时长都在 ai/config.json，主循环每 30s 热重读，改完即生效。
AUTO_RESUME_DEFAULTS = {
    "auto_resume_enabled": "true",        # 字符串/布尔都认，见 auto_enabled()
    "auto_resume_no_takeover_sec": 300,   # 转人工后无人接手 → 5 分钟
    "auto_resume_idle_sec": 300,          # 人工接手后空闲 → 5 分钟
    "auto_resume_quiet_sec": 300,         # 接管态下安抚话术的最小间隔，防刷屏
}


def auto_map():
    d = kw.load_json(AI_AUTO, {})
    return d if isinstance(d, dict) else {}


def auto_get(uid):
    return auto_map().get(str(uid))


def auto_active(uid):
    return isinstance(auto_get(uid), dict)


def auto_set(uid, kind, note=""):
    d = auto_map()
    d[str(uid)] = {"ts": time.time(), "at": kw.now_str(), "kind": str(kind)[:20],
                   "note": (note or "")[:80]}
    kw.save_json(AI_AUTO, d)
    log("  -> auto-takeover uid=%s kind=%s note=%s" % (uid, kind, (note or "")[:60]))


def auto_clear(uid):
    """真人开口 / 人工销账 / 手动收回 -> 撤掉 AI 接管标记，AI 恢复让位。"""
    d = auto_map()
    if str(uid) in d:
        d.pop(str(uid), None)
        kw.save_json(AI_AUTO, d)
        log("  -> auto-takeover cleared uid=%s" % uid)


def ai_in_charge(uid):
    """AI 是否在接管态：自动接管中，或人工已手动释放。接管态 = AI 正常回话、不再静默。"""
    return auto_active(uid) or release_floor(uid) > 0


def auto_enabled(acfg):
    v = (acfg or {}).get("auto_resume_enabled", True)
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("false", "0", "off", "no", "关闭")


def auto_sec(acfg, key):
    try:
        v = int((acfg or {}).get(key, AUTO_RESUME_DEFAULTS.get(key, 300)))
    except Exception:
        v = int(AUTO_RESUME_DEFAULTS.get(key, 300))
    return v if v > 0 else int(AUTO_RESUME_DEFAULTS.get(key, 300))


def auto_no_takeover_due(acfg, since_ts, now=None):
    """转人工/开单后真人一直没接手，是否已到 AI 自动接管的点。"""
    now = float(now if now is not None else time.time())
    try:
        since = float(since_ts or 0)
    except Exception:
        since = 0.0
    if since <= 0:
        return False
    return (now - since) >= float(auto_sec(acfg, "auto_resume_no_takeover_sec"))


def auto_idle_due(acfg, last_human_ts, now=None):
    """真人最后一句之后空闲多久算"人走了"（到点 AI 自动接管）。"""
    now = float(now if now is not None else time.time())
    try:
        since = float(last_human_ts or 0)
    except Exception:
        since = 0.0
    if since <= 0:
        return False
    return (now - since) >= float(auto_sec(acfg, "auto_resume_idle_sec"))


# ---------------- 人工接管队列（持久化兜底） ----------------

def hq_all():
    d = kw.load_json(HUMAN_Q, {})
    return d if isinstance(d, dict) else {}


# ---------------- 历史待办（已销账归档） ----------------
# 销账不是删除：整条待办转入 hq_history.json 留档，待办页按 uid 屏蔽它，
# 直到该客户再次触发开单（hq_put）才解除屏蔽、重新出现在待办页。
HQ_HIST = os.path.join(kw.ST_DIR, "hq_history.json")
HQ_HIST_MAX = 300


def hist_load():
    d = kw.load_json(HQ_HIST, [])
    return d if isinstance(d, list) else []


def hist_save(items):
    kw.save_json(HQ_HIST, items[:HQ_HIST_MAX])


def hist_archive(entry, by="panel"):
    """把一条待办转入历史待办留档。"""
    if not entry:
        return None
    rec = dict(entry)
    rec["uid"] = str(entry.get("uid", "") or "")
    rec["closed_at"] = kw.now_str()
    rec["closed_ts"] = time.time()
    rec["closed_by"] = by
    try:
        rec["waited_min"] = int((time.time() - float(entry.get("ts", time.time()))) // 60)
    except Exception:
        rec["waited_min"] = 0
    rec["superseded"] = False
    items = hist_load()
    items.insert(0, rec)
    hist_save(items)
    return rec


def hist_reopen(uid):
    """该 uid 又被重新开单：历史留档标记为已被取代，待办页重新显示它。"""
    items = hist_load()
    ch = False
    for r in items:
        if str(r.get("uid", "")) == str(uid) and not r.get("superseded"):
            r["superseded"] = True
            ch = True
    if ch:
        hist_save(items)


def hist_closed_uids():
    """已销账、且之后未被重新开单的 uid 集合：这些不再占用待办页。"""
    out = set()
    for r in hist_load():
        if r.get("uid") and not r.get("superseded"):
            out.add(str(r["uid"]))
    return out


VISION_PREFIX = engine.VISION_PREFIX      # 单一来源：ai/engine.py


def hq_put(uid, kind, reason, user_text, msg_id=0, media="", vision="", card=None, source=""):
    """开单：转人工 / 待确认工单。已开单则只刷新最后动态。
    media=客户发来的图片相对路径（/uploads/kefu/...），留空表示非图片消息。
    vision=视觉模型识别出的图片文字描述；留空时会自动从 user_text 的「[图片内容] 」前缀里取。
    card=售后分析卡（dict，可选）：随待办落库，面板待办页直接渲染成决策包。"""
    hist_reopen(uid)          # 重新开单 -> 解除该 uid 的销账屏蔽
    # 识别结果可能只体现在 user_text 上（转人工/工单分支直接复用了它），兜住这种情况
    if not vision and (user_text or "").startswith(VISION_PREFIX):
        vision = (user_text or "")[len(VISION_PREFIX):]
    d = hq_all()
    e = d.get(str(uid))
    now = time.time()
    at_s = kw.now_str()
    src = str(source or "").strip()[:32] or {
        "transfer": "ai_transfer", "takeover": "takeover",
        "ticket": "ticket", "媒体消息": "media",
    }.get(kind, "ai_transfer")
    if not e:
        e = {"uid": str(uid), "kind": kind, "reason": (reason or "")[:80],
             "first_msg": (user_text or "")[:120], "last_msg": (user_text or "")[:120],
             "msg_id": int(msg_id or 0), "ts": now, "seen_ts": now,
             "at": at_s, "tier": 0, "last_push_ts": 0,
             "last_reply_ts": 0, "replies": 0, "state": "open",
             "owner_role": QUEUE_OWNER_ROLE, "status": "unclaimed", "assignee": "",
             "source": src, "risk": "normal", "needs_owner_decision": False,
             "owner_summary": "", "claimed_at": "",
             "created_at": at_s, "updated_at": at_s,
             "first_due_at": _queue_ts_str(now + QUEUE_FIRST_DUE_SEC),
             "escalate_at": _queue_ts_str(now + QUEUE_ESCALATE_SEC),
             "last_customer_msg_at": at_s, "last_agent_reply_at": "",
             "escalate_level": 0, "last_actor": "", "lock_ver": 0,
             "media": media or "", "vision": (vision or "")[:300]}
        if isinstance(card, dict):
            e["card"] = card
    else:
        # 旧记录缺新字段时补默认；保留已有认领/状态，不因再次开单重置归属
        e.setdefault("owner_role", QUEUE_OWNER_ROLE)
        e.setdefault("status", "unclaimed")
        e.setdefault("assignee", "")
        e.setdefault("risk", "normal")
        e.setdefault("needs_owner_decision", False)
        e.setdefault("owner_summary", "")
        e.setdefault("claimed_at", "")
        e.setdefault("escalate_level", 0)
        e.setdefault("last_actor", "")
        e.setdefault("lock_ver", 0)
        e.setdefault("created_at", str(e.get("at") or at_s))
        e.setdefault("last_agent_reply_at", "")
        base_ts = float(e.get("ts", now) or now)
        e.setdefault("first_due_at", _queue_ts_str(base_ts + QUEUE_FIRST_DUE_SEC))
        e.setdefault("escalate_at", _queue_ts_str(base_ts + QUEUE_ESCALATE_SEC))
        e["kind"] = kind
        e["reason"] = (reason or "")[:80]
        e["last_msg"] = (user_text or "")[:120]
        e["msg_id"] = int(msg_id or e.get("msg_id", 0))
        e["seen_ts"] = now
        e["state"] = "open"
        e["source"] = src
        e["updated_at"] = at_s
        e["last_customer_msg_at"] = at_s
        if media:
            e["media"] = media
        if vision:
            e["vision"] = (vision or "")[:300]
        if isinstance(card, dict):
            e["card"] = card
    d[str(uid)] = e
    _hq_save(d)
    return e


def hq_touch(uid, user_text, msg_id=0, card=None):
    d = hq_all()
    e = d.get(str(uid))
    if not e:
        return None
    e["last_msg"] = (user_text or "")[:120]
    e["msg_id"] = int(msg_id or e.get("msg_id", 0))
    e["seen_ts"] = time.time()
    e["updated_at"] = kw.now_str()
    e["last_customer_msg_at"] = kw.now_str()
    if isinstance(card, dict):
        e["card"] = card
    d[str(uid)] = e
    _hq_save(d)
    return e


def hq_close(uid, by="human"):
    d = hq_all()
    e = None
    if str(uid) in d:
        e = d.pop(str(uid), None)
        _hq_save(d)
    # 无论是否来自持久化队列都留档：销账后待办页不再显示它，但历史待办可查
    hist_archive(e or {"uid": str(uid), "kind": "", "reason": "", "last_msg": "",
                       "media": "", "at": kw.now_str(), "ts": time.time()}, by)
    if e is not None:
        log("  -> human_queue closed uid=%s by=%s" % (uid, by))
    return e is not None


# 升级档位：等待达到对应分钟提醒一次，每档只提醒一次（微信推送，不轰炸）
ESC_LEVELS = [(30, "30分钟"), (120, "2小时"), (360, "6小时"), (1440, "24小时")]


def hq_escalate(cfg, uid, e):
    """到点就升级推送一次；返回本轮应处的档位序号。"""
    waited = (time.time() - float(e.get("ts", time.time()))) / 60.0
    tier = 0
    for i, (mins, _) in enumerate(ESC_LEVELS):
        if waited >= mins:
            tier = i + 1
    if tier <= int(e.get("tier", 0)):
        return int(e.get("tier", 0))
    label = ESC_LEVELS[tier - 1][1]
    notify(cfg, "人工兜底·%s未接管" % label, e.get("uid", uid), e.get("last_msg", ""),
           ["【等待】%s（%.0f 分钟）" % (label, waited),
            "【原因】%s" % (e.get("reason", "") or "-"),
            "【客户最后一句】%s" % (e.get("last_msg", "") or "-"),
            "【状态】AI 已让位，等你接手；AI 不再用安抚话术刷屏",
            "【处理入口】https://m.taojing.xyz/kefukss/kefu/pc",
            "【销账】处理完到 https://kf.monshop.cn 点已处理"])
    d = hq_all()
    if str(uid) in d:
        d[str(uid)]["tier"] = tier
        d[str(uid)]["last_push_ts"] = time.time()
        _hq_save(d)
    log("  -> escalate uid=%s tier=%d waited=%.0fmin" % (uid, tier, waited))
    return tier


# ---------------- 售后分析卡（ai/aftersale.py 接线层） ----------------
# 权限两档（ai/config.json: aftersale_tier，热生效）：
#   conservative  保守：decision 只把分析卡随待办/通知交给人工看
#   auto          自动：decision 且替代品四项护栏全过、非投诉 → AI 直接换货（push_goods）
# 其它任意值（如 off）= 整个分析卡链路关闭，退回纯闸门行为。
AF_TIER_CONSERVATIVE = "conservative"
AF_TIER_AUTO = "auto"

# 商城订单号形如 D1011.../M0930...（字母前缀+至少8位数字）；纯数字号至少12位，
# 避免把 11 位手机号当成订单号（抠错会丢掉"最近订单"推断，宁可不抠）
_AF_ORDER_SN_RE = re.compile(r"[A-Za-z]\d{8,}|\d{12,}")


def af_tier(acfg):
    return str((acfg or {}).get("aftersale_tier") or AF_TIER_CONSERVATIVE)


def af_enabled(acfg):
    return af_tier(acfg) in (AF_TIER_CONSERVATIVE, AF_TIER_AUTO)


def af_order_sn(text):
    """从客户原话里抠订单号；抠不到返回空串。"""
    m = _AF_ORDER_SN_RE.search(text or "")
    return m.group(0) if m else ""


def af_lines(card):
    """分析卡 → 通知/待办摘要行（给人看的一屏决策包）；无卡返回空列表。"""
    if not isinstance(card, dict) or not card:
        return []
    p = card.get("problem") or {}
    o = card.get("order") or {}
    pol = card.get("policy") or {}
    cost = card.get("cost") or {}
    sw = card.get("swap") or {}
    lines = ["【问题类型】%s%s" % (p.get("type") or "-",
                                  "（自助类）" if p.get("self_service") else "（决策类）")]
    if o.get("found"):
        lines.append("【订单】%s %s（%s）" % (o.get("ordersn") or "-", o.get("goods") or "-",
                                            o.get("at") or "时间未知"))
    else:
        lines.append("【订单】%s" % (o.get("note") or "未定位"))
    lines.append("【时效】%s" % (pol.get("basis") or pol.get("verdict") or "-"))
    if cost.get("cost"):
        if cost.get("paid") is not None:
            paid_txt = "%s %s 元" % (cost.get("paid_src") or "售价", cost.get("paid"))
        else:
            paid_txt = "售价未知"
        lines.append("【成本利润】成本 %s 元（%s）｜%s｜利润 %s" % (
            cost.get("cost"), cost.get("cost_field"), paid_txt,
            cost.get("profit") if cost.get("profit") is not None else "未知"))
    if sw.get("ready"):
        alt = sw.get("alt") or {}
        lines.append("【换货】可执行：「%s」成本 %s 元（四项护栏全过）"
                     % (alt.get("name") or "-", alt.get("cost")))
    elif sw.get("considered"):
        lines.append("【换货】不可用：%s" % (sw.get("note") or "-"))
    lines.append("【路由】%s（%s）" % (card.get("route") or "-",
                                      card.get("route_reason") or "-"))
    lines.append("【建议】%s" % (card.get("suggestion") or "-"))
    return lines


def af_hint(card):
    """分析卡 → LLM 提示尾部（只给结论与纪律；成本/利润是内部数字，绝不下发）。"""
    if not isinstance(card, dict) or not card:
        return ""
    p = card.get("problem") or {}
    return "\n".join([
        engine.AFTERSALE_HINT_HEAD,
        "客户这句带退款/售后诉求，系统已生成分析卡：问题类型「%s」，建议处理方向：%s。"
        % (p.get("type") or "-", card.get("suggestion") or "先解决问题"),
        "纪律：只按上面的方案解决客户问题；客户提过退款也绝不主动提退款、不承诺退款；"
        "涉及钱和账号安全的诉求仍要建议转专人，不许自行承诺结果。",
    ])


_COST_NUM_RE = re.compile(r"(成本|利润|毛利|进价|售价|实付)\s*[^；。;，,]{0,4}?\d+(?:\.\d+)?\s*元")
_ESCAL_NUM_RE = re.compile(r"转人工[^；。;]{0,6}(拍板|处理|跟进|决定)?")


def _hint_safe(text):
    """提示词里不许出现内部数字（成本/利润）与「转人工」措辞：整段命中就丢弃该句。"""
    out = []
    for seg in re.split(r"[；;]", str(text or "")):
        seg = seg.strip()
        if not seg:
            continue
        if _COST_NUM_RE.search(seg) or "转人工" in seg or re.search(r"\d+(?:\.\d+)?\s*元", seg):
            continue
        out.append(seg)
    return "；".join(out)


def af_takeover_hint(card):
    """AI 接管态（人工不在 / 会话已交还 AI）下又冒出退款售后诉求时的提示：
    按决策包安抚并推进，不是空转一句"帮你找专人"，也不许替人工拍板承诺结果。

    纪律：这里只用结构化字段（问题类型 / 政策口径 / 是否有替代品），
    绝不整段引用 suggestion —— 那段文案含内部成本数字与"转人工拍板"措辞，只给人看，不给 LLM 看。"""
    if not isinstance(card, dict) or not card:
        return ""
    p = card.get("problem") or {}
    pol = card.get("policy") or {}
    sw = card.get("swap") or {}
    alt = sw.get("alt") or {}

    # 处理方向：按政策结论归纳成一句人话，不回灌 suggestion
    if pol.get("duration_card"):
        direction = "这类时长卡不退还，先安抚说明政策，然后汇报人工跟进"
    elif pol.get("refundable") is False:
        direction = "这类商品不支持退换，先安抚+说明政策，不承诺退"
    elif pol.get("in_window"):
        direction = "还在售后期内，客户诉求可以支持，帮他往下推进"
    elif pol.get("refundable") is True:
        direction = "已超售后期不支持退换，先安抚+说明政策"
    else:
        direction = "时效政策还没定论，先把情况问清楚、稳住客户"

    extra = ""
    if sw.get("ready") and alt.get("name"):
        extra = ("如果客户愿意换，就顺着「%s」这条替代路线帮他推进，"
                 "并告诉他你会安排人工确认细节。" % alt.get("name"))
    elif sw.get("considered"):
        extra = "替代方案这边不适用，别主动往换货上引。"

    pol_txt = _hint_safe(pol.get("verdict") or "")
    if not pol_txt:
        pol_txt = "-"

    return "\n".join([
        engine.AFTERSALE_HINT_HEAD,
        "现在人工不在（或会话已交给你），这句带退款/售后诉求。"
        "系统判断：问题类型「%s」。政策口径：%s。处理方向：%s。"
        % (p.get("type") or "-", pol_txt, direction),
        extra,
        "做法：直接用你自己的话回客户，接住他、说明你在帮他处理、进展到哪一步，让客户知道有人在跟；"
        "现在你必须自己回这句，不许再调用转人工工具（人工不在，转过去就是没人理）；"
        "不许承诺「一定能退/退多少/多久到账」，也不许用「我没权限、你找别人」把客户推走；"
        "客户情绪上来就先接住情绪再处理。"
        "这些是内部判断，别把成本、利润之类的内部数字说给客户听。",
    ])


def af_analyze(uid, sess, user_text):
    """跑一张分析卡（异常返回 None，由调用方按原流程走，绝不卡单）。"""
    try:
        return aftersale.analyze(sess, user_text, af_order_sn(user_text),
                                 aftersale.solved_recent(uid))
    except Exception as e:
        log("  aftersale analyze error uid=%s: %r" % (uid, e))
        return None


def af_refresh(acfg, uid, sess, user_text, entry, now=None):
    """限流刷新待办里的分析卡（静默窗/升级安抚期间客户又追问时，卡片跟着最新一句走）。"""
    if not af_enabled(acfg) or not isinstance(entry, dict):
        return entry
    try:
        gap = int((acfg or {}).get("aftersale_refresh_sec", 600))
        now = float(now if now is not None else time.time())
        last = float(entry.get("card_ts", 0) or 0)
        if gap > 0 and now - last < gap:
            return entry
        card = af_analyze(uid, sess, user_text)
        if not isinstance(card, dict):
            return entry
        hq_touch(uid, user_text, 0, card=card)
        d = hq_all()
        if str(uid) in d:
            d[str(uid)]["card_ts"] = now
            _hq_save(d)
            entry = d[str(uid)]
        log("  -> aftersale card refreshed uid=%s route=%s" % (uid, card.get("route")))
        return entry
    except Exception as e:
        log("  af_refresh error uid=%s: %r" % (uid, e))
        return entry


# ---------------- 通知 ----------------

def notify(cfg, level, uid, user_msg, lines):
    """复用 serverchan 技能出口推送运营提醒（SendKey 由技能脚本自行读取）。"""
    wh = cfg.get("webhook") or {}
    typ = (wh.get("type") or "").lower()
    fmt = getattr(kw, "push_fmt", None)
    title = fmt.alert_title(level, uid) if fmt else "[客服%s] %s | %s" % (
        level, uid, (user_msg or "")[:40])
    body = "【用户】%s\n【消息】%s\n【时间】%s\n%s" % (
        uid, user_msg, kw.now_str(), "\n".join(lines))
    bot_link = fmt.magic_short(uid) if fmt else ""
    bot_body = fmt.ai(level, uid, user_msg, lines, when=kw.now_str(), link=bot_link) \
        if bot_link and fmt else body
    if typ in ("serverchan", "serverchan-skill"):
        opts = wh.get("options") or json.dumps(
            {"tags": wh.get("tags", "客服|AI"), "short": title[:40]}, ensure_ascii=False)
        ok = kw.push_via_serverchan_skill(title, body, opts)
        # 并联通道：微信 ClawBot -> 个人微信（webhook.clawbot.enabled 开启后生效）
        if (wh.get("clawbot") or {}).get("enabled") and getattr(kw, "clawbot_push", None) is not None:
            try:
                kw.clawbot_push.push(title, bot_body, cfg=cfg, tag="ai",
                                     magic_uid=(None if bot_link else uid))
            except Exception as e:
                log("clawbot push error: %r" % (e,))
        return ok
    return False


# ---------------- 单会话处理 ----------------

def process_one(cfg, acfg, llm, uid, trigger, history, kefu_ids, stats):
    t0 = time.time()
    sess = resolve_session(uid, trigger.get("is_tourist", 0), trigger.get("msn_type", 1))
    user_text = trigger.get("text") or ""
    hist = [{"from": h["from"], "msn": h["msn"]} for h in history]

    # 非文本消息（图片/语音/其它媒体）：DeepSeek 是纯文本模型，无法直接读取。
    # 先尝试视觉模型转文字（若已配置 vision），否则转人工兜底，绝不直接喂给 LLM。
    mt = int(trigger.get("msn_type", 1) or 1)
    vdesc = None            # 图片识别结果；文本消息时为 None（下方转人工/工单分支会用到）
    if mt != 1:
        kind_label = {3: "图片", 4: "语音"}.get(mt, "媒体消息")
        if mt == 3:
            try:
                vdesc = vision_describe(trigger.get("raw", ""), acfg)
            except Exception as e:
                log("  vision_describe error uid=%s: %r" % (uid, e))
        if vdesc:
            user_text = "[图片内容] " + vdesc   # 识别成功：交给下方正常 LLM 流程
            log("  vision ok uid=%s len=%d: %s" % (uid, len(vdesc), vdesc[:120]))
        else:
            log("  vision 未识别出内容 uid=%s，走人工兜底" % uid)
            reply = (acfg.get("media_reply") or
                     "亲，我这边暂时看不到图片/语音内容，所以没办法直接帮你识别～\n"
                     "为了更快解决，请用文字描述一下你的问题（或把截图里的关键文字打出来发我）。"
                     "涉及订单、设备、报错也可以直接转人工，我来帮你对接专人。")
            hq_put(uid, "媒体消息", "客户发送了%s，AI 暂不支持识别，需人工跟进" % kind_label,
                   "[%s] 客户发送的非文本消息，AI 无法读取内容" % kind_label, trigger.get("id", 0),
                   media=(trigger.get("raw") or "") if mt == 3 else "", source="media")
            # 防止同一客户连发多张图被同一句兜底刷屏：按 uid 做 60s 冷却
            cd = (kw.load_json(AI_CD, {}) if os.path.exists(AI_CD) else {}) or {}
            now_ts = time.time()
            send_now = (now_ts - float(cd.get(str(uid), 0) or 0)) > 60
            rec = {"uid": uid, "mid": sess.get("mid"), "tourist": sess.get("is_tourist"),
                   "user_msg": "[%s] 客户发送的非文本消息，AI 无法识别" % kind_label,
                   "action": "media-fallback", "tools": [], "reply": reply,
                   "transfer": {"reason": "媒体消息·AI 无法识别"}, "error": "",
                   "latency_ms": 0, "mode": acfg.get("mode", "shadow"), "sent": False, "skip": ""}
            if send_now and not os.path.exists(kw.PAUSE_FILE) and str(acfg.get("mode", "shadow")) == "live":
                ok, detail = kw.ws_send(cfg, uid, reply)
                rec["sent"] = bool(ok)
                if ok:
                    time.sleep(1.2)
                    record_our_reply(uid, kefu_ids)
                    stats["replied"] += 1
                    cd[str(uid)] = now_ts
                    kw.save_json(AI_CD, cd)
            notify(cfg, "AI-媒体消息兜底", uid, "[%s]" % kind_label,
                   ["【类型】%s" % kind_label,
                    "【处理】AI 无法识别，已提示客户文字描述/转人工",
                    "【交接】已开人工待办"])
            audit(rec)
            return rec

    # 转人工静默：真人未接管前 AI 不再抢答（避免与真人回复交叠、避免空承诺刷屏）
    if in_transfer_silence(uid, acfg):
        if our_own_reply_exists(uid, int(trigger.get("id", 0)) - 1, kefu_ids):
            clear_transfer_silence(uid)
            auto_clear(uid)                 # 真人开口 -> AI 让位
            hq_close(uid, "human-replied")
            log("  -> silence cleared, human took over uid=%s" % uid)
        elif ai_in_charge(uid):
            # 已释放 / 已自动接管：静默不该再压着 AI（否则客户又没人理）
            clear_transfer_silence(uid)
            log("  -> silence cleared, ai in charge uid=%s" % uid)
        else:
            _sil = _silence_map().get(str(uid)) or {}
            qe0 = hq_all().get(str(uid)) or {}
            since_ts = float(_sil.get("ts", 0) or 0) or float(qe0.get("ts", 0) or 0)
            if auto_enabled(acfg) and auto_no_takeover_due(acfg, since_ts):
                # 转人工后一直没人接手、客户还在问 -> AI 收回会话自己回，待办留给人工
                waited = max(time.time() - since_ts, 0) / 60.0
                auto_set(uid, "no-takeover", "转人工后 %.0f 分钟无人接手" % waited)
                clear_transfer_silence(uid)
                notify(cfg, "AI-自动接管", uid, user_text,
                       ["【触发】转人工后 %.0f 分钟无人接手，客户还在发消息" % waited,
                        "【动作】AI 已收回会话继续应答（客户不再干等）",
                        "【待办】仍留在待办页，真人一来回复即自动让位",
                        "【处理入口】https://kf.monshop.cn"])
                log("  -> auto-takeover uid=%s waited=%.0fmin (no human)" % (uid, waited))
            else:
                hq_touch(uid, user_text, trigger.get("id", 0))
                qe = hq_all().get(str(uid)) or {}
                af_refresh(acfg, uid, sess, user_text, qe)
                hq_escalate(cfg, uid, hq_all().get(str(uid)) or {})
                audit({"uid": uid, "mid": sess.get("mid"), "tourist": sess.get("is_tourist"),
                       "user_msg": user_text, "action": "silence", "tools": [], "reply": "",
                       "transfer": None, "error": "", "latency_ms": 0,
                       "mode": acfg.get("mode", "shadow"), "sent": False,
                       "skip": "transfer-silence"})
                log("  -> skip uid=%s action=transfer-silence" % uid)
                return None

    # 人工接管队列：已开单且真人未接管 -> 不走 LLM 自由发挥。
    # 旧行为是静默窗(30min)一过 AI 又自由作答，于是出现"已帮您催了"式无限安抚空转。
    # 现在改为：只按固定间隔回一句"已升级给专人、会亲自联系你"，且到点强制升级推送，
    # 直到真人回复或人工在面板销账为止。
    # 已开单且 AI 不在接管态：真人未接管 -> 不走 LLM 自由发挥。
    # 旧行为是静默窗(30min)一过 AI 又自由作答，于是出现"已帮您催了"式无限安抚空转。
    # 现在改为：只按固定间隔回一句"已升级给专人、会亲自联系你"，且到点强制升级推送，
    # 直到真人回复、人工在面板销账，或触发下面的自动接管为止。
    qe = hq_all().get(str(uid))
    if qe and not ai_in_charge(uid):
        floor_q = release_floor(uid)
        if our_own_reply_exists(uid, max(int(trigger.get("id", 0)) - 1, floor_q), kefu_ids):
            hq_close(uid, "human-replied")
            auto_clear(uid)                 # 真人开口 -> AI 让位
            clear_transfer_silence(uid)
        else:
            hq_touch(uid, user_text, trigger.get("id", 0))
            qe = hq_all().get(str(uid)) or qe
            af_refresh(acfg, uid, sess, user_text, qe)
            if auto_enabled(acfg) and auto_no_takeover_due(acfg, qe.get("ts")):
                waited = max(time.time() - float(qe.get("ts", 0) or 0), 0) / 60.0
                auto_set(uid, "no-takeover", "待办挂了 %.0f 分钟无人接手" % waited)
                clear_transfer_silence(uid)
                notify(cfg, "AI-自动接管", uid, user_text,
                       ["【触发】人工待办挂了 %.0f 分钟没人接手，客户还在发消息" % waited,
                        "【动作】AI 已收回会话继续应答（客户不再干等）",
                        "【待办】仍留在待办页，真人一来回复即自动让位",
                        "【处理入口】https://kf.monshop.cn"])
                log("  -> auto-takeover uid=%s waited=%.0fmin (queue)" % (uid, waited))
            else:
                hq_escalate(cfg, uid, qe)
                gap = int(acfg.get("escalation_reply_gap_sec", 1800))
                since_reply = time.time() - float(qe.get("last_reply_ts", 0) or 0)
                if since_reply < gap:
                    audit({"uid": uid, "mid": sess.get("mid"), "tourist": sess.get("is_tourist"),
                           "user_msg": user_text, "action": "escalate", "tools": [], "reply": "",
                           "transfer": {"reason": "人工未接管·冷静期内不刷屏"}, "error": "",
                           "latency_ms": 0, "mode": acfg.get("mode", "shadow"), "sent": False,
                           "skip": "escalation-quiet"})
                    log("  -> skip uid=%s action=escalation-quiet (%.0fmin<%dmin)"
                        % (uid, since_reply / 60.0, gap / 60))
                    return None
                text = (acfg.get("escalation_reply")
                        or "亲，你这个我已经单独记下来交给专人跟进啦，会亲自联系你，不会让你一直等着的。")
                rec = {"uid": uid, "mid": sess.get("mid"), "tourist": sess.get("is_tourist"),
                       "user_msg": user_text, "action": "escalate", "tools": [], "reply": text,
                       "transfer": {"reason": "人工未接管·已升级"}, "error": "", "latency_ms": 0,
                       "mode": acfg.get("mode", "shadow"), "sent": False, "skip": ""}
                if not os.path.exists(kw.PAUSE_FILE) and str(acfg.get("mode", "shadow")) == "live":
                    ok, detail = kw.ws_send(cfg, uid, text)
                    rec["sent"] = bool(ok)
                    if ok:
                        time.sleep(1.2)
                        record_our_reply(uid, kefu_ids)
                        stats["replied"] += 1
                d = hq_all()
                if str(uid) in d:
                    d[str(uid)]["last_reply_ts"] = time.time()
                    d[str(uid)]["replies"] = int(d[str(uid)].get("replies", 0)) + 1
                    _hq_save(d)
                log("  -> escalate-reply uid=%s (第%d次)" % (
                    uid, int((hq_all().get(str(uid)) or {}).get("replies", 0))))
                audit(rec)
                return rec

    # 售后分析卡：命中硬闸门的消息先算一张卡——
    #   自助类（下载/闪退/链接打不开等）→ 旁路闸门，AI 带纪律直接解决；
    #   决策类 → 卡随待办/通知交给人工（自动档且护栏全过时在下方执行换货）。
    # 未启用/异常 → af_card=None，完整退回原闸门行为，绝不卡单。
    af_card = None
    af_bypass = False
    af_takeover = False
    in_charge = ai_in_charge(uid)          # AI 接管态：自动接管中 / 人工已释放
    if af_enabled(acfg) and engine.hard_transfer(user_text):
        af_card = af_analyze(uid, sess, user_text)
        if isinstance(af_card, dict) and af_card.get("ok"):
            if af_card.get("route") == "self_service":
                af_bypass = True
            elif af_card.get("route") == "decision" and in_charge:
                # 人工不在（或会话已交还 AI）时又冒出退款诉求：按决策包安抚+推进，
                # 不再走"转人工 + 静默"——那正是客户发消息没人理的老问题。
                af_bypass = True
                af_takeover = True

    res = engine.decide(llm, sess, hist, user_text, acfg,
                        bypass_hard=af_bypass,
                        hint=(af_takeover_hint(af_card) if af_takeover
                              else (af_hint(af_card) if af_bypass else "")),
                        # 接管态（含自动接管/人工已释放）一律摘掉转人工工具：
                        # 转过去就是没人理，客户继续干等——这正是要修的那个洞。
                        no_transfer=in_charge)
    latency = int((time.time() - t0) * 1000)

    rec = {
        "uid": uid, "mid": sess.get("mid"), "tourist": sess.get("is_tourist"),
        "user_msg": user_text, "action": res["action"], "tools": res["used"],
        "reply": res.get("text") or "", "transfer": res.get("transfer"),
        "error": res.get("error") or "", "latency_ms": latency,
        "mode": acfg.get("mode", "shadow"), "sent": False, "skip": "",
        "ticket": res.get("ticket") or "", "ticket_summary": res.get("ticket_summary") or "",
        "af_bypass": bool(af_bypass), "af_route": (af_card or {}).get("route", ""),
        "af_takeover": bool(af_takeover), "ai_in_charge": bool(in_charge),
        "hard_kw": res.get("hard_kw", ""),
    }

    # 闸门
    if res["action"] == "ignore" or (res["action"] == "reply" and not res.get("text")):
        rec["skip"] = "empty-reply"
        audit(rec)
        return rec

    if res["action"] == "transfer":
        reason = (res.get("transfer") or {}).get("reason", "")
        summary = (res.get("transfer") or {}).get("summary", "")
        # LLM 主动转人工但这话带退款/售后信号：补一张分析卡，人工拿到的是决策包
        if af_card is None and af_enabled(acfg) and (
                aftersale.refund_demand(user_text) or aftersale.complaint_demand(user_text)):
            af_card = af_analyze(uid, sess, user_text)
        # 自动档换货候选：决策类 + 替代品四项护栏全过 + 非投诉 + live + 未急停
        # + 真人未接管 + 不在回复冷却期。候选成立也只是"待执行"——推送放在下方
        # pause/接管/冷却统一检查之后，失败再落回转人工原流程。
        af_swap = None
        if (isinstance(af_card, dict) and af_card.get("ok")
                and af_card.get("route") == "decision"
                and not af_card.get("complaint")
                and (af_card.get("swap") or {}).get("ready")
                and af_tier(acfg) == AF_TIER_AUTO
                and str(acfg.get("mode", "shadow")) == "live"
                and not os.path.exists(kw.PAUSE_FILE)
                and not our_own_reply_exists(uid, max(int(trigger.get("id", 0)) - 1,
                                                      release_floor(uid)), kefu_ids)):
            _cd0 = kw.load_json(AI_CD, {}) or {}
            _cool = int(acfg.get("reply_cooldown_sec", 10))
            if (time.time() - float(_cd0.get(uid, 0) or 0)) >= _cool:
                af_swap = (af_card.get("swap") or {}).get("alt") or {}
        if af_swap is None:
            if in_charge:
                # AI 接管态（人工不在 / 已交还）：不再转人工静默——静默就等于让客户干等。
                # 决策包随待办留给人工看，客户这边回一句"我一直在盯"（限频，不刷屏）。
                hq_put(uid, "takeover", reason or "人工不在·AI 已接管", user_text,
                       trigger.get("id", 0),
                       media=(trigger.get("raw") or "") if mt == 3 else "",
                       vision=(vdesc or "") if mt == 3 else "",
                       card=af_card if isinstance(af_card, dict) else None,
                       source="takeover")
                quiet = auto_sec(acfg, "auto_resume_quiet_sec")
                _cdq = kw.load_json(AI_CD, {}) or {}
                if (time.time() - float(_cdq.get(uid, 0) or 0)) < quiet:
                    rec["skip"] = "takeover-quiet"
                    audit(rec)
                    return rec
                # 优先用 LLM 带 takeover hint 生成的回复（它才是"接住客户、说进展"的话）；
                # 兜底才用模板，且不许用"交给专人跟进"这类转人工措辞（接管态下 AI 自己在处理）。
                rec["reply"] = (res.get("text") or
                                acfg.get("auto_resume_reply") or
                                "亲，这个我一直在帮你盯着，不会让你一直等着的～")
                rec["action"] = "takeover"
                stats["takeover"] = stats.get("takeover", 0) + 1
                log("  -> takeover uid=%s in_charge=1 llm=%d" % (uid, 1 if res.get("text") else 0))
            else:
                text = acfg.get("transfer_reply") or engine.TRANSFER_REPLY
                rec["reply"] = text
                rec["transfer"] = {"reason": reason, "summary": summary}
                mark_transfer_silence(uid, acfg, reason)
                hq_put(uid, "transfer", reason, user_text, trigger.get("id", 0),
                       media=(trigger.get("raw") or "") if mt == 3 else "",
                       vision=(vdesc or "") if mt == 3 else "",
                       card=af_card if isinstance(af_card, dict) else None,
                       source="ai_transfer")
                notify(cfg, "AI-转人工", uid, user_text,
                       ["【AI判断】转人工", "【原因】%s" % reason, "【交接】%s" % summary,
                        "【耗时】%dms" % latency] + af_lines(af_card))
                stats["transfer"] += 1
        else:
            # 换货就绪：不建待办、不静默、不发安抚话术（人工这单不用管）
            rec["reply"] = ""
            rec["af_swap"] = True
            rec["transfer"] = {"reason": reason, "summary": summary}

    # AI 已替客户提工单（写操作待人工确认）：让出会话空间，避免抢答 / 空承诺
    if res.get("ticket"):
        mark_transfer_silence(uid, acfg, "待确认工单:" + res["ticket"])
        hq_put(uid, "ticket", "待确认工单:" + res["ticket"], user_text, trigger.get("id", 0),
               media=(trigger.get("raw") or "") if mt == 3 else "",
               vision=(vdesc or "") if mt == 3 else "",
               source="ticket")
        notify(cfg, "AI-待确认工单", uid, user_text,
               ["【AI判断】需人工确认后执行", "【工单】%s" % res["ticket"],
                "【事项】%s" % (res.get("ticket_summary") or ""),
                "【确认入口】https://kf.monshop.cn", "【耗时】%dms" % latency])
        stats["ticket"] = stats.get("ticket", 0) + 1

    if os.path.exists(kw.PAUSE_FILE):
        rec["skip"] = "paused"
        audit(rec)
        return rec

    # 人工已接管
    since = int(trigger.get("id", 0))
    floor = release_floor(uid)          # 人工释放水位：水位之前的真人消息不再永久阻断 AI
    if our_own_reply_exists(uid, max(since - 1, floor), kefu_ids):
        hr = last_human_reply(uid, kefu_ids)
        idle_min = max(time.time() - float((hr or {}).get("ts", 0) or 0), 0) / 60.0
        # 人工接手过，但之后一直没再说话（去忙别的了 / 忘了释放）-> 到点自动交还 AI，
        # 免得客户继续咨询没人回。真人随时再开口即重新接管（下面 human-replied 分支）。
        if hr and auto_enabled(acfg) and auto_idle_due(acfg, hr.get("ts")):
            do_release(uid, kefu_ids, "人工空闲 %.0f 分钟，系统自动交还 AI" % idle_min,
                       by="auto-idle")
            auto_set(uid, "idle", "真人最后一句已过去 %.0f 分钟" % idle_min)
            notify(cfg, "AI-自动接管", uid, user_text,
                   ["【触发】真人接手后已 %.0f 分钟没再说话，客户还在发消息" % idle_min,
                    "【动作】系统自动交还 AI 继续应答（等同点了一次「释放」）",
                    "【真人最后一句】%s" % (hr.get("text") or "-")[:60],
                    "【回到人工】真人再回一句即重新接管"])
            log("  -> auto-takeover uid=%s idle=%.0fmin (human idle)" % (uid, idle_min))
        else:
            rec["skip"] = "human-replied"
            hq_close(uid, "human-replied")
            auto_clear(uid)
            audit(rec)
            return rec

    # 节流：命中冷却不再丢弃已生成回复（旧实现直接 return 会吞消息 -> 客户侧表现为"卡住"，
    # 且该条用户消息在后续 history 中成为悬空消息，污染下一轮回复）。
    # 现改为等待剩余冷却后照常发送；仅当剩余等待超过上限才放弃。
    cd = kw.load_json(AI_CD, {})
    now_ts = time.time()
    cooldown = int(acfg.get("reply_cooldown_sec", 10))
    wait = cooldown - (now_ts - float(cd.get(uid, 0)))
    if wait > 0:
        cap = int(acfg.get("cooldown_max_wait_sec", 15))
        if wait > cap:
            rec["skip"] = "cooldown-overflow"
            audit(rec)
            return rec
        log("  -> cooldown wait %.1fs uid=%s" % (wait, uid))
        time.sleep(wait + 0.4)
        now_ts = time.time()
        rec["waited_sec"] = round(wait + 0.4, 1)

    # 重复回复拦截
    replied = kw.load_json(AI_REPLIED, {})
    if replied.get(str(since), {}).get("text") == rec["reply"]:
        rec["skip"] = "duplicate"
        audit(rec)
        return rec

    # 售后分析卡·自动换货（只有 live 才会带着 af_swap 走到这）：推商品卡片+文字说明，
    # 代替转人工话术；推送失败则落回转人工原流程（静默+开单+通知），安抚话术照常发。
    if rec.get("af_swap"):
        alt = af_swap or {}
        _sn = str((af_card.get("order") or {}).get("ordersn") or "")
        _gd = str((af_card.get("order") or {}).get("goods") or "")
        # P3 换货闸门：时长卡不换 / 同一订单只换一次 / 同一通道只发一次。
        # AI 自动档也必须过这道闸——否则客户反复提就能让 AI 反复推替代品。
        try:
            from ai import afguard as _ag
            _g = _ag.check(ordersn=_sn, alt=alt, channel="ai", goods=_gd, auto=True)
        except Exception as _e:
            _ag, _g = None, {"block": True, "reason": "闸门不可用：%s" % str(_e)[:80]}
        if (_g or {}).get("block"):
            rec["af_swap"] = False
            reason = (str(reason) + "｜换货闸门拦截：" + str(_g.get("reason")))[:200]
        note = ("给你换个这个  %s  你在订单记录里边发起订单售后 我这边给你盯着"
                % (alt.get("name") or "同款商品"))
        rj = {"ok": False, "note": ""}
        if rec.get("af_swap"):
            try:
                rj = json.loads(datatools.call("push_goods",
                                               {"goods_id": alt.get("goods_id", ""),
                                                "note": note}, sess))
            except Exception as e:
                rj = {"ok": False, "note": str(e)[:120]}
        if rec.get("af_swap") and rj.get("ok"):
            try:
                if _ag is not None:
                    _ag.record(ordersn=_sn, alt=alt, channel="ai", by="ai-auto", uid=uid,
                               goods=_gd, text=note, mode="ship")
            except Exception:
                pass
            rec["reply"] = note
            rec["action"] = "af-swap"
            rec["sent"] = True
            rec["send_detail"] = ("商品卡片+说明已发：%s" % (alt.get("name") or ""))[:120]
            cd[uid] = time.time()
            kw.save_json(AI_CD, cd)
            time.sleep(1.2)
            record_our_reply(uid, kefu_ids)
            aftersale.mark_solved(uid, (af_card.get("problem") or {}).get("type", ""),
                                  (af_card.get("order") or {}).get("ordersn", ""))
            notify(cfg, "AI-自动换货", uid, user_text,
                   af_lines(af_card) + ["【执行】已推送替代品「%s」，免退款"
                                        % (alt.get("name") or "-"),
                                        "【门槛】自动档 + 四项护栏全过 + 非投诉"])
            stats["replied"] += 1
            log("  -> af-swap uid=%s alt=%s(%s)" % (uid, alt.get("name"), alt.get("goods_id")))
            audit(rec)
            return rec
        _blocked = not rec.get("af_swap")
        if _blocked:
            log("  -> af-swap 闸门拦截 uid=%s: %s" % (uid, str((_g or {}).get("reason"))[:80]))
        else:
            log("  -> af-swap push failed uid=%s: %s" % (uid, rj.get("note")))
        rec["af_swap"] = False
        rec["action"] = "transfer"
        rec["reply"] = acfg.get("transfer_reply") or engine.TRANSFER_REPLY
        if not in_charge:
            mark_transfer_silence(uid, acfg, reason)     # 接管态不静默，否则客户又干等
        hq_put(uid, "transfer", reason, user_text, trigger.get("id", 0),
               media=(trigger.get("raw") or "") if mt == 3 else "",
               vision=(vdesc or "") if mt == 3 else "",
               card=af_card if isinstance(af_card, dict) else None,
               source="ai_transfer")
        notify(cfg, "AI-转人工", uid, user_text,
               ["【AI判断】转人工", "【原因】%s" % reason,
                "【交接】自动换货%s：%s" % ("被换货闸门拦截" if _blocked else "推送失败",
                                       str((_g or {}).get("reason"))[:60]
                                       if _blocked else str(rj.get("note"))[:60]),
                "【耗时】%dms" % latency] + af_lines(af_card))
        stats["transfer"] += 1

    text = rec["reply"]

    if str(acfg.get("mode", "shadow")) != "live":
        rec["skip"] = "shadow-mode"
        notify(cfg, "AI-拟回复", uid, user_text,
               ["【AI草稿·未发送】", "【回复】%s" % text,
                "【工具】%s" % (",".join(res["used"]) or "无"),
                "【耗时】%dms" % latency])
        replied[str(since)] = {"text": text, "action": res["action"], "at": kw.now_str()}
        kw.save_json(AI_REPLIED, replied)
        audit(rec)
        return rec

    # 正式发送
    ok, detail = kw.ws_send(cfg, uid, text)
    rec["sent"] = bool(ok)
    rec["send_detail"] = detail[:120]
    # 接管态下发出的回复：成功即登记一次（真人一回复就清），供面板显示「AI 已接管」
    if ok and in_charge and not auto_active(uid):
        auto_set(uid, "in-charge", rec.get("skip") or res["action"])
    if ok:
        cd[uid] = now_ts
        kw.save_json(AI_CD, cd)
        time.sleep(1.2)
        record_our_reply(uid, kefu_ids)
        replied[str(since)] = {"text": text, "action": res["action"], "at": kw.now_str()}
        kw.save_json(AI_REPLIED, replied)
        # 旁路闸门自助解决过：登记"已解决"，客户 24h 内再拿退款句式追问 → 分析卡判施压转人工
        if af_bypass and isinstance(af_card, dict):
            aftersale.mark_solved(uid, (af_card.get("problem") or {}).get("type", ""),
                                  (af_card.get("order") or {}).get("ordersn", ""))
        stats["replied"] += 1
    else:
        stats["send_fail"] += 1
    log("  -> %s uid=%s action=%s tools=%s send=%s %s" % (
        "AI回复" if ok else "AI发送失败", uid, res["action"],
        ",".join(res["used"]) or "-", "OK" if ok else "FAIL", detail[:80]))
    audit(rec)
    return rec


# ---------------- 主循环 ----------------

def poll_once(cfg, acfg, llm, kefu_ids, stats):
    db = cfg.get("db", "monkm")
    kefu_in = ",".join(["'%s'" % kw.esc(x) for x in kefu_ids])
    last = -1
    try:
        with open(AI_LAST, "r") as f:
            last = int(f.read().strip())
    except Exception:
        last = -1
    if last < 0:
        mx = kw.db_query("select ifnull(max(id),0) from xinmeng_kefu_log;", db)
        if mx is None:
            return 0
        last = int(mx or 0)
        kw.save_json(AI_LAST, last)
        log("AI 基线初始化 last_id=%d（历史消息不处理）" % last)
        return 0

    mx_raw = kw.db_query("select ifnull(max(id),0) from xinmeng_kefu_log;", db)
    if mx_raw is None:
        return 0
    mx = int(mx_raw or 0)
    if mx <= last:
        return 0

    q = ("select id,uid,to_uid,is_tourist,create_time,msn_type,replace(msn,char(10),' ') "
         "from xinmeng_kefu_log where id > %d and uid not in (%s) and uid<>'0' and msn_type<>10000 "
         "order by id asc limit 200" % (last, kefu_in))
    out = kw.db_query(q, db)
    if out is None:
        return 0

    groups = {}
    maxid = last
    for line in out.split("\n"):
        p = line.split("\t")
        if len(p) < 7:
            continue
        try:
            rid = int(p[0])
        except Exception:
            continue
        maxid = max(maxid, rid)
        m = {"id": rid, "uid": p[1], "to_uid": p[2], "is_tourist": int(p[3] or 0),
             "create_time": int(p[4] or 0), "msn_type": int(p[5] or 1),
             "text": kw.describe(p[6], int(p[5] or 1)),
             "raw": p[6]}
        groups.setdefault(m["uid"], []).append(m)

    handled = 0
    for uid, msgs in groups.items():
        trigger = msgs[-1]
        try:
            history = session_history(uid, trigger["id"], kefu_ids=kefu_ids)
            log("NEW uid=%s tourist=%s n=%d msg=%s" % (
                uid, trigger.get("is_tourist"), len(msgs), (trigger["text"] or "")[:50]))
            process_one(cfg, acfg, llm, uid, trigger, history, kefu_ids, stats)
            handled += 1
        except Exception as e:
            log("process ERROR uid=%s: %r" % (uid, e))
            audit({"uid": uid, "error": repr(e), "stage": "process_one"})

    nxt = max(maxid, mx)
    if nxt > last:
        kw.save_json(AI_LAST, nxt)
    return handled


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--test", nargs=2, metavar=("UID", "TEXT"))
    ap.add_argument("--live", action="store_true", help="临时以 live 模式跑（覆盖配置）")
    ap.add_argument("--release", metavar="UID", help="释放会话：让 AI 在该客户已有的真人回复之后恢复参与")
    ap.add_argument("--unrelease", metavar="UID", help="撤销释放，恢复 AI 让位")
    ap.add_argument("--release-list", action="store_true", help="查看当前已释放的会话")
    ap.add_argument("--hq-list", action="store_true", help="查看人工接管队列（转人工未接管的会话）")
    ap.add_argument("--hq-close", metavar="UID", help="人工销账：把该会话移出人工接管队列")
    ap.add_argument("--auto-list", action="store_true", help="查看当前 AI 自动接管的会话")
    ap.add_argument("--auto-clear", metavar="UID", help="撤掉 AI 接管标记，恢复 AI 让位（等真人接手）")
    a = ap.parse_args()

    cfg = kw.load_cfg()
    acfg = load_ai_cfg()
    if a.live:
        acfg["mode"] = "live"
    kefu_ids = kw.load_kefu_ids(cfg.get("db", "monkm"))
    llm = DeepSeek(os.path.join(AI_DIR, "deepseek.key"),
                   model=acfg.get("model", "deepseek-chat"),
                   base_url=acfg.get("base_url", "https://api.deepseek.com"),
                   timeout=int(acfg.get("timeout", 60)))

    if a.check:
        print("mode        =", acfg.get("mode"))
        print("model       =", acfg.get("model"))
        print("af_tier     =", af_tier(acfg), "(refresh=%ss)"
              % int(acfg.get("aftersale_refresh_sec", 600)))
        print("ai_auto     = %s (无人接手=%ss / 人工空闲=%ss / 接管后安抚间隔=%ss)"
              % ("on" if auto_enabled(acfg) else "off",
                 auto_sec(acfg, "auto_resume_no_takeover_sec"),
                 auto_sec(acfg, "auto_resume_idle_sec"),
                 auto_sec(acfg, "auto_resume_quiet_sec")))
        print("kefu_ids    =", sorted(kefu_ids))
        print("pause       =", os.path.exists(kw.PAUSE_FILE))
        print("last_id     =", open(AI_LAST).read().strip() if os.path.exists(AI_LAST) else "未初始化")
        print("ai_cfg      =", AI_CFG)
        print("key exists  =", os.path.exists(os.path.join(AI_DIR, "deepseek.key")))
        try:
            r = llm.chat([{"role": "user", "content": "回复两个字：连通"}], max_tokens=10)
            print("llm         = OK ->", (r.get("content") or "").strip()[:20])
        except Exception as e:
            print("llm         = FAIL ->", e)
        return

    if a.test:
        uid, text = a.test
        sess = resolve_session(uid, 0 if re.match(r"^\d+$", uid) else 1, 1)
        hist = session_history(uid, 10 ** 12, kefu_ids=kefu_ids)
        print("session =", json.dumps(sess, ensure_ascii=False))
        print("history =", json.dumps(hist[-6:], ensure_ascii=False))
        print("\n===== 售后分析卡（tier=%s） =====" % af_tier(acfg))
        print(json.dumps(aftersale.analyze(sess, text, af_order_sn(text), False),
                         ensure_ascii=False, indent=2))
        res = engine.decide(llm, sess, [{"from": h["from"], "msn": h["msn"]} for h in hist], text, acfg)
        print("\n===== 决策 =====")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if a.release:
        fl = do_release(a.release, kefu_ids)
        print("released uid=%s floor_id=%d  (id<=%d 的真人消息不再阻断 AI)" % (a.release, fl, fl))
        return

    if a.unrelease:
        d = release_map()
        d.pop(str(a.unrelease), None)
        kw.save_json(AI_RELEASE, d)
        auto_clear(a.unrelease)              # 手动收回 = 交回人工，AI 接管标记一并撤掉
        print("unreleased uid=%s  (恢复 AI 让位)" % a.unrelease)
        return

    if a.auto_list:
        d = auto_map()
        if not d:
            print("(当前没有 AI 自动接管的会话)")
            return
        for uid, e in sorted(d.items(), key=lambda x: x[1].get("ts", 0)):
            print("uid=%s 已接管%.0f分钟 kind=%s 说明=%s" % (
                uid, (time.time() - float(e.get("ts", time.time()))) / 60.0,
                e.get("kind"), e.get("note", "")))
        return

    if a.auto_clear:
        auto_clear(a.auto_clear)
        print("cleared uid=%s (AI 恢复让位，等真人接手)" % a.auto_clear)
        return

    if a.release_list:
        d = release_map()
        print(json.dumps(d, ensure_ascii=False, indent=2) if d else "(当前无已释放会话)")
        return

    if a.hq_list:
        d = hq_all()
        if not d:
            print("(人工接管队列为空)")
            return
        for uid, e in sorted(d.items(), key=lambda x: x[1].get("ts", 0)):
            print("uid=%s kind=%s 等待%.0f分钟 档位=%d 已回%d次 最后一句=%s" % (
                uid, e.get("kind"), (time.time() - float(e.get("ts", time.time()))) / 60.0,
                int(e.get("tier", 0)), int(e.get("replies", 0)), e.get("last_msg", "")))
        return

    if a.hq_close:
        print("closed" if hq_close(a.hq_close, "cli") else "队列中没有该会话")
        return

    stats = {"replied": 0, "transfer": 0, "send_fail": 0, "takeover": 0}
    log("=" * 60)
    log("kefu_ai v1.0 started (PID=%d, mode=%s, model=%s, pause=%s)" % (
        os.getpid(), acfg.get("mode"), acfg.get("model"), os.path.exists(kw.PAUSE_FILE)))

    if a.once:
        n = poll_once(cfg, acfg, llm, kefu_ids, stats)
        log("once done, handled=%d %s" % (n, stats))
        return

    last_cfg_read = time.time()
    last_wl_ka = 0.0
    while True:
        try:
            poll_once(cfg, acfg, llm, kefu_ids, stats)
        except Exception as e:
            log("LOOP ERROR: %r" % e)
        # 码支付登录态保活：每 30 分钟一次，让「一键补单」的会话别过期，
        # 人工完全不用管。撞到「同一帐号只能一人在线」（= 人工正在后台）就静默 2 小时，绝不打扰。
        now_ts = time.time()
        if now_ts - last_wl_ka >= 1800:
            last_wl_ka = now_ts
            try:
                from ai import weilan as _wl
                _wl.keepalive()
            except Exception as _e:
                log("weilan keepalive skip: %r" % _e)
        # 权限/参数热生效：每 30s 重读 ai/config.json（aftersale_tier 等改完即生效）。
        # mode 保留当前值（--live 覆盖不被热重读冲掉；运行中切模式只应来自人工显式操作）。
        now_ts = time.time()
        if now_ts - last_cfg_read >= 30:
            last_cfg_read = now_ts
            try:
                fresh = load_ai_cfg()
                if fresh:
                    fresh["mode"] = acfg.get("mode")
                    acfg.clear()
                    acfg.update(fresh)
                    log("ai config reloaded (tier=%s mode=%s)"
                        % (acfg.get("aftersale_tier"), acfg.get("mode")))
            except Exception as e:
                log("ai config reload fail: %r" % e)
        interval = int(acfg.get("poll_interval", 15))
        time.sleep(interval)


if __name__ == "__main__":
    main()
