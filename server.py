#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行中继服务 (Exec Relay) — 18888 常驻。

注册中心 + 任务队列中继。执行机在内网/防火墙后,主动连出注册并长轮询领任务;
控制端纯 HTTP 下发命令、收发文件、改名。命名持久化到 state.json。

协议见 docs/specs/2026-06-25-exec-relay-design.md。纯 stdlib。
"""
import argparse
import collections
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


# ---------------------------------------------------------------------------
# 注册中心状态
# ---------------------------------------------------------------------------
class Machine:
    __slots__ = ("hostname", "name", "addr", "last_seen", "online",
                 "queue", "cond")

    def __init__(self, hostname, name, addr):
        self.hostname = hostname
        self.name = name
        self.addr = addr
        self.last_seen = time.time()
        self.online = True
        self.queue = collections.deque()      # 待领取任务
        self.cond = threading.Condition()


MACHINES = {}            # hostname -> Machine
MACHINES_LOCK = threading.Lock()

RESULTS = {}             # task_id -> result dict (终态, 供 poll)
RESULTS_LOCK = threading.Lock()
WAITERS = {}             # task_id -> threading.Event
WAITERS_LOCK = threading.Lock()

STATE_FILE = None        # 由 main 设置
TOKEN = None
HOLD_TIMEOUT = 360       # 控制端 exec/put/get 阻塞等待上限(秒)
HEARTBEAT_TIMEOUT = 60   # 心跳超时(秒)判离线
TASK_TTL = 86400         # 结果保留时长, 过期清理


# ---------------------------------------------------------------------------
# 持久化 (仅别名)
# ---------------------------------------------------------------------------
def _load_state():
    if not STATE_FILE or not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state():
    if not STATE_FILE:
        return
    with MACHINES_LOCK:
        data = {
            h: {"name": m.name, "addr": m.addr}
            for h, m in MACHINES.items()
        }
    blob = json.dumps({"machines": data}, ensure_ascii=False, indent=2)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(blob)
    os.replace(tmp, STATE_FILE)


def _persisted_name(hostname):
    st = _load_state()
    return st.get("machines", {}).get(hostname, {}).get("name")


# ---------------------------------------------------------------------------
# 任务结果交付
# ---------------------------------------------------------------------------
def _deliver_result(task_id, result):
    """agent 回传或离线排空时调用: 落 results 并唤醒等待的控制端。"""
    with RESULTS_LOCK:
        RESULTS[task_id] = result
    with WAITERS_LOCK:
        ev = WAITERS.get(task_id)
    if ev:
        ev.set()


def _enqueue_and_wait(machine, task):
    """把任务入队并阻塞等结果, 超时返回 pending。"""
    ev = threading.Event()
    with WAITERS_LOCK:
        WAITERS[task["id"]] = ev
    with machine.cond:
        machine.queue.append(task)
        machine.cond.notify()
    if ev.wait(timeout=HOLD_TIMEOUT):
        with RESULTS_LOCK:
            return RESULTS.get(task["id"], {"error": "no result"})
    # 超时: 任务仍留在队列, agent 可继续执行, 控制端稍后 poll
    return {"pending": True, "task_id": task["id"]}


# ---------------------------------------------------------------------------
# 目标解析
# ---------------------------------------------------------------------------
class ResolveError(Exception):
    def __init__(self, code, msg):
        self.code = code
        self.msg = msg


def _resolve(to):
    with MACHINES_LOCK:
        m = MACHINES.get(to)              # hostname 精确匹配优先
        if m:
            return m
        hits = [x for x in MACHINES.values() if x.name == to]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise ResolveError("ambiguous",
                               "别名 %r 重名, 请用 hostname 精确指定" % to)
    raise ResolveError("notfound", "未找到目标 %r" % to)


def _require_online(machine):
    if not machine.online:
        raise ResolveError("offline",
                           "目标离线: %s" % machine.hostname)


# ---------------------------------------------------------------------------
# 离线巡检线程
# ---------------------------------------------------------------------------
def _offline_watcher():
    while True:
        time.sleep(10)
        now = time.time()
        to_drain = []
        with MACHINES_LOCK:
            for m in MACHINES.values():
                if m.online and now - m.last_seen > HEARTBEAT_TIMEOUT:
                    m.online = False
                    with m.cond:
                        drained = list(m.queue)
                        m.queue.clear()
                    to_drain.append(drained)
        for drained in to_drain:
            for t in drained:
                _deliver_result(t["id"], {
                    "error": "target offline",
                    "exit": -1, "stdout": "", "stderr": "target offline",
                })


def _gc_results():
    while True:
        time.sleep(300)
        now = time.time()
        with RESULTS_LOCK:
            stale = [tid for tid, r in RESULTS.items()
                     if now - r.get("_ts", 0) > TASK_TTL]
            for tid in stale:
                RESULTS.pop(tid, None)


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "ExecRelay/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(),
                                        fmt % args))

    # ---- helpers ---------------------------------------------------------
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端(常为 agent 长轮询超时后关闭连接)已不在, 静默
            pass

    def _body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:
            return None  # None 表示非法 JSON

    def _check_token(self, data):
        return data.get("token") == TOKEN

    # ---- GET -------------------------------------------------------------
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path.rstrip("/") or "/"

        if path == "/health":
            return self._send(200, {"status": "ok"})

        if path == "/list":
            if q.get("token", [None])[0] != TOKEN:
                return self._send(403, {"error": "invalid token"})
            return self._send(200, _list_machines())

        if path == "/tasks":
            token = q.get("token", [None])[0]
            if token != TOKEN:
                return self._send(403, {"error": "invalid token"})
            hostname = q.get("hostname", [None])[0]
            wait = float(q.get("wait", ["30"])[0] or 30)
            wait = max(0, min(wait, 60))
            return self._send(200, _fetch_tasks(hostname, wait))

        if path == "/poll":
            if q.get("token", [None])[0] != TOKEN:
                return self._send(403, {"error": "invalid token"})
            tid = q.get("task_id", [None])[0]
            with RESULTS_LOCK:
                r = RESULTS.get(tid)
            if r is None:
                return self._send(200, {"pending": True, "task_id": tid})
            return self._send(200, r)

        return self._send(404, {"error": "not found"})

    # ---- POST ------------------------------------------------------------
    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        data = self._body()
        if data is None:
            return self._send(400, {"error": "invalid json"})
        if not self._check_token(data):
            return self._send(403, {"error": "invalid token"})

        if path == "/register":
            return self._send(200, _register(data, self.client_address))
        if path == "/heartbeat":
            return self._send(200, _heartbeat(data))
        if path == "/exec":
            return self._send(200, _do_exec(data))
        if path == "/rename":
            return self._send(200, _do_rename(data))
        if path == "/put":
            return self._send(200, _do_put(data))
        if path == "/get":
            return self._send(200, _do_get(data))

        if path.startswith("/tasks/") and path.endswith("/result"):
            tid = path[len("/tasks/"):-len("/result")]
            return self._send(200, _accept_result(tid, data))

        return self._send(404, {"error": "not found"})


# ---------------------------------------------------------------------------
# 业务函数
# ---------------------------------------------------------------------------
def _register(data, client_addr):
    hostname = (data.get("hostname") or "").strip()
    if not hostname:
        return {"error": "hostname required"}
    name = (data.get("name") or "").strip()
    addr = "%s:%s" % client_addr
    with MACHINES_LOCK:
        m = MACHINES.get(hostname)
        if m is None:
            persisted = _persisted_name(hostname)
            m = Machine(hostname, persisted or name or hostname, addr)
            MACHINES[hostname] = m
        else:
            m.addr = addr
            # 别名以 state.json 为准; 若无且 agent 给了 name 则采用
            if not _persisted_name(hostname) and name:
                m.name = name
        m.last_seen = time.time()
        m.online = True
    _save_state()
    return {"ok": True, "hostname": hostname, "name": m.name}


def _heartbeat(data):
    hostname = (data.get("hostname") or "").strip()
    with MACHINES_LOCK:
        m = MACHINES.get(hostname)
        if m is None:
            return {"error": "not registered"}
        m.last_seen = time.time()
        m.online = True
    return {"ok": True}


def _fetch_tasks(hostname, wait):
    with MACHINES_LOCK:
        m = MACHINES.get(hostname)
    if m is None:
        return {"error": "not registered"}
    m.last_seen = time.time()
    m.online = True
    with m.cond:
        if not m.queue:
            m.cond.wait(timeout=wait)
        tasks = list(m.queue)
        # 一次只领一个, 减少中途掉线的爆炸半径
        if tasks:
            m.queue.popleft()
            tasks = tasks[:1]
        else:
            tasks = []
    return {"tasks": tasks}


def _do_exec(data):
    to = data.get("to")
    command = data.get("command", "")
    timeout = int(data.get("timeout", 300) or 300)
    if not to or not command:
        return {"error": "to and command required"}
    try:
        m = _resolve(to)
        _require_online(m)
    except ResolveError as e:
        return {"error": e.msg, "code": e.code}
    task = {"id": uuid.uuid4().hex[:16], "type": "exec",
            "command": command, "timeout": timeout,
            "created_at": time.time()}
    return _enqueue_and_wait(m, task)


def _do_put(data):
    to = data.get("to")
    path = data.get("path")
    content_b64 = data.get("content_b64", "")
    mode = data.get("mode")  # 可选, 如 "0644"
    if not to or not path:
        return {"error": "to and path required"}
    try:
        m = _resolve(to)
        _require_online(m)
    except ResolveError as e:
        return {"error": e.msg, "code": e.code}
    task = {"id": uuid.uuid4().hex[:16], "type": "put",
            "path": path, "content_b64": content_b64,
            "mode": mode, "created_at": time.time()}
    return _enqueue_and_wait(m, task)


def _do_get(data):
    to = data.get("to")
    path = data.get("path")
    if not to or not path:
        return {"error": "to and path required"}
    try:
        m = _resolve(to)
        _require_online(m)
    except ResolveError as e:
        return {"error": e.msg, "code": e.code}
    task = {"id": uuid.uuid4().hex[:16], "type": "get",
            "path": path, "created_at": time.time()}
    return _enqueue_and_wait(m, task)


def _do_rename(data):
    hostname = (data.get("hostname") or "").strip()
    name = (data.get("name") or "").strip()
    if not hostname or not name:
        return {"error": "hostname and name required"}
    with MACHINES_LOCK:
        m = MACHINES.get(hostname)
        if m is None:
            return {"error": "not registered"}
        m.name = name
    _save_state()
    return {"ok": True, "hostname": hostname, "name": name}


def _accept_result(task_id, data):
    hostname = (data.get("hostname") or "").strip()
    with MACHINES_LOCK:
        m = MACHINES.get(hostname)
    if m is None:
        return {"error": "not registered"}
    result = {
        "exit": data.get("exit", -1),
        "stdout": data.get("stdout", ""),
        "stderr": data.get("stderr", ""),
        "_ts": time.time(),
    }
    if "content_b64" in data:
        result["content_b64"] = data["content_b64"]
    if data.get("error"):
        result["error"] = data["error"]
    _deliver_result(task_id, result)
    return {"ok": True}


def _list_machines():
    now = time.time()
    with MACHINES_LOCK:
        return [{
            "hostname": m.hostname,
            "name": m.name,
            "online": m.online and now - m.last_seen <= HEARTBEAT_TIMEOUT,
            "last_seen": round(now - m.last_seen, 1),
            "addr": m.addr,
            "pending": len(m.queue),
        } for m in MACHINES.values()]


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main():
    global TOKEN, STATE_FILE, HOLD_TIMEOUT, HEARTBEAT_TIMEOUT
    ap = argparse.ArgumentParser(description="Exec relay server")
    ap.add_argument("--port", type=int, default=18888)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--token", required=True)
    ap.add_argument("--state", default="/pulp/relay/state.json")
    ap.add_argument("--hold-timeout", type=int, default=360)
    ap.add_argument("--heartbeat-timeout", type=int, default=60)
    args = ap.parse_args()

    TOKEN = args.token
    STATE_FILE = args.state
    HOLD_TIMEOUT = args.hold_timeout
    HEARTBEAT_TIMEOUT = args.heartbeat_timeout

    # 预加载别名: 即便 agent 未注册, 旧别名也保留
    st = _load_state().get("machines", {})
    with MACHINES_LOCK:
        for h, info in st.items():
            MACHINES[h] = Machine(h, info.get("name", h),
                                  info.get("addr", ""))

    threading.Thread(target=_offline_watcher, daemon=True).start()
    threading.Thread(target=_gc_results, daemon=True).start()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print("[relay] listening on %s:%d (pid %d)" % (args.host, args.port,
                                                    os.getpid()),
          file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("[relay] stopped", file=sys.stderr)


if __name__ == "__main__":
    main()
