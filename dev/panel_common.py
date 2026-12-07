# -*- coding: utf-8 -*-
"""panel_common.py — 全局导入与常量（S2 拆分，2026-10-17）

原来这些东西躺在 kefu_panel.py 最上面，现在单独一份，避免每个业务模块
重复 `import kefu_watch as kw` 再各自算一遍路径。
值一律从 kefu_watch 派生，不要在这里写死第二份。
"""
import json
import os
import sys
import glob
import shutil
import datetime
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(_HERE, "ai"))

import kefu_watch as kw   # noqa: E402
import kefu_action as ka  # noqa: E402
import kefu_learn as kl   # noqa: E402
try:
    import kefu_rewrite as kr
except Exception:
    kr = None
try:
    import magic_link
except Exception:
    magic_link = None
try:
    import ticketsync as tsy
except Exception:
    tsy = None

BASE = kw.BASE
ST = kw.ST_DIR
AUDIT_DIR = os.path.join(BASE, "ai", "audit")
AI_LOG = os.path.join(BASE, "logs", "kefu_ai.log")
AI_CFG = os.path.join(BASE, "ai", "config.json")
AUTH_FILE = os.path.join(ST, "panel_auth.json")
MYCNF = os.path.join(BASE, ".my.cnf")
SPEECH_JSON = os.path.join(BASE, "ai", "speechcraft.json")
SPEECH_SYNC = os.path.join(BASE, "ai", "speech_sync.py")
DEEPSEEK_KEY = os.path.join(BASE, "ai", "deepseek.key")
BIND = os.environ.get("KEFU_PANEL_BIND", "127.0.0.1")
PORT = int(os.environ.get("KEFU_PANEL_PORT", "8899"))
AI_RELEASE = os.path.join(ST, "ai_release.json")
AI_AUTO = os.path.join(ST, "ai_auto.json")
AI_SILENCE = os.path.join(ST, "ai_transfer.json")
HUMAN_Q = os.path.join(ST, "human_queue.json")
# 历史待办：销账的待办整条转入这里留档，待办页按 uid 屏蔽，重新开单才解除
HQ_HIST = os.path.join(ST, "hq_history.json")
HQ_HIST_MAX = 300
# 客户需求档案：由 AI 的 save_requirement 工具写入（ai/datatools.py）
NEEDS_FILE = os.path.join(ST, "customer_needs.json")
PAUSE_FILE = kw.PAUSE_FILE
SERVICES = ["kefu-ai.service", "kefu-watch.service", "kefu-panel.service",
            "kefu-presence.service", "kefu-duty.timer", "kefu-speech-sync.timer"]

# ---------------- 多线程写锁（P1-1，2026-10-18 审查方指令）----------------
# 面板是 ThreadingHTTPServer：多个请求会同时对同一个 state JSON 做
# read-modify-write（销账留档 / 删留档 / 改客户需求），无锁时后写的整份覆盖先写的，
# 实测 20 并发归档只剩 1 条——历史待办是销账的唯一留痕，丢了不可逆。
# 用 RLock 而不是 Lock：hist_archive 会在 /api/hq_close 的锁内被调用，
# 普通 Lock 会自己锁死自己。
# ⚠️ 只挡本进程。kefu_ai 进程也会写 hq_history.json（它自己那份 hist_archive），
#    跨进程竞态要两边都用同一把文件锁才行——已登记到 SYNC.md 作为后续项，
#    本轮先按指令把面板侧补齐（手机端早就有 _LOCK，两端不对称的问题也在这解开）。
_WLOCK = threading.RLock()
