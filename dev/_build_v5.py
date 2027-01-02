# -*- coding: utf-8 -*-
"""把 v4 后端 + v5 页面 + 登录页拼成 kefu_panel_v5.py。

页面与登录页**不再内联**：单独产出 dev/panel_page.html / dev/panel_login.html，
由部署脚本推到服务器，面板启动后按 mtime 热读（改前端不用重启服务）。

只做字符串级拼接，不改后端既有业务代码，降低手误风险。
"""
import ast
import io
import re

SRC = "dev/kefu_panel_v4.py"
PAGE = "dev/_page_v5.html"
LOGIN = "dev/_login.html"
OUT = "dev/kefu_panel_v5.py"

src = io.open(SRC, encoding="utf-8").read()
page = io.open(PAGE, encoding="utf-8").read()
login = io.open(LOGIN, encoding="utf-8").read()
assert '"""' not in page and '"""' not in login, "页面里不能出现三引号"


def html_sanity(name, h):
    """结构体检：<style>/<script> 必须完整；单标签必须在下一个 < 之前闭合；div 必须配平。
    之前踩过坑：补 favicon 时漏了 '>'，把 <style> 吃掉，整页 CSS 失效但状态码仍是 200。"""
    errs = []
    # B2-4：token 已外置成 tokens.css，HTML 里只留一个最小「安全网」<style id="token-safety">。
    # 所以允许 2 个 </style>（安全网 + 主样式），但 <style>（无属性）仍只能 1 个（主样式）。
    n_safety = h.count('<style id="token-safety">')
    if h.count("<style>") != 1 or h.count("</style>") != 1 + n_safety:
        errs.append("<style> 数量异常 %d/%d (token-safety=%d)"
                    % (h.count("<style>"), h.count("</style>"), n_safety))
    if n_safety and 'rel="stylesheet"' not in h:
        errs.append("有 token-safety 安全网但缺 <link rel=stylesheet>（tokens.css 外链）")
    # head 里允许一段外观引导脚本（首屏前套用主题，否则手动选深色会先闪一下浅色）；
    # 除此之外仍只允许 1 个主脚本，防止误加导致结构错乱
    n_boot = h.count('<script id="skinboot">')
    if n_boot > 1:
        errs.append("skinboot 引导脚本重复 %d 个" % n_boot)
    if h.count("<script") - n_boot != 1 or h.count("</script>") != 1 + n_boot:
        errs.append("<script> 数量异常 %d/%d" % (h.count("<script"), h.count("</script>")))
    for m in re.finditer(r"<(?:link|meta|input|img|br|hr)\b", h):
        nxt = h.find("<", m.end())
        seg = h[m.start(): nxt] if nxt > 0 else h[m.start():]
        if ">" not in seg:
            errs.append("单标签未闭合：" + h[m.start():m.start() + 60])
    o = len(re.findall(r"<div\b", h))
    c = h.count("</div>")
    if o != c:
        errs.append("div 不平衡 %d/%d" % (o, c))
    if errs:
        raise SystemExit("[%s] HTML 结构校验失败：\n  %s" % (name, "\n  ".join(errs)))
    print("  [%s] HTML 结构 OK  div=%d/%d  len=%d" % (name, o, c, len(h)))


html_sanity("page", page)
html_sanity("login", login)

