#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kefu_rewrite.py — 真人改写样本池（C：真人接管即学习）
=====================================================
把「老板改写 AI 的话」沉淀成话术候选，与 kefu_learn 共用
state/learn_candidates.json，**不改动 kefu_learn 本体**（零风险叠加）。

为什么要这个：kefu_learn 只扫「老板在聊天窗口亲手打的字」。
但老板最高频的教学动作其实是——AI 拟了个草稿，老板在值守台上改几个字再发出去。
这个「AI原稿 → 老板改写」的成对样本信息量最大，之前全被丢掉了。

样本来源
  1) /api/confirm 工单确认时 override_text != AI 草稿（src=override，自动）
  2) 值守台「不满意 → 我改写 → 采用」（src=rewrite，手动）

用法
  python3 kefu_rewrite.py --list
  python3 kefu_rewrite.py --add --uid 10001 --ai "AI原稿" --human "老板改写"
  python3 kefu_rewrite.py --stats
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time

sys.path.insert(0, "/root/kefu_ops")
import kefu_watch as kw  # noqa: E402

BASE = kw.BASE
ST = kw.ST_DIR
CAND = os.path.join(ST, "learn_candidates.json")
LOG = os.path.join(BASE, "logs", "kefu_rewrite.log")

# 纯寒暄 / 无信息量，不进候选（与 kefu_learn 保持一致）
NOISE = set([
    "好的", "好", "好的呢", "嗯", "嗯嗯", "嗯呢", "在的", "在", "在呢", "稍等", "请稍等",
    "收到", "谢谢", "谢谢你", "不客气", "您好", "你好", "您好呢", "亲", "亲亲", "好的亲",
    "1", "11", "?", "？", "是的", "对的", "可以", "没有了", "没事", "好的谢谢",
])


def log(msg):
    line = "[%s] %s" % (kw.now_str(), msg)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


# ---------------- 候选池读写（与 kefu_learn 同结构） ----------------

def load():
    d = kw.load_json(CAND, {"last_id": 0, "items": []})
    if not isinstance(d, dict):
        d = {"last_id": 0, "items": []}
    d.setdefault("last_id", 0)
    if not isinstance(d.get("items"), list):
        d["items"] = []
    return d


def save(d):
    kw.save_json(CAND, d)


def _find(d, cid):
    for x in d.get("items", []):
        if str(x.get("cid")) == str(cid):
            return x
    return None


def keep(text):
    """够格进候选池吗：长度、含中文、非寒暄。"""
    try:
        import kefu_learn as kl
        if hasattr(kl, "keep"):
            return bool(kl.keep(text))
    except Exception:
        pass
    t = (text or "").strip()
    if len(t) < 6 or len(t) > 400:
        return False
    if not re.search(u"[\u4e00-\u9fa5]", t):
        return False
    if t in NOISE:
        return False
    if re.fullmatch(u"[\\s\\W_]+", t):
        return False
    return True


def _norm(s):
    return re.sub(r"\s+", "", str(s or ""))


def _cid_of(text):
    return "rw_" + hashlib.md5(_norm(text).encode("utf-8")).hexdigest()[:12]


def add(uid, ai_text, human_text, src="rewrite", note=""):
    """记录一条「AI原稿 → 真人改写」样本。返回 (ok, msg)。"""
    h = str(human_text or "").strip()
    a = str(ai_text or "").strip()
    if not h:
        return False, "改写内容为空"
    if not keep(h):
        return False, "内容太短或没有实质信息，不进候选"
    if a and _norm(a) == _norm(h):
        return False, "和 AI 原稿一样，不算改写"
    d = load()
    for x in d.get("items", []):
        if _norm(x.get("text")) == _norm(h):
            return False, "这条已经在候选池里了（%s）" % (x.get("status") or "pending")
    cid = _cid_of(h)
    if _find(d, cid):
        return False, "已存在同内容候选"
    d["items"].append({
        "cid": cid,
        "log_id": int(time.time()),          # 让它在面板里排在最上面
        "uid": str(uid or ""),
        "to_uid": "",
        "text": h,
        "ai_text": a,
        "src": src,                          # override=工单改写 / rewrite=面板改写
        "note": str(note or ""),
        "at": kw.now_str(),
        "status": "pending",
        "cate": "",
        "title": "",
    })
    if len(d["items"]) > 2000:
        d["items"] = d["items"][-2000:]
    save(d)
    log("add src=%s uid=%s :: %s | AI原稿: %s" % (src, uid, h[:60], a[:60]))
    return True, "已进话术候选池（cid=%s），去「话术候选」里转正即可生效" % cid


def set_text(cid, text):
    """老板在面板里又改了一遍——回写候选正文，再交给 kefu_learn.adopt 转正。"""
    t = str(text or "").strip()
    if not t:
        return False, "内容为空"
    d = load()
    it = _find(d, str(cid))
    if not it:
        return False, "候选不存在：%s" % cid
    old = it.get("text") or ""
    if _norm(old) != _norm(t):
        it["ai_text"] = it.get("ai_text") or old
    it["text"] = t
    it["edited_at"] = kw.now_str()
    save(d)
    log("set_text cid=%s -> %s" % (cid, t[:60]))
    return True, "已按你的改写更新"


def pending(limit=100):
    items = [x for x in load().get("items", []) if x.get("status") == "pending"]
    items.sort(key=lambda x: x.get("log_id", 0), reverse=True)
    return items[:limit]


def stats():
    d = load()
    items = d.get("items", [])
    c, s = {}, {}
    for x in items:
        c[x.get("status", "?")] = c.get(x.get("status", "?"), 0) + 1
        if x.get("src"):
            s[x.get("src")] = s.get(x.get("src"), 0) + 1
    return {"total": len(items), "by_status": c, "by_src": s}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--add", action="store_true")
    ap.add_argument("--uid", default="")
    ap.add_argument("--ai", default="")
    ap.add_argument("--human", default="")
    ap.add_argument("--stats", action="store_true")
    a = ap.parse_args()
    if a.list:
        for x in pending():
            print("[%s] %s uid=%s src=%s\n   AI原稿: %s\n   真人改写: %s"
                  % (x.get("cid"), x.get("at"), x.get("uid"), x.get("src"),
                     x.get("ai_text") or "-", x.get("text")))
        return
    if a.add:
        ok, msg = add(a.uid, a.ai, a.human, src="cli")
        print(("OK  " if ok else "FAIL ") + msg)
        return
    if a.stats:
        print(json.dumps(stats(), ensure_ascii=False, indent=2))
        return
    print(json.dumps(stats(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
