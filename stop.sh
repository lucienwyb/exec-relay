#!/usr/bin/env bash
# 停止执行中继服务。端口默认 18888, 可用 PORT= 覆盖。
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
PORT="${PORT:-18888}"

# 找到监听该端口的 server.py 进程并停止
PID="$(pgrep -f "server.py --port $PORT" 2>/dev/null | grep -v $$ || true)"
if [ -z "$PID" ] && ! (ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null) | grep -q ":$PORT "; then
  echo "[stop] 端口 $PORT 无服务运行"
  exit 0
fi
if [ -n "$PID" ]; then
  kill $PID 2>/dev/null || true
  sleep 1
  kill -9 $PID 2>/dev/null || true
fi
echo "[stop] stopped pid=$PID (port=$PORT)"
