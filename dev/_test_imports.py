# -*- coding: utf-8 -*-
"""S2 拆分后的 import 冒烟：用桩替换 kw/ka/kl，把所有 panel_*.py 与主文件真的 import 一遍。

为什么需要：拆模块最容易犯的错就是漏 import（新文件里用了 kw/os/json 但没 import），
这种错 `py_compile` 查不出来，只有真的 import 或跑到那一步才会炸。
这里 import 的是**函数体内也会用到的名字之外**的部分——模块级全部名字，外加
"主文件 import 块里列的名字是否真的都存在"（漏一个 import 就少了那个名字）。

用法：C:/Python314/python.exe dev/_test_imports.py
"""
import io
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
FAILS = []


def ok(cond, name, extra=""):
    if cond:
        print("  ok  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s %s" % (name, extra))


def main():
    tmp = tempfile.mkdtemp(prefix="s2imp_")
    try:
        # 1) 拷源码 + 写桩
        mods = ["panel_common.py", "panel_shared.py", "panel_ops.py", "panel_data.py",
                "panel_mall.py", "panel_aftersale.py", "panel_cfg.py", "kefu_panel_v4.py"]
        for m in mods:
            shutil.copy(os.path.join(HERE, m), os.path.join(tmp, m))
        io.open(os.path.join(tmp, "kefu_watch.py"), "w", encoding="utf-8").write('''
BASE = "/tmp/fake_kefu_ops"
ST_DIR = "/tmp/fake_kefu_ops/state"
PAUSE_FILE = "/tmp/fake_kefu_ops/state/pause"
def load_json(p, d=None): return d
def save_json(p, d): return True
def load_cfg(): return {"db": "monkm"}
def load_kefu_ids(db="monkm"): return []
def esc(s): return str(s or "")
def now_str(): return "2026-10-17 00:00:00"
def db_query(sql, *a, **k): return ""
def ws_send(cfg, uid, gid, t=4): return True
''')
        io.open(os.path.join(tmp, "kefu_action.py"), "w", encoding="utf-8").write('''
WHITELIST = {"send_msg": {}, "manual": {}, "resend_card": {}, "swap_goods": {}}
def get(aid): return None
def pending(): return []
def precheck(it): return {"结论": ""}
def confirm(aid, override_text=None, by="human"): return True, "ok"
def reject(aid, by="human", note=""): return True, "ok"
def swap_exec(**kw): return True, "ok"
''')
        io.open(os.path.join(tmp, "kefu_learn.py"), "w", encoding="utf-8").write('''
def adopt(*a, **k): return True, "ok"
def drop(*a, **k): return True, "ok"
def list_pending(): return []
''')
        sys.path.insert(0, tmp)

        print("A. 逐个 import 各模块")
        for m in ("panel_common", "panel_ops", "panel_mall", "panel_aftersale",
                  "panel_cfg", "panel_data"):
            try:
                __import__(m)
                ok(True, "import " + m)
            except Exception as e:
                ok(False, "import " + m, "%s: %s" % (type(e).__name__, e))

        print("B. import 主文件（会把上面全部连带 import，并执行到 AUTH = ensure_auth()）")
        try:
            import kefu_panel_v4 as P
            ok(True, "import kefu_panel_v4")
        except Exception as e:
            ok(False, "import kefu_panel_v4", "%s: %s" % (type(e).__name__, e))
            print("\nFAILS=%d" % len(FAILS))
            return 1

        print("C. 关键名字都在主文件里（HTTP 层要用的）")
        need = ["AUTH", "BASE", "ST", "kw", "ka", "kl", "kr", "magic_link",
                "page_html", "overview", "stream", "stats", "demands",
                "hist_load", "hist_save", "hist_archive", "hist_reopen", "hist_closed_uids",
                "complains", "complain_get", "complain_reply", "complain_wait",
                "customer_info", "sandbox", "send_msg", "speech_list", "speech_edit",
                "speech_del", "sync_speech", "models_get", "model_save",
                "af_tier_get", "af_tier_set", "ai_auto_get", "ai_auto_set",
                "swap_pre", "swap_approve", "hanging_supplement",
                "ops_state", "ops_set", "ops_gate", "wl_status",
                "release_uid", "unrelease_uid", "set_pause", "set_mode",
                "open_cplts", "sync_get", "sync_set", "sync_view",
                "needs_load", "needs_save", "db_write", "db_rows", "_norm_txt",
                "_swap_index", "_hanging_scan", "_acts_with_link", "_cplt_need_flag",
                "_esc_sql", "_kefu_ids", "H", "main"]
        miss = [n for n in need if not hasattr(P, n)]
        ok(not miss, "C1 全部 %d 个名字可解析" % len(need), "缺: %s" % miss)

        print("D. 模块边界没串（每个名字只在一个业务模块里定义）")
        import panel_ops, panel_mall, panel_aftersale, panel_cfg, panel_data
        owners = {"AUTH": panel_ops, "wl_status": panel_ops, "ops_check": panel_ops,
                  "overview": panel_data, "stats": panel_data, "demands": panel_data,
                  "complains": panel_mall, "customer_info": panel_mall,
                  "hanging_supplement": panel_aftersale, "swap_pre": panel_aftersale,
                  "models_get": panel_cfg, "af_tier_get": panel_cfg}
        for n, m in owners.items():
            ok(hasattr(m, n), "D %s 在 %s" % (n, m.__name__))

        print("E. 循环 import 不存在（能 import 成功本身就是证明，这里再确认一遍依赖方向）")
        src = io.open(os.path.join(HERE, "panel_mall.py"), encoding="utf-8").read()
        ok("from panel_aftersale import" not in src, "E1 panel_mall 不反向依赖 panel_aftersale")
        src = io.open(os.path.join(HERE, "panel_aftersale.py"), encoding="utf-8").read()
        ok("from panel_mall import" in src, "E2 panel_aftersale -> panel_mall（单向）")
        src = io.open(os.path.join(HERE, "panel_cfg.py"), encoding="utf-8").read()
        ok("from panel_" not in src.replace("from panel_common", ""),
           "E3 panel_cfg 只依赖 panel_common（最底层）")

        print("G. 每个文件用到的全局名都能解析（拆模块最容易漏的就是这个）")
        # co_names 里混着属性名（foo.bar 的 bar），用 ast 把属性名剔掉，剩下的才是全局名。
        # 只 import 成功是查不出来的 —— 函数体里那个名字要跑到那一步才会 NameError。
        import ast as _ast
        import builtins as _bi

        def globals_used(path):
            src = io.open(path, encoding="utf-8").read()
            tree = _ast.parse(src)
            attrs = set()
            bound = set()          # 函数内 `import hashlib` 也算（IMPORT_NAME 会把模块名塞进 co_names）
            for n in _ast.walk(tree):
                if isinstance(n, _ast.Attribute):
                    attrs.add(n.attr)
                elif isinstance(n, (_ast.Import, _ast.ImportFrom)):
                    if isinstance(n, _ast.ImportFrom) and n.module:
                        bound.add(n.module)          # from xml.etree import ...
                        bound |= set(n.module.split("."))
                    for a in n.names:
                        bound.add(a.name)            # import urllib.request → "urllib.request"
                        bound |= set(a.name.split("."))
                        if a.asname:
                            bound.add(a.asname)
                elif isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef,
                                    _ast.ClassDef)):
                    bound.add(n.name)          # 方法名（do_GET/log_message）不是全局
            co = compile(src, path, "exec")
            names, stack = set(), [co]
            while stack:
                c = stack.pop()
                names |= set(c.co_names)
                for k in c.co_consts:
                    if hasattr(k, "co_names"):
                        stack.append(k)
            return sorted(n for n in names - attrs - bound
                          if not n.startswith("__") and n not in dir(_bi))

        for fn, mod in [("kefu_panel_v4.py", P), ("panel_ops.py", panel_ops),
                        ("panel_mall.py", panel_mall), ("panel_aftersale.py", panel_aftersale),
                        ("panel_cfg.py", panel_cfg), ("panel_data.py", panel_data)]:
            miss = [n for n in globals_used(os.path.join(HERE, fn))
                    if not hasattr(mod, n)]
            ok(not miss, "G %s 全局名齐了（%d 个）" % (fn, len(globals_used(os.path.join(HERE, fn)))),
               "缺: %s" % miss)

        print("H. 上线产物 kefu_panel_v5.py（构建器还往里塞了登录页/SSE/教练/知识库几段）")
        v5src = os.path.join(HERE, "kefu_panel_v5.py")
        shutil.copy(v5src, os.path.join(tmp, "kefu_panel_v5.py"))
        try:
            import kefu_panel_v5 as P5
            ok(True, "H1 import kefu_panel_v5")
        except Exception as e:
            ok(False, "H1 import kefu_panel_v5", "%s: %s" % (type(e).__name__, e))
            P5 = None
        if P5 is not None:
            miss = [n for n in globals_used(v5src) if not hasattr(P5, n)]
            ok(not miss, "H2 产物全局名齐了", "缺: %s" % miss)
            for n in ["overview", "swap_pre", "hanging_supplement", "complains",
                      "models_get", "ops_gate", "wl_status", "sync_get", "page_html",
                      "login_html", "tsy", "kw"]:
                ok(hasattr(P5, n), "H3 产物有 %s" % n)

        print("F. 构建产物（login_html 是构建器注入的，源文件里本来就没有）")
        v5 = os.path.join(HERE, "kefu_panel_v5.py")
        if os.path.exists(v5):
            t5 = io.open(v5, encoding="utf-8").read()
            ok("def login_html():" in t5, "F1 产物里有 login_html 定义")
            ok("login_html()" in t5.replace("def login_html():", ""),
               "F2 do_GET 真的调了 login_html()")
            ok("def page_html():" in t5, "F3 产物里有 page_html 定义")
            ok("from panel_common import" in t5 and "from panel_aftersale import" in t5,
               "F4 产物带着各模块 import（拆分没被构建器吃掉）")
        else:
            ok(False, "F1 没找到构建产物 dev/kefu_panel_v5.py（先跑 _build_v5.py）")

        print("")
        print("FAILS=%d" % len(FAILS))
        return 1 if FAILS else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        sys.path.remove(tmp)


if __name__ == "__main__":
    sys.exit(main())
