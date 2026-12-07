# -*- coding: utf-8 -*-
"""panel_ops.py — 会话操作 / 急停 / 鉴权 / 操作口令 / 码支付登录态

S2 拆分（2026-10-17）：从 kefu_panel.py 整段搬出，**逻辑一字未改**。
以后要改这块直接改本文件，别再把代码堆回 kefu_panel.py（那边只留 HTTP 层）。
"""
import json
import os
import shutil
import datetime
import secrets
import time
from panel_common import (  # noqa: F401
    AI_AUTO, AI_CFG, AI_RELEASE, AI_SILENCE,
    AUTH_FILE, PAUSE_FILE, ST, kw,
)


# ---------------- 会话释放 / 撤回 ----------------

def _kefu_ids():
    try:
        cfg = kw.load_cfg()
        return sorted(kw.load_kefu_ids(cfg.get("db", "monkm")))
    except Exception:
        return []


def release_uid(uid):
    try:
        kefu_ids = _kefu_ids()
    except Exception:
        kefu_ids = []
    kefu_in = ",".join(["'%s'" % kw.esc(x) for x in kefu_ids]) or "''"
    out = kw.db_query("select ifnull(max(id),0) from xinmeng_kefu_log where uid in (%s) "
                      "and to_uid='%s' and msn_type=1" % (kefu_in, kw.esc(uid)))
    floor = 0
    try:
        if out:
            floor = int((out.strip().split("\n")[0] or "0").strip() or 0)
    except Exception:
        floor = 0
    d = kw.load_json(AI_RELEASE, {})
    if not isinstance(d, dict):
        d = {}
    d[str(uid)] = {"floor_id": floor, "at": kw.now_str(), "by": "panel"}
    kw.save_json(AI_RELEASE, d)
    s = kw.load_json(AI_SILENCE, {})
    if isinstance(s, dict) and str(uid) in s:
        s.pop(str(uid), None)
        kw.save_json(AI_SILENCE, s)
    _auto_del(uid)                       # 已是接管态，撤掉自动接管标记避免重复提示
    return True, "已释放 uid=%s，AI 恢复参与（水位 id=%d）" % (uid, floor)


def _auto_del(uid):
    d = kw.load_json(AI_AUTO, {})
    if isinstance(d, dict) and str(uid) in d:
        d.pop(str(uid), None)
        kw.save_json(AI_AUTO, d)


def unrelease_uid(uid):
    d = kw.load_json(AI_RELEASE, {})
    if isinstance(d, dict) and str(uid) in d:
        d.pop(str(uid), None)
        kw.save_json(AI_RELEASE, d)
        _auto_del(uid)                   # 交回人工
        return True, "已撤回释放 uid=%s（AI 恢复让位）" % uid
    return False, "该会话不在已释放列表"


# ---------------- 急停 / 模式 ----------------

def set_pause(on):
    try:
        if on:
            open(PAUSE_FILE, "a").close()
            return True, "已急停：AI 停止发送（仍在监听与审计）"
        if os.path.exists(PAUSE_FILE):
            os.remove(PAUSE_FILE)
        return True, "已恢复运行"
    except Exception as e:
        return False, "操作失败：%s" % e


