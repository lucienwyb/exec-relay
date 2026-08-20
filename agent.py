#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行机客户端 (Python 3) — 常驻后台, 多通道 + 自动恢复 (v2)。

主动连出中继: 注册 -> 周期心跳 + UDP ping -> 长轮询领任务 -> 本地执行 -> 回传结果。

多通道 / 冗余 / 自动恢复:
  - agent_id: 每实例持久化唯一 ID (~/.relay-agent.id), 一台机器可跑多个实例,
    各自占用独立通道; 中继按 hostname 归并到同一台机器的共享任务队列。
  - UDP 心跳: 独立线程每 2s 发 UDP ping, 快速判活, 不依赖 TCP 长连接。
  - 命令硬超时: 任务一律子进程化 + 超时 kill, 绝不让一条命令卡死主循环。
  - watchdog: 主循环若卡死超过 110s 直接自杀退出, 交由 systemd Restart=always
    拉起新实例。配合 UDP 心跳, 掉线自愈。
  - 结果回传带重试: 瞬时网络抖动不丢结果。

纯 stdlib。

后台常驻:
  nohup python3 agent.py --server http://HOST:18888 --token T \
      --name 可选别名 > /var/log/relay-agent.log 2>&1 &
"""
import argparse
import base64
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

try:
    import ssl
except ImportError:
    ssl = None

SERVER = None
TOKEN = None
HOSTNAME = None
NAME = None
AGENT_ID = None
UDP_HOST = None
UDP_PORT = 18889
POLL_INTERVAL = 2.0
WATCHDOG_TIMEOUT = 110      # 主循环心跳, 超过则自杀
WATCHDOG_TICK = 5

_watchdog_deadline = time.time() + WATCHDOG_TIMEOUT


def _agent_id_path():
    home = os.environ.get("HOME", "/root")
    return os.path.join(home, ".relay-agent.id")


def _load_or_create_agent_id():
    """持久化 agent_id, 保证重启后仍是同一通道身份。"""
    p = _agent_id_path()
    try:
        with open(p) as f:
            aid = f.read().strip()
        if aid:
            return aid
    except Exception:
        pass
    aid = socket.gethostname() + "-" + os.urandom(6).hex()
    try:
        with open(p, "w") as f:
            f.write(aid)
    except Exception:
        pass
    return aid


def _http_request(method, path, payload=None, timeout=30, headers=None):
    """统一 HTTP 调用。token 走 header, 不落 query 日志。"""
    hdrs = {
        "Content-Type": "application/json",
        "X-Relay-Token": TOKEN,
    }
    if headers:
        hdrs.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(SERVER + path, data=body, headers=hdrs,
                                 method=method)
    ctx = None
    if SERVER.startswith("https://") and ssl is not None:
        ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(path, payload, timeout=30):
    return _http_request("POST", path, payload, timeout)


def _get(path, timeout=70, headers=None):
    return _http_request("GET", path, None, timeout, headers)


# ---------------------------------------------------------------------------
# 注册 + 心跳
# ---------------------------------------------------------------------------
def register():
    while True:
        try:
            r = _post("/register", {
                "token": TOKEN, "hostname": HOSTNAME, "name": NAME,
                "agent_id": AGENT_ID,
            })
            if r.get("ok"):
                print("[agent] registered as %s (name=%s agent_id=%s)"
                      % (HOSTNAME, r.get("name"), r.get("agent_id")),
                      file=sys.stderr)
                return r.get("name")
            print("[agent] register refused: %s" % r, file=sys.stderr)
        except Exception as e:
            print("[agent] register error: %s" % e, file=sys.stderr)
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
    """UDP 心跳: 中继据此快速判活, 独立于 TCP/HTTP。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(2.0)
    payload = json.dumps({"token": TOKEN, "hostname": HOSTNAME,
                          "agent_id": AGENT_ID}).encode("utf-8")
    while True:
        try:
            sock.sendto(payload, (UDP_HOST, UDP_PORT))
        except Exception:
            pass
        time.sleep(2)


def watchdog_loop():
    """主循环卡死检测: 超过 WATCHDOG_TIMEOUT 未喂狗即自杀, 交 systemd 拉起。"""
    global _watchdog_deadline
    while True:
        time.sleep(WATCHDOG_TICK)
        if time.time() > _watchdog_deadline:
            print("[agent] watchdog: worker loop stuck, exiting for restart",
                  file=sys.stderr)
            os.kill(os.getpid(), signal.SIGTERM)


def _poke_watchdog():
    global _watchdog_deadline
    _watchdog_deadline = time.time() + WATCHDOG_TIMEOUT


# ---------------------------------------------------------------------------
# 任务执行
# ---------------------------------------------------------------------------
def _text(b):
    if isinstance(b, str):
        return b
    if isinstance(b, bytes):
        return b.decode("utf-8", "replace")
    return str(b)


def run_command(command, timeout):
    try:
        p = subprocess.Popen(command, shell=True, executable="/bin/bash",
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = p.communicate(timeout=timeout)
            return p.returncode, _text(out), _text(err), None
        except subprocess.TimeoutExpired:
            try:
                p.kill()
            except Exception:
                pass
            try:
                out, err = p.communicate()
            except Exception:
                out, err = b"", b""
            return 124, _text(out), _text(err) + "\n[timeout after %ds]" % timeout, None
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
    result["agent_id"] = AGENT_ID
    # 回传带重试: 网络抖动不丢结果
    for attempt in range(5):
        try:
            _post("/tasks/%s/result" % tid, result, timeout=30)
            print("[agent] task %s (%s) -> exit=%s"
                  % (tid, ttype, result.get("exit")), file=sys.stderr)
            return
        except Exception as e:
            print("[agent] result upload failed for %s (%d): %s"
                  % (tid, attempt + 1, e), file=sys.stderr)
            time.sleep(2)


def worker_loop():
    global _watchdog_deadline
    while True:
        try:
            _poke_watchdog()
            r = _get("/tasks?hostname=%s&agent_id=%s&wait=30"
                     % (HOSTNAME, AGENT_ID), timeout=70,
                     headers={"X-Relay-Token": TOKEN})
            _poke_watchdog()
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
    global SERVER, TOKEN, HOSTNAME, NAME, AGENT_ID, UDP_HOST, UDP_PORT
    ap = argparse.ArgumentParser(description="Exec relay agent (py3)")
    ap.add_argument("--server", required=True,
                    help="relay URL, e.g. http://1.2.3.4:18888")
    ap.add_argument("--token", required=True)
    ap.add_argument("--hostname", default=None,
                    help="override hostname (default socket.gethostname())")
    ap.add_argument("--name", default=None, help="display alias")
    ap.add_argument("--udp-port", type=int, default=18889)
    args = ap.parse_args()

    SERVER = args.server.rstrip("/")
    TOKEN = args.token
    HOSTNAME = args.hostname or socket.gethostname()
    NAME = args.name
    UDP_PORT = args.udp_port
    AGENT_ID = _load_or_create_agent_id()

    # UDP 心跳目标是 HTTP 主机同一台的中继 UDP 口
    from urllib.parse import urlparse
    up = urlparse(SERVER)
    UDP_HOST = up.hostname or "127.0.0.1"

    print("[agent] start: hostname=%s agent_id=%s server=%s"
          % (HOSTNAME, AGENT_ID, SERVER), file=sys.stderr)
    register()
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    if UDP_PORT > 0:
        threading.Thread(target=udp_ping_loop, daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()
    worker_loop()


if __name__ == "__main__":
    main()
