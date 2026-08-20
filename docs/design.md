# 执行中继服务设计

日期: 2026-06-25
端口: 18888 (容器内常驻后台)

## 目标

给 Ducc 提供一条稳定的"执行隧道":在容器内起一个常驻中继服务(18888),
让任意内网/防火墙后的执行机主动连入注册并保持在线,控制端(主要是 Ducc
自己)能查询已注册机器、向指定机器下发 bash 命令并拿回结果、收发文件、
给机器改名。名字持久化在服务端。

## 角色与拓扑

```
[控制端 cc] --HTTP--> [18888 中继/注册中心] <--HTTP长轮询-- [执行机 agent]
                          |
                       state.json  (hostname -> 别名 / 在线 / 心跳)
```

三类连接者都连 18888:

- 执行机 agent: 常驻后台,主动连 18888。`POST /register` 注册,
  周期 `GET /tasks` 长轮询领任务,执行后 `POST /tasks/<id>/result` 回传。
- 控制端 `cc`: 子命令式 CLI,纯 HTTP,无状态。
- 服务端: 持有各执行机任务队列、在线状态、命名映射,持久化到 state.json。

执行机在内网/防火墙后,不能被直连,必须主动连出 -> 故 18888 做注册中心+中继。
连接模型选 HTTP 任务队列而非 WebSocket(见"协议选型")。

## 协议选型

HTTP 任务队列,纯 stdlib,与容器内 rce_server 同风格。不上 WebSocket。

理由: 本场景是离散请求-响应(发一条 bash -> 拿 stdout/exit),非双向持续
对话。WS 全双工能力用不上,却要承担其连接脆弱性(断线时机最致命:命令已发
但结果未回,需自建幂等+确认+重连恢复)。HTTP 任务队列天然无状态、幂等、
对程序化调用友好:每次是带 task_id 的独立调用,断了重发同一 task_id 去重即可。

"稳"靠工程项保证,与协议无关:
1. 任务落队列,agent 重连不丢命令。
2. 每任务唯一 task_id,重复投递幂等。
3. 心跳超时(60s) -> 标离线 -> 排队 exec 立即回"目标离线",不空等。
4. 长命令默认流式 chunked 回传;超时默认 300s 可调。
5. 控制端 exec 阻塞等服务端结果(服务端 hold 到 agent 回传或超时)。

## 接口 (18888)

所有写请求带 token 鉴权(单一 token,启动 `--token`)。

- `POST /register`  body: `{token, hostname, name?}`
  -> `{ok, hostname, name}` 注册并建立在线。返回当前应使用的别名。
- `POST /heartbeat` body: `{token, hostname}` -> `{ok}` 刷新心跳。
- `GET  /tasks?hostname=&wait=30`  长轮询领任务,最多等 wait 秒。
  -> `{tasks:[{id, type, command, timeout}]}` 或空数组(超时空轮)。
- `POST /tasks/<id>/result` body: `{token, hostname, exit, stdout, stderr}`
  -> `{ok}` 回传结果(对在线等待该 task 的控制端解阻塞)。
- `GET  /list`  -> `[{hostname, name, online, last_seen, addr}]`。
- `POST /exec`  body: `{token, to, command, timeout?}`
  把任务入 `to` 机器队列,服务端 hold 当前 HTTP 连接直到结果回传或超时。
  -> `{exit, stdout, stderr}` 或 `{error:"offline"}` 等。
- `POST /rename` body: `{token, hostname, name}` 改别名,写回 state.json。
- `POST /put`   body: `{token, to, path, content_b64}` 推文件到执行机。
- `POST /get`    body: `{token, to, path}` 拉文件,经执行机回传 content_b64。
- `GET  /health` -> `{status:"ok"}`。

put/get 也是任务:服务端把 put/get 编成 task 入队,执行机拉到后写/读文件,
回传结果。与 exec 同一条队列、同一套幂等/超时。

## 目标解析

- `to` 优先按 hostname 精确匹配;再按别名匹配。
- 别名重名时 `exec/put/get` 报错,提示用 hostname 精确指定。
- 离线目标:exec 立即返回 `{error:"target offline: <hostname>"}`。

## 命名与持久化

- id = hostname,不变,稳定可读。
- 别名是给人看的标签,可重复、可改,`cc rename <to> <新名>` 写回 state.json。
- state.json 结构:
  ```json
  { "machines": { "<hostname>": {"name":"...", "addr":"..."} } }
  ```
- 在线状态/心跳只在内存;重启后待 agent 重新注册即恢复在线,别名不丢。

## 流式输出

长命令默认流式:exec 的 HTTP 响应用 chunked transfer,agent 边执行边回传
增量,服务端转发 flush 到控制端。控制端读取 HTTP 流逐块打印。

(初版可先实现"整结果回传",流式作为增强;若初版不上流式,长命令超时按 300s。)

## 错误处理

- 目标离线:exec/put/get 立即返回明确错误,不空等。
- 任务超时:agent 侧 subprocess timeout,回传 exit=124。
- agent 掉线:心跳超时(60s)标记离线,其队列任务返回"目标离线"。
- 控制端等待超时:服务端 hold 上限(如 360s),超时返回 `{pending:true,task_id}`,
  控制端可 `cc poll <task_id>` 重试拉取。

## 鉴权

单一 token。18888 启动 `--token`。执行机 agent 与控制端 cc 都需带 token。
与容器内 rce_server 约定一致。

## 执行机客户端 (两类)

第一类:执行机 agent。常驻后台。需给 Python 3 与 Python 2.6 两个版本:

- Python 3: 纯 stdlib,`urllib.request` + `threading` 或 `http.client`。
- Python 2.6: 纯 stdlib,`urllib2` + `httplib` + `threading`,注意:
  - 无 `urllib.request`,用 `urllib2`。
  - `subprocess` 无 `capture_output`,需手动 `PIPE`。
  - JSON 用 `json`(2.6 已有)。
  - 无 f-string,用 `.format()`。
  - 字节串处理:2.6 str/bytes 不分,需小心 encode/decode。

第二类:控制端 `cc`。单脚本,子命令式 CLI。

## 测试基线

1. 本地起 18888;本地起 agent(hostname=本机名)。`cc list` 见到它,online.
2. `cc exec --to <hostname> -- 'echo hi'` -> stdout=`hi`,exit=0。
3. `cc rename <hostname> worker-1`;`cc list` 显示新名;重启 18888 后别名仍在。
4. 停 agent;`cc exec --to <hostname> -- 'echo hi'` -> 报"目标离线"。
5. `cc put 本地文件 <hostname>:/remote/path`;`cc get <hostname>:/remote/path 本地`。
6. 长命令(如 `seq 1 3; sleep 2`)- 至少整结果正确返回。

## 部署

容器内 18888:`nohup python3 /pulp/relay/server.py --port 18888 --token <T>
> /pulp/relay/server.log 2>&1 &`。配套 start/stop 脚本。