def set_mode(mode):
    if mode not in ("shadow", "live"):
        return False, "模式只能是 shadow 或 live"
    try:
        with open(AI_CFG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        return False, "读取 ai/config.json 失败：%s" % e
    bak = AI_CFG + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        shutil.copy2(AI_CFG, bak)
        cfg["mode"] = mode
        with open(AI_CFG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写入失败：%s" % e
    return True, "已切换为 %s（备份 %s）。重启 kefu-ai 后生效" % (mode, os.path.basename(bak))


# ---------------- 鉴权 ----------------

def ensure_auth():
    d = kw.load_json(AUTH_FILE, None)
    if isinstance(d, dict) and d.get("user") and d.get("pass"):
        return d
    d = {"user": "kefu", "pass": secrets.token_urlsafe(9)}
    kw.save_json(AUTH_FILE, d)
    try:
        os.chmod(AUTH_FILE, 0o600)
    except Exception:
        pass
    return d


AUTH = ensure_auth()


# ---------------- 操作口令（资金类动作的独立第二因子） ----------------
# 登录口令是静态 Basic：浏览器会记住、脚本也会带，一旦泄露，任何人拿到就等于能点补单白嫖卡密。
# 所以「真的会发货 / 真的会吐卡密」的动作一律再要一次**操作口令**：
#   · 独立存放（state/ops_pass.json，600），**不复用登录口令**，也不能和登录口令相同
#   · 只存 PBKDF2 摘要 + 随机盐，明文不落盘、也不回传前端
#   · 未设置 → 这些动作全部拒绝（必须先到「设置 → 操作口令」设一个）
#   · 连续错 OPS_FAIL_MAX 次 → 锁定 OPS_LOCK_SEC 秒，防在线爆破
OPS_FILE = os.path.join(ST, "ops_pass.json")
OPS_FAIL_MAX = 5
OPS_FAIL_WIN = 600          # 失败计数窗口（秒）
OPS_LOCK_SEC = 900          # 触发上限后锁定（秒）
_OPS_FAILS = []
_OPS_LOCK_UNTIL = 0.0


def _ops_hash(pw, salt):
    import hashlib
    import binascii
    return binascii.hexlify(hashlib.pbkdf2_hmac(
        "sha256", str(pw).encode("utf-8"), str(salt).encode("utf-8"), 120000)).decode()


def ops_load():
    d = kw.load_json(OPS_FILE, None)
    return d if isinstance(d, dict) else {}


def ops_state():
    """给面板看的状态（是否设置 / 何时设置 / 是否被锁）。绝不回传口令本身。"""
    d = ops_load()
    now = time.time()
    left = int(_OPS_LOCK_UNTIL - now)
    return {"set": bool(d.get("hash") and d.get("salt")),
            "set_at": str(d.get("set_at") or ""),
            "locked": left > 0,
            "lock_left_sec": max(0, left),
            "fails": len([t for t in _OPS_FAILS if now - t < OPS_FAIL_WIN]),
            "max_fails": OPS_FAIL_MAX}


def ops_check(pw):
    """校验操作口令 → (ok, 提示)。失败会累计，达上限即锁定。"""
    global _OPS_LOCK_UNTIL
    now = time.time()
    if now < _OPS_LOCK_UNTIL:
        return False, "操作口令已锁定（还有 %d 分钟），请稍后再试" % max(1, int((_OPS_LOCK_UNTIL - now) // 60) + 1)
    d = ops_load()
    if not (d.get("hash") and d.get("salt")):
        return False, "还没设置操作口令，请先到「设置 → 操作口令」设一个（资金类操作的第二道锁）"
    pw = str(pw or "")
    if not pw:
        return False, "需要输入操作口令"
    ok = False
    try:
        import hmac
        ok = hmac.compare_digest(_ops_hash(pw, d.get("salt")), str(d.get("hash")))
    except Exception:
        ok = False
    if ok:
        del _OPS_FAILS[:]
        return True, ""
    _OPS_FAILS.append(now)
    _OPS_FAILS[:] = [t for t in _OPS_FAILS if now - t < OPS_FAIL_WIN]
    if len(_OPS_FAILS) >= OPS_FAIL_MAX:
        del _OPS_FAILS[:]
        _OPS_LOCK_UNTIL = now + OPS_LOCK_SEC
        return False, "操作口令连续错 %d 次，已锁定 %d 分钟" % (OPS_FAIL_MAX, OPS_LOCK_SEC // 60)
    return False, "操作口令不正确（还可试 %d 次）" % (OPS_FAIL_MAX - len(_OPS_FAILS))


def ops_set(old_pass, new_pass):
    """首次设置（还没有时 old 可留空）或改口令（必须带旧口令）。"""
    d = ops_load()
    has = bool(d.get("hash") and d.get("salt"))
    if has:
        okk, msg = ops_check(old_pass)
        if not okk:
            return False, msg
    np_ = str(new_pass or "").strip()
    if len(np_) < 6:
        return False, "操作口令至少 6 位"
    if np_ == str(AUTH.get("pass") or ""):
        return False, "操作口令不能和登录密码相同（否则第二道锁形同虚设）"
    salt = secrets.token_hex(16)
    nd = {"salt": salt, "hash": _ops_hash(np_, salt),
          "set_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    try:
        kw.save_json(OPS_FILE, nd)
        os.chmod(OPS_FILE, 0o600)
    except Exception as e:
        return False, "保存失败：%s" % str(e)[:120]
    del _OPS_FAILS[:]
    return True, "操作口令已%s，登录密码不受影响" % ("更新" if has else "设置")


def ops_gate(b):
    """资金类动作统一闸门：返回 (ok, 错误提示)。ok 时错误提示为 ''。"""
    ok, msg = ops_check((b or {}).get("ops_pass"))
    return ok, msg


def _ops_rc(st=None):
    """操作口令被拒的原因 → 机器可读回执 {"state":.., "lock_min":..}。

    state 三态：
      not_set  还没设操作口令（拿不到状态也落这一支——不引导用户继续试口令，更安全）
      locked   已锁定，lock_min 是剩余分钟（向上取整）
      wrong    口令不对 / 没填 / 未知原因
    手机指挥台照这个回执决定「弹口令框 / 提示等待 / 提示先去 PC 面板设置」，
    绝不自己解析中文文案（两端口径会漂）。ops_state() 抛异常时降级 wrong，不冒泡 500。
    """
    try:
        s = st if isinstance(st, dict) else ops_state()
    except Exception:
        return {"state": "wrong", "lock_min": 0}
    if not s.get("set"):
        return {"state": "not_set", "lock_min": 0}
    if s.get("locked"):
        try:
            left = int(s.get("lock_left_sec") or 0)
        except Exception:
            left = 0
        if left < 0:
            left = 0
        return {"state": "locked", "lock_min": int(-(-left // 60))}
    return {"state": "wrong", "lock_min": 0}


# ---------------- 码支付登录态（给面板红点用） ----------------
# kefu_ai 进程里的 weilan.keepalive 每 30 分钟探一次，结果落到 state/weilan_status.json。
# 面板**只读这个文件**——绝不能自己发请求去探活：码支付「同一帐号同一时刻只能一人在线」，
# 面板一探活就会把正在后台干活的人踢下线。
WL_STATUS = os.path.join(ST, "weilan_status.json")
WL_STALE_MIN = 45          # 超过这么久没探过 → 状态未知，按「不可用」亮红点


def wl_status():
    d = kw.load_json(WL_STATUS, None)
    d = d if isinstance(d, dict) else {}
    ts = float(d.get("ts") or 0)
    age = int((time.time() - ts) // 60) if ts else -1
    ok_ = bool(d.get("ok"))
    quiet = bool(d.get("quiet"))
    stale = (age < 0) or (age > WL_STALE_MIN)
    usable = bool(ok_ and not stale)
    if quiet:
        level = "wn"          # 人工正在用码支付后台：不是故障，但此刻补单会踢人
    elif not usable:
        level = "bad"
    else:
        level = "ok"
    return {"ok": ok_, "detail": str(d.get("detail") or ""),
            "at": str(d.get("at") or ""), "age_min": age,
            "quiet": quiet, "quiet_left_min": int(d.get("quiet_left_min") or 0),
            "stale": stale, "usable": usable, "level": level}
