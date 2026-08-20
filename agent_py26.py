#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""执行机客户端 (Python 2.6) — 常驻后台, 多通道 + 自动恢复 (v2)。

主动连出中继: 注册 -> 周期心跳 + UDP ping -> 长轮询领任务 -> 本地执行 -> 回传结果。
纯 stdlib (urllib2 + httplib + threading + subprocess), 兼容 Python 2.6。

多通道 / 冗余 / 自动恢复:
  - agent_id: 每实例持久化唯一 ID (~/.relay-agent.id), 一台机器可多实例,
    各自独立通道; 中继按 hostname 归并共享任务队列。
  - UDP 心跳: 独立线程每 2s 发 UDP ping 快速判活, 不依赖 TCP 长连接。
  - 命令硬超时: 任务一律子进程化 + 超时 kill (2.6 用 select 轮询实现)。
  - watchdog: 主循环卡死超过 110s 自杀退出, 交由 systemd Restart=always 拉起。

注意 (2.6 限制):
  - 无 urllib.request, 用 urllib2。
  - subprocess 无 capture_output / check_output, 手动 PIPE + communicate()。
  - 无 with 语句用于 subprocess (Popen 支持 context manager 始于 2.7),
    改用 try/finally 显式 close 管道。
  - 无 f-string, 全部用 % / .format()。
  - 无 base64.b64encode->str 的 decode, bytes/str 不分, 直接当 str 用。
  - json 模块 2.6 已有, 可用。
  - socket.gethostname() 返回 str。

后台常驻:
  nohup python agent_py26.py --server http://HOST:18888 --token T \
      --name 可选别名 > /var/log/relay-agent.log 2>&1 &
