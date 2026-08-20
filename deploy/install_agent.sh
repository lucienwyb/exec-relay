#!/usr/bin/env bash
# 安装/更新 agent 的 systemd 托管 (自动恢复的核心)。
#
# 用法:
#   deploy/install_agent.sh SERVER_URL TOKEN [NAME]
#   例: deploy/install_agent.sh http://172.18.226.79:18888 jbjs2I2eZXf0P1Lqyntv my-worker-01
#
# 产物:
#   /var/lib/exec-relay/         agent_id 持久化目录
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
CONF_DIR=/etc/exec-relay

mkdir -p "$LIB" "$CONF_DIR"

cat > "$CONF_DIR/agent.conf" <<EOF
# exec-relay agent 配置 (由 install_agent.sh 生成)
SERVER=$SERVER_URL
TOKEN=$TOKEN
NAME=$NAME
# 运行用户 (默认 root; 需要 root 场景请保持, 否则建议改成专用用户)
USER=root
EOF

# agent_id 持久化: 首次安装即固定, 之后重启/重装都沿用同一通道身份
if [ ! -f "$LIB/agent.id" ]; then
  python3 - <<'PY' > "$LIB/agent.id"
import os, socket
print("%s-%s" % (socket.gethostname(), os.urandom(6).hex()))
PY
  echo "[install] 生成 agent_id: $(cat "$LIB/agent.id")"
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
ExecStart=$PY $SRC_DIR/$AGENT_SCRIPT --server \${SERVER} --token \${TOKEN} --name \${NAME}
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
