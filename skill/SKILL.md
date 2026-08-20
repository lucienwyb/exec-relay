---
name: exec-relay
description: 通过中继服务在已注册的内网执行机上执行 bash 命令、收发文件、改名。当用户要在"另一台机器/测试机/执行机"上跑命令、传文件、或查询哪些机器在线时使用。
---

# exec-relay Skill

在已注册的内网执行机上执行 bash 命令、收发文件、改名。执行机在内网 / 防火墙后，主动连出到中继（默认 18888 端口），控制端经中继转发。

## 架构

```
[控制端 cc] --HTTP--> [中继 server] <--长轮询-- [执行机 agent(常驻)]
```

- 中继 server：常驻后台，token 鉴权，别名持久化 `state.json`
- 执行机 agent：常驻后台，主动连出，领任务执行。Python3 和 Python2.6 两版
- 控制端 cc：子命令式 CLI

## 环境变量（控制端必需）

```bash
export RELAY_SERVER=http://<中继IP>:18888
export RELAY_TOKEN=<和 server 启动一致的 token>
```

`RELAY_HOME` 指向部署目录时可以少打字。如果不设，用绝对路径调用 `cc.py` 也行。

## cc 控制端用法

```bash
# 列出已注册机器（hostname / 别名 / 在线 / 待处理任务数 / 地址）
python3 $RELAY_HOME/cc.py list

# 在目标机器执行命令 —— 命令用引号包成单个字符串！
python3 $RELAY_HOME/cc.py exec --to <hostname或别名> '<命令字符串>'
python3 $RELAY_HOME/cc.py exec --to worker-1 'echo hi; sleep 1; echo done'
python3 $RELAY_HOME/cc.py exec --to worker-1 --timeout 60 'long-cmd'   # 默认300s

# 改别名（写服务端 state.json，重启不丢）
python3 $RELAY_HOME/cc.py rename <hostname或别名> <新别名>

# 文件上传 / 下载
python3 $RELAY_HOME/cc.py put <本地文件> <机器>:<远端路径> [--mode 0644]
python3 $RELAY_HOME/cc.py get <机器>:<远端路径> <本地文件>

# 对 pending 任务再拉一次结果
python3 $RELAY_HOME/cc.py poll <task_id>
```

**目标解析**：`--to` 优先按 hostname 精确匹配，再按别名；别名重名时报错，提示用 hostname。

## 启动中继（控制端所在机器 / 有映射端口的机器）

```bash
cd $RELAY_HOME
bash start.sh                 # 默认 18888，token 自动生成到 .token
PORT=19999 bash start.sh      # 或用自定义端口
TOKEN=xxx bash start.sh       # 或显式指定 token (推荐, 取代旧的位置参数)
bash stop.sh                  # 停止
curl http://127.0.0.1:18888/health
```

启动脚本会：
- `.token` 不存在时生成一个随机 20 字节 base64 token，落到 `$RELAY_HOME/.token`
- 打印执行机连入命令、控制端环境变量

## 部署执行机 agent

把对应 Python 版本的 agent 拷到目标机器，常驻启动：

### Python3
```bash
nohup python3 agent.py --server http://<中继IP>:18888 --token <TOKEN> \
  [--name 别名] [--hostname 覆盖主机名] \
  > /var/log/relay-agent.log 2>&1 &
```

### Python2.6（老机器，零依赖）
```bash
nohup python agent_py26.py --server http://<中继IP>:18888 --token <TOKEN> \
  [--name 别名] [--hostname 覆盖主机名] \
  > /var/log/relay-agent.log 2>&1 &
```

- `--server`：中继地址，执行机要能访问到该端口（中继不需要能反向连执行机）
- `--token`：与中继启动一致
- `--name`：可选别名；不传则复用旧别名或 hostname
- hostname 默认 `socket.gethostname()`，是机器唯一 id，不可重复
- 常驻流程：注册 → 每 15s 心跳 → 长轮询领任务 → 执行 → 回传

**跨进程组坑**：如果目标机器上另有 rce/agent 会等你启动的进程（比如通过它启的），一定要 `setsid ... < /dev/null > log 2>&1 &` 完全脱离，否则父进程会卡等 stdout。

## ⚠️ 非流式限制（当前实现）

当前是**整结果回传**，不是流式：

1. 长跑命令要等结束才看到输出，`tail -f`、训练、`apt install` 这类，命令退出后一次性返回
2. 单命令超时默认 300s（`--timeout` 可调），超时 agent 侧杀命令返回 exit=124
3. 控制端 exec 会阻塞：服务端 hold 连接最多 360s，超时返回 `{pending:true, task_id}`，用 `cc poll <task_id>` 再拉
4. 输出攒在内存 —— 大数据用 `cc get/put`，不要用 `exec` + `cat`
5. 非交互 —— 不能进交互 shell、不能中途输入、不能中断远端命令
6. 命令执行中 agent 断线会丢结果，控制端会 hold 到超时返回 pending

## 接口速查（均需 token）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | /health | 探活 |
| GET | /list?token= | 列机器 |
| POST | /register | 执行机注册 |
| POST | /heartbeat | 心跳 |
| GET | /tasks?token=&hostname=&wait= | 长轮询领任务 |
| POST | /tasks/<id>/result | 回传结果 |
| POST | /exec | 下发命令 |
| POST | /rename | 改别名 |
| POST | /put | 推文件 |
| POST | /get | 拉文件 |
| GET | /poll?token=&task_id= | 拉取 pending 结果 |

## 文件布局

```
exec-relay/
├── server.py          # 中继服务
├── agent.py           # 执行机 Python3
├── agent_py26.py      # 执行机 Python2.6 (零依赖)
├── cc.py              # 控制端 CLI
├── start.sh / stop.sh # 服务管理
├── state.json         # 别名持久化（运行时生成）
├── .token             # 当前 token（运行时生成）
└── docs/design.md     # 设计文档
```
