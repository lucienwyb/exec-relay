#!/usr/bin/env bash
# 安装/更新 agent 的 systemd 托管 (自动恢复的核心)。
# 兼容非 root: 自动按权限分流 —— root 走系统级, 普通用户走用户级 systemd。
#
# 用法:
#   deploy/install_agent.sh [--hostname 唯一名] SERVER_URL TOKEN [NAME]
#   例: deploy/install_agent.sh http://172.18.226.79:18888 jbjs2I2eZXf0P1Lqyntv my-worker-01
#       deploy/install_agent.sh --hostname euler http://172.18.226.79:18888 jbjs2I2eZXf0P1Lqyntv
#   --hostname: 覆盖注册主机名 (默认 socket.gethostname())。克隆/模板镜像默认名易撞车,
#               撞车会被中继并成已有机器的第2通道而非独立机器, 加新机务必给唯一名。
#
# 产物 (root / 普通用户 分别落在不同位置):
#   root:      /opt/exec-relay/             agent 脚本副本
#              /var/lib/exec-relay/         agent_id 持久化 (=HOME)
#              /etc/exec-relay/agent.conf   server/token/name 配置
#              /etc/systemd/system/exec-relay-agent.service  Restart=always
#   普通用户:  ~/.exec-relay/               脚本副本 + agent_id (=HOME) + 配置 + 日志
#              ~/.config/systemd/user/exec-relay-agent.service  Restart=always
#
# 安装后: root -> systemctl enable --now exec-relay-agent
#         用户 -> systemctl --user enable --now exec-relay-agent
#                (并需 enable-linger 保持登出后常驻, 脚本会尝试/提示)
set -e

# ---- 先解析可选 --hostname, 再取位置参数 SERVER_URL TOKEN [NAME] ----
HOSTNAME_OVERRIDE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --hostname)
      HOSTNAME_OVERRIDE="${2:?--hostname 需要一个值}"
      shift 2
      ;;
    --hostname=*)
      HOSTNAME_OVERRIDE="${1#--hostname=}"
      shift
      ;;
    *)
      break
      ;;
  esac
done

SERVER_URL="${1:?用法: install_agent.sh [--hostname 唯一名] SERVER_URL TOKEN [NAME]}"
TOKEN="${2:?缺少 TOKEN}"
NAME="${3:-}"
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

# ---- 权限分流: 路径 / unit 位置 / systemctl 调用方式 ----
if [ "$(id -u)" = "0" ]; then
  # root: 系统级
  LIB=/var/lib/exec-relay
  SCRIPT_DIR=/opt/exec-relay
  CONF_DIR=/etc/exec-relay
  UNIT_DIR=/etc/systemd/system
  UNIT_FILE="$UNIT_DIR/exec-relay-agent.service"
  SYSTEMCTL="systemctl"
  WANTEDBY=multi-user.target
  RUN_USER="User=${USER:-root}"
  LOG_FILE=/var/log/relay-agent.log
  UNIT_HOME=/var/lib/exec-relay
else
  # 普通用户: 全部落 $HOME, 用户级 systemd
  LIB="$HOME/.exec-relay"
  SCRIPT_DIR="$LIB"                      # 脚本副本就放 LIB 里
  CONF_DIR="$LIB"
  UNIT_DIR="$HOME/.config/systemd/user"
  UNIT_FILE="$UNIT_DIR/exec-relay-agent.service"
  SYSTEMCTL="systemctl --user"
  WANTEDBY=default.target
  RUN_USER=""                            # 用户级 unit 不能也不必指定 User=
  LOG_FILE="$LIB/relay-agent.log"
  UNIT_HOME="$LIB"
fi
mkdir -p "$LIB" "$SCRIPT_DIR" "$CONF_DIR" "$UNIT_DIR"

# 复制 agent 脚本到稳定路径: ExecStart 指向这里, 仓库 git-pull/移动/删除都不影响服务
for s in agent.py agent_py26.py; do
  if [ -f "$SRC_DIR/$s" ]; then
    cp -f "$SRC_DIR/$s" "$SCRIPT_DIR/$s"
  fi
