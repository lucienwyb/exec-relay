#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行中继控制端 cc — 子命令式 CLI。

查询已注册机器、向指定机器下发 bash 命令、收发文件、改名。纯 stdlib。

用法:
  cc list
  cc exec --to <hostname或别名> -- <命令...>
  cc exec --to worker-1 -- ls -la /tmp
  cc rename <hostname或别名> <新别名>
  cc put  <本地文件> <hostname或别名>:<远端路径>
  cc get  <hostname或别名>:<远端路径> <本地文件>
  cc poll <task_id>          # 对超时(pending)的任务再拉一次结果

环境变量:
  RELAY_SERVER  中继地址, 默认 http://127.0.0.1:18888
  RELAY_TOKEN   鉴权 token (必需)
"""
import argparse
import base64
import json
import os
import sys
import urllib.request
import urllib.error


def _server():
    s = os.environ.get("RELAY_SERVER", "http://127.0.0.1:18888").rstrip("/")
    return s


def _token():
    t = os.environ.get("RELAY_TOKEN")
    if not t:
        sys.exit("[cc] RELAY_TOKEN 未设置 (export RELAY_TOKEN=...)")
    return t


def _post(path, payload, timeout=380):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        _server() + path, data=data,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = {"error": str(e)}
        return body
    except Exception as e:
        return {"error": str(e)}


def _get(path, timeout=380):
    req = urllib.request.Request(_server() + path)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = {"error": str(e)}
        return body
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------
def cmd_list(args):
    r = _get("/list?token=%s" % _token())
    if "error" in r:
        sys.exit("[cc] %s" % r["error"])
    if not r:
        print("(无已注册机器)")
        return
    print("%-20s %-16s %-8s %-8s %-9s %s" %
          ("HOSTNAME", "NAME", "ONLINE", "PENDING", "CHANS", "ADDR"))
    for m in r:
        chans = m.get("channels", 0)
        state = m.get("channel_state")
        c = "%d" % chans
        if state:
            c += "(%s)" % ",".join(state)
        print("%-20s %-16s %-8s %-8s %-9s %s" % (
            m.get("hostname", ""),
            m.get("name", ""),
            "yes" if m.get("online") else "no",
            str(m.get("pending", 0)),
            c,
            m.get("addr", "")))


def cmd_exec(args):
    # 命令以单个字符串传入 (用引号包住整条命令), 避免空格/分号/引号被
    # shell 二次拆解。与 ssh host 'cmd' 习惯一致, 最可靠。
    command = args.command
    if not command:
        sys.exit("[cc] 缺少命令\n  用法: cc exec --to <目标> '<命令>'\n  例: cc exec --to worker-1 'echo hi; sleep 1; echo done'")
    r = _post("/exec", {"token": _token(), "to": args.to,
                        "command": command, "timeout": args.timeout})
    if "pending" in r and r["pending"]:
        print("[cc] 任务尚未返回 (pending), task_id=%s" % r.get("task_id"))
        print("[cc] 稍后用: cc poll %s" % r.get("task_id"))
        return
    if "error" in r:
        sys.exit("[cc] %s" % r["error"])
    out = r.get("stdout", "")
    err = r.get("stderr", "")
    if out:
        sys.stdout.write(out)
        if not out.endswith("\n"):
            sys.stdout.write("\n")
    if err:
        sys.stderr.write(err)
        if not err.endswith("\n"):
            sys.stderr.write("\n")
    sys.exit(r.get("exit", 0))


def cmd_rename(args):
    # rename 需要 hostname; 若给的是别名, 先查 list 解析
    hostname = _resolve_hostname(args.target)
    r = _post("/rename", {"token": _token(), "hostname": hostname,
                          "name": args.name})
    if "error" in r:
        sys.exit("[cc] %s" % r["error"])
    print("renamed %s -> %s" % (hostname, args.name))


def cmd_put(args):
    local = args.local
    if not os.path.exists(local):
        sys.exit("[cc] 本地文件不存在: %s" % local)
    with open(local, "rb") as f:
        content_b64 = base64.b64encode(f.read()).decode("ascii")
    to, rpath = _split_remote(args.remote)
    r = _post("/put", {"token": _token(), "to": to, "path": rpath,
                       "content_b64": content_b64, "mode": args.mode})
    if "pending" in r and r["pending"]:
        print("[cc] 上传尚未确认 (pending), task_id=%s" % r.get("task_id"))
        return
    if "error" in r:
        sys.exit("[cc] %s" % r["error"])
    if r.get("stdout"):
        print(r["stdout"])
    if r.get("stderr"):
        sys.stderr.write(r["stderr"] + "\n")
    print("[cc] put 完成 exit=%s" % r.get("exit"))


def cmd_get(args):
    to, rpath = _split_remote(args.remote)
    r = _post("/get", {"token": _token(), "to": to, "path": rpath})
    if "pending" in r and r["pending"]:
        print("[cc] 下载尚未返回 (pending), task_id=%s" % r.get("task_id"))
        return
    if "error" in r:
        sys.exit("[cc] %s" % r["error"])
    if r.get("exit", 0) != 0:
        if r.get("stderr"):
            sys.stderr.write(r["stderr"] + "\n")
        sys.exit(r.get("exit", 1))
    content_b64 = r.get("content_b64", "")
    raw = base64.b64decode(content_b64)
    with open(args.local, "wb") as f:
        f.write(raw)
    print("[cc] get 完成 %d bytes -> %s" % (len(raw), args.local))


def cmd_poll(args):
    r = _get("/poll?token=%s&task_id=%s" % (_token(), args.task_id))
    if "pending" in r and r["pending"]:
        print("仍在 pending, task_id=%s" % args.task_id)
        return
    if "error" in r:
        sys.exit("[cc] %s" % r["error"])
    out = r.get("stdout", "")
    err = r.get("stderr", "")
    if out:
        sys.stdout.write(out)
        if not out.endswith("\n"):
            sys.stdout.write("\n")
    if err:
        sys.stderr.write(err + "\n")
    sys.exit(r.get("exit", 0))


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _split_remote(remote):
    """'name_or_host:/path' -> (to, path)。"""
    if ":" not in remote:
        sys.exit("[cc] 远端格式应为 <机器>:<路径>, 如 worker-1:/tmp/x")
    to, path = remote.split(":", 1)
    return to, path


def _resolve_hostname(target):
    """别名 -> hostname; hostname 原样返回。"""
    r = _get("/list?token=%s" % _token())
    if "error" in r:
        sys.exit("[cc] %s" % r["error"])
    for m in r:
        if m.get("hostname") == target:
            return target
    hits = [m["hostname"] for m in r if m.get("name") == target]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        sys.exit("[cc] 别名 %r 重名, 请用 hostname" % target)
    sys.exit("[cc] 未找到 %r" % target)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        prog="cc", description="执行中继控制端")
    sub = ap.add_subparsers(dest="cmd")
    sub.required = True

    p_list = sub.add_parser("list", help="列出已注册机器")
    p_list.set_defaults(func=cmd_list)

    p_exec = sub.add_parser("exec", help="在目标机器执行命令")
    p_exec.add_argument("--to", required=True, help="hostname 或别名")
    p_exec.add_argument("--timeout", type=int, default=300)
    p_exec.add_argument("command", help="要执行的命令字符串 (用引号包住)")
    p_exec.set_defaults(func=cmd_exec)

    p_rename = sub.add_parser("rename", help="给机器改别名")
    p_rename.add_argument("target", help="hostname 或当前别名")
    p_rename.add_argument("name", help="新别名")
    p_rename.set_defaults(func=cmd_rename)

    p_put = sub.add_parser("put", help="上传文件到目标机器")
    p_put.add_argument("local", help="本地文件")
    p_put.add_argument("remote", help="机器:远端路径")
    p_put.add_argument("--mode", default=None, help="权限如 0644")
    p_put.set_defaults(func=cmd_put)

    p_get = sub.add_parser("get", help="从目标机器下载文件")
    p_get.add_argument("remote", help="机器:远端路径")
    p_get.add_argument("local", help="本地保存路径")
    p_get.set_defaults(func=cmd_get)

    p_poll = sub.add_parser("poll", help="拉取 pending 任务结果")
    p_poll.add_argument("task_id")
    p_poll.set_defaults(func=cmd_poll)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