NEW_HELPERS = '''
# ---------------- 登录页（同样外置成 panel_login.html，mtime 热读） ----------------
# 和 panel_page.html 一样：以前整页内联在 .py 里，现在单独放，改前端不用重启服务。
LOGIN_PAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel_login.html")
_lg_cache = {"mt": 0.0, "html": ""}


def login_html():
    try:
        mt = os.path.getmtime(LOGIN_PAGE_FILE)
        if mt != _lg_cache["mt"]:
            with open(LOGIN_PAGE_FILE, encoding="utf-8") as f:
                _lg_cache["html"] = f.read()
            _lg_cache["mt"] = mt
    except Exception:
        # 同 panel_page.html：读不到就换成显式报错页，mt 归零等文件补回来
        _lg_cache["mt"] = 0.0
        _lg_cache["html"] = (
                '<!doctype html><meta charset="utf-8"><title>值守台 · 登录页缺失</title>'
                '<body style="font:15px/1.8 system-ui;padding:3em;max-width:46em">'
                '<h2>panel_login.html 读不到</h2>'
                '<p>它应该和 kefu_panel.py 放在同一个目录：<code>'
                + LOGIN_PAGE_FILE + '</code>。</p></body>')
    return _lg_cache["html"]



# ---------------- 登录会话（Cookie） ----------------

SESS_FILE = os.path.join(ST, "panel_sessions.json")
SESS_TTL = 12 * 3600
_SESS = {}


def _load_sess():
    global _SESS
    try:
        d = kw.load_json(SESS_FILE, {}) or {}
        _SESS = d if isinstance(d, dict) else {}
    except Exception:
        _SESS = {}
    return _SESS


def _save_sess():
    try:
        kw.save_json(SESS_FILE, _SESS)
    except Exception:
        pass


def sess_new(user):
    tok = secrets.token_urlsafe(24)
    now = time.time()
    for k in list(_SESS.keys()):
        try:
            if now - float(_SESS[k].get("at", now)) > SESS_TTL:
                _SESS.pop(k, None)
        except Exception:
            _SESS.pop(k, None)
    _SESS[tok] = {"user": str(user), "at": now}
    _save_sess()
    return tok


def sess_user(tok):
    if not tok:
        return ""
    e = _SESS.get(tok)
    if not e:
        _load_sess()
        e = _SESS.get(tok)
    if not e:
        return ""
    if time.time() - float(e.get("at", 0)) > SESS_TTL:
        _SESS.pop(tok, None)
        _save_sess()
        return ""
    return str(e.get("user") or "")


_load_sess()


# ---------------- AI 教练（老板直接教 AI 售后知识） ----------------

COACH_FILE = os.path.join(ST, "coach_session.json")
COACH_SYS = """你是怪兽商城的「售后知识教练」。

你的服务对象不是客户，是商城老板本人。他用口语描述售后场景、处理办法、口径，
你要帮他：1) 听懂并复述确认；2) 补齐容易漏的边界（不退换的情况、时间限制、表达禁忌）；
3) 把结论整理成客服可以直接照说的短句。

回答要求：
- 中文口语，短句，不要写长报告，不要用一堆 markdown 标题和项目符号。
- 涉及能不能退、几天内、要不要加钱、多久到账，必须说清楚；不确定的就明说不确定，不许编。
- 最后单独给 2-4 行「可以直接对客户说的话」，每行一句，像真人打字，不加标点。
"""


def _coach_ctx():
    try:
        with open(os.path.join(BASE, "ai", "biz_rules.json"), encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return ""
    lines = []
    for p in (d.get("售后政策") or []):
        seg = "退换政策 %s：%s" % (p.get("分类", ""), p.get("退换", ""))
        if p.get("例外"):
            seg += "（例外：%s）" % p["例外"]
        lines.append(seg)
    for g in (d.get("商品事实") or []):
        lines.append("商品事实 %s：%s" % (g.get("商品", ""), g.get("事实", "")))
    for k in (d.get("售后实战知识") or []):
        lines.append("实战 %s：%s" % (k.get("场景", ""), k.get("事实", "")))
    return "\\n".join(lines)[:2500]


def coach_history():
    d = kw.load_json(COACH_FILE, {"messages": []}) or {}
    return list(d.get("messages") or [])


def coach_chat(text):
    import deepseek
    hist = coach_history()[-20:]
    msgs = [{"role": "system", "content": COACH_SYS + "\\n\\n【目前已录入的知识】\\n" + _coach_ctx()}]
    for m in hist:
        msgs.append({"role": m.get("role", "user"), "content": m.get("content", "")})
    msgs.append({"role": "user", "content": text})
    llm = deepseek.DeepSeek(DEEPSEEK_KEY)
    r = llm.chat(msgs, temperature=0.4, max_tokens=900)
    ans = (r.get("content") or "").strip()
    hist.append({"role": "user", "content": text})
    hist.append({"role": "assistant", "content": ans})
    kw.save_json(COACH_FILE, {"messages": hist[-40:]})
    return {"ok": True, "answer": ans, "candidates": _cand_from(ans)}


def coach_knowledge():
    try:
        with open(os.path.join(BASE, "ai", "biz_rules.json"), encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return []
    out = []
    src = d.get("售后实战知识") or []
    for i, k in enumerate(src):
        if not isinstance(k, dict):
            continue
        out.append({"i": i, "场景": k.get("场景", ""), "事实": k.get("事实", "")})
    return out


def coach_del(idx):
    path = os.path.join(BASE, "ai", "biz_rules.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        return False, "读取规则库失败：%s" % str(e)[:80]
    src = d.get("售后实战知识") or []
    try:
        i = int(idx)
    except Exception:
        return False, "下标不合法"
    if i < 0 or i >= len(src):
        return False, "条目不存在"
    bak = path + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    gone = src.pop(i)
    try:
        shutil.copy2(path, bak)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写入失败：%s" % str(e)[:80]
    return True, "已删除：%s" % str(gone.get("场景") or gone.get("事实") or "")[:30]


# ---------------- AI 知识库（四来源统一视图） ----------------

KB_BOSS = os.path.join(BASE, "ai", "boss_style.json")
KB_RULE = os.path.join(BASE, "ai", "biz_rules.json")
# 结构化分组：写回时按 t/c 两个字段映射
KB_DICT_GROUPS = {"售后政策": ("分类", "退换"), "商品事实": ("商品", "事实")}
KB_STR_GROUPS = ["人工不在期间", "售后通用规则", "未发货排查", "充值未到账排查", "可查数据", "对客户表达纪律"]


def _kb_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _kb_dump(path, d):
    bak = path + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    shutil.copy2(path, bak)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    return bak


def kb_items():
    out = []
    sp = _kb_json(SPEECH_JSON)
    for it in (sp.get("items") or []):
        out.append({"src": "official", "grp": "后台官方话术", "i": it.get("id"),
                    "title": it.get("title") or "", "content": it.get("content") or "",
                    "cate": it.get("cate") or ""})
    b = _kb_json(KB_BOSS)
    for k, it in enumerate(b.get("标准话术") or []):
        if not isinstance(it, dict):
            continue
        out.append({"src": "boss", "grp": "老板标准话术", "i": k,
                    "title": it.get("场景", ""), "content": it.get("答", "")})
    r = _kb_json(KB_RULE)
    for k, it in enumerate(r.get("售后实战知识") or []):
        if not isinstance(it, dict):
            continue
        out.append({"src": "practical", "grp": "售后实战知识", "i": k,
                    "title": it.get("场景", ""), "content": it.get("事实", "")})
    for grp, (tk, ck) in KB_DICT_GROUPS.items():
        for k, it in enumerate(r.get(grp) or []):
            if not isinstance(it, dict):
                continue
            out.append({"src": "rule", "grp": grp, "i": k,
                        "title": str(it.get(tk) or ""), "content": str(it.get(ck) or "")})
    for grp in KB_STR_GROUPS:
        for k, s in enumerate(r.get(grp) or []):
            if isinstance(s, dict):
                head = s.get("场景") or s.get("分类") or (list(s.values()) or [""])[0]
                out.append({"src": "rule", "grp": grp, "i": k, "title": str(head)[:24],
                            "content": json.dumps(s, ensure_ascii=False)})
            else:
                out.append({"src": "rule", "grp": grp, "i": k,
                            "title": str(s)[:24], "content": str(s)})
    return out


def kb_save(src, grp, i, title, content):
    title = (title or "").strip()
    content = (content or "").strip()
    if not content:
        return False, "内容不能为空"
    if src == "official":
        if not str(i).isdigit():
            return False, "id 不合法"
        ok, msg = db_write("update xinmeng_kefu_speechcraft set name='%s',content='%s' where id=%d"
                           % (_esc_sql(title or content[:12]), _esc_sql(content), int(i)))
        if not ok:
            return False, "写库失败：" + msg[:160]
        sync_speech()
        return True, "已更新官方话术，AI 会优先沿用"
    if src == "boss":
        d = _kb_json(KB_BOSS)
        arr = d.setdefault("标准话术", [])
        if i < 0 or i >= len(arr):
            return False, "条目不存在"
        arr[i]["场景"] = title
        arr[i]["答"] = content
        _kb_dump(KB_BOSS, d)
        return True, "已更新老板标准话术"
    if src == "practical":
        d = _kb_json(KB_RULE)
        arr = d.setdefault("售后实战知识", [])
        if i < 0 or i >= len(arr):
            return False, "条目不存在"
        arr[i]["场景"] = title or content[:16]
        arr[i]["事实"] = content
        _kb_dump(KB_RULE, d)
        return True, "已更新售后实战知识"
    if src == "rule":
        d = _kb_json(KB_RULE)
        arr = d.get(grp)
        if not isinstance(arr, list) or i < 0 or i >= len(arr):
            return False, "条目不存在"
        if grp in KB_DICT_GROUPS:
            tk, ck = KB_DICT_GROUPS[grp]
            if isinstance(arr[i], dict):
                arr[i][tk] = title
                arr[i][ck] = content
            else:
                arr[i] = {tk: title, ck: content}
        else:
            arr[i] = content
        _kb_dump(KB_RULE, d)
        return True, "已更新业务规则（%s）" % grp
    return False, "未知来源"


def kb_del(src, grp, i):
    if src == "official":
        if not str(i).isdigit():
            return False, "id 不合法"
        ok, msg = db_write("delete from xinmeng_kefu_speechcraft where id=%d" % int(i))
        if not ok:
            return False, "删除失败：" + msg[:160]
        sync_speech()
        return True, "已删除官方话术"
    path = KB_BOSS if src == "boss" else KB_RULE
    key = {"boss": "标准话术", "practical": "售后实战知识"}.get(src, grp)
    d = _kb_json(path)
    arr = d.get(key)
    if not isinstance(arr, list) or i < 0 or i >= len(arr):
        return False, "条目不存在"
    arr.pop(i)
    _kb_dump(path, d)
    return True, "已删除（原文件已备份）"


def kb_add(src, grp, title, content):
    title = (title or "").strip()
    content = (content or "").strip()
    if not content:
        return False, "内容不能为空"
    if src == "official":
        cid = _ensure_cate(grp or "教练沉淀")
        if not cid:
            return False, "话术分类创建失败"
        ok, msg = db_write(
            "insert into xinmeng_kefu_speechcraft (kefu_id,pid,name,content,sort,create_time) "
            "values ('1',%d,'%s','%s',9,%d)" % (cid, _esc_sql(title or content[:12]),
                                                _esc_sql(content), int(time.time())))
        if not ok:
            return False, "写库失败：" + msg[:160]
        sync_speech()
        return True, "已新增官方话术"
    path = KB_BOSS if src == "boss" else KB_RULE
    key = {"boss": "标准话术", "practical": "售后实战知识"}.get(src, grp or "售后实战知识")
    d = _kb_json(path)
    arr = d.setdefault(key, [])
    if src == "boss":
        arr.append({"场景": title or content[:16], "答": content})
    elif src == "practical":
        arr.append({"场景": title or content[:16], "事实": content, "对客户说法": ""})
    elif key in KB_DICT_GROUPS:
        tk, ck = KB_DICT_GROUPS[key]
        arr.append({tk: title, ck: content})
    else:
        arr.append(content)
    _kb_dump(path, d)
    return True, "已新增到「%s」" % key


def _cand_from(text):
    t = text or ""
    m = re.search(u"可以直接对客户说的话", t)
    if m:
        t = t[m.end():]
    out = []
    for ln in (t or "").split("\\n"):
        s = ln.strip().strip("-•*·").strip()
        s = re.sub(r"^\\d+[.、)]\\s*", "", s).strip('"“” ')
        if len(s) < 8 or len(s) > 160:
            continue
        if not re.search(u"[\\u4e00-\\u9fa5]", s):
            continue
        if s.endswith(u"：") or s.endswith(":"):
            continue
        if s in out:
            continue
        out.append(s)
    return out[-6:]


def coach_reset():
    kw.save_json(COACH_FILE, {"messages": []})
    return True, "已清空对话（不影响已入库的知识）"


def _ensure_cate(name):
    out = kw.db_query("select id from xinmeng_kefu_speechcraftcate "
                      "where name='%s' and pid=0 order by id limit 1" % _esc_sql(name))
    if out:
        v = (out.strip().split("\\n")[0] or "").strip()
        if v.isdigit():
            return int(v)
    ok, _m = db_write("insert into xinmeng_kefu_speechcraftcate (kefu_id,type,sort,pid,name) "
                      "values ('1',1,9,0,'%s')" % _esc_sql(name))
    if not ok:
        return 0
    out = kw.db_query("select id from xinmeng_kefu_speechcraftcate "
                      "where name='%s' and pid=0 order by id desc limit 1" % _esc_sql(name))
    if out:
        v = (out.strip().split("\\n")[0] or "").strip()
        if v.isdigit():
            return int(v)
    return 0


def coach_save(op, content, scene="", say=""):
    content = (content or "").strip()
    if len(content) < 6:
        return False, "内容太短，不入库"
    if op == "speech":
        cid = _ensure_cate("教练沉淀")
        if not cid:
            return False, "话术分类创建失败"
        ok, msg = db_write(
            "insert into xinmeng_kefu_speechcraft (kefu_id,pid,name,content,sort,create_time) "
            "values ('1',%d,'%s','%s',9,%d)" % (cid, _esc_sql(content[:12]),
                                                _esc_sql(content), int(time.time())))
        if not ok:
            return False, "写库失败：" + msg[:160]
        sync_speech()
        return True, "已存为话术，AI 下次对话即生效"
    path = os.path.join(BASE, "ai", "biz_rules.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        return False, "读取规则库失败：%s" % str(e)[:80]
    d.setdefault("售后实战知识", [])
    if scene:
        # 结构化入库（教练经验提炼）：保留 AI 整理好的场景/事实/对客户说法
        d["售后实战知识"].append({"场景": str(scene).strip()[:30] or content[:20],
                                  "事实": content,
                                  "对客户说法": str(say or "").strip()[:200]})
    else:
        sc = re.split(u"[：:，,。；;！!？?]", content)[0].strip()[:20] or content[:20]
        d["售后实战知识"].append({"场景": sc, "事实": content, "对客户说法": ""})
    bak = path + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        shutil.copy2(path, bak)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写入失败：%s" % str(e)[:80]
    return True, "已存为售后知识（备份 %s）" % os.path.basename(bak)


# ---------------- 教练经验自动提炼入库 ----------------
# 老板和教练聊完一轮后，把「已经谈定」的结论提炼成结构化知识。
# 自动开：直接写进 biz_rules.json 的「售后实战知识」，同时记一批日志，可整批撤销。
# 自动关：只返回候选，前端列出来由老板手动点「入库」。

COACH_AUTO_FILE = os.path.join(ST, "coach_auto.json")
# 面板是 ThreadingHTTPServer：两条教练消息连着发时，两次「提炼→去重→写库」会并发
# 读改写同一个 biz_rules.json，后写的会把先写的吞掉（撤销也会对不齐）。
# 用可重入锁把整段串起来（extract 内部会调 auto_write，同一线程要能再进）。
import threading
_COACH_KB_LOCK = threading.RLock()
COACH_EXT_SYS = """你是「经验提炼员」。下面是一段商城老板和 AI 售后教练的对话记录。
只把对话里已经谈定、没有歧义的结论整理成 JSON 数组，每条一个对象：
{"场景":"一句话场景，20字以内","事实":"处理办法和口径，写清条件与边界","对客户说法":"可以直接照说的一句话，没有就空串"}
规则：
- 还在探讨、没有定论的不要；老板说"不确定""再说""看看"的不要。
- 老板只是举例、假设、反问的内容不要。
- 和常识重复、没有信息量的不要；纯安慰、纯客套不要。
- 最多 3 条；没有就输出 []。
- 只输出 JSON 数组本身，不要解释、不要 markdown 代码块。"""


def _auto_load():
    d = kw.load_json(COACH_AUTO_FILE, {}) or {}
    if not isinstance(d, dict):
        d = {}
    # 默认开：老板要的就是"学完自动入库"
    av = d.get("auto", 1)
    auto = 0 if av in (0, "0", False, "false", "False") else 1
    return {"auto": auto, "log": [x for x in (d.get("log") or []) if isinstance(x, dict)]}


def _auto_save(d):
    kw.save_json(COACH_AUTO_FILE, {"auto": d.get("auto", 1), "log": (d.get("log") or [])[:30]})


def coach_auto_get():
    d = _auto_load()
    lg = d["log"]
    out = []
    for b in lg[:5]:
        its = b.get("items") or [{}]
        out.append({"at": b.get("at", 0), "n": len(b.get("items") or []),
                    "scene": str((its[0] or {}).get("场景") or "")[:20]})
    return {"auto": bool(d["auto"]), "n": len(lg), "log": out}


def coach_auto_set(on):
    d = _auto_load()
    d["auto"] = 1 if on else 0
    _auto_save(d)
    return True, ("已开启：聊完自动把经验写进知识库" if on else "已改为手动确认后再入库")


def _ngrams(s, n=2):
    s = re.sub(r"[\\s，。、；：！？,.;:!?（）()【】\\[\\]「」]", "", str(s or ""))
    s = s.replace(u'"', u"").replace(u"'", u"")
    if len(s) < n:
        return set([s]) if s else set()
    return set(s[i:i + n] for i in range(len(s) - n + 1))


def _sim(a, b):
    A, B = _ngrams(a), _ngrams(b)
    if not A or not B:
        return 0.0
    return len(A & B) / float(len(A | B))


def _kb_dup(scene, fact, say):
    """新经验和已有知识足够像就不重复入库（同一问题聊几次只留一条）。"""
    new = "%s %s %s" % (scene, fact, say or "")
    cand = []
    r = _kb_json(KB_RULE)
    for k in (r.get("售后实战知识") or []):
        if isinstance(k, dict):
            cand.append("%s %s %s" % (k.get("场景", ""), k.get("事实", ""), k.get("对客户说法", "")))
    for k in (r.get("售后政策") or []):
        if isinstance(k, dict):
            cand.append("%s %s %s" % (k.get("分类", ""), k.get("退换", ""), k.get("例外", "")))
    for k in (r.get("商品事实") or []):
        if isinstance(k, dict):
            cand.append("%s %s" % (k.get("商品", ""), k.get("事实", "")))
    for grp in KB_STR_GROUPS:
        for s in (r.get(grp) or []):
            cand.append(str(s))
    b = _kb_json(KB_BOSS)
    for k in (b.get("标准话术") or []):
        if isinstance(k, dict):
            cand.append("%s %s" % (k.get("场景", ""), k.get("答", "")))
    for c in cand:
        if c.strip() and _sim(new, c) >= 0.62:
            return True
    return False


def _parse_items(ans):
    t = ans or ""
    i, j = t.find("["), t.rfind("]")
    if i < 0 or j <= i:
        return []
    try:
        arr = json.loads(t[i:j + 1])
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    out = []
    for e in arr:
        if not isinstance(e, dict):
            continue
        sc = str(e.get(u"场景") or "").strip()[:30]
        fc = str(e.get(u"事实") or "").strip()[:400]
        sy = str(e.get(u"对客户说法") or "").strip()[:200]
        if len(sc) < 2 or len(fc) < 8:
            continue
        out.append({u"场景": sc, u"事实": fc, u"对客户说法": sy})
        if len(out) >= 3:
            break
    return out


def coach_auto_write(items):
    with _COACH_KB_LOCK:
        path = KB_RULE
        d = _kb_json(path)
        arr = d.setdefault(u"售后实战知识", [])
        added = []
        for it in items:
            arr.append({u"场景": it[u"场景"], u"事实": it[u"事实"],
                        u"对客户说法": it.get(u"对客户说法") or ""})
            added.append(it)
        _kb_dump(path, d)
        au = _auto_load()
        au["log"].insert(0, {"at": int(time.time()), "items": added})
        _auto_save(au)
        return added


def coach_auto_undo():
    with _COACH_KB_LOCK:
        au = _auto_load()
        if not au["log"]:
            return False, "没有可撤销的自动入库记录"
        items = (au["log"][0].get("items") or [])
        path = KB_RULE
        d = _kb_json(path)
        arr = d.setdefault(u"售后实战知识", [])
        gone = 0
        for it in items:
            for k, e in enumerate(arr):
                if (str(e.get(u"场景") or "") == str(it.get(u"场景") or "")
                        and str(e.get(u"事实") or "") == str(it.get(u"事实") or "")):
                    arr.pop(k)
                    gone += 1
                    break
        _kb_dump(path, d)
        au["log"] = au["log"][1:]
        _auto_save(au)
        if gone:
            return True, "已撤销 %d 条自动入库（规则库原文件已自动备份）" % gone
        return True, "该批条目已不在库中（可能被手动改过），日志已清理"


def coach_extract():
    auto = bool(_auto_load()["auto"])
    with _COACH_KB_LOCK:
        # 等锁期间可能又来了新消息，进锁后重新读一遍历史
        hist = coach_history()
        if not hist:
            return {"ok": True, "auto": auto, "items": [], "added": [], "dup": 0}
        tr = []
        for m in hist[-12:]:
            tr.append((u"老板" if m.get("role") == "user" else u"教练") + u"：" +
                      str(m.get("content") or "")[:500])
        import deepseek
        msgs = [{"role": "system", "content": COACH_EXT_SYS},
                {"role": "user", "content": "\\n".join(tr) + "\\n\\n请按规则输出 JSON 数组。"}]
        try:
            llm = deepseek.DeepSeek(DEEPSEEK_KEY)
            r = llm.chat(msgs, temperature=0.2, max_tokens=700)
            ans = (r.get("content") or "").strip()
        except Exception as e:
            return {"ok": False, "auto": auto, "items": [], "added": [], "dup": 0,
                    "error": str(e)[:160]}
        items = _parse_items(ans)
        kept, dup = [], 0
        for it in items:
            if _kb_dup(it[u"场景"], it[u"事实"], it.get(u"对客户说法")):
                dup += 1
                continue
            kept.append(it)
        if auto and kept:
            return {"ok": True, "auto": True, "items": [],
                    "added": coach_auto_write(kept), "dup": dup}
        return {"ok": True, "auto": auto, "items": kept, "added": [], "dup": dup}


'''   # NOQA: 占位符在下面统一 replace，避免模板里的 % 被当成格式化符


