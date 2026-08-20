# exec-relay

轻量执行中继：让内网 / 防火墙后的机器主动"连出"注册到你的中继服务，你在控制端一条 CLI 就能给这些机器下命令、传文件、改名。

**为什么用它**：
- 目标机器只能主动出网、进不来 —— ssh 反向隧道 / VPN 都不方便
- 需要一条零依赖（Python 标准库，Python2.6 / Python3 都行）的通道
- 想给自动化 / Agent 用一个稳定的 HTTP 接口，而不是 ssh 交互

**不擅长**：
- 交互式 shell（不支持）
- 流式输出（整结果回传，超长/长时命令要等结束）
- 大数据传输（走文件 put/get，别用 exec + cat）

---

## 三个角色

```
[控制端 cc.py] --HTTP--> [中继 server.py] <--长轮询-- [执行机 agent.py]
```

1. **中继 server**：任何一台能被"控制端"和"执行机"都访问到的机器上跑。默认 18888 端口。
2. **执行机 agent**：常驻在你想控制的目标机器上，主动连中继。Python3 用 `agent.py`，Python2.6 用 `agent_py26.py`（零依赖）。
3. **控制端 cc**：任何能访问中继的机器上跑 `cc.py`，子命令式 CLI。

同一个人可以同时是"中继"和"控制端"，也可以三台机器分开。

---

## 5 分钟起服务

```bash
# 1. 拉代码到中继机
git clone <repo>  # 或直接把这个目录 scp 过去
cd exec-relay

# 2. 启动中继（默认 18888，端口可用 PORT=xxx 覆盖）
bash start.sh
# [start] server pid=1234, token=aB3xY..., port=18888
# [start] 执行机连: --server http://<宿主名或IP>:18888 --token aB3xY...
# [start] 控制端用: export RELAY_SERVER=http://127.0.0.1:18888 RELAY_TOKEN=aB3xY...

# 3. 在控制端 shell 里
export RELAY_SERVER=http://127.0.0.1:18888
export RELAY_TOKEN=$(cat .token)

# 4. 探活
curl "$RELAY_SERVER/health"
python3 cc.py list      # 现在还没有执行机，返回 []
```

---

## 部署执行机

把 `agent.py`（Python3 环境）或 `agent_py26.py`（Python2.6/2.7 环境）拷到目标机器，然后：

```bash
# Python3
nohup python3 agent.py \
    --server http://<中继IP>:18888 \
    --token <TOKEN> \
    --name my-worker-01 \
    > /var/log/relay-agent.log 2>&1 &

# Python2.6（老 CentOS 之类）
nohup python agent_py26.py \
    --server http://<中继IP>:18888 \
    --token <TOKEN> \
    --name my-worker-01 \
    > /var/log/relay-agent.log 2>&1 &
```

如果目标机器上有别的 exec 通道在等你（比如你是用它启动的 agent），请加 `setsid` 完全脱离：

```bash
setsid nohup python agent.py ... < /dev/null > /var/log/relay-agent.log 2>&1 &
```

---

## 常用命令

```bash
# 列机器（hostname / 别名 / 在线 / 待处理任务数 / 地址）
python3 cc.py list

# 在目标机上执行，命令包成一个字符串
python3 cc.py exec --to my-worker-01 'echo hi; ls /tmp | wc -l'

# 长命令加大超时（默认 300s）
python3 cc.py exec --to my-worker-01 --timeout 600 'make test'

# 改别名（写服务端 state.json，重启不丢）
python3 cc.py rename my-worker-01 prod-01

# 传文件
python3 cc.py put ./local.tar.gz my-worker-01:/tmp/pkg.tar.gz
python3 cc.py get my-worker-01:/var/log/app.log ./app.log

# 服务端 hold 超时后返回 pending，再拉一次结果
python3 cc.py poll <task_id>
```

**目标解析**：`--to` 优先按 hostname 精确匹配，再按别名；别名重复时报错，请用 hostname。

---

## 集成到 Claude Code / Ducc（skill 版）

`skill/SKILL.md` 是 Claude Code / Ducc 用的 skill 说明。装法：

```bash
# 用户级 skill
mkdir -p ~/.claude/skills/exec-relay
cp skill/SKILL.md ~/.claude/skills/exec-relay/

# 让 Ducc 找得到 cc.py，两条环境变量放到你的 shell rc 里
echo 'export RELAY_HOME=/absolute/path/to/exec-relay' >> ~/.bashrc
echo 'export RELAY_SERVER=http://<中继IP>:18888'      >> ~/.bashrc
echo 'export RELAY_TOKEN=<TOKEN>'                       >> ~/.bashrc
```

之后在 Claude Code 会话里让 Agent "在 my-worker-01 上跑…"，它就会调 `cc.py exec` 而不是 ssh。

---

## 端口与网络

中继端口取决于你能"两头都到"的端口：

- 目标机在 IDC 内网，中继在跳板/DMZ：让中继监听一个内网端口，执行机主动 tcp connect 出来
- 目标机能上公网，中继放公网服务器：暴露 18888 到公网 + token 鉴权。**别关 token**，任何人拿到 token 都能在你的机器上跑命令。
- 全走 https / nginx 反代也行，中继本身只吃 HTTP，反代加 TLS 与 basic auth 是加分项

---

## 安全须知

- 单一 token，`--token` 启动时给定。**agent、控制端所有请求都要带**
- token 有 shell 执行权 —— 谁拿到 token 谁就能在所有已连入的执行机上跑任意命令。**当作 root 凭据保管**
- `.token` 文件权限 600，泄漏时立刻 `stop.sh && rm .token && start.sh` 换新
- 服务默认监听 `0.0.0.0`，公网部署时务必配合防火墙/反代限流

---

## 已知限制（重要）

1. **非流式**：整结果回传，`tail -f`、训练脚本这类看不到进度
2. **单命令超时 300s**（`--timeout` 可调），超时 agent 侧杀命令返回 exit=124
3. **exec 控制端最多 hold 360s**，超时返回 `{pending:true, task_id}`，`cc poll` 再拉
4. **输出攒在内存**，大数据请用 `put/get`
5. **非交互**，不能进 shell、不能中途输入、不能中断远端命令
6. **agent 掉线**：60s 心跳超时后中继标离线，排队中的 exec 立即返回"目标离线"；已在跑的命令结果会丢

## 文件

```
server.py       中继（Python3）
agent.py        执行机 Python3
agent_py26.py   执行机 Python2.6 / 2.7 兼容版（纯标准库）
cc.py           控制端 CLI
start.sh        启动脚本（自动生成 token 到 .token）
stop.sh         停止脚本
skill/SKILL.md  Claude Code / Ducc 用的 skill 说明
docs/design.md  完整设计文档
```

## License

内部工具，随意使用。
