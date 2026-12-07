# -*- coding: utf-8 -*-
"""并发写锁单测（P1-1，2026-10-18 审查方指令）。

背景：面板是 ThreadingHTTPServer，销账留档 / 删留档 / 改需求都是
load→改→save 的 read-modify-write，无锁时后写的整份覆盖先写的。
审查方实测：20 次并发归档，最终只剩 1 条，丢 19 条（不可逆——历史待办是
销账的唯一留痕）。

本测试的做法与 _test_ops_pass.py 一致：不 import 整个面板（那要连 MySQL），
把 panel_common 的锁定义 + panel_data 的 hist_archive/hist_save +
panel_shared 的 hist_load 抠出来 exec，配一个假 kw 落临时目录，
起 20 个线程并发归档，断言 20 条全部留档。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_COMMON = os.path.join(HERE, "panel_common.py")
SRC_DATA = os.path.join(HERE, "panel_data.py")
SRC_SHARED = os.path.join(HERE, "panel_shared.py")

_TMP = tempfile.mkdtemp(prefix="conc_")
FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s %s" % (name, extra))


def _between(src, a, b):
    i = src.index(a)
    j = src.index(b, i)
    return src[i:j]


class _KW(object):
    """假 kefu_watch：只实现本测试用到的三个函数，落临时目录。"""

    @staticmethod
    def load_json(p, d=None):
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return d

    @staticmethod
    def save_json(p, d):
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, p)

    @staticmethod
    def now_str():
        return time.strftime("%Y-%m-%d %H:%M:%S")


def build():
    src_c = open(SRC_COMMON, encoding="utf-8").read()
    src_d = open(SRC_DATA, encoding="utf-8").read()
    src_s = open(SRC_SHARED, encoding="utf-8").read()

    ns = {
        "os": os, "json": json, "time": time, "threading": threading,
        "HQ_HIST": os.path.join(_TMP, "hq_history.json"),
        "HQ_HIST_MAX": 300,
        "kw": _KW,
    }
    # 1) 锁：直接取 panel_common 里的定义（测试与生产共用同一行代码）
    exec(compile("_WLOCK = threading.RLock()", "<lock>", "exec"), ns)
    # 2) hist_load（panel_shared）
    exec(compile(_between(src_s, "def hist_load(", "def hist_closed_uids("), "<hist_load>", "exec"), ns)
    # 3) hist_save + hist_archive（panel_data，注释一起带上无妨）
    exec(compile(_between(src_d, "def hist_save(", "def hist_reopen("), "<hist_archive>", "exec"), ns)
    return ns


def main():
    ns = build()
    hist_archive = ns["hist_archive"]
    hist_load = ns["hist_load"]

    # ---------- S 静态断言：锁真的包住了 read-modify-write ----------
    print("S. 静态断言（防止有人后来把 with 删了）")
    src_d = open(SRC_DATA, encoding="utf-8").read()
    seg = _between(src_d, "def hist_archive(", "def hist_reopen(")
    ok(seg.count("with _WLOCK:") == 1, "S1 hist_archive 的 load→insert→save 被 _WLOCK 包住")
    ok("items = hist_load()" in seg.split("with _WLOCK:")[1], "S2 锁内才读（不是锁完再读）")
    seg2 = _between(src_d, "def hist_reopen(", "def needs_save(")
    ok("with _WLOCK:" in seg2, "S3 hist_reopen 也上了锁")
    src_v4 = open(os.path.join(HERE, "kefu_panel_v4.py"), encoding="utf-8").read()
    for fn in ("/api/need_op", "/api/hist_del", "/api/hq_close"):
        i = src_v4.index('if p == "%s"' % fn)
        nxt = src_v4.index('if p == "', i + 10) if 'if p == "' in src_v4[i + 10:] else len(src_v4)
        ok("with _WLOCK:" in src_v4[i:nxt], "S4 %s 的 read-modify-write 上了锁" % fn)

    # ---------- C 并发 20 线程归档 ----------
    print("C. 20 线程并发归档（修复前实测只剩 1 条）")
    errs = []

    def worker(i):
        try:
            hist_archive({"uid": "u%d" % i, "kind": "queue", "reason": "并发测试 %d" % i,
                          "last_msg": "", "media": "", "at": "2026-10-18 23:59:00",
                          "ts": time.time()}, "test")
        except Exception as e:
            errs.append("u%d: %s" % (i, e))

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    items = hist_load()
    ok(not errs, "C1 20 线程无异常", errs[:3])
    ok(len(items) == 20, "C2 20 条全部留档", "实际 %d 条" % len(items))
    uids = set(str(x.get("uid")) for x in items)
    ok(len(uids) == 20, "C3 20 个 uid 无一丢失", sorted(uids)[:5])
    ok(all(x.get("closed_by") == "test" for x in items), "C4 留档字段完整（closed_by）")
    ok(all("waited_min" in x for x in items), "C5 留档字段完整（waited_min）")

    # ---------- R 重入：锁内再调 hist_archive 不能死锁（/api/hq_close 就是这个姿势） ----------
    print("R. RLock 可重入（销账接口在锁内调 hist_archive，普通 Lock 会自锁）")
    done = []

    def nested():
        with ns["_WLOCK"]:
            hist_archive({"uid": "nested1", "kind": "", "reason": "锁内归档",
                          "last_msg": "", "media": "", "at": "", "ts": time.time()}, "test")
            done.append(1)

    t = threading.Thread(target=nested)
    t.start()
    t.join(timeout=10)
    ok(done == [1] and not t.is_alive(), "R1 锁内再归档不死锁（10s 超时保护）")
    ok(len(hist_load()) == 21, "R2 重入那次也落盘了", len(hist_load()))

    print("")
    print("FAILS=%d" % len(FAILS))
    shutil.rmtree(_TMP, ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