done
chmod 0644 "$SCRIPT_DIR"/*.py 2>/dev/null || true

cat > "$CONF_DIR/agent.conf" <<EOF
# exec-relay agent 配置 (由 install_agent.sh 生成)
SERVER=$SERVER_URL
TOKEN=$TOKEN
NAME=$NAME
HOSTNAME=$HOSTNAME_OVERRIDE
USER=${USER:-root}
EOF
chmod 600 "$CONF_DIR/agent.conf"

# agent_id 持久化: 写到 agent.py 实际读取的路径 $HOME/.relay-agent.id
# (unit 里 Environment=HOME=$UNIT_HOME -> 落 $UNIT_HOME/.relay-agent.id, 与此处一致)
# 首次安装即固定, 之后重启/重装都沿用同一通道身份
# 前缀用注册主机名 (优先 --hostname, 否则 socket.gethostname()), 让 agent_id 与机器身份一致
ID_FILE="$UNIT_HOME/.relay-agent.id"
if [ ! -f "$ID_FILE" ]; then
  if [ -n "$HOSTNAME_OVERRIDE" ]; then
    ID_PREFIX="$HOSTNAME_OVERRIDE"
  else
    ID_PREFIX="$(python3 -c 'import socket;print(socket.gethostname())')"
  fi
  python3 - "$ID_PREFIX" > "$ID_FILE" <<'PY'
import os, sys, socket
print("%s-%s" % (sys.argv[1] or socket.gethostname(), os.urandom(6).hex()))
PY
  chmod 600 "$ID_FILE" 2>/dev/null || true
  echo "[install] 生成 agent_id: $(cat "$ID_FILE")"
fi

# 选脚本: py3.7+ 走 agent.py(全功能); 低于 3.7(如 3.6/2.6) 走 agent_py26.py(零依赖全兼容)
if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,7) else 1)' 2>/dev/null; then
  AGENT_SCRIPT=agent.py
  PY=python3
else
  AGENT_SCRIPT=agent_py26.py
  # agent_py26.py 兼容 py2/py3, 优先用 python3 跑(很多 el9 机器没 python/python2 命令)
  if   command -v python3 >/dev/null 2>&1; then PY=python3
  elif command -v python2 >/dev/null 2>&1; then PY=python2
  else PY=python
  fi
fi
echo "[install] 使用 $AGENT_SCRIPT ($PY)"

# --name 仅在 NAME 非空时下发, 避免空值展开成裸 --name 触发 argparse 报错
if [ -n "$NAME" ]; then
  NAME_ARG="--name \${NAME}"
else
  NAME_ARG=""
fi

# --hostname 仅在显式指定时下发 (默认 agent.py 用 socket.gethostname())。
# 用 EnvironmentFile 的 HOSTNAME= 注入, 而非写死进 ExecStart —— 改主机名不用重写 unit。
# 同一 agent_id/通道身份会沿用, 这里只影响向中继注册的归并主机名。
if [ -n "$HOSTNAME_OVERRIDE" ]; then
  HOSTNAME_ARG="--hostname \${HOSTNAME}"
else
  HOSTNAME_ARG=""
fi

cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Exec Relay Agent (auto-recovering worker channel)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
$RUN_USER
EnvironmentFile=-$CONF_DIR/agent.conf
Environment=HOME=$UNIT_HOME
ExecStart=$PY $SCRIPT_DIR/$AGENT_SCRIPT --server \${SERVER} --token \${TOKEN} $NAME_ARG $HOSTNAME_ARG
# 自动恢复核心: 崩溃/被 kill/watchdog 自杀后总是拉起
Restart=always
RestartSec=3
StartLimitIntervalSec=0
# 看门狗对偶: 系统级还兜一层 (agent 内部 watchdog 会先自杀)
TimeoutStopSec=10
# 防误杀父进程组
KillMode=mixed
# 日志
StandardOutput=append:$LOG_FILE
StandardError=append:$LOG_FILE

[Install]
WantedBy=$WANTEDBY
EOF

# 普通用户分支: 用户级服务默认在你"最后一个会话退出"后被 logind 杀掉,
# 必须 enable-linger 才能无人登录也常驻。此处尝试自助开启, 失败给提示。
if [ "$(id -u)" != "0" ]; then
  if ! (loginctl show-user "$USER" 2>/dev/null | grep -q "^Linger=yes"); then
    if loginctl enable-linger "$USER" 2>/dev/null; then
      echo "[install] 已 enable-linger (登出后服务仍常驻)"
    else
      echo "[install] ⚠ 无法 enable-linger (需 root 权限)。请管理员执行:"
      echo "          sudo loginctl enable-linger $USER"
      echo "    否则你登出/ssh 断开后 agent 会被 systemd-logind 杀掉, 不常驻。"
    fi
  fi
fi

$SYSTEMCTL daemon-reload
echo "[install] 完成。启动: $SYSTEMCTL enable --now exec-relay-agent"
echo "[install] 查看: $SYSTEMCTL status exec-relay-agent 或 tail -f $LOG_FILE"
echo "[install] 卸载: $SYSTEMCTL --user disable --now exec-relay-agent 2>/dev/null; rm -f \"$UNIT_FILE\" \"$ID_FILE\"; rm -rf \"$LIB\""