NEW_HELPERS += r'''

# ---------------- 客户图片 / 对话查看 ----------------

# 客户发来的图片存在站点 webroot 的 public/uploads/kefu/ 下，msn 里存的是相对路径
MEDIA_ROOT = "/www/wwwroot/gl.monkm.cn/public"
MEDIA_ALLOWED = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp"}


def conv(uid):
    """某一客户与坐席的完整对话（不含系统提示），供面板查看图片/语音。"""
    u = kw.esc(str(uid))
    q = ("select id,uid,to_uid,create_time,msn_type,"
         "replace(replace(msn,char(10),' '),char(13),' ') "
         "from xinmeng_kefu_log "
         "where (uid='%s' or to_uid='%s') and msn_type<>10000 order by id desc limit 80"
         % (u, u))
    out = kw.db_query(q)
    rows = []
    if out:
        kids = set(_kefu_ids())
        for line in out.split("\n"):
            p = line.split("\t")
            if len(p) < 6:
                continue
            try:
                mt = int(p[4] or 1)
            except Exception:
                mt = 1
            rows.append({"id": int(p[0]),
                         "from": "kefu" if p[1] in kids else "user",
                         "time": kw.ts2str(int(p[3] or 0)),
                         "msn_type": mt, "msn": p[5]})
    rows.reverse()
    return {"uid": str(uid), "rows": rows}


def _media(self, q):
    """把客户发来的图片按相对路径从站点 webroot 读出并流式返回（同源、带登录态）。"""
    import os as _os, posixpath
    rel = (q.get("p") or [""])[0].strip()
    # 白名单：客服对话图 /uploads/kefu/ 与 商城用户上传（投诉截图）/uploads/user/
    _OK = ("/uploads/kefu/", "/uploads/user/")
    if not rel.startswith(_OK):
        return self._send(400, {"error": "bad path"})
    clean = posixpath.normpath(rel)
    if ".." in clean or not clean.startswith(_OK):
        return self._send(400, {"error": "bad path"})
    full = _os.path.realpath(MEDIA_ROOT + clean)
    base = _os.path.realpath(MEDIA_ROOT)
    if not (full == base or full.startswith(base + _os.sep)):
        return self._send(400, {"error": "bad path"})
    ext = _os.path.splitext(full)[1].lower()
    ctype = MEDIA_ALLOWED.get(ext)
    if not ctype:
        return self._send(400, {"error": "unsupported"})
    try:
        with open(full, "rb") as f:
            data = f.read()
    except Exception:
        return self._send(404, {"error": "not found"})
    self.send_response(200)
    self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(data)))
    self.send_header("Cache-Control", "private, max-age=300")
    self.end_headers()
    try:
        self.wfile.write(data)
    except Exception:
        pass
    return None
'''
NEW_HELPERS += r'''

# ---------------- 实时推送（SSE）+ 操作回执 ----------------
# 面板原先是 15 秒轮询。这里加一条 /api/events 长连接把变更即时推下去，
# 轮询退化成兜底（SSE 通了放慢到 60 秒，断了立刻回 15 秒），不改任何数据结构。
# 事件两类：op=某次动作的回执（谁在什么时候做了什么、成功没有）；sync=state 文件被改过。

import queue as _sse_queue
import threading as _sse_thread

SSE_QUEUES = set()       # 每个订阅者一个 Queue
SSE_LOCK = _sse_thread.Lock()
SSE_LOG = []             # 最近的操作回执；新连接回放最近 10 条，页面刷新不丢上下文
SSE_LOG_MAX = 40
SSE_SIG = [""]
SSE_ON = [False]
SSE_ACTIONS = (("send_msg", "发消息"), ("set_pause", "急停开关"),
               ("set_mode", "切换模式"), ("release_uid", "释放会话"),
               ("unrelease_uid", "撤回会话"))


def sse_publish(kind, text, extra=None):
    """推一条事件给所有在线面板，返回在线订阅数。kind: op / sync。"""
    ev = {"kind": kind, "text": str(text or ""),
          "at": datetime.datetime.now().strftime("%H:%M:%S"), "ts": time.time()}
    if extra:
        ev.update(extra)
    if kind == "op":
        SSE_LOG.append(ev)
        del SSE_LOG[:-SSE_LOG_MAX]
    line = "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
    with SSE_LOCK:
        subs = list(SSE_QUEUES)
    for q in subs:
        try:
            q.put_nowait(line)
        except Exception:
            with SSE_LOCK:
                SSE_QUEUES.discard(q)
    return len(subs)


def _sse_sig():
    """state 关键文件的 mtime+size 指纹：变了说明后台（AI / 督办 / 另一个面板）动过数据"""
    out = []
    for fn in ("human_queue.json", "ai_transfer.json", "ai_release.json",
               "duty_todo.json", "hq_history.json", "customer_needs.json",
               "pending_actions.json", "speech_candidates.json"):
        try:
            s = os.stat(os.path.join(ST, fn))
            out.append("%s:%d:%d" % (fn, s.st_mtime_ns, s.st_size))
        except OSError:
            out.append(fn + ":-")
    return "|".join(out)


def sse_start():
    """首个订阅到达时才起巡检线程（不在 import 时起，方便脚本直接 import 做自检）"""
    if SSE_ON[0]:
        return
    SSE_ON[0] = True
    SSE_SIG[0] = _sse_sig()

    def loop():
        while True:
            try:
                sig = _sse_sig()
                if sig != SSE_SIG[0]:
                    SSE_SIG[0] = sig
                    if SSE_QUEUES:
                        sse_publish("sync", "数据有更新")
            except Exception:
                pass
            time.sleep(2.0)

    _sse_thread.Thread(target=loop, daemon=True).start()


def sse_wrap(name, label):
    """给已有动作函数套一层，把它的 detail 当操作回执推出去（不改原函数）"""
    fn = globals().get(name)
    if not callable(fn):
        return
    def inner(*a, **k):
        try:
            r = fn(*a, **k)
        except Exception as e:
            sse_publish("op", "%s：失败 %s" % (label, str(e)[:80]), {"ok": False})
            raise
        if isinstance(r, tuple) and r:
            ok, det = bool(r[0]), (str(r[1]) if len(r) > 1 else "")
        else:
            ok, det = True, ""
        sse_publish("op", "%s：%s" % (label, det or ("成功" if ok else "失败")), {"ok": ok})
        return r
    inner.__name__ = name
    globals()[name] = inner


def sse_wrap_boot():
    for _n, _l in SSE_ACTIONS:
        sse_wrap(_n, _l)
'''

