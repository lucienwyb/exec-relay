# exec-relay 设计与踩坑(2026-08-20, v2 多通道版)

> 本文是 `docs/design.md`(v1 单通道设计)的演进版,记录 v2 多通道/冗余/自动恢复
> 改造后的最终架构,以及改造过程中实际踩到并修复的坑。供后续维护与接手参考。

## 一、为什么做 v2

v1 把 **hostname 当作机器字典的键 + 唯一连接标识**,一台机器只能有一条连接:
- 同一机器开第二个 agent,会顶掉第一个(注册时按 hostname 覆盖)。
- 唯一判活信号是 HTTP 长轮询本身,一旦卡住,整条机器判死。
- server 重启后,agent 不重新 `/register` 就只剩心跳,而 v1 心跳不重建通道 → 通道丢失、显示假在线。

用户要求"一台机器能注册多个通道、容灾冗余、自动恢复",故有 v2。

## 二、最终架构

### 角色不变
```
[控制端 cc] --HTTP--> [18888 中继/注册中心] <--HTTP长轮询--+--UDP心跳-- [执行机 agent]
                          |
                       state.json
```
仍选 HTTP 任务队列,不上 WebSocket(离散请求-响应,断了带 task_id 重发即可幂等)。

### 身份与通道解耦(核心改动)
- **hostname = 机器身份**(稳定、不变),用作 `MACHINES` 字典的键。
- **agent_id = 连接通道身份**,每实例持久化在 `~/.relay-agent.id`(`hostname-<6随机字节hex>`),重启后仍是同一通道。
- `Machine` 持有 `channels: {agent_id -> Channel}` + 共享任务队列 + Condition。**同一台机器的多通道共享一个队列,任务只出队一次**,任一在线通道都能领。
- `Channel`:`agent_id / addr / last_seen / online`。

### 双信号判活
| 信号 | 通道 | 周期 | 作用 |
|---|---|---|---|
| HTTP 长轮询 `/tasks` | TCP 18888 | 每 ~30s | 领任务 + 刷新 last_seen |
| HTTP 心跳 `/heartbeat` | TCP 18888 | 每 15s | 软注册 + 刷新 |
| UDP ping | UDP 18889 | 每 2s | 快速判活(不依赖 TCP 长连接) |

任一信号刷新 `channel.last_seen`;`_offline_watcher` 每 5s 跑 `_prune_offline`:
通道超 `UDP_TIMEOUT=40s` 无信号 → 摘除;全部摘除 → 整机离线 + 队列任务回"目标离线"。
无通道(仅持久化别名)的机器走 `HEARTBEAT_TIMEOUT=60s` 宽松判活。

### 容灾/自愈三件套
1. **心跳即软注册**:`/heartbeat` 发现 Machine/Channel 缺失就自动重建 → server 重启后靠 agent 心跳自愈,无需显式 re-register。
2. **watchdog**:agent 内独立线程,worker 每次 tick 喂狗;超过 `WATCHDOG_TIMEOUT=110s` 未喂 → `SIGTERM` 自杀。
3. **systemd `Restart=always`**:进程退出/自杀 → systemd 拉起新实例。agent_id 持久化 → 重连仍是同一条通道身份。

### 结果去重(first-wins)
`_accept_result`:`if task_id in RESULTS: return {"ok": True, "dup": True}`。
多通道/重试场景下,先回传的结果生效,后到的直接丢弃,不覆盖、不重复执行。

### token 安全
- token 走 `X-Relay-Token` **header**,不落 query。
- `log_message` 只记 method + path(去 query)+ 少量白名单 header,不打印 token。

## 三、接口(相对 v1 的增量)

- `POST /register` body 增 `agent_id`:建立/升级该 agent_id 对应的通道。
- `POST /heartbeat` body 增 `agent_id`:软注册 + 刷新。
- `GET /tasks?hostname=&agent_id=&wait=30`:按通道领任务。
- `POST /tasks/<id>/result` body 增 `agent_id`:first-wins 去重。
- `GET /list` 返回增 `channels`(数量)+ `channel_state`(各通道 online/stale),`addr` 合并所有非空通道地址。

