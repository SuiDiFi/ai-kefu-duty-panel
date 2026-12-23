#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""push_fmt 自测：短链登记/解析/过期 + 三种推送正文排版。"""
import io
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import push_fmt  # noqa: E402


class FakeMagic:
    def base_url(self):
        return "https://kf.monshop.cn/"

    def link(self, user, evt=""):
        return "https://kf.monshop.cn/?magic=TOKEN_%s_%s_abcdefghijklmnop" % (user, evt)


push_fmt.magic_link = FakeMagic()
tmp = tempfile.TemporaryDirectory()
push_fmt.STATE_DIR = tmp.name
push_fmt.MAP_FILE = os.path.join(tmp.name, "short_links.json")
push_fmt.LOCK_FILE = push_fmt.MAP_FILE + ".lock"

fails = []


def ck(name, cond):
    print(("  OK   " if cond else "  FAIL ") + name)
    if not cond:
        fails.append(name)


def main():
    print("== 短链 ==")
    long_url = "https://kf.monshop.cn/?magic=LONG_TOKEN_1234567890"
    short = push_fmt.make(long_url)
    ck("短链落在站点 /s/ 下", short.startswith("https://kf.monshop.cn/s/"))
    code = short.rsplit("/", 1)[-1]
    ck("短码足够短", 4 <= len(code) <= 16)
    ck("解析回原链", push_fmt.resolve(code) == long_url)
    ck("非法短码拒绝", push_fmt.resolve("../etc/passwd") == "")
    ck("默认 TTL 为 30 分钟", 1750 <= push_fmt.TTL_SEC == 1800)

    with io.open(push_fmt.MAP_FILE, encoding="utf-8") as f:
        data = json.load(f)
    data["codes"][code]["exp"] = time.time() - 1
    with io.open(push_fmt.MAP_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f)
    ck("过期短链失效", push_fmt.resolve(code) == "")

    magic_short = push_fmt.magic_short("10826")
    ck("签发走 magic_link 并转短链", magic_short.startswith("https://kf.monshop.cn/s/"))
    ck("签发短链可解析", "TOKEN_10826_panel" in
       push_fmt.resolve(magic_short.rsplit("/", 1)[-1]))

    class FakeMagicMobile:
        def base_url(self):
            return "https://kf.monshop.cn/m/"

        def link(self, user, evt=""):
            return "https://kf.monshop.cn/m/?magic=TOKEN_%s_%s_abcdefghijklmnop" % (user, evt)

    saved_magic = push_fmt.magic_link
    push_fmt.magic_link = FakeMagicMobile()
    try:
        mobile_short = push_fmt.magic_short("10826")
        ck("手机端 /m/ 基准生成 /m/s/ 短链",
           mobile_short.startswith("https://kf.monshop.cn/m/s/"))
        mcode = mobile_short.rsplit("/", 1)[-1]
        ck("手机端短链解析回 /m/?magic=",
           push_fmt.resolve(mcode).startswith("https://kf.monshop.cn/m/?magic=TOKEN_10826"))
        static_short = push_fmt.make("https://m.taojing.xyz/kefukss/kefu/pc")
        ck("静态 URL 也能登记为短链",
           static_short.startswith("https://kf.monshop.cn/m/s/"))
    finally:
        push_fmt.magic_link = saved_magic

    print("== 正文排版 ==")
    ev = {"level": "L2", "uid": "10826",
          "last_msg": "我买的卡密一直没有收到，订单号 202612100001",
          "last_time": "2026-12-10 14:32:00",
          "history": [{"time": "2026-12-10 14:30:00", "from": "客户", "msn": "在吗"},
                      {"time": "2026-12-10 14:31:00", "from": "客服", "msn": "在的"},
                      {"time": "2026-12-10 14:31:20", "from": "客户", "msn": "卡密没收到"}]}
    body = push_fmt.watch(ev, "https://kf.monshop.cn/s/abc123")
    ck("告警分段留白", "\n\n" in body)
    ck("告警不再堆【】", "【" not in body)
    ck("告警带短链入口", "https://kf.monshop.cn/s/abc123" in body)
    ck("对话只留三条", body.count("\n14:3") == 3)
    ck("标题瘦身", push_fmt.alert_title("L2", "10826") == "[客服L2] 客户 10826")

    ai_body = push_fmt.ai("L3", "10826", "要退款", ["查到订单已付", "已提交工单"],
                          when="2026-12-10 14:32:00", link="https://kf.monshop.cn/s/x")
    ck("AI 消息分段留白", "\n\n" in ai_body and "处理摘要" in ai_body)
    ck("AI 消息带短链", "https://kf.monshop.cn/s/x" in ai_body)

    duty_body = push_fmt.duty("10826", "2小时", "2026-12-10 10:30", "催发货",
                              "什么时候发", "在吗", "https://example.com/pc")
    ck("督办消息分段留白", "\n\n" in duty_body)
    ck("督办消息不再堆【】", "【" not in duty_body)

    tmp.cleanup()
    if fails:
        raise SystemExit("FAILED: " + ", ".join(fails))
    print("ALL PASS")


if __name__ == "__main__":
    main()
