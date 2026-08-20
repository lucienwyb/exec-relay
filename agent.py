#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行机客户端 (Python 3) — 常驻后台。

主动连出 18888 中继: 注册 -> 周期心跳 -> 长轮询领任务 -> 本地执行 -> 回传结果。
纯 stdlib。

后台常驻:
  nohup python3 agent.py --server http://HOST:18888 --token T \
      --name 可选别名 > /var/log/relay-agent.log 2>&1 &
"""
import argparse
import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request


SERVER = None
TOKEN = None
HOSTNAME = None
NAME = None
POLL_INTERVAL = 2.0


def _post(path, payload, timeout=30):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        SERVER + path, data=data,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _get(path, timeout=70):
    url = SERVER + path
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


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
                      % (HOSTNAME, r.get("name")), file=sys.stderr)
                return r.get("name")
            print("[agent] register refused: %s" % r, file=sys.stderr)
        except Exception as e:
            print("[agent] register error: %s" % e, file=sys.stderr)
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
        p = subprocess.run(
            command, shell=True, executable="/bin/bash",
            capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr, None
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") if isinstance(e.stdout, str) else ""
        err = (e.stderr or "") if isinstance(e.stderr, str) else ""
        if not isinstance(out, str):
            out = out.decode("utf-8", "replace") if out else ""
        if not isinstance(err, str):
            err = err.decode("utf-8", "replace") if err else ""
        return 124, out, err + "\n[timeout after %ds]" % timeout, None
    except Exception as e:
        return -1, "", str(e), str(e)


def do_put(task):
    path = task["path"]
    try:
        raw = base64.b64decode(task["content_b64"])
        with open(path, "wb") as f:
            f.write(raw)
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
        with open(path, "rb") as f:
            raw = f.read()
        return 0, base64.b64encode(raw).decode("ascii"), "", None
    except Exception as e:
        return -1, "", str(e), str(e)


def handle_task(task):
    ttype = task.get("type", "exec")
    tid = task["id"]
    if ttype == "exec":
        code, out, err, _ = run_command(task["command"],
                                        int(task.get("timeout", 300)))
        result = {"exit": code, "stdout": out, "stderr": err}
    elif ttype == "put":
        code, out, err, _ = do_put(task)
        result = {"exit": code, "stdout": out, "stderr": err}
    elif ttype == "get":
        code, content_b64, err, _ = do_get(task)
        result = {"exit": code, "stderr": err}
        if code == 0:
            result["content_b64"] = content_b64
    else:
        result = {"exit": -1, "stderr": "unknown task type: %s" % ttype}
    result["token"] = TOKEN
    result["hostname"] = HOSTNAME
    try:
        _post("/tasks/%s/result" % tid, result, timeout=30)
        print("[agent] task %s (%s) -> exit=%s"
              % (tid, ttype, result.get("exit")), file=sys.stderr)
    except Exception as e:
        print("[agent] result upload failed for %s: %s" % (tid, e),
              file=sys.stderr)


def worker_loop():
    while True:
        try:
            r = _get("/tasks?token=%s&hostname=%s&wait=30"
                     % (TOKEN, HOSTNAME), timeout=70)
            tasks = r.get("tasks", [])
            for t in tasks:
                threading.Thread(target=handle_task, args=(t,),
                                  daemon=True).start()
        except Exception as e:
            print("[agent] poll error: %s" % e, file=sys.stderr)
            time.sleep(POLL_INTERVAL)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main():
    global SERVER, TOKEN, HOSTNAME, NAME
    ap = argparse.ArgumentParser(description="Exec relay agent (py3)")
    ap.add_argument("--server", required=True,
                    help="relay URL, e.g. http://1.2.3.4:18888")
    ap.add_argument("--token", required=True)
    ap.add_argument("--hostname", default=None,
                    help="override hostname (default socket.gethostname())")
    ap.add_argument("--name", default=None, help="display alias")
    args = ap.parse_args()

    SERVER = args.server.rstrip("/")
    TOKEN = args.token
    HOSTNAME = args.hostname or socket.gethostname()
    NAME = args.name

    print("[agent] start: hostname=%s server=%s" % (HOSTNAME, SERVER),
          file=sys.stderr)
    register()
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    worker_loop()


if __name__ == "__main__":
    main()