## 四、踩坑记录(均已在 v2 修复)

### 坑 1:持锁 `cond.wait()` 冻结整个注册中心(最严重)
**现象**:某通道长轮询 `/tasks` 后,所有 `POST /heartbeat` / `/register` 全部卡死,server 像挂了。
**根因**:v1 `_fetch_tasks` 在持有全局 `MACHINES_LOCK` 时调用 `m.cond.wait()`。`ThreadingHTTPServer` 每请求一线程,但该锁是全局的——一个通道的 30s 等待会把所有注册/心跳请求全堵死。
**修复**:`with m.cond:` 块移到 `MACHINES_LOCK` 块**之外**。先在锁内取到 `m` 并刷新 last_seen,释放锁,再在锁外 `cond.wait`。见 `server.py:_fetch_tasks`。

### 坑 2:server 重启后通道丢失 + 假在线(ghost online)
**现象**:server 重启后,`cc list` 显示 bogon `online=yes` 但 `channels=0`、`addr=""`;任务下发无人领。
**根因**:v2 早期 agent 只发 `/heartbeat`(不 re-register),而当时 `_heartbeat` 只刷新 `m.last_seen`,从不创建 `Channel`。持久化的 Machine 还在 → 假在线;真实通道记录没了。
**修复**:`_heartbeat` 改成"心跳即软注册":Machine 缺失则建,Channel 缺失则建,再刷新。`_list_machines` 的 `addr` 用 `", ".join(ch.addr for ... if ch.addr)` 过滤空地址。bogon 实测:重启 server → agent 心跳自动重建通道 → `HEARTBEAT_RECOVERY_OK`。

### 坑 3:`Object of type bytes is not JSON serializable`
**现象**:py26 agent 回传结果时 server 报 JSON 序列化失败,结果丢失。
**根因**:py2.7 下 `subprocess` 输出是 `str`(bytes),直接塞进 result dict 再 `json.dumps` 就炸。
**修复**:agent 侧统一 `_as_text()` / `_text()` 包装 stdout/stderr(bytes→unicode)。py26 版额外处理 `b64encode` 返回 bytes 的问题(`.decode("ascii")`)和 `agent_id` 里 `hexlify` 返回 bytes 的问题。

### 坑 4:`capture_output` 在 py3.6 崩
**现象**:在 302058(python3.6.8)跑 agent.py 直接 `TypeError: __init__() got an unexpected keyword argument 'capture_output'`。
**根因**:`capture_output` 是 py3.7+ 才有的参数。
**修复**:改用 `subprocess.Popen(..., stdout=PIPE, stderr=PIPE)` + `communicate(timeout=)`,py3.6/py3.14 通用。py26 无 `communicate(timeout=)`,用 `select` 轮询实现超时。

### 坑 5:stale 进程占用 18888,`./start.sh` 不杀旧进程
**现象**:改了 server.py 重启,但跑的还是旧代码;`./start.sh` 报"端口已占用"直接 exit 0,以为在运行。
**根因**:旧 server 进程还占着 18888,新进程起不来;start.sh 只用"端口在监听"判断,不杀旧进程。
**修复**:改部署流程为 `./stop.sh` + 按 PID 显式 kill 占用进程,再 `./start.sh`。start.sh 的判断保留(避免重复起),但改代码后必须先停再起。

### 坑 6:`pkill -f` 自匹配
**现象**:用 `pkill -f agent` 杀 agent,连 cc.py 自己的命令行里带 "agent" 字样也被匹配,误杀或返回非 0。
**修复**:用字面量规避自匹配(`[a]gent`、`[s]erver`),或多个 `pgrep` 显式按进程名处理。