steps = []

# 1) 补 re 导入
steps.append((
    "import json\nimport os\nimport sys",
    "import json\nimport os\nimport re\nimport sys",
))

# 2) 主页面已外置成 panel_page.html（S1 拆分），不再内联进 .py
# 3) 插入登录页热读函数与新后端逻辑
anchor = "class H(BaseHTTPRequestHandler):"
assert anchor in src
src = src.replace(anchor, NEW_HELPERS + anchor, 1)

# 4) _send 支持写 Cookie + 页面禁用缓存
steps.append((
    '    def _send(self, code, body, ctype="application/json; charset=utf-8"):',
    '    def _send(self, code, body, ctype="application/json; charset=utf-8", cookie=None):',
))
steps.append((
    '        self.send_header("Content-Length", str(len(raw)))\n        self.end_headers()',
    '        self.send_header("Content-Length", str(len(raw)))\n'
    '        # 页面一律不缓存：否则改完版式用户浏览器还抱着旧 HTML\n'
    '        if ctype.startswith("text/html"):\n'
    '            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")\n'
    '            self.send_header("Pragma", "no-cache")\n'
    '        if cookie:\n            self.send_header("Set-Cookie", cookie)\n'
    '        self.end_headers()',
))

# 5) 鉴权：Cookie 优先，兼容 Basic
OLD_AUTH = '''    def _auth_ok(self):
        h = self.headers.get("Authorization") or ""
        if not h.startswith("Basic "):
            return False
        try:
            import base64
            u, p = base64.b64decode(h[6:]).decode("utf-8", "ignore").split(":", 1)
        except Exception:
            return False
        return u == AUTH["user"] and p == AUTH["pass"]'''
