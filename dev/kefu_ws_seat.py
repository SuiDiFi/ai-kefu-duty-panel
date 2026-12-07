#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kefu_ws_seat.py —— 客服坐席 WebSocket 常驻（方案 B）

作用：以客服 k1 的身份建立真实的 WebSocket 长连接并保持在线，
      等价于「后台客服页面一直开着且登录着」，从根上解决在线状态自动关闭。

协议（从 kefukss 前端还原 + 实测握手确认）：
  连接   ws://127.0.0.1:26335/?type=kefu&token=<kefu-token>
  登录   {"type":"kefu_login","data":"<kefu-token>"}
  上线   {"type":"online","data":{"online":1}}
  后端对应 KefuHandler::online() -> 写 xinmeng_kefu.online + Redis online_at

边界：不读不写客户消息内容，收到消息只记类型；断线自动重连。
      服务器无 pip，故用标准库裸实现 WebSocket 客户端（屏蔽/解屏蔽/心跳）。
急停：touch /root/kefu_ops/state/pause  -> 不再连接并保持离线
      rm  /root/kefu_ops/state/pause   -> 恢复
"""
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
import datetime

HOST = "127.0.0.1"
PORT = 26335
BASE = "/root/kefu_ops"
LOGDIR = os.path.join(BASE, "logs")
LOG = os.path.join(LOGDIR, "kefu_ws_seat.log")
PAUSE = os.path.join(BASE, "state", "pause")
MYCNF = os.path.join(BASE, ".my.cnf")
MYSQL_DB = "monkm"
KEFU_TABLE = "xinmeng_kefu"
KEFU_ID = "k1"

ONLINE_RESEND_SEC = 60      # 每隔多久重新声明一次在线
RECONNECT_MIN = 3
RECONNECT_MAX = 30


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except Exception:
        pass
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def db_token():
    """从数据库读取客服 token（每次重连都重读，token 轮换也能跟上）。"""
    sql = "SELECT token FROM %s WHERE kefu_id='%s'" % (KEFU_TABLE, KEFU_ID)
    try:
        p = subprocess.run(
            ["mysql", "--defaults-file=" + MYCNF, MYSQL_DB, "-N", "-e", sql],
            capture_output=True, text=True, timeout=15)
        return (p.stdout or "").strip()
    except Exception as e:
        log("读 token 失败: %r" % (e,))
        return ""


class WS(object):
    """极简 WebSocket 客户端（仅够本项目用）。"""

    def __init__(self, host, port, path, timeout=10):
        self.s = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET %s HTTP/1.1\r\nHost: m.taojing.xyz\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
               "Origin: https://m.taojing.xyz\r\n\r\n" % (path, key))
        self.s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.s.recv(4096)
            if not chunk:
                raise IOError("握手无响应")
            buf += chunk
        if b"101" not in buf.split(b"\r\n")[0]:
            raise IOError("握手失败: %s" % buf.split(b"\r\n")[0])
        self.buf = buf.split(b"\r\n\r\n", 1)[1]
        self.s.settimeout(1.0)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise IOError("连接已关闭")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send_text(self, text):
        data = text.encode("utf-8")
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.s.sendall(bytes(hdr) + masked)

    def send_pong(self, payload):
        data = payload or b""
        hdr = bytearray([0x8A])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        self.s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv_frame(self):
        """返回 (opcode, payload_bytes)；超时返回 (None, b'')。"""
        try:
            b0, b1 = self._read(2)
        except socket.timeout:
            return None, b""
        opcode = b0 & 0x0F
        masked = b1 & 0x80
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read(8))[0]
        if masked:
            mask = self._read(4)
            raw = bytearray(self._read(n))
            for i in range(n):
                raw[i] ^= mask[i % 4]
            payload = bytes(raw)
        else:
            payload = self._read(n)
        return opcode, payload

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


def session(token):
    """建立一次会话：登录 + 上线，并持续收包直到断线。返回断线原因。"""
    path = "/?type=kefu&token=" + token
    ws = WS(HOST, PORT, path)
    log("WS 已连接（%s:%d）" % (HOST, PORT))
    ws.send_text(json.dumps({"type": "kefu_login", "data": token}, ensure_ascii=False))
    log("已发送 kefu_login")

    def online(v=1):
        ws.send_text(json.dumps({"type": "online", "data": {"online": v}}, ensure_ascii=False))

    last_online = 0.0
    deadline = time.time() + 3
    got_success = False
    while time.time() < deadline:          # 等服务端 success
        op, pl = ws.recv_frame()
        if op is None:
            continue
        if op == 0x1:
            try:
                m = json.loads(pl.decode("utf-8", "replace"))
            except Exception:
                m = {}
            if m.get("type") == "success":
                got_success = True
                break
        elif op == 0x9:
            ws.send_pong(pl)
    online(1)
    last_online = time.time()
    log("已上线 online=1%s" % ("" if got_success else "（未收到 success，仍已声明上线）"))

    while True:
        if os.path.exists(PAUSE):
            return "pause"
        if time.time() - last_online >= ONLINE_RESEND_SEC:
            online(1)
            last_online = time.time()
        op, pl = ws.recv_frame()
        if op is None:
            continue
        if op == 0x1:
            try:
                m = json.loads(pl.decode("utf-8", "replace"))
                t = m.get("type", "?")
            except Exception:
                t = "?"
            if t not in ("pong", "ping"):
                log("收到消息 type=%s" % t)
        elif op == 0x9:
            ws.send_pong(pl)
        elif op == 0x8:
            return "服务端关闭"


def main():
    log("=" * 60)
    log("kefu_ws_seat 启动（坐席 %s，目标 %s:%d）" % (KEFU_ID, HOST, PORT))
    backoff = RECONNECT_MIN
    while True:
        if os.path.exists(PAUSE):
            log("paused（state/pause 存在），不连接")
            time.sleep(10)
            continue
        token = db_token()
        if not token:
            log("未取到客服 token，%ss 后重试" % backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, RECONNECT_MAX)
            continue
        try:
            reason = session(token)
            log("会话结束：%s" % reason)
        except Exception as e:
            log("会话异常：%r" % (e,))
        backoff = min(max(backoff * 2, RECONNECT_MIN), RECONNECT_MAX)
        log("%ss 后重连" % backoff)
        time.sleep(backoff)


if __name__ == "__main__":
    main()
