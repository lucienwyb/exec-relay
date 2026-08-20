#!/usr/bin/env bash
# 安装/更新 agent 的 systemd 托管 (自动恢复的核心)。
#
# 用法:
#   deploy/install_agent.sh SERVER_URL TOKEN [NAME]
#   例: deploy/install_agent.sh http://172.18.226.79:18888 jbjs2I2eZXf0P1Lqyntv my-worker-01
#
# 产物:
#   /opt/exec-relay/             agent 脚本副本 (稳定路径, 不随仓库移动)
#   /var/lib/exec-relay/         agent_id 持久化目录 (=HOME)
#   /etc/exec-relay/agent.conf   server/token/name 配置
#   /etc/systemd/system/exec-relay-agent.service  Restart=always
#
# 安装后: systemctl enable --now exec-relay-agent
set -e
SERVER_URL="${1:?用法: install_agent.sh SERVER_URL TOKEN [NAME]}"
TOKEN="${2:?缺少 TOKEN}"
NAME="${3:-}"
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LIB=/var/lib/exec-relay
OPT=/opt/exec-relay
CONF_DIR=/etc/exec-relay

mkdir -p "$LIB" "$OPT" "$CONF_DIR"

# 复制 agent 脚本到稳定路径: ExecStart 指向这里, 仓库 git-pull/移动/删除都不影响服务
for s in agent.py agent_py26.py; do
  if [ -f "$SRC_DIR/$s" ]; then
    cp -f "$SRC_DIR/$s" "$OPT/$s"
  fi
done
chmod 0755 "$OPT"/*.py 2>/dev/null || true

cat > "$CONF_DIR/agent.conf" <<EOF
# exec-relay agent 配置 (由 install_agent.sh 生成)
SERVER=$SERVER_URL
TOKEN=$TOKEN
NAME=$NAME
# 运行用户 (默认 root; 需要 root 场景请保持, 否则建议改成专用用户)
USER=root
EOF

# agent_id 持久化: 写到 agent.py 实际读取的路径 $HOME/.relay-agent.id
# (systemd unit 里 HOME=/var/lib/exec-relay -> 落 /var/lib/exec-relay/.relay-agent.id)
# 首次安装即固定, 之后重启/重装都沿用同一通道身份
ID_FILE="$LIB/.relay-agent.id"
if [ ! -f "$ID_FILE" ]; then
  python3 - <<'PY' > "$ID_FILE"
import os, socket
print("%s-%s" % (socket.gethostname(), os.urandom(6).hex()))
PY
  chmod 600 "$ID_FILE"
  echo "[install] 生成 agent_id: $(cat "$ID_FILE")"
fi

# 选脚本: py3 环境优先 agent.py, 否则退回 agent_py26.py
if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,7) else 1)' 2>/dev/null; then
  AGENT_SCRIPT=agent.py
  PY=python3
else
  AGENT_SCRIPT=agent_py26.py
  if command -v python2 >/dev/null 2>&1; then
    PY=python2
  else
    PY=python
  fi
fi
echo "[install] 使用 $AGENT_SCRIPT ($PY)"

# --name 仅在 NAME 非空时下发, 避免空值展开成裸 --name 触发 argparse 报错
if [ -n "$NAME" ]; then
  NAME_ARG="--name \${NAME}"
else
  NAME_ARG=""
fi

cat > /etc/systemd/system/exec-relay-agent.service <<EOF
[Unit]
Description=Exec Relay Agent (auto-recovering worker channel)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${USER:-root}
EnvironmentFile=-$CONF_DIR/agent.conf
Environment=HOME=/var/lib/exec-relay
ExecStart=$PY $OPT/$AGENT_SCRIPT --server \${SERVER} --token \${TOKEN} $NAME_ARG
# 自动恢复核心: 崩溃/被 kill/watchdog 自杀后总是拉起
Restart=always
RestartSec=3
StartLimitIntervalSec=0
# 看门狗对偶: 系统级还兜一层 (agent 内部 watchdog 会先自杀)
TimeoutStopSec=10
# 防误杀父进程组
KillMode=mixed
# 日志
StandardOutput=append:/var/log/relay-agent.log
StandardError=append:/var/log/relay-agent.log

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
echo "[install] 完成。启动: systemctl enable --now exec-relay-agent"
echo "[install] 查看: journalctl -u exec-relay-agent -f 或 tail -f /var/log/relay-agent.log"
