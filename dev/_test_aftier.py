#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""售后权限开关单测：只跑 panel_cfg.py 里的 af_tier_get / af_tier_set 两块，
不 import 整个面板（它要连 MySQL / 读 state）。"""
import io
import json
import os
import shutil
import sys
import tempfile
import datetime

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel_cfg.py")

src = io.open(SRC, encoding="utf-8").read()
a = src.index("# ---------------- AI 售后权限")
b = len(src)          # panel_cfg.py 里「AI 售后权限」之后就是文件尾
code = src[a:b]
assert "def af_tier_get" in code and "def af_tier_set" in code, "抽取区间不对"

TmpDir = tempfile.mkdtemp(prefix="aftier_")
CFG = os.path.join(TmpDir, "config.json")


def write_cfg(d):
    with io.open(CFG, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def read_cfg():
    with io.open(CFG, encoding="utf-8") as f:
        return json.load(f)


def _ai_cfg():
    try:
        with io.open(CFG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


ns = {"json": json, "os": os, "shutil": shutil, "datetime": datetime,
      "AI_CFG": CFG, "_ai_cfg": _ai_cfg}
exec(compile(code, "af_tier_block", "exec"), ns)
af_tier_get = ns["af_tier_get"]
af_tier_set = ns["af_tier_set"]

PASS = FAIL = 0


def check(name, cond, extra=None):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS " + name)
    else:
        FAIL += 1
        print("FAIL " + name + (("  -> " + str(extra)) if extra is not None else ""))


# 1) 读：三种落盘值
write_cfg({"aftersale_tier": "auto", "mode": "live", "vision": {"model": "glm-4v-flash"}})
r = af_tier_get()
check("读到 auto", r["tier"] == "auto", r)
check("默认刷新间隔 600", r["refresh_sec"] == 600, r)
check("带三档选项", [o["id"] for o in r["options"]] ==
      ["conservative", "auto", "off"], r.get("options"))

write_cfg({})
check("空配置按保守", af_tier_get()["tier"] == "conservative")

write_cfg({"aftersale_tier": "weird"})
check("怪值按关闭", af_tier_get()["tier"] == "off")

write_cfg({"aftersale_refresh_sec": 300})
check("刷新间隔透出", af_tier_get()["refresh_sec"] == 300)

# 2) 写：只改一个键，其余原样
write_cfg({"aftersale_tier": "conservative", "mode": "live",
           "vision": {"model": "glm-4v-flash", "timeout": 45},
           "deepseek": {"model": "deepseek-chat"}})
ok, detail = af_tier_set("auto")
check("切到 auto 成功", ok is True, detail)
check("回执含档位中文", "自动" in detail, detail)
d = read_cfg()
check("aftersale_tier 已改", d["aftersale_tier"] == "auto", d)
check("mode 保留", d.get("mode") == "live", d)
check("vision 整段保留", d.get("vision") == {"model": "glm-4v-flash", "timeout": 45}, d)
check("deepseek 整段保留", d.get("deepseek") == {"model": "deepseek-chat"}, d)
check("留了 .bak 备份", [f for f in os.listdir(TmpDir) if f.startswith("config.json.bak.")],
      os.listdir(TmpDir))

ok, detail = af_tier_set("off")
check("切到 off 成功", ok is True, detail)
check("off 落盘", read_cfg()["aftersale_tier"] == "off")

ok, detail = af_tier_set("conservative")
check("切回保守成功", ok is True, detail)
check("conservative 落盘", read_cfg()["aftersale_tier"] == "conservative")
check("三档来回切后其它键仍在", read_cfg().get("vision") == {"model": "glm-4v-flash", "timeout": 45},
      read_cfg())

# 3) 非法输入一律拒绝，且不动文件
before = read_cfg()
for bad in ["", "bogus", "AUTO", None, 123, "auto "]:
    ok, detail = af_tier_set(bad)
    if bad == "auto ":          # 去空格后合法，属于「应成功」
        check("带空格档位去空格后成功", ok is True, detail)
        continue
    if ok:
        check("非法档位 %r 必须拒绝" % (bad,), False, detail)
    else:
        check("非法档位 %r 被拒绝" % (bad,), True)
check("非法输入不改文件（除合法去空格那次外只多写一个键）",
      before.get("mode") == read_cfg().get("mode"))

# 4) 配置读不到 -> 失败且不炸
os.remove(CFG)
ok, detail = af_tier_set("auto")
check("配置缺失时写失败", ok is False, detail)
check("配置缺失时读仍返回保守", af_tier_get()["tier"] == "conservative")

shutil.rmtree(TmpDir, ignore_errors=True)
print("\n%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
