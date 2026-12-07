# -*- coding: utf-8 -*-
"""panel_cfg.py — 模型接口 / AI 售后权限 / 人工接管自动判断

S2 拆分（2026-10-17）：从 kefu_panel.py 整段搬出，**逻辑一字未改**。
以后要改这块直接改本文件，别再把代码堆回 kefu_panel.py（那边只留 HTTP 层）。
"""
import json
import os
import shutil
import datetime
from panel_common import (  # noqa: F401
    AI_CFG, BASE,
)


# ---------------- 模型接口配置 ----------------
# 三个大模型接口：DeepSeek(主模型) / 智谱(视觉) / 火山方舟(备用，密钥占位)
# 参数写 ai/config.json（kefu_ai 每次 load_cfg 都读盘 → 改完下一次对话即生效，不用重启）；
# 密钥单独放文件、权限 600，页面只回传掩码，掩码原样带回表示不修改。
AI_DIR = os.path.join(BASE, "ai")
# ⚠️ 别用 kw.load_cfg()：它读的是 BASE/config.json（kefu_watch 自己的），AI 配置在 ai/config.json
MODEL_DEFS = [
    {"id": "deepseek", "name": "DeepSeek", "role": "主模型 · 文本对话与工具调用",
     "section": None, "key_file": "deepseek.key",
     "def_base": "https://api.deepseek.com", "def_model": "deepseek-chat", "def_timeout": 60},
    {"id": "zhipu", "name": "智谱 GLM", "role": "图片识别 · 客户发来的截图",
     "section": "vision", "key_file": "vision.key",
     "def_base": "https://open.bigmodel.cn/api/paas/v4", "def_model": "glm-4v-flash",
     "def_timeout": 45},
    {"id": "volc", "name": "火山方舟", "role": "备用大模型接口 · 密钥为占位符，填真实密钥后才能启用",
     "section": "volc", "key_file": "volc.key", "def_enabled": False,
     "def_base": "https://ark.cn-beijing.volces.com/api/v3", "def_model": "", "def_timeout": 60},
]
_MODEL_BY_ID = dict((d["id"], d) for d in MODEL_DEFS)


def _is_placeholder(s):
    t = str(s or "").strip()
    return (not t) or ("PLACEHOLDER" in t.upper()) or ("占位" in t)


def _key_mask(s):
    t = str(s or "").strip()
    if _is_placeholder(t):
        return ""
    if len(t) <= 10:
        return t[0] + "****"
    return t[:6] + "****" + t[-4:]


