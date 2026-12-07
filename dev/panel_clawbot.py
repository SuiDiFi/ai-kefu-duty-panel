# -*- coding: utf-8 -*-
"""clawbot（微信机器人）推送状态与授权管理（2026-10-25）

为什么要有这个模块：
  clawbot 是老板接收告警/日报的微信通道。它一旦失效（ret -2 prepare failed），
  所有推送（值守台告警、AI 转人工、售后日报）都会静默失败——而恢复方式偏偏需要
  **人工在手机微信给 bot 发一条消息**（35 秒内）再跑 --acquire。
  以前只能登服务器敲命令，现在做进面板，点按钮 + 发微信即可自愈。

## 故障与恢复对照表

| 现象 | 原因 | 面板操作 |
|---|---|---|
| ret -2 prepare failed | 服务端 context 失效 | 「重新授权」→ 35 秒内手机给 bot 发消息 → 自动重试获取 |
| 凭证不可读 / 未配置 | credentials.json 缺少 botToken | 「更新凭证」粘贴 bot_id:secret |
| botToken 陈旧（secret 轮转） | iLink 侧换过密钥 | 「重新同步凭证」(--resync) |
| 频繁失败后不推送 | 失败保护进入 30 分钟冷静期 | 等冷却结束，或修好凭证后「测试推送」验证 |

## 安全

· 写凭证必须过**操作口令**（路由层 ops_gate）
· botToken 格式校验：必须是 "bot_id:secret" 形式（含冒号）
· 凭证文件强制 0600，**任何情况下不把 token 写进日志**（只记 bot_id 前缀与长度）
· 所有操作记审计（kefu_action.audit）
"""

import json
import os
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = HERE

CRED_PATH = "/root/.workbuddy/wechat-clawbot-push/credentials.json"
SCRIPT = os.path.join(HERE, "clawbot", "wechat_clawbot_push_mcp.py")
PY = "python3"

# 允许的超时（秒）
T_ACQUIRE = 70
T_RESYNC = 60
T_TEST = 70


def _run_script(arg, text=None, timeout=70):
    """跑推送脚本的一个子命令，返回 (ok, 输出文本)。"""
    if not os.path.exists(SCRIPT):
        return False, "推送脚本不存在：%s" % SCRIPT
    cmd = [PY, SCRIPT, arg]
    if text is not None:
        cmd.append(text)
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, cwd=BASE)
        out = (p.stdout or b"").decode("utf-8", "ignore").strip()
        ok = (p.returncode == 0) and ("[FAIL]" not in out) and ("ret -2" not in out)
        return bool(ok), out[:600]
    except subprocess.TimeoutExpired:
        return False, "执行超时（%ss）" % timeout
    except Exception as e:
        return False, "执行异常：%s" % str(e)[:150]


def _cred_status():
    """凭证可读性与 bot_id（脱敏，绝不返回 secret）。"""
    info = {"exists": False, "readable": False, "has_token": False,
            "bot_id": "", "detail": ""}
    if not os.path.exists(CRED_PATH):
        info["detail"] = "凭证文件不存在：%s" % CRED_PATH
        return info
    info["exists"] = True
    try:
        with open(CRED_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            tok = str(d.get("botToken") or "")
            info["readable"] = True
            if tok and ":" in tok:
                info["has_token"] = True
                info["bot_id"] = tok.split(":", 1)[0]
            else:
                info["detail"] = "botToken 为空或格式不对（应为 bot_id:secret）"
        else:
            info["detail"] = "凭证文件不是 JSON 对象"
    except Exception as e:
        info["detail"] = "读取失败：%s" % str(e)[:120]
    return info


def last_digest():
    """最近一次售后 AI 日报（2026-10-26）。

    为什么要有：clawbot 的会话 token 大约**1 天就失效**（实测 10-25 恢复、
    10-26 09:30 又 ret -2），必须老板每天给机器人发条微信才能续。
    所以日报不能只靠微信推 —— 这里把已落地的日报读出来，面板里直接看，
    推送成功与否都不影响内容送达。
    """
    import glob
    out = {"ok": True, "has": False}
    try:
        fs = sorted(glob.glob(os.path.join(BASE, "state", "aftersale_digest_*.txt")))
        if not fs:
            return out
        fp = fs[-1]
        with open(fp, encoding="utf-8") as f:
            txt = f.read()
        st = {}
        try:
            with open(os.path.join(BASE, "state", "aftersale_push.json"),
                      encoding="utf-8") as f:
                st = json.load(f) or {}
        except Exception:
            st = {}
        out.update({
            "has": True, "file": os.path.basename(fp),
            "text": txt[:4000],
            "pushed": bool(st.get("pushed")),
            "at": st.get("at") or time.strftime("%Y-%m-%d %H:%M",
                                               time.localtime(os.path.getmtime(fp))),
            "detail": st.get("detail") or "",
            "count": st.get("count"),
        })
    except Exception as e:
        out["error"] = str(e)[:120]
    return out


def repush_digest():
    """重新推一次今天的日报（推不出去也不影响面板查看）。"""
    try:
        import panel_aftersale_ai as AA
        r = AA.push_daily(force=True)
        return bool(r.get("ok")), str(r.get("detail") or "")[:300]
    except Exception as e:
        return False, "重推失败：%s" % str(e)[:150]


def _health_path():
    d = os.path.join(BASE, "state")
    try:
        if not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, "clawbot_health.json")


