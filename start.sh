#!/usr/bin/env bash
# 启动执行中继服务常驻后台。
# 端口默认 18888 (容器映射到宿主的端口, 执行机可从外部连入)。
#   注: 8999 没做端口映射, 外部连不进来; 18888 已映射, 故默认用 18888。
# 用法: ./start.sh
#   TOKEN=xxx ./start.sh        # 显式指定 token (推荐)
#   PORT=19999 ./start.sh       # 自定义端口
#   UDP_PORT=18889 ./start.sh   # 自定义 UDP 心跳口
#   ./start.sh                  # 无 TOKEN 时读 .token, 没有则自动生成
# 注意: 不再用位置参数传 token。旧的 `./start.sh <TOKEN>` 仍兼容, 但会打告警,
#   且容易把误传的参数当 token, 请改用 TOKEN= 环境变量。
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

PORT="${PORT:-18888}"
TOKEN_FILE="$DIR/.token"
if [ -n "$TOKEN" ]; then
  : # 环境变量优先, 显式且不易误传
elif [ -n "$1" ]; then
  # 兼容旧用法 ./start.sh <TOKEN>: 告警后接受, 避免静默误用
  echo "[start] 警告: 位置参数传 token 已弃用, 请改用 'TOKEN=$1 ./start.sh'" >&2
  TOKEN="$1"
elif [ -f "$TOKEN_FILE" ]; then
  TOKEN="$(cat "$TOKEN_FILE")"
else
  TOKEN="$(head -c 16 /dev/urandom | base64 | tr -d '/+=' | head -c 20)"
  echo "$TOKEN" > "$TOKEN_FILE"
  chmod 600 "$TOKEN_FILE"
  echo "[start] 生成新 token 并存入 $TOKEN_FILE"
fi

# 用端口是否在监听来判断, 避免误匹配脚本自身
if (ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null) | grep -q ":$PORT "; then
  echo "[start] 端口 $PORT 已被占用 (服务已在运行?)"
  exit 0
fi

nohup python3 "$DIR/server.py" \
  --port "$PORT" \
  --udp-port "${UDP_PORT:-18889}" \
  --token "$TOKEN" \
  --state "$DIR/state.json" \
  > "$DIR/server.log" 2>&1 &
echo "[start] server pid=$!, token=$TOKEN, port=$PORT (udp ${UDP_PORT:-18889})"
echo "[start] 执行机连: --server http://<宿主名或IP>:$PORT --token $TOKEN"
echo "[start] 控制端用: export RELAY_SERVER=http://127.0.0.1:$PORT RELAY_TOKEN=$TOKEN"
# 刷新 Claude 记忆里的部署快照 (失败不阻塞)
"$DIR/refresh_mem.sh" >/dev/null 2>&1 || true