### 坑 7:`kpatch load` 模块名连字符 vs 下划线
**现象**:`kpatch install livepatch-sample.ko` 后 `kpatch load livepatch-sample` 报 `can't find`;`kpatch load livepatch_sample` 正常。
**根因**:ko 文件名是 `livepatch-sample.ko`(连字符),但 `modinfo -F name` 是 `livepatch_sample`(下划线)。kpatch `find_module` 按模块名匹配,用 `mod_name()` 把文件名 `-` 归一为 `_`。
**修复(用法)**:load 用下划线模块名 `livepatch_sample`,或直接给 `.ko` 文件路径。

### 坑 8:UDP 18889 在 Docker NAT 后不可达
**现象**:容器外 host 上的 agent 发 UDP ping 到 18889,server 收不到。
**根因**:Docker 宿主 NAT 只映射了 TCP 18888,UDP 18889 没映射;外部 host 的 UDP 包被静默丢弃。
**影响**:仅 UDP 快速判活在外部 host 不可用;HTTP 心跳(走 18888)不受影响,通道仍正常在线(`channels=0` 是因为 UDP 不通,但 HTTP 心跳维持 online)。这是部署拓扑限制,非 bug。
**缓解**:若要外部 host 也享 UDP 快判活,需在宿主额外映射 UDP 18889,或让 agent 与 server 同宿主/同二层。

## 五、遗留已知问题(未修)

1. **旧版 agent(无 agent_id)兼容**:`_register` 对无 agent_id 的旧 agent 按 `(hostname, 源IP)` 派生 `legacy:hostname:ip` 通道。同机多旧实例仍会互相顶替(legacy 通道按 IP 区分,但 NAT 后多实例可能同源 IP)。建议全面升级到带 agent_id 的新 agent。
2. **start.sh `$1` 当 token**(已修复):位置参数 `$1` 既可当 token 又可能误传。已改为优先用 `TOKEN=` 环境变量,旧用法 `./start.sh <TOKEN>` 保留但打告警。
3. **`unload` 标 UNSUPPORTED**:这是红帽 el9 kpatch 的产品策略(已加载补丁不主张动态撤销),非 exec-relay 问题,但运维上要知道卸载走 sysfs `enabled=0`。

## 六、文件清单

| 文件 | 作用 |
|---|---|
| `server.py` | 中继/注册中心(v2,672 行)。Machine/Channel 模型、双信号判活、心跳软注册、first-wins 去重、UDP 心跳、日志脱敏 |
| `agent.py` | 执行机(py3,兼容 3.6+)。Popen 超时、UDP ping、watchdog、结果重试 |
| `agent_py26.py` | 执行机(py2.6/2.7/3 全兼容)。select 超时、_as_text bytes 处理 |
| `cc.py` | 控制端 CLI:list/exec/put/get/rename/poll |
| `start.sh` / `stop.sh` | 服务启停 |
| `deploy/install_agent.sh` | 一键装 agent:按 py 版本选脚本、写 systemd 单元、agent_id 持久化 |
| `refresh_mem.sh` | 启动后刷新 Claude 记忆部署快照 |
| `state.json` | 持久化 hostname→别名 + channel 列表 |
| `docs/design.md` | v1 设计(历史) |
| `docs/design-v2.md` | 本文 |

## 七、部署基线(快照)

- 中继:容器内 `http://172.17.0.3:18888`(LAN 映射 `172.18.226.79:18888`),UDP 18889。
- token:`jbjs2I2eZXf0P1Lqyntv`(`.token`,泄露需 stop+rm+start 换新)。
- 已注册:bogon(my-worker-01,在线,py3 agent)、demo-agent(离线)、host-a/host-b(测试机)。
- 控制:`export RELAY_SERVER=http://172.17.0.3:18888 RELAY_TOKEN=<t>` 后 `python3 cc.py list|exec|...`。
- Git:origin=gitee:lucienwyb/exec-relay, github=github:lucienwyb/exec-relay。