def _key_read(d):
    p = os.path.join(AI_DIR, d["key_file"])
    try:
        with open(p, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _ai_cfg():
    try:
        with open(AI_CFG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def models_get():
    cfg = _ai_cfg()
    items = []
    for d in MODEL_DEFS:
        sec = cfg.get(d["section"]) if d["section"] else cfg
        sec = sec if isinstance(sec, dict) else {}
        k = _key_read(d)
        items.append({
            "id": d["id"], "name": d["name"], "role": d["role"],
            "key_file": "ai/" + d["key_file"],
            "enabled": bool(sec.get("enabled", d.get("def_enabled", True))),
            "base_url": sec.get("base_url") or d["def_base"],
            "model": sec.get("model") or ("" if d["id"] == "volc" else d["def_model"]),
            "timeout": sec.get("timeout") or d["def_timeout"],
            "key_set": not _is_placeholder(k),
            "key_mask": _key_mask(k),
            "placeholder": _is_placeholder(k),
        })
    return {"items": items}


def model_save(pid, enabled, base_url, model, timeout, api_key):
    d = _MODEL_BY_ID.get(str(pid or ""))
    if not d:
        return False, "未知接口"
    cfg = _ai_cfg()
    if not cfg:
        return False, "读配置失败：ai/config.json 读不到或不是合法 JSON"
    bak = AI_CFG + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        shutil.copy2(AI_CFG, bak)
    except Exception:
        pass
    if d["section"]:
        sec = cfg.get(d["section"])
        if not isinstance(sec, dict):
            sec = {}
        cfg[d["section"]] = sec
    else:
        sec = cfg
    sec["enabled"] = bool(enabled)
    if str(base_url or "").strip():
        sec["base_url"] = str(base_url).strip().rstrip("/")
    sec["model"] = str(model or "").strip()
    try:
        sec["timeout"] = int(timeout or d["def_timeout"])
    except Exception:
        sec["timeout"] = d["def_timeout"]
    wrote_key = False
    ak = str(api_key or "").strip()
    if ak and "****" not in ak:                       # 掩码原样带回 = 不修改
        if _is_placeholder(ak):
            return False, "密钥不能是占位符，请填真实密钥"
        p = os.path.join(AI_DIR, d["key_file"])
        try:
            with open(p, "w", encoding="utf-8") as f:
                f.write(ak + "\n")
            os.chmod(p, 0o600)
            wrote_key = True
        except Exception as e:
            return False, "写密钥失败：" + str(e)[:120]
    try:
        with open(AI_CFG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写配置失败：" + str(e)[:120]
    tail = "，密钥已更新" if wrote_key else ""
    if d["id"] == "volc" and not wrote_key:
        tail += "（火山密钥仍是占位符，填真实密钥后才能启用）"
    return True, "已保存「%s」%s。参数热生效，AI 下一次对话即用新配置" % (d["name"], tail)


# ---------------- AI 售后权限（ai/config.json: aftersale_tier） ----------------
# 三档，与 kefu_ai.af_tier() / af_enabled() 同源同键（它每 30s 热重读 → 改完即生效）：
#   conservative  保守：只把决策包随待办交给人工，AI 不主动执行任何售后动作
#   auto          自动：替代品四项护栏全过且非投诉时，AI 直接推送换货
#   off           关闭：整个售后分析卡链路关闭，退回纯闸门行为
AF_TIERS = [
    ("conservative", "保守", "决策包随待办交给人工看，AI 不主动执行任何售后动作"),
    ("auto", "自动", "决策包交给人工的同时，替代品四项护栏全过、且非投诉时 AI 直接换货"),
    ("off", "关闭", "整个售后分析卡链路关闭，退回纯闸门行为（待办上不再挂决策包）"),
]
_AF_TIER_IDS = set(t[0] for t in AF_TIERS)
_AF_TIER_CN = dict((t[0], t[1]) for t in AF_TIERS)


def af_tier_get():
    cfg = _ai_cfg()
    t = str(cfg.get("aftersale_tier") or "conservative").strip()
    if t not in _AF_TIER_IDS:
        # 空/未配置按保守（与 kefu_ai 默认值一致）；写了别的怪值按关闭（kefu_ai 也是这个语义）
        t = "conservative" if not t else "off"
    try:
        ref = int(cfg.get("aftersale_refresh_sec", 600) or 600)
    except Exception:
        ref = 600
    return {"tier": t, "refresh_sec": ref,
            "options": [{"id": a, "name": b, "desc": c} for a, b, c in AF_TIERS]}


def af_tier_set(tier):
    """只改 aftersale_tier 这一个键，ai/config.json 其余内容原样保留。"""
    t = str(tier or "").strip()
    if t not in _AF_TIER_IDS:
        return False, "未知档位：%s" % t[:20]
    cfg = _ai_cfg()
    if not cfg:
        return False, "读配置失败：ai/config.json 读不到或不是合法 JSON"
    bak = AI_CFG + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        shutil.copy2(AI_CFG, bak)
    except Exception:
        pass
    cfg["aftersale_tier"] = t
    try:
        with open(AI_CFG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写配置失败：%s" % str(e)[:120]
    return True, "售后权限已切到「%s」，AI 下一次对话即生效" % _AF_TIER_CN[t]


# ---------------- 人工接管自动判断（ai/config.json: auto_resume_*） ----------------
# 与 kefu_ai.auto_enabled()/auto_sec() 同源同键（主循环每 30s 热重读 → 改完即生效）：
#   ① 转人工后真人久久没接手 -> 到点 AI 收回会话自己回，待办仍留给人工；
#   ② 真人接手回复过但之后一直没再说话 -> 到点自动释放（等同人工点「释放」）。
# 真人一回复即重新接管，不需要人工做任何操作。
# ⚠ 单位：ai/config.json 里这几个键存的是**秒**（kefu_ai.auto_sec 按秒判定），
#   但界面上一切用**分钟**（人看得懂）。换算只在这一层做，前端与 kefu_ai 都不换算。
#   lo / hi 是**分钟**上下限（1 分钟 ~ 24 小时）。
AUTO_KEYS = [
    ("auto_resume_no_takeover_sec", "无人接手", "转人工后真人一直没回复，AI 等这么久就接管", 1, 1440),
    ("auto_resume_idle_sec", "人工空闲", "真人接手回复过、之后一直没再说话，超过这么久交还 AI", 1, 1440),
    ("auto_resume_quiet_sec", "安抚间隔", "接管态下客户连续追问时，安抚话术的最小间隔（防刷屏）", 1, 1440),
]
AUTO_SEC_DEFAULTS = {k: 300 for k, _n, _d, _lo, _hi in AUTO_KEYS}      # 秒；= 5 分钟
AUTO_DEFAULT_MIN = 5                                                  # 分钟；供界面提示


def _sec2min(sec):
    """秒 → 分钟（向上取整，至少 1，避免 90 秒显示成 1 分钟但其实不到）。"""
    try:
        n = int(sec)
    except Exception:
        return AUTO_DEFAULT_MIN
    if n <= 0:
        return AUTO_DEFAULT_MIN
    return max(1, (n + 59) // 60)


def ai_auto_get():
    cfg = _ai_cfg()
    v = cfg.get("auto_resume_enabled", True)
    if isinstance(v, bool):
        en = v
    else:
        en = str(v).strip().lower() not in ("false", "0", "off", "no", "关闭")
    opts = []
    for k, name, desc, lo, hi in AUTO_KEYS:
        # 配置里是秒 → 界面统一给分钟
        opts.append({"key": k, "name": name, "desc": desc,
                     "value": _sec2min(cfg.get(k, AUTO_SEC_DEFAULTS[k])),
                     "min": lo, "max": hi})
    return {"enabled": bool(en), "items": opts,
            "unit": "min", "default_min": AUTO_DEFAULT_MIN}


def ai_auto_set(enabled=None, secs=None):
    """只改 auto_resume_* 这几键，ai/config.json 其余内容原样保留。"""
    cfg = _ai_cfg()
    if not cfg:
        return False, "读配置失败：ai/config.json 读不到或不是合法 JSON"
    secs = secs if isinstance(secs, dict) else {}
    changed = []
    if enabled is not None:
        cfg["auto_resume_enabled"] = bool(enabled)
        changed.append("总开关=%s" % ("开" if enabled else "关"))
    for k, name, _d, lo, hi in AUTO_KEYS:
        if k not in secs:
            continue
        try:
            v = int(secs.get(k))          # 界面给的是分钟
        except Exception:
            return False, "「%s」要填分钟数" % name
        if v < lo or v > hi:
            return False, "「%s」要在 %d~%d 分钟之间" % (name, lo, hi)
        cfg[k] = v * 60                   # 落盘换成秒（kefu_ai 按秒判定）
        changed.append("%s=%d分钟" % (name, v))
    if not changed:
        return False, "没有要改的内容"
    bak = AI_CFG + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        shutil.copy2(AI_CFG, bak)
    except Exception:
        pass
    try:
        with open(AI_CFG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写配置失败：%s" % str(e)[:120]
    return True, "已更新「%s」，AI 下一次对话即生效" % "、".join(changed)
