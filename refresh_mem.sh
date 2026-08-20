#!/usr/bin/env bash
# 刷新 Claude 记忆中的 exec-relay 部署快照。start.sh 启动成功后自动调用。
# 每次重写 memory/exec-relay-deploy.md: 中继地址 / token / 已注册机器(实时查)。
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

PORT="${PORT:-18888}"
MEMDIR="${RELAY_MEMDIR:-/root/.claude/projects/-root-workspace/memory}"
MEMFILE="$MEMDIR/exec-relay-deploy.md"

# 中继地址: 用容器 IP (拿不到回退 localhost)
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
[ -n "$IP" ] || IP="127.0.0.1"
SERVER="http://$IP:$PORT"

TOKEN="$(cat .token 2>/dev/null || echo unknown)"

# 实时查已注册机器 (失败不影响写入)
MACHINES=""
if command -v curl >/dev/null 2>&1; then
  MACHINES="$(curl -s -m 3 -H "X-Relay-Token: $TOKEN" \
    "http://127.0.0.1:$PORT/list" 2>/dev/null \
    | python3 -c 'import json,sys
try:
    for m in json.load(sys.stdin):
        chans = m.get("channels", 0)
        print("- %s / 别名 %s / %s / %d通道 %s" % (
            m.get("hostname"), m.get("name"),
            "在线" if m.get("online") else "离线",
            chans, m.get("addr")))
except Exception:
    pass' 2>/dev/null)" || true
fi

mkdir -p "$MEMDIR"
cat > "$MEMFILE" <<EOF
---
name: exec-relay-deploy
description: exec-relay 中继的当前部署地址、token、已注册执行机与使用方式，供其他会话直接复用
metadata:
  type: project
---

> 本文件由 refresh_mem.sh 在每次 start.sh 启动后自动重新生成，内容以最新一次为准。

exec-relay（$DIR）部署快照（$(date '+%F %T')）:

- **中继**: \`$SERVER\`（容器内 0.0.0.0:$PORT 常驻, token 鉴权）。UDP 心跳口 18889。172.18.x.x 为 Docker bridge 网段, 仅在同宿主/同二层可达; 容器无宿主网卡, 外部直连需经宿主映射端口。
- **token**: \`$TOKEN\`, 即 \`$DIR/.token\`。token 即 root 凭据, 泄露需 stop.sh + rm .token + start.sh 换新。
- **已注册执行机**（cc list）:
${MACHINES:-- (无)}
- **控制端用法**: \`export RELAY_SERVER=$SERVER RELAY_TOKEN=$TOKEN\`, 然后 \`python3 $DIR/cc.py list|exec|put|get|rename|poll\`。exec 目标用 hostname 或别名。
- **多通道/冗余 (v2)**: 一台机器可多 agent 连接(每实例一个持久化 agent_id), 共享任务队列任一在线通道领任务; UDP 18889 心跳快速判活(40s 无信号判离线); agent 由 systemd Restart=always 托管 + 内部 watchdog 卡死自杀自愈。
- **Git**: origin=gitee.com:lucienwyb/exec-relay, github=github.com:lucienwyb/exec-relay。
- **已知问题**: 旧版 agent(无 agent_id)按(hostname,源IP)派生通道, 同机多实例会互相顶替。未修(start.sh 位置参数当 token 已修: 改用 TOKEN= 环境变量, 旧用法带告警兼容)。

**Why:** 跨对话可复用的部署事实, 由 start.sh 自动刷新保持最新。

**How to apply:** 新会话涉及 exec-relay 时直接复用上面的地址/token/命令, 操作前先 cc list 核对在线。
EOF
echo "[mem] 已刷新 $MEMFILE"
