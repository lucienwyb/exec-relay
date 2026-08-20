#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行中继服务 (Exec Relay) — HTTP 18888 + UDP 18889 常驻。

注册中心 + 任务队列中继。执行机在内网/防火墙后,主动连出注册并长轮询领任务;
控制端纯 HTTP 下发命令、收发文件、改名。命名持久化到 state.json。

多通道 / 冗余 / 自动恢复 (v2):
  - 身份与连接解耦: hostname 是机器身份, 一台机器可同时建立多条 agent 连接
    (每条连接一个 agent_id), 共享同一任务队列。任务只出队一次, 任一在线
    通道领走即消费, 其余通道空闲等待。
  - UDP 心跳 (18889): agent 每 2s 发 UDP ping 快速判活。服务端对任一通道,
    HTTP(长轮询/心跳) 与 UDP 两个信号都可刷新其存活时间; 任一连续 UDP_TIMEOUT
    无信号则该通道判离线摘除。UDP 无握手、无状态, 恢复即重新可见。
  - 自动恢复: agent 端由 systemd Restart=always 托管 + 内部 watchdog; 服务端
    对离线通道立即摘除并释放任务, 不产生僵尸状态。

协议见 docs/specs/2026-06-25-exec-relay-design.md。纯 stdlib。
"""
import argparse
import collections
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# 常驻线程里传参用的"全局单例" —— 在一个进程里只有一个 relay 实例, 够用
_udp_socket = None

# 允许出现在 log_message 的 header 名 (含 token 也不落日志)
_LOG_SAFE_HEADERS = {
    "content-type": True,
    "user-agent": True,
    "host": True,
    "content-length": True,
}


# ---------------------------------------------------------------------------
# 注册中心状态
# ---------------------------------------------------------------------------
class Channel:
    """一条 agent 连接。agent_id 唯一标识。"""
    __slots__ = ("agent_id", "addr", "last_seen", "online")

    def __init__(self, agent_id, addr):
        self.agent_id = agent_id
        self.addr = addr
        self.last_seen = time.time()
        self.online = True


class Machine:
    """一台执行机 = hostname + 别名 + 共享任务队列 + 多条通道。"""
    __slots__ = ("hostname", "name", "last_seen", "online",
                 "channels", "queue", "cond")

    def __init__(self, hostname, name):
        self.hostname = hostname
        self.name = name
        self.last_seen = time.time()
        self.online = True
        self.channels = {}            # agent_id -> Channel
        self.queue = collections.deque()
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
HEARTBEAT_TIMEOUT = 60   # 无通道(仅持久化别名)时的离线阈值(秒)
UDP_TIMEOUT = 40         # 有通道时的离线阈值: 任一信号(HTTP/UDP)刷新,
                         # agent 心跳 15s / UDP 2s 一拍, 40s 留足慢网余量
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
            h: {"name": m.name, "channels": list(m.channels.keys())}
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
def _touch_machine(machine):
    """任一信号刷新机器级与在线通道的存活时间。"""
    machine.last_seen = time.time()
    machine.online = True
    for ch in machine.channels.values():
        ch.last_seen = time.time()
        ch.online = True


def _prune_offline(machine, now):
    """移除离线通道; 若全部离线则整机离线。返回被摘除的通道列表。"""
    pruned = []
    for aid, ch in list(machine.channels.items()):
        if ch.online and now - ch.last_seen > UDP_TIMEOUT:
            ch.online = False
            pruned.append(ch)
    if not machine.channels or not any(
            ch.online for ch in machine.channels.values()):
        machine.online = False
        if not machine.channels:
            machine.last_seen = now
    for ch in pruned:
        del machine.channels[ch.agent_id]
    return pruned


def _offline_watcher():
    while True:
        time.sleep(5)
        now = time.time()
        to_drain = []
        with MACHINES_LOCK:
            for m in list(MACHINES.values()):
                # 没有通道, 但最近有 HTTP 心跳: 宽松点, 不立即判死
                if m.channels:
                    _prune_offline(m, now)
                elif m.online and now - m.last_seen > HEARTBEAT_TIMEOUT:
                    m.online = False
                if not m.online:
                    with m.cond:
                        drained = list(m.queue)
                        m.queue.clear()
                    if drained:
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
# UDP 心跳服务 (18889)
# ---------------------------------------------------------------------------
def _start_udp(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    s.settimeout(1.0)
    globals()["_udp_socket"] = s
    print("[relay] udp heartbeat on udp://0.0.0.0:%d" % port,
          file=sys.stderr)

    def serve():
        while True:
            try:
                data, addr = s.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                payload = json.loads(data.decode("utf-8", "replace"))
            except Exception:
                continue
            if payload.get("token") != TOKEN:
                continue
            hostname = payload.get("hostname", "")
            agent_id = payload.get("agent_id", "")
            if not hostname or not agent_id:
                continue
            with MACHINES_LOCK:
                m = MACHINES.get(hostname)
                if m is None:
                    continue
                ch = m.channels.get(agent_id)
                if ch is None:
                    continue
                ch.last_seen = time.time()
                ch.online = True
                m.last_seen = time.time()
                m.online = True
            # 不回包: 无状态 ping, 减少放大面

    threading.Thread(target=serve, daemon=True).start()


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "ExecRelay/2.0"

    def log_message(self, fmt, *args):
        # 默认会把完整请求行(含 query 里的 token)打进日志, 必须脱敏。
        # 只保留 method + path(去 query) + 少量安全 header。
        try:
            parts = args[0].split(" ")
            method = parts[0]
            path = parts[1]
            path = path.split("?", 1)[0]        # 去掉 query
            line = "%s %s" % (method, path)
            safe = " ".join(
                "%s=%s" % (k, v)
                for k, v in self.headers.items()
                if k.lower() in _LOG_SAFE_HEADERS)
            msg = "%s [%s] %s" % (self.log_date_time_string(), line, safe)
        except Exception:
            msg = "%s [redacted]" % self.log_date_time_string()
        sys.stderr.write(msg + "\n")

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
            pass

    def _body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:
            return None  # None 表示非法 JSON

    def _token(self):
        """header X-Relay-Token 优先, 兼容旧 query 传参。"""
        h = self.headers.get("X-Relay-Token")
        if h:
            return h.strip()
        return self.headers.get("Authorization", "").strip()

    def _check_token(self, data):
        h = self._token()
        if h == TOKEN:
            return True
        return data.get("token") == TOKEN

    # ---- GET -------------------------------------------------------------
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path.rstrip("/") or "/"
        # GET 没有 body, token 只能从 header 取; query 传参兼容保留
        h = self.headers.get("X-Relay-Token")
        tk = (h or q.get("token", [None])[0] or "").strip()

        if path == "/health":
            return self._send(200, {"status": "ok"})

        if path == "/list":
            if tk != TOKEN:
                return self._send(403, {"error": "invalid token"})
            return self._send(200, _list_machines())

        if path == "/tasks":
            if tk != TOKEN:
                return self._send(403, {"error": "invalid token"})
            hostname = q.get("hostname", [None])[0]
            agent_id = q.get("agent_id", [None])[0]
            wait = float(q.get("wait", ["30"])[0] or 30)
            wait = max(0, min(wait, 60))
            return self._send(200, _fetch_tasks(hostname, agent_id, wait))

        if path == "/poll":
            if tk != TOKEN:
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
    agent_id = (data.get("agent_id") or "").strip()
    if not agent_id:
        # 旧版 agent 没有 agent_id: 以 (hostname, addr) 派生, 保持每连接一条通道
        agent_id = "legacy:%s:%s" % (hostname, client_addr[0])
    name = (data.get("name") or "").strip()
    addr = "%s:%s" % client_addr
    with MACHINES_LOCK:
        m = MACHINES.get(hostname)
        if m is None:
            persisted = _persisted_name(hostname)
            m = Machine(hostname, persisted or name or hostname)
            MACHINES[hostname] = m
        else:
            # 别名以 state.json 为准; 若无且 agent 给了 name 则采用
            if not _persisted_name(hostname) and name:
                m.name = name
        ch = m.channels.get(agent_id)
        if ch is None:
            ch = Channel(agent_id, addr)
            m.channels[agent_id] = ch
        else:
            ch.addr = addr
        ch.last_seen = time.time()
        ch.online = True
        m.last_seen = time.time()
        m.online = True
    _save_state()
    return {"ok": True, "hostname": hostname, "name": m.name,
            "agent_id": agent_id}


def _heartbeat(data):
    """心跳即软注册: server 重启后旧通道丢失, 靠 agent 心跳自动重建通道。"""
    hostname = (data.get("hostname") or "").strip()
    agent_id = (data.get("agent_id") or "").strip()
    with MACHINES_LOCK:
        m = MACHINES.get(hostname)
        if m is None:
            name = (data.get("name") or "").strip()
            m = Machine(hostname, _persisted_name(hostname) or name or hostname)
            MACHINES[hostname] = m
        if agent_id:
            ch = m.channels.get(agent_id)
            if ch is None:
                ch = Channel(agent_id, "")
                m.channels[agent_id] = ch
            ch.last_seen = time.time()
            ch.online = True
        m.last_seen = time.time()
        m.online = True
    return {"ok": True}


def _fetch_tasks(hostname, agent_id, wait):
    with MACHINES_LOCK:
        m = MACHINES.get(hostname)
        if m is None:
            return {"error": "not registered"}
        # 该通道刷新存活
        ch = None
        if agent_id:
            ch = m.channels.get(agent_id)
            if ch is not None:
                ch.last_seen = time.time()
                ch.online = True
        m.last_seen = time.time()
        m.online = True
        # 离线通道不应继续领任务
        if ch is not None and not ch.online:
            return {"tasks": [], "offline": True}
    # 锁外等待: 绝不能在持有全局 MACHINES_LOCK 时 cond.wait,
    # 否则一个通道的长轮询会冻结整个注册中心。
    with m.cond:
        if not m.queue:
            m.cond.wait(timeout=wait)
        # 再次检查队列(被唤醒后)
        if m.queue:
            task = m.queue.popleft()
            tasks = [task]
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
    # 同一任务只收第一个结果 (双通道/重试最多只会有一个真正执行, 先到先得,
    # 后到的不覆盖, 防止把已交付的结果替换成重复/过期版本)
    with RESULTS_LOCK:
        if task_id in RESULTS:
            return {"ok": True, "dup": True}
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
        out = []
        for m in MACHINES.values():
            chans = sorted(
                ("offline" if not ch.online else
                 "online" if now - ch.last_seen <= UDP_TIMEOUT else "stale"
                 for ch in m.channels.values()))
            addr = ", ".join(ch.addr for ch in m.channels.values() if ch.addr)
            online = m.online and (
                (now - m.last_seen <= HEARTBEAT_TIMEOUT) or bool(m.channels))
            out.append({
                "hostname": m.hostname,
                "name": m.name,
                "online": online,
                "last_seen": round(now - m.last_seen, 1),
                "addr": addr,
                "pending": len(m.queue),
                "channels": len(m.channels),
                "channel_state": chans,
            })
        return out


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main():
    global TOKEN, STATE_FILE, HOLD_TIMEOUT, HEARTBEAT_TIMEOUT, UDP_TIMEOUT
    ap = argparse.ArgumentParser(description="Exec relay server")
    ap.add_argument("--port", type=int, default=18888)
    ap.add_argument("--udp-port", type=int, default=18889,
                    help="UDP 心跳端口 (0 关闭)")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--token", required=True)
    ap.add_argument("--state", default="/pulp/relay/state.json")
    ap.add_argument("--hold-timeout", type=int, default=360)
    ap.add_argument("--heartbeat-timeout", type=int, default=60)
    ap.add_argument("--udp-timeout", type=int, default=40)
    args = ap.parse_args()

    TOKEN = args.token
    STATE_FILE = args.state
    HOLD_TIMEOUT = args.hold_timeout
    HEARTBEAT_TIMEOUT = args.heartbeat_timeout
    UDP_TIMEOUT = args.udp_timeout

    # 预加载别名: 即便 agent 未注册, 旧别名也保留。
    # 预载机器没有通道, 视为离线, 直到有 agent 通道真正注册才上线。
    st = _load_state().get("machines", {})
    with MACHINES_LOCK:
        for h, info in st.items():
            m = Machine(h, info.get("name", h))
            m.online = False
            MACHINES[h] = m

    threading.Thread(target=_offline_watcher, daemon=True).start()
    threading.Thread(target=_gc_results, daemon=True).start()

    if args.udp_port > 0:
        _start_udp(args.udp_port)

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
