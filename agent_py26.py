#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""执行机客户端 (Python 2.6) — 常驻后台。

主动连出 18888 中继: 注册 -> 周期心跳 -> 长轮询领任务 -> 本地执行 -> 回传结果。
纯 stdlib (urllib2 + httplib + threading + subprocess), 兼容 Python 2.6。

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
import json
import os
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
    unicode  # py2 内置
except NameError:
    unicode = str  # py3



SERVER = None
TOKEN = None
HOSTNAME = None
NAME = None
POLL_INTERVAL = 2.0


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
    """统一 HTTP 调用, 返回解析后的 dict。"""
    host, port = _split_url()
    conn = httplib.HTTPConnection(host, port, timeout=timeout)
    try:
        headers = {"Content-Type": "application/json"}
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
                      {"token": TOKEN, "hostname": HOSTNAME, "name": NAME})
            if r.get("ok"):
                print("[agent] registered as %s (name=%s)"
                      % (HOSTNAME, r.get("name")))
                return r.get("name")
            print("[agent] register refused: %s" % r)
        except Exception as e:
            print("[agent] register error: %s" % e)
        time.sleep(POLL_INTERVAL)


def heartbeat_loop():
    while True:
        try:
            _post("/heartbeat", {"token": TOKEN, "hostname": HOSTNAME},
                  timeout=10)
        except Exception:
            pass
        time.sleep(15)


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
    try:
        _post("/tasks/%s/result" % tid, result, timeout=30)
        print("[agent] task %s (%s) -> exit=%s"
              % (tid, ttype, result.get("exit")))
    except Exception as e:
        print("[agent] result upload failed for %s: %s" % (tid, e))


def worker_loop():
    while True:
        try:
            r = _get("/tasks?token=%s&hostname=%s&wait=30"
                     % (TOKEN, HOSTNAME), timeout=70)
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
    global SERVER, TOKEN, HOSTNAME, NAME
    ap = OptionParser(usage="%prog --server URL --token T [--hostname H] [--name N]")
    ap.add_option("--server", dest="server", default=None,
                  help="relay URL, e.g. http://1.2.3.4:18888")
    ap.add_option("--token", dest="token", default=None)
    ap.add_option("--hostname", dest="hostname", default=None,
                  help="override hostname (default socket.gethostname())")
    ap.add_option("--name", dest="name", default=None, help="display alias")
    opts, _ = ap.parse_args()
    if not opts.server or not opts.token:
        ap.error("--server 和 --token 必填")

    SERVER = opts.server.rstrip("/")
    TOKEN = opts.token
    HOSTNAME = opts.hostname or socket.gethostname()
    NAME = opts.name

    print("[agent] start: hostname=%s server=%s" % (HOSTNAME, SERVER))
    register()
    t = threading.Thread(target=heartbeat_loop)
    t.daemon = True
    t.start()
    worker_loop()


if __name__ == "__main__":
    main()