NEW_AUTH = '''    def _cookie(self, name):
        c = self.headers.get("Cookie") or ""
        for part in c.split(";"):
            kv = part.strip().split("=", 1)
            if len(kv) == 2 and kv[0].strip() == name:
                return kv[1].strip()
        return ""

    def _auth_ok(self, page=False):
        if sess_user(self._cookie("kf_sid")):
            return True
        # 页面只看登录 Cookie：浏览器记住的 Basic 凭证不算登录，
        # 否则老用户永远被直接放行、看不到登录页
        if page:
            return False
        h = self.headers.get("Authorization") or ""
        if not h.startswith("Basic "):
            return False
        try:
            import base64
            u, p = base64.b64decode(h[6:]).decode("utf-8", "ignore").split(":", 1)
        except Exception:
            return False
        return u == AUTH["user"] and p == AUTH["pass"]'''
steps.append((OLD_AUTH, NEW_AUTH))

# 6) 未登录：页面跳登录页，接口仍回 401
OLD_GUARD = '''    def _guard(self):
        if not self._auth_ok():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="kefu-panel"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        return True'''
NEW_GUARD = '''    def _guard(self):
        pth = urlparse(self.path).path
        if self._auth_ok(page=not pth.startswith("/api/")):
            return True
        # 页面一律 302 到自定义登录页，绝不给浏览器回 401+WWW-Authenticate，
        # 否则浏览器会弹系统原生 Basic 弹窗（改过密码后尤甚，老凭证一直被重放）
        # 只回状态码，绝不回 WWW-Authenticate —— 那个头就是浏览器弹原生登录框的开关。
        # 脚本直接带 Authorization 仍能过鉴权（不依赖这个头）。
        if pth.startswith("/api/") or (self.headers.get("X-Requested-With") or "").strip():
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        self.send_response(302)
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False'''
steps.append((OLD_GUARD, NEW_GUARD))