def _load_health():
    try:
        with open(_health_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_health(d):
    try:
        with open(_health_path(), "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception:
        pass


def status():
    """综合状态：凭证 + token 年龄 + 推送通道健康。"""
    out = {"at": time.strftime("%Y-%m-%d %H:%M:%S")}
    out["凭证"] = _cred_status()

    # token 年龄（来自脚本自身的 --status）
    ok, txt = _run_script("--status", timeout=40)
    out["脚本"] = {"可执行": os.path.exists(SCRIPT), "输出": txt}
    out["token"] = {"has_token": None, "age_days": None, "near_expiry": None}
    if "已绑定 token:" in txt:
        try:
            line = [x for x in txt.split("\n") if "已绑定 token:" in x][0]
            part = line.split("已绑定 token:")[1]
            out["token"]["has_token"] = "True" in part.split("|")[0]
            out["token"]["age_days"] = part.split("缓存天数:")[1].split("|")[0].strip()
            out["token"]["near_expiry"] = "True" in part.split("临近失效:")[1]
        except Exception:
            pass

    # 推送通道（clawbot_push.status：失败次数/冷却/暂停）
    try:
        import clawbot_push as P
        st = P.status()
        out["通道"] = {
            "enabled": bool(st.get("enabled")),
            "暂停": bool(st.get("pause")),
            "冷却中": bool(st.get("in_cooldown")),
            "失败次数": int(st.get("fails") or 0),
            "最后失败": "",
        }
        # 最近一次推送结果（不记 token）
        try:
            import io
            tail = ""
            for lf in (os.path.join(BASE, "logs", "clawbot_push.log"),):
                if os.path.exists(lf):
                    with io.open(lf, encoding="utf-8", errors="ignore") as f:
                        tail = "\n".join(f.readlines()[-3:]).strip()
            out["通道"]["最后失败"] = tail[:300]
        except Exception:
            pass
    except Exception as e:
        out["通道"] = {"error": "clawbot_push 不可用：%s" % str(e)[:120]}

    # ---- 掉线检测（2026-10-28）----
    # ⚠️ 关键事实：context_token **只能靠入站消息刷新**，长轮询续不了期。
    #    实测：保活守护每 3 分钟 getupdates 持续跑，token 到 1.1 天照样 ret -2。
    #    所以纯推送型 bot 必然周期性掉线 —— 那就必须能在**面板里**看到
    #    「已掉线多久」，而不是静默失败（告警绝不能只依赖微信本身）。
    ch = out.get("通道") or {}
    fails = int(ch.get("失败次数") or 0)
    cooling = bool(ch.get("冷却中"))
    push_bad = bool(fails > 0 or cooling)

    # ---- 命令通道（收发消息）＝ daemon 看门狗心跳 ----
    # ⚠️ 2026-10-29 老板发现「面板显示掉线，但发售后能收到」——
    #    旧判定把**推送子进程的失败计数**当成了掉线依据。而实际收发走的是
    #    daemon 常驻长轮询，它每轮成功都会刷 HEARTBEAT_FILE（daemon 里
    #    「看门狗心跳」）。心跳新鲜 = 收发正常，这才配叫「在线」；
    #    主动推送失败是另一回事，单独报黄条，不冒充掉线。
    beat = os.path.join(BASE, "state", "clawbot_heartbeat.json")
    beat_age = 9e9
    try:
        beat_age = time.time() - os.path.getmtime(beat)
    except Exception:
        pass
    cmd_online = bool(beat_age < 600)          # 10 分钟内有轮询 = 收发在线
    online = bool(cmd_online
                  and (out.get("凭证") or {}).get("has_token")
                  and not ch.get("error"))

    h = _load_health()
    now = time.time()
    if online:
        h.pop("down_since", None)
    elif not h.get("down_since"):
        h["down_since"] = now
    h["online"] = online
    _save_health(h)
    ds = h.get("down_since")
    out["健康"] = {
        "online": online,
        "cmd_online": cmd_online,
        "beat_age_min": round(beat_age / 60.0, 1) if beat_age < 9e8 else None,
        "push_bad": push_bad,
        "down_since": time.strftime("%m-%d %H:%M", time.localtime(ds)) if ds else "",
        "down_hours": round((now - ds) / 3600.0, 1) if ds else 0,
    }
    return out


def save_token(token):
    """写入 botToken（bot_id:secret），强制 0600。调用前必须已过操作口令。"""
    tok = str(token or "").strip()
    if not tok:
        return False, "凭证为空"
    if ":" not in tok:
        return False, "格式不对：应为 bot_id:secret（中间有冒号）"
    bid = tok.split(":", 1)[0].strip()
    if not bid:
        return False, "bot_id 为空"
    data = {}
    if os.path.exists(CRED_PATH):
        try:
            with open(CRED_PATH, encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict):
                data = old
        except Exception:
            pass                     # 读不到就当空文件，下面整体覆盖写入
    try:
        d = os.path.dirname(CRED_PATH)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        data["botToken"] = tok
        with open(CRED_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(CRED_PATH, 0o600)
        except Exception:
            pass
        # 审计：只记 bot_id 与长度，绝不记 secret
        try:
            import kefu_action as ka
            ka.audit({"op": "clawbot_save_token", "by": "panel", "via": "面板",
                      "ok": True, "detail": "bot_id=%s len=%d" % (bid[:24], len(tok))})
        except Exception:
            pass
        return True, "凭证已保存（bot_id=%s，长度 %d）" % (bid[:24], len(tok))
    except Exception as e:
        return False, "写入失败：%s" % str(e)[:150]


def acquire():
    """重新获取 context_token。

    ⚠️ 前提：35 秒内手机微信给 bot 发过一条消息，否则拿不到。
    面板会连续重试（前端轮询），所以这里只跑一次并返回清晰提示。
    """
    ok, txt = _run_script("--acquire", timeout=T_ACQUIRE)
    if ok:
        reset_fail()      # 授权成功 = 通道已恢复，清掉之前的失败冷静期
    try:
        import kefu_action as ka
        ka.audit({"op": "clawbot_acquire", "by": "panel", "via": "面板",
                  "ok": bool(ok), "detail": txt[:160]})
    except Exception:
        pass
    return ok, txt


def resync():
    """用 iLink 游标里的 botToken 刷新 credentials.json（secret 轮转后自愈）。"""
    ok, txt = _run_script("--resync", timeout=T_RESYNC)
    try:
        import kefu_action as ka
        ka.audit({"op": "clawbot_resync", "by": "panel", "via": "面板",
                  "ok": bool(ok), "detail": txt[:160]})
    except Exception:
        pass
    return ok, txt


def reset_fail():
    """清零「连续失败」计数与冷静期。

    ⚠️ 为什么必须有：`clawbot_push.push()` 在失败达上限后会进入 30 分钟冷静期，
    期内**直接跳过**不发（返回 False）。而本模块的「测试推送 / 重新授权」是
    绕过 push() 直接调脚本的，成功也不会计数清零 ——
    结果就是「你授权成功、测试也成功，但日报仍报推送失败」（2026-10-26 真实故障）。
    所以凡是**确认通道可用**的动作（授权成功、测试成功）都要调一次这里。
    """
    try:
        import clawbot_push as P
        P._note_result(True)          # ok=True 分支会把 fails/cool_until 归零
        return True
    except Exception:
        return False


def test_push(text=None):
    """推送一条测试消息，验证通道是否真的通。"""
    msg = str(text or "值守台测试推送").strip()[:120]
    ok, txt = _run_script("--test", msg, timeout=T_TEST)
    if ok:
        reset_fail()                  # 测通了就说明通道能发，清掉冷静期
    try:
        import kefu_action as ka
        ka.audit({"op": "clawbot_test", "by": "panel", "via": "面板",
                  "ok": bool(ok), "detail": txt[:160]})
    except Exception:
        pass
    return ok, txt
