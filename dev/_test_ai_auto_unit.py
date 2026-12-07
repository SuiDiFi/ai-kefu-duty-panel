#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""接管自动判断 · 单位口径与读写单测（面板后端）

重点：ai/config.json 里 auto_resume_* 存的是**秒**（kefu_ai 按秒判定），
      但 /api/ai_auto 对界面一律用**分钟**。换算只在面板后端做。
      曾经因为不换算 → 界面显示「300 分钟」（其实 5 分钟），
      且填「5」会存成 5 秒 → AI 立刻接管。这个测试就是锁死这条契约。

不碰 MySQL / 网络；kw 桩化到临时目录。
"""
import io
import contextlib
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))

TMP = tempfile.mkdtemp(prefix="kefu_panel_auto_")
os.makedirs(os.path.join(TMP, "ai"), exist_ok=True)
os.makedirs(os.path.join(TMP, "state"), exist_ok=True)
CFG = os.path.join(TMP, "ai", "config.json")


def write_cfg(d):
    with open(CFG, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def read_cfg():
    with open(CFG, "r", encoding="utf-8") as f:
        return json.load(f)


# --- 桩 kefu_watch ---
kw = types.ModuleType("kefu_watch")
kw.BASE = TMP
kw.ST_DIR = os.path.join(TMP, "state")
kw.PAUSE_FILE = os.path.join(kw.ST_DIR, "pause")
kw.EVT_DIR = os.path.join(TMP, "events")
kw.now_str = lambda: "2026-10-16 12:00:00"
kw.load_json = lambda p, d: d
kw.save_json = lambda p, d: None
kw.db_query = lambda sql, db="monkm": ""
kw.load_cfg = lambda: {"db": "monkm"}
os.makedirs(kw.ST_DIR, exist_ok=True)
sys.modules["kefu_watch"] = kw
# kefu_action / kefu_learn 只被顶层 import，本用例用不到 → 空桩
for _m in ("kefu_action", "kefu_learn"):
    _stub = types.ModuleType(_m)
    setattr(_stub, "__getattr__", lambda n: (lambda *a, **k: None))
    sys.modules[_m] = _stub

sys.path.insert(0, HERE)
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    import kefu_panel_v4 as P       # noqa: E402

P.AI_CFG = CFG                      # 指到临时配置

PASS = FAIL = 0
FAILS = []


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append("%s | %s" % (name, extra))
        print("FAIL %s %s" % (name, extra))


BASE_CFG = {
    "enabled": True, "mode": "live", "model": "deepseek-chat",
    "aftersale_tier": "conservative",
    "auto_resume_enabled": True,
    "auto_resume_no_takeover_sec": 300,
    "auto_resume_idle_sec": 300,
    "auto_resume_quiet_sec": 300,
}

# ---------- 组A：_sec2min 纯函数 ----------
check("A1 300 秒 = 5 分钟", P._sec2min(300) == 5, P._sec2min(300))
check("A2 60 秒 = 1 分钟", P._sec2min(60) == 1)
check("A3 90 秒向上取整 = 2", P._sec2min(90) == 2, P._sec2min(90))
check("A4 61 秒向上取整 = 2", P._sec2min(61) == 2)
check("A5 600 秒 = 10 分钟", P._sec2min(600) == 10)
check("A6 86400 秒 = 1440 分钟", P._sec2min(86400) == 1440)
check("A7 0 回落默认 5", P._sec2min(0) == 5)
check("A8 负数回落默认 5", P._sec2min(-10) == 5)
check("A9 非数字回落默认 5", P._sec2min("abc") == 5)
check("A10 None 回落默认 5", P._sec2min(None) == 5)

# ---------- 组B：GET 把秒读成分钟 ----------
write_cfg(dict(BASE_CFG))
g = P.ai_auto_get()
check("B1 enabled 透出", g.get("enabled") is True)
check("B2 三项齐全", len(g.get("items") or []) == 3, len(g.get("items") or []))
check("B3 单位声明 min", g.get("unit") == "min")
check("B4 默认值提示 5", g.get("default_min") == 5)
by = {x["key"]: x for x in g["items"]}
check("B5 无人接手 300 秒 -> 5 分钟", by["auto_resume_no_takeover_sec"]["value"] == 5,
      by["auto_resume_no_takeover_sec"])
check("B6 人工空闲 300 秒 -> 5 分钟", by["auto_resume_idle_sec"]["value"] == 5)
check("B7 安抚间隔 300 秒 -> 5 分钟", by["auto_resume_quiet_sec"]["value"] == 5)
check("B8 min/max 是分钟", by["auto_resume_idle_sec"]["min"] == 1
      and by["auto_resume_idle_sec"]["max"] == 1440)
check("B9 不再回显 300", all(x["value"] != 300 for x in g["items"]))

# 自定义值：120 秒 -> 2 分钟
write_cfg(dict(BASE_CFG, auto_resume_idle_sec=120))
g = P.ai_auto_get()
by = {x["key"]: x for x in g["items"]}
check("B10 120 秒 -> 2 分钟", by["auto_resume_idle_sec"]["value"] == 2, by["auto_resume_idle_sec"])

# 缺键走默认
write_cfg({"enabled": True})
g = P.ai_auto_get()
by = {x["key"]: x for x in g["items"]}
check("B11 缺键回落 5 分钟", all(x["value"] == 5 for x in g["items"]), by)
check("B12 缺开关默认开", g.get("enabled") is True)
# 脏值
write_cfg(dict(BASE_CFG, auto_resume_idle_sec="xyz"))
g = P.ai_auto_get()
by = {x["key"]: x for x in g["items"]}
check("B13 脏值回落 5 分钟", by["auto_resume_idle_sec"]["value"] == 5, by["auto_resume_idle_sec"])

# ---------- 组C：POST 把分钟写成秒 ----------
write_cfg(dict(BASE_CFG))
ok, detail = P.ai_auto_set(secs={"auto_resume_no_takeover_sec": 3})
check("C1 保存成功", ok is True, detail)
check("C2 落盘是秒 180", read_cfg()["auto_resume_no_takeover_sec"] == 180,
      read_cfg().get("auto_resume_no_takeover_sec"))
check("C3 回执说分钟", "3分钟" in detail, detail)
check("C4 其它键不动", read_cfg()["auto_resume_idle_sec"] == 300)
check("C5 非 auto 键保留", read_cfg()["aftersale_tier"] == "conservative")

P.ai_auto_set(secs={"auto_resume_idle_sec": 5})
check("C6 5 分钟 -> 300 秒", read_cfg()["auto_resume_idle_sec"] == 300,
      read_cfg().get("auto_resume_idle_sec"))

P.ai_auto_set(secs={"auto_resume_quiet_sec": 1})
check("C7 1 分钟 -> 60 秒（不是 1 秒）", read_cfg()["auto_resume_quiet_sec"] == 60,
      read_cfg().get("auto_resume_quiet_sec"))

P.ai_auto_set(secs={"auto_resume_idle_sec": 1440})
check("C8 上限 1440 分钟 -> 86400 秒", read_cfg()["auto_resume_idle_sec"] == 86400,
      read_cfg().get("auto_resume_idle_sec"))

# ---------- 组D：校验与开关 ----------
write_cfg(dict(BASE_CFG))
ok, d = P.ai_auto_set(secs={"auto_resume_idle_sec": 0})
check("D1 0 分钟被拒", ok is False and "1~1440" in d, d)
check("D2 拒后未落盘", read_cfg()["auto_resume_idle_sec"] == 300)

ok, d = P.ai_auto_set(secs={"auto_resume_idle_sec": 1441})
check("D3 超上限被拒", ok is False, d)

ok, d = P.ai_auto_set(secs={"auto_resume_idle_sec": "abc"})
check("D4 非数字被拒", ok is False and "分钟" in d, d)

ok, d = P.ai_auto_set(secs={"auto_resume_idle_sec": -5})
check("D5 负数被拒", ok is False, d)

ok, d = P.ai_auto_set(secs={"not_a_key": 5})
check("D6 未知键无改动", ok is False and "没有要改" in d, d)

ok, d = P.ai_auto_set(enabled=False)
check("D7 关开关成功", ok is True, d)
check("D8 落盘 auto_resume_enabled=false", read_cfg()["auto_resume_enabled"] is False)
ok, d = P.ai_auto_set(enabled=True)
check("D9 开开关成功", ok is True and read_cfg()["auto_resume_enabled"] is True)

# ---------- 组E：往返一致（界面读到的值 = 上次写进去的值）----------
write_cfg(dict(BASE_CFG))
for m in (1, 2, 3, 5, 10, 30, 60, 120, 1440):
    P.ai_auto_set(secs={"auto_resume_no_takeover_sec": m})
    got = [x for x in P.ai_auto_get()["items"]
           if x["key"] == "auto_resume_no_takeover_sec"][0]["value"]
    check("E 往返 %d 分钟" % m, got == m, "写入 %d 读回 %s" % (m, got))

# ---------- 组F：备份 ----------
# .bak 名精确到秒，同秒多次调用会覆盖同名文件 → 先清空历史再验证
AIDIR = os.path.join(TMP, "ai")
for f in os.listdir(AIDIR):
    if ".bak." in f:
        os.remove(os.path.join(AIDIR, f))
write_cfg(dict(BASE_CFG))
P.ai_auto_set(secs={"auto_resume_idle_sec": 7})
baks = [x for x in os.listdir(AIDIR) if x.startswith("config.json.bak.")]
check("F1 改前留 .bak", len(baks) == 1, sorted(os.listdir(AIDIR)))
if baks:
    with open(os.path.join(AIDIR, baks[0]), "r", encoding="utf-8") as f:
        old = json.load(f)
    check("F2 备份内容是改前状态", old.get("auto_resume_idle_sec") == 300,
          old.get("auto_resume_idle_sec"))
check("F3 改后已生效", read_cfg().get("auto_resume_idle_sec") == 420,
      read_cfg().get("auto_resume_idle_sec"))

print("\n===== 接管自动判断 · 单位口径与读写: %d pass / %d fail =====" % (PASS, FAIL))
if FAILS:
    print("失败项：")
    for f in FAILS:
        print(" - " + f)
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