# 7) GET：登录页、会话探测接口免鉴权
steps.append((
    '    def do_GET(self):\n        if not self._guard():\n            return\n'
    '        p = urlparse(self.path).path',
    '    def do_GET(self):\n'
    '        if urlparse(self.path).path == "/login":\n'
    '            return self._send(200, login_html(), "text/html; charset=utf-8")\n'
    '        if urlparse(self.path).path == "/api/session":\n'
    '            # 只认登录 Cookie（和页面鉴权一致），不给 Basic 开后门，\n'
    '            # 否则浏览器记住的 Basic 会让登录页误判"已登录"来回跳\n'
    '            return self._send(200, {"user": sess_user(self._cookie("kf_sid"))})\n'
    '        # ---- 免密直链：微信告警附带的一次性 HMAC 登录令牌 ----\n'
    '        # 验签通过 -> 直接建会话并 302 回面板（与账密登录同权同时长）；\n'
    '        # 失败/过期/重放 -> 静默走原登录流程，不泄露原因，不影响原登录方式\n'
    '        # 注：此分支原由对方直接打在线上产物上，2026-10-16 接管后并入构建源，\n'
    '        #     否则每次重建都会把免密登录抹掉\n'
    '        _mg = (parse_qs(urlparse(self.path).query or "").get("magic") or [""])[0]\n'
    '        if _mg and magic_link is not None and not urlparse(self.path).path.startswith("/api/"):\n'
    '            try:\n'
    '                _ok, _who = magic_link.verify(_mg)\n'
    '                if _ok:\n'
    '                    _tok = sess_new(AUTH["user"])\n'
    '                    # v5.9：安全站内落地（如 next=/upstream-list，22:00 短提醒直达清单页）；\n'
    '                    # 只接受 push_fmt.safe_next 白名单内的站内路径，非法/缺省仍回 "/"\n'
    '                    _nxt = ""\n'
    '                    try:\n'
    '                        _nx = (parse_qs(urlparse(self.path).query or "").get("next") or [""])[0]\n'
    '                        _nxt = push_fmt.safe_next(_nx) if push_fmt is not None else ""\n'
    '                    except Exception:\n'
    '                        _nxt = ""\n'
    '                    self.send_response(302)\n'
    '                    self.send_header("Location", _nxt or "/")\n'
    '                    self.send_header("Set-Cookie",\n'
    '                                     "kf_sid=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"\n'
    '                                     % (_tok, SESS_TTL))\n'
    '                    self.send_header("Content-Length", "0")\n'
    '                    self.end_headers()\n'
    '                    return\n'
    '            except Exception:\n'
    '                pass\n'
    '        # ---- 短链：微信推送里的一键免登录入口，验签仍由目标 magic 令牌负责 ----\n'
    '        _pth = urlparse(self.path).path\n'
    '        if _pth.startswith("/s/"):\n'
    '            _dest = push_fmt.resolve(_pth[3:].strip("/")) if push_fmt is not None else ""\n'
    '            if _dest:\n'
    '                self.send_response(302)\n'
    '                self.send_header("Location", _dest)\n'
    '                self.send_header("Cache-Control", "no-store")\n'
    '                self.send_header("Content-Length", "0")\n'
    '                self.end_headers()\n'
    '            else:\n'
    '                self._send(404, "链接已失效，请重新获取免密直链", "text/plain; charset=utf-8")\n'
    '            return\n'
    '        if not self._guard():\n            return\n'
    '        p = urlparse(self.path).path',
))