"""
import base64
import binascii
import json
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from optparse import OptionParser

# py2/py3 双兼容 import (脚本本身按 2.6 语义写, 但加上兼容层后 py3 也能跑,
# 便于自测; 在 2.6 上走前一支)
try:
    import httplib  # py2
except ImportError:
    import http.client as httplib  # py3

try:
    import urllib2  # py2
except ImportError:
    from urllib import request as urllib2  # py3 (仅占位, 实际用 httplib)

try:
    from urlparse import urlparse  # py2
except ImportError:
    from urllib.parse import urlparse  # py3

try:
    unicode  # py2 内置
except NameError:
    unicode = str  # py3



SERVER = None
TOKEN = None
HOSTNAME = None
NAME = None
AGENT_ID = None
UDP_HOST = None
UDP_PORT = 18889
POLL_INTERVAL = 2.0
WATCHDOG_TIMEOUT = 110
WATCHDOG_TICK = 5

_watchdog_deadline = time.time() + WATCHDOG_TIMEOUT


def _agent_id_path():
    home = os.environ.get("HOME", "/root")
    return os.path.join(home, ".relay-agent.id")


def _load_or_create_agent_id():
    p = _agent_id_path()
    try:
        f = open(p)
        try:
            aid = f.read().strip()
        finally:
            f.close()
        if aid:
            return aid
    except Exception:
        pass
    aid = socket.gethostname() + "-" + binascii.hexlify(os.urandom(6)).decode("ascii")
    try:
        f = open(p, "w")
        try:
            f.write(aid)
        finally:
            f.close()
    except Exception:
        pass
    return aid


def _split_url():
    # 把 "http://host:port" 拆成 (host, port)
    rest = SERVER
    if rest.startswith("http://"):
        rest = rest[len("http://"):]
    elif rest.startswith("https://"):
        rest = rest[len("https://"):]
    if "/" in rest:
        rest = rest.split("/", 1)[0]
    if ":" in rest:
        host, port = rest.rsplit(":", 1)
        return host, int(port)
    return rest, 18888


def _http_request(method, path, payload=None, timeout=30):
    """统一 HTTP 调用, 返回解析后的 dict。token 走 header, 不落 query。"""
    host, port = _split_url()
    conn = httplib.HTTPConnection(host, port, timeout=timeout)
    try:
        headers = {"Content-Type": "application/json",
                   "X-Relay-Token": TOKEN}
        body = None
        if payload is not None:
            body = json.dumps(payload)
        conn.request(method, path, body, headers)
        resp = conn.getresponse()
        data = resp.read()
        try:
            return json.loads(data)
        except Exception:
            return {"error": "bad response", "raw": data}
    finally:
        conn.close()


def _post(path, payload, timeout=30):
    return _http_request("POST", path, payload, timeout)


def _get(path, timeout=70):
    return _http_request("GET", path, None, timeout)


# ---------------------------------------------------------------------------
# 注册 + 心跳
# ---------------------------------------------------------------------------
def register():
    while True:
        try:
            r = _post("/register",
                      {"token": TOKEN, "hostname": HOSTNAME, "name": NAME,
                       "agent_id": AGENT_ID})
            if r.get("ok"):
                print("[agent] registered as %s (name=%s agent_id=%s)"
                      % (HOSTNAME, r.get("name"), r.get("agent_id")))
                return r.get("name")
            print("[agent] register refused: %s" % r)
        except Exception as e:
            print("[agent] register error: %s" % e)
        time.sleep(POLL_INTERVAL)


def heartbeat_loop():
    while True:
        try:
            _post("/heartbeat", {"token": TOKEN, "hostname": HOSTNAME,
                                 "agent_id": AGENT_ID}, timeout=10)
        except Exception:
            pass
        time.sleep(15)


def udp_ping_loop():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    payload = json.dumps({"token": TOKEN, "hostname": HOSTNAME,
                          "agent_id": AGENT_ID})
    while True:
        try:
            sock.sendto(payload, (UDP_HOST, UDP_PORT))
        except Exception:
            pass
        time.sleep(2)


def watchdog_loop():
    global _watchdog_deadline
    while True:
        time.sleep(WATCHDOG_TICK)
        if time.time() > _watchdog_deadline:
            print("[agent] watchdog: worker loop stuck, exiting for restart")
            os.kill(os.getpid(), signal.SIGTERM)


def _poke_watchdog():
    global _watchdog_deadline
    _watchdog_deadline = time.time() + WATCHDOG_TIMEOUT


# ---------------------------------------------------------------------------
# 任务执行
# ---------------------------------------------------------------------------
def run_command(command, timeout):
    try:
        p = subprocess.Popen(
            command, shell=True, executable="/bin/bash",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = p.communicate(timeout=timeout)
            return p.returncode, out or "", err or "", None
        except TypeError:
            # py2.7 无 communicate(timeout): 用 select 轮询实现超时
            out = b""
            err = b""
            deadline = time.time() + timeout
            while time.time() < deadline:
                r, _, _ = select.select([p.stdout, p.stderr], [], [], 0.5)
                for f in r:
                    chunk = os.read(f.fileno(), 4096)
                    if chunk:
                        if f is p.stdout:
                            out += chunk
                        else:
                            err += chunk
                if p.poll() is not None:
                    break
            if p.poll() is None:
                p.kill()
                out2, err2 = p.communicate()
                return 124, out or "", (err or err2 or "") + "\n[timeout after %ds]" % timeout, None
            out2, err2 = p.communicate()
            return p.returncode, (out + out2) or "", (err + err2) or "", None
        except Exception as te:
            # 超时: 杀掉并收尾
            try:
                p.kill()
            except Exception:
                pass
            try:
                out, err = p.communicate()
            except Exception:
                out, err = "", ""
            return 124, out or "", (err or "") + "\n[timeout after %ds]" % timeout, None
    except Exception as e:
        return -1, "", str(e), str(e)


def do_put(task):
    path = task["path"]
    try:
        raw = base64.b64decode(task["content_b64"])
        f = open(path, "wb")
        try:
            f.write(raw)
        finally:
            f.close()
        mode = task.get("mode")
        if mode:
            try:
                os.chmod(path, int(str(mode), 8))
            except Exception:
                pass
        return 0, "", "wrote %d bytes to %s" % (len(raw), path), None
    except Exception as e:
        return -1, "", str(e), str(e)


def do_get(task):
    path = task["path"]
    try:
        f = open(path, "rb")
        try:
            raw = f.read()
        finally:
            f.close()
        # py2: b64encode 返回 str(可直连 JSON); py3: 返回 bytes, 需转 str
        b64 = base64.b64encode(raw)
        if not isinstance(b64, str):
            b64 = b64.decode("ascii")
        return 0, b64, "", None
    except Exception as e:
        return -1, "", str(e), str(e)


def _as_text(s):
    """2.6 下 stdout/stderr 是 str(bytes). 尽量转成可 JSON 的 unicode。"""
    if s is None:
        return ""
    if isinstance(s, unicode):
        return s
    try:
        return s.decode("utf-8", "replace")
    except Exception:
        try:
            return s.decode("latin-1")
        except Exception:
            return repr(s)


def handle_task(task):
    ttype = task.get("type", "exec")
    tid = task["id"]
    result = {}
    if ttype == "exec":
        code, out, err, _ = run_command(task["command"],
                                        int(task.get("timeout", 300)))
        result = {"exit": code, "stdout": _as_text(out),
                  "stderr": _as_text(err)}
    elif ttype == "put":
        code, out, err, _ = do_put(task)
        result = {"exit": code, "stdout": _as_text(out),
                  "stderr": _as_text(err)}
    elif ttype == "get":
        code, content_b64, err, _ = do_get(task)
        result = {"exit": code, "stderr": _as_text(err)}
        if code == 0:
            result["content_b64"] = content_b64
    else:
        result = {"exit": -1, "stderr": "unknown task type: %s" % ttype}
    result["token"] = TOKEN
    result["hostname"] = HOSTNAME
    result["agent_id"] = AGENT_ID
    # 回传带重试: 网络抖动不丢结果
    for attempt in range(5):
        try:
            _post("/tasks/%s/result" % tid, result, timeout=30)
            print("[agent] task %s (%s) -> exit=%s"
                  % (tid, ttype, result.get("exit")))
            return
        except Exception as e:
            print("[agent] result upload failed for %s (%d): %s"
                  % (tid, attempt + 1, e))
            time.sleep(2)


def worker_loop():
    global _watchdog_deadline
    while True:
        try:
            _poke_watchdog()
            r = _get("/tasks?hostname=%s&agent_id=%s&wait=30"
                     % (HOSTNAME, AGENT_ID), timeout=70)
            _poke_watchdog()
            tasks = r.get("tasks", [])
            for t in tasks:
                th = threading.Thread(target=handle_task, args=(t,))
                th.daemon = True
                th.start()
        except Exception as e:
            print("[agent] poll error: %s" % e)
            time.sleep(POLL_INTERVAL)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main():
    global SERVER, TOKEN, HOSTNAME, NAME, AGENT_ID, UDP_HOST, UDP_PORT
    ap = OptionParser(
        usage="%prog --server URL --token T [--hostname H] [--name N] "
              "[--udp-port P]")
    ap.add_option("--server", dest="server", default=None,
                  help="relay URL, e.g. http://1.2.3.4:18888")
    ap.add_option("--token", dest="token", default=None)
    ap.add_option("--hostname", dest="hostname", default=None,
                  help="override hostname (default socket.gethostname())")
    ap.add_option("--name", dest="name", default=None, help="display alias")
    ap.add_option("--udp-port", dest="udp_port", type="int", default=18889)
    opts, _ = ap.parse_args()
    if not opts.server or not opts.token:
        ap.error("--server 和 --token 必填")

    SERVER = opts.server.rstrip("/")
    TOKEN = opts.token
    HOSTNAME = opts.hostname or socket.gethostname()
    NAME = opts.name
    UDP_PORT = opts.udp_port
    AGENT_ID = _load_or_create_agent_id()

    # UDP 心跳目标是 HTTP 主机同一台的中继 UDP 口
    up = urlparse(SERVER)
    UDP_HOST = up.hostname or "127.0.0.1"

    print("[agent] start: hostname=%s agent_id=%s server=%s"
          % (HOSTNAME, AGENT_ID, SERVER))
    register()
    t = threading.Thread(target=heartbeat_loop)
    t.daemon = True
    t.start()
    if UDP_PORT > 0:
        t = threading.Thread(target=udp_ping_loop)
        t.daemon = True
        t.start()
    t = threading.Thread(target=watchdog_loop)
    t.daemon = True
    t.start()
    worker_loop()


if __name__ == "__main__":
    main()