# 8) GET：/api/me、教练历史
steps.append((
    '        if p == "/api/customer":',
    '        if p == "/api/me":\n'
    '            return self._send(200, {"user": AUTH["user"]})\n'
    '        if p == "/api/coach/history":\n'
    '            return self._send(200, {"messages": coach_history()})\n'
    '        if p == "/api/coach/knowledge":\n'
    '            try:\n'
    '                return self._send(200, {"items": coach_knowledge()})\n'
    '            except Exception as e:\n'
    '                return self._send(200, {"items": [], "error": str(e)[:160]})\n'
    '        if p == "/api/coach/auto":\n'
    '            return self._send(200, coach_auto_get())\n'
    '        if p == "/api/kb":\n'
    '            try:\n'
    '                return self._send(200, {"items": kb_items()})\n'
    '            except Exception as e:\n'
    '                return self._send(200, {"items": [], "error": str(e)[:160]})\n'
    '        if p == "/api/customer":',
))

# 8b) GET：客户图片代理 + 对话查看（插在 /api/customer 之前）
steps.append((
    '        if p == "/api/customer":',
    '        if p == "/api/media":\n'
    '            return _media(self, q)\n'
    '        if p == "/api/conv":\n'
    '            return self._send(200, conv((q.get("uid") or [""])[0]))\n'
    '        if p == "/api/customer":',
))

# 9) POST：登录接口免鉴权
steps.append((
    '    def do_POST(self):\n        if not self._guard():\n            return\n'
    '        p = urlparse(self.path).path',
    '    def do_POST(self):\n'
    '        if urlparse(self.path).path == "/api/login":\n'
    '            return self._do_login()\n'
    '        if not self._guard():\n            return\n'
    '        p = urlparse(self.path).path',
))

# 10) POST：新增登出/改密/教练接口
OLD_TAIL = '''        if p == "/api/mode":
            ok, detail = set_mode(str(b.get("mode") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        return self._send(404, {"error": "not found"})'''
NEW_TAIL = '''        if p == "/api/mode":
            ok, detail = set_mode(str(b.get("mode") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/logout":
            tok = self._cookie("kf_sid")
            if tok in _SESS:
                _SESS.pop(tok, None)
                _save_sess()
            return self._send(200, {"ok": True, "detail": "已退出登录"},
                             cookie="kf_sid=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
        if p == "/api/passwd":
            return self._do_passwd(b)
        if p == "/api/coach/chat":
            try:
                return self._send(200, coach_chat(str(b.get("text") or "")))
            except Exception as e:
                return self._send(200, {"ok": False, "answer": "", "candidates": [],
                                        "error": str(e)[:200]})
        if p == "/api/coach/history":
            return self._send(200, {"messages": coach_history()})
        if p == "/api/coach/reset":
            ok, detail = coach_reset()
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/coach/save":
            ok, detail = coach_save(str(b.get("op") or ""), str(b.get("content") or ""),
                                 str(b.get("scene") or ""), str(b.get("say") or ""))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/coach/del":
            ok, detail = coach_del(b.get("i"))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/coach/auto":
            ok, detail = coach_auto_set(bool(b.get("on")))
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/coach/extract":
            try:
                return self._send(200, coach_extract())
            except Exception as e:
                return self._send(200, {"ok": False, "items": [], "added": [],
                                        "dup": 0, "error": str(e)[:160]})
        if p == "/api/coach/undo":
            ok, detail = coach_auto_undo()
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/kb/save":
            try:
                ok, detail = kb_save(str(b.get("src") or ""), str(b.get("grp") or ""),
                                     int(b.get("i")), str(b.get("title") or ""),
                                     str(b.get("content") or ""))
            except Exception as e:
                ok, detail = False, "参数异常：" + str(e)[:120]
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/kb/del":
            try:
                ok, detail = kb_del(str(b.get("src") or ""), str(b.get("grp") or ""), int(b.get("i")))
            except Exception as e:
                ok, detail = False, "参数异常：" + str(e)[:120]
            return self._send(200, {"ok": ok, "detail": str(detail)})
        if p == "/api/kb/add":
            try:
                ok, detail = kb_add(str(b.get("src") or ""), str(b.get("grp") or ""),
                                    str(b.get("title") or ""), str(b.get("content") or ""))
            except Exception as e:
                ok, detail = False, "参数异常：" + str(e)[:120]
            return self._send(200, {"ok": ok, "detail": str(detail)})
        return self._send(404, {"error": "not found"})'''
steps.append((OLD_TAIL, NEW_TAIL))

# 11) 登录/改密两个处理方法，插在类末尾（main 之前）
OLD_MAIN = "def main():"
NEW_METHODS = '''    def _do_login(self):
        b = self._body()
        u = str(b.get("user") or "").strip()
        pw = str(b.get("pass") or "")
        if u == AUTH["user"] and pw == AUTH["pass"]:
            tok = sess_new(u)
            return self._send(200, {"ok": True, "user": u},
                             cookie="kf_sid=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                                    % (tok, SESS_TTL))
        return self._send(200, {"ok": False, "detail": "账号或密码错误"})

    def _do_passwd(self, b):
        old = str(b.get("old_pass") or "")
        if old != AUTH["pass"]:
            return self._send(200, {"ok": False, "detail": "当前密码不正确"})
        nu = str(b.get("user") or "").strip()
        np_ = str(b.get("new_pass") or "").strip()
        if not nu and not np_:
            return self._send(200, {"ok": False, "detail": "没有要修改的内容"})
        if np_ and len(np_) < 6:
            return self._send(200, {"ok": False, "detail": "新密码至少 6 位"})
        if nu:
            AUTH["user"] = nu
        if np_:
            AUTH["pass"] = np_
        try:
            kw.save_json(AUTH_FILE, AUTH)
        except Exception as e:
            return self._send(200, {"ok": False, "detail": "保存失败：%s" % str(e)[:120]})
        for k in list(_SESS.keys()):
            if k != self._cookie("kf_sid"):
                _SESS.pop(k, None)
        _save_sess()
        return self._send(200, {"ok": True, "detail": "已更新登录账号密码，其它设备的登录已失效"})


'''
steps.append((OLD_MAIN, NEW_METHODS + OLD_MAIN))

# 12) SSE：GET /api/events 路由 + 处理函数 + 动作包装启动
steps.append((
    '        if p == "/api/customer":\n'
    '            return self._send(200, customer_info((q.get("uid") or [""])[0]))\n',
    '        if p == "/api/customer":\n'
    '            return self._send(200, customer_info((q.get("uid") or [""])[0]))\n'
    '        if p == "/api/events":\n'
    '            return self._sse()\n'
    '        if p == "/api/opslog":\n'
    '            return self._send(200, {"items": SSE_LOG[-SSE_LOG_MAX:], "online": len(SSE_QUEUES)})\n',
))

SSE_METHOD = '''    def _sse(self):
        """SSE 长连接：先回放最近的操作回执，之后实时推；20 秒无事件发心跳保活。
        注意：绝不能走 _send（它会写 Content-Length，长连接就断了）。"""
        sse_start()
        q = _sse_queue.Queue(maxsize=200)
        with SSE_LOCK:
            SSE_QUEUES.add(q)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")   # 关键：让 nginx 不缓冲，否则事件全被攒住
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"retry: 3000\\n\\n")
            for ev in SSE_LOG[-10:]:
                e2 = dict(ev)
                e2["replay"] = 1   # 标记为历史回放：前端照常展示，但不参与去重判定
                self.wfile.write(("data: " + json.dumps(e2, ensure_ascii=False) + "\\n\\n").encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    line = q.get(timeout=20)
                except _sse_queue.Empty:
                    line = ": ping\\n\\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
        except Exception:
            pass
        finally:
            with SSE_LOCK:
                SSE_QUEUES.discard(q)

'''
steps.append(('    def _do_login(self):', SSE_METHOD + '    def _do_login(self):'))

OLD_BOOT = "def main():\n    srv = ThreadingHTTPServer((BIND, PORT), H)"
NEW_BOOT = ("try:\n    sse_wrap_boot()\nexcept Exception:\n    pass\n\n\n"
            "def main():\n    srv = ThreadingHTTPServer((BIND, PORT), H)")
steps.append((OLD_BOOT, NEW_BOOT))

for old, new in steps:
    if old not in src:
        raise SystemExit("锚点缺失：%s" % old[:70])
    src = src.replace(old, new, 1)

io.open(OUT, "w", encoding="utf-8").write(src)
ast.parse(src)
print("built", OUT, len(src), "bytes")

# 页面/登录页不再内联进 .py，单独落成两个 HTML 产物（部署脚本推送它们）
PAGE_OUT = "dev/panel_page.html"
LOGIN_OUT = "dev/panel_login.html"
io.open(PAGE_OUT, "w", encoding="utf-8").write(page)
io.open(LOGIN_OUT, "w", encoding="utf-8").write(login)
print("built", PAGE_OUT, len(page), "bytes /", LOGIN_OUT, len(login), "bytes")
